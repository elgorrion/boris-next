"""Tests and 100k-event render benchmark for Wave 5 Step 16 TimelineWidget & EventStore range helpers."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from decimal import Decimal as dec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication

from boris import config as cfg
from boris import core, event_undo
from boris.event_store import EventStore
from boris.events_table_model import EventsTableModel
from boris.timeline_widget import TimelineWidget

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _mouse_event(ev_type: QEvent.Type, x: float, y: float, btn: Qt.MouseButton, buttons: Qt.MouseButton | None = None) -> QMouseEvent:
    pos = QPointF(x, y)
    held = btn if buttons is None else buttons
    return QMouseEvent(ev_type, pos, pos, btn, held, Qt.KeyboardModifier.NoModifier)


def _wheel_event(x: float, y: float, dy: int, dx: int = 0, mods: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> QWheelEvent:
    pos = QPointF(x, y)
    return QWheelEvent(pos, pos, QPoint(0, 0), QPoint(dx, dy), Qt.MouseButton.NoButton, mods, Qt.ScrollPhase.NoScrollPhase, False)


def _lane_center_y(widget: TimelineWidget, lane_idx: int) -> float:
    _, _, tw, ty0, th, _ = widget._geometry_metrics()
    widget._ensure_visible_data(tw)
    lane_h = th / len(widget._cached_lanes)
    return ty0 + (lane_idx + 0.5) * lane_h


def test_event_store_range_span_and_lookup_helpers():
    events = [
        [dec("1.000"), "A", "RUN", "fast", ""],
        [dec("2.500"), "A", "JUMP", "", ""],
        [dec("5.000"), "A", "RUN", "fast", ""],
        [dec("8.000"), "A", "RUN", "slow", ""],  # trailing unpaired
        [dec("12.345"), "B", "JUMP", "high", ""],
    ]
    store = EventStore(events, cfg.MEDIA)

    assert store.time_range_indices(dec("2.000"), dec("8.000")) == (1, 4)
    assert store.time_range_indices(2.5, 12.345) == (1, 5)
    assert store.time_range_indices(dec("20.000"), dec("30.000")) == (5, 5)
    assert store.time_range_indices(dec("10.000"), dec("5.000")) == (0, 0)

    # Spans crossing view_start (lo & 1 == 1) and trailing unpaired in MEDIA vs LIVE
    spans_mid = store.visible_state_spans({"RUN"}, 2.0, 4.0, include_modifiers=False)
    assert spans_mid == {("A", "RUN", ""): [(dec("1.000"), dec("5.000"), False)]}

    spans_media = store.visible_state_spans({"RUN"}, 6.0, 15.0, include_modifiers=False, open_end_time=15.0)
    assert spans_media == {("A", "RUN", ""): [(dec("8.000"), dec("15.0"), True)]}

    spans_live = store.visible_state_spans({"RUN"}, 6.0, 15.0, include_modifiers=False, open_end_time=10.0)
    assert spans_live == {("A", "RUN", ""): [(dec("8.000"), dec("10.0"), True)]}

    spans_mods = store.visible_state_spans({"RUN"}, 0.0, 15.0, include_modifiers=True, open_end_time=15.0)
    assert spans_mods[("A", "RUN", "fast")] == [(dec("1.000"), dec("5.000"), False)]
    assert spans_mods[("A", "RUN", "slow")] == [(dec("8.000"), dec("15.0"), True)]

    pts = store.visible_point_events({"RUN"}, 0.0, 15.0, include_modifiers=False)
    assert pts == {("A", "JUMP", ""): [dec("2.500")], ("B", "JUMP", ""): [dec("12.345")]}

    # find_row_index: exact Decimal, float matching Decimal, modifier filter, missing
    assert store.find_row_index(dec("12.345"), "B", "JUMP") == 4
    assert store.find_row_index(12.345, "B", "JUMP", "high") == 4
    assert store.find_row_index(12.345, "B", "JUMP", "wrong") is None
    assert store.find_row_index(dec("8.000"), "A", "RUN", "slow") == 3

    # Unsorted store fallback
    unsorted = EventStore(
        [
            [dec("9.000"), "A", "RUN", "", ""],
            [dec("1.000"), "A", "RUN", "", ""],
            [dec("5.000"), "A", "JUMP", "", ""],
        ],
        cfg.MEDIA,
    )
    assert unsorted.time_range_indices(dec("2.000"), dec("6.000")) == (0, 3)
    assert unsorted.visible_state_spans({"RUN"}, 0.0, 10.0) == {("A", "RUN", ""): [(dec("1.000"), dec("9.000"), False)]}
    assert unsorted.find_row_index(dec("5.000"), "A", "JUMP") == 2


def test_event_store_pixel_binning_bounds():
    events = [[dec(f"{i * 0.1:.3f}"), "S", "RUN", "", ""] for i in range(2000)]
    events += [[dec(f"{i * 0.1:.3f}"), "S", "TAP", "", ""] for i in range(2000)]
    store = EventStore(events, cfg.MEDIA)

    spans = store.visible_state_spans({"RUN"}, 0.0, 200.0, max_bins=100)
    pts = store.visible_point_events({"RUN"}, 0.0, 200.0, max_bins=100)
    assert 1 <= len(spans[("S", "RUN", "")]) <= 100
    assert 1 <= len(pts[("S", "TAP", "")]) <= 100


def test_timeline_widget_zero_matplotlib_import_in_fresh_subprocess():
    probe = """
import sys
from boris.timeline_widget import TimelineWidget
assert "matplotlib" not in sys.modules
assert "numpy" not in sys.modules
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    res = subprocess.run([sys.executable, "-c", probe], cwd=PROJECT_ROOT, capture_output=True, text=True, env=env, check=False)
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"


def test_timeline_widget_100k_events_paint_p95_under_8ms(qapp):
    events = [
        [dec(f"{i * 0.05:.3f}"), f"S{(i % 10) % 2}", f"STATE_{i % 10}" if (i % 10) < 5 else f"POINT_{i % 10}", "m1" if (i % 4 == 0) else "", ""]
        for i in range(100_000)
    ]
    store = EventStore(events, cfg.MEDIA)
    w = TimelineWidget()
    w.resize(1920, 300)
    w.state_events_list = [f"STATE_{i}" for i in range(5)]
    w.set_event_store(store)
    w.show()
    qapp.processEvents()

    img = QImage(1920, 300, QImage.Format.Format_ARGB32)

    # Warm up font/Qt rasterizer once and clear construction garbage before timing
    import gc

    w.set_view_range(0.0, 5000.0)
    w.render(img)
    gc.collect()

    # 1) Zoomed-out showing all 100,000 events (panning each frame to prevent trivial cache hits)
    times_out = []
    for k in range(25):
        w.set_view_range(0.0 + k * 0.5, 5000.0 + k * 0.5)
        t0 = time.perf_counter()
        w.render(img)
        times_out.append((time.perf_counter() - t0) * 1000.0)

    # 2) Zoomed-in 60s window panning each frame
    times_in = []
    for k in range(25):
        w.set_view_range(1000.0 + k * 5.0, 1060.0 + k * 5.0)
        t0 = time.perf_counter()
        w.render(img)
        times_in.append((time.perf_counter() - t0) * 1000.0)

    times_out.sort()
    times_in.sort()
    p95_out = times_out[int(0.95 * (len(times_out) - 1))]
    p95_in = times_in[int(0.95 * (len(times_in) - 1))]
    limit_ms = 20.0 if os.environ.get("CI") else 8.0
    assert p95_out < limit_ms, f"Zoomed-out 100k p95={p95_out:.2f}ms >= {limit_ms:.1f}ms (all={times_out})"
    assert p95_in < limit_ms, f"Zoomed-in 100k p95={p95_in:.2f}ms >= {limit_ms:.1f}ms (all={times_in})"
    w.close()


def test_timeline_rendering_modes_live_vs_media_audio_and_keypress(qapp):
    events = [
        [dec("10.000"), "A", "RUN", "fast", ""],
        [dec("20.000"), "A", "RUN", "fast", ""],
        [dec("25.000"), "A", "RUN", "slow", ""],  # unpaired
        [dec("15.000"), "", "TAP", "m1", ""],
    ]
    store = EventStore(events, cfg.MEDIA)
    w = TimelineWidget()
    w.resize(800, 260)
    w.state_events_list = ["RUN"]
    w.behav_color = {"RUN": "#22c55e", "TAP": "#ef4444"}
    w.set_event_store(store, time_offset=dec("5.000"))
    w.set_audio_peaks([-0.5, -0.8, -0.2], [0.5, 0.9, 0.3], duration_s=40.0, media_path="clip.mp4")
    w.plot_events(30.0, force_plot=True)

    img = QImage(800, 260, QImage.Format.Format_ARGB32)
    w.render(img)
    assert ("A", "RUN", "") in w._cached_state_spans
    # MEDIA mode extends unpaired span to view_end
    media_unpaired = [s for s in w._cached_state_spans[("A", "RUN", "")] if s[2]]
    assert len(media_unpaired) == 1
    assert float(media_unpaired[0][1]) == pytest.approx(w.view_end, abs=1e-3)

    # LIVE mode extends unpaired span to current_time
    w.observation_type = cfg.LIVE
    w._cache_key = None
    w.render(img)
    live_unpaired = [s for s in w._cached_state_spans[("A", "RUN", "")] if s[2]]
    assert len(live_unpaired) == 1
    assert float(live_unpaired[0][1]) == pytest.approx(30.0, abs=1e-3)

    # Toggle groupby -> modifiers
    w.change_mode()
    assert w.groupby == "modifiers"
    assert w.pb_mode.text() == "Show behaviors w/o modifiers"
    w.render(img)
    assert ("A", "RUN", "fast") in w._cached_state_spans
    assert ("A", "RUN", "slow") in w._cached_state_spans

    # Interval buttons & KeyPress forwarding
    before_iv = w.interval
    w.time_interval_changed(1)
    assert w.interval == before_iv + 5.0
    w.time_interval_changed(-1)
    assert w.interval == before_iv

    received: list[QEvent] = []
    w.sendEvent.connect(received.append)
    ke = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier, "a")
    assert w.eventFilter(w, ke) is True
    assert len(received) == 1

    # Clearing audio peaks works cleanly
    w.set_audio_peaks(None, None, 0.0)
    w.render(img)
    w.close()


def test_timeline_wheel_zoom_pan_and_scrub_with_time_offset(qapp):
    store = EventStore([[dec("115.000"), "A", "TAP", "", ""]], cfg.MEDIA)
    seeks: list[dec] = []
    w = TimelineWidget()
    w.resize(800, 240)
    w.set_event_store(store, time_offset=dec("100.000"), seek_cb=seeks.append)
    w.set_view_range(90.0, 150.0)

    # Wheel zoom centered on cursor timestamp
    cursor_x = w.time_to_x(120.0)
    t_before = w.x_to_time(cursor_x)
    w.wheelEvent(_wheel_event(cursor_x, 100.0, dy=120))
    assert w.interval < 60.0
    assert w.x_to_time(cursor_x) == pytest.approx(t_before, abs=1e-6)

    # Shift+wheel horizontal pan
    vs_before = w.view_start
    w.wheelEvent(_wheel_event(cursor_x, 100.0, dy=120, mods=Qt.KeyboardModifier.ShiftModifier))
    assert w.view_start < vs_before

    # Middle-drag horizontal pan
    vs_mid = w.view_start
    w.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, 400.0, 100.0, Qt.MouseButton.MiddleButton))
    w.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, 300.0, 100.0, Qt.MouseButton.MiddleButton))
    w.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, 300.0, 100.0, Qt.MouseButton.MiddleButton, Qt.MouseButton.NoButton))
    assert w.view_start > vs_mid

    # Click ruler to scrub: display time 125.0 - time_offset 100.0 = 25.000
    w.set_view_range(90.0, 150.0)
    seeks.clear()
    w.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, w.time_to_x(125.0), 10.0, Qt.MouseButton.LeftButton))
    w.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, w.time_to_x(125.0), 10.0, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
    assert len(seeks) == 1
    assert abs(seeks[0] - dec("25.000")) <= dec("0.200")

    # Click before time_offset (display time 95.0 < 100.0) clamps obs_local to 0.000
    seeks.clear()
    w.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, w.time_to_x(95.0), 10.0, Qt.MouseButton.LeftButton))
    w.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, w.time_to_x(95.0), 10.0, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
    assert seeks == [dec("0.000")]
    w.close()


def test_timeline_drag_edit_atomic_store_model_and_undo_redo(qapp):
    obs_id = "obs1"
    events = [
        [dec("10.000"), "A", "RUN", "fast", "", cfg.NA],
        [dec("20.000"), "A", "RUN", "fast", "", cfg.NA],
        [dec("15.000"), "A", "TAP", "", "", cfg.NA],
    ]
    events.sort(key=lambda r: (r[0], r[1], r[2]))
    store = EventStore(events, cfg.MEDIA)

    class _DummyWindow(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.observationId = obs_id
            self.pj = {cfg.OBSERVATIONS: {obs_id: {cfg.EVENTS: events, cfg.TYPE: cfg.MEDIA, cfg.TIME_OFFSET: dec("0.000")}}}
            self.playerType = cfg.MEDIA
            self.projectChanged = False
            self.project = False

        def get_event_store(self, _oid=None):
            return store

        def project_changed(self):
            self.projectChanged = True

    win = _DummyWindow()
    stack = event_undo.init_undo_stack(win)

    model = EventsTableModel()
    model.bind(store, header=cfg.TW_EVENTS_FIELDS[cfg.MEDIA], time_format=cfg.S, observation_type=cfg.MEDIA, state_codes=["RUN"])

    w = TimelineWidget()
    w.resize(800, 240)
    w.state_events_list = ["RUN"]
    w.set_event_store(store, commit_edit_cb=lambda idx, t: core.MainWindow._timeline_commit_edit(win, idx, t))
    w.set_view_range(0.0, 40.0)

    # 1) Drag point event TAP (at 15.0s) past RUN STOP (20.0s) to 25.0s -> re-sorts atomically!
    tap_lane_idx = 1  # ("A", "RUN", "") is 0, ("A", "TAP", "") is 1
    tap_y = _lane_center_y(w, tap_lane_idx)
    x_start = w.time_to_x(15.0)
    x_end = w.time_to_x(25.0)

    w.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, x_start, tap_y, Qt.MouseButton.LeftButton))
    w.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, x_end, tap_y, Qt.MouseButton.LeftButton))
    # Live preview MUST NOT mutate store or undo stack before release
    assert stack.count() == 0
    assert [r[0] for r in store.events] == [dec("10.000"), dec("15.000"), dec("20.000")]

    w.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, x_end, tap_y, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
    assert stack.count() == 1
    assert [r[2] for r in store.events] == ["RUN", "RUN", "TAP"]
    moved_t = store.events[2][0]
    assert abs(moved_t - dec("25.000")) <= dec("0.200")
    assert model.data(model.index(2, 0)) == f"{moved_t:.3f}"

    # Undo restores exact original timestamp & row order in both EventStore and EventsTableModel
    stack.undo()
    assert [r[0] for r in store.events] == [dec("10.000"), dec("15.000"), dec("20.000")]
    assert [r[2] for r in store.events] == ["RUN", "TAP", "RUN"]
    assert model.data(model.index(1, 0)) == "15.000"

    # Redo reapplies exact move
    stack.redo()
    assert store.events[2][0] == moved_t
    assert model.data(model.index(2, 0)) == f"{moved_t:.3f}"

    # 2) Drag RUN STOP boundary (at 20.0s) to 18.0s
    run_y = _lane_center_y(w, 0)
    sx, ex = w.time_to_x(20.0), w.time_to_x(18.0)
    w.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, sx, run_y, Qt.MouseButton.LeftButton))
    w.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, ex, run_y, Qt.MouseButton.LeftButton))
    w.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, ex, run_y, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
    assert stack.count() == 2
    stop_t = store.events[1][0]
    assert abs(stop_t - dec("18.000")) <= dec("0.200")
    assert model.data(model.index(1, 0)) == f"{stop_t:.3f}"

    stack.undo()
    assert store.events[1][0] == dec("20.000")
    assert model.data(model.index(1, 0)) == "20.000"

    model.bind(None, header=[], time_format=cfg.S, observation_type=cfg.MEDIA, state_codes=[])
    w.close()


def test_timeline_auto_repaint_on_store_mutation_and_zero_leaked_listeners(qapp):
    store1 = EventStore([[dec("1.000"), "A", "TAP", "", ""]], cfg.MEDIA)
    store2 = EventStore([[dec("2.000"), "B", "TAP", "", ""]], cfg.MEDIA)

    w = TimelineWidget()
    w.resize(600, 200)
    w.set_event_store(store1)
    assert len(store1._listeners) == 1

    # Prime cache then mutate store -> cache invalidated and update() called
    w.set_view_range(0.0, 10.0)
    w._ensure_visible_data(400.0)
    assert w._cache_key is not None
    update_spy = Mock(wraps=w.update)
    w.update = update_spy
    store1.insert([dec("3.000"), "A", "TAP", "", ""], keep_sorted=True)
    assert w._cache_key is None
    assert update_spy.call_count >= 1

    # Rebinding detaches store1 listener cleanly
    w.set_event_store(store2)
    assert len(store1._listeners) == 0
    assert len(store2._listeners) == 1

    # Closing detaches store2 listener cleanly
    w.close()
    assert len(store2._listeners) == 0


def test_core_show_plot_widget_and_update_realtime_plot_integration(qapp):
    obs_id = "obs1"
    events = [[dec("12.000"), "A", "RUN", "", "", cfg.NA], [dec("18.000"), "A", "RUN", "", "", cfg.NA]]
    store = EventStore(events, cfg.MEDIA)
    win = SimpleNamespace(
        observationId=obs_id,
        playerType=cfg.MEDIA,
        dw_player=[SimpleNamespace(player=SimpleNamespace(pause=True))],
        plot_timer=SimpleNamespace(start=Mock()),
        pj={
            cfg.ETHOGRAM: {"0": {cfg.BEHAVIOR_CODE: "RUN", cfg.TYPE: cfg.STATE_EVENT}},
            cfg.OBSERVATIONS: {obs_id: {cfg.EVENTS: events, cfg.TYPE: cfg.MEDIA, cfg.TIME_OFFSET: dec("5.000")}},
        },
        get_event_store=lambda _oid=None: store,
        getLaps=lambda: dec("10.000"),
        signal_from_widget=Mock(),
        seek_mediaplayer=Mock(),
        update_visualizations=Mock(),
        project_changed=Mock(),
    )
    win._timeline_seek = lambda t: core.MainWindow._timeline_seek(win, t)
    win._timeline_commit_edit = lambda idx, t: core.MainWindow._timeline_commit_edit(win, idx, t)
    win._bind_timeline_widget = lambda w: core.MainWindow._bind_timeline_widget(win, w)
    win.update_realtime_plot = lambda force_plot=False: core.MainWindow.update_realtime_plot(win, force_plot=force_plot)

    core.MainWindow.show_plot_widget(win, cfg.EVENTS_PLOT)
    assert isinstance(win.plot_events, TimelineWidget)
    assert win.plot_events.event_store is store
    assert win.plot_events.time_offset == dec("5.000")
    assert win.plot_events.current_time == pytest.approx(15.0, abs=1e-3)

    # Scrubbing calls seek_mediaplayer with offset-subtracted observation-local time
    win.plot_events._scrub_to_x(win.plot_events.time_to_x(25.0))
    assert win.seek_mediaplayer.call_count == 1
    assert abs(win.seek_mediaplayer.call_args[0][0] - dec("20.000")) <= dec("0.200")
    assert win.update_visualizations.call_count == 1

    win.plot_events.close()
    assert len(store._listeners) == 0
