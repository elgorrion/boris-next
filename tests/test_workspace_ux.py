"""Tests for Wave 6 Step 19: Native Qt6 workspace presets, command palette, non-modal modifier popover, inline filter, drop/relink, unpaired badge, and E2E workflow."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import unicodedata
from decimal import Decimal as dec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QKeyEvent, QKeySequence, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDockWidget, QLineEdit, QMessageBox, QWidget

from boris import config as cfg
from boris import (
    core,
    event_store,
    export_observation,
    observation_operations,
    project_functions,
    select_modifiers,
    workspace_ux,
    write_event,
)
from boris.timeline_widget import TimelineWidget


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _teardown_window(qapp, win: core.MainWindow) -> None:
    if getattr(win, "automaticBackupTimer", None) is not None:
        win.automaticBackupTimer.stop()
    if (cb := getattr(win, "_disconnect_theme_cb", None)) is not None:
        cb()
        win._disconnect_theme_cb = None
    win.detach_event_store()
    if (pe := getattr(win, "plot_events", None)) is not None:
        pe.close()
        pe.deleteLater()
    win.hide()
    win.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _make_window(qapp, tmp_path: Path, monkeypatch) -> core.MainWindow:
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    win = core.MainWindow("", no_first_launch_dialog=True)
    win.resize(1200, 760)
    return win


def _sample_project(media_path: str = "", *, slash_shortcut: bool = False) -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj["project_format_version"] = cfg.project_format_version
    pj[cfg.ETHOGRAM] = {
        "0": {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_KEY: "r",
            cfg.BEHAVIOR_CODE: "RUN",
            cfg.DESCRIPTION: "Running",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {
                "0": {"name": "Speed", "type": cfg.SINGLE_SELECTION, "values": ["Fast", "Slow", "Medium"]},
            },
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
        "1": {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_KEY: "/" if slash_shortcut else "t",
            cfg.BEHAVIOR_CODE: "TAP",
            cfg.DESCRIPTION: "Tap",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {
                "0": {"name": "Target", "type": cfg.MULTI_SELECTION, "values": ["Left", "Right", "Center"]},
            },
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
        "2": {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_KEY: "s",
            cfg.BEHAVIOR_CODE: "SLEEP",
            cfg.DESCRIPTION: "Sleep",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
    }
    pj[cfg.SUBJECTS] = {
        "0": {cfg.SUBJECT_KEY: "a", cfg.SUBJECT_NAME: "Alice", cfg.DESCRIPTION: ""},
        "1": {cfg.SUBJECT_KEY: "b", cfg.SUBJECT_NAME: "Bob", cfg.DESCRIPTION: ""},
    }
    if media_path:
        pj[cfg.OBSERVATIONS]["obs1"] = {
            cfg.FILE: {str(i): ([media_path] if i == 1 else []) for i in range(1, 9)},
            cfg.TYPE: cfg.MEDIA,
            "date": "2026-01-01T00:00:00",
            cfg.DESCRIPTION: "",
            cfg.TIME_OFFSET: 0.0,
            cfg.EVENTS: [],
            cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
            cfg.INDEPENDENT_VARIABLES: {},
            cfg.MEDIA_INFO: {
                cfg.LENGTH: {media_path: 120.0},
                cfg.FPS: {media_path: 25.0},
                cfg.HAS_VIDEO: {media_path: True},
                cfg.HAS_AUDIO: {media_path: True},
                cfg.MEDIA_INFO_OFFSET: {"1": 0.0},
                cfg.PLAYER_PLOT_DISPLAY: {media_path: cfg.NOTHING},
            },
        }
    return pj


def _key_event(key: Qt.Key, text: str = "", mods: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> QKeyEvent:
    return QKeyEvent(QEvent.Type.KeyPress, key, mods, text)


def _mouse_event(ev_type: QEvent.Type, x: float, y: float, btn: Qt.MouseButton, held: Qt.MouseButton | None = None) -> QMouseEvent:
    pos = QPointF(x, y)
    return QMouseEvent(ev_type, pos, pos, btn, btn if held is None else held, Qt.KeyboardModifier.NoModifier)


def _lane_center_y(widget: TimelineWidget, lane_idx: int) -> float:
    _, _, tw, ty0, th, _ = widget._geometry_metrics()
    widget._ensure_visible_data(tw)
    return ty0 + (lane_idx + 0.5) * (th / len(widget._cached_lanes))


def _forbid_modal_dialogs(monkeypatch) -> None:
    def _fail(*_args, **_kwargs):
        pytest.fail("Unexpected modal dialog invocation")

    for cls, attr in (
        (QDialog, "exec"),
        (QDialog, "exec_"),
        (QMessageBox, "warning"),
        (QMessageBox, "critical"),
        (QMessageBox, "information"),
        (QMessageBox, "question"),
    ):
        monkeypatch.setattr(cls, attr, _fail)


def test_workspace_presets_menu_and_save_restore_roundtrip(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        # Menu wiring under Tools -> Workspace
        assert hasattr(win, "menuWorkspace")
        assert set(win.workspace_preset_actions.keys()) == set(workspace_ux.WORKSPACE_PRESETS)

        # Attach active MEDIA observation + 2 real QDockWidget players + mock audio plots
        media_file = tmp_path / "clip.mp4"
        media_file.write_bytes(b"mp4")
        pj = _sample_project(str(media_file))
        pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = [[dec("1.000"), "Alice", "RUN", "Fast", "", 25]]
        win.load_project(str(tmp_path / "p.boris"), False, pj)
        win.observationId = "obs1"
        win.playerType = cfg.MEDIA
        p1, p2 = QDockWidget("Player #1", win), QDockWidget("Player #2", win)
        p1.setObjectName("dw_player_0")
        p2.setObjectName("dw_player_1")
        p1.player = SimpleNamespace(pause=True, time_pos=1.0, playlist=[{"filename": str(media_file)}], playlist_pos=0)
        p2.player = SimpleNamespace(pause=True, time_pos=1.0, playlist=[], playlist_pos=0)
        p1.media_durations = [120_000]
        win.dw_player = [p1, p2]

        wf_widget, sp_widget = QWidget(), QWidget()
        wf_widget.hidden = sp_widget.hidden = True
        win.waveform = {str(media_file): wf_widget}
        win.spectro = {str(media_file): sp_widget}
        win.load_tw_events("obs1")
        win.show()
        qapp.processEvents()

        # 1. Coding
        assert workspace_ux.apply_workspace_preset(win, "coding") is True
        assert win.dockWidgetArea(win.dwEthogram) == Qt.DockWidgetArea.LeftDockWidgetArea
        assert win.dockWidgetArea(win.dwSubjects) == Qt.DockWidgetArea.LeftDockWidgetArea
        assert win.dockWidgetArea(win.dwEvents) == Qt.DockWidgetArea.RightDockWidgetArea
        assert not win.dw_info.isVisible()
        assert p1.isVisible() and p2.isVisible()

        # Save layout in coding preset
        assert workspace_ux.save_workspace_layout(win) is True
        assert win.config_param.get("workspace_saved_state")

        # 2. Multi-Cam
        workspace_ux.apply_workspace_preset(win, "multi_cam")
        assert win.dockWidgetArea(win.dwEthogram) == Qt.DockWidgetArea.RightDockWidgetArea
        assert win.dockWidgetArea(win.dwEvents) == Qt.DockWidgetArea.BottomDockWidgetArea
        assert win.dockWidgetArea(p1) == Qt.DockWidgetArea.TopDockWidgetArea
        assert win.dockWidgetArea(p2) == Qt.DockWidgetArea.TopDockWidgetArea

        # 3. Bioacoustics -> shows TimelineWidget + waveform/spectro
        workspace_ux.apply_workspace_preset(win, "bioacoustics")
        assert isinstance(getattr(win, "plot_events", None), TimelineWidget)
        assert win.plot_events.isVisible()
        assert wf_widget.isVisible() and sp_widget.isVisible()

        # 4. Review -> dw_info visible, dwEvents right, TimelineWidget visible
        workspace_ux.apply_workspace_preset(win, "review")
        assert win.dw_info.isVisible()
        assert win.dockWidgetArea(win.dwEvents) == Qt.DockWidgetArea.RightDockWidgetArea
        assert win.plot_events.isVisible()

        # Restore saved "coding" layout -> dw_info hidden again & coding areas restored
        assert workspace_ux.restore_workspace_layout(win) is True
        qapp.processEvents()
        assert win.dockWidgetArea(win.dwEvents) == Qt.DockWidgetArea.RightDockWidgetArea
        assert not win.dw_info.isVisible()

        with pytest.raises(ValueError, match="Unknown workspace preset"):
            workspace_ux.apply_workspace_preset(win, "invalid_preset")
        wf_widget.close()
        sp_widget.close()
    finally:
        _teardown_window(qapp, win)


def test_command_palette_actions_obs_timestamp_and_presets(qapp, tmp_path, monkeypatch):
    assert workspace_ux.parse_timestamp_query("1:23") == dec(83)
    assert workspace_ux.parse_timestamp_query("45.5") == dec("45.5")
    assert workspace_ux.parse_timestamp_query("01:02:03.5") == dec("3723.5")
    assert workspace_ux.parse_timestamp_query("1:99") is None
    assert workspace_ux.parse_timestamp_query("hello") is None

    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        pj = _sample_project(str(tmp_path / "a.mp4"))
        pj[cfg.OBSERVATIONS]["obs2"] = copy.deepcopy(pj[cfg.OBSERVATIONS]["obs1"])
        win.load_project(str(tmp_path / "p.boris"), False, pj)
        win.observationId = "obs1"
        win.playerType = cfg.MEDIA
        win.show()
        qapp.processEvents()

        seeks: list[dec] = []
        monkeypatch.setattr(win, "seek_mediaplayer", lambda t, player=0: seeks.append(t))

        # Timestamp jump via palette ("1:23" -> 83s, "45.5" -> 45.5s)
        win.command_palette.open_palette()
        win.command_palette.search.setText("1:23")
        assert win.command_palette.list_widget.item(0).text().startswith("Go to time: 1:23")
        QApplication.sendEvent(win.command_palette.search, _key_event(Qt.Key.Key_Return))
        assert seeks == [dec(83)]

        win.command_palette.open_palette()
        win.command_palette.search.setText("45.5")
        assert win.command_palette.execute_selected() is True
        assert seeks[-1] == dec("45.5")

        # Execute workspace preset via palette
        win.command_palette.open_palette()
        win.command_palette.search.setText("Workspace: Multi-Cam")
        assert win.command_palette.execute_selected() is True
        assert win._active_workspace_preset == "multi_cam"

        # Switch observation via palette
        switched: list[tuple[str, str]] = []
        monkeypatch.setattr(observation_operations, "close_observation", lambda _w, **_kw: True)
        monkeypatch.setattr(observation_operations, "load_observation", lambda _w, oid, mode=cfg.OBS_START: switched.append((oid, mode)) or "")
        win.command_palette.open_palette()
        win.command_palette.search.setText("Open observation: obs2")
        assert win.command_palette.execute_selected() is True
        assert switched == [("obs2", cfg.OBS_START)]

        # Menu actions discovered (e.g. Relink missing media..., Export...)
        cmds = [label for label, _h, _cb in workspace_ux.collect_commands(win, "Relink")]
        assert any("Relink missing media" in c for c in cmds)

        # Esc closes palette cleanly
        win.command_palette.open_palette()
        assert win.command_palette.isVisible()
        QApplication.sendEvent(win.command_palette.search, _key_event(Qt.Key.Key_Escape))
        assert not win.command_palette.isVisible()
    finally:
        _teardown_window(qapp, win)


def test_non_modal_modifier_popover_keyboard_flow_zero_modal_exec(qapp, monkeypatch):
    _forbid_modal_dialogs(monkeypatch)

    # 1) Single-selection with 1-9 key + Enter via non-modal exec_() (local QEventLoop, NEVER QDialog.exec)
    mods_single = {"0": {"name": "Speed", "type": cfg.SINGLE_SELECTION, "values": ["Fast", "Slow", "Medium"]}}
    pop = select_modifiers.ModifiersList("RUN", copy.deepcopy(mods_single), "")
    assert not pop.isModal()
    assert pop.windowModality() == Qt.WindowModality.NonModal

    def _drive_single():
        live = select_modifiers.active_popover()
        assert live is pop
        QApplication.sendEvent(live.filter_edit, _key_event(Qt.Key.Key_2, "2"))
        QApplication.sendEvent(live.filter_edit, _key_event(Qt.Key.Key_Return))

    QTimer.singleShot(0, _drive_single)
    assert pop.exec_() == int(QDialog.DialogCode.Accepted)
    assert select_modifiers.format_selected_modifiers(pop.get_modifiers()) == "Slow"
    pop.deleteLater()

    # 2) Multi-selection: 1 and 3 toggle, Enter confirms via show_non_modal(callback)
    mods_multi = {"0": {"name": "Zone", "type": cfg.MULTI_SELECTION, "values": ["North", "South", "East"]}}
    pop2 = workspace_ux.ModifierPopover("TAP", copy.deepcopy(mods_multi), "")
    got: list[tuple[bool, str]] = []
    pop2.show_non_modal(lambda ok, res: got.append((ok, select_modifiers.format_selected_modifiers(res))))
    QApplication.sendEvent(pop2.filter_edit, _key_event(Qt.Key.Key_1, "1"))
    QApplication.sendEvent(pop2.filter_edit, _key_event(Qt.Key.Key_3, "3"))
    QApplication.sendEvent(pop2.filter_edit, _key_event(Qt.Key.Key_Return))
    assert got == [(True, "North,East")]
    pop2.deleteLater()

    # 3) Live inline filter + Enter confirm + Esc cancel
    pop3 = select_modifiers.ModifiersList("RUN", copy.deepcopy(mods_single), "")
    got3: list[tuple[bool, str]] = []
    pop3.show_non_modal(lambda ok, res: got3.append((ok, select_modifiers.format_selected_modifiers(res))))
    pop3.filter_edit.setText("med")
    QApplication.sendEvent(pop3.filter_edit, _key_event(Qt.Key.Key_Return))
    assert got3 == [(True, "Medium")]
    pop3.deleteLater()

    pop4 = select_modifiers.ModifiersList("RUN", copy.deepcopy(mods_single), "")
    QTimer.singleShot(0, lambda: QApplication.sendEvent(pop4.filter_edit, _key_event(Qt.Key.Key_Escape)))
    assert pop4.exec_() == int(QDialog.DialogCode.Rejected)
    pop4.deleteLater()

    # 4) Invalid numeric modifier displays inline error without modal QMessageBox
    mods_num = {"0": {"name": "Count", "type": cfg.NUMERIC_MODIFIER, "values": []}}
    pop5 = select_modifiers.ModifiersList("COUNT", copy.deepcopy(mods_num), "")
    pop5.show_non_modal()
    pop5.modifiers_dict["0"]["widget"].setText("not-a-number")
    assert pop5.pbOK_clicked() is False
    assert pop5.lb_error.isVisible()
    pop5.modifiers_dict["0"]["widget"].setText("3.5")
    assert pop5.pbOK_clicked() is True
    assert select_modifiers.format_selected_modifiers(pop5.get_modifiers()) == "3.5"
    pop5.deleteLater()


def test_inline_filter_preserves_ctrl_f_and_slash_shortcut_rules(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        # Standard OS keymap is default: Ctrl+O/N/S/Q standard OS, Ctrl+F inline filter, Alt+Right jump forward
        assert win.actionOpen_project.shortcut() == QKeySequence("Ctrl+O")
        assert win.actionNew_project.shortcut() == QKeySequence("Ctrl+N")
        assert win.actionSave_project.shortcut() == QKeySequence("Ctrl+S")
        assert win.actionQuit.shortcut() == QKeySequence("Ctrl+Q")
        assert win._sc_inline_filter.key() == QKeySequence("Ctrl+F")
        assert win.actionJumpForward.shortcut() == QKeySequence("Alt+Right")

        # Classic BORIS keymap restores Ctrl+F strictly to actionJumpForward
        win.apply_keymap_preset(cfg.KEYMAP_CLASSIC)
        assert win.actionJumpForward.shortcut() == QKeySequence("Ctrl+F")
        assert win._sc_inline_filter.key() == QKeySequence("Ctrl+Shift+F")
        jumped = Mock()
        monkeypatch.setattr(win, "jumpForward_activated", jumped)
        win.actionJumpForward.setEnabled(True)
        win.actionJumpForward.trigger()
        jumped.assert_called_once()
        win.apply_keymap_preset(cfg.KEYMAP_STANDARD)

        # Load project WITHOUT '/' assigned in ethogram/subjects
        pj = _sample_project(str(tmp_path / "a.mp4"), slash_shortcut=False)
        pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = [
            [dec("1.000"), "Alice", "RUN", "Fast", "sprint", 25],
            [dec("3.000"), "Alice", "RUN", "Fast", "", 75],
            [dec("5.000"), "Bob", "TAP", "Left", "note-bob", 125],
        ]
        win.load_project(str(tmp_path / "p.boris"), False, pj)
        win.observationId = "obs1"
        win.playerType = cfg.MEDIA
        win.load_tw_events("obs1")
        win.show()
        qapp.processEvents()

        # Pressing '/' opens & focuses inline event filter when unassigned and no text input focused
        assert not win.inline_event_filter.isVisible()
        win.keyPressEvent(_key_event(Qt.Key.Key_Slash, "/"))
        assert win.inline_event_filter.isVisible()

        # Filter by comment/subject/behavior/modifier text
        win.inline_event_filter.search_edit.setText("note-bob")
        assert win.tv_events.model().rowCount() == 1

        # Repopulating tv_events MUST preserve active inline filter instead of resetting it!
        win.load_tw_events("obs1")
        assert win.tv_events.model().rowCount() == 1

        # Filter by state type (STOP only)
        win.inline_event_filter.search_edit.clear()
        win.inline_event_filter.state_combo.setCurrentText(cfg.STOP)
        assert win.tv_events.model().rowCount() == 1
        win.load_tw_events("obs1")
        assert win.tv_events.model().rowCount() == 1

        # Esc clears filter, hides bar, restores all 3 rows
        QApplication.sendEvent(win.inline_event_filter.search_edit, _key_event(Qt.Key.Key_Escape))
        assert not win.inline_event_filter.isVisible()
        assert win.tv_events.model().rowCount() == 3

        # Ctrl+Shift+F shortcut activates inline filter bar
        win._sc_inline_filter.activated.emit()
        assert win.inline_event_filter.isVisible()
        win.inline_event_filter.clear_and_close()

        # When a text input has focus, '/' must NOT open inline filter
        le = QLineEdit(win)
        le.show()
        le.setFocus()
        qapp.processEvents()
        assert workspace_ux.should_open_inline_filter_on_slash(win) is False
        le.deleteLater()

        # When '/' IS an ethogram behavior shortcut, '/' MUST NOT open inline filter
        pj_slash = _sample_project(str(tmp_path / "a.mp4"), slash_shortcut=True)
        win.load_project(str(tmp_path / "p2.boris"), False, pj_slash)
        win.observationId = "obs1"
        win.playerType = cfg.MEDIA
        assert workspace_ux.should_open_inline_filter_on_slash(win) is False
        coded = []
        monkeypatch.setattr(win, "getLaps", lambda: dec("7.000"))
        monkeypatch.setattr(win, "get_frame_index", lambda: 175)
        monkeypatch.setattr(win, "is_playing", lambda: False)
        monkeypatch.setattr(write_event, "write_event", lambda _w, ev, t: coded.append((ev[cfg.BEHAVIOR_CODE], t)) or 0)
        win.keyPressEvent(_key_event(Qt.Key.Key_Slash, "/"))
        assert not win.inline_event_filter.isVisible()
        assert coded == [("TAP", dec("7.000"))]
    finally:
        _teardown_window(qapp, win)


def test_drag_drop_relink_missing_media_and_unpaired_badge(qapp, tmp_path, monkeypatch):
    _forbid_modal_dialogs(monkeypatch)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        # 1) Smart missing-media relinker: Windows path with NFC 'é' -> POSIX NFD 'e\u0301' in subdir
        media_dir = tmp_path / "recovered" / "nested"
        media_dir.mkdir(parents=True)
        nfd_name = unicodedata.normalize("NFD", "Clip_é.mp4")
        actual_media = media_dir / nfd_name
        actual_media.write_bytes(b"fake-video")

        win_old_path = r"C:\Users\Researcher\Clips\Clip_é.mp4"
        missing_other = r"D:\Gone\Unfindable.mp4"
        pj = _sample_project()
        pj[cfg.OBSERVATIONS]["obs_win"] = {
            cfg.TYPE: cfg.MEDIA,
            cfg.FILE: {"1": [win_old_path, missing_other], "2": []},
            cfg.EVENTS: [],
            cfg.MEDIA_INFO: {
                cfg.LENGTH: {win_old_path: 42.5, missing_other: 10.0},
                cfg.FPS: {win_old_path: 30.0, missing_other: 25.0},
                cfg.HAS_AUDIO: {win_old_path: True, missing_other: False},
                cfg.HAS_VIDEO: {win_old_path: True, missing_other: True},
                cfg.PLAYER_PLOT_DISPLAY: {win_old_path: cfg.NOTHING, missing_other: cfg.NOTHING},
                cfg.MEDIA_INFO_OFFSET: {"1": 0.0},
            },
        }
        summary = project_functions.relink_missing_media(pj, str(tmp_path / "proj.boris"), [tmp_path / "recovered"])
        assert len(summary["relinked"]) == 1
        assert summary["relinked"][0]["old_path"] == win_old_path
        assert summary["relinked"][0]["new_path"] == str(actual_media)
        assert len(summary["still_missing"]) == 1
        assert summary["still_missing"][0]["path"] == missing_other

        obs = pj[cfg.OBSERVATIONS]["obs_win"]
        assert obs[cfg.FILE]["1"][0] == str(actual_media)
        for key in (cfg.LENGTH, cfg.FPS, cfg.HAS_AUDIO, cfg.HAS_VIDEO, cfg.PLAYER_PLOT_DISPLAY):
            assert win_old_path not in obs[cfg.MEDIA_INFO][key]
            assert str(actual_media) in obs[cfg.MEDIA_INFO][key]
        assert obs[cfg.MEDIA_INFO][cfg.LENGTH][str(actual_media)] == 42.5
        assert obs[cfg.MEDIA_INFO][cfg.FPS][str(actual_media)] == 30.0

        # 2) Drag-and-drop project (.boris) and media (.mp4) via QDragEnterEvent & QDropEvent
        proj_path = tmp_path / "dropped.boris"
        proj_path.write_text(json.dumps(_sample_project()), encoding="utf-8")

        mime_proj = QMimeData()
        mime_proj.setUrls([QUrl.fromLocalFile(str(proj_path))])
        drag_ev = QDragEnterEvent(QPointF(10, 10).toPoint(), Qt.DropAction.CopyAction, mime_proj, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        win.dragEnterEvent(drag_ev)
        assert drag_ev.isAccepted()
        drop_ev = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime_proj, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        win.dropEvent(drop_ev)
        assert drop_ev.isAccepted()
        assert win.project is True
        assert Path(win.projectFileName) == proj_path

        # Drop media when no observation open -> creates & loads MEDIA observation (stubbing libmpv init)
        loaded_obs: list[str] = []
        monkeypatch.setattr(
            observation_operations,
            "initialize_new_media_observation",
            lambda w: (setattr(w, "playerType", cfg.MEDIA), loaded_obs.append(w.observationId), True)[2],
        )
        vid1 = tmp_path / "trial_cam.mp4"
        vid1.write_bytes(b"mp4")
        mime_vid = QMimeData()
        mime_vid.setUrls([QUrl.fromLocalFile(str(vid1))])
        drop_vid = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime_vid, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        win.dropEvent(drop_vid)
        assert win.observationId == "trial_cam"
        assert loaded_obs == ["trial_cam"]

        # Dropping a second media while obs is active creates a NEW observation without corrupting active obs!
        vid2 = tmp_path / "trial_cam_2.mp4"
        vid2.write_bytes(b"mp4")
        res2 = win.handle_dropped_paths([str(vid2)])
        assert res2["created_observation"] == "trial_cam_2"
        assert win.observationId == "trial_cam"
        assert "trial_cam_2" in win.pj[cfg.OBSERVATIONS]

        # 3) Unpaired-state jump badge: appears, cycles rows, seeks media, hides when paired
        seeks: list[dec] = []
        monkeypatch.setattr(win, "seek_mediaplayer", lambda t, player=0: seeks.append(t))
        win.dw_player = [SimpleNamespace(player=SimpleNamespace(pause=True, time_pos=0.0))]
        store = win.get_event_store("trial_cam")
        store.replace_all([
            [dec("2.000"), "Alice", "RUN", "Fast", "", 50],
            [dec("5.000"), "Alice", "TAP", "Left", "", 125],
            [dec("8.000"), "Bob", "SLEEP", "", "", 200],
        ])
        win.load_tw_events("trial_cam")
        win.show()
        qapp.processEvents()
        assert win.btn_unpaired_states.isVisible()
        assert win.btn_unpaired_states.text() == "Unpaired: 2"

        # Cycle clicks -> row 0 (t=2s), then row 2 (t=8s), then wraps to row 0
        assert workspace_ux.jump_next_unpaired_state(win) == 0
        assert win.tv_events.currentIndex().row() == 0
        assert seeks[-1] == dec("2.000")
        assert workspace_ux.jump_next_unpaired_state(win) == 2
        assert win.tv_events.currentIndex().row() == 2
        assert seeks[-1] == dec("8.000")
        assert workspace_ux.jump_next_unpaired_state(win) == 0

        # Close both open states -> badge hides automatically via model signals
        store.insert([dec("10.000"), "Alice", "RUN", "Fast", "", 250])
        store.insert([dec("12.000"), "Bob", "SLEEP", "", "", 300])
        assert not win.btn_unpaired_states.isVisible()
    finally:
        _teardown_window(qapp, win)


def test_e2e_headless_gui_workflow_zero_modal_interruptions(qapp, tmp_path, monkeypatch):
    """plan.md:229 E2E headless GUI workflow: open project -> drop video -> code 20 events w/ modifiers (keyboard popover, zero modal QDialog.exec()) -> scrub timeline -> drag-adjust event on TimelineWidget -> undo & redo -> inline filter -> export CSV/TSV + Ctrl+F preserved."""
    _forbid_modal_dialogs(monkeypatch)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        # 1) Open project via drag-and-drop
        proj_path = tmp_path / "e2e.boris"
        proj_path.write_text(json.dumps(_sample_project()), encoding="utf-8")
        mime_proj = QMimeData()
        mime_proj.setUrls([QUrl.fromLocalFile(str(proj_path))])
        win.dropEvent(QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime_proj, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        assert win.project is True

        # 2) Drop video -> creates & loads MEDIA observation with headless mock player (no libmpv2)
        video_path = tmp_path / "session_clip.mp4"
        video_path.write_bytes(b"synthetic-mp4")
        seeks: list[dec] = []

        def _fake_init_media(w):
            w.playerType = cfg.MEDIA
            w.dwEvents.setVisible(True)
            w.dwEthogram.setVisible(True)
            w.dwSubjects.setVisible(True)
            obs = w.pj[cfg.OBSERVATIONS][w.observationId]
            obs[cfg.MEDIA_INFO][cfg.LENGTH][str(video_path)] = 120.0
            obs[cfg.MEDIA_INFO][cfg.FPS][str(video_path)] = 25.0
            p = QDockWidget("Player #1", w)
            p.player = SimpleNamespace(pause=True, time_pos=0.0, playlist=[{"filename": str(video_path)}], playlist_pos=0)
            p.media_durations = [120_000]
            w.dw_player = [p]
            w.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, p)
            return True

        monkeypatch.setattr(observation_operations, "initialize_new_media_observation", _fake_init_media)
        monkeypatch.setattr(win, "seek_mediaplayer", lambda t, player=0: (seeks.append(t), setattr(win.dw_player[0].player, "time_pos", float(t)))[0])

        mime_vid = QMimeData()
        mime_vid.setUrls([QUrl.fromLocalFile(str(video_path))])
        win.dropEvent(QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime_vid, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
        assert win.observationId == "session_clip"
        win.currentSubject = "Alice"
        win.show()
        qapp.processEvents()

        # 3) Code 20 events with modifiers using keyboard-first non-modal popover (ZERO QDialog.exec())
        for i in range(20):
            t_ev = dec(f"{(i + 1) * 2}.000")
            is_tap = i % 2 == 1
            eth_idx = "1" if is_tap else "0"
            ev = win.full_event(eth_idx)
            ev[cfg.FRAME_INDEX] = int(t_ev * 25)
            key_pick = Qt.Key.Key_1 if ((i // 4) % 2 == 0) else Qt.Key.Key_2
            key_char = "1" if key_pick == Qt.Key.Key_1 else "2"

            def _drive_popover(k=key_pick, ch=key_char):
                pop = select_modifiers.active_popover()
                assert pop is not None and not pop.isModal()
                QApplication.sendEvent(pop.filter_edit, _key_event(k, ch))
                QApplication.sendEvent(pop.filter_edit, _key_event(Qt.Key.Key_Return))

            QTimer.singleShot(0, _drive_popover)
            rc = write_event.write_event(win, ev, t_ev)
            assert rc == 0

        store = win.get_event_store("session_clip")
        assert len(store.events) == 20
        assert all(row[cfg.EVENT_MODIFIER_FIELD_IDX] != "" for row in store.events)

        # 4) Open & scrub TimelineWidget
        win.show_plot_widget(cfg.EVENTS_PLOT)
        tl = win.plot_events
        assert isinstance(tl, TimelineWidget)
        tl.resize(800, 260)
        tl.set_view_range(0.0, 50.0)
        qapp.processEvents()
        seeks.clear()
        x_scrub = tl.time_to_x(25.0)
        tl.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, x_scrub, 10.0, Qt.MouseButton.LeftButton))
        tl.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, x_scrub, 10.0, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
        assert len(seeks) == 1 and abs(seeks[0] - dec("25.000")) <= dec("0.500")

        # 5) Drag-adjust a TAP point event on TimelineWidget (at t=4.000 -> drag to t=5.000)
        tl._ensure_visible_data(tl._geometry_metrics()[2])
        tap_lane = next(idx for idx, lane in enumerate(tl._cached_lanes) if lane[1] == "TAP")
        y_tap = _lane_center_y(tl, tap_lane)
        orig_t = store.events[1][0]
        assert orig_t == dec("4.000")
        x0, x1 = tl.time_to_x(float(orig_t)), tl.time_to_x(5.0)
        tl.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, x0, y_tap, Qt.MouseButton.LeftButton))
        tl.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, x1, y_tap, Qt.MouseButton.LeftButton))
        tl.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, x1, y_tap, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
        moved_t = store.events[1][0]
        assert moved_t != orig_t and abs(moved_t - dec("5.000")) <= dec("0.500")

        # 6) Undo (Ctrl+Z) & Redo (Ctrl+Shift+Z)
        win.keyPressEvent(_key_event(Qt.Key.Key_Z, "z", Qt.KeyboardModifier.ControlModifier))
        assert store.events[1][0] == orig_t
        win.keyPressEvent(_key_event(Qt.Key.Key_Z, "Z", Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier))
        assert store.events[1][0] == moved_t

        # 7) Inline filter via '/' + Esc clear
        win.tv_events.setFocus()
        qapp.processEvents()
        win.keyPressEvent(_key_event(Qt.Key.Key_Slash, "/"))
        assert win.inline_event_filter.isVisible()
        win.inline_event_filter.search_edit.setText("TAP")
        assert win.tv_events.model().rowCount() == 10
        QApplication.sendEvent(win.inline_event_filter.search_edit, _key_event(Qt.Key.Key_Escape))
        assert not win.inline_event_filter.isVisible()
        assert win.tv_events.model().rowCount() == 20

        # 8) Keymap switch: Standard OS uses Ctrl+F for inline filter, Classic BORIS restores Ctrl+F to JumpForward
        assert win._sc_inline_filter.key() == QKeySequence("Ctrl+F")
        win.apply_keymap_preset(cfg.KEYMAP_CLASSIC)
        jumped = Mock()
        monkeypatch.setattr(win, "jumpForward_activated", jumped)
        assert win.actionJumpForward.shortcut() == QKeySequence("Ctrl+F")
        win.actionJumpForward.setEnabled(True)
        win.actionJumpForward.trigger()
        jumped.assert_called_once()
        win.apply_keymap_preset(cfg.KEYMAP_STANDARD)

        # 9) Export CSV and TSV
        params = {
            cfg.SELECTED_SUBJECTS: ["Alice"],
            cfg.SELECTED_BEHAVIORS: ["RUN", "TAP"],
            "time": cfg.TIME_EVENTS,
            "start time": dec(0),
            "end time": dec(120),
            "include modifiers": True,
            "exclude behaviors": False,
        }
        obs = win.pj[cfg.OBSERVATIONS]["session_clip"]
        for ext in ("csv", "tsv"):
            out_path = tmp_path / f"events.{ext}"
            ok, err = export_observation.export_tabular_events(win.pj, params, "session_clip", obs, win.pj[cfg.ETHOGRAM], str(out_path), ext)
            assert ok, err
            lines = out_path.read_text(encoding="utf-8").splitlines()
            assert len(lines) == 21  # header + 20 coded events
            assert any("Fast" in ln or "Slow" in ln for ln in lines[1:])
            assert any("Left" in ln or "Right" in ln for ln in lines[1:])
    finally:
        _teardown_window(qapp, win)


def test_pending_modifier_popover_cancelled_on_observation_switch(qapp, tmp_path, monkeypatch):
    """F1 regression: switching observation via Command Palette cancels pending popover with zero cross-obs write."""
    _forbid_modal_dialogs(monkeypatch)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        pj = _sample_project()
        for name in ("A", "B"):
            pj[cfg.OBSERVATIONS][name] = {
                cfg.TYPE: cfg.LIVE,
                "date": "2026-01-01T00:00:00",
                cfg.DESCRIPTION: "",
                cfg.TIME_OFFSET: dec("0.000"),
                cfg.EVENTS: [],
                cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
                cfg.INDEPENDENT_VARIABLES: {},
            }
        win.load_project(str(tmp_path / "proj.boris"), False, pj)
        win.project_changed = Mock()
        win.show()
        qapp.processEvents()

        workspace_ux._switch_observation(win, "A")
        win.currentSubject = "Alice"
        ev = win.full_event("1")

        def _select_then_switch_obs():
            pop = select_modifiers.active_popover()
            assert pop is not None
            QTest.keyClick(pop.filter_edit, Qt.Key.Key_1)
            win.command_palette.open_palette()
            win.command_palette.search.setText("Open observation: B")
            win.command_palette.execute_selected()
            assert select_modifiers.active_popover() is None
            QTest.keyClick(pop.filter_edit, Qt.Key.Key_Return)

        QTimer.singleShot(0, _select_then_switch_obs)
        rc = write_event.write_event(win, ev, dec("2.0"))
        assert rc == 1
        assert win.observationId == "B"
        assert win.pj[cfg.OBSERVATIONS]["A"][cfg.EVENTS] == []
        assert win.pj[cfg.OBSERVATIONS]["B"][cfg.EVENTS] == []
    finally:
        _teardown_window(qapp, win)


def test_dropped_media_decimal_offset_and_cancelled_project_drop(qapp, tmp_path, monkeypatch):
    """F2 & F3 regressions: dropped clip sets Decimal TIME_OFFSET so mpv_timer_out works; cancelled project drop leaves previous project intact."""
    _forbid_modal_dialogs(monkeypatch)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        pj = _sample_project()
        win.load_project(str(tmp_path / "initial.boris"), False, pj)
        win.project_changed = Mock()

        clip = tmp_path / "clip.mp4"
        if ffmpeg := shutil.which("ffmpeg"):
            win.ffmpeg_bin = ffmpeg
            subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=16x16:d=5", str(clip)], check=True)
        else:
            clip.write_bytes(b"synthetic-mp4")

        # F3: cancelled project switch on mixed drop must not create any observation in previous project
        other_proj = tmp_path / "other.boris"
        other_proj.write_text(json.dumps(_sample_project()), encoding="utf-8")
        monkeypatch.setattr(win, "_confirm_close_current_project", lambda: False)
        cancel_res = win.handle_dropped_paths([str(other_proj), str(clip)], auto_load=False)
        assert cancel_res["cancelled"] is True
        assert cancel_res["opened_project"] == ""
        assert cancel_res["created_observation"] == ""
        assert "clip" not in win.pj[cfg.OBSERVATIONS]

        # F2: direct media drop initializes Decimal TIME_OFFSET and mpv_timer_out runs without TypeError
        drop_res = win.handle_dropped_paths([str(clip)], auto_load=False)
        assert drop_res["created_observation"] == "clip"
        obs = win.pj[cfg.OBSERVATIONS]["clip"]
        assert isinstance(obs[cfg.TIME_OFFSET], dec)
        assert obs[cfg.TIME_OFFSET] == dec("0.000")

        win.observationId = "clip"
        win.playerType = cfg.MEDIA
        win.load_tw_events("clip")
        win.video_slider = SimpleNamespace(setValue=Mock())
        fake_player = SimpleNamespace(
            pause=True, time_pos=2.0, playlist_pos=0, playlist_count=1, playlist=[{"filename": str(clip)}], duration=5.0, estimated_frame_number=50
        )
        win.dw_player = [SimpleNamespace(player=fake_player, media_durations=[5000], setWindowTitle=Mock())]
        win.mpv_timer_out(force=True)
        assert "clip.mp4" in win.lb_current_media_time.text()
    finally:
        _teardown_window(qapp, win)


def test_relink_missing_media_multicam_disambiguation_and_ambiguity(tmp_path):
    """F4 regression: duplicate basenames disambiguate by parent dir suffix and never overwrite distinct camera metadata."""
    for folder in ("cam1", "cam2"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "a.mp4").write_bytes(b"mp4")

    # (a) Disambiguated multi-cam: old/cam1/a.mp4 (25 fps) + old/cam2/a.mp4 (60 fps)
    cam_paths = ["old/cam1/a.mp4", "old/cam2/a.mp4"]
    obs_multi = {
        cfg.TYPE: cfg.MEDIA,
        cfg.FILE: {"1": [cam_paths[0]], "2": [cam_paths[1]]},
        cfg.MEDIA_INFO: {
            cfg.FPS: {cam_paths[0]: 25.0, cam_paths[1]: 60.0},
            cfg.LENGTH: {cam_paths[0]: 10.0, cam_paths[1]: 20.0},
        },
    }
    res_multi = project_functions.relink_missing_media({cfg.OBSERVATIONS: {"multi": obs_multi}}, search_dirs=[tmp_path])
    assert len(res_multi["relinked"]) == 2 and res_multi["still_missing"] == []
    c1, c2 = str(tmp_path / "cam1" / "a.mp4"), str(tmp_path / "cam2" / "a.mp4")
    assert obs_multi[cfg.FILE]["1"] == [c1]
    assert obs_multi[cfg.FILE]["2"] == [c2]
    assert obs_multi[cfg.MEDIA_INFO][cfg.FPS] == {c1: 25.0, c2: 60.0}
    assert obs_multi[cfg.MEDIA_INFO][cfg.LENGTH] == {c1: 10.0, c2: 20.0}

    # (b) Truly ambiguous duplicate basenames with non-matching parent dirs -> left in still_missing untouched
    amb_paths = ["old/dirX/a.mp4", "old/dirY/a.mp4"]
    obs_amb = {
        cfg.TYPE: cfg.MEDIA,
        cfg.FILE: {"1": [amb_paths[0]], "2": [amb_paths[1]]},
        cfg.MEDIA_INFO: {cfg.FPS: {amb_paths[0]: 25.0, amb_paths[1]: 60.0}},
    }
    res_amb = project_functions.relink_missing_media({cfg.OBSERVATIONS: {"amb": obs_amb}}, search_dirs=[tmp_path])
    assert res_amb["relinked"] == []
    assert [m["path"] for m in res_amb["still_missing"]] == amb_paths
    assert obs_amb[cfg.FILE] == {"1": [amb_paths[0]], "2": [amb_paths[1]]}
    assert obs_amb[cfg.MEDIA_INFO][cfg.FPS] == {amb_paths[0]: 25.0, amb_paths[1]: 60.0}


def test_unpaired_state_badge_offset_and_untimed_images(qapp, tmp_path, monkeypatch):
    """F5 regression: badge subtracts TIME_OFFSET matching tv_events_doubleClicked and detects untimed NaN IMAGES state events."""
    _forbid_modal_dialogs(monkeypatch)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        pj = _sample_project()
        pj[cfg.OBSERVATIONS]["offset_media"] = {
            cfg.TYPE: cfg.MEDIA,
            cfg.FILE: {"1": ["clip.mp4"]},
            cfg.TIME_OFFSET: dec(10),
            cfg.EVENTS: [[dec(12), "Alice", "RUN", "Fast", "", 50]],
            cfg.MEDIA_INFO: {},
        }
        pj[cfg.OBSERVATIONS]["untimed_images"] = {
            cfg.TYPE: cfg.IMAGES,
            cfg.TIME_OFFSET: dec(0),
            cfg.EVENTS: [[dec("NaN"), "Alice", "RUN", "Fast", "", 1, "a.jpg"]],
        }
        win.load_project(str(tmp_path / "proj.boris"), False, pj)
        win.show()
        qapp.processEvents()

        # (a) Offset +10 s with event at 12 s -> badge seek matches tv_events_doubleClicked (Decimal('2'))
        win.observationId = "offset_media"
        win.playerType = cfg.MEDIA
        win.config_param["repositioning_time_offset"] = 0
        win.dw_player = [SimpleNamespace(player=SimpleNamespace(pause=True, time_pos=0.0))]
        win.load_tw_events("offset_media")
        seeks: list[dec] = []
        monkeypatch.setattr(win, "seek_mediaplayer", lambda t, player=0: seeks.append(t))
        monkeypatch.setattr(win, "update_visualizations", Mock())

        assert workspace_ux.jump_next_unpaired_state(win) == 0
        badge_seek = seeks[-1]
        win.tv_events.selectRow(0)
        win.tv_events_doubleClicked()
        table_seek = seeks[-1]
        assert badge_seek == dec(2)
        assert badge_seek == table_seek

        # (b) Untimed IMAGES observation with NaN timestamp -> badge shows Unpaired: 1 and selects row 0 without seeking
        seeks.clear()
        win.observationId = "untimed_images"
        win.playerType = cfg.IMAGES
        win.load_tw_events("untimed_images")
        qapp.processEvents()
        assert workspace_ux.unpaired_state_rows(win) == [0]
        assert win.btn_unpaired_states.isVisible()
        assert win.btn_unpaired_states.text() == "Unpaired: 1"
        assert workspace_ux.jump_next_unpaired_state(win) == 0
        assert win.tv_events.currentIndex().row() == 0
        assert seeks == []

        # Also check standalone EventStore with NaN directly
        img_obs = pj[cfg.OBSERVATIONS]["untimed_images"]
        ok, _msg = project_functions.check_state_events_obs("untimed_images", pj[cfg.ETHOGRAM], img_obs, cfg.S)
        assert ok is False
        proxy_win = SimpleNamespace(
            observationId="untimed_images",
            pj=pj,
            event_store=event_store.EventStore(img_obs[cfg.EVENTS], cfg.IMAGES),
        )
        assert workspace_ux.unpaired_state_rows(proxy_win) == [0]
    finally:
        _teardown_window(qapp, win)


def test_f1a_f1b_cancelled_bulk_edit_and_excluded_write_rollback_and_keep_undo_isolated(qapp, tmp_path, monkeypatch):
    """F1a/F1b: observation switch during pending modifier cancels partial edits and never pushes Undo onto the new obs."""
    from boris import event_operations

    for case in ("bulk", "exclusions"):
        win = _make_window(qapp, tmp_path, monkeypatch)
        try:
            pj = _sample_project()
            for key, subject, start in (("A", "Alice", 1), ("B", "Bob", 11)):
                pj[cfg.OBSERVATIONS][key] = {
                    cfg.TYPE: cfg.LIVE,
                    "date": "2026-01-01T00:00:00",
                    cfg.DESCRIPTION: "",
                    cfg.TIME_OFFSET: dec(0),
                    cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
                    cfg.INDEPENDENT_VARIABLES: {},
                    cfg.EVENTS: [[dec(t), subject, "TAP", "Left", key] for t in (start, start + 1)],
                }
            if case == "exclusions":
                pj[cfg.ETHOGRAM]["2"][cfg.MODIFIERS] = {
                    "0": {"type": cfg.SINGLE_SELECTION, "name": "Depth", "values": ["Light", "Deep"], "ask at stop": True}
                }
                pj[cfg.ETHOGRAM]["1"].update({cfg.EXCLUDED: "RUN,SLEEP", cfg.MODIFIERS: {}})
                pj[cfg.OBSERVATIONS]["A"][cfg.EVENTS] = [
                    [dec(1), "Alice", "RUN", "Fast", ""],
                    [dec(2), "Alice", "SLEEP", "", ""],
                ]
            orig_a = [row[:] for row in pj[cfg.OBSERVATIONS]["A"][cfg.EVENTS]]
            orig_b = [row[:] for row in pj[cfg.OBSERVATIONS]["B"][cfg.EVENTS]]

            win.load_project(str(tmp_path / f"{case}.boris"), False, pj)
            win.show()
            qapp.processEvents()
            workspace_ux._switch_observation(win, "A")

            def _switch_to_b(w=win):
                assert select_modifiers.active_popover() is not None
                w.command_palette.open_palette()
                w.command_palette.search.setText("Open observation: B")
                w.command_palette.execute_selected()

            if case == "bulk":
                win.tv_events.selectAll()

                def _accept_edit_dialog():
                    dlg = qapp.activeModalWidget()
                    assert dlg is not None
                    dlg.rbComment.setChecked(True)
                    dlg.commentText.setText("updated")
                    QTimer.singleShot(0, _switch_to_b)
                    dlg.pbOK.click()

                QTimer.singleShot(0, _accept_edit_dialog)
                event_operations.edit_selected_events(win)
            else:
                win.currentSubject = "Alice"
                QTimer.singleShot(0, _switch_to_b)
                rc = write_event.write_event(win, win.full_event("1"), dec(5))
                assert rc == 1

            assert win.observationId == "B"
            assert win.pj[cfg.OBSERVATIONS]["A"][cfg.EVENTS] == orig_a
            assert win.pj[cfg.OBSERVATIONS]["B"][cfg.EVENTS] == orig_b
            assert win.undo_stack.count() == 0
            assert not win.actionUndo.isEnabled()
        finally:
            _teardown_window(qapp, win)


def test_f4a_f4b_relink_reserves_relative_existing_files_and_existing_media_info_keys(tmp_path):
    """F4a/F4b: project-relative occupied paths and pre-existing MEDIA_INFO destination keys block colliding relinks."""
    cam1 = tmp_path / "cam1" / "a.mp4"
    cam1.parent.mkdir()
    cam1.write_bytes(b"cam1")
    old = "old/cam2/a.mp4"
    proj = str(tmp_path / "p.boris")

    # F4a: player 1 holds project-relative "cam1/a.mp4" -> player 2's missing "old/cam2/a.mp4" must stay missing
    obs_rel = {
        cfg.TYPE: cfg.MEDIA,
        cfg.FILE: {"1": ["cam1/a.mp4"], "2": [old]},
        cfg.MEDIA_INFO: {cfg.FPS: {old: 60, "cam1/a.mp4": 25}},
    }
    res_rel = project_functions.relink_missing_media({cfg.OBSERVATIONS: {"x": obs_rel}}, proj, [tmp_path])
    assert res_rel["relinked"] == []
    assert len(res_rel["still_missing"]) == 1
    assert obs_rel[cfg.FILE]["2"] == [old]
    assert obs_rel[cfg.MEDIA_INFO][cfg.FPS] == {old: 60, "cam1/a.mp4": 25}

    # F4b: destination key already exists in MEDIA_INFO outside FILE -> must not overwrite destination metadata
    obs_meta = {
        cfg.TYPE: cfg.MEDIA,
        cfg.FILE: {"1": [], "2": [old]},
        cfg.MEDIA_INFO: {cfg.FPS: {old: 60, str(cam1): 25}},
    }
    res_meta = project_functions.relink_missing_media({cfg.OBSERVATIONS: {"x": obs_meta}}, proj, [tmp_path])
    assert res_meta["relinked"] == []
    assert len(res_meta["still_missing"]) == 1
    assert obs_meta[cfg.FILE]["2"] == [old]
    assert obs_meta[cfg.MEDIA_INFO][cfg.FPS] == {old: 60, str(cam1): 25}
