"""Tests for persistent incremental EventsTableModel and EventsFilterProxyModel."""

from __future__ import annotations

import copy
import gc
import math
import os
import time
from collections import deque
from decimal import Decimal as dec
from unittest.mock import patch

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtTest import QAbstractItemModelTester
from PySide6.QtWidgets import QAbstractItemView, QApplication, QTableView

from boris import config as cfg
from boris import core, event_operations, event_store, events_table_model, observation_operations, state_events, write_event

OBS_ID = "obs_model"


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    yield app


def _make_project(events: list[list], obs_type: str = cfg.LIVE) -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj[cfg.TIME_FORMAT] = cfg.S
    pj[cfg.PROJECT_DATE] = "2026-12-14T00:00:00"
    pj[cfg.PROJECT_NAME] = "events_model_test"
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
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_KEY: "m",
            cfg.BEHAVIOR_CODE: "Move",
            cfg.DESCRIPTION: "",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
            cfg.COLOR: "",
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
            cfg.COLOR: "",
        },
    }
    pj[cfg.OBSERVATIONS][OBS_ID] = {
        cfg.TYPE: obs_type,
        "date": "2026-12-14T00:00:00",
        cfg.DESCRIPTION: "",
        cfg.TIME_OFFSET: dec("0.000"),
        cfg.EVENTS: events,
        cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
        cfg.INDEPENDENT_VARIABLES: {},
    }
    return pj


def _build_window(qapp, events: list[list], obs_type: str = cfg.LIVE) -> core.MainWindow:
    win = core.MainWindow("", no_first_launch_dialog=True)
    win.undo_queue = deque()
    win.undo_description = deque()
    win.results_objects = []
    win.processes = []
    win.overlays = {}
    win.MPV_IPC_MODE = False
    pj = _make_project(events, obs_type=obs_type)
    win.load_project("events_model_test.boris", False, pj)
    err = observation_operations.load_observation(win, OBS_ID, mode=cfg.OBS_START)
    assert err == ""
    win.liveObservationStarted = True
    win.currentSubject = "Alice"
    win.getLaps = lambda _n=0: dec("10.000")
    return win


def _teardown_window(qapp, win: core.MainWindow) -> None:
    if getattr(win, "automaticBackupTimer", None) is not None:
        win.automaticBackupTimer.stop()
    win.detach_event_store()
    tv = getattr(win, "tv_events", None)
    if tv is not None:
        model = tv.model()
        tv.setModel(None)
        if model is not None:
            model.deleteLater()
    win.pj = {}
    win.undo_queue.clear()
    win.undo_description.clear()
    win.results_objects.clear()
    win.event_state = []
    win.tv_idx2events_idx = []
    if "getLaps" in getattr(win, "__dict__", {}):
        del win.__dict__["getLaps"]
    win.hide()
    win.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    pos = (len(ordered) - 1) * (p / 100.0)
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def test_persistent_model_identity_across_edits_and_filters(qapp):
    events = [
        [dec("1.000"), "Alice", "Rest", "", "e0"],
        [dec("2.000"), "Alice", "Call", "", "e1"],
        [dec("3.000"), "Alice", "Rest", "", "e2"],
    ]
    win = _build_window(qapp, events)
    try:
        proxy_before = win.tv_events.model()
        assert isinstance(proxy_before, events_table_model.EventsFilterProxyModel)
        source_before = proxy_before.sourceModel()
        assert isinstance(source_before, events_table_model.EventsTableModel)

        set_model_calls: list[object] = []
        orig_set_model = win.tv_events.setModel
        win.tv_events.setModel = lambda m: (set_model_calls.append(m), orig_set_model(m))

        # Insert via write_event
        ev_ins = {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_CODE: "Call",
            cfg.SUBJECT: "Bob",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.COMMENT: "inserted",
        }
        assert write_event.write_event(win, ev_ins, dec("2.500")) == 0
        assert win.tv_events.model() is proxy_before
        assert win.tv_events.model().sourceModel() is source_before
        assert proxy_before.rowCount() == 4

        # Edit via write_event (in-place and moving timestamp)
        ev_edit = dict(ev_ins, **{cfg.COMMENT: "edited", "row": 2})
        assert write_event.write_event(win, ev_edit, dec("4.500")) == 0
        assert win.tv_events.model() is proxy_before
        assert win.tv_events.model().sourceModel() is source_before
        assert proxy_before.rowCount() == 4

        # Filter and unfilter via load_tw_events
        win.filtered_subjects = ["Alice"]
        win.load_tw_events(OBS_ID)
        assert win.tv_events.model() is proxy_before
        assert win.tv_events.model().sourceModel() is source_before
        assert proxy_before.rowCount() == 3

        win.filtered_subjects = []
        win.load_tw_events(OBS_ID)
        assert proxy_before.rowCount() == 4

        # Delete via delete_selected_events
        win.tv_events.clearSelection()
        win.tv_events.selectRow(1)
        event_operations.delete_selected_events(win)
        assert win.tv_events.model() is proxy_before
        assert win.tv_events.model().sourceModel() is source_before
        assert proxy_before.rowCount() == 3

        # Time format change updates display without replacing model
        win.config_param["time_format"] = cfg.HHMMSS
        win.load_tw_events(OBS_ID)
        assert win.tv_events.model() is proxy_before
        assert ":" in proxy_before.index(0, 0).data()

        assert set_model_calls == []
    finally:
        _teardown_window(qapp, win)


def test_preserves_scroll_selection_and_column_widths_on_single_edits(qapp):
    events = [[dec(i) / dec(10), "Alice", "Call", "", f"row-{i}"] for i in range(400)]
    win = _build_window(qapp, events)
    try:
        win.resize(900, 600)
        win.tv_events.resize(700, 300)
        win.show()
        qapp.processEvents()

        # Customize column widths, scroll position, and selection
        win.tv_events.setColumnWidth(0, 141)
        win.tv_events.setColumnWidth(2, 163)
        win.tv_events.verticalScrollBar().setValue(120)
        win.tv_events.clearSelection()
        win.tv_events.selectRow(125)
        qapp.processEvents()

        scroll_before = win.tv_events.verticalScrollBar().value()
        assert scroll_before > 0

        # Insert below viewport via EventStore + load_tw_events
        store = win.get_event_store(OBS_ID)
        store.insert([dec("35.050"), "Alice", "Call", "", "new-tail"], keep_sorted=True)
        win.load_tw_events(OBS_ID)
        qapp.processEvents()
        assert win.tv_events.verticalScrollBar().value() == scroll_before
        assert [idx.row() for idx in win.tv_events.selectionModel().selectedRows()] == [125]
        assert win.tv_events.columnWidth(0) == 141
        assert win.tv_events.columnWidth(2) == 163

        # Edit below viewport
        store.replace(350, [dec("35.050"), "Alice", "Call", "", "edited-tail"], keep_sorted=True)
        win.load_tw_events(OBS_ID)
        qapp.processEvents()
        assert win.tv_events.verticalScrollBar().value() == scroll_before
        assert [idx.row() for idx in win.tv_events.selectionModel().selectedRows()] == [125]
        assert win.tv_events.columnWidth(0) == 141
        assert win.tv_events.columnWidth(2) == 163

        # Delete below viewport
        store.delete_indices([350])
        win.load_tw_events(OBS_ID)
        qapp.processEvents()
        assert win.tv_events.verticalScrollBar().value() == scroll_before
        assert [idx.row() for idx in win.tv_events.selectionModel().selectedRows()] == [125]
        assert win.tv_events.columnWidth(0) == 141
        assert win.tv_events.columnWidth(2) == 163
    finally:
        _teardown_window(qapp, win)


def test_start_stop_pairing_computed_before_proxy_filtering(qapp):
    events = [
        [dec("1.000"), "Alice", "Rest", "m1", "a-start-1"],  # 0: START
        [dec("2.000"), "Bob", "Rest", "m1", "b-start-1"],    # 1: START
        [dec("3.000"), "Alice", "Rest", "m1", "a-stop-1"],   # 2: STOP
        [dec("4.000"), "Alice", "Call", "", "a-point"],      # 3: ""
        [dec("5.000"), "Alice", "Rest", "m1", "a-start-2"],  # 4: START
        [dec("6.000"), "Bob", "Rest", "m1", "b-stop-1"],     # 5: STOP
        [dec("7.000"), "Alice", "Rest", "m1", "a-stop-2"],   # 6: STOP
    ]
    win = _build_window(qapp, events)
    try:
        proxy = win.tv_events.model()
        assert isinstance(proxy, events_table_model.EventsFilterProxyModel)
        type_col = cfg.TW_OBS_FIELD[cfg.LIVE]["type"]
        comment_col = cfg.TW_OBS_FIELD[cfg.LIVE]["comment"]

        # Filter to ONLY STOP events -> must keep authoritative STOP labels from unfiltered parity
        proxy.set_filters(state_types=(cfg.STOP,))
        assert proxy.rowCount() == 3
        assert [proxy.index(r, type_col).data() for r in range(proxy.rowCount())] == [cfg.STOP, cfg.STOP, cfg.STOP]
        assert [proxy.index(r, comment_col).data() for r in range(proxy.rowCount())] == ["a-stop-1", "b-stop-1", "a-stop-2"]
        assert list(win.tv_idx2events_idx) == [2, 5, 6]

        # Filter to a time window that starts mid-state [2.5, 6.5] -> index 2 must STILL be STOP, index 4 START, index 5 STOP
        proxy.set_filters(time_range=(dec("2.500"), dec("6.500")))
        assert list(win.tv_idx2events_idx) == [2, 3, 4, 5]
        assert [proxy.index(r, type_col).data() for r in range(proxy.rowCount())] == [cfg.STOP, "", cfg.START, cfg.STOP]

        # Filter by behavior + modifier + comment while inserting an earlier state event that flips parity!
        proxy.set_filters(subjects=("Alice",), behaviors=("Rest",), state_types=(cfg.STOP,))
        assert list(win.tv_idx2events_idx) == [2, 6]

        store = win.get_event_store(OBS_ID)
        # Insert an extra ("Alice", "Rest", "m1") at t=0.500 -> flips all later Alice/Rest/m1 rows!
        # Source rows for Alice/Rest/m1 become: 0(0.5 START), 1(1.0 STOP), 3(3.0 START), 5(5.0 STOP), 7(7.0 START)
        store.insert([dec("0.500"), "Alice", "Rest", "m1", "a-early"], keep_sorted=True)
        assert list(win.tv_idx2events_idx) == [1, 5]
        assert [proxy.index(r, type_col).data() for r in range(proxy.rowCount())] == [cfg.STOP, cfg.STOP]
        assert [proxy.index(r, comment_col).data() for r in range(proxy.rowCount())] == ["a-start-1", "a-start-2"]
    finally:
        _teardown_window(qapp, win)


def test_proxy_to_source_mapping_for_filtered_selection_edit_and_delete(qapp):
    events = [
        [dec("1.000"), "Alice", "Rest", "", "r0"],
        [dec("2.000"), "Bob", "Call", "", "r1"],
        [dec("3.000"), "Alice", "Rest", "", "r2"],
        [dec("4.000"), "Bob", "Move", "", "r3"],
        [dec("5.000"), "Bob", "Move", "", "r4"],
    ]
    win = _build_window(qapp, events)
    try:
        win.filtered_subjects = ["Bob"]
        win.load_tw_events(OBS_ID)

        # Visible rows are source indices [1, 3, 4]
        assert win.tv_idx2events_idx == [1, 3, 4]
        assert win.map_tv_row_to_event_idx(0) == 1
        assert win.map_tv_row_to_event_idx(1) == 3
        assert win.map_tv_row_to_event_idx(2) == 4
        assert win.map_event_idx_to_tv_row(0) == -1
        assert win.map_event_idx_to_tv_row(3) == 1
        assert 3 in win.tv_idx2events_idx
        assert 0 not in win.tv_idx2events_idx

        # Select visible proxy row 1 (source row 3: Bob Move "r3") and delete it
        win.tv_events.clearSelection()
        win.tv_events.selectRow(1)
        assert win.selected_event_indices() == [3]

        event_operations.delete_selected_events(win)
        comments = [row[4] for row in win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]]
        assert comments == ["r0", "r1", "r2", "r4"]
        assert win.tv_idx2events_idx == [1, 3]
        # Remaining Bob Move ("r4") flipped from STOP -> START on authoritative source model
        type_col = cfg.TW_OBS_FIELD[cfg.LIVE]["type"]
        assert win.tv_events.model().index(1, type_col).data() == cfg.START

        # Edit visible proxy row 1 (source row 3) via write_event
        ev_edit = {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_CODE: "Move",
            cfg.SUBJECT: "Bob",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.COMMENT: "r4-edited",
            "row": win.map_tv_row_to_event_idx(1),
        }
        assert write_event.write_event(win, ev_edit, dec("5.000")) == 0
        assert win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS][3][4] == "r4-edited"
    finally:
        _teardown_window(qapp, win)


def test_qt_model_tester_contract_on_source_and_proxy(qapp):
    events = [
        [dec("1.000"), "Alice", "Rest", "m1", "c0"],
        [dec("2.000"), "Bob", "Call", "", "c1"],
        [dec("3.000"), "Alice", "Rest", "m1", "c2"],
        [dec("4.000"), "Alice", "Move", "", "c3"],
    ]
    store = event_store.EventStore(events, cfg.LIVE)
    proxy = events_table_model.EventsFilterProxyModel()
    model = events_table_model.EventsTableModel(proxy)
    proxy.setSourceModel(model)

    model_tester = QAbstractItemModelTester(model, QAbstractItemModelTester.FailureReportingMode.Fatal)
    proxy_tester = QAbstractItemModelTester(proxy, QAbstractItemModelTester.FailureReportingMode.Fatal)
    try:
        header = [f.capitalize() for f in cfg.TW_EVENTS_FIELDS[cfg.LIVE]]
        model.bind(store, header=header, time_format=cfg.S, observation_type=cfg.LIVE, state_codes=("Rest", "Move"))

        # Insert single, insert_many, replace in-place, move, delete small, filter, unfilter, sort, bulk delete
        store.insert([dec("1.500"), "Alice", "Rest", "m1", "ins"], keep_sorted=True)
        store.insert_many(
            [[dec("2.500"), "Bob", "Move", "", "m1"], [dec("3.500"), "Bob", "Move", "", "m2"]],
            keep_sorted=True,
        )
        store.replace(1, [dec("1.500"), "Alice", "Rest", "m1", "ins-edited"], keep_sorted=True)
        store.replace(1, [dec("5.500"), "Alice", "Rest", "m1", "moved"], keep_sorted=True)
        proxy.set_filters(subjects=("Alice",))
        store.delete_indices([0, 2])
        proxy.clear_filters()
        store.sort()
        store.replace_all([[dec("1.000"), "Alice", "Call", "", "fresh"]])
        store.delete_indices([0])
        assert model.rowCount() == 0
        assert proxy.rowCount() == 0
    finally:
        del proxy_tester
        del model_tester
        model.detach()
        store.detach()
        proxy.deleteLater()
        qapp.processEvents()


def test_50k_single_event_insert_edit_delete_under_5ms_p95(qapp):
    n_events = 50_000
    subjects = ("Alice", "Bob", "Carol")
    behaviors = ("Rest", "Move", "Call", "Jump")
    quant = dec("0.001")
    ten = dec(10)
    events = [
        [
            (dec(i) / ten).quantize(quant),
            subjects[i % 3],
            behaviors[i % 4],
            "" if behaviors[i % 4] in ("Call", "Jump") else ("m1" if (i // 4) % 2 == 0 else "m2"),
            "",
        ]
        for i in range(n_events)
    ]

    store = event_store.EventStore(events, cfg.LIVE)
    view = QTableView()
    view.resize(800, 400)
    proxy = events_table_model.EventsFilterProxyModel(view)
    model = events_table_model.EventsTableModel(proxy)
    proxy.setSourceModel(model)
    view.setModel(proxy)
    header = [f.capitalize() for f in cfg.TW_EVENTS_FIELDS[cfg.LIVE]]
    model.bind(store, header=header, time_format=cfg.S, observation_type=cfg.LIVE, state_codes=("Rest", "Move"))
    view.show()
    view.verticalScrollBar().setValue(25_000)
    qapp.processEvents()

    try:
        mid_t = events[25_000][0] + dec("0.050")
        insert_times: list[float] = []
        edit_times: list[float] = []
        delete_times: list[float] = []

        # Warmup
        for _ in range(2):
            idx = store.insert([mid_t, "Alice", "Rest", "m1", "w"], keep_sorted=True)
            qapp.processEvents()
            store.replace(idx, [mid_t, "Alice", "Rest", "m1", "w2"], keep_sorted=True)
            qapp.processEvents()
            store.delete_indices([idx])
            qapp.processEvents()

        # Measured iterations (alternating point and state events in the middle of 50,000 rows)
        model_insert_times: list[float] = []
        model_edit_times: list[float] = []
        model_delete_times: list[float] = []
        for i in range(15):
            row = [mid_t, "Alice", "Rest" if i % 2 == 0 else "Call", "m1" if i % 2 == 0 else "", f"i{i}"]
            t0 = time.perf_counter()
            idx = store.insert(row, keep_sorted=True)
            t_mut = time.perf_counter()
            qapp.processEvents()
            t_done = time.perf_counter()
            model_insert_times.append((t_mut - t0) * 1000.0)
            insert_times.append((t_done - t0) * 1000.0)

            edited = [mid_t, "Alice", "Rest" if i % 2 == 0 else "Jump", "m1" if i % 2 == 0 else "", f"e{i}"]
            t0 = time.perf_counter()
            store.replace(idx, edited, keep_sorted=True)
            t_mut = time.perf_counter()
            qapp.processEvents()
            t_done = time.perf_counter()
            model_edit_times.append((t_mut - t0) * 1000.0)
            edit_times.append((t_done - t0) * 1000.0)

            t0 = time.perf_counter()
            store.delete_indices([idx])
            t_mut = time.perf_counter()
            qapp.processEvents()
            t_done = time.perf_counter()
            model_delete_times.append((t_mut - t0) * 1000.0)
            delete_times.append((t_done - t0) * 1000.0)

        move_times: list[float] = []
        model_move_times: list[float] = []
        for i in range(10):
            src_idx = 25_000
            target_t = events[25_200][0] + dec("0.050")
            orig = list(events[src_idx])
            moved = [target_t, *orig[1:]]
            t0 = time.perf_counter()
            new_idx = store.replace(src_idx, moved, keep_sorted=True)
            t_mut = time.perf_counter()
            qapp.processEvents()
            t_done = time.perf_counter()
            model_move_times.append((t_mut - t0) * 1000.0)
            move_times.append((t_done - t0) * 1000.0)
            store.replace(new_idx, orig, keep_sorted=True)
            qapp.processEvents()

        # Incremental store + model + proxy update stays < 5 ms p95 on every environment (including shared CI VMs).
        assert _percentile(model_insert_times, 95.0) < 5.0, f"50k model insert p95={_percentile(model_insert_times, 95.0):.2f}ms"
        assert _percentile(model_edit_times, 95.0) < 5.0, f"50k model edit p95={_percentile(model_edit_times, 95.0):.2f}ms"
        assert _percentile(model_delete_times, 95.0) < 5.0, f"50k model delete p95={_percentile(model_delete_times, 95.0):.2f}ms"
        assert _percentile(model_move_times, 95.0) < 5.0, f"50k model move p95={_percentile(model_move_times, 95.0):.2f}ms"

        # Full cycle including Qt offscreen raster processEvents() (< 5 ms locally; < 15 ms on virtualized CI runners).
        paint_budget_ms = 15.0 if os.environ.get("CI") == "true" else 5.0
        assert _percentile(insert_times, 95.0) < paint_budget_ms, f"50k insert+paint p95={_percentile(insert_times, 95.0):.2f}ms"
        assert _percentile(edit_times, 95.0) < paint_budget_ms, f"50k edit+paint p95={_percentile(edit_times, 95.0):.2f}ms"
        assert _percentile(delete_times, 95.0) < paint_budget_ms, f"50k delete+paint p95={_percentile(delete_times, 95.0):.2f}ms"
        assert _percentile(move_times, 95.0) < paint_budget_ms, f"50k move+paint p95={_percentile(move_times, 95.0):.2f}ms"
    finally:
        model.detach()
        store.detach()
        view.setModel(None)
        proxy.deleteLater()
        view.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_filtered_cursor_row_and_unsorted_and_media_frame_fallback(qapp):
    # Filtered get_events_current_row maps source cursor row to visible proxy row
    events = [
        [dec("1.000"), "Alice", "Rest", "", "a0"],
        [dec("2.000"), "Bob", "Call", "", "b0"],
        [dec("3.000"), "Alice", "Rest", "", "a1"],
        [dec("4.000"), "Bob", "Call", "", "b1"],
    ]
    win = _build_window(qapp, events)
    try:
        win.filtered_subjects = ["Bob"]
        win.load_tw_events(OBS_ID)
        win.getLaps = lambda _n=0: dec("2.500")
        win.get_events_current_row()
        delegate = win.tv_events.itemDelegate()
        # Source row at t=2.500 (tracking_cursor_above_event=False) is 2; next visible Bob row is source 3 -> proxy row 1
        assert delegate.row == 1
    finally:
        _teardown_window(qapp, win)

    # Unsorted events fallback & MEDIA missing frame_index padding
    media_events = [
        [dec("5.000"), "Alice", "Rest", "", "late"],
        [dec("1.000"), "Alice", "Rest", "", "early"],
    ]
    store = event_store.EventStore(media_events, cfg.MEDIA)
    model = events_table_model.EventsTableModel()
    try:
        header = [f.capitalize() for f in cfg.TW_EVENTS_FIELDS[cfg.MEDIA]]
        model.bind(store, header=header, time_format=cfg.S, observation_type=cfg.MEDIA, state_codes=("Rest",))
        type_col = cfg.TW_OBS_FIELD[cfg.MEDIA]["type"]
        frame_col = cfg.TW_OBS_FIELD[cfg.MEDIA][cfg.FRAME_INDEX]
        assert model.index(0, type_col).data() == cfg.START
        assert model.index(1, type_col).data() == cfg.STOP
        assert model.index(0, frame_col).data().is_nan()
    finally:
        model.detach()
        store.detach()
        model.deleteLater()
        qapp.processEvents()


def test_mainwindow_teardown_leaves_zero_leaked_models_and_stores(qapp):
    gc.collect()
    base_stores = event_store.active_store_count()
    base_windows = sum(isinstance(o, core.MainWindow) for o in gc.get_objects())
    base_models = sum(isinstance(o, events_table_model.EventsTableModel) for o in gc.get_objects())
    base_proxies = sum(isinstance(o, events_table_model.EventsFilterProxyModel) for o in gc.get_objects())

    events = [
        [dec("1.000"), "Alice", "Rest", "m1", "a"],
        [dec("2.000"), "Alice", "Rest", "m1", "b"],
    ]
    screen_conns: list[object] = []
    orig_instance = core.QApplication.instance

    class _ProxySig:
        def __init__(self, sig):
            self._sig = sig

        def connect(self, *args, **kwargs):
            conn = self._sig.connect(*args, **kwargs)
            screen_conns.append(conn)
            return conn

        def __getattr__(self, name):
            return getattr(self._sig, name)

    class _AppWrap:
        def __init__(self, real):
            self._real = real
            self.screenRemoved = _ProxySig(real.screenRemoved)

        def __getattr__(self, name):
            return getattr(self._real, name)

    with patch.object(core.QApplication, "instance", staticmethod(lambda: _AppWrap(orig_instance() or qapp))):
        win = _build_window(qapp, events)

    win.filtered_subjects = ["Alice"]
    win.load_tw_events(OBS_ID)
    for conn in screen_conns:
        try:
            qapp.screenRemoved.disconnect(conn)
        except (RuntimeError, TypeError):
            pass
    screen_conns.clear()

    _teardown_window(qapp, win)
    del win
    gc.collect()

    assert event_store.active_store_count() == base_stores
    assert sum(isinstance(o, core.MainWindow) for o in gc.get_objects()) == base_windows
    assert sum(isinstance(o, events_table_model.EventsTableModel) for o in gc.get_objects()) == base_models
    assert sum(isinstance(o, events_table_model.EventsFilterProxyModel) for o in gc.get_objects()) == base_proxies


def test_f5_external_append_and_query_before_bind_syncs_proxy(qapp):
    events = [[dec(i), "Alice", "Call", "", ""] for i in range(3)]
    store = event_store.EventStore(events, cfg.LIVE)
    model = events_table_model.EventsTableModel()
    proxy = events_table_model.EventsFilterProxyModel()
    proxy.setSourceModel(model)
    header = [f.capitalize() for f in cfg.TW_EVENTS_FIELDS[cfg.LIVE]]
    try:
        model.bind(store, header=header, time_format=cfg.S, observation_type=cfg.LIVE, state_codes=())
        assert proxy.rowCount() == 3

        events.append([dec(3), "Alice", "Call", "", ""])
        assert store.has_duplicate(dec(3), "Alice", "Call") is True
        model.bind(store, header=header, time_format=cfg.S, observation_type=cfg.LIVE, state_codes=())
        assert proxy.rowCount() == 4
    finally:
        model.detach()
        store.detach()
        proxy.deleteLater()
        model.deleteLater()
        qapp.processEvents()


def test_f7_50k_filtered_single_row_edit_under_5ms_p95(qapp):
    events = [[dec(i) / dec(10), "Alice", "Call", "", ""] for i in range(50_000)]
    store = event_store.EventStore(events, cfg.LIVE)
    view = QTableView()
    view.resize(800, 400)
    proxy = events_table_model.EventsFilterProxyModel(view)
    model = events_table_model.EventsTableModel(proxy)
    proxy.setSourceModel(model)
    view.setModel(proxy)
    header = [f.capitalize() for f in cfg.TW_EVENTS_FIELDS[cfg.LIVE]]
    model.bind(store, header=header, time_format=cfg.S, observation_type=cfg.LIVE, state_codes=())
    proxy.set_filters(subjects=("Alice",))
    view.show()
    view.verticalScrollBar().setValue(25_000)
    qapp.processEvents()
    try:
        assert proxy.rowCount() == 50_000
        mut_ms: list[float] = []
        full_ms: list[float] = []
        for i in range(22):
            subj = "Bob" if i % 2 == 0 else "Alice"
            t0 = time.perf_counter()
            store.replace(25_000, [dec(25_000) / dec(10), subj, "Call", "", ""], keep_sorted=True)
            t_mut = time.perf_counter()
            qapp.processEvents()
            t_done = time.perf_counter()
            assert proxy.rowCount() == (49_999 if subj == "Bob" else 50_000)
            if i >= 2:
                mut_ms.append((t_mut - t0) * 1000.0)
                full_ms.append((t_done - t0) * 1000.0)
        assert _percentile(mut_ms, 95.0) < 5.0, f"50k filtered edit mut p95={_percentile(mut_ms, 95.0):.2f}ms"
        paint_budget = 15.0 if os.environ.get("CI") == "true" else 5.0
        assert _percentile(full_ms, 95.0) < paint_budget, f"50k filtered edit+paint p95={_percentile(full_ms, 95.0):.2f}ms"
    finally:
        model.detach()
        store.detach()
        view.setModel(None)
        proxy.deleteLater()
        view.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_f8_move_selection_images_delete_scroll_and_filtered_fix(qapp):
    # (1) Moving selected LIVE row 1 from 3 s to 6 s preserves selection on moved row
    win = _build_window(
        qapp,
        [
            [dec("1.000"), "Alice", "Call", "", "a"],
            [dec("3.000"), "Alice", "Call", "", "b"],
            [dec("5.000"), "Alice", "Call", "", "c"],
        ],
    )
    try:
        win.tv_events.selectRow(1)
        ev_move = {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_CODE: "Call",
            cfg.SUBJECT: "Alice",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.COMMENT: "moved",
            "row": 1,
        }
        assert write_event.write_event(win, ev_move, dec("6.000")) == 0
        assert ev_move["row"] == 2
        assert win.selected_event_indices() == [2]
    finally:
        _teardown_window(qapp, win)

    # (2) Deleting last of 3 NaN-time IMAGES rows keeps untouched row 0 selected without model reset
    img_events = [
        [dec("NaN"), "Alice", "Rest", "", "a", 1, "i1.jpg"],
        [dec("NaN"), "Alice", "Rest", "", "b", 2, "i2.jpg"],
        [dec("NaN"), "Alice", "Rest", "", "c", 3, "i3.jpg"],
    ]
    img_store = event_store.EventStore(img_events, cfg.IMAGES)
    view = QTableView()
    proxy = events_table_model.EventsFilterProxyModel(view)
    model = events_table_model.EventsTableModel(proxy)
    proxy.setSourceModel(model)
    view.setModel(proxy)
    header = [f.capitalize() for f in cfg.TW_EVENTS_FIELDS[cfg.IMAGES]]
    model.bind(img_store, header=header, time_format=cfg.S, observation_type=cfg.IMAGES, state_codes=("Rest",))
    resets = 0
    model.modelReset.connect(lambda: None)
    orig_reset = model.beginResetModel

    def _count_reset():
        nonlocal resets
        resets += 1
        orig_reset()

    model.beginResetModel = _count_reset  # type: ignore[method-assign]
    try:
        view.selectRow(0)
        img_store.delete_indices([2])
        model.bind(img_store, header=header, time_format=cfg.S, observation_type=cfg.IMAGES, state_codes=("Rest",))
        assert resets == 0
        assert [idx.row() for idx in view.selectionModel().selectedRows()] == [0]
    finally:
        model.detach()
        img_store.detach()
        view.setModel(None)
        proxy.deleteLater()
        view.deleteLater()
        qapp.processEvents()

    # (3) In-place edit at row 25,000 in 50k window with playback clock at 10 s keeps scroll position
    big_events = [[dec(i) / dec(10), "Alice", "Call", "", ""] for i in range(50_000)]
    win_big = _build_window(qapp, big_events)
    try:
        win_big.show()
        win_big.tv_events.resize(800, 400)
        win_big.tv_events.verticalScrollBar().setValue(24_983)
        qapp.processEvents()
        before_scroll = win_big.tv_events.verticalScrollBar().value()
        win_big.getLaps = lambda _n=0: dec("10.000")
        ev_edit = {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_CODE: "Call",
            cfg.SUBJECT: "Alice",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.COMMENT: "edited",
            "row": 25_000,
        }
        assert write_event.write_event(win_big, ev_edit, dec("2500.000")) == 0
        qapp.processEvents()
        assert abs(win_big.tv_events.verticalScrollBar().value() - before_scroll) < 50
    finally:
        _teardown_window(qapp, win_big)

    # (4) Filtered fix_unpaired_events maps inserted stop row to valid proxy row (never -1)
    win_f = _build_window(
        qapp,
        [
            [dec("1.000"), "Bob", "Call", "", "b"],
            [dec("2.000"), "Alice", "Rest", "", "a"],
        ],
    )
    try:
        win_f.filtered_subjects = ["Alice"]
        win_f.load_tw_events(OBS_ID)
        scrolled_rows: list[int] = []
        orig_scroll = win_f.tv_events.scrollTo

        def _capture_scroll(idx, hint=QAbstractItemView.ScrollHint.EnsureVisible):
            scrolled_rows.append(idx.row())
            orig_scroll(idx, hint)

        win_f.tv_events.scrollTo = _capture_scroll  # type: ignore[method-assign]
        with (
            patch.object(state_events.dialog, "MessageDialog", return_value=cfg.YES),
            patch.object(state_events.dialog, "Ask_time") as mock_ask,
        ):
            mock_ask.return_value.exec_.return_value = True
            mock_ask.return_value.time_widget.get_time.return_value = dec("5.000")
            state_events.fix_unpaired_events(win_f, silent_mode=True)
        assert scrolled_rows == [1]
    finally:
        _teardown_window(qapp, win_f)


def test_r28_50k_filtered_state_edit_under_5ms_p95_and_updates_parity(qapp):
    events = [[dec(i) / dec(10), "Alice", "Rest", "", ""] for i in range(50_000)]
    store = event_store.EventStore(events, cfg.LIVE)
    view = QTableView()
    view.resize(800, 400)
    proxy = events_table_model.EventsFilterProxyModel(view)
    model = events_table_model.EventsTableModel(proxy)
    proxy.setSourceModel(model)
    view.setModel(proxy)
    header = [f.capitalize() for f in cfg.TW_EVENTS_FIELDS[cfg.LIVE]]
    model.bind(store, header=header, time_format=cfg.S, observation_type=cfg.LIVE, state_codes=("Rest",))
    proxy.set_filters(subjects=("Alice",))
    view.show()
    view.verticalScrollBar().setValue(25_000)
    qapp.processEvents()
    type_col = cfg.TW_EVENTS_FIELDS[cfg.LIVE].index("type")
    try:
        assert proxy.rowCount() == 50_000
        assert proxy.data(proxy.index(25_001, type_col)) == cfg.STOP
        mut_ms: list[float] = []
        for i in range(22):
            subj = "Bob" if i % 2 == 0 else "Alice"
            t0 = time.perf_counter()
            store.replace(25_000, [dec(25_000) / dec(10), subj, "Rest", "", ""], keep_sorted=True)
            t1 = time.perf_counter()
            assert proxy.rowCount() == (49_999 if subj == "Bob" else 50_000)
            # Verify downstream parity actually updated in the proxy view
            if subj == "Bob":
                assert proxy.data(proxy.index(25_000, type_col)) == cfg.START
            else:
                assert proxy.data(proxy.index(25_001, type_col)) == cfg.STOP
            if i >= 2:
                mut_ms.append((t1 - t0) * 1000.0)
        assert _percentile(mut_ms, 95.0) < 5.0, f"50k filtered Rest edit p95={_percentile(mut_ms, 95.0):.2f}ms"
    finally:
        model.detach()
        store.detach()
        view.setModel(None)
        proxy.deleteLater()
        view.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()

    # Verify QAbstractItemModelTester(Fatal) with subject-filtered state edits
    small_store = event_store.EventStore([[dec(i), "Alice", "Rest", "", ""] for i in range(10)], cfg.LIVE)
    s_proxy = events_table_model.EventsFilterProxyModel()
    s_model = events_table_model.EventsTableModel(s_proxy)
    s_proxy.setSourceModel(s_model)
    m_tester = QAbstractItemModelTester(s_model, QAbstractItemModelTester.FailureReportingMode.Fatal)
    p_tester = QAbstractItemModelTester(s_proxy, QAbstractItemModelTester.FailureReportingMode.Fatal)
    try:
        s_model.bind(small_store, header=header, time_format=cfg.S, observation_type=cfg.LIVE, state_codes=("Rest",))
        s_proxy.set_filters(subjects=("Alice",))
        small_store.replace(4, [dec(4), "Bob", "Rest", "", ""], keep_sorted=True)
        small_store.replace(4, [dec(4), "Alice", "Rest", "", ""], keep_sorted=True)
        assert s_proxy.rowCount() == 10
    finally:
        del p_tester
        del m_tester
        s_model.detach()
        small_store.detach()
        s_proxy.deleteLater()
        qapp.processEvents()


def test_r29_insert_preserves_scroll_unsorted_keeps_selection_and_move_keeps_multiselection(qapp):
    # (1) 50k LIVE window with clock at 10 s scrolled to row 24,974: insert at 25,000.125 s preserves scrollbar
    big_events = [[dec(i), "Alice", "Call", "", ""] for i in range(50_000)]
    win = _build_window(qapp, big_events)
    try:
        win.show()
        win.tv_events.resize(800, 400)
        win.tv_events.verticalScrollBar().setValue(24_974)
        qapp.processEvents()
        before_scroll = win.tv_events.verticalScrollBar().value()
        win.getLaps = lambda _n=0: dec("10.000")
        ev_ins = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: "mid"}
        assert write_event.write_event(win, ev_ins, dec("25000.125")) == 0
        qapp.processEvents()
        assert abs(win.tv_events.verticalScrollBar().value() - before_scroll) < 50
    finally:
        _teardown_window(qapp, win)

    # (2) 50k LIVE with inverted tail [..., 49999, 49998] and untouched row 44 selected: insert keeps row 44 selected
    inv_events = [[dec(i), "Alice", "Call", "", ""] for i in range(50_000)]
    inv_events[-2][0], inv_events[-1][0] = dec(49_999), dec(49_998)
    win_inv = _build_window(qapp, inv_events)
    try:
        win_inv.tv_events.selectRow(44)
        assert win_inv.selected_event_indices() == [44]
        ev_ins = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: "ins"}
        assert write_event.write_event(win_inv, ev_ins, dec("25000.5")) == 0
        assert win_inv.selected_event_indices() == [44]
    finally:
        _teardown_window(qapp, win_inv)

    # (3) Moving selected row 1 past row 2 with rows [0, 1] selected leaves [0, 2] selected
    win_m = _build_window(
        qapp,
        [
            [dec("1.000"), "Alice", "Call", "", "a"],
            [dec("3.000"), "Alice", "Call", "", "b"],
            [dec("5.000"), "Alice", "Call", "", "c"],
        ],
    )
    try:
        from PySide6.QtCore import QItemSelection, QItemSelectionModel

        sel = win_m.tv_events.selectionModel()
        model = win_m.tv_events.model()
        qsel = QItemSelection()
        qsel.select(model.index(0, 0), model.index(1, model.columnCount() - 1))
        sel.select(qsel, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)
        assert win_m.selected_event_indices() == [0, 1]

        ev_move = {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_CODE: "Call",
            cfg.SUBJECT: "Alice",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.COMMENT: "moved",
            "row": 1,
        }
        assert write_event.write_event(win_m, ev_move, dec("6.000")) == 0
        assert ev_move["row"] == 2
        assert win_m.selected_event_indices() == [0, 2]
    finally:
        _teardown_window(qapp, win_m)


def test_r36_explicit_rebuild_indices_syncs_bound_filtered_proxy(qapp):
    events = [[dec(i), "Alice", "Call", "", ""] for i in range(1_025)]
    store = event_store.EventStore(events, cfg.LIVE)
    model = events_table_model.EventsTableModel()
    proxy = events_table_model.EventsFilterProxyModel()
    proxy.setSourceModel(model)
    try:
        model.bind(store, header=cfg.LIVE_TW_EVENTS_FIELDS, time_format=cfg.S, observation_type=cfg.LIVE, state_codes=())
        proxy.set_filters(subjects=("Alice",))
        assert proxy.rowCount() == 1_025

        events[1][1] = "Bob"
        store.rebuild_indices()
        assert model.bind(store, header=cfg.LIVE_TW_EVENTS_FIELDS, time_format=cfg.S, observation_type=cfg.LIVE, state_codes=()) is True
        assert proxy.rowCount() == 1_024
        assert proxy.map_source_to_proxy(1) == -1
    finally:
        model.detach()
        store.detach()
        proxy.deleteLater()
        qapp.processEvents()


def test_r37_unsorted_insert_preserves_moved_selection_across_small_and_reset_reorders(qapp):
    for tail_len in (2, 64, 66):
        rows = [[dec(i), "Alice", "Call", "", ""] for i in range(500)]
        rows[-tail_len:] = list(reversed(rows[-tail_len:]))
        win = _build_window(qapp, rows)
        try:
            idx_499 = next(i for i, r in enumerate(rows) if r[0] == dec(499))
            win.tv_events.selectRow(idx_499)
            assert [rows[i][0] for i in win.selected_event_indices()] == [dec(499)]

            ev_ins = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: "ins"}
            assert write_event.write_event(win, ev_ins, dec("250.125")) == 0
            selected_times = [win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS][i][0] for i in win.selected_event_indices()]
            assert selected_times == [dec(499)], f"tail_len={tail_len}: selected_times={selected_times}"
        finally:
            _teardown_window(qapp, win)
