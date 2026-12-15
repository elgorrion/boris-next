# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Headless PySide6 tests for UI Wave 2: Coding Palette, Subjects, ActiveStatesBar, Inspector, Guard & Timeline."""

from __future__ import annotations

import copy
from decimal import Decimal as dec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QKeyEvent, QMouseEvent, QPainter
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QStyleOptionViewItem, QVBoxLayout

from boris import (
    audio_stream,
    core,
    dialog,
    observation_operations,
    player_dock_widget,
    project_functions,
    select_modifiers,
    workspace_ux,
)
from boris import config as cfg
from boris.event_store import EventStore
from boris.timeline_widget import TimelineWidget


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _StubPlayer:
    def __init__(self, duration: float = 120.0, fps: float = 25.0) -> None:
        self.playlist: list[dict[str, str]] = []
        self.playlist_pos: int | None = 0
        self.time_pos: float | None = 0.0
        self.duration: float = duration
        self.fps: float = fps
        self.pause: bool = True
        self.speed: float = 1.0
        self.volume: int = 50
        self.mute: bool = False
        self.video_zoom: float = 0.0
        self.video_pan_x: float = 0.0
        self.video_pan_y: float = 0.0
        self.video_rotate: int = 0
        self.sub_visibility: bool = True
        self.keep_open: bool = True
        self.keep_open_pause: bool = False
        self.image_display_duration: float = 1.0
        self.eof_reached: bool = False
        self.core_idle: bool = False
        self.estimated_frame_number: int = 0
        self.hwdec: str = "no"
        self.audio_bitrate: int = 0
        self.video_format: str = "h264"
        self.seeks: list[float] = []

    @property
    def playlist_count(self) -> int:
        return len(self.playlist)

    def playlist_append(self, path: str) -> None:
        self.playlist.append({"filename": path})

    def wait_until_playing(self) -> None:
        return None

    def property_observer(self, _prop: str):
        return lambda fn: fn

    def on_key_press(self, _key: str):
        return lambda fn: fn

    def seek(self, pos: float, reference: str = "absolute", precision: str = "exact") -> None:
        self.time_pos = max(0.0, float(pos))
        self.estimated_frame_number = round(self.time_pos * self.fps)
        self.seeks.append(self.time_pos)

    def frame_step(self) -> None:
        self.seek((self.time_pos or 0.0) + 1.0 / max(1.0, self.fps))

    def frame_back_step(self) -> None:
        self.seek(max(0.0, (self.time_pos or 0.0) - 1.0 / max(1.0, self.fps)))

    def stop(self) -> None:
        self.pause = True

    def terminate(self) -> None:
        self.pause = True


class _StubPlayerDock(player_dock_widget.DW_player):
    def __init__(self, n_player: int, parent=None) -> None:
        super().__init__(n_player, parent)
        self.player.terminate()
        self.player = _StubPlayer()

    def wait_for_video_output(self) -> bool:
        return True

    def release(self) -> None:
        return None


def _teardown(qapp, win: core.MainWindow) -> None:
    for timer_name in ("automaticBackupTimer", "live_timer", "plot_timer"):
        if (t := getattr(win, timer_name, None)) is not None:
            t.stop()
    if (stage := getattr(win, "studio_stage", None)) is not None:
        stage._save_age_timer.stop()
        stage.cancel_audio_loader()
        stage.release_players()
    if (cb := getattr(win, "_disconnect_theme_cb", None)) is not None:
        cb()
        win._disconnect_theme_cb = None
    win.detach_event_store()
    if getattr(win, "persistence", None) is not None:
        win.persistence.shutdown()
    win.hide()
    win.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _make_window(qapp, tmp_path: Path, monkeypatch) -> core.MainWindow:
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(player_dock_widget, "DW_player", _StubPlayerDock)
    win = core.MainWindow("")
    win.resize(1920, 1080)
    return win


def _dense_24_project(media_path: str, *, subjects: dict | None = None, has_audio: bool = True) -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj["project_format_version"] = cfg.project_format_version
    pj[cfg.PROJECT_NAME] = "Dense Coding Study"
    names = [
        ("ApproachTowardOwner", "State event", "Social", "a", "#2563eb", "Approaches owner directly within 1 m.", "RetreatFromOwner"),
        ("ApproachTowardStranger", "State event", "Social", "b", "#7c3aed", "Approaches unfamiliar person within 1 m.", "RetreatFromOwner"),
        ("ApproachTowardToy", "State event", "Play", "c", "#059669", "Moves toward toy object.", ""),
        ("RetreatFromOwner", "State event", "Social", "d", "#dc2626", "Moves away from owner.", "ApproachTowardOwner"),
    ]
    for i in range(4, 24):
        names.append((f"BehaviorLongCode_{i:02d}", "Point event" if i % 2 else "State event", "Locomotion" if i % 2 else "Play", chr(97 + (i % 26)) if i < 26 else "", "#d97706", f"Operational definition for behavior #{i}.", ""))
    pj[cfg.ETHOGRAM] = {
        str(i): {
            cfg.TYPE: btype,
            cfg.BEHAVIOR_KEY: key,
            cfg.BEHAVIOR_CODE: code,
            cfg.DESCRIPTION: desc,
            cfg.COLOR: col,
            cfg.BEHAVIOR_CATEGORY: cat,
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: excl,
            cfg.CODING_MAP: "",
        }
        for i, (code, btype, cat, key, col, desc, excl) in enumerate(names)
    }
    pj[cfg.ETHOGRAM]["0"][cfg.MODIFIERS] = {
        "0": {"name": "Target", "type": cfg.SINGLE_SELECTION, "values": ["Owner", "Stranger"], "ask at stop": False},
        "1": {"name": "Object", "type": cfg.SINGLE_SELECTION, "values": ["Toy", "Bowl"], "ask at stop": False},
    }
    pj[cfg.ETHOGRAM]["3"][cfg.MODIFIERS] = {
        "0": {"name": "Outcome", "type": cfg.SINGLE_SELECTION, "values": ["Calm", "Aroused"], "ask at stop": True},
    }
    pj[cfg.SUBJECTS] = {} if subjects is None else subjects
    pj[cfg.OBSERVATIONS]["obs1"] = {
        cfg.FILE: {str(i): ([media_path] if i == 1 else []) for i in range(1, 9)},
        cfg.TYPE: cfg.MEDIA,
        "date": "2026-01-01T10:00:00",
        cfg.DESCRIPTION: "",
        cfg.TIME_OFFSET: dec("0.000"),
        cfg.EVENTS: [],
        cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
        cfg.INDEPENDENT_VARIABLES: {},
        cfg.MEDIA_INFO: {
            cfg.LENGTH: {media_path: 120.0},
            cfg.FPS: {media_path: 25.0},
            cfg.HAS_VIDEO: {media_path: True},
            cfg.HAS_AUDIO: {media_path: has_audio},
            cfg.MEDIA_INFO_OFFSET: {"1": 0.0},
            cfg.PLAYER_PLOT_DISPLAY: {media_path: cfg.NOTHING},
        },
    }
    return pj


def _mouse_event(ev_type: QEvent.Type, x: float, y: float, btn: Qt.MouseButton, held: Qt.MouseButton | None = None) -> QMouseEvent:
    pos = QPointF(x, y)
    return QMouseEvent(ev_type, pos, pos, btn, btn if held is None else held, Qt.KeyboardModifier.NoModifier)


def test_dense_ethogram_palette_subjects_and_alert_no_focal(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        # 1) <= 1 subject: subject pill bar AND dwSubjects auto-hide
        pj_one = _dense_24_project(str(media), subjects={"0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "Alice", cfg.DESCRIPTION: ""}})
        win.load_project(str(tmp_path / "dense1.boris"), False, pj_one)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""
        win.show()
        win.resizeDocks([win.dwEthogram, win.dwEvents], [360, 390], Qt.Orientation.Horizontal)
        qapp.processEvents()

        ci = win.coding_inspector
        assert not ci.subject_bar.isVisible()
        assert not win.dwSubjects.isVisible()
        # Preserving apply_workspace_preset explicitly showing dwSubjects
        workspace_ux.apply_workspace_preset(win, "coding")
        assert win.dwSubjects.isVisible()

        # 2) Dense 24-behavior palette: full Code column >= 240 px, raw item text preserved, delegate formats [k] & St/Pt
        assert win.twEthogram.rowCount() == 24
        assert win.twEthogram.columnWidth(1) >= 240
        assert win.twEthogram.item(0, 0).text() == "a"
        assert win.twEthogram.item(0, 1).text() == "ApproachTowardOwner"
        assert win.twEthogram.item(0, 2).text() == "State event"
        opt0, opt2 = QStyleOptionViewItem(), QStyleOptionViewItem()
        win.twEthogram.itemDelegate().initStyleOption(opt0, win.twEthogram.model().index(0, 0))
        win.twEthogram.itemDelegate().initStyleOption(opt2, win.twEthogram.model().index(0, 2))
        assert opt0.text == "[a]"
        assert opt2.text == "St"
        assert win.twEthogram.focusPolicy() == Qt.FocusPolicy.NoFocus

        # Search filter & category filter
        assert ci.ethogram_category.isVisible()
        ci.ethogram_search.setText("ApproachToward")
        visible_codes = [win.twEthogram.item(r, 1).text() for r in range(win.twEthogram.rowCount()) if not win.twEthogram.isRowHidden(r)]
        assert visible_codes == ["ApproachTowardOwner", "ApproachTowardStranger", "ApproachTowardToy"]
        ci.ethogram_category.setCurrentText("Play")
        visible_play = [win.twEthogram.item(r, 1).text() for r in range(win.twEthogram.rowCount()) if not win.twEthogram.isRowHidden(r)]
        assert visible_play == ["ApproachTowardToy"]
        QApplication.sendEvent(ci.ethogram_search, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
        assert ci.ethogram_search.text() == ""
        ci.ethogram_category.setCurrentIndex(0)

        # Single-click updates Operational Definition Card without stealing focus
        win.twEthogram.cellClicked.emit(0, 1)
        assert "ApproachTowardOwner" in ci.lb_opdef_title.text()
        assert "within 1 m" in ci.lb_opdef_desc.text()
        assert "RetreatFromOwner" in ci.lb_opdef_excludes.text()

        # Double-click honors alert_if_no_focal_subject
        win.currentSubject = ""
        win.config_param["alert_if_no_focal_subject"] = True
        asked = []
        monkeypatch.setattr(dialog, "MessageDialog", lambda _t, txt, _b: asked.append(txt) or cfg.NO)
        win.twEthogram.selectRow(2)
        win.twEthogram_doubleClicked()
        assert len(asked) == 1
        assert len(win.event_store.events) == 0
        win.config_param["alert_if_no_focal_subject"] = False

        # 3) >= 2 subjects: keyed pill bar visible with focal highlight, live open-state count badge, Code >= 240 px & video >= 40%
        observation_operations.close_observation(win, check_unpaired=False)
        pj_two = _dense_24_project(
            str(media),
            subjects={
                "0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "Alice", cfg.DESCRIPTION: ""},
                "1": {cfg.SUBJECT_KEY: "2", cfg.SUBJECT_NAME: "Bob", cfg.DESCRIPTION: ""},
            },
        )
        pj_two[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = [[dec("5.000"), "Alice", "ApproachTowardToy", "", "", 125]]
        win.load_project(str(tmp_path / "dense2.boris"), False, pj_two)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""
        win.resize(1920, 1080)
        win.dw_player[0].player.time_pos = 15.0
        win.mpv_timer_out(value=15.0, force=True)
        for _ in range(3):
            qapp.processEvents()

        assert ci.subject_bar.isVisible()
        assert win.studio_stage.active_states_bar.isVisible()
        assert win.studio_stage.media_timeline.isVisible()
        assert "Alice" in ci._subject_buttons and "Bob" in ci._subject_buttons
        assert "· 1" in ci._subject_buttons["Alice"].text()
        ci._subject_buttons["Alice"].click()
        assert win.currentSubject == "Alice"
        assert ci._subject_buttons["Alice"].isChecked()
        for dock_widths in (None, [360, 390]):
            if dock_widths is not None:
                win.resizeDocks([win.dwEthogram, win.dwEvents], dock_widths, Qt.Orientation.Horizontal)
                for _ in range(3):
                    qapp.processEvents()
            assert win.twEthogram.columnWidth(1) >= 240, f"Code col too narrow ({win.twEthogram.columnWidth(1)}) for docks={dock_widths}"
            dw0 = win.dw_player[0]
            ratio = (dw0.width() * dw0.height()) / (win.width() * win.height())
            assert ratio >= 0.40, f"Video area ratio {ratio:.4f} < 0.40 for docks={dock_widths}"
        # Active state highlighted in twEthogram with bold font, elapsed tooltip, AND visibly painted elapsed badge (raw text preserved)
        assert win.twEthogram.item(2, 1).text() == "ApproachTowardToy"
        assert win.twEthogram.item(2, 1).font().bold()
        assert "elapsed 00:10" in win.twEthogram.item(2, 1).toolTip()
        drawn_palette: list[str] = []
        orig_draw = QPainter.drawText

        def _spy_palette(self_p, *args, **kwargs):
            for a in args:
                if isinstance(a, str):
                    drawn_palette.append(a)
            return orig_draw(self_p, *args, **kwargs)

        monkeypatch.setattr(QPainter, "drawText", _spy_palette)
        win.twEthogram.viewport().render(QImage(max(1, win.twEthogram.viewport().width()), max(1, win.twEthogram.viewport().height()), QImage.Format.Format_ARGB32))
        assert any("00:10" in s for s in drawn_palette)
        assert win.twEthogram.item(2, 1).text() == "ApproachTowardToy"
    finally:
        _teardown(qapp, win)


def test_active_states_bar_end_ask_at_stop_and_cancel_undo(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _dense_24_project(str(media), subjects={"0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "Alice", cfg.DESCRIPTION: ""}})
        win.load_project(str(tmp_path / "states.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""
        win.show()
        qapp.processEvents()

        bar = win.studio_stage.active_states_bar
        assert not bar.isVisible()

        # Start an open state without modifiers (ApproachTowardToy) + one with ask_at_stop (RetreatFromOwner)
        win.update_subject("Alice")
        win.dw_player[0].player.time_pos = 10.0
        store = win.get_event_store("obs1")
        store.insert([dec("10.000"), "Alice", "ApproachTowardToy", "", "", 250], keep_sorted=True)
        win.dw_player[0].player.time_pos = 22.0
        win.mpv_timer_out(value=22.0, force=True)
        qapp.processEvents()

        assert bar.isVisible()
        assert any("ApproachTowardToy" in lb.text() and "00:10" in lb.text() and "00:12" in lb.text() for lb in bar._chip_labels)

        # Cancel (×) deletes unpaired open start undoably
        cancel_btn = bar.findChild(type(win.coding_inspector.btn_edit_ethogram), "btn_active_state_cancel")
        assert cancel_btn is not None
        cancel_btn.click()
        assert len(store.events) == 0
        assert not bar.isVisible()
        win.undo_stack.undo()
        win.mpv_timer_out(value=22.0, force=True)
        assert len(store.events) == 1
        assert bar.isVisible()

        # Direct End on an ask-at-stop behavior triggers ModifiersList with parent=win and logs STOP
        store.replace_all([[dec("10.000"), "Alice", "RetreatFromOwner", "", "", 250]])
        win.load_tw_events("obs1")
        win.dw_player[0].player.time_pos = 25.0
        win.mpv_timer_out(value=25.0, force=True)
        qapp.processEvents()

        seen_parents = []
        orig_show = select_modifiers.ModifiersList.show_non_modal

        def _drive_popover(pop_self, callback=None):
            seen_parents.append(pop_self.parentWidget())
            orig_show(pop_self, callback)
            QTimer.singleShot(0, lambda: (QApplication.sendEvent(pop_self.filter_edit, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_1, Qt.KeyboardModifier.NoModifier, "1")), QApplication.sendEvent(pop_self.filter_edit, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))))

        monkeypatch.setattr(select_modifiers.ModifiersList, "show_non_modal", _drive_popover)
        end_btn = bar.findChild(type(win.coding_inspector.btn_edit_ethogram), "btn_active_state_end")
        assert end_btn is not None
        end_btn.click()
        qapp.processEvents()

        assert seen_parents == [win]
        assert len(store.events) == 2
        assert store.events[0][3] == "Calm" and store.events[1][3] == "Calm"
        assert not bar.isVisible()
    finally:
        _teardown(qapp, win)


def test_active_states_bar_protects_paired_bouts_during_playback(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _dense_24_project(str(media), subjects={})
        pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = [
            [dec("10.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 250],
            [dec("20.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 500],
            [dec("30.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 750],
            [dec("40.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 1000],
        ]
        win.load_project(str(tmp_path / "paired.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""
        win.show()
        win.dw_player[0].player.time_pos = 15.0
        win.mpv_timer_out(value=15.0, force=True)
        qapp.processEvents()

        ci, bar, store = win.coding_inspector, win.studio_stage.active_states_bar, win.event_store
        assert bar.isVisible()
        assert any("ApproachTowardOwner" in lb.text() and "00:10" in lb.text() and "00:05" in lb.text() for lb in bar._chip_labels)
        # Paired historical bout must NOT expose Cancel (×) or End, and handlers must refuse
        assert bar.findChild(type(ci.btn_edit_ethogram), "btn_active_state_cancel") is None
        assert bar.findChild(type(ci.btn_edit_ethogram), "btn_active_state_end") is None
        assert ci._cancel_open_state(0) is False
        assert ci._end_open_state("", "ApproachTowardOwner", "Owner|Toy") is False
        assert [r[0] for r in store.events] == [dec("10.000"), dec("20.000"), dec("30.000"), dec("40.000")]
        assert project_functions.check_state_events_obs("obs1", win.pj[cfg.ETHOGRAM], win.pj[cfg.OBSERVATIONS]["obs1"])[0] is True

        # A genuinely unpaired start CAN still be canceled cleanly with Undo
        store.insert([dec("50.000"), "", "ApproachTowardToy", "", "", 1250], keep_sorted=True)
        win.dw_player[0].player.time_pos = 55.0
        win.mpv_timer_out(value=55.0, force=True)
        qapp.processEvents()
        cancel_btn = bar.findChild(type(ci.btn_edit_ethogram), "btn_active_state_cancel")
        assert cancel_btn is not None
        cancel_btn.click()
        assert [r[0] for r in store.events] == [dec("10.000"), dec("20.000"), dec("30.000"), dec("40.000")]
        win.undo_stack.undo()
        assert [r[0] for r in store.events] == [dec("10.000"), dec("20.000"), dec("30.000"), dec("40.000"), dec("50.000")]
    finally:
        _teardown(qapp, win)


def test_modifier_popover_restores_focus_to_parent(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        win.show()
        qapp.processEvents()
        focus_calls = []
        orig_activate, orig_focus = win.activateWindow, win.setFocus
        monkeypatch.setattr(win, "activateWindow", lambda: (focus_calls.append("activate"), orig_activate()))
        monkeypatch.setattr(win, "setFocus", lambda: (focus_calls.append("focus"), orig_focus()))

        mods = {"0": {"name": "Speed", "type": cfg.SINGLE_SELECTION, "values": ["Fast", "Slow"]}}
        pop = select_modifiers.ModifiersList("RUN", copy.deepcopy(mods), "", parent=win)
        pop.show_non_modal()
        assert pop._prev_window is not None and pop._prev_window() is win
        pop.accept()
        assert "activate" in focus_calls and "focus" in focus_calls
        pop.deleteLater()
    finally:
        _teardown(qapp, win)


def test_modifier_popover_restores_focus_to_active_child_dialog(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    child_dlg = QDialog(win)
    try:
        lay = QVBoxLayout(child_dlg)
        child_edit = QLineEdit(child_dlg)
        lay.addWidget(child_edit)
        win.show()
        child_dlg.show()
        child_dlg.activateWindow()
        child_edit.setFocus()
        qapp.processEvents()

        monkeypatch.setattr(QApplication, "activeWindow", classmethod(lambda _cls: child_dlg))
        monkeypatch.setattr(QApplication, "focusWidget", classmethod(lambda _cls: child_edit))
        events: list[str] = []
        orig_win_act, orig_dlg_act, orig_edit_focus = win.activateWindow, child_dlg.activateWindow, child_edit.setFocus
        monkeypatch.setattr(win, "activateWindow", lambda: (events.append("win_activate"), orig_win_act()))
        monkeypatch.setattr(child_dlg, "activateWindow", lambda: (events.append("dlg_activate"), orig_dlg_act()))
        monkeypatch.setattr(child_edit, "setFocus", lambda: (events.append("edit_focus"), orig_edit_focus()))

        mods = {"0": {"name": "Speed", "type": cfg.SINGLE_SELECTION, "values": ["Fast", "Slow"]}}
        pop = select_modifiers.ModifiersList("RUN", copy.deepcopy(mods), "", parent=win)
        pop.show_non_modal()
        assert pop.parentWidget() is win
        assert pop._prev_window is not None and pop._prev_window() is child_dlg
        pop.reject()
        assert "dlg_activate" in events and "edit_focus" in events
        assert "win_activate" not in events
        pop.deleteLater()
    finally:
        child_dlg.hide()
        child_dlg.deleteLater()
        _teardown(qapp, win)


def test_events_header_columns_single_click_seek_and_inspector_actions(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _dense_24_project(str(media), subjects={})
        pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = [
            [dec("10.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 250],
            [dec("20.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 500],
            [dec("30.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 750],
            [dec("40.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 1000],
            [dec("50.000"), "", "ApproachTowardToy", "", "", 1250],  # unpaired
        ]
        win.load_project(str(tmp_path / "insp.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""
        win.resize(1920, 1080)
        win.show()
        win.resizeDocks([win.dwEthogram, win.dwEvents], [360, 380], Qt.Orientation.Horizontal)
        qapp.processEvents()

        ci = win.coding_inspector
        proxy = win.tv_events.model()
        assert ci.lb_events_count.text() == "Events (5)"
        assert ci.btn_events_unpaired.isVisible() and "1" in ci.btn_events_unpaired.text()
        assert not win.inline_event_filter.isVisible()
        # Paired state START row Time cell formats "start – end" without eliding the end time at 380 px
        time_cell_text = str(proxy.data(proxy.index(0, 0), Qt.ItemDataRole.DisplayRole))
        assert "–" in time_cell_text and "10.000" in time_cell_text and "20.000" in time_cell_text
        from PySide6.QtGui import QFontMetrics
        from PySide6.QtWidgets import QStyle, QStyleOptionViewItem

        def _rendered_elided(col: int) -> str:
            idx = proxy.index(0, col)
            txt = str(proxy.data(idx, Qt.ItemDataRole.DisplayRole))
            opt = QStyleOptionViewItem()
            win.tv_events.initViewItemOption(opt)
            opt.rect = win.tv_events.visualRect(idx)
            opt.text = txt
            if proxy.data(idx, Qt.ItemDataRole.DecorationRole) is not None:
                opt.features |= QStyleOptionViewItem.ViewItemFeature.HasDecoration
                opt.decorationSize = win.tv_events.iconSize()
            if (f := proxy.data(idx, Qt.ItemDataRole.FontRole)) is not None:
                opt.font, opt.fontMetrics = f, QFontMetrics(f)
            tr = win.tv_events.style().subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, win.tv_events)
            vp_w = win.tv_events.viewport().width()
            vis_w = max(0, min(tr.right(), vp_w - 1) - tr.left() + 1)
            return opt.fontMetrics.elidedText(txt, Qt.TextElideMode.ElideRight, min(tr.width(), vis_w))

        assert _rendered_elided(0) == time_cell_text

        # Filter (/) toggle button opens & closes inline_event_filter
        ci.btn_events_filter.click()
        assert win.inline_event_filter.isVisible()
        ci.btn_events_filter.click()
        assert not win.inline_event_filter.isVisible()

        # Subject column auto-hidden (0 subjects); Time, Behavior & Modifier all fit un-elided inside 380 px viewport
        fields = cfg.TW_EVENTS_FIELDS[cfg.MEDIA]
        subj_col, code_col, mod_col = fields.index(cfg.SUBJECT), fields.index(cfg.BEHAVIOR_CODE), fields.index(cfg.MODIFIER)
        assert win.tv_events.isColumnHidden(subj_col)
        assert not win.tv_events.isColumnHidden(code_col)
        code_x = win.tv_events.columnViewportPosition(code_col)
        assert 0 <= code_x < win.tv_events.viewport().width()
        assert _rendered_elided(code_col) == "ApproachTowardOwner"
        assert _rendered_elided(mod_col) == "Owner · Toy"
        deco = proxy.data(proxy.index(0, code_col), Qt.ItemDataRole.DecorationRole)
        assert isinstance(deco, QColor) and deco.isValid()
        assert proxy.data(proxy.index(0, mod_col), Qt.ItemDataRole.DisplayRole) == "Owner · Toy"
        assert win.event_store.events[0][3] == "Owner|Toy"

        # Column visibility preferences survive reload: enabling Comment alone keeps Frame/Type hidden, Show all stays visible
        from PySide6.QtCore import QSettings

        from boris import column_visibility

        col_ini = tmp_path / ".boris_cols_pref"
        monkeypatch.setattr(column_visibility, "_settings", lambda: QSettings(str(col_ini), QSettings.Format.IniFormat))
        column_visibility.set_column_visible(win.tv_events, column_visibility.EVENTS, "Comment", True)
        win.load_tw_events("obs1")
        assert not win.tv_events.isColumnHidden(fields.index(cfg.COMMENT))
        assert win.tv_events.isColumnHidden(fields.index(cfg.FRAME_INDEX))
        assert win.tv_events.isColumnHidden(fields.index("type"))
        column_visibility.show_all_columns(win.tv_events, column_visibility.EVENTS)
        win.load_tw_events("obs1")
        assert all(not win.tv_events.isColumnHidden(i) for i in range(len(fields)))
        # Restore clean default for subsequent click-seek assertions below
        col_ini.unlink(missing_ok=True)
        win.load_tw_events("obs1")

        # Single-click seeks video & populates paired Start/End inspector; clicking left vs right half of Time seeks start vs end
        win.tv_events.selectRow(0)
        rect0 = win.tv_events.visualRect(proxy.index(0, 0))
        vp = win.tv_events.viewport()
        QApplication.sendEvent(vp, _mouse_event(QEvent.Type.MouseButtonPress, rect0.left() + 6, rect0.center().y(), Qt.MouseButton.LeftButton))
        QApplication.sendEvent(vp, _mouse_event(QEvent.Type.MouseButtonRelease, rect0.left() + 6, rect0.center().y(), Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
        qapp.processEvents()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(10.0, abs=0.05)
        QApplication.sendEvent(vp, _mouse_event(QEvent.Type.MouseButtonPress, rect0.right() - 6, rect0.center().y(), Qt.MouseButton.LeftButton))
        QApplication.sendEvent(vp, _mouse_event(QEvent.Type.MouseButtonRelease, rect0.right() - 6, rect0.center().y(), Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
        qapp.processEvents()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(20.0, abs=0.05)
        win.tv_events.clicked.emit(proxy.index(0, 0))
        qapp.processEvents()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(10.0, abs=0.05)
        assert ci.row_primary.isVisible() and ci.row_end.isVisible()
        assert ci.lb_primary_tc.text() == "00:10.000" and ci.lb_end_tc.text() == "00:20.000"

        # +1f live-seeking nudge (25 fps -> +0.040s), updates FRAME_INDEX, seeks video, undoable
        stack = win.undo_stack
        ci.btn_primary_p1f.click()
        assert win.event_store.events[0][0] == dec("10.040")
        assert win.event_store.events[0][5] == 251
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(10.040, abs=0.01)
        stack.undo()
        assert win.event_store.events[0][0] == dec("10.000")

        # Validation banner (non-modal) when attempting Start >= End OR crossing another bout of the same key
        win.dw_player[0].player.time_pos = 25.0
        assert ci.set_event_to_playhead(0) is False
        assert ci.lb_inspector_error.isVisible() and "before End" in ci.lb_inspector_error.text()
        win.dw_player[0].player.time_pos = 35.0
        assert ci.set_event_to_playhead(1) is False
        assert ci.lb_inspector_error.isVisible() and "cross" in ci.lb_inspector_error.text().lower()
        assert [r[0] for r in win.event_store.events] == [dec("10.000"), dec("20.000"), dec("30.000"), dec("40.000"), dec("50.000")]
        win.dw_player[0].player.time_pos = 15.0
        assert ci.set_event_to_playhead(2) is False
        assert ci.lb_inspector_error.isVisible() and "cross" in ci.lb_inspector_error.text().lower()
        assert [r[0] for r in win.event_store.events] == [dec("10.000"), dec("20.000"), dec("30.000"), dec("40.000"), dec("50.000")]

        # Set End boundary to current playhead (18.0s), undoable
        win.tv_events.selectRow(0)
        win.dw_player[0].player.time_pos = 18.0
        ci.btn_end_set.click()
        assert win.event_store.events[1][0] == dec("18.000")
        stack.undo()
        assert win.event_store.events[1][0] == dec("20.000")

        # Split bout [10, 20] at 15.0s -> 2 bouts in 1 undoable macro
        win.tv_events.selectRow(0)
        win.dw_player[0].player.time_pos = 15.0
        assert ci.split_selected_bout() is True
        assert len(win.event_store.events) == 7
        assert [r[0] for r in win.event_store.events[:4]] == [dec("10.000"), dec("15.000"), dec("15.001"), dec("20.000")]
        stack.undo()
        assert len(win.event_store.events) == 5

        # Merge bout [10, 20] with next bout [30, 40] -> single [10, 40] bout in 1 undoable macro
        win.tv_events.selectRow(0)
        assert ci.btn_merge.isEnabled()
        assert ci.merge_with_next_bout() is True
        assert len(win.event_store.events) == 3
        assert [r[0] for r in win.event_store.events[:2]] == [dec("10.000"), dec("40.000")]
        stack.undo()
        assert len(win.event_store.events) == 5

        # Merge MUST disable & refuse if the next matching event is an unpaired start (40 s removed)
        win.event_store.delete_indices([3])
        win.load_tw_events("obs1")
        win.tv_events.selectRow(0)
        ci.refresh_inspector()
        assert not ci.btn_merge.isEnabled()
        assert ci.merge_with_next_bout() is False
        assert [r[0] for r in win.event_store.events] == [dec("10.000"), dec("20.000"), dec("30.000"), dec("50.000")]
        # Restore 40 s for unpaired-delete check
        win.event_store.insert([dec("40.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 1000], keep_sorted=True)
        win.load_tw_events("obs1")

        # Unpaired jump pill jumps to unpaired event row 4, Delete removes it undoably
        ci.btn_events_unpaired.click()
        assert win.selected_event_indices() == [4]
        ci.btn_delete.click()
        assert len(win.event_store.events) == 4
        assert not ci.btn_events_unpaired.isVisible()
        stack.undo()
        assert len(win.event_store.events) == 5
    finally:
        _teardown(qapp, win)


@pytest.mark.parametrize("button_attr, expect_close, expected_events, expected_stop_time", [
    ("btn_cancel", False, 1, None),
    ("btn_leave_open", True, 1, None),
    ("btn_stop_last", True, 2, dec("12.001")),
    ("btn_stop_end", True, 2, dec("120.000")),
])
def test_single_dialog_close_observation_open_states_guard(qapp, tmp_path, monkeypatch, button_attr, expect_close, expected_events, expected_stop_time):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _dense_24_project(str(media))
        pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = [[dec("12.000"), "", "ApproachTowardToy", "", "", 300]]
        win.load_project(str(tmp_path / "guard.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""

        # Forbid Ask_time modal (must be single dialog!)
        monkeypatch.setattr(dialog, "Ask_time", lambda *_a, **_kw: pytest.fail("Ask_time modal must not open"))
        orig_exec = QDialog.exec

        def _auto_click(dlg_self):
            QTimer.singleShot(0, getattr(dlg_self, button_attr).click)
            return orig_exec(dlg_self)

        monkeypatch.setattr(observation_operations.OpenStatesCloseDialog, "exec", _auto_click)
        res = observation_operations.check_unpaired_before_close_observation(win)
        assert res is expect_close
        events = win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS]
        assert len(events) == expected_events
        if expected_stop_time is not None:
            assert events[-1][0] == expected_stop_time
    finally:
        _teardown(qapp, win)


def test_close_observation_stop_at_end_keeps_multiple_unpaired_within_media_duration(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _dense_24_project(str(media))
        pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = [
            [dec("50.000"), "", "ApproachTowardToy", "", "", 1250],
            [dec("60.000"), "", "ApproachTowardOwner", "Owner|Toy", "", 1500],
        ]
        win.load_project(str(tmp_path / "guard_multi.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""

        orig_exec = QDialog.exec
        monkeypatch.setattr(
            observation_operations.OpenStatesCloseDialog,
            "exec",
            lambda dlg_self: (QTimer.singleShot(0, dlg_self.btn_stop_end.click), orig_exec(dlg_self))[1],
        )
        assert observation_operations.check_unpaired_before_close_observation(win) is True
        obs = win.pj[cfg.OBSERVATIONS]["obs1"]
        events = obs[cfg.EVENTS]
        assert len(events) == 4
        assert project_functions.check_state_events_obs("obs1", win.pj[cfg.ETHOGRAM], obs)[0] is True
        inserted_stops = [e[0] for e in events if e[0] > dec("60.000")]
        assert len(inserted_stops) == 2
        assert all(dec("60.000") < ts <= dec("120.000") for ts in inserted_stops)

        # Starts at or beyond media duration (120 s / 121 s on 120 s media) cannot be closed at end of media
        seen_can_end: list[bool] = []

        def _capture_and_force_end(dlg_self):
            seen_can_end.append(dlg_self.btn_stop_end.isVisible())
            dlg_self.choice = "end"
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(observation_operations.OpenStatesCloseDialog, "exec", _capture_and_force_end)
        for bad_start in (dec("120.000"), dec("121.000")):
            win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = [
                [bad_start, "", "RetreatFromOwner", "", "", 3000],
            ]
            seen_can_end.clear()
            assert observation_operations.check_unpaired_before_close_observation(win) is False
            assert seen_can_end == [False]
            assert len(win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS]) == 1
            assert win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS][0][0] == bad_start
    finally:
        _teardown(qapp, win)


def test_embedded_media_timeline_labels_zoom_audio_pyramid_and_live_scrub(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _dense_24_project(str(media), has_audio=False)
        pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = [
            [dec("10.000"), "", "ApproachTowardToy", "", "", 250],
            [dec("20.000"), "", "ApproachTowardToy", "", "", 500],
            [dec("12.000"), "Alice", "ApproachTowardOwner", "Owner|Toy", "", 300],
            [dec("18.000"), "Alice", "ApproachTowardOwner", "Owner|Toy", "", 450],
        ]
        win.load_project(str(tmp_path / "tl.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""
        win.show()
        qapp.processEvents()

        stage = win.studio_stage
        tl = stage.media_timeline
        assert tl.isVisible()
        assert stage.btn_timeline.isChecked()

        # Collapsible via Timeline toggle button
        stage.btn_timeline.click()
        assert not tl.isVisible()
        stage.btn_timeline.click()
        assert tl.isVisible()

        # Zoom presets Full | ±15s | ±5s
        tl.plot_events(30.0, True)
        tl.btn_zoom_5s.click()
        assert tl.view_start == pytest.approx(25.0) and tl.view_end == pytest.approx(35.0)
        tl.btn_zoom_15s.click()
        assert tl.view_start == pytest.approx(15.0) and tl.view_end == pytest.approx(45.0)
        tl.btn_zoom_full.click()
        assert tl.view_start == pytest.approx(0.0) and tl.view_end == pytest.approx(120.0)

        # No-audio media gives non-blocking tooltip & status message (R13)
        tl.btn_audio.click()
        assert not tl.btn_audio.isChecked()
        assert "no audio" in tl.btn_audio.toolTip().lower()

        # Direct pyramid rendering via slice_window aligned to [view_start, view_end]
        mins = np.full(200, -16000, dtype=np.int16)
        maxs = np.full(200, 16000, dtype=np.int16)
        pyr = audio_stream.AudioPeakPyramid(sample_rate=1000, bin_sizes=(500,), levels=((mins, maxs),), total_samples=100_000, media_path=str(media), complete=True)
        slice_spy = Mock(wraps=pyr.slice_window)
        pyr_wrap = SimpleNamespace(duration_s=pyr.duration_s, slice_window=slice_spy)
        tl.set_audio_pyramid(pyr_wrap, str(media), start_time_s=0.0)
        tl.set_view_range(10.0, 20.0)
        img = QImage(800, 220, QImage.Format.Format_ARGB32)
        tl.render(img)
        assert slice_spy.call_count >= 1
        assert slice_spy.call_args.args[:2] == pytest.approx((10.0, 20.0))

        # Live scrubbing during event edge drag in mouseMoveEvent
        seeks = []
        store = win.get_event_store("obs1")
        tl.set_event_store(store, time_offset=dec("0.000"), seek_cb=seeks.append, commit_edit_cb=lambda i, t: None)
        tl.resize(800, 220)
        tl.set_view_range(0.0, 40.0)
        _, _, tw, ty0, th, _ = tl._geometry_metrics()
        tl._ensure_visible_data(tw)
        lane_idx = tl._cached_lanes.index(("", "ApproachTowardToy", ""))
        lane_y = ty0 + (lane_idx + 0.5) * (th / len(tl._cached_lanes))
        tl.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, tl.time_to_x(20.0), lane_y, Qt.MouseButton.LeftButton))
        tl.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, tl.time_to_x(24.0), lane_y, Qt.MouseButton.LeftButton))
        tl.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, tl.time_to_x(24.0), lane_y, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
        assert len(seeks) >= 1 and abs(seeks[-1] - dec("24.000")) <= dec("0.500")

        # Clean AudioPeakLoader.cancel() on observation close
        fake_loader = SimpleNamespace(cancel=Mock())
        stage._audio_loader = fake_loader
        observation_operations.close_observation(win, check_unpaired=False)
        assert fake_loader.cancel.call_count >= 1
    finally:
        _teardown(qapp, win)


def test_studio_stage_clears_previous_waveform_immediately_on_clip_switch(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        clip1, clip2 = tmp_path / "clip1.mp4", tmp_path / "clip2.mp4"
        clip1.write_bytes(b"mp4-1")
        clip2.write_bytes(b"mp4-2")
        pj = _dense_24_project(str(clip1), has_audio=True)
        pj[cfg.OBSERVATIONS]["obs1"][cfg.MEDIA_INFO][cfg.HAS_AUDIO][str(clip2)] = True
        win.load_project(str(tmp_path / "switch.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""

        stage = win.studio_stage
        tl = stage.media_timeline
        mins = np.full(100, -12000, dtype=np.int16)
        maxs = np.full(100, 12000, dtype=np.int16)
        pyr1 = audio_stream.AudioPeakPyramid(sample_rate=1000, bin_sizes=(500,), levels=((mins, maxs),), total_samples=50_000, media_path=str(clip1), complete=True)
        tl.set_audio_pyramid(pyr1, str(clip1), start_time_s=0.0)
        stage._audio_enabled = True
        stage._audio_loaded_path = str(clip1)
        delayed_loader = SimpleNamespace(start=Mock(), cancel=Mock())
        stage._audio_loader = delayed_loader

        monkeypatch.setattr(win, "current_media_path", lambda _idx=0: (0, str(clip2)))
        stage.sync_media_audio()

        assert tl._audio_pyramid is None
        assert tl._audio_media_path == ""
        assert delayed_loader.start.call_count == 1
        assert delayed_loader.start.call_args.args[0] == str(clip2)
    finally:
        _teardown(qapp, win)


def test_timeline_track_labels_omit_no_focal_prefix(qapp, monkeypatch):
    assert TimelineWidget._format_track_label("", "Groom", "self", False) == "Groom"
    assert TimelineWidget._format_track_label("Alice", "Rest", "calm", False) == "Alice · Rest"
    assert TimelineWidget._format_track_label("", "Groom", "self", True) == "Groom (self)"
    assert TimelineWidget._format_track_label("Alice", "Rest", "calm", True) == "Alice · Rest (calm)"

    store = EventStore([
        [dec("5.000"), "", "Groom", "self", ""],
        [dec("10.000"), "Alice", "Rest", "calm", ""],
    ], cfg.MEDIA)
    w = TimelineWidget()
    w.resize(800, 180)
    w.set_event_store(store)
    w.set_view_range(0.0, 20.0)

    drawn: list[str] = []
    orig_draw = QPainter.drawText

    def _spy_draw(self, *args, **kwargs):
        for a in args:
            if isinstance(a, str):
                drawn.append(a)
        return orig_draw(self, *args, **kwargs)

    monkeypatch.setattr(QPainter, "drawText", _spy_draw)
    w.render(QImage(800, 180, QImage.Format.Format_ARGB32))
    assert any("Groom" in s for s in drawn)
    assert any("Alice · Rest" in s for s in drawn)
    assert not any("No focal" in s for s in drawn)

    drawn.clear()
    w.change_mode()
    w.render(QImage(800, 180, QImage.Format.Format_ARGB32))
    assert any("Groom (self)" in s for s in drawn)
    assert any("Alice · Rest (calm)" in s for s in drawn)
    assert not any("No focal" in s for s in drawn)
    w.close()
