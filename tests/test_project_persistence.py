"""Tests for Wave 3 Step 12: revision-tracked background atomic QSaveFile save & crash-recovery JSONL journal."""

from __future__ import annotations

import copy
import gc
import gzip
import json
import os
import signal
import subprocess
import sys
import threading
import time
import weakref
from decimal import Decimal as dec
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtCore import QEventLoop, QSaveFile, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QLabel, QListWidget, QWidget

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from boris import config as cfg
from boris import core, event_undo, image_overlay, project_functions, project_persistence
from boris import utilities as util

OBS_ID = "obs_1"


def _make_project(n_initial_events: int = 10, *, obs_type: str = cfg.LIVE) -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj[cfg.TIME_FORMAT] = cfg.S
    pj[cfg.PROJECT_NAME] = "persistence_test"
    pj[cfg.PROJECT_DESCRIPTION] = "initial description"
    pj[cfg.PROJECT_DATE] = "2026-12-14T10:00:00"
    pj[cfg.SUBJECTS] = {
        "0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "Alice", cfg.DESCRIPTION: ""},
        "1": {cfg.SUBJECT_KEY: "2", cfg.SUBJECT_NAME: "Bob", cfg.DESCRIPTION: ""},
    }
    pj[cfg.ETHOGRAM] = {
        "0": {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_KEY: "r",
            cfg.BEHAVIOR_CODE: "Rest",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
            cfg.COLOR: "",
        },
        "1": {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_KEY: "c",
            cfg.BEHAVIOR_CODE: "Call",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
            cfg.COLOR: "",
        },
    }
    events = []
    for i in range(n_initial_events):
        t = dec(f"{(i + 1):.3f}")
        if obs_type == cfg.IMAGES:
            events.append([dec("NaN") if i == 0 else t, "Alice", "Call", "", f"init_{i}", f"img_{i}.png", i + 1])
        else:
            events.append([t, "Alice" if i % 2 == 0 else "Bob", "Call", "", f"init_{i}"])
    obs_entry: dict = {
        cfg.TYPE: obs_type,
        "date": "2026-12-14T10:00:00",
        cfg.DESCRIPTION: "initial obs",
        cfg.TIME_OFFSET: dec("0.000"),
        cfg.EVENTS: events,
        cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
        cfg.INDEPENDENT_VARIABLES: {},
        cfg.FILE: [],
    }
    if obs_type == cfg.MEDIA:
        obs_entry[cfg.FILE] = {cfg.PLAYER1: []}
        obs_entry[cfg.MEDIA_INFO] = {cfg.LENGTH: {}, cfg.FPS: {}, cfg.MEDIA_INFO_OFFSET: {}, cfg.PLAYER_PLOT_DISPLAY: {}}
    pj[cfg.OBSERVATIONS] = {OBS_ID: obs_entry}
    return pj


def _write_initial_project(path: Path, pj: dict) -> None:
    project_functions.write_project_json(str(path), pj, 2)


def _open_window_with_project(path: Path, *, idle_ms: int = 30_000, max_delay_ms: int = 120_000) -> core.MainWindow:
    win = core.MainWindow("", no_first_launch_dialog=True)
    win.config_param[cfg.CHECK_PROJECT_INTEGRITY] = False
    win.persistence.idle_ms = idle_ms
    win.persistence.max_delay_ms = max_delay_ms
    _, changed, pj, _ = project_functions.open_project_json(str(path))
    win.load_project(str(path), changed, pj)
    win.observationId = OBS_ID
    win.playerType = pj[cfg.OBSERVATIONS][OBS_ID][cfg.TYPE]
    win.get_event_store(OBS_ID)
    return win


def _teardown_window(qapp, win: core.MainWindow) -> None:
    if getattr(win, "automaticBackupTimer", None) is not None:
        win.automaticBackupTimer.stop()
    if hasattr(win, "persistence"):
        win.persistence.shutdown()
    win.detach_event_store()
    win.deleteLater()
    qapp.processEvents()


def _apply_50_edits(win: core.MainWindow) -> None:
    """Apply exactly 50 authoritative mutations: 30 inserts, 10 edits (incl. sorted move), 5 deletes, 2 undo, 2 redo, 1 metadata."""
    store = win.get_event_store(OBS_ID)
    # 30 inserts (revisions 1..30)
    for i in range(30):
        t = dec(f"{20 + i * 0.5:.3f}")
        with event_undo.capture_deltas(win, store, f"insert_{i}"):
            store.insert([t, "Alice" if i % 2 == 0 else "Bob", "Call", f"m{i % 3}", f"ins_{i}"], keep_sorted=True)
    # 10 edits (revisions 31..40), including a sorted timestamp move at i == 9
    for i in range(10):
        idx = 5 + i
        row = list(store.events[idx])
        row[4] = f"edited_{i}"
        if i == 9:
            row[0] = dec("100.250")
        with event_undo.capture_deltas(win, store, f"edit_{i}"):
            store.replace(idx, row, keep_sorted=True)
    # 5 deletes (revisions 41..45)
    for i in range(5):
        with event_undo.capture_deltas(win, store, f"delete_{i}"):
            store.delete_indices([2])
    # 2 undos + 2 redos (revisions 46..49)
    win.undo_stack.undo()
    win.undo_stack.undo()
    win.undo_stack.redo()
    win.undo_stack.redo()
    # 1 metadata edit (revision 50)
    win.pj[cfg.PROJECT_DESCRIPTION] = "updated after 50 edits"
    win.pj[cfg.SUBJECTS]["2"] = {cfg.SUBJECT_KEY: "3", cfg.SUBJECT_NAME: "Charlie", cfg.DESCRIPTION: "added"}
    win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.TIME_OFFSET] = dec("2.500")
    win.project_changed()


def _apply_5_concurrent_edits(win: core.MainWindow) -> None:
    """Apply exactly 5 more authoritative mutations (revisions 51..55): 4 inserts + 1 metadata edit."""
    store = win.get_event_store(OBS_ID)
    for i in range(4):
        t = dec(f"{200 + i * 1.25:.3f}")
        with event_undo.capture_deltas(win, store, f"concurrent_{i}"):
            store.insert([t, "Charlie", "Call", "conc", f"conc_{i}"], keep_sorted=True)
    win.pj[cfg.PROJECT_DESCRIPTION] = "updated after 55 edits"
    win.project_changed()


def _normalize_for_compare(pj: dict) -> dict:
    """Round-trip through canonical JSON + convert_time_to_decimal to match disk-loaded representation."""
    raw = json.dumps(pj, default=util.decimal_default)
    return util.convert_time_to_decimal(json.loads(raw))


def _assert_projects_equal(actual: dict, expected: dict) -> None:
    from tests.test_boris_interchange import assert_canonical_equal

    assert_canonical_equal(_normalize_for_compare(actual), _normalize_for_compare(expected))


# ---------------------------------------------------------------------------
# Subprocess driver for real SIGKILL fault tests
# ---------------------------------------------------------------------------


def _run_sigkill_worker(scenario: str, proj_path_str: str, expected_out_str: str) -> None:
    from PySide6.QtWidgets import QApplication

    app = QApplication([])
    proj_path = Path(proj_path_str)
    expected_out = Path(expected_out_str)
    win = _open_window_with_project(proj_path, idle_ms=600_000, max_delay_ms=600_000)

    _apply_50_edits(win)
    assert win.persistence.current_revision == 50, f"expected rev 50, got {win.persistence.current_revision}"
    assert win.persistence.journal.wait_acknowledged(50, timeout_s=15.0)

    if scenario == "before_save":
        expected_out.write_text(project_persistence.dumps_journal(win.pj), encoding="utf-8")
        print("READY", flush=True)
        while True:
            time.sleep(0.5)

    if scenario in ("during_write", "during_write_concurrent"):
        partial_written = threading.Event()
        block_forever = threading.Event()

        class PausingQSaveFile(QSaveFile):
            def write(self, data):
                raw = bytes(data)
                half = max(1, len(raw) // 2)
                written = super().write(raw[:half])
                self.flush()
                partial_written.set()
                block_forever.wait()
                return written

        win.persistence.save_file_cls = PausingQSaveFile
        assert win.save_project_json(str(proj_path)) == 0
        assert partial_written.wait(timeout=10.0), "worker did not reach partial QSaveFile write"

        if scenario == "during_write_concurrent":
            _apply_5_concurrent_edits(win)
            assert win.persistence.current_revision == 55
            assert win.persistence.journal.wait_acknowledged(55, timeout_s=15.0)

        expected_out.write_text(project_persistence.dumps_journal(win.pj), encoding="utf-8")
        print("READY", flush=True)
        while True:
            time.sleep(0.5)

    if scenario == "after_commit_concurrent":
        committed = threading.Event()
        block_before_retire = threading.Event()

        def _after_commit(_rev: int) -> None:
            committed.set()
            block_before_retire.wait()

        win.persistence.after_commit_hook = _after_commit
        assert win.save_project_json(str(proj_path)) == 0
        assert committed.wait(timeout=10.0), "worker did not reach post-commit hook"

        _apply_5_concurrent_edits(win)
        assert win.persistence.current_revision == 55
        assert win.persistence.journal.wait_acknowledged(55, timeout_s=15.0)
        expected_out.write_text(project_persistence.dumps_journal(win.pj), encoding="utf-8")
        print("READY", flush=True)
        while True:
            time.sleep(0.5)

    if scenario == "after_commit":
        assert win.save_project_json(str(proj_path)) == 0
        ok, err = win.persistence.flush_and_wait(timeout_s=15.0)
        assert ok, f"flush failed: {err}"
        expected_out.write_text(project_persistence.dumps_journal(win.pj), encoding="utf-8")
        print("READY", flush=True)
        while True:
            time.sleep(0.5)

    del app
    raise SystemExit(2)


# ---------------------------------------------------------------------------
# Unit & Contract Tests
# ---------------------------------------------------------------------------


def test_monotonic_revision_and_journal_records_for_events_and_metadata(qapp, tmp_path: Path):
    proj_path = tmp_path / "mono.boris"
    _write_initial_project(proj_path, _make_project(4))
    win = _open_window_with_project(proj_path)
    try:
        assert win.persistence.current_revision == 0
        store = win.get_event_store(OBS_ID)

        with event_undo.capture_deltas(win, store, "insert"):
            idx = store.insert([dec("5.500"), "Alice", "Call", "", "added"], keep_sorted=True)
        assert win.persistence.current_revision == 1

        with event_undo.capture_deltas(win, store, "edit"):
            row = list(store.events[idx])
            row[4] = "edited"
            store.replace(idx, row)
        assert win.persistence.current_revision == 2

        with event_undo.capture_deltas(win, store, "delete"):
            store.delete_indices([0])
        assert win.persistence.current_revision == 3

        win.undo_stack.undo()
        assert win.persistence.current_revision == 4
        win.undo_stack.redo()
        assert win.persistence.current_revision == 5

        win.pj[cfg.ETHOGRAM]["2"] = {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_KEY: "x",
            cfg.BEHAVIOR_CODE: "Extra",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
            cfg.COLOR: "",
        }
        win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.TIME_OFFSET] = dec("1.250")
        win.project_changed()
        assert win.persistence.current_revision == 6
        assert win.persistence.journal.wait_acknowledged(6, timeout_s=10.0)

        jpath = win.persistence.journal.journal_path()
        assert jpath.is_file()
        lines = [project_persistence.loads_journal(ln) for ln in jpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert [r["revision"] for r in lines] == [1, 2, 3, 4, 5, 6]
        assert [r["kind"] for r in lines] == [
            "event_insert",
            "event_replace",
            "event_delete",
            "event_insert",
            "event_delete",
            "metadata",
        ]
        # Metadata record must omit existing observation event lists to stay compact
        assert "new_obs_events" not in lines[-1]["delta"]
        assert cfg.EVENTS not in lines[-1]["delta"]["observations_meta"][OBS_ID]
    finally:
        _teardown_window(qapp, win)


def test_concurrent_edits_during_inflight_save_keep_dirty_and_retire_only_committed(qapp, tmp_path: Path):
    proj_path = tmp_path / "concurrent.boris"
    _write_initial_project(proj_path, _make_project(10))
    win = _open_window_with_project(proj_path)
    try:
        _apply_50_edits(win)
        assert win.persistence.current_revision == 50

        entered_write = threading.Event()
        release_write = threading.Event()

        class BlockingQSaveFile(QSaveFile):
            def write(self, data):
                entered_write.set()
                assert release_write.wait(timeout=10.0)
                return super().write(data)

        win.persistence.save_file_cls = BlockingQSaveFile
        assert win.save_project_json(str(proj_path)) == 0
        assert entered_write.wait(timeout=10.0)

        # Perform edits 51..55 while rev 50 save is in flight
        _apply_5_concurrent_edits(win)
        assert win.persistence.current_revision == 55

        # Release rev 50 commit and wait for it to complete
        release_write.set()
        assert win.persistence.flush_and_wait(timeout_s=10.0) == (True, "")
        qapp.processEvents()

        # Dirty flag MUST stay True; saved_revision == 50 < current_revision == 55
        assert win.persistence.saved_revision == 50
        assert win.persistence.current_revision == 55
        assert win.projectChanged is True

        # Journal MUST have retired 1..50 and retained ONLY 51..55
        jpath = win.persistence.journal.journal_path()
        assert jpath.is_file()
        remaining = [project_persistence.loads_journal(ln) for ln in jpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert [r["revision"] for r in remaining] == [51, 52, 53, 54, 55]

        # Second save commits rev 55, clears projectChanged, marks undo clean, and removes journal
        win.persistence.save_file_cls = QSaveFile
        assert win.save_project_json(str(proj_path)) == 0
        assert win.persistence.flush_and_wait(timeout_s=10.0) == (True, "")
        qapp.processEvents()

        assert win.persistence.saved_revision == 55
        assert win.projectChanged is False
        assert win.undo_stack.isClean()
        assert not jpath.exists()
    finally:
        _teardown_window(qapp, win)


def test_commit_barriers_save_as_and_close_and_close_cancel(qapp, tmp_path: Path):
    proj_a = tmp_path / "proj_a.boris"
    proj_b = tmp_path / "proj_b.boris"
    _write_initial_project(proj_a, _make_project(5))
    win = _open_window_with_project(proj_a)
    try:
        entered = threading.Event()
        release = threading.Event()

        class SlowQSaveFile(QSaveFile):
            def write(self, data):
                entered.set()
                release.wait(timeout=5.0)
                return super().write(data)

        store = win.get_event_store(OBS_ID)
        with event_undo.capture_deltas(win, store, "ins1"):
            store.insert([dec("15.000"), "Alice", "Call", "", "before_save_as"], keep_sorted=True)

        win.persistence.save_file_cls = SlowQSaveFile
        assert win.save_project_json(str(proj_a)) == 0
        assert entered.wait(timeout=5.0)

        # Release shortly after Save As starts waiting on the barrier
        threading.Timer(0.05, release.set).start()

        with (
            patch.object(win, "_resolve_save_path", return_value=str(proj_b)),
            patch.object(win, "check_project_integrity_open_save"),
        ):
            win.persistence.save_file_cls = QSaveFile
            res = win.save_project_as_activated()

        assert res is None
        assert win.projectFileName == str(proj_b)
        assert win.persistence.project_id == project_persistence.project_id_for_path(str(proj_b))
        assert proj_b.is_file()
        assert not win.persistence.journal.journal_path(project_persistence.project_id_for_path(str(proj_a))).exists()

        # Modify again, then test closeEvent Cancel returns early without clearing undo stack / event store
        with event_undo.capture_deltas(win, store, "ins2"):
            store.insert([dec("16.000"), "Bob", "Call", "", "after_save_as"], keep_sorted=True)
        assert win.projectChanged is True
        win.observationId = ""
        ev = QCloseEvent()
        with patch.object(core.dialog, "MessageDialog", return_value=cfg.CANCEL):
            win.closeEvent(ev)
        assert not ev.isAccepted()
        assert win.event_store is not None
        assert win.undo_stack.count() > 0

        # Now accept Close with Save -> commits cleanly via barrier
        ev2 = QCloseEvent()
        with (
            patch.object(core.dialog, "MessageDialog", return_value=cfg.SAVE),
            patch.object(core.config_file, "save"),
        ):
            win.closeEvent(ev2)
        assert ev2.isAccepted()
        _, _, reloaded, _ = project_functions.open_project_json(str(proj_b))
        assert any(r[4] == "after_save_as" for r in reloaded[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS])
    finally:
        _teardown_window(qapp, win)


def test_debounced_autosave_triggers_non_modally(qapp, tmp_path: Path):
    proj_path = tmp_path / "autosave.boris"
    _write_initial_project(proj_path, _make_project(3))
    win = _open_window_with_project(proj_path, idle_ms=80, max_delay_ms=250)
    try:
        store = win.get_event_store(OBS_ID)
        with event_undo.capture_deltas(win, store, "ins"):
            store.insert([dec("9.000"), "Alice", "Call", "", "auto_saved_event"], keep_sorted=True)
        assert win.projectChanged is True

        loop = QEventLoop()
        win.persistence.save_completed.connect(lambda *_: loop.quit())
        QTimer.singleShot(3000, loop.quit)
        loop.exec()
        qapp.processEvents()

        assert win.persistence.saved_revision == win.persistence.current_revision == 1
        assert win.projectChanged is False
        _, _, reloaded, _ = project_functions.open_project_json(str(proj_path))
        assert any(r[4] == "auto_saved_event" for r in reloaded[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS])
    finally:
        _teardown_window(qapp, win)


def test_boris_sync_save_rollback_flag(qapp, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BORIS_SYNC_SAVE", "1")
    proj_path = tmp_path / "sync_rollback.boris"
    _write_initial_project(proj_path, _make_project(2))
    win = _open_window_with_project(proj_path)
    try:
        store = win.get_event_store(OBS_ID)
        with event_undo.capture_deltas(win, store, "ins"):
            store.insert([dec("7.500"), "Alice", "Call", "", "sync_flag"], keep_sorted=True)
        # No journal created under BORIS_SYNC_SAVE=1
        assert not win.persistence.journal.journal_path().exists()
        assert win.save_project_json(str(proj_path)) == 0
        # Synchronous completion without waiting on worker thread
        assert win.persistence._worker_thread is None
        assert win.projectChanged is False
        assert win.undo_stack.isClean()
        _, _, reloaded, _ = project_functions.open_project_json(str(proj_path))
        assert any(r[4] == "sync_flag" for r in reloaded[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS])
    finally:
        _teardown_window(qapp, win)


@pytest.mark.parametrize("golden_name", ["canonical_images_v86.boris", "canonical_media_live.boris"])
@pytest.mark.parametrize("suffix", [".boris", ".boris.gz"])
def test_canonical_interchange_zero_extra_keys_and_images_nan(qapp, tmp_path: Path, golden_name: str, suffix: str):
    from tests.test_boris_interchange import INTERCHANGE_DIR, assert_canonical_equal

    golden_path = INTERCHANGE_DIR / golden_name
    _, _, golden_pj, _ = project_functions.open_project_json(str(golden_path))
    target = tmp_path / f"{golden_path.stem}{suffix}"
    _write_initial_project(target, copy.deepcopy(golden_pj))

    win = core.MainWindow("", no_first_launch_dialog=True)
    win.config_param[cfg.CHECK_PROJECT_INTEGRITY] = False
    win.config_param[cfg.PROJECT_FILE_INDENTATION] = 2
    try:
        _, changed, loaded_pj, _ = project_functions.open_project_json(str(target))
        win.load_project(str(target), changed, loaded_pj)
        assert win.save_project_json(str(target)) == 0
        assert win.persistence.flush_and_wait() == (True, "")

        raw = target.read_bytes()
        text = gzip.decompress(raw).decode("utf-8") if suffix.endswith(".gz") else raw.decode("utf-8")
        assert json.loads(text).keys() == json.loads(golden_path.read_text(encoding="utf-8")).keys()
        _, reloaded_changed, reloaded_pj, msg = project_functions.open_project_json(str(target))
        assert reloaded_changed is False and msg == ""
        assert_canonical_equal(reloaded_pj, golden_pj)
    finally:
        _teardown_window(qapp, win)


def test_external_modification_detected_and_not_blindly_replayed(qapp, tmp_path: Path):
    proj_path = tmp_path / "external.boris"
    _write_initial_project(proj_path, _make_project(3))
    win = _open_window_with_project(proj_path)
    try:
        store = win.get_event_store(OBS_ID)
        with event_undo.capture_deltas(win, store, "ins"):
            store.insert([dec("9.000"), "Alice", "Call", "", "unmerged_local"], keep_sorted=True)
        win.persistence.journal.close()

        # Simulate external edit in upstream BORIS
        _, _, ext_pj, _ = project_functions.open_project_json(str(proj_path))
        ext_pj[cfg.PROJECT_DESCRIPTION] = "edited externally in upstream BORIS"
        project_functions.write_project_json(str(proj_path), ext_pj, 2)

        plan = project_persistence.inspect_recovery(str(proj_path), ext_pj)
        assert plan is not None
        assert plan.external_modification is True
        assert plan.has_pending is False

        before = copy.deepcopy(ext_pj)
        project_persistence.apply_recovery(ext_pj, plan)
        _assert_projects_equal(ext_pj, before)
    finally:
        _teardown_window(qapp, win)


def test_truncated_trailing_jsonl_line_resilience_and_duplicate_idempotency(qapp, tmp_path: Path):
    proj_path = tmp_path / "truncated.boris"
    _write_initial_project(proj_path, _make_project(2))
    win = _open_window_with_project(proj_path)
    try:
        store = win.get_event_store(OBS_ID)
        for i in range(3):
            with event_undo.capture_deltas(win, store, f"ins_{i}"):
                store.insert([dec(f"{10 + i}.000"), "Alice", "Call", "", f"ok_{i}"], keep_sorted=True)
        expected = copy.deepcopy(win.pj)
        jpath = win.persistence.journal.journal_path()
        win.persistence.journal.close()

        # Append a duplicate of line 1 AND a half-written truncated JSON line (simulated mid-write SIGKILL)
        existing_lines = jpath.read_text(encoding="utf-8").splitlines()
        jpath.write_text("\n".join([*existing_lines, existing_lines[0], '{"project_id": "trunc']), encoding="utf-8")

        _, _, loaded, _ = project_functions.open_project_json(str(proj_path))
        plan = project_persistence.inspect_recovery(str(proj_path), loaded)
        assert plan is not None
        assert plan.corrupted_tail_lines == 1
        assert [r["revision"] for r in plan.records] == [1, 2, 3]

        applied_rev = project_persistence.apply_recovery(loaded, plan)
        assert applied_rev == 3
        _assert_projects_equal(loaded, expected)
    finally:
        _teardown_window(qapp, win)


def test_audit_gap_fixes_integrity_overlay_bcm_and_fsync_latency(qapp, tmp_path: Path):
    proj_path = tmp_path / "audit_fixes.boris"
    pj = _make_project(2, obs_type=cfg.MEDIA)
    pj[cfg.OBSERVATIONS][OBS_ID][cfg.MEDIA_INFO][cfg.OVERLAY] = {"1": {"file name": "a.png"}}
    pj[cfg.BEHAVIORS_CODING_MAP] = [{"name": "map1", "areas": {}}]
    _write_initial_project(proj_path, pj)
    win = _open_window_with_project(proj_path)
    try:
        # 1. check_project_integrity_open_save must NOT be bypassed when automatic_backup > 0
        win.config_param["automatic_backup"] = 5
        win.config_param[cfg.CHECK_PROJECT_INTEGRITY] = True
        with patch.object(core.project_functions, "check_project_integrity", return_value="") as chk:
            win.check_project_integrity_open_save()
            chk.assert_called_once()

        # 2. remove_image_overlay marks project changed and bumps revision
        rev_before = win.persistence.current_revision
        win.overlays = {}
        image_overlay.remove_image_overlay(win)
        assert win.persistence.current_revision == rev_before + 1
        assert win.projectChanged is True

        # 3. Replacing an existing behavior coding map marks project changed and bumps revision
        rev_before = win.persistence.current_revision
        with patch.object(core.dialog, "MessageDialog", return_value="Replace the coding map"):
            win.behaviors_coding_map_creator_signal_addtoproject({"name": "map1", "areas": {"1": {"code": "Call"}}})
        assert win.persistence.current_revision == rev_before + 1

        # 4. Measure 50 single-record fsync appends (non-blocking on GUI thread, fsynced off-thread)
        store = win.get_event_store(OBS_ID)
        t_gui = time.perf_counter()
        for i in range(50):
            store.insert([dec(f"{30 + i}.000"), "Alice", "Call", "", f"lat_{i}", 0], keep_sorted=True)
        gui_ms = (time.perf_counter() - t_gui) * 1000.0
        assert gui_ms < 200.0, f"50 GUI inserts should not block on fsync (took {gui_ms:.1f} ms)"
        assert win.persistence.journal.wait_acknowledged(win.persistence.current_revision, timeout_s=15.0)
        stats = win.persistence.journal.fsync_stats()
        assert stats["count"] >= 50
        assert stats["median_ms"] > 0.0
        assert stats["p95_ms"] >= stats["median_ms"]

        # 5. Startup recovery UI helper: Recover / Discard / External modification
        win.persistence.journal.close()
        _, _, fresh_pj, _ = project_functions.open_project_json(str(proj_path))
        with patch.object(core.dialog, "MessageDialog", return_value="Recover"):
            recovered, rec_rev, loaded_rev = win._maybe_recover_project(str(proj_path), fresh_pj)
        assert recovered is True
        assert loaded_rev == 0
        assert rec_rev == win.persistence.current_revision
        assert len(fresh_pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) == 52

        _, _, fresh_pj2, _ = project_functions.open_project_json(str(proj_path))
        with patch.object(core.dialog, "MessageDialog", return_value=cfg.DISCARD):
            recovered2, _, _ = win._maybe_recover_project(str(proj_path), fresh_pj2)
        assert recovered2 is False
        assert not win.persistence.journal.journal_path().exists()
    finally:
        _teardown_window(qapp, win)


def test_f1_journal_io_error_never_acknowledges_failed_writes(qapp, tmp_path: Path, monkeypatch):
    proj_path = tmp_path / "f1_io_fail.boris"
    _write_initial_project(proj_path, _make_project(2))
    win = _open_window_with_project(proj_path)
    try:
        orig_fsync = os.fsync
        calls = {"n": 0}

        def fail_first_manifest_fsync(fd):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("manifest fsync failed")
            return orig_fsync(fd)

        monkeypatch.setattr(os, "fsync", fail_first_manifest_fsync)
        store = win.get_event_store(OBS_ID)
        store.insert([dec("11.000"), "Alice", "Call", "", "e1"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is False
        assert win.persistence.journal.acknowledged_revision == 0
        assert not win.persistence.journal.journal_path().exists()
        assert win.persistence.journal.last_io_error is not None
        ok, err = win.persistence.flush_and_wait()
        assert ok is False and "manifest fsync failed" in err

        # Reset on clean project, allow rev 1 to succeed, fail rev 2 record fsync
        monkeypatch.setattr(os, "fsync", orig_fsync)
        proj_path2 = tmp_path / "f1_io_fail2.boris"
        _write_initial_project(proj_path2, _make_project(2))
        win.load_project(str(proj_path2), False, _make_project(2))
        store2 = win.get_event_store(OBS_ID)
        calls2 = {"n": 0}

        def fail_second_record_fsync(fd):
            calls2["n"] += 1
            if calls2["n"] == 3:  # 1=meta, 2=rec1, 3=rec2
                raise OSError("record2 fsync failed")
            return orig_fsync(fd)

        monkeypatch.setattr(os, "fsync", fail_second_record_fsync)
        store2.insert([dec("12.000"), "Alice", "Call", "", "ok1"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True
        store2.insert([dec("13.000"), "Alice", "Call", "", "bad2"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(2, timeout_s=5.0) is False
        assert win.persistence.journal.acknowledged_revision == 1
        assert win.persistence.journal.fsync_stats()["count"] == 1
        ok2, err2 = win.persistence.flush_and_wait()
        assert ok2 is False and "record2 fsync failed" in err2
        monkeypatch.setattr(os, "fsync", orig_fsync)
    finally:
        _teardown_window(qapp, win)


def test_f2_truncated_tail_does_not_swallow_next_acknowledged_edit(qapp, tmp_path: Path):
    proj_path = tmp_path / "f2_trunc.boris"
    _write_initial_project(proj_path, _make_project(2))
    win = _open_window_with_project(proj_path)
    try:
        store = win.get_event_store(OBS_ID)
        store.insert([dec("11.000"), "Alice", "Call", "", "rev1"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True
        jpath = win.persistence.journal.journal_path()
        win.persistence.journal.close()

        with open(jpath, "ab") as fh:
            fh.write(b'{"project_id":"trunc","revision":999,"partial":')

        _, _, recovered_pj, _ = project_functions.open_project_json(str(proj_path))
        with patch.object(core.dialog, "MessageDialog", return_value="Recover"):
            rec, rec_rev, loaded_rev = win._maybe_recover_project(str(proj_path), recovered_pj)
        assert rec is True and rec_rev == 1 and loaded_rev == 0
        win.load_project(str(proj_path), True, recovered_pj, recovered_revision=rec_rev, loaded_revision=loaded_rev)
        store2 = win.get_event_store(OBS_ID)
        store2.insert([dec("12.000"), "Bob", "Call", "", "rev2"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(2, timeout_s=5.0) is True
        win.persistence.journal.close()

        _, _, fresh, _ = project_functions.open_project_json(str(proj_path))
        plan = project_persistence.inspect_recovery(str(proj_path), fresh)
        assert plan is not None and plan.has_pending
        assert [r["revision"] for r in plan.records] == [1, 2]
        assert plan.corrupted_tail_lines == 1
        assert project_persistence.apply_recovery(fresh, plan) == 2
        comments = [r[4] for r in fresh[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]]
        assert "rev1" in comments and "rev2" in comments
    finally:
        _teardown_window(qapp, win)


def test_f3_keep_journal_archives_and_rollback_hash_blocks_disjoint_replay(qapp, tmp_path: Path):
    # (a) Keep journal archives old journal and starts clean revision history
    proj_path = tmp_path / "f3_keep.boris"
    _write_initial_project(proj_path, _make_project(2))
    win = _open_window_with_project(proj_path)
    try:
        pid = win.persistence.project_id
        store = win.get_event_store(OBS_ID)
        store.insert([dec("11.000"), "Alice", "Call", "", "stale_row"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True
        win.persistence.journal.close()

        # Externally modify file on disk
        ext_pj = _make_project(2)
        ext_pj[cfg.PROJECT_DESCRIPTION] = "external edit"
        _write_initial_project(proj_path, ext_pj)

        _, _, loaded, _ = project_functions.open_project_json(str(proj_path))
        with patch.object(core.dialog, "MessageDialog", return_value="Keep journal"):
            rec, _, _ = win._maybe_recover_project(str(proj_path), loaded)
        assert rec is False
        kept_files = list(project_persistence.journal_dir().glob(f"{pid}.kept-*.jsonl"))
        assert len(kept_files) == 1
        assert "stale_row" in kept_files[0].read_text(encoding="utf-8")
        assert not win.persistence.journal.journal_path(pid).exists()

        win.load_project(str(proj_path), False, loaded)
        store2 = win.get_event_store(OBS_ID)
        store2.insert([dec("12.000"), "Bob", "Call", "", "fresh_row"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True
        win.persistence.journal.close()

        _, _, fresh, _ = project_functions.open_project_json(str(proj_path))
        plan = project_persistence.inspect_recovery(str(proj_path), fresh)
        assert plan is not None and plan.has_pending
        project_persistence.apply_recovery(fresh, plan)
        comments = [r[4] for r in fresh[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]]
        assert "fresh_row" in comments and "stale_row" not in comments

        # (b) Rolling back to an earlier known hash after rev 1 retirement must flag external_modification
        proj_rb = tmp_path / "f3_rollback.boris"
        _write_initial_project(proj_rb, _make_project(2))
        orig_bytes = proj_rb.read_bytes()
        win.load_project(str(proj_rb), False, _make_project(2))
        st_rb = win.get_event_store(OBS_ID)
        st_rb.insert([dec("15.000"), "Alice", "Call", "", "committed_r1"], keep_sorted=True)
        assert win.save_project_json(str(proj_rb), wait=True) == 0
        st_rb.insert([dec("16.000"), "Bob", "Call", "", "pending_r2"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(2, timeout_s=5.0) is True
        win.persistence.journal.close()

        proj_rb.write_bytes(orig_bytes)
        plan_rb = project_persistence.inspect_recovery(str(proj_rb))
        assert plan_rb is not None
        assert plan_rb.external_modification is True
        assert plan_rb.has_pending is False
    finally:
        _teardown_window(qapp, win)


def test_f7_behavior_filter_metadata_recorded_and_replayed(qapp, tmp_path: Path):
    proj_path = tmp_path / "f7_filter.boris"
    _write_initial_project(proj_path, _make_project(2))
    win = _open_window_with_project(proj_path)
    try:
        win.observationId = OBS_ID

        class FakeParamPanel:
            def __init__(self):
                self.selectedBehaviors = ["Call"]
                for name in ("lwSubjects", "pbSelectAllSubjects", "pbUnselectAllSubjects", "pbReverseSubjectsSelection",
                             "lbSubjects", "cbIncludeModifiers", "cbExcludeBehaviors", "frm_time", "frm_time_bin_size"):
                    setattr(self, name, QWidget())
                self.lwBehaviors = QListWidget()
                self.lbBehaviors = QLabel()

            def setWindowTitle(self, _t):
                pass

            def resize(self, *_a):
                pass

            def move(self, *_a):
                pass

            def geometry(self):
                return QWidget().geometry()

            def exec_(self):
                return 1

        with (
            patch.object(core.param_panel, "Param_panel", FakeParamPanel),
            patch.object(core.gui_utilities, "restore_geometry"),
            patch.object(core.gui_utilities, "save_geometry"),
        ):
            win.filter_behaviors(table=cfg.ETHOGRAM, behavior_type=cfg.STATE_EVENT_TYPES + cfg.POINT_EVENT_TYPES)

        assert win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.FILTERED_BEHAVIORS] == ["Call"]
        assert win.persistence.journal.wait_acknowledged(win.persistence.current_revision, timeout_s=5.0) is True
        win.persistence.journal.close()

        _, _, fresh, _ = project_functions.open_project_json(str(proj_path))
        plan = project_persistence.inspect_recovery(str(proj_path), fresh)
        assert plan is not None and plan.has_pending
        project_persistence.apply_recovery(fresh, plan)
        assert fresh[cfg.OBSERVATIONS][OBS_ID][cfg.FILTERED_BEHAVIORS] == ["Call"]
    finally:
        _teardown_window(qapp, win)


def test_f8_inactive_store_detached_on_rebind_and_garbage_collected(qapp, tmp_path: Path):
    proj_a = tmp_path / "f8_a.boris"
    proj_b = tmp_path / "f8_b.boris"
    pj_a = _make_project(2)
    pj_a[cfg.OBSERVATIONS]["obs_2"] = copy.deepcopy(pj_a[cfg.OBSERVATIONS][OBS_ID])
    _write_initial_project(proj_a, pj_a)
    _write_initial_project(proj_b, _make_project(1))
    win = _open_window_with_project(proj_a)
    try:
        # Inactive store must be garbage-collected when local ref is dropped
        inactive = win.get_event_store("obs_2")
        ref = weakref.ref(inactive)
        del inactive
        gc.collect()
        assert ref() is None

        # Held inactive store must NOT dirty a rebound project
        held = win.get_event_store("obs_2")
        win.load_project(str(proj_b), False, _make_project(1))
        assert win.persistence.current_revision == 0
        held.insert([dec("99.000"), "Alice", "Call", "", "ghost"], keep_sorted=True)
        assert win.persistence.current_revision == 0
        assert win.projectChanged is False
    finally:
        _teardown_window(qapp, win)


def test_f9_f10_undo_dirty_revision_rule_and_close_cancel_and_discard(qapp, tmp_path: Path):
    proj_path = tmp_path / "f9_f10.boris"
    _write_initial_project(proj_path, _make_project(2))
    win = _open_window_with_project(proj_path)
    try:
        win.observationId = OBS_ID
        win.playerType = cfg.LIVE
        store = win.get_event_store(OBS_ID)
        with event_undo.capture_deltas(win, store, "ins"):
            store.insert([dec("11.000"), "Alice", "Call", "", "u1"], keep_sorted=True)
        assert win.persistence.current_revision == 1
        assert win.projectChanged is True

        # F9: Undo back to clean stack still keeps projectChanged=True because saved_revision(0) != current_revision(2)
        win.undo_stack.undo()
        assert win.undo_stack.isClean() is True
        assert win.persistence.saved_revision == 0 and win.persistence.current_revision == 2
        assert win.projectChanged is True

        # F10: closeEvent Cancel preserves active observation, EventStore, and undo stack
        win.undo_stack.redo()
        assert win.undo_stack.count() == 1
        ev_cancel = QCloseEvent()
        with patch.object(core.dialog, "MessageDialog", return_value=cfg.CANCEL):
            win.closeEvent(ev_cancel)
        assert not ev_cancel.isAccepted()
        assert win.observationId == OBS_ID
        assert win.event_store is store
        assert win.undo_stack.count() == 1

        # Discard on closeEvent removes unmerged journal so reopen does not re-offer discarded edits
        assert win.persistence.journal.wait_acknowledged(win.persistence.current_revision, timeout_s=5.0) is True
        ev_discard = QCloseEvent()
        with (
            patch.object(core.dialog, "MessageDialog", return_value=cfg.DISCARD),
            patch.object(core.config_file, "save"),
        ):
            win.closeEvent(ev_discard)
        assert ev_discard.isAccepted()
        assert project_persistence.inspect_recovery(str(proj_path)) is None
    finally:
        _teardown_window(qapp, win)


def test_f11_failed_barrier_blocks_switch_and_stale_completion_ignored(qapp, tmp_path: Path, monkeypatch):
    proj_a = tmp_path / "f11_a.boris"
    _write_initial_project(proj_a, _make_project(2))
    win = _open_window_with_project(proj_a)
    try:
        entered = threading.Event()
        release = threading.Event()

        class BlockedQSaveFile(QSaveFile):
            def write(self, data):
                entered.set()
                release.wait(timeout=5.0)
                return super().write(data)

        store = win.get_event_store(OBS_ID)
        store.insert([dec("11.000"), "Alice", "Call", "", "slow_save"], keep_sorted=True)
        win.persistence.save_file_cls = BlockedQSaveFile
        assert win.save_project_json(str(proj_a)) == 0
        assert entered.wait(timeout=5.0)

        # Shorten barrier timeout so flush_and_wait fails -> close_project must abort without unbinding
        orig_flush = win.persistence.flush_and_wait
        monkeypatch.setattr(win.persistence, "flush_and_wait", lambda timeout_s=0.01: orig_flush(timeout_s=0.01))
        win.observationId = ""
        win.projectChanged = False
        win.close_project()
        assert win.project is True
        assert win.projectFileName == str(proj_a)

        # Even if rebind happens forcefully, stale completion from gen 1 must not mutate gen 2
        win.persistence.bind_project("", copy.deepcopy(cfg.EMPTY_PROJECT))
        assert win.persistence.base_file_sha256 is None
        assert win.persistence.saved_revision == 0
        release.set()
        monkeypatch.setattr(win.persistence, "flush_and_wait", orig_flush)
        assert win.persistence.flush_and_wait() == (True, "")
        qapp.processEvents()
        assert win.persistence.base_file_sha256 is None
        assert win.persistence.saved_revision == 0
    finally:
        release.set()
        _teardown_window(qapp, win)


def test_f12_save_as_preserves_destination_unmerged_journal(qapp, tmp_path: Path):
    proj_a = tmp_path / "f12_src.boris"
    proj_b = tmp_path / "f12_dst.boris"
    _write_initial_project(proj_a, _make_project(2))
    _write_initial_project(proj_b, _make_project(2))
    win = _open_window_with_project(proj_b)
    try:
        pid_b = win.persistence.project_id
        st_b = win.get_event_store(OBS_ID)
        for i in range(3):
            st_b.insert([dec(f"{20 + i}.000"), "Bob", "Call", "", f"dst_unmerged_{i}"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(3, timeout_s=5.0) is True
        win.persistence.journal.close()

        # Switch to proj_a, make 1 edit, and Save As over proj_b
        win.load_project(str(proj_a), False, _make_project(2))
        st_a = win.get_event_store(OBS_ID)
        st_a.insert([dec("15.000"), "Alice", "Call", "", "src_edit"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True

        with (
            patch.object(win, "_resolve_save_path", return_value=str(proj_b)),
            patch.object(win, "check_project_integrity_open_save"),
        ):
            assert win.save_project_as_activated() is None

        replaced = list(project_persistence.journal_dir().glob(f"{pid_b}.replaced-*.jsonl"))
        assert len(replaced) == 1
        preserved_text = replaced[0].read_text(encoding="utf-8")
        for i in range(3):
            assert f"dst_unmerged_{i}" in preserved_text
    finally:
        _teardown_window(qapp, win)


def test_f13_opaque_dec_tag_metadata_and_sync_mode_bypass(qapp, tmp_path: Path, monkeypatch):
    proj_path = tmp_path / "f13_opaque.boris"
    _write_initial_project(proj_path, _make_project(2))
    win = _open_window_with_project(proj_path)
    try:
        opaque = {
            "raw_dec_tag": {"__dec__": "raw"},
            "num_dec_tag": {"__dec__": "1.5"},
            "boris_raw": {"__boris_dec__": "raw"},
            "boris_num": {"__boris_dec__": "1.5"},
            "esc_collision": {"__dec_esc__": ["__dec__", "x"]},
            "nested_real_dec": {"__dec__": dec("2.250")},
        }
        win.pj["custom_opaque_meta"] = copy.deepcopy(opaque)
        win.project_changed()
        assert win.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True
        win.persistence.journal.close()

        _, _, fresh, _ = project_functions.open_project_json(str(proj_path))
        plan = project_persistence.inspect_recovery(str(proj_path), fresh)
        assert plan is not None and plan.has_pending
        project_persistence.apply_recovery(fresh, plan)
        assert fresh["custom_opaque_meta"] == opaque
        assert isinstance(fresh["custom_opaque_meta"]["nested_real_dec"]["__dec__"], dec)
        assert isinstance(fresh["custom_opaque_meta"]["num_dec_tag"], dict)

        # BORIS_SYNC_SAVE=1 bypasses startup recovery prompt even when a journal exists
        monkeypatch.setenv("BORIS_SYNC_SAVE", "1")
        with patch.object(core.dialog, "MessageDialog") as dlg:
            assert win._maybe_recover_project(str(proj_path), fresh) == (False, None, None)
            dlg.assert_not_called()
    finally:
        _teardown_window(qapp, win)


def test_r2_a_subsequent_write_after_io_failure_does_not_ack_missing_predecessor(qapp, tmp_path: Path, monkeypatch):
    proj_path = tmp_path / "r2a_gap.boris"
    _write_initial_project(proj_path, _make_project(2))
    win = _open_window_with_project(proj_path)
    try:
        store = win.get_event_store(OBS_ID)
        orig_fsync = project_persistence.os.fsync
        fail_once = {"fail": True}

        def _flaky_fsync(fd: int) -> None:
            if fail_once["fail"]:
                fail_once["fail"] = False
                raise OSError("transient disk error")
            orig_fsync(fd)

        monkeypatch.setattr(project_persistence.os, "fsync", _flaky_fsync)
        store.insert([dec("10.000"), "Alice", "Call", "", "rev1_lost"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is False
        assert win.persistence.journal.acknowledged_revision == 0

        # Restore fsync and edit the inserted row -> chain is broken, so rev 2 must NOT be acknowledged
        store.replace(2, [dec("10.000"), "Alice", "Call", "", "rev2_after_gap"])
        assert win.persistence.journal.wait_acknowledged(2, timeout_s=5.0) is False
        assert win.persistence.journal.acknowledged_revision == 0
        assert win.persistence.flush_and_wait(timeout_s=5.0)[0] is False

        # Even inspecting the partial journal with only rev 2 flags a gap instead of raising IndexError
        _, _, fresh, _ = project_functions.open_project_json(str(proj_path))
        plan = project_persistence.inspect_recovery(str(proj_path), fresh)
        if plan is not None:
            assert plan.external_modification is True
            assert plan.has_pending is False
            project_persistence.apply_recovery(fresh, plan)
            assert len(fresh[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) == 2
    finally:
        _teardown_window(qapp, win)


def test_r2_b_close_event_unpaired_return_and_fix_before_save(qapp, tmp_path: Path):
    proj_path = tmp_path / "r2b_unpaired.boris"
    pj = _make_project(0)
    pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] = [[dec("1.000"), "Alice", "Rest", "", ""]]
    _write_initial_project(proj_path, pj)
    win = _open_window_with_project(proj_path)
    try:
        win.playerType = cfg.LIVE
        store = win.get_event_store(OBS_ID)
        with event_undo.capture_deltas(win, store, "dummy"):
            store.insert([dec("2.000"), "Alice", "Call", "", "live_pt"], keep_sorted=True)

        class _FakeResultsDialog:
            def __init__(self, rc: int) -> None:
                self._rc = rc
                self.ptText = MagicMock()
                self.pb1, self.pb2, self.pb3 = MagicMock(), MagicMock(), MagicMock()

            def setWindowTitle(self, _t: str) -> None:
                pass

            def exec(self) -> int:
                return self._rc

        # (1) Return to observation (exit code 2) rejects close and keeps active observation + undo stack
        ev_ret = QCloseEvent()
        with patch.object(core.observation_operations.dialog, "Results_dialog_exit_code", return_value=_FakeResultsDialog(2)):
            win.closeEvent(ev_ret)
        assert not ev_ret.isAccepted()
        assert win.observationId == OBS_ID
        assert win.event_store is store
        assert win.undo_stack.count() == 1

        # (2) Fix unpaired state events (exit code 3) runs BEFORE Save so Save commits the fixed row
        fake_ask = MagicMock()
        fake_ask.exec_.return_value = 1
        fake_ask.time_widget.get_time.return_value = dec("5.000")
        ev_fix = QCloseEvent()
        with (
            patch.object(core.observation_operations.dialog, "Results_dialog_exit_code", return_value=_FakeResultsDialog(3)),
            patch.object(core.dialog, "Ask_time", return_value=fake_ask),
            patch.object(core.dialog, "MessageDialog", return_value=cfg.SAVE),
            patch.object(core.config_file, "save"),
            patch.object(win, "check_project_integrity_open_save"),
        ):
            win.closeEvent(ev_fix)
        assert ev_fix.isAccepted()
        _, _, saved_pj, _ = project_functions.open_project_json(str(proj_path))
        rest_rows = [r for r in saved_pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] if r[2] == "Rest"]
        assert len(rest_rows) == 2
        assert project_persistence.inspect_recovery(str(proj_path), saved_pj) is None
    finally:
        _teardown_window(qapp, win)


def test_r2_c_d_e_f_discard_open_timeout_save_as_stale_error_and_precommit_archive(qapp, tmp_path: Path):
    proj_a = tmp_path / "r2_a.boris"
    proj_b = tmp_path / "r2_b.boris"
    _write_initial_project(proj_a, _make_project(2))
    _write_initial_project(proj_b, _make_project(2))
    win = _open_window_with_project(proj_a, idle_ms=80, max_delay_ms=200)
    try:
        # C: Cancelling Open file chooser keeps dirty project & journal intact; Discard stops autosave
        st_a = win.get_event_store(OBS_ID)
        st_a.insert([dec("10.000"), "Alice", "Call", "", "discard_me"], keep_sorted=True)
        assert win.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True
        action_open = MagicMock()
        action_open.text.return_value = "Open project"
        with (
            patch.object(win, "sender", return_value=action_open),
            patch.object(core.QFileDialog, "getOpenFileName", return_value=("", "")),
        ):
            win.open_project_activated()
        assert win.projectChanged is True
        assert win.persistence.journal.journal_path().is_file()

        win.persistence.discard_unsaved()
        assert not win.persistence._idle_timer.isActive()
        assert not win.persistence._max_timer.isActive()
        loop = QEventLoop()
        QTimer.singleShot(180, loop.quit)
        loop.exec()
        _, _, disk_a, _ = project_functions.open_project_json(str(proj_a))
        assert len(disk_a[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) == 2
        win.persistence.idle_ms, win.persistence.max_delay_ms = 600_000, 600_000

        # D: Timed-out Save As does NOT mark source clean or overwrite source digest when worker later finishes
        st_a.insert([dec("11.000"), "Alice", "Call", "", "keep_dirty"], keep_sorted=True)
        entered, release = threading.Event(), threading.Event()

        class SlowDestSaveFile(QSaveFile):
            def write(self, data):
                entered.set()
                release.wait(timeout=5.0)
                return super().write(data)

        win.persistence.save_file_cls = SlowDestSaveFile
        orig_flush = win.persistence.flush_and_wait

        def _short_timeout(*, timeout_s: float = 30.0, rekey_target: str | None = None):
            return orig_flush(timeout_s=0.02 if rekey_target is not None else timeout_s, rekey_target=rekey_target)

        with (
            patch.object(win, "_resolve_save_path", return_value=str(proj_b)),
            patch.object(win.persistence, "flush_and_wait", side_effect=_short_timeout),
            patch.object(core.QMessageBox, "critical"),
        ):
            assert win.save_project_as_activated() == "Not saved"
        assert entered.wait(timeout=5.0)
        release.set()
        assert orig_flush(timeout_s=5.0)[0] is True
        qapp.processEvents()
        assert win.projectFileName == str(proj_a)
        assert win.projectChanged is True

        # E: Stale failure from project A after forced rebind to project B does NOT poison B's barrier
        win.persistence.save_file_cls = QSaveFile
        fail_entered, fail_release = threading.Event(), threading.Event()

        class FailingSaveFile(QSaveFile):
            def write(self, data):
                fail_entered.set()
                fail_release.wait(timeout=5.0)
                raise OSError("old save error")

        win.persistence.save_file_cls = FailingSaveFile
        assert win.save_project_json(str(proj_a), is_autosave=True) == 0
        assert fail_entered.wait(timeout=5.0)
        win.persistence.bind_project(str(proj_b), _make_project(2))
        fail_release.set()
        assert win.persistence.flush_and_wait(timeout_s=5.0) == (True, "")

        # F: Save As over destination with unmerged journal archives destination BEFORE QSaveFile.commit()
        win.persistence.save_file_cls = QSaveFile
        proj_c = tmp_path / "r2_c.boris"
        proj_d = tmp_path / "r2_d.boris"
        _write_initial_project(proj_c, _make_project(2))
        _write_initial_project(proj_d, _make_project(2))
        win_d = _open_window_with_project(proj_d)
        try:
            st_d = win_d.get_event_store(OBS_ID)
            for i in range(3):
                st_d.insert([dec(f"{20 + i}.000"), "Alice", "Call", "", f"dst_{i}"], keep_sorted=True)
            assert win_d.persistence.journal.wait_acknowledged(3, timeout_s=5.0) is True
            win_d.persistence.journal.close()
        finally:
            _teardown_window(qapp, win_d)

        win_c = _open_window_with_project(proj_c)
        try:
            st_c = win_c.get_event_store(OBS_ID)
            st_c.insert([dec("15.000"), "Alice", "Call", "", "src_only"], keep_sorted=True)
            assert win_c.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True
            observed_at_hook = {}

            def _check_at_hook(_rev: int) -> None:
                _, _, committed_d, _ = project_functions.open_project_json(str(proj_d))
                observed_at_hook["plan"] = project_persistence.inspect_recovery(str(proj_d), committed_d)

            win_c.persistence.after_commit_hook = _check_at_hook
            with (
                patch.object(win_c, "_resolve_save_path", return_value=str(proj_d)),
                patch.object(win_c, "check_project_integrity_open_save"),
            ):
                assert win_c.save_project_as_activated() is None
            assert observed_at_hook["plan"] is None
        finally:
            _teardown_window(qapp, win_c)
    finally:
        _teardown_window(qapp, win)


def test_r3_older_checkpoint_keeps_newer_error_timed_out_save_as_keeps_source_and_failed_commit_restores_dest(qapp, tmp_path: Path, monkeypatch):
    # (1) Older checkpoint (rev 1) must NOT clear journal failure on newer edit (rev 2)
    proj1 = tmp_path / "r3_a.boris"
    _write_initial_project(proj1, _make_project(2))
    win1 = _open_window_with_project(proj1)
    try:
        st1 = win1.get_event_store(OBS_ID)
        st1.insert([dec("10.000"), "Alice", "Call", "", "r1"], keep_sorted=True)
        assert win1.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True

        hook_hit, hook_release = threading.Event(), threading.Event()
        win1.persistence.after_commit_hook = lambda _rev: (hook_hit.set(), hook_release.wait(timeout=5.0))
        assert win1.save_project_json(str(proj1)) == 0
        assert hook_hit.wait(timeout=5.0)

        orig_fsync = project_persistence.os.fsync
        fail_rev2 = {"fail": True}

        def _fail_once(fd: int) -> None:
            if fail_rev2["fail"]:
                fail_rev2["fail"] = False
                raise OSError("rev2 disk fail")
            orig_fsync(fd)

        monkeypatch.setattr(project_persistence.os, "fsync", _fail_once)
        st1.insert([dec("11.000"), "Alice", "Call", "", "r2_failed"], keep_sorted=True)
        assert win1.persistence.journal.wait_acknowledged(2, timeout_s=5.0) is False
        hook_release.set()
        assert win1.persistence.flush_and_wait(timeout_s=5.0)[0] is False

        st1.insert([dec("12.000"), "Alice", "Call", "", "r3_after_gap"], keep_sorted=True)
        assert win1.persistence.journal.wait_acknowledged(3, timeout_s=5.0) is False
        assert win1.persistence.journal.acknowledged_revision < 2

        # Second write failure at rev 4: committing checkpoint rev 3 must NOT clear newer failure at rev 4
        fail_rev4 = {"fail": True}

        def _fail_rev4(fd: int) -> None:
            if fail_rev4["fail"]:
                fail_rev4["fail"] = False
                raise OSError("rev4 disk fail")
            orig_fsync(fd)

        monkeypatch.setattr(project_persistence.os, "fsync", _fail_rev4)
        st1.insert([dec("13.000"), "Alice", "Call", "", "r4_failed"], keep_sorted=True)
        assert win1.persistence.journal.wait_acknowledged(4, timeout_s=5.0) is False
        assert win1.persistence.journal._broken_at_revision == 4
        win1.persistence.journal.finalize_commit(win1.persistence.project_id, str(proj1), "dummysha", 3)
        assert win1.persistence.journal._broken_at_revision == 4
        assert win1.persistence.journal.last_io_error is not None
    finally:
        monkeypatch.setattr(project_persistence.os, "fsync", os.fsync)
        win1.persistence.after_commit_hook = None
        _teardown_window(qapp, win1)

    # (2) Timed-out Save As must NOT retire active source recovery records
    proj_s, proj_t = tmp_path / "r3_src.boris", tmp_path / "r3_dst.boris"
    _write_initial_project(proj_s, _make_project(2))
    _write_initial_project(proj_t, _make_project(2))
    win2 = _open_window_with_project(proj_s)
    try:
        st2 = win2.get_event_store(OBS_ID)
        st2.insert([dec("10.000"), "Alice", "Call", "", "src_r1"], keep_sorted=True)
        assert win2.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True
        ent, rel = threading.Event(), threading.Event()

        class SlowT(QSaveFile):
            def write(self, data):
                ent.set()
                rel.wait(timeout=5.0)
                return super().write(data)

        win2.persistence.save_file_cls = SlowT
        orig_flush = win2.persistence.flush_and_wait
        with (
            patch.object(win2, "_resolve_save_path", return_value=str(proj_t)),
            patch.object(win2.persistence, "flush_and_wait", side_effect=lambda *, timeout_s=30.0, rekey_target=None: orig_flush(timeout_s=0.02 if rekey_target else timeout_s, rekey_target=rekey_target)),
            patch.object(core.QMessageBox, "critical"),
        ):
            assert win2.save_project_as_activated() == "Not saved"
        assert ent.wait(timeout=5.0)
        rel.set()
        assert orig_flush(timeout_s=5.0)[0] is True
        st2.insert([dec("11.000"), "Alice", "Call", "", "src_r2"], keep_sorted=True)
        assert win2.persistence.journal.wait_acknowledged(2, timeout_s=5.0) is True
        win2.persistence.journal.close()
        _, _, fresh_s, _ = project_functions.open_project_json(str(proj_s))
        plan_s = project_persistence.inspect_recovery(str(proj_s), fresh_s)
        assert plan_s is not None and plan_s.has_pending and [r["revision"] for r in plan_s.records] == [1, 2]
    finally:
        _teardown_window(qapp, win2)

    # (3) Failed Save As commit restores unchanged destination's pending journal
    proj_x, proj_y = tmp_path / "r3_x.boris", tmp_path / "r3_y.boris"
    _write_initial_project(proj_x, _make_project(2))
    _write_initial_project(proj_y, _make_project(2))
    win_y = _open_window_with_project(proj_y)
    try:
        st_y = win_y.get_event_store(OBS_ID)
        for i in range(3):
            st_y.insert([dec(f"{20 + i}.000"), "Alice", "Call", "", f"y_{i}"], keep_sorted=True)
        assert win_y.persistence.journal.wait_acknowledged(3, timeout_s=5.0) is True
        win_y.persistence.journal.close()
    finally:
        _teardown_window(qapp, win_y)

    win_x = _open_window_with_project(proj_x)
    try:
        st_x = win_x.get_event_store(OBS_ID)
        st_x.insert([dec("15.000"), "Alice", "Call", "", "x_1"], keep_sorted=True)
        assert win_x.persistence.journal.wait_acknowledged(1, timeout_s=5.0) is True

        class FailCommit(QSaveFile):
            def commit(self) -> bool:
                self.cancelWriting()
                return False

        win_x.persistence.save_file_cls = FailCommit
        with (
            patch.object(win_x, "_resolve_save_path", return_value=str(proj_y)),
            patch.object(project_persistence.QMessageBox, "critical"),
        ):
            assert win_x.save_project_as_activated() == "Not saved"
            qapp.processEvents()
        _, _, fresh_y, _ = project_functions.open_project_json(str(proj_y))
        plan_y = project_persistence.inspect_recovery(str(proj_y), fresh_y)
        assert plan_y is not None and plan_y.has_pending and [r["revision"] for r in plan_y.records] == [1, 2, 3]

        # (4) Failed precommit manifest replacement restores destination journal & rollback OSError keeps save worker alive
        with (
            patch.object(win_x.persistence.journal, "_update_meta_locked", side_effect=OSError("meta write denied")),
            patch.object(win_x, "_resolve_save_path", return_value=str(proj_y)),
            patch.object(project_persistence.QMessageBox, "critical"),
        ):
            assert win_x.save_project_as_activated() == "Not saved"
            qapp.processEvents()
        plan_y2 = project_persistence.inspect_recovery(str(proj_y), fresh_y)
        assert plan_y2 is not None and plan_y2.has_pending and [r["revision"] for r in plan_y2.records] == [1, 2, 3]

        with (
            patch.object(win_x.persistence.journal, "rollback_precommit_dest", side_effect=OSError("rollback fail")),
            patch.object(win_x, "_resolve_save_path", return_value=str(proj_y)),
            patch.object(project_persistence.QMessageBox, "critical"),
        ):
            assert win_x.save_project_as_activated() == "Not saved"
            qapp.processEvents()
        assert win_x.persistence._worker_thread is not None and win_x.persistence._worker_thread.is_alive()
    finally:
        with patch.object(project_persistence.QMessageBox, "critical"):
            _teardown_window(qapp, win_x)


# ---------------------------------------------------------------------------
# Real-Subprocess SIGKILL Fault Suite (Windows a, b, c1, c2, d across .boris & .boris.gz)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("suffix", [".boris", ".boris.gz"])
@pytest.mark.parametrize(
    "scenario",
    ["before_save", "during_write", "during_write_concurrent", "after_commit_concurrent", "after_commit"],
)
def test_real_subprocess_sigkill_recovery(tmp_path: Path, suffix: str, scenario: str):
    journal_root = tmp_path / f"journals_{scenario}_{suffix.replace('.', '_')}"
    proj_path = tmp_path / f"fault_{scenario}{suffix}"
    expected_out = tmp_path / f"expected_{scenario}.json"
    _write_initial_project(proj_path, _make_project(10))

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["BORIS_JOURNAL_DIR"] = str(journal_root)
    env["HOME"] = str(tmp_path)
    env.pop("BORIS_SYNC_SAVE", None)

    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), scenario, str(proj_path), str(expected_out)],
        cwd=PROJECT_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline().strip()
        if ready_line != "READY":
            stderr = proc.stderr.read() if proc.stderr else ""
            pytest.fail(f"Worker failed before READY (got {ready_line!r}, rc={proc.poll()}):\n{stderr}")
        os.kill(proc.pid, signal.SIGKILL)
        rc = proc.wait(timeout=10.0)
        assert rc == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5.0)

    expected_pj = project_persistence.loads_journal(expected_out.read_text(encoding="utf-8"))

    # Relaunch & inspect recovery against the real journal directory
    prev_jdir = os.environ.get("BORIS_JOURNAL_DIR")
    os.environ["BORIS_JOURNAL_DIR"] = str(journal_root)
    try:
        _, _, loaded_pj, _ = project_functions.open_project_json(str(proj_path))
        assert "error" not in loaded_pj, f"Project file corrupted after SIGKILL ({scenario}): {loaded_pj}"

        plan = project_persistence.inspect_recovery(str(proj_path), loaded_pj)

        if scenario == "after_commit":
            assert plan is None, f"Expected 0 unmerged records after commit, got {plan}"
            _assert_projects_equal(loaded_pj, expected_pj)
            # Idempotency: second inspection still returns None and identical state
            assert project_persistence.inspect_recovery(str(proj_path), loaded_pj) is None
        else:
            assert plan is not None and plan.has_pending, f"Expected pending recovery for {scenario}, got {plan}"
            if scenario in ("before_save", "during_write"):
                assert plan.loaded_revision == 0
                assert [r["revision"] for r in plan.records] == list(range(1, 51))
            elif scenario == "during_write_concurrent":
                assert plan.loaded_revision == 0
                assert [r["revision"] for r in plan.records] == list(range(1, 56))
            elif scenario == "after_commit_concurrent":
                assert plan.loaded_revision == 50
                assert [r["revision"] for r in plan.records] == [51, 52, 53, 54, 55]

            applied_rev = project_persistence.apply_recovery(loaded_pj, plan)
            assert applied_rev == (55 if "concurrent" in scenario else 50)
            _assert_projects_equal(loaded_pj, expected_pj)

            # Verify full idempotency via fresh reopen + replay producing identical state
            _, _, loaded_again, _ = project_functions.open_project_json(str(proj_path))
            plan_again = project_persistence.inspect_recovery(str(proj_path), loaded_again)
            assert plan_again is not None
            project_persistence.apply_recovery(loaded_again, plan_again)
            _assert_projects_equal(loaded_again, expected_pj)
    finally:
        if prev_jdir is None:
            os.environ.pop("BORIS_JOURNAL_DIR", None)
        else:
            os.environ["BORIS_JOURNAL_DIR"] = prev_jdir


if __name__ == "__main__":
    _run_sigkill_worker(sys.argv[1], sys.argv[2], sys.argv[3])
