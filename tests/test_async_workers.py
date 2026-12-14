"""Headless tests for Wave 3 Step 11: non-blocking QProcess media probing & QThreadPool workers."""

from __future__ import annotations

import contextlib
import copy
import csv
import gc
import inspect
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from decimal import Decimal as dec
from pathlib import Path
from unittest.mock import patch

import numpy as np
import openpyxl
import pytest
from PySide6.QtCore import QEventLoop, Qt, QThread, QTimer, QtMsgType, qInstallMessageHandler
from PySide6.QtWidgets import QInputDialog

from boris import (
    async_workers,
    core,
    dialog,
    export_events,
    export_observation,
    irr,
    observation,
    observation_operations,
    plugins,
    select_observations,
    select_subj_behav,
    time_budget_functions,
)
from boris import config as cfg
from boris import utilities as util

TESTS_DIR = Path(__file__).resolve().parent
TEST_BORIS_FILE = TESTS_DIR / "files" / "test.boris"
HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
JITTER_LIMIT_MS = 60.0 if os.environ.get("CI") else 30.0


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (p / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    frac = k - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


@contextlib.contextmanager
def _capture_qt_warnings():
    captured: list[str] = []

    def handler(msg_type, _context, message):
        if msg_type in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
            captured.append(f"{msg_type}: {message}")

    prev = qInstallMessageHandler(handler)
    try:
        yield captured
    finally:
        qInstallMessageHandler(prev)


def _run_loop_with_heartbeat(qapp, start_fn, is_done_fn, *, interval_ms: int = 16, timeout_s: float = 30.0):
    """Run a Qt event loop with a 16 ms heartbeat timer until ``is_done_fn()`` is True."""
    loop = QEventLoop()
    timestamps: list[float] = []
    timed_out = False

    hb = QTimer()
    hb.setTimerType(Qt.TimerType.PreciseTimer)
    hb.setInterval(interval_ms)

    def _tick():
        timestamps.append(time.perf_counter())
        if is_done_fn():
            loop.quit()

    hb.timeout.connect(_tick)

    watchdog = QTimer()
    watchdog.setSingleShot(True)

    def _timeout():
        nonlocal timed_out
        timed_out = True
        loop.quit()

    watchdog.timeout.connect(_timeout)

    hb.start()
    watchdog.start(int(timeout_s * 1000))
    QTimer.singleShot(0, start_fn)
    loop.exec()
    hb.stop()
    watchdog.stop()
    qapp.processEvents()

    assert not timed_out, f"Async operation timed out after {timeout_s}s"
    deltas_ms = [(timestamps[i] - timestamps[i - 1]) * 1000.0 for i in range(1, len(timestamps))]
    jitters_ms = [abs(d - interval_ms) for d in deltas_ms]
    return {
        "ticks": len(timestamps),
        "p95_jitter_ms": _percentile(jitters_ms, 95.0),
        "max_jitter_ms": max(jitters_ms) if jitters_ms else 0.0,
    }


def _build_synthetic_50k_project(n_events: int = 50_000) -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj[cfg.ETHOGRAM] = {
        "0": {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_KEY: "s",
            cfg.BEHAVIOR_CODE: "walk",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "Locomotion",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
        "1": {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_KEY: "p",
            cfg.BEHAVIOR_CODE: "chirp",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "Vocal",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
    }
    pj[cfg.SUBJECTS] = {
        "0": {"key": "1", cfg.SUBJECT_NAME: "subjA", cfg.DESCRIPTION: ""},
        "1": {"key": "2", cfg.SUBJECT_NAME: "subjB", cfg.DESCRIPTION: ""},
    }
    events: list[list] = []
    # 50,000 valid paired/point events: 40,000 paired state transitions + 10,000 point events
    for i in range(n_events):
        t = dec(f"{i * 0.010:.3f}")
        subj = "subjA" if (i % 2 == 0) else "subjB"
        if i < (n_events - 10_000):
            events.append([t, subj, "walk", "", f"c{i % 7}"])
        else:
            events.append([t, subj, "chirp", "", ""])
    pj[cfg.OBSERVATIONS]["obs_50k"] = {
        cfg.FILE: {str(k): [] for k in range(1, 9)},
        cfg.TYPE: cfg.LIVE,
        "date": "2026-01-01T00:00:00",
        cfg.DESCRIPTION: "50k benchmark observation",
        cfg.TIME_OFFSET: dec("0.000"),
        cfg.EVENTS: events,
        cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
        cfg.INDEPENDENT_VARIABLES: {},
    }
    return pj


@pytest.fixture(scope="module")
def synthetic_media_files(tmp_path_factory) -> list[str]:
    if not HAS_FFMPEG:
        pytest.skip("ffmpeg/ffprobe binary not installed")
    out_dir = tmp_path_factory.mktemp("media10")
    paths: list[str] = []
    specs = [
        ("clip_01.mp4", ["-f", "lavfi", "-i", "testsrc=duration=1.0:size=160x120:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:duration=1.0", "-c:v", "mpeg4", "-c:a", "aac", "-shortest"]),
        ("clip_02.mp4", ["-f", "lavfi", "-i", "testsrc=duration=1.2:size=320x240:rate=30", "-f", "lavfi", "-i", "sine=frequency=520:duration=1.2", "-c:v", "mpeg4", "-c:a", "aac", "-shortest"]),
        ("clip_03.mp4", ["-f", "lavfi", "-i", "testsrc=duration=0.8:size=160x120:rate=20", "-f", "lavfi", "-i", "sine=frequency=600:duration=0.8", "-c:v", "mpeg4", "-c:a", "aac", "-shortest"]),
        ("clip_04.mp4", ["-f", "lavfi", "-i", "testsrc=duration=1.5:size=160x120:rate=24", "-f", "lavfi", "-i", "sine=frequency=660:duration=1.5", "-c:v", "mpeg4", "-c:a", "aac", "-shortest"]),
        ("clip_05.mp4", ["-f", "lavfi", "-i", "testsrc=duration=1.0:size=240x180:rate=15", "-f", "lavfi", "-i", "sine=frequency=720:duration=1.0", "-c:v", "mpeg4", "-c:a", "aac", "-shortest"]),
        ("clip_06.mp4", ["-f", "lavfi", "-i", "testsrc=duration=0.9:size=160x120:rate=25", "-f", "lavfi", "-i", "sine=frequency=800:duration=0.9", "-c:v", "mpeg4", "-c:a", "aac", "-shortest"]),
        ("clip_07_vid.mp4", ["-f", "lavfi", "-i", "testsrc=duration=1.0:size=160x120:rate=25", "-c:v", "mpeg4"]),
        ("clip_08_vid.mp4", ["-f", "lavfi", "-i", "testsrc=duration=1.4:size=320x240:rate=30", "-c:v", "mpeg4"]),
        ("clip_09_aud.wav", ["-f", "lavfi", "-i", "sine=frequency=440:duration=1.0", "-c:a", "pcm_s16le", "-ar", "44100"]),
        ("clip_10_aud.wav", ["-f", "lavfi", "-i", "sine=frequency=880:duration=1.2", "-c:a", "pcm_s16le", "-ar", "22050"]),
    ]
    for name, args in specs:
        dest = out_dir / name
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, str(dest)], check=True)
        paths.append(str(dest))
    return paths


class TestMediaProbeQueue:
    def test_probe_10_files_parity_and_gui_jitter(self, qapp, synthetic_media_files):
        expected = {p: util.accurate_media_analysis("ffmpeg", p) for p in synthetic_media_files}
        probed_events: list[tuple[str, dict]] = []
        progress_events: list[tuple[int, int, str]] = []
        final_results: list[dict] = []

        with _capture_qt_warnings() as qt_warnings:
            queue = async_workers.MediaProbeQueue("ffmpeg", synthetic_media_files, max_concurrent=4)
            queue.file_probed.connect(lambda p, r: probed_events.append((p, r)))
            queue.progress.connect(lambda d, t, p: progress_events.append((d, t, p)))
            queue.finished.connect(lambda res: final_results.append(res))

            stats = _run_loop_with_heartbeat(qapp, queue.start, lambda: bool(final_results))

        assert qt_warnings == []
        assert len(final_results) == 1
        got = final_results[0]
        assert list(got.keys()) == synthetic_media_files
        assert len(probed_events) == 10
        assert [d for d, _t, _p in progress_events] == list(range(1, 11))
        assert all(t == 10 for _d, t, _p in progress_events)
        assert not queue.is_running

        for path in synthetic_media_files:
            assert got[path] == expected[path], f"Mismatch for {path}: {got[path]} != {expected[path]}"

        print(f"\n[MediaProbeQueue 10 files] ticks={stats['ticks']} p95_jitter={stats['p95_jitter_ms']:.2f} ms max={stats['max_jitter_ms']:.2f} ms")
        assert stats["p95_jitter_ms"] < JITTER_LIMIT_MS

    def test_ffprobe_fallback_to_ffmpeg_parity(self, qapp, synthetic_media_files, tmp_path, monkeypatch):
        sample_files = [synthetic_media_files[0], synthetic_media_files[6], synthetic_media_files[8], str(TEST_BORIS_FILE), str(tmp_path / "missing.mp4")]

        # Reference using synchronous accurate_media_analysis with ffprobe disabled
        monkeypatch.setattr(util, "ffprobe_media_analysis", lambda *_a, **_k: {"error": "ffprobe disabled"})
        expected = {p: util.accurate_media_analysis("ffmpeg", p) for p in sample_files}

        # Case A: missing ffprobe binary -> immediate ffmpeg fallback
        res_a: list[dict] = []
        q_a = async_workers.MediaProbeQueue("ffmpeg", sample_files, max_concurrent=3, ffprobe_bin="")
        q_a.finished.connect(lambda r: res_a.append(r))
        _run_loop_with_heartbeat(qapp, q_a.start, lambda: bool(res_a))
        assert res_a[0] == expected
        assert res_a[0][sample_files[0]]["analysis_program"] == "ffmpeg"
        assert res_a[0][sample_files[0]]["has_video"] is True
        assert res_a[0][sample_files[0]]["resolution"] == "160x120"
        assert "error" in res_a[0][str(TEST_BORIS_FILE)]
        assert "error" in res_a[0][str(tmp_path / "missing.mp4")]

        # Case B: fake ffprobe returning valid JSON with missing bitrate -> transparent ffmpeg fallback
        fake_ffprobe = tmp_path / "fake_ffprobe.sh"
        fake_ffprobe.write_text(
            "#!/bin/sh\n"
            'printf \'{"format": {"duration": "1.0", "format_long_name": "mp4"}, "streams": [{"codec_type": "video", "width": 160, "height": 120, "r_frame_rate": "25/1"}]}\'\n'
        )
        fake_ffprobe.chmod(fake_ffprobe.stat().st_mode | stat.S_IXUSR)

        res_b: list[dict] = []
        q_b = async_workers.MediaProbeQueue("ffmpeg", [sample_files[0]], max_concurrent=1, ffprobe_bin=str(fake_ffprobe))
        q_b.finished.connect(lambda r: res_b.append(r))
        _run_loop_with_heartbeat(qapp, q_b.start, lambda: bool(res_b))
        assert res_b[0][sample_files[0]] == expected[sample_files[0]]
        assert res_b[0][sample_files[0]]["analysis_program"] == "ffmpeg"

    def test_cancel_stops_queue_cleanly_no_late_signals_or_zombies(self, qapp, synthetic_media_files):
        probed_after_cancel: list[str] = []
        progress_after_cancel: list[tuple[int, int, str]] = []
        finished_called: list[dict] = []
        canceled_count = 0
        was_canceled = False

        queue = async_workers.MediaProbeQueue("ffmpeg", synthetic_media_files, max_concurrent=2)

        def _on_probed(path: str, _res: dict):
            nonlocal was_canceled
            if was_canceled:
                probed_after_cancel.append(path)
            else:
                was_canceled = True
                queue.cancel()

        def _on_progress(done: int, total: int, path: str):
            if was_canceled:
                progress_after_cancel.append((done, total, path))

        def _on_canceled():
            nonlocal canceled_count
            canceled_count += 1

        queue.file_probed.connect(_on_probed)
        queue.progress.connect(_on_progress)
        queue.finished.connect(lambda r: finished_called.append(r))
        queue.canceled.connect(_on_canceled)

        _run_loop_with_heartbeat(qapp, queue.start, lambda: canceled_count > 0)

        # Pump event loop for 150 ms to verify zero late signals and zero lingering processes
        settle_done = False
        QTimer.singleShot(150, lambda: nonlocal_set())

        def nonlocal_set():
            nonlocal settle_done
            settle_done = True

        _run_loop_with_heartbeat(qapp, lambda: None, lambda: settle_done)

        assert canceled_count == 1
        assert finished_called == []
        assert probed_after_cancel == []
        assert progress_after_cancel == []
        assert queue.is_running is False
        assert queue._active == {}

    def test_observation_dialog_async_probe_and_mainwindow_close_cleanup(self, qapp, synthetic_media_files, tmp_path):
        dlg = observation.Observation(str(tmp_path), str(tmp_path / "p.boris"))
        dlg.pj = copy.deepcopy(cfg.EMPTY_PROJECT)
        dlg.ffmpeg_bin = "ffmpeg"
        dlg.mode = "new"
        dlg.rb_media_files.setChecked(True)

        # Probe 2 clips asynchronously through Observation._probe_media_async
        dlg._probe_media_async(synthetic_media_files[:2], "media abs path")
        _run_loop_with_heartbeat(qapp, lambda: None, lambda: dlg._probe_queue is None)
        assert dlg.twVideo1.rowCount() == 2

        # Start another probe and immediately reject dialog -> must shut down cleanly
        dlg._probe_media_async(synthetic_media_files, "media abs path")
        assert dlg._probe_queue is not None
        dlg.reject()
        assert dlg._probe_queue is None
        dlg.deleteLater()

        # Verify MainWindow statusbar helper and closeEvent cleanup
        win = core.MainWindow("", no_first_launch_dialog=True)
        canceled = []
        tid = win.start_async_task("Testing async task", total=5, on_cancel=lambda: canceled.append(True))
        win.update_async_task(2, 5, "Step 2/5", task_id=tid)
        q = async_workers.MediaProbeQueue("ffmpeg", synthetic_media_files, max_concurrent=2, parent=win)
        win.register_probe_queue(q)
        q.start()
        win.close()
        assert not q.is_running
        assert q._active == {}
        assert canceled == [True]
        win.deleteLater()
        qapp.processEvents()


class TestComputeWorkersExport50k:
    def test_50k_events_csv_and_xlsx_off_thread_jitter_snapshot_and_zero_qt_warnings(self, qapp, tmp_path):
        pj = _build_synthetic_50k_project(50_000)
        parameters = {
            cfg.SELECTED_SUBJECTS: ["subjA", "subjB"],
            cfg.SELECTED_BEHAVIORS: ["walk", "chirp"],
            "time": cfg.TIME_FULL_OBS,
            cfg.START_TIME: dec("0.000"),
            cfg.END_TIME: dec("600.000"),
        }

        csv_path = tmp_path / "events_50k.csv"
        xlsx_path = tmp_path / "events_50k.xlsx"

        with _capture_qt_warnings() as qt_warnings:
            # --- CSV 50k ---
            csv_done: list = []
            csv_err: list = []
            pj_snap_csv = async_workers.snapshot_project(pj, ["obs_50k"])

            def _start_csv():
                async_workers.run_in_thread_pool(
                    export_observation.export_tabular_events,
                    pj_snap_csv,
                    copy.deepcopy(parameters),
                    "obs_50k",
                    pj_snap_csv[cfg.OBSERVATIONS]["obs_50k"],
                    pj_snap_csv[cfg.ETHOGRAM],
                    str(csv_path),
                    "csv",
                    on_finished=lambda r: csv_done.append(r),
                    on_error=lambda e: csv_err.append(e),
                )
                # Mutate live project while worker runs to verify snapshot isolation
                pj[cfg.OBSERVATIONS]["obs_50k"][cfg.EVENTS][0][2] = "MUTATED_LIVE"
                pj[cfg.OBSERVATIONS]["obs_50k"][cfg.EVENTS].append([dec("999.000"), "subjA", "MUTATED_EXTRA", "", ""])

            csv_stats = _run_loop_with_heartbeat(qapp, _start_csv, lambda: bool(csv_done or csv_err))
            assert csv_err == []
            assert csv_done == [(True, "")]

            # Restore live pj for xlsx test
            pj = _build_synthetic_50k_project(50_000)
            xlsx_done: list = []
            xlsx_err: list = []
            pj_snap_xlsx = async_workers.snapshot_project(pj, ["obs_50k"])

            def _start_xlsx():
                async_workers.run_in_thread_pool(
                    export_observation.export_tabular_events,
                    pj_snap_xlsx,
                    copy.deepcopy(parameters),
                    "obs_50k",
                    pj_snap_xlsx[cfg.OBSERVATIONS]["obs_50k"],
                    pj_snap_xlsx[cfg.ETHOGRAM],
                    str(xlsx_path),
                    "xlsx",
                    on_finished=lambda r: xlsx_done.append(r),
                    on_error=lambda e: xlsx_err.append(e),
                )
                pj[cfg.OBSERVATIONS]["obs_50k"][cfg.EVENTS].clear()

            xlsx_stats = _run_loop_with_heartbeat(qapp, _start_xlsx, lambda: bool(xlsx_done or xlsx_err), timeout_s=60.0)
            assert xlsx_err == []
            assert xlsx_done == [(True, "")]

        # Drain cleanup slot
        qapp.processEvents()
        assert qt_warnings == []
        assert len(async_workers._ACTIVE_TASKS) == 0

        # Validate CSV content and snapshot isolation
        with open(csv_path, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        assert len(rows) == 50_001
        behav_col = rows[0].index("Behavior")
        assert rows[1][behav_col] == "walk"
        assert all(r[behav_col] != "MUTATED_LIVE" and r[behav_col] != "MUTATED_EXTRA" for r in rows[1:])

        # Validate XLSX content
        wb = openpyxl.load_workbook(xlsx_path, read_only=True)
        ws = wb.active
        xlsx_row_count = sum(1 for _ in ws.iter_rows(values_only=True))
        wb.close()
        assert xlsx_row_count == 50_001

        print(
            f"\n[50k CSV] ticks={csv_stats['ticks']} p95_jitter={csv_stats['p95_jitter_ms']:.2f} ms max={csv_stats['max_jitter_ms']:.2f} ms"
            f"\n[50k XLSX] ticks={xlsx_stats['ticks']} p95_jitter={xlsx_stats['p95_jitter_ms']:.2f} ms max={xlsx_stats['max_jitter_ms']:.2f} ms"
        )
        assert csv_stats["p95_jitter_ms"] < JITTER_LIMIT_MS
        assert xlsx_stats["p95_jitter_ms"] < JITTER_LIMIT_MS

    def test_compute_task_cancel_and_error_delivery(self, qapp):
        # Pre-canceled task skips execution and suppresses finished/failed
        ev = threading.Event()
        ev.set()
        ran = []
        finished = []
        async_workers.run_in_thread_pool(
            lambda: ran.append(True),
            cancel_event=ev,
            on_finished=lambda r: finished.append(r),
        )
        settle = False

        def _mark():
            nonlocal settle
            settle = True

        QTimer.singleShot(80, _mark)
        _run_loop_with_heartbeat(qapp, lambda: None, lambda: settle)
        assert ran == []
        assert finished == []
        assert len(async_workers._ACTIVE_TASKS) == 0

        # Error delivery on GUI thread
        errors: list[tuple[str, bool]] = []
        gui_thread = qapp.thread()

        def _boom():
            raise ValueError("synthetic boom")

        _run_loop_with_heartbeat(
            qapp,
            lambda: async_workers.run_in_thread_pool(
                _boom,
                on_error=lambda msg: errors.append((msg, QThread.currentThread() == gui_thread)),
            ),
            lambda: bool(errors),
        )
        qapp.processEvents()
        assert errors == [("synthetic boom", True)]
        assert len(async_workers._ACTIVE_TASKS) == 0


class TestOffThreadParityAndThreadSafety:
    def _load_fixture_pj(self) -> dict:
        return json.loads(TEST_BORIS_FILE.read_text(encoding="utf-8"), parse_float=dec)

    def test_irr_cohen_kappa_and_needleman_wunsch_off_thread_parity(self, qapp):
        pj = self._load_fixture_pj()
        obs_pairs = [
            ["observation #2", "observation #2 (copy)"],
            ["observation #1", "observation #2", "observation #2 (copy)"],
        ]
        subjects = ["No focal subject", "subject1", "subject2"]
        behaviors = ["s", "p"]
        interval = dec("1.0")

        with _capture_qt_warnings() as qt_warnings:
            for obs_list in obs_pairs:
                for metric_fn, title, label in (
                    (irr.cohen_kappa, "Index of Inter-rater Reliability - Cohen's Kappa", "Interval time"),
                    (irr.needleman_wunsch_identity, "Needleman-Wunsch similarity", "Time unit"),
                ):
                    sync_out, sync_out2, sync_mat = irr.compute_pairwise_irr(
                        pj, obs_list, subjects, behaviors, interval, False, metric_fn, title, label
                    )
                    got: list = []
                    snap = async_workers.snapshot_project(pj, obs_list)
                    _run_loop_with_heartbeat(
                        qapp,
                        lambda s=snap, o=obs_list, m=metric_fn, t=title, lb=label, g=got: async_workers.run_in_thread_pool(
                            irr.compute_pairwise_irr,
                            s,
                            o,
                            subjects,
                            behaviors,
                            interval,
                            False,
                            m,
                            t,
                            lb,
                            on_finished=lambda res: g.append(res),
                        ),
                        lambda g=got: bool(g),
                    )
                    async_out, async_out2, async_mat = got[0]
                    assert async_out == sync_out
                    assert async_out2 == sync_out2
                    assert np.array_equal(async_mat, sync_mat)

        assert qt_warnings == []

    def test_synthetic_time_budget_and_binned_off_thread_parity(self, qapp):
        pj = self._load_fixture_pj()
        obs_list = ["observation #1", "observation #2"]
        base_params = {
            cfg.SELECTED_SUBJECTS: ["No focal subject", "subject1", "subject2"],
            cfg.SELECTED_BEHAVIORS: ["s", "p"],
            cfg.INCLUDE_MODIFIERS: False,
            cfg.EXCLUDE_BEHAVIORS: False,
            cfg.EXCLUDED_BEHAVIORS: [],
            "time": cfg.TIME_FULL_OBS,
            cfg.START_TIME: dec("0.000"),
            cfg.END_TIME: dec("100.000"),
            cfg.TIME_BIN_SIZE: dec("10.000"),
        }

        with _capture_qt_warnings() as qt_warnings:
            sync_ok, sync_msg, sync_report = time_budget_functions.synthetic_time_budget(pj, obs_list, copy.deepcopy(base_params))
            got_tb: list = []
            snap = async_workers.snapshot_project(pj, obs_list)
            _run_loop_with_heartbeat(
                qapp,
                lambda: async_workers.run_in_thread_pool(
                    time_budget_functions.synthetic_time_budget,
                    snap,
                    obs_list,
                    copy.deepcopy(base_params),
                    on_finished=lambda res: got_tb.append(res),
                ),
                lambda: bool(got_tb),
            )
            async_ok, async_msg, async_report = got_tb[0]
            assert async_ok == sync_ok
            assert async_msg == sync_msg
            assert async_report.export("csv") == sync_report.export("csv")

            sync_bin_ok, sync_bin_report = time_budget_functions.synthetic_time_budget_bin(pj, obs_list, copy.deepcopy(base_params))
            got_bin: list = []
            snap2 = async_workers.snapshot_project(pj, obs_list)
            _run_loop_with_heartbeat(
                qapp,
                lambda: async_workers.run_in_thread_pool(
                    time_budget_functions.synthetic_time_budget_bin,
                    snap2,
                    obs_list,
                    copy.deepcopy(base_params),
                    on_finished=lambda res: got_bin.append(res),
                ),
                lambda: bool(got_bin),
            )
            async_bin_ok, async_bin_report = got_bin[0]
            assert async_bin_ok == sync_bin_ok
            assert async_bin_report.export("csv") == sync_bin_report.export("csv")

        assert qt_warnings == []

    def test_textgrid_worker_off_thread_parity(self, qapp, tmp_path):
        pj = self._load_fixture_pj()
        obs_list = ["observation #1"]
        params = {
            cfg.SELECTED_SUBJECTS: ["subject1", "subject2"],
            cfg.SELECTED_BEHAVIORS: ["s", "p"],
            "time": cfg.TIME_EVENTS,
            cfg.START_TIME: dec("0.000"),
            cfg.END_TIME: dec("100.000"),
        }

        sync_dir = tmp_path / "sync_tg"
        async_dir = tmp_path / "async_tg"
        sync_dir.mkdir()
        async_dir.mkdir()

        sync_logs, sync_errs, sync_done = [], [], []
        w_sync = export_events.ExportTextGridWorker(copy.deepcopy(pj), obs_list, copy.deepcopy(params), str(sync_dir))
        w_sync.log.connect(sync_logs.append)
        w_sync.error.connect(sync_errs.append)
        w_sync.finished.connect(lambda c, d: sync_done.append((c, d)))
        w_sync.run()

        with _capture_qt_warnings() as qt_warnings:
            async_logs, async_errs, async_done = [], [], []
            w_async = export_events.ExportTextGridWorker(
                async_workers.snapshot_project(pj, obs_list), obs_list, copy.deepcopy(params), str(async_dir)
            )
            w_async.log.connect(async_logs.append, Qt.ConnectionType.QueuedConnection)
            w_async.error.connect(async_errs.append, Qt.ConnectionType.QueuedConnection)
            w_async.finished.connect(lambda c, d: async_done.append((c, d)), Qt.ConnectionType.QueuedConnection)

            _run_loop_with_heartbeat(
                qapp,
                lambda: async_workers.run_in_thread_pool(w_async.run),
                lambda: bool(async_done),
            )

        assert qt_warnings == []
        assert sync_done[0][0] == async_done[0][0] == 1
        assert async_logs == sync_logs
        assert async_errs == sync_errs
        sync_files = sorted(p.name for p in sync_dir.glob("*.TextGrid"))
        async_files = sorted(p.name for p in async_dir.glob("*.TextGrid"))
        assert sync_files == async_files
        for fname in sync_files:
            assert (async_dir / fname).read_text(encoding="utf-8") == (sync_dir / fname).read_text(encoding="utf-8")

    def test_gui_touching_paths_stay_on_gui_thread(self, qapp, monkeypatch):
        gui_thread = qapp.thread()
        observed_threads: dict[str, bool] = {}

        # Verify plugins.py does NOT dispatch off-thread via async_workers
        plugins_src = inspect.getsource(plugins)
        assert "async_workers" not in plugins_src
        assert "QThreadPool" not in plugins_src

        # Verify irr.irr_cohen_kappa runs all GUI dialogs on GUI thread and math off GUI thread
        pj = self._load_fixture_pj()

        class FakeMain:
            def __init__(self):
                self.pj = pj
                self.results = None
                self.results_objects = []
                self.shown = False

            def remove_closed_results_objects(self):
                pass

        owner = FakeMain()

        def fake_select(self_, mode, windows_title=""):
            observed_threads["select_observations2"] = QThread.currentThread() == gui_thread
            return None, ["observation #2", "observation #2 (copy)"]

        def fake_choose(self_, *args, **kwargs):
            observed_threads["choose_obs_subj_behav_category"] = QThread.currentThread() == gui_thread
            return {
                cfg.SELECTED_SUBJECTS: ["No focal subject", "subject1", "subject2"],
                cfg.SELECTED_BEHAVIORS: ["s"],
                cfg.INCLUDE_MODIFIERS: False,
            }

        def fake_get_double(*args, **kwargs):
            observed_threads["QInputDialog.getDouble"] = QThread.currentThread() == gui_thread
            return 1.0, True

        orig_compute = irr.compute_pairwise_irr

        def wrapped_compute(*args, **kwargs):
            observed_threads["compute_pairwise_irr_is_worker"] = QThread.currentThread() != gui_thread
            return orig_compute(*args, **kwargs)

        class FakeResultsDialog:
            def __init__(self):
                observed_threads["Results_dialog_init"] = QThread.currentThread() == gui_thread
                self.text = ""
                self.ptText = self

            def setWindowTitle(self, _t):
                pass

            def setReadOnly(self, _b):
                pass

            def appendPlainText(self, txt):
                self.text += txt

            def show(self):
                observed_threads["Results_dialog_show"] = QThread.currentThread() == gui_thread
                owner.shown = True

        monkeypatch.setattr(select_observations, "select_observations2", fake_select)
        monkeypatch.setattr(select_subj_behav, "choose_obs_subj_behav_category", fake_choose)
        monkeypatch.setattr(QInputDialog, "getDouble", fake_get_double)
        monkeypatch.setattr(irr, "compute_pairwise_irr", wrapped_compute)
        monkeypatch.setattr(dialog, "Results_dialog", FakeResultsDialog)

        with _capture_qt_warnings() as qt_warnings:
            _run_loop_with_heartbeat(qapp, lambda: irr.irr_cohen_kappa(owner), lambda: owner.shown)

        assert qt_warnings == []
        assert observed_threads == {
            "select_observations2": True,
            "choose_obs_subj_behav_category": True,
            "QInputDialog.getDouble": True,
            "compute_pairwise_irr_is_worker": True,
            "Results_dialog_init": True,
            "Results_dialog_show": True,
        }
        assert "K = 0.988" in owner.results.text


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe required for real folder scan test")
def test_f4_folder_scan_canceled_across_close_and_open_project(qapp, synthetic_media_files, tmp_path):
    media_dir = tmp_path / "scan_media"
    media_dir.mkdir()
    shutil.copy2(synthetic_media_files[0], media_dir / "clip_a.mp4")

    proj_a = tmp_path / "proj_a.boris"
    proj_b = tmp_path / "proj_b.boris"
    pj_a = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj_b = copy.deepcopy(cfg.EMPTY_PROJECT)
    proj_a.write_text(json.dumps(pj_a), encoding="utf-8")
    proj_b.write_text(json.dumps(pj_b), encoding="utf-8")

    win = core.MainWindow("", no_first_launch_dialog=True)
    win.ffmpeg_bin = "ffmpeg"
    try:
        win.load_project(str(proj_a), False, copy.deepcopy(pj_a))

        class FakeInputDialog:
            def __init__(self, **_kwargs):
                class _Flag:
                    def isChecked(self):
                        return False

                class _Val:
                    def value(self):
                        return 0.0

                self.elements = {
                    "Use relative paths": _Flag(),
                    "Recurse the subdirectories": _Flag(),
                    "Visualize spectrogram": _Flag(),
                    "Visualize waveform": _Flag(),
                    "Media creation date as offset": _Flag(),
                    "Close behaviors between videos": _Flag(),
                    "Time offset (in seconds)": _Val(),
                    "Media scan sampling duration (in seconds)": _Val(),
                }

            def exec_(self):
                return 1

        with (
            patch.object(observation_operations.QFileDialog, "getExistingDirectory", return_value=str(media_dir)),
            patch.object(observation_operations.dialog, "Input_dialog", FakeInputDialog),
            patch.object(observation_operations.QMessageBox, "information"),
        ):
            observation_operations.create_observations(win)
            assert len(win._active_probe_queues) == 1
            win.close_project()
            assert win._active_probe_queues == []
            win.load_project(str(proj_b), False, copy.deepcopy(pj_b))

            done = False

            def _mark():
                nonlocal done
                done = True

            QTimer.singleShot(200, _mark)
            _run_loop_with_heartbeat(qapp, lambda: None, lambda: done)

        assert win.pj[cfg.OBSERVATIONS] == {}
        assert win.persistence.current_revision == 0
        assert win.projectChanged is False
    finally:
        win.persistence.shutdown()
        win.deleteLater()
        qapp.processEvents()


def test_f6_aggregated_csv_export_closes_all_worker_sqlite_connections_on_worker_thread(qapp, tmp_path, monkeypatch):
    gui_tid = threading.get_ident()
    orig_connect = sqlite3.connect
    records: list[dict] = []
    lock = threading.Lock()

    class TracingConnection(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._rec = {"open_tid": threading.get_ident(), "close_tid": None, "gc_tid": None}
            with lock:
                records.append(self._rec)

        def close(self):
            if self._rec["close_tid"] is None:
                self._rec["close_tid"] = threading.get_ident()
            return super().close()

        def __del__(self):
            if self._rec["close_tid"] is None:
                self._rec["gc_tid"] = threading.get_ident()

    def tracing_connect(*args, **kwargs):
        kwargs.setdefault("factory", TracingConnection)
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracing_connect)

    pj = _build_synthetic_50k_project(20)
    parameters = {
        cfg.SELECTED_SUBJECTS: ["subjA", "subjB"],
        cfg.SELECTED_BEHAVIORS: ["walk", "chirp"],
        "time": cfg.TIME_FULL_OBS,
        cfg.START_TIME: dec("0.000"),
        cfg.END_TIME: dec("100.000"),
    }
    out_csv = tmp_path / "agg_sqlite_close.csv"
    done_res: list = []
    err_res: list = []

    async_workers.run_in_thread_pool(
        export_events._compute_and_write_aggregated_events,
        async_workers.snapshot_project(pj, ["obs_50k"]),
        ["obs_50k"],
        copy.deepcopy(parameters),
        True,
        cfg.CSV_EXT,
        str(out_csv),
        str(tmp_path),
        {},
        on_finished=lambda r: done_res.append(r),
        on_error=lambda e: err_res.append(e),
    )
    _run_loop_with_heartbeat(qapp, lambda: None, lambda: bool(done_res or err_res))
    qapp.processEvents()
    gc.collect()

    assert err_res == []
    assert done_res == [[]]
    assert out_csv.is_file()
    assert len(records) >= 4
    for rec in records:
        assert rec["open_tid"] != gui_tid
        assert rec["close_tid"] == rec["open_tid"]
        assert rec["gc_tid"] is None
