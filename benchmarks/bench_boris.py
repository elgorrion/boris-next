"""Reproducible benchmark protocol and handwritten LOC tracker for boris-next."""

from __future__ import annotations

import argparse
import copy
import gc
import json
import logging
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal as dec
from pathlib import Path
from typing import Any
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parent.parent
BASELINE_HANDWRITTEN_LOC = 51478
DEFAULT_COLD_N = 5
DEFAULT_WARM_N = 20
DEFAULT_SCALES = (1000, 10000, 50000)
QUICK_COLD_N = 2
QUICK_WARM_N = 5
QUICK_SCALES = (1000, 10000)
OBS_LOAD_EVENTS = 500
PROJECT_IO_EVENTS = 50000
OBS_ID = "obs_bench"


def percentile(sorted_vals: list[float], p: float) -> float:
    """Compute percentile via linear interpolation on pre-sorted values."""
    if not sorted_vals:
        raise ValueError("Cannot compute percentile of empty sample list")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * (p / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def summarize(samples_ms: list[float]) -> dict[str, int | float]:
    """Summarize millisecond timing samples with median, p95, min, and max."""
    vals = sorted(samples_ms)
    return {
        "n": len(vals),
        "median_ms": round(statistics.median(vals), 3),
        "p95_ms": round(percentile(vals, 95.0), 3),
        "min_ms": round(vals[0], 3),
        "max_ms": round(vals[-1], 3),
    }


def _git_info() -> dict[str, str]:
    info = {"git_commit": "unknown", "git_branch": "unknown"}
    for key, args in (
        ("git_commit", ["git", "rev-parse", "HEAD"]),
        ("git_branch", ["git", "rev-parse", "--abbrev-ref", "HEAD"]),
    ):
        try:
            proc = subprocess.run(args, cwd=REPO_ROOT, capture_output=True, text=True, check=True)
            info[key] = proc.stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            info[key] = "unknown"
    return info


def build_synthetic_project(n_events: int) -> dict[str, Any]:
    """Build a deterministic LIVE BORIS project with n_events sorted events."""
    from boris import config as cfg

    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj[cfg.TIME_FORMAT] = cfg.S
    pj[cfg.PROJECT_DATE] = "2026-12-14T00:00:00"
    pj[cfg.PROJECT_NAME] = f"bench_{n_events}"
    pj[cfg.PROJECT_DESCRIPTION] = "Deterministic synthetic benchmark project"
    pj[cfg.SUBJECTS] = {
        "0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "Alice", cfg.DESCRIPTION: ""},
        "1": {cfg.SUBJECT_KEY: "2", cfg.SUBJECT_NAME: "Bob", cfg.DESCRIPTION: ""},
        "2": {cfg.SUBJECT_KEY: "3", cfg.SUBJECT_NAME: "Carol", cfg.DESCRIPTION: ""},
    }
    pj[cfg.ETHOGRAM] = {
        "0": {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_KEY: "a",
            cfg.BEHAVIOR_CODE: "Rest",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
        "1": {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_KEY: "b",
            cfg.BEHAVIOR_CODE: "Move",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
        "2": {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_KEY: "c",
            cfg.BEHAVIOR_CODE: "Call",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
        "3": {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_KEY: "d",
            cfg.BEHAVIOR_CODE: "Jump",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
    }

    subjects = ("Alice", "Bob", "Carol")
    behaviors = ("Rest", "Move", "Call", "Jump")
    quant = dec("0.001")
    ten = dec(10)
    events: list[list[Any]] = []
    for idx in range(n_events):
        t = (dec(idx) / ten).quantize(quant)
        subj = subjects[idx % 3]
        beh = behaviors[idx % 4]
        mod = "" if beh in ("Call", "Jump") else ("m1" if (idx // 4) % 2 == 0 else "m2")
        events.append([t, subj, beh, mod, ""])

    pj[cfg.OBSERVATIONS][OBS_ID] = {
        cfg.TYPE: cfg.LIVE,
        "date": "2026-12-14T00:00:00",
        cfg.DESCRIPTION: "",
        cfg.TIME_OFFSET: 0.0,
        cfg.EVENTS: events,
        cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
        cfg.INDEPENDENT_VARIABLES: {},
        cfg.VISUALIZE_SPECTROGRAM: False,
        cfg.VISUALIZE_WAVEFORM: False,
        cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS: False,
        cfg.START_FROM_CURRENT_TIME: False,
        cfg.START_FROM_CURRENT_EPOCH_TIME: False,
    }
    return pj


def _run_startup_worker(obs_events: int) -> None:
    """Subprocess entrypoint: time import boris.core, MainWindow first paint, and observation load."""
    logging.disable(logging.CRITICAL)
    repo_str = str(REPO_ROOT)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)

    t_start = time.perf_counter()
    from boris import core

    t_after_import = time.perf_counter()

    from PySide6.QtCore import QEvent, QObject, qInstallMessageHandler
    from PySide6.QtWidgets import QApplication

    from boris import config as cfg
    from boris import observation_operations

    qInstallMessageHandler(lambda *_args: None)
    app = QApplication.instance() or QApplication([])

    class PaintFilter(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.first_paint_ts: float | None = None

        def eventFilter(self, obj: QObject, event: QEvent) -> bool:
            if self.first_paint_ts is None and event.type() == QEvent.Type.Paint:
                self.first_paint_ts = time.perf_counter()
            return False

    paint_filter = PaintFilter()
    t_win_start = time.perf_counter()
    win = core.MainWindow("", no_first_launch_dialog=True)
    win.MPV_IPC_MODE = False
    win.installEventFilter(paint_filter)
    win.show()

    deadline = time.perf_counter() + 10.0
    while paint_filter.first_paint_ts is None and time.perf_counter() < deadline:
        app.processEvents()
    if paint_filter.first_paint_ts is None:
        raise RuntimeError("QEvent.Type.Paint did not fire on MainWindow within timeout")

    t_first_paint = paint_filter.first_paint_ts

    pj = build_synthetic_project(obs_events)
    proj_path = str(Path(tempfile.gettempdir()) / "boris_bench_startup.boris")

    t_obs_start = time.perf_counter()
    win.load_project(proj_path, False, pj)
    err = observation_operations.load_observation(win, OBS_ID, mode=cfg.OBS_START)
    app.processEvents()
    t_obs_done = time.perf_counter()

    if err:
        raise RuntimeError(f"load_observation failed: {err}")
    model = win.tv_events.model()
    if model is None or model.rowCount() != obs_events:
        got = None if model is None else model.rowCount()
        raise RuntimeError(f"Expected {obs_events} loaded rows in tv_events, got {got}")

    win.removeEventFilter(paint_filter)
    win.hide()
    win.deleteLater()
    app.processEvents()

    result = {
        "import_boris_core_ms": (t_after_import - t_start) * 1000.0,
        "first_paint_total_ms": (t_first_paint - t_start) * 1000.0,
        "first_paint_window_to_paint_ms": (t_first_paint - t_win_start) * 1000.0,
        "obs_load_ms": (t_obs_done - t_obs_start) * 1000.0,
        "obs_load_total_ms": ((t_first_paint - t_start) + (t_obs_done - t_obs_start)) * 1000.0,
    }
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()


def _invoke_startup_subprocess(pycache_dir: str, home_dir: str, obs_events: int) -> dict[str, float]:
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = os.environ.get("QT_QPA_PLATFORM", "offscreen")
    env["PYTHONPYCACHEPREFIX"] = pycache_dir
    env["HOME"] = home_dir
    env["XDG_CONFIG_HOME"] = home_dir
    cmd = [sys.executable, str(Path(__file__).resolve()), "--_startup-worker", "--obs-events", str(obs_events)]
    proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Startup worker failed (rc={proc.returncode}): {proc.stderr.strip()}")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"Startup worker produced no output; stderr={proc.stderr.strip()}")
    return json.loads(lines[-1])


def measure_startup(cold_n: int, warm_n: int, obs_events: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run cold and warm startup subprocesses measuring import, first paint, and observation load."""
    cold_rows: list[dict[str, float]] = []
    warm_rows: list[dict[str, float]] = []

    with tempfile.TemporaryDirectory(prefix="boris_bench_startup_") as base_tmp:
        base_path = Path(base_tmp)
        last_cold_pycache = base_path / "cold_pycache_0"
        for i in range(cold_n):
            pycache_dir = base_path / f"cold_pycache_{i}"
            home_dir = base_path / f"cold_home_{i}"
            pycache_dir.mkdir()
            home_dir.mkdir()
            cold_rows.append(_invoke_startup_subprocess(str(pycache_dir), str(home_dir), obs_events))
            last_cold_pycache = pycache_dir

        warm_pycache = last_cold_pycache
        if cold_n == 0:
            warm_pycache.mkdir(exist_ok=True)
            warmup_home = base_path / "warmup_home"
            warmup_home.mkdir()
            _invoke_startup_subprocess(str(warm_pycache), str(warmup_home), obs_events)

        for i in range(warm_n):
            home_dir = base_path / f"warm_home_{i}"
            home_dir.mkdir()
            warm_rows.append(_invoke_startup_subprocess(str(warm_pycache), str(home_dir), obs_events))

    def _pair(key: str) -> dict[str, Any]:
        return {
            "cold": summarize([r[key] for r in cold_rows]),
            "warm": summarize([r[key] for r in warm_rows]),
        }

    import_stats = _pair("import_boris_core_ms")
    first_paint_stats = {
        "total_ms": _pair("first_paint_total_ms"),
        "window_to_paint_ms": _pair("first_paint_window_to_paint_ms"),
    }
    obs_load_stats = {
        "events": obs_events,
        "load_ms": _pair("obs_load_ms"),
        "total_ms": _pair("obs_load_total_ms"),
    }
    return import_stats, first_paint_stats, obs_load_stats


def _time_cold_warm_isolated(
    build_context: Callable[[], dict[str, Any]],
    teardown_context: Callable[[dict[str, Any]], None],
    op_fn: Callable[[dict[str, Any]], None],
    cold_n: int,
    warm_n: int,
    setup_fn: Callable[[dict[str, Any]], None] | None = None,
    warm_setup_fn: Callable[[dict[str, Any]], None] | None = None,
    warmup_n: int = 2,
) -> dict[str, Any]:
    """Time cold samples on fresh isolated contexts and warm samples on a warmed steady-state context."""
    cold_samples: list[float] = []
    warm_samples: list[float] = []

    for _ in range(cold_n):
        ctx = build_context()
        try:
            if setup_fn is not None:
                setup_fn(ctx)
            gc.collect()
            t0 = time.perf_counter()
            op_fn(ctx)
            cold_samples.append((time.perf_counter() - t0) * 1000.0)
        finally:
            teardown_context(ctx)

    warm_ctx = build_context()
    try:
        effective_warm_setup = warm_setup_fn if warm_setup_fn is not None else setup_fn
        for _ in range(warmup_n):
            if effective_warm_setup is not None:
                effective_warm_setup(warm_ctx)
            op_fn(warm_ctx)

        for _ in range(warm_n):
            if effective_warm_setup is not None:
                effective_warm_setup(warm_ctx)
            t0 = time.perf_counter()
            op_fn(warm_ctx)
            warm_samples.append((time.perf_counter() - t0) * 1000.0)
    finally:
        teardown_context(warm_ctx)

    return {
        "cold": summarize(cold_samples),
        "warm": summarize(warm_samples),
    }


def measure_event_scale(scales: tuple[int, ...], cold_n: int, warm_n: int) -> dict[str, Any]:
    """Measure real BORIS event operations across requested event counts."""
    logging.disable(logging.CRITICAL)
    from PySide6.QtCore import QCoreApplication, QEvent, qInstallMessageHandler
    from PySide6.QtWidgets import QApplication

    from boris import config as cfg
    from boris import core, event_operations, event_undo, observation_operations, write_event
    from boris import utilities as util

    qInstallMessageHandler(lambda *_args: None)
    app = QApplication.instance() or QApplication([])

    results: dict[str, Any] = {}
    orig_home = os.environ.get("HOME")
    orig_xdg = os.environ.get("XDG_CONFIG_HOME")
    ctx_counter = 0

    with tempfile.TemporaryDirectory(prefix="boris_bench_home_") as tmp_home:
        os.environ["HOME"] = tmp_home
        os.environ["XDG_CONFIG_HOME"] = tmp_home
        try:
            for scale in scales:
                mid_idx = scale // 2
                ref_events = build_synthetic_project(scale)[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]
                mid_t = ref_events[mid_idx][0] + dec("0.050")
                miss_t = ref_events[-1][0] + dec("0.050")
                insert_t = mid_t + dec("0.005")

                ev_insert = {
                    cfg.TYPE: cfg.POINT_EVENT,
                    cfg.BEHAVIOR_CODE: "Call",
                    cfg.SUBJECT: "Alice",
                    cfg.MODIFIERS: {},
                    cfg.EXCLUDED: "",
                    cfg.COMMENT: "bench_insert",
                }
                ev_edit = {
                    cfg.TYPE: cfg.POINT_EVENT,
                    cfg.BEHAVIOR_CODE: "Jump",
                    cfg.SUBJECT: "Alice",
                    cfg.MODIFIERS: {},
                    cfg.EXCLUDED: "",
                    cfg.COMMENT: "bench_edit",
                    "row": mid_idx,
                }

                class _ScreenSignalProxy:
                    def __init__(self, real_signal: Any, conns: list[Any]) -> None:
                        self._real_signal = real_signal
                        self._conns = conns

                    def connect(self, *args: Any, **kwargs: Any) -> Any:
                        conn = self._real_signal.connect(*args, **kwargs)
                        self._conns.append(conn)
                        return conn

                    def __getattr__(self, name: str) -> Any:
                        return getattr(self._real_signal, name)

                class _AppSignalTracker:
                    def __init__(self, real_app: Any, conns: list[Any]) -> None:
                        self._real_app = real_app
                        self.screenRemoved = _ScreenSignalProxy(real_app.screenRemoved, conns)

                    def __getattr__(self, name: str) -> Any:
                        return getattr(self._real_app, name)

                def _teardown_window(win: Any, screen_conns: list[Any]) -> None:
                    for conn in screen_conns:
                        try:
                            app.screenRemoved.disconnect(conn)
                        except (RuntimeError, TypeError):
                            pass
                    screen_conns.clear()
                    backup_timer = getattr(win, "automaticBackupTimer", None)
                    if backup_timer is not None:
                        backup_timer.stop()
                    event_undo.reset_undo_stack(win)
                    if hasattr(win, "detach_event_store"):
                        win.detach_event_store()
                    tv = getattr(win, "tv_events", None)
                    if tv is not None:
                        model = tv.model()
                        tv.setModel(None)
                        if model is not None:
                            model.deleteLater()
                    win.pj = {}
                    win.results_objects.clear()
                    win.event_state = []
                    win.tv_idx2events_idx = []
                    if "getLaps" in getattr(win, "__dict__", {}):
                        del win.__dict__["getLaps"]
                    win.hide()
                    win.deleteLater()
                    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                    app.processEvents()

                def build_context(_scale: int = scale, _mid_t: dec = mid_t) -> dict[str, Any]:
                    nonlocal ctx_counter
                    ctx_counter += 1
                    screen_conns: list[Any] = []
                    orig_instance = core.QApplication.instance
                    with patch.object(
                        core.QApplication,
                        "instance",
                        staticmethod(lambda: _AppSignalTracker(orig_instance() or app, screen_conns)),
                    ):
                        win = core.MainWindow("", no_first_launch_dialog=True)
                    win.results_objects = []
                    win.processes = []
                    win.overlays = {}
                    win.MPV_IPC_MODE = False
                    try:
                        pj = build_synthetic_project(_scale)
                        base_events = [row[:] for row in pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]]
                        win.load_project(str(Path(tmp_home) / f"bench_{_scale}_{ctx_counter}.boris"), False, pj)
                        err = observation_operations.load_observation(win, OBS_ID, mode=cfg.OBS_START)
                        if err:
                            raise RuntimeError(f"load_observation failed at scale={_scale}: {err}")
                    except Exception:
                        _teardown_window(win, screen_conns)
                        gc.collect()
                        raise
                    win.currentSubject = "Alice"
                    win.liveObservationStarted = False
                    win.getLaps = lambda _n=0, _t=_mid_t: _t
                    return {
                        "win": win,
                        "screen_conns": screen_conns,
                        "base_events": base_events,
                        "state_codes": list(win.state_behaviors_codes),
                        "subjects": win.pj[cfg.SUBJECTS],
                    }

                def teardown_context(ctx: dict[str, Any]) -> None:
                    win = ctx.pop("win", None)
                    screen_conns = ctx.pop("screen_conns", [])
                    ctx.clear()
                    if win is not None:
                        _teardown_window(win, screen_conns)
                    del win
                    gc.collect()

                def reset_events(ctx: dict[str, Any]) -> None:
                    win = ctx["win"]
                    win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] = [row[:] for row in ctx["base_events"]]
                    event_undo.reset_undo_stack(win)
                    win.load_tw_events(OBS_ID)

                def select_mid(ctx: dict[str, Any], _idx: int = mid_idx) -> None:
                    win = ctx["win"]
                    win.tv_events.clearSelection()
                    win.tv_events.selectRow(_idx)

                def reset_and_select_mid(ctx: dict[str, Any], _idx: int = mid_idx) -> None:
                    reset_events(ctx)
                    select_mid(ctx, _idx)

                def prepare_undo_only(ctx: dict[str, Any], _ev: dict[str, Any] = ev_insert, _t: dec = insert_t, _n: int = scale) -> None:
                    win = ctx["win"]
                    rc = write_event.write_event(win, _ev, _t)
                    if rc != 0 or len(win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != _n + 1 or not win.undo_stack.canUndo():
                        raise RuntimeError(f"prepare_undo_only failed (rc={rc})")

                def reset_and_prepare_undo(ctx: dict[str, Any]) -> None:
                    reset_events(ctx)
                    prepare_undo_only(ctx)

                def prepare_redo_only(ctx: dict[str, Any], _n: int = scale) -> None:
                    win = ctx["win"]
                    prepare_undo_only(ctx)
                    event_operations.undo_event_operation(win)
                    if len(win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != _n or not win.undo_stack.canRedo():
                        raise RuntimeError("prepare_redo_only failed")

                def reset_and_prepare_redo(ctx: dict[str, Any]) -> None:
                    reset_events(ctx)
                    prepare_redo_only(ctx)

                def op_state_query(ctx: dict[str, Any], _t: dec = mid_t) -> None:
                    events = ctx["win"].pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]
                    res = util.get_current_states_modifiers_by_subject(
                        ctx["state_codes"],
                        events,
                        ctx["subjects"],
                        _t,
                        include_modifiers=False,
                    )
                    if not isinstance(res, dict):
                        raise TypeError("Unexpected state_query return value")

                def op_cursor_row(ctx: dict[str, Any]) -> None:
                    ctx["win"].get_events_current_row()

                def op_duplicate_check(ctx: dict[str, Any], _t: dec = miss_t) -> None:
                    if ctx["win"].checkSameEvent(OBS_ID, _t, "Alice", "Call"):
                        raise RuntimeError("Expected miss_t to be absent")

                def op_insert(ctx: dict[str, Any], _ev: dict[str, Any] = ev_insert, _t: dec = insert_t, _n: int = scale) -> None:
                    win = ctx["win"]
                    rc = write_event.write_event(win, _ev, _t)
                    if rc != 0 or len(win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != _n + 1:
                        raise RuntimeError(f"Insert failed (rc={rc})")

                def op_edit(ctx: dict[str, Any], _ev: dict[str, Any] = ev_edit, _t: dec = mid_t, _n: int = scale) -> None:
                    win = ctx["win"]
                    rc = write_event.write_event(win, _ev, _t)
                    if rc != 0 or len(win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != _n:
                        raise RuntimeError(f"Edit failed (rc={rc})")

                def op_delete_selected(ctx: dict[str, Any], _n: int = scale) -> None:
                    win = ctx["win"]
                    event_operations.delete_selected_events(win)
                    if len(win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != _n - 1:
                        raise RuntimeError("delete_selected_events did not remove selected row")

                def op_delete_all(ctx: dict[str, Any]) -> None:
                    win = ctx["win"]
                    event_operations.delete_all_events(win)
                    if len(win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != 0:
                        raise RuntimeError("delete_all_events did not clear events")

                def op_undo(ctx: dict[str, Any], _n: int = scale) -> None:
                    win = ctx["win"]
                    event_operations.undo_event_operation(win)
                    if len(win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != _n or not win.undo_stack.canRedo():
                        raise RuntimeError("undo_event_operation did not restore events")

                def op_redo(ctx: dict[str, Any], _n: int = scale) -> None:
                    win = ctx["win"]
                    event_operations.redo_event_operation(win)
                    if len(win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != _n + 1 or not win.undo_stack.canUndo():
                        raise RuntimeError("redo_event_operation did not reapply events")

                scale_entry: dict[str, Any] = {
                    "state_query": _time_cold_warm_isolated(build_context, teardown_context, op_state_query, cold_n, warm_n),
                    "cursor_row": _time_cold_warm_isolated(build_context, teardown_context, op_cursor_row, cold_n, warm_n),
                    "duplicate_check": _time_cold_warm_isolated(build_context, teardown_context, op_duplicate_check, cold_n, warm_n),
                    "insert": _time_cold_warm_isolated(
                        build_context,
                        teardown_context,
                        op_insert,
                        cold_n,
                        warm_n,
                        warm_setup_fn=reset_events,
                    ),
                    "edit": _time_cold_warm_isolated(
                        build_context,
                        teardown_context,
                        op_edit,
                        cold_n,
                        warm_n,
                        warm_setup_fn=reset_events,
                    ),
                    "delete": _time_cold_warm_isolated(
                        build_context,
                        teardown_context,
                        op_delete_selected,
                        cold_n,
                        warm_n,
                        setup_fn=select_mid,
                        warm_setup_fn=reset_and_select_mid,
                    ),
                    "undo": _time_cold_warm_isolated(
                        build_context,
                        teardown_context,
                        op_undo,
                        cold_n,
                        warm_n,
                        setup_fn=prepare_undo_only,
                        warm_setup_fn=reset_and_prepare_undo,
                    ),
                    "redo": _time_cold_warm_isolated(
                        build_context,
                        teardown_context,
                        op_redo,
                        cold_n,
                        warm_n,
                        setup_fn=prepare_redo_only,
                        warm_setup_fn=reset_and_prepare_redo,
                    ),
                }
                with patch.object(event_operations.dialog, "MessageDialog", return_value=cfg.YES):
                    scale_entry["delete_all"] = _time_cold_warm_isolated(
                        build_context,
                        teardown_context,
                        op_delete_all,
                        cold_n,
                        warm_n,
                        warm_setup_fn=reset_events,
                    )

                results[str(scale)] = scale_entry
        finally:
            if orig_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = orig_home
            if orig_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = orig_xdg

    return results


def measure_project_io_50k(cold_n: int, warm_n: int) -> dict[str, Any]:
    """Measure real project_functions.write_project_json and open_project_json on 50k events."""
    logging.disable(logging.CRITICAL)
    from boris import config as cfg
    from boris import project_functions

    indentation = cfg.PROJECT_FILE_INDENTATION_DEFAULT_VALUE

    save_cold: list[float] = []
    load_cold: list[float] = []
    save_warm: list[float] = []
    load_warm: list[float] = []

    with tempfile.TemporaryDirectory(prefix="boris_bench_io_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        cold_load_paths: list[str] = []
        for i in range(cold_n):
            seed_fp = str(tmp_path / f"project_50k_cold_load_{i}.boris")
            project_functions.write_project_json(seed_fp, build_synthetic_project(PROJECT_IO_EVENTS), indentation)
            cold_load_paths.append(seed_fp)

        for i in range(cold_n):
            cold_pj = build_synthetic_project(PROJECT_IO_EVENTS)
            save_fp = str(tmp_path / f"project_50k_cold_save_{i}.boris")
            gc.collect()
            t0 = time.perf_counter()
            project_functions.write_project_json(save_fp, cold_pj, indentation)
            save_cold.append((time.perf_counter() - t0) * 1000.0)
            del cold_pj

        for load_fp in cold_load_paths:
            gc.collect()
            t0 = time.perf_counter()
            _, _, loaded, _ = project_functions.open_project_json(load_fp)
            load_cold.append((time.perf_counter() - t0) * 1000.0)
            if "error" in loaded or len(loaded[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != PROJECT_IO_EVENTS:
                raise RuntimeError("open_project_json verification failed on cold 50k project")
            del loaded

        warm_pj = build_synthetic_project(PROJECT_IO_EVENTS)
        warm_fp = str(tmp_path / "project_50k_warm.boris")
        for _ in range(2):
            project_functions.write_project_json(warm_fp, warm_pj, indentation)
            _, _, loaded, _ = project_functions.open_project_json(warm_fp)
            if "error" in loaded or len(loaded[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != PROJECT_IO_EVENTS:
                raise RuntimeError("open_project_json verification failed during 50k warmup")
            del loaded

        for _ in range(warm_n):
            t0 = time.perf_counter()
            project_functions.write_project_json(warm_fp, warm_pj, indentation)
            save_warm.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            _, _, loaded, _ = project_functions.open_project_json(warm_fp)
            load_warm.append((time.perf_counter() - t0) * 1000.0)
            if "error" in loaded or len(loaded[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) != PROJECT_IO_EVENTS:
                raise RuntimeError("open_project_json verification failed on warm 50k project")
            del loaded

    return {
        "events": PROJECT_IO_EVENTS,
        "indentation": indentation,
        "save": {"cold": summarize(save_cold), "warm": summarize(save_warm)},
        "load": {"cold": summarize(load_cold), "warm": summarize(load_warm)},
    }


def _is_generated_boris_file(path: Path) -> bool:
    name = path.name
    return name == "qrc_boris.py" or name.endswith(("_qrc.py", "_ui.py"))


def measure_loc() -> dict[str, int]:
    """Count recursive Python LOC under boris/ separating handwritten from generated files."""
    boris_dir = REPO_ROOT / "boris"
    py_files = sorted(p for p in boris_dir.rglob("*.py") if "__pycache__" not in p.parts)

    handwritten_files = 0
    handwritten_loc = 0
    generated_files = 0
    generated_loc = 0

    for path in py_files:
        line_count = sum(1 for _ in path.open("rb"))
        if _is_generated_boris_file(path):
            generated_files += 1
            generated_loc += line_count
        else:
            handwritten_files += 1
            handwritten_loc += line_count

    return {
        "total_files": handwritten_files + generated_files,
        "total_loc": handwritten_loc + generated_loc,
        "handwritten_files": handwritten_files,
        "handwritten_loc": handwritten_loc,
        "generated_files": generated_files,
        "generated_loc": generated_loc,
        "baseline_handwritten_loc": BASELINE_HANDWRITTEN_LOC,
        "handwritten_delta_vs_baseline": handwritten_loc - BASELINE_HANDWRITTEN_LOC,
    }


def format_summary(report: dict[str, Any]) -> str:
    """Format a compact human-readable benchmark report."""
    meta = report["metadata"]
    imp = report["import_boris_core"]
    fp = report["first_paint"]
    obs = report["first_usable_observation_load"]
    io = report["project_io_50k"]
    loc = report["loc"]

    lines = [
        f"boris-next benchmark ({meta['mode']} mode; cold N={meta['cold_n']}, warm N={meta['warm_n']})",
        f"commit: {meta['git_commit'][:12]} ({meta['git_branch']}) | python {meta['python_version']} | {meta['platform']}",
        "",
        "Startup (median / p95 ms):",
        (
            f"  import boris.core : cold {imp['cold']['median_ms']:.1f} / {imp['cold']['p95_ms']:.1f} | "
            f"warm {imp['warm']['median_ms']:.1f} / {imp['warm']['p95_ms']:.1f}"
        ),
        (
            f"  first paint total : cold {fp['total_ms']['cold']['median_ms']:.1f} / {fp['total_ms']['cold']['p95_ms']:.1f} | "
            f"warm {fp['total_ms']['warm']['median_ms']:.1f} / {fp['total_ms']['warm']['p95_ms']:.1f}"
        ),
        (
            f"  first paint win   : cold {fp['window_to_paint_ms']['cold']['median_ms']:.1f} / {fp['window_to_paint_ms']['cold']['p95_ms']:.1f} | "
            f"warm {fp['window_to_paint_ms']['warm']['median_ms']:.1f} / {fp['window_to_paint_ms']['warm']['p95_ms']:.1f}"
        ),
        (
            f"  obs load ({obs['events']} ev) : cold {obs['load_ms']['cold']['median_ms']:.1f} / {obs['load_ms']['cold']['p95_ms']:.1f} | "
            f"warm {obs['load_ms']['warm']['median_ms']:.1f} / {obs['load_ms']['warm']['p95_ms']:.1f}"
        ),
        "",
        "Project I/O 50k (median / p95 ms):",
        (
            f"  save              : cold {io['save']['cold']['median_ms']:.1f} / {io['save']['cold']['p95_ms']:.1f} | "
            f"warm {io['save']['warm']['median_ms']:.1f} / {io['save']['warm']['p95_ms']:.1f}"
        ),
        (
            f"  load              : cold {io['load']['cold']['median_ms']:.1f} / {io['load']['cold']['p95_ms']:.1f} | "
            f"warm {io['load']['warm']['median_ms']:.1f} / {io['load']['warm']['p95_ms']:.1f}"
        ),
        "",
        "Event scale (warm median / p95 ms):",
    ]
    for scale_key, ops in report["event_scale"].items():
        parts = []
        for op_name, val in ops.items():
            if isinstance(val, str):
                parts.append(f"{op_name}={val}")
            else:
                parts.append(f"{op_name}={val['warm']['median_ms']:.2f}/{val['warm']['p95_ms']:.2f}")
        lines.append(f"  {scale_key:>5} events: " + ", ".join(parts))

    lines.extend(
        [
            "",
            (
                f"LOC (boris/): handwritten {loc['handwritten_loc']:,} ({loc['handwritten_files']} files, "
                f"{loc['handwritten_delta_vs_baseline']:+,} vs {loc['baseline_handwritten_loc']:,} baseline) | "
                f"generated {loc['generated_loc']:,} ({loc['generated_files']} files) | total {loc['total_loc']:,}"
            ),
        ]
    )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run reproducible boris-next benchmarks and LOC tracking.")
    parser.add_argument("--json", action="store_true", help="Emit self-contained JSON report to stdout.")
    parser.add_argument("--output", type=Path, default=None, help="Write JSON report to the given path.")
    parser.add_argument("--quick", action="store_true", help="Fast smoke mode (cold N=2, warm N=5, scales 1k/10k).")
    parser.add_argument("--_startup-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--obs-events", type=int, default=OBS_LOAD_EVENTS, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args._startup_worker:
        _run_startup_worker(args.obs_events)
        return 0

    cold_n = QUICK_COLD_N if args.quick else DEFAULT_COLD_N
    warm_n = QUICK_WARM_N if args.quick else DEFAULT_WARM_N
    scales = QUICK_SCALES if args.quick else DEFAULT_SCALES

    t_wall_start = time.perf_counter()
    import_stats, first_paint_stats, obs_load_stats = measure_startup(cold_n, warm_n, OBS_LOAD_EVENTS)
    event_scale_stats = measure_event_scale(scales, cold_n, warm_n)
    project_io_stats = measure_project_io_50k(cold_n, warm_n)
    loc_stats = measure_loc()
    elapsed_s = round(time.perf_counter() - t_wall_start, 3)

    git = _git_info()
    report: dict[str, Any] = {
        "metadata": {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "git_commit": git["git_commit"],
            "git_branch": git["git_branch"],
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "qt_qpa_platform": os.environ.get("QT_QPA_PLATFORM", ""),
            "mode": "quick" if args.quick else "full",
            "cold_n": cold_n,
            "warm_n": warm_n,
            "scales": list(scales),
            "elapsed_seconds": elapsed_s,
            "percentile_method": "linear_interpolation",
            "methodology": {
                "import_boris_core": (
                    "Fresh Python subprocesses timing `import boris.core`; cold samples each use a fresh empty "
                    "PYTHONPYCACHEPREFIX and HOME directory; warm samples reuse the populated temp PYTHONPYCACHEPREFIX "
                    "with fresh HOME directories."
                ),
                "first_paint": (
                    "Actual QEvent.Type.Paint event filter installed on MainWindow('', no_first_launch_dialog=True) "
                    "before show() + processEvents() in each startup subprocess; reports total_ms (start of import "
                    "through first Paint) and window_to_paint_ms (MainWindow creation through first Paint)."
                ),
                "first_usable_observation_load": (
                    f"Synthetic {OBS_LOAD_EVENTS}-event LIVE project loaded via MainWindow.load_project + "
                    "observation_operations.load_observation + processEvents() until tv_events.model().rowCount() "
                    "matches; reports load_ms and total_ms (startup+paint+load, excluding synthetic fixture build)."
                ),
                "event_scale": (
                    "Real BORIS paths (write_event, delete_selected_events, delete_all_events, "
                    "undo_event_operation, redo_event_operation, get_current_states_modifiers_by_subject, "
                    "get_events_current_row, checkSameEvent) on deterministic sorted LIVE observations; "
                    "undo prepares a real write_event delta in untimed setup and times only undo_event_operation; "
                    "redo prepares write_event + undo_event_operation in untimed setup and times only "
                    "redo_event_operation; each cold sample builds a fresh isolated MainWindow, "
                    "synthetic project, and loaded observation with gc.collect() before timing; warm samples run "
                    "after 2 untimed warm-up iterations on a dedicated steady-state MainWindow."
                ),
                "project_io_50k": (
                    "Real project_functions.write_project_json (default indentation) and open_project_json on a "
                    "50,000-event .boris project; each cold save writes a fresh project dict to a distinct output "
                    "path and each cold load reads a distinct pre-created input file with gc.collect() between "
                    "samples (application/Python/Qt state and file paths are isolated per cold sample; OS page-cache "
                    "dropping is not performed because it requires root); warm samples run after 2 untimed warm-up "
                    "iterations on one reused path."
                ),
                "loc": (
                    "Recursive boris/**/*.py line count excluding __pycache__; generated excludes *_qrc.py, "
                    "qrc_boris.py, and *_ui.py."
                ),
            },
        },
        "import_boris_core": import_stats,
        "first_paint": first_paint_stats,
        "first_usable_observation_load": obs_load_stats,
        "event_scale": event_scale_stats,
        "project_io_50k": project_io_stats,
        "loc": loc_stats,
    }

    payload = json.dumps(report, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")

    if args.json:
        sys.stdout.write(payload)
    else:
        sys.stdout.write(format_summary(report) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
