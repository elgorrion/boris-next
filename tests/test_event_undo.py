"""Tests for Wave 2 Step 10 compact delta-based QUndoStack (Undo + Redo + Macros)."""

from __future__ import annotations

import copy
import gc
import pickle
import sys
import tracemalloc
from decimal import Decimal as dec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent, QKeySequence

from boris import config as cfg
from boris import (
    core,
    event_operations,
    event_store,
    event_undo,
    import_observations,
    observation_operations,
    project_functions,
    state_events,
    write_event,
)

OBS_ID = "obs_undo"
OBS_ID_2 = "obs_undo_2"


def _make_project(events: list[list], events_2: list[list] | None = None) -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj[cfg.TIME_FORMAT] = cfg.S
    pj[cfg.PROJECT_NAME] = "undo_test"
    pj[cfg.PROJECT_DATE] = "2026-12-14T00:00:00"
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
            cfg.EXCLUDED: "Move",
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
            cfg.EXCLUDED: "Rest",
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
    pj[cfg.OBSERVATIONS] = {
        OBS_ID: {
            cfg.TYPE: cfg.LIVE,
            "date": "2026-12-14T00:00:00",
            cfg.DESCRIPTION: "",
            cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: events,
            cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
            cfg.INDEPENDENT_VARIABLES: {},
        },
        OBS_ID_2: {
            cfg.TYPE: cfg.LIVE,
            "date": "2026-12-14T00:00:00",
            cfg.DESCRIPTION: "",
            cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: [] if events_2 is None else events_2,
            cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
            cfg.INDEPENDENT_VARIABLES: {},
        },
    }
    return pj


def _build_window(qapp, events: list[list], project_path: str = "undo_test.boris") -> core.MainWindow:
    win = core.MainWindow("", no_first_launch_dialog=True)
    win.results_objects = []
    win.processes = []
    win.overlays = {}
    win.MPV_IPC_MODE = False
    pj = _make_project(events)
    win.load_project(project_path, False, pj)
    assert observation_operations.load_observation(win, OBS_ID, mode=cfg.OBS_START) == ""
    win.liveObservationStarted = True
    win.currentSubject = "Alice"
    win.getLaps = lambda _n=0: dec("10.000")
    return win


def _teardown_window(qapp, win: core.MainWindow) -> None:
    if getattr(win, "automaticBackupTimer", None) is not None:
        win.automaticBackupTimer.stop()
    event_undo.reset_undo_stack(win)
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
    qapp.processEvents()


def _snapshot(win: core.MainWindow) -> list[list]:
    return [row[:] for row in win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]]


def _assert_undo_redo_roundtrip(win: core.MainWindow, before: list[list], after: list[list]) -> None:
    assert _snapshot(win) == after
    assert win.undo_stack.canUndo()
    event_operations.undo_event_operation(win)
    assert _snapshot(win) == before
    assert win.tv_events.model().rowCount() == len(before)
    assert win.undo_stack.canRedo()
    event_operations.redo_event_operation(win)
    assert _snapshot(win) == after
    assert win.tv_events.model().rowCount() == len(after)


def test_pickle_export_of_running_observation_reopens_in_window(monkeypatch, qapp, tmp_path: Path):
    exported = tmp_path / "exported.boris"
    shown: list[str] = []
    win = _build_window(qapp, [[dec("1.000"), "Alice", "Call", "", "a"]], project_path=str(tmp_path / "source.boris"))
    try:
        ev_ins = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: "b"}
        assert write_event.write_event(win, ev_ins, dec("2.000")) == 0
        events = _snapshot(win)
        exported.write_bytes(pickle.dumps(win.pj))
        before = exported.read_bytes()

        win.liveObservationStarted = False
        monkeypatch.setattr(core.QMessageBox, "information", lambda *args, **_kw: shown.append(args[2]))
        assert win.open_project_file(str(exported), confirm_close=False)
        assert len(shown) == 1 and "pickle" in shown[0]
        assert _snapshot(win) == events
        assert win.projectFileName == "" and win.projectChanged

        saved = tmp_path / "saved.boris"
        monkeypatch.setattr(win, "_resolve_save_path", lambda *_a: str(saved))
        monkeypatch.chdir(tmp_path)  # the first save changes the current directory
        win.save_project_activated()
        assert win.persistence.flush_and_wait()[0]
        assert exported.read_bytes() == before
        assert project_functions.open_project_json(str(saved))[2][cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] == events
    finally:
        _teardown_window(qapp, win)


def test_import_observations_reads_pickle_and_reports_unreadable_file(monkeypatch, tmp_path: Path):
    source = tmp_path / "source.boris"
    source.write_bytes(pickle.dumps(_make_project([[dec("1.000"), "Alice", "Call", "", "a"]])))
    target = _make_project([])
    target[cfg.OBSERVATIONS] = {}
    win = SimpleNamespace(projectFileName="", pj=target, project_changed=lambda: None)
    chooser = SimpleNamespace(exec_=lambda: True, get_selected_observations=lambda: [OBS_ID])
    monkeypatch.setattr(import_observations.dialog, "ChooseObservationsToImport", lambda *_a: chooser)
    monkeypatch.setattr(import_observations.QMessageBox, "information", lambda *_a: None)
    import_observations.load_observations_from_boris_project(win, str(source))
    assert target[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] == [[dec("1.000"), "Alice", "Call", "", "a"]]

    errors: list[str] = []
    monkeypatch.setattr(import_observations.QMessageBox, "critical", lambda *args: errors.append(args[2]))
    source.write_bytes(b"\xff\xfe binary")
    import_observations.load_observations_from_boris_project(win, str(source))
    assert len(errors) == 1 and str(source) in errors[0]


def test_undo_redo_roundtrip_all_operations_and_boris_interchange(monkeypatch, qapp, tmp_path: Path):
    base = [
        [dec("1.000"), "Alice", "Rest", "", "alpha"],
        [dec("3.000"), "Alice", "Call", "", "beta"],
        [dec("5.000"), "Bob", "Call", "", "gamma"],
    ]
    project_file = tmp_path / "roundtrip.boris"
    win = _build_window(qapp, [r[:] for r in base], project_path=str(project_file))
    try:
        # Baseline .boris serialization
        before_file = tmp_path / "before.boris"
        project_functions.write_project_json(str(before_file), win.pj, cfg.PROJECT_FILE_INDENTATION_DEFAULT_VALUE)
        before_json = before_file.read_text(encoding="utf-8")

        # 1. Single insert
        b = _snapshot(win)
        ev_ins = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: "ins"}
        assert write_event.write_event(win, ev_ins, dec("2.000")) == 0
        after_insert = _snapshot(win)
        _assert_undo_redo_roundtrip(win, b, after_insert)

        # Verify .boris interchange parity after Undo vs before, and Redo vs after
        event_operations.undo_event_operation(win)
        undone_file = tmp_path / "undone.boris"
        project_functions.write_project_json(str(undone_file), win.pj, cfg.PROJECT_FILE_INDENTATION_DEFAULT_VALUE)
        assert undone_file.read_text(encoding="utf-8") == before_json
        event_operations.redo_event_operation(win)
        after_file = tmp_path / "after.boris"
        project_functions.write_project_json(str(after_file), win.pj, cfg.PROJECT_FILE_INDENTATION_DEFAULT_VALUE)
        _, _, loaded_pj, _ = project_functions.open_project_json(str(after_file))
        assert loaded_pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] == after_insert

        # 2. Single edit in-place + single edit with timestamp move
        b = _snapshot(win)
        ev_edit = dict(ev_ins, **{cfg.COMMENT: "edited", "row": 1})
        assert write_event.write_event(win, ev_edit, dec("2.000")) == 0
        _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        b = _snapshot(win)
        ev_move = dict(ev_ins, **{cfg.COMMENT: "moved", "row": 1})
        assert write_event.write_event(win, ev_move, dec("6.000")) == 0
        assert _snapshot(win)[-1][0] == dec("6.000")
        _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        # 3. Compound macro: Move excludes active Rest -> auto-stops Rest at 7.999 AND starts Move at 8.000
        b = _snapshot(win)
        ev_move_state = {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_CODE: "Move",
            cfg.SUBJECT: "Alice",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "Rest",
            cfg.COMMENT: "",
        }
        assert write_event.write_event(win, ev_move_state, dec("8.000")) == 0
        after_macro = _snapshot(win)
        assert len(after_macro) == len(b) + 2
        assert after_macro[-2][:3] == [dec("7.999"), "Alice", "Rest"]
        assert after_macro[-1][:3] == [dec("8.000"), "Alice", "Move"]
        _assert_undo_redo_roundtrip(win, b, after_macro)

        # 4. Single delete + multi-row non-contiguous delete
        b = _snapshot(win)
        win.tv_events.clearSelection()
        win.tv_events.selectRow(1)
        event_operations.delete_selected_events(win)
        assert len(_snapshot(win)) == len(b) - 1
        _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        b = _snapshot(win)
        win.tv_events.clearSelection()
        win.tv_events.setSelectionMode(win.tv_events.SelectionMode.MultiSelection)
        win.tv_events.selectRow(0)
        win.tv_events.selectRow(2)
        event_operations.delete_selected_events(win)
        win.tv_events.setSelectionMode(win.tv_events.SelectionMode.ExtendedSelection)
        assert len(_snapshot(win)) == len(b) - 2
        _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        # 5. Paste clipboard
        b = _snapshot(win)
        qapp.clipboard().setText("2.500\tBob\tCall\t\tpasted1\n9.500\tAlice\tCall\t\tpasted2")
        event_operations.paste_clipboard_to_events(win)
        assert len(_snapshot(win)) == len(b) + 2
        _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        # 6. Add comment + edit_time_selected_events (reordering timestamps)
        b = _snapshot(win)
        win.tv_events.clearSelection()
        win.tv_events.selectRow(0)
        monkeypatch.setattr(event_operations.QInputDialog, "getText", lambda *_a, **_k: ("commented", True))
        event_operations.add_comment(win)
        assert _snapshot(win)[0][4] == "commented"
        _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        b = _snapshot(win)
        win.tv_events.clearSelection()
        win.tv_events.selectRow(0)
        class _TimeDlg:
            def __init__(self, *_):
                self.label = SimpleNamespace(setText=lambda *_: None)
                self.time_widget = SimpleNamespace(get_time=lambda: dec("50.000"))
            def setWindowTitle(self, *_): pass
            def exec_(self): return True
        monkeypatch.setattr(event_operations.dialog, "Ask_time", _TimeDlg)
        monkeypatch.setattr(event_operations.dialog, "MessageDialog", lambda *_: cfg.YES)
        event_operations.edit_time_selected_events(win)
        assert _snapshot(win)[-1][0] > dec("50.000")
        _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        # 6b. Multi-row edit_selected_events
        b = _snapshot(win)
        win.tv_events.clearSelection()
        win.tv_events.setSelectionMode(win.tv_events.SelectionMode.MultiSelection)
        win.tv_events.selectRow(0)
        win.tv_events.selectRow(1)
        win.tv_events.setSelectionMode(win.tv_events.SelectionMode.ExtendedSelection)

        class _EditSelectedDlg:
            def __init__(self):
                self.all_subjects = []
                self.all_behaviors = []
                self.rbSubject = SimpleNamespace(isChecked=lambda: True)
                self.rbBehavior = SimpleNamespace(isChecked=lambda: False)
                self.rbComment = SimpleNamespace(isChecked=lambda: True)
                self.newText = SimpleNamespace(selectedItems=lambda: [SimpleNamespace(text=lambda: "Bob")])
                self.commentText = SimpleNamespace(text=lambda: "batch_edit")

            def exec_(self):
                return True

        monkeypatch.setattr(event_operations, "EditSelectedEvents", _EditSelectedDlg)
        event_operations.edit_selected_events(win)
        assert _snapshot(win)[0][4] == "batch_edit" and _snapshot(win)[1][4] == "batch_edit"
        _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        # 7. Find/Replace (single & replace-all)
        b = _snapshot(win)
        win.find_replace_dialog = SimpleNamespace(
            combo_fields=SimpleNamespace(currentIndex=lambda: 4, currentText=lambda: "Comment"),
            findText=SimpleNamespace(text=lambda: "pasted"),
            replaceText=SimpleNamespace(text=lambda: "replaced"),
            cbFindInSelectedEvents=SimpleNamespace(isChecked=lambda: False),
            cb_case_sensitive=SimpleNamespace(isChecked=lambda: True),
            rowsToFind=set(),
            currentIdx=-1,
            currentIdx_idx=-1,
            close=lambda: None,
        )
        monkeypatch.setattr(core.dialog, "MessageDialog", lambda *_: cfg.OK)
        win.click_signal_find_replace_in_events("FIND_REPLACE_ALL")
        assert any("replaced" in r[4] for r in _snapshot(win))
        _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        # 8. fix_unpaired_events
        b = _snapshot(win)
        class _FixDlg:
            def __init__(self, *_):
                self.label = SimpleNamespace(setText=lambda *_: None)
                self.time_widget = SimpleNamespace(
                    rb_seconds=SimpleNamespace(setChecked=lambda *_: None),
                    le_seconds=SimpleNamespace(setFocus=lambda *_: None),
                    rb_time=SimpleNamespace(setChecked=lambda *_: None),
                    get_time=lambda: dec("100.000"),
                )
            def setWindowTitle(self, *_): pass
            def exec_(self): return True
        monkeypatch.setattr(state_events.dialog, "Ask_time", _FixDlg)
        state_events.fix_unpaired_events(win, silent_mode=True)
        if _snapshot(win) != b:
            _assert_undo_redo_roundtrip(win, b, _snapshot(win))

        # 9. delete_all_events
        b = _snapshot(win)
        monkeypatch.setattr(event_operations.dialog, "MessageDialog", lambda *_: cfg.YES)
        event_operations.delete_all_events(win)
        assert _snapshot(win) == []
        _assert_undo_redo_roundtrip(win, b, [])

        # Undo ALL steps back to the exact initial baseline and verify .boris serialization parity!
        while win.undo_stack.canUndo():
            event_operations.undo_event_operation(win)
        assert _snapshot(win) == base
        full_undo_file = tmp_path / "full_undo.boris"
        project_functions.write_project_json(str(full_undo_file), win.pj, cfg.PROJECT_FILE_INDENTATION_DEFAULT_VALUE)
        assert full_undo_file.read_text(encoding="utf-8") == before_json
    finally:
        _teardown_window(qapp, win)


def test_1000_edits_at_50k_events_memory_under_2mb(qapp):
    n_events = 50_000
    events = [
        [dec(f"{i * 0.1:.3f}"), "Alice" if i % 2 == 0 else "Bob", "Call", "", f"e{i}"]
        for i in range(n_events)
    ]
    win = _build_window(qapp, events)
    try:
        win.undo_stack.setUndoLimit(1000)
        store = win.event_store
        assert store is not None and len(store.events) == n_events
        baseline_first = store.events[0][:]
        baseline_mid = store.events[25_000][:]

        gc.collect()
        tracemalloc.start()
        try:
            for step in range(1000):
                mod = step % 3
                if mod == 0:
                    t = dec(f"{5000.0 + step * 0.01:.3f}")
                    with event_undo.capture_deltas(win, store, "insert"):
                        store.insert([t, "Alice", "Call", "", f"ins{step}"], keep_sorted=True)
                elif mod == 1:
                    idx = 10_000 + step
                    row = store.events[idx][:]
                    row[4] = f"ed{step}"
                    with event_undo.capture_deltas(win, store, "edit"):
                        store.replace(idx, row)
                else:
                    idx = 20_000 + (step // 3)
                    with event_undo.capture_deltas(win, store, "delete"):
                        store.delete_indices([idx])
            current_bytes, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert win.undo_stack.count() == 1000
        assert current_bytes < 2 * 1024 * 1024, f"1,000-edit undo memory {current_bytes} >= 2 MB (peak={peak_bytes})"
        assert peak_bytes < 2 * 1024 * 1024, f"1,000-edit peak undo memory {peak_bytes} >= 2 MB"

        # Verify full 1,000-step undo and 1,000-step redo integrity
        after_len = len(store.events)
        for _ in range(1000):
            win.undo_stack.undo()
        assert len(store.events) == n_events
        assert store.events[0] == baseline_first
        assert store.events[25_000] == baseline_mid
        assert not win.undo_stack.canUndo()

        for _ in range(1000):
            win.undo_stack.redo()
        assert len(store.events) == after_len
        assert not win.undo_stack.canRedo()
    finally:
        _teardown_window(qapp, win)


def test_clean_state_ui_actions_shortcuts_and_stack_clearing(qapp, tmp_path: Path):
    base = [[dec("1.000"), "Alice", "Call", "", "one"]]
    save_path = tmp_path / "clean_state.boris"
    win = _build_window(qapp, base, project_path=str(save_path))
    try:
        # UI actions & menu ordering & shortcuts
        assert hasattr(win, "actionRedo")
        menu_actions = win.menuEdit.actions()
        assert menu_actions.index(win.actionRedo) == menu_actions.index(win.actionUndo) + 1
        assert win.actionUndo.shortcut() == QKeySequence("Ctrl+Z")
        redo_shortcuts = win.actionRedo.shortcuts()
        assert QKeySequence("Ctrl+Shift+Z") in redo_shortcuts
        assert QKeySequence("Ctrl+Y") in redo_shortcuts
        assert not win.actionUndo.isEnabled()
        assert not win.actionRedo.isEnabled()
        assert win.undo_stack.isClean()
        assert win.projectChanged is False

        # Empty buffers report clean statusbar messages
        event_operations.undo_event_operation(win)
        assert "Undo buffer is empty" in win.statusbar.currentMessage()
        event_operations.redo_event_operation(win)
        assert "Redo buffer is empty" in win.statusbar.currentMessage()

        # Insert -> dirty, Undo enabled, Redo disabled
        ev_ins = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: "two"}
        assert write_event.write_event(win, ev_ins, dec("2.000")) == 0
        assert win.actionUndo.isEnabled()
        assert "last event insertion" in win.actionUndo.text()
        assert not win.actionRedo.isEnabled()
        assert not win.undo_stack.isClean()
        assert win.projectChanged is True

        # Ctrl+Z via keyPressEvent -> stack is clean, but projectChanged stays True until saved_revision == current_revision
        ev_ctrl_z = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        win.keyPressEvent(ev_ctrl_z)
        assert len(_snapshot(win)) == 1
        assert not win.actionUndo.isEnabled()
        assert win.actionRedo.isEnabled()
        assert win.undo_stack.isClean()
        assert win.projectChanged is True

        # Ctrl+Shift+Z via keyPressEvent -> redo -> dirty
        ev_ctrl_shift_z = QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_Z,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        )
        win.keyPressEvent(ev_ctrl_shift_z)
        assert len(_snapshot(win)) == 2
        assert not win.undo_stack.isClean()
        assert win.projectChanged is True

        # Save marks clean; undo past save marks dirty; Ctrl+Y returns to clean
        assert win.save_project_json(str(save_path)) == 0
        assert win.persistence.flush_and_wait() == (True, "")
        assert win.undo_stack.isClean()
        assert win.projectChanged is False

        event_operations.undo_event_operation(win)
        assert not win.undo_stack.isClean()
        assert win.projectChanged is True

        ev_ctrl_y = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
        win.keyPressEvent(ev_ctrl_y)
        assert win.undo_stack.isClean()
        assert win.projectChanged is True
        assert win.save_project_json(str(save_path)) == 0
        assert win.persistence.flush_and_wait() == (True, "")
        assert win.projectChanged is False

        # Switching observation clears stack
        assert observation_operations.load_observation(win, OBS_ID_2, mode=cfg.OBS_START) == ""
        assert win.undo_stack.count() == 0
        assert not win.actionUndo.isEnabled()
        assert not win.actionRedo.isEnabled()

        # Closing observation clears stack
        assert write_event.write_event(win, ev_ins, dec("3.000")) == 0
        assert win.undo_stack.count() == 1
        observation_operations.close_observation(win)
        assert win.undo_stack.count() == 0
        assert not win.actionUndo.isEnabled()
        assert not win.actionRedo.isEnabled()
    finally:
        _teardown_window(qapp, win)


def test_undo_redo_zero_leaks_on_teardown(qapp):
    gc.collect()
    etm = sys.modules.get("boris.events_table_model")
    base_stores = event_store.active_store_count()
    base_wins = sum(isinstance(o, core.MainWindow) for o in gc.get_objects())
    base_models = sum(isinstance(o, etm.EventsTableModel) for o in gc.get_objects()) if etm is not None else 0
    base_proxies = sum(isinstance(o, etm.EventsFilterProxyModel) for o in gc.get_objects()) if etm is not None else 0

    screen_conns: list[object] = []

    class _SigProxy:
        def __init__(self, sig):
            self._sig = sig

        def connect(self, *args, **kwargs):
            conn = self._sig.connect(*args, **kwargs)
            screen_conns.append(conn)
            return conn

        def __getattr__(self, name):
            return getattr(self._sig, name)

    class _AppProxy:
        def __init__(self, real_app):
            self._real_app = real_app
            self.screenRemoved = _SigProxy(real_app.screenRemoved)

        def __getattr__(self, name):
            return getattr(self._real_app, name)

    with patch.object(core.QApplication, "instance", staticmethod(lambda: _AppProxy(qapp))):
        win = _build_window(qapp, [[dec("1.000"), "Alice", "Call", "", "a"]])
    ev_ins = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: "b"}
    assert write_event.write_event(win, ev_ins, dec("2.000")) == 0
    event_operations.undo_event_operation(win)
    event_operations.redo_event_operation(win)
    for conn in screen_conns:
        qapp.screenRemoved.disconnect(conn)
    screen_conns.clear()
    _teardown_window(qapp, win)
    del win
    gc.collect()

    etm = sys.modules.get("boris.events_table_model")
    assert event_store.active_store_count() == base_stores
    assert sum(isinstance(o, core.MainWindow) for o in gc.get_objects()) == base_wins
    if etm is not None:
        assert sum(isinstance(o, etm.EventsTableModel) for o in gc.get_objects()) == base_models
        assert sum(isinstance(o, etm.EventsFilterProxyModel) for o in gc.get_objects()) == base_proxies


def test_f1_external_dirty_eof_autostop_live_restart_and_import(qapp):
    ev_call = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: ""}

    # (1) Project name change + event edit + Undo keeps projectChanged == True
    win = _build_window(qapp, [[dec("1.000"), "Alice", "Call", "", "a"]])
    try:
        assert write_event.write_event(win, ev_call, dec("2.000")) == 0
        win.pj[cfg.PROJECT_NAME] = "renamed_project"
        win.project_changed()
        event_operations.undo_event_operation(win)
        assert win.pj[cfg.PROJECT_NAME] == "renamed_project"
        assert win.undo_stack.isClean() is True
        assert win.projectChanged is True
    finally:
        _teardown_window(qapp, win)

    # (2) mpv_eof_reached auto-stop is recorded in undo history and preserves dirty state
    win = _build_window(qapp, [[dec("1.000"), "Alice", "Rest", "", "", cfg.NA]])
    try:
        win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.TYPE] = cfg.MEDIA
        win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS] = True
        win.playerType = cfg.MEDIA
        win.state_behaviors_codes = ["Rest", "Move"]
        win.dw_player = [
            SimpleNamespace(
                player=SimpleNamespace(eof_reached=True, core_idle=True, playlist_pos=0, playlist=[{"filename": "clip.mp4"}]),
                cumul_media_durations_sec=[dec("0.000"), dec("10.000")],
            )
        ]
        win.pause_video = lambda: None
        win.update_visualizations = lambda: None
        ev_media = {**ev_call, cfg.FRAME_INDEX: cfg.NA}
        assert write_event.write_event(win, ev_media, dec("5.000")) == 0
        assert win.undo_stack.count() == 1
        win.mpv_eof_reached()
        assert win.undo_stack.count() == 2
        assert [r[0] for r in win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]] == [dec("1.000"), dec("5.000"), dec("10.000")]
        event_operations.undo_event_operation(win)
        assert [r[0] for r in win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]] == [dec("1.000"), dec("5.000")]
        assert win.projectChanged is True
        event_operations.undo_event_operation(win)
        assert [r[0] for r in win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]] == [dec("1.000")]
        assert win.undo_stack.isClean() is True
        assert win.projectChanged is True
    finally:
        _teardown_window(qapp, win)

    # (3) LIVE restart clear resets undo stack so Undo never raises IndexError
    win = _build_window(qapp, [[dec("1.000"), "Alice", "Call", "", "a"]])
    try:
        win.liveObservationStarted = False
        assert write_event.write_event(win, ev_call, dec("2.000")) == 0
        assert win.undo_stack.count() == 1
        with patch.object(core.dialog, "MessageDialog", return_value=cfg.YES):
            win.start_live_observation()
        win.live_timer.stop()
        assert win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] == []
        assert win.undo_stack.count() == 0
        assert not win.undo_stack.canUndo()
        assert win.projectChanged is True
        event_operations.undo_event_operation(win)
    finally:
        _teardown_window(qapp, win)

    # (4) Spreadsheet import into active observation resets stack and marks project dirty
    win = _build_window(qapp, [[dec("1.000"), "Alice", "Call", "", "a"]])
    try:
        assert write_event.write_event(win, ev_call, dec("2.000")) == 0

        class _Cols(list):
            @property
            def str(self):
                return SimpleNamespace(upper=lambda: _Cols([c.upper() for c in self]))

        class _FakeDF:
            def __init__(self, rows):
                self._rows = rows
                self.columns = _Cols(list(rows[0].keys()))

            def iterrows(self):
                return enumerate(self._rows)

        df = _FakeDF([{"TIME": dec("3.000"), "SUBJECT": "Alice", "CODE": "Call", "MODIFIER": "", "COMMENT": "imp"}])
        fake_pd = SimpleNamespace(read_excel=lambda *_a, **_k: df)
        with (
            patch.object(import_observations.util, "require_optional_package", return_value=fake_pd),
            patch.object(import_observations.QMessageBox, "information", return_value=None),
        ):
            import_observations.load_observations_from_spreadsheet(win, "dummy.xlsx")
        assert len(win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]) == 3
        assert win.undo_stack.count() == 0
        assert win.projectChanged is True
    finally:
        _teardown_window(qapp, win)


def test_f2_unsorted_images_timed_and_live_exact_undo_redo_order(qapp):
    # (1) Canonical images_timed rows [1, 0, 2] -> sorted insert [0, 1, 2, 3] -> Undo [1, 0, 2]
    fixture = Path(__file__).resolve().parent / "files" / "interchange" / "canonical_images_v86.boris"
    _, _, pj_img, msg = project_functions.open_project_json(str(fixture))
    assert msg == ""
    orig_rows = [r[:] for r in pj_img[cfg.OBSERVATIONS]["images_timed"][cfg.EVENTS]]
    assert [r[5] for r in orig_rows] == [1, 0, 2]

    win = _build_window(qapp, [])
    try:
        win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.TYPE] = cfg.IMAGES
        win.playerType = cfg.IMAGES
        store = event_store.EventStore(orig_rows, cfg.IMAGES)
        win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] = store.events
        event_undo.reset_undo_stack(win)
        with event_undo.capture_deltas(win, store, "insert image"):
            store.insert([dec("4.000"), "alpha", "jump", "", "", 3, "img_003.jpg"], keep_sorted=True)
        assert [r[5] for r in store.events] == [0, 1, 2, 3]
        event_operations.undo_event_operation(win)
        assert [r[5] for r in store.events] == [1, 0, 2]
        assert win.undo_stack.isClean() is True
        event_operations.redo_event_operation(win)
        assert [r[5] for r in store.events] == [0, 1, 2, 3]
        store.detach()
    finally:
        _teardown_window(qapp, win)

    # (2) Unsorted LIVE [3, 1] + write_event(2) -> Undo [3, 1] -> Redo [1, 2, 3]
    win = _build_window(qapp, [[dec("3.000"), "Alice", "Call", "", "a"], [dec("1.000"), "Alice", "Call", "", "b"]])
    try:
        ev = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: "c"}
        assert write_event.write_event(win, ev, dec("2.000")) == 0
        assert [r[0] for r in win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]] == [dec("1.000"), dec("2.000"), dec("3.000")]
        event_operations.undo_event_operation(win)
        assert [r[0] for r in win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]] == [dec("3.000"), dec("1.000")]
        assert win.undo_stack.isClean() is True
        assert win.projectChanged is True
        event_operations.redo_event_operation(win)
        assert [r[0] for r in win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]] == [dec("1.000"), dec("2.000"), dec("3.000")]
    finally:
        _teardown_window(qapp, win)


def test_f9_undo_and_redo_refresh_active_state_display(qapp):
    win = _build_window(qapp, [])
    try:
        ev_state = {cfg.TYPE: cfg.STATE_EVENT, cfg.BEHAVIOR_CODE: "Rest", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: ""}
        assert write_event.write_event(win, ev_state, dec("1.000")) == 0
        assert win.currentStates["0"] == ["Rest ()"]
        assert "Rest" in win.lbCurrentStates.text()
        assert "Rest ()" not in win.lbCurrentStates.text()

        event_operations.undo_event_operation(win)
        assert win.currentStates["0"] == []
        assert "Rest" not in win.lbCurrentStates.text()

        event_operations.redo_event_operation(win)
        assert win.currentStates["0"] == ["Rest ()"]
        assert "Rest" in win.lbCurrentStates.text()
        assert "Rest ()" not in win.lbCurrentStates.text()
    finally:
        _teardown_window(qapp, win)


def test_r21_duplicate_only_paste_preserves_order_undo_and_clean_state(qapp):
    # (1) LIVE [3, 1], edit comment at source 0, paste exact duplicate of row at 1 s -> Undo restores [3, 1] + clean
    win = _build_window(qapp, [[dec("3.000"), "Alice", "Call", "", "orig0"], [dec("1.000"), "Alice", "Call", "", "orig1"]])
    try:
        win.tv_events.selectRow(0)
        with patch.object(event_operations.QInputDialog, "getText", return_value=("edited0", True)):
            event_operations.add_comment(win)
        assert win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS][0][4] == "edited0"
        assert win.undo_stack.count() == 1

        qapp.clipboard().setText("1.000\tAlice\tCall\t\torig1")
        event_operations.paste_clipboard_to_events(win)
        assert [r[0] for r in win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]] == [dec("3.000"), dec("1.000")]
        assert win.undo_stack.count() == 1

        event_operations.undo_event_operation(win)
        assert win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] == [
            [dec("3.000"), "Alice", "Call", "", "orig0"],
            [dec("1.000"), "Alice", "Call", "", "orig1"],
        ]
        assert win.undo_stack.isClean() is True
        assert win.projectChanged is True
    finally:
        _teardown_window(qapp, win)

    # (2) Clean LIVE [3, 1] duplicate-only paste leaves order [3, 1], 0 undo commands, projectChanged == False
    win_clean = _build_window(qapp, [[dec("3.000"), "Alice", "Call", "", "a"], [dec("1.000"), "Alice", "Call", "", "b"]])
    try:
        qapp.clipboard().setText("1.000\tAlice\tCall\t\tb")
        event_operations.paste_clipboard_to_events(win_clean)
        assert [r[0] for r in win_clean.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS]] == [dec("3.000"), dec("1.000")]
        assert win_clean.undo_stack.count() == 0
        assert win_clean.projectChanged is False
    finally:
        _teardown_window(qapp, win_clean)


def test_r22_unsorted_50k_insert_minimal_delta_memory_and_exact_undo(qapp):
    # (1) 50,000 LIVE point events with inverted tail [..., 49999, 49998] + 1 insert + 999 edits: < 2 MB & exact Undo
    events = [[dec(i), "Alice", "Call", "", ""] for i in range(50_000)]
    events[-2][0], events[-1][0] = dec(49_999), dec(49_998)
    win = _build_window(qapp, events)
    try:
        store = win.get_event_store(OBS_ID)
        gc.collect()
        tracemalloc.start()
        try:
            with event_undo.capture_deltas(win, store, "insert into nearly sorted"):
                store.insert([dec("25000.5"), "Alice", "Call", "", "mid"], keep_sorted=True)
            for i in range(999):
                with event_undo.capture_deltas(win, store, "edit"):
                    store.replace(i, [dec(i), "Alice", "Call", "", f"c{i}"])
            cur_with_stack, _ = tracemalloc.get_traced_memory()

            assert [r[0] for r in store.events[-2:]] == [dec(49_998), dec(49_999)]
            cmd0 = win.undo_stack.command(0)
            assert cmd0.childCount() == 2
            assert len(cmd0.child(0)._removed) == 2 and len(cmd0.child(0)._inserted) == 2
            assert len(cmd0.child(1)._removed) == 0 and len(cmd0.child(1)._inserted) == 1

            for _ in range(1000):
                win.undo_stack.undo()
            assert len(store.events) == 50_000
            assert [r[0] for r in store.events[-2:]] == [dec(49_999), dec(49_998)]
            assert win.undo_stack.isClean() is True

            # Measure exact retained bytes held by all 1,000 undo commands
            win.undo_stack.clear()
            gc.collect()
            cur_after_clear, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        undo_retained = cur_with_stack - cur_after_clear
        assert undo_retained < 2 * 1024 * 1024, f"unsorted 50k undo stack retained={undo_retained:,} B"
    finally:
        _teardown_window(qapp, win)

    # (2) 50,000 completely reversed LIVE rows + insert uses unified EventDeltaCommand permutation (< 2 MB) & exact Undo/Redo
    assert not hasattr(event_undo, "EventReorderCommand")
    rev_events = [[dec(49_999 - i), "Alice", "Call", "", ""] for i in range(50_000)]
    win_rev = _build_window(qapp, rev_events)
    try:
        store = win_rev.get_event_store(OBS_ID)
        gc.collect()
        tracemalloc.start()
        try:
            with event_undo.capture_deltas(win_rev, store, "insert into reversed"):
                store.insert([dec("25000.5"), "Alice", "Call", "", "mid"], keep_sorted=True)
            cur_with, _ = tracemalloc.get_traced_memory()
            assert store.events[0][0] == dec(0) and store.events[-1][0] == dec(49_999)
            win_rev.undo_stack.undo()
            assert len(store.events) == 50_000
            assert store.events[0][0] == dec(49_999) and store.events[-1][0] == dec(0)
            win_rev.undo_stack.redo()
            assert len(store.events) == 50_001
            assert store.events[0][0] == dec(0) and store.events[-1][0] == dec(49_999)

            win_rev.undo_stack.clear()
            gc.collect()
            cur_after, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        rev_retained = cur_with - cur_after
        assert rev_retained < 2 * 1024 * 1024, f"reversed 50k reorder undo retained={rev_retained:,} B"
    finally:
        _teardown_window(qapp, win_rev)


def test_r24_mixed_time_images_paste_undo_redo_order(qapp):
    win = _build_window(qapp, [])
    try:
        win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.TYPE] = cfg.IMAGES
        win.playerType = cfg.IMAGES
        store = event_store.EventStore([[dec("10.000"), "Alice", "Rest", "", "", 10, "img10.jpg"]], cfg.IMAGES)
        win.pj[cfg.OBSERVATIONS][OBS_ID][cfg.EVENTS] = store.events
        win.load_tw_events(OBS_ID)
        event_undo.reset_undo_stack(win)

        qapp.clipboard().setText("NaN\tAlice\tRest\t\t\t1\timg1.jpg\nNaN\tAlice\tRest\t\t\t2\timg2.jpg")
        event_operations.paste_clipboard_to_events(win)
        assert [r[5] for r in store.events] == [1, 2, 10]
        assert store.active_states_at(2, state_codes=["Rest"], subjects=win.pj[cfg.SUBJECTS]) == {"0": [], "1": []}

        event_operations.undo_event_operation(win)
        assert [r[5] for r in store.events] == [10]
        event_operations.redo_event_operation(win)
        assert [r[5] for r in store.events] == [1, 2, 10]
        assert store.active_states_at(2, state_codes=["Rest"], subjects=win.pj[cfg.SUBJECTS]) == {"0": [], "1": []}
        store.detach()
    finally:
        _teardown_window(qapp, win)


def test_r210_undo_redo_refresh_media_offset_and_untimed_images(qapp):
    # (1) MEDIA with +5 s TIME_OFFSET, clock at 10 s, Rest at 12 s -> Undo refreshes at 15 s and shows Rest ()
    win = _build_window(qapp, [[dec("12.000"), "Alice", "Rest", "", "", cfg.NA]])
    try:
        obs = win.pj[cfg.OBSERVATIONS][OBS_ID]
        obs[cfg.TYPE] = cfg.MEDIA
        obs[cfg.TIME_OFFSET] = dec("5.000")
        win.playerType = cfg.MEDIA
        win.getLaps = lambda _n=0: dec("10.000")
        store = event_store.EventStore(obs[cfg.EVENTS], cfg.MEDIA)
        win.load_tw_events(OBS_ID)
        event_undo.reset_undo_stack(win)

        with event_undo.capture_deltas(win, store, "insert extra"):
            store.insert([dec("14.000"), "Alice", "Call", "", "", cfg.NA], keep_sorted=True)
        event_operations.undo_event_operation(win)
        assert win.currentStates["0"] == ["Rest ()"]
        assert "Rest" in win.lbCurrentStates.text()
        assert "Rest ()" not in win.lbCurrentStates.text()
        store.detach()
    finally:
        _teardown_window(qapp, win)

    # (2) Untimed first IMAGES observation (image_idx=0, getLaps=NaN) with Rest at stored image 1 -> Redo shows Rest ()
    win_img = _build_window(qapp, [])
    try:
        obs = win_img.pj[cfg.OBSERVATIONS][OBS_ID]
        obs[cfg.TYPE] = cfg.IMAGES
        win_img.playerType = cfg.IMAGES
        win_img.image_idx = 0
        win_img.getLaps = lambda _n=0: dec("NaN")
        store = event_store.EventStore([], cfg.IMAGES)
        obs[cfg.EVENTS] = store.events
        win_img.load_tw_events(OBS_ID)
        event_undo.reset_undo_stack(win_img)

        with event_undo.capture_deltas(win_img, store, "insert image rest"):
            store.insert([dec("NaN"), "Alice", "Rest", "", "", 1, "img1.jpg"], keep_sorted=True)
        event_operations.undo_event_operation(win_img)
        assert win_img.currentStates["0"] == []
        event_operations.redo_event_operation(win_img)
        assert win_img.currentStates["0"] == ["Rest ()"]
        assert "Rest" in win_img.lbCurrentStates.text()
        assert "Rest ()" not in win_img.lbCurrentStates.text()
        store.detach()
    finally:
        _teardown_window(qapp, win_img)


def test_r35_copy_paste_untimed_image_event_skips_nan_duplicate(qapp):
    win = _build_window(qapp, [])
    try:
        obs = win.pj[cfg.OBSERVATIONS][OBS_ID]
        obs[cfg.TYPE] = cfg.IMAGES
        win.playerType = cfg.IMAGES
        win.image_idx = 0
        win.getLaps = lambda _n=0: dec("NaN")
        store = event_store.EventStore([[dec("NaN"), "Alice", "Rest", "", "", 1, "img1.jpg"]], cfg.IMAGES)
        obs[cfg.EVENTS] = store.events
        win.load_tw_events(OBS_ID)
        event_undo.reset_undo_stack(win)

        win.tv_events.selectRow(0)
        event_operations.copy_selected_events(win)
        event_operations.paste_clipboard_to_events(win)
        assert len(store.events) == 1
        assert win.undo_stack.count() == 0
        assert win.projectChanged is False
        store.detach()
    finally:
        _teardown_window(qapp, win)


def test_r38_direct_write_and_redo_display_same_active_states_with_media_offset(qapp):
    win = _build_window(qapp, [[dec("12.000"), "Alice", "Rest", "", "", cfg.NA]])
    try:
        obs = win.pj[cfg.OBSERVATIONS][OBS_ID]
        obs[cfg.TYPE] = cfg.MEDIA
        obs[cfg.TIME_OFFSET] = dec("5.000")
        win.playerType = cfg.MEDIA
        win.getLaps = lambda _n=0: dec("10.000")
        store = event_store.EventStore(obs[cfg.EVENTS], cfg.MEDIA)
        win.load_tw_events(OBS_ID)
        event_undo.reset_undo_stack(win)

        ev = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: ""}
        assert write_event.write_event(win, ev, dec("10.000")) == 0
        assert win.currentStates["0"] == ["Rest ()"]
        assert "Rest" in win.lbCurrentStates.text()
        assert "Rest ()" not in win.lbCurrentStates.text()

        event_operations.undo_event_operation(win)
        assert win.currentStates["0"] == ["Rest ()"]
        event_operations.redo_event_operation(win)
        assert win.currentStates["0"] == ["Rest ()"]
        store.detach()
    finally:
        _teardown_window(qapp, win)
