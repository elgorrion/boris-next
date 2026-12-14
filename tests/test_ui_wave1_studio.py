# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Headless PySide6 tests for UI Wave 1: StudioStage, Blind Mode, Save Pill, and P0 fixes."""

from __future__ import annotations

import copy
from decimal import Decimal as dec
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from boris import config as cfg
from boris import (
    core,
    dialog,
    event_operations,
    observation_operations,
    observations_list,
    player_dock_widget,
    studio_stage,
    theme,
    write_event,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _teardown(qapp, win: core.MainWindow) -> None:
    if getattr(win, "automaticBackupTimer", None) is not None:
        win.automaticBackupTimer.stop()
    if getattr(win, "live_timer", None) is not None:
        win.live_timer.stop()
    if (stage := getattr(win, "studio_stage", None)) is not None:
        stage._save_age_timer.stop()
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
    win = core.MainWindow("")
    win.resize(1920, 1080)
    return win


def _sample_project(media_path: str = "", missing_media: str = "", img_dir: str = "") -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj["project_format_version"] = cfg.project_format_version
    pj[cfg.PROJECT_NAME] = "Study Alpha"
    pj[cfg.ETHOGRAM] = {
        "0": {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_KEY: "r",
            cfg.BEHAVIOR_CODE: "Rest",
            cfg.DESCRIPTION: "Resting posture",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
        "1": {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_KEY: "c",
            cfg.BEHAVIOR_CODE: "Call",
            cfg.DESCRIPTION: "Vocalization",
            cfg.BEHAVIOR_CATEGORY: "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
    }
    pj[cfg.SUBJECTS] = {"0": {cfg.SUBJECT_KEY: "a", cfg.SUBJECT_NAME: "Alice", cfg.DESCRIPTION: ""}}
    if media_path:
        pj[cfg.OBSERVATIONS]["obs_media"] = {
            cfg.FILE: {str(i): ([media_path] if i == 1 else []) for i in range(1, 9)},
            cfg.TYPE: cfg.MEDIA,
            "date": "2026-01-01T10:00:00",
            cfg.DESCRIPTION: "",
            cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: [],
            cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
            cfg.INDEPENDENT_VARIABLES: {"Treatment": "DrugA", "Cohort": "High"},
            cfg.MEDIA_INFO: {
                cfg.LENGTH: {media_path: 125.0},
                cfg.FPS: {media_path: 25.0},
                cfg.HAS_VIDEO: {media_path: True},
                cfg.HAS_AUDIO: {media_path: True},
                cfg.MEDIA_INFO_OFFSET: {"1": 0.0},
                cfg.PLAYER_PLOT_DISPLAY: {"": cfg.WAVEFORM_PLOT, "   ": cfg.SPECTROGRAM_PLOT, media_path: cfg.NOTHING},
            },
        }
    if missing_media:
        pj[cfg.OBSERVATIONS]["obs_missing"] = {
            cfg.FILE: {str(i): ([missing_media] if i == 1 else []) for i in range(1, 9)},
            cfg.TYPE: cfg.MEDIA,
            "date": "2026-01-02T10:00:00",
            cfg.DESCRIPTION: "",
            cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: [[dec("5.000"), "Alice", "Rest", "", "", 125]],
            cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
            cfg.INDEPENDENT_VARIABLES: {"Treatment": "Control"},
            cfg.MEDIA_INFO: {
                cfg.LENGTH: {missing_media: 60.0},
                cfg.FPS: {missing_media: 25.0},
                cfg.MEDIA_INFO_OFFSET: {"1": 0.0},
                cfg.PLAYER_PLOT_DISPLAY: {},
            },
        }
    pj[cfg.OBSERVATIONS]["obs_live"] = {
        cfg.FILE: {},
        cfg.TYPE: cfg.LIVE,
        "date": "2026-01-03T10:00:00",
        cfg.DESCRIPTION: "",
        cfg.TIME_OFFSET: dec("0.000"),
        cfg.SCAN_SAMPLING_TIME: 15,
        cfg.EVENTS: [],
        cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
        cfg.INDEPENDENT_VARIABLES: {"Treatment": "Placebo"},
    }
    if img_dir:
        pj[cfg.OBSERVATIONS]["obs_images"] = {
            cfg.FILE: {},
            cfg.TYPE: cfg.IMAGES,
            cfg.DIRECTORIES_LIST: [img_dir],
            cfg.USE_EXIF_DATE: False,
            "date": "2026-01-04T10:00:00",
            cfg.DESCRIPTION: "",
            cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: [[dec("1.000"), "Alice", "Call", "", "", 1, "img_01.png"]],
            cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
            cfg.INDEPENDENT_VARIABLES: {"Site": "North"},
        }
    return pj


class _StubPlayer:
    def __init__(self, duration: float = 125.0) -> None:
        self.playlist: list[dict[str, str]] = []
        self.playlist_pos: int | None = 0
        self.time_pos: float | None = 0.0
        self.duration: float = duration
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

    def seek(self, pos: float, mode: str = "absolute") -> None:
        self.time_pos = max(0.0, float(pos))
        self.estimated_frame_number = round(self.time_pos * 25)

    def frame_step(self) -> None:
        self.seek((self.time_pos or 0.0) + 0.04)

    def frame_back_step(self) -> None:
        self.seek(max(0.0, (self.time_pos or 0.0) - 0.04))

    def stop(self) -> None:
        self.pause = True

    def terminate(self) -> None:
        self.pause = True


class _StubPlayerDock(player_dock_widget.DW_player):
    def __init__(self, idx: int, parent=None) -> None:
        super().__init__(idx, parent)
        self.player.terminate()
        self.player = _StubPlayer()

    def wait_for_video_output(self) -> bool:
        return True

    def release(self) -> None:
        return None


def test_cold_launch_welcome_no_popup_and_empty_plot_display_guard(qapp, tmp_path, monkeypatch):
    popups: list[str] = []
    monkeypatch.setattr(dialog, "MessageDialog", lambda *a, **k: (popups.append("msg"), cfg.NO)[1])
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: popups.append(str(a)))
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(player_dock_widget, "DW_player", _StubPlayerDock)

    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        assert win.no_first_launch_dialog is True
        assert popups == []
        assert win.studio_stage.currentIndex() == studio_stage.PAGE_WELCOME
        assert not win.w_logo.isVisible()

        media_file = tmp_path / "clip.mp4"
        media_file.write_bytes(b"mp4")
        pj = _sample_project(str(media_file))
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        assert popups == [], f"Unexpected warning popup on empty plot_display: {popups}"
        assert observation_operations.close_observation(win, check_unpaired=False) is True
    finally:
        _teardown(qapp, win)


def test_project_hub_queue_and_blind_mode_without_mutating_project(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media_file = tmp_path / "trial_01.mp4"
        media_file.write_bytes(b"mp4")
        img_dir = tmp_path / "imgs"
        img_dir.mkdir()
        pj = _sample_project(str(media_file), missing_media=str(tmp_path / "gone.mp4"), img_dir=str(img_dir))
        pj_before = copy.deepcopy(pj)

        win.load_project(str(tmp_path / "study.boris"), False, pj)
        win.show()
        qapp.processEvents()
        stage = win.studio_stage
        assert stage.currentIndex() == studio_stage.PAGE_HUB
        assert stage.hub_table.rowCount() == 4
        assert stage.hub_relink_banner.isVisible()

        rows_by_id = {
            stage.hub_table.item(r, 0).data(Qt.ItemDataRole.UserRole): [stage.hub_table.item(r, c).text() for c in range(7)]
            for r in range(stage.hub_table.rowCount())
        }
        assert rows_by_id["obs_media"][1] == "Not started"
        assert rows_by_id["obs_media"][3] == "02:05"
        assert rows_by_id["obs_media"][5] == "Ready"
        assert "Treatment=DrugA" in rows_by_id["obs_media"][6]
        assert rows_by_id["obs_missing"][1] == "Unpaired"
        assert rows_by_id["obs_missing"][5] == "Missing"
        assert rows_by_id["obs_images"][1] == "Complete"
        assert rows_by_id["obs_images"][4] == "1"

        # Enable Blind Mode with deterministic seed
        stage.set_blind_mode(True, seed=42)
        assert win.blind_mode_enabled is True
        assert not stage.hub_relink_banner.isVisible()
        displayed_ids = [stage.hub_table.item(r, 0).text() for r in range(stage.hub_table.rowCount())]
        assert displayed_ids == ["Blind #01", "Blind #02", "Blind #03", "Blind #04"]
        for r in range(stage.hub_table.rowCount()):
            assert stage.hub_table.item(r, 5).text() == "Masked"
            assert stage.hub_table.item(r, 6).text() == "Masked"

        # Deterministic random picker chooses only uncoded observations
        picked_a = stage.pick_next_uncoded_random(seed=7)
        picked_b = stage.pick_next_uncoded_random(seed=7)
        assert picked_a == picked_b
        assert picked_a in {"obs_media", "obs_live"}

        # Window title & Events dock title masked while coding
        assert observation_operations.load_observation(win, "obs_live", cfg.OBS_START) == ""
        alias = stage.blind_label_for("obs_live")
        assert alias.startswith("Blind #")
        assert "obs_live" not in win.windowTitle()
        assert alias in win.windowTitle()
        assert "obs_live" not in win.dwEvents.windowTitle()
        assert alias in win.dwEvents.windowTitle()
        assert observation_operations.close_observation(win, check_unpaired=False) is True

        # Zero mutation to .boris project dictionary
        assert win.pj == pj_before
    finally:
        _teardown(qapp, win)


def test_media_studio_geometry_transport_focus_and_multicam(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(player_dock_widget, "DW_player", _StubPlayerDock)

    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media_file = tmp_path / "cam1.mp4"
        media_file.write_bytes(b"mp4")
        pj = _sample_project(str(media_file))
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        win.resize(1920, 1080)
        win.show()
        qapp.processEvents()

        stage = win.studio_stage
        assert stage.currentIndex() == studio_stage.PAGE_STUDIO
        assert stage.studio_stack.currentIndex() == studio_stage.STUDIO_MEDIA
        assert stage.transport_bar.isVisible()
        assert stage.lb_studio_timecode.isVisible()
        assert win.video_slider is not None and win.video_slider.parent() is stage.transport_bar

        # Player occupies >= 40% of 1920x1080 window area (eliminating empty center void)
        dw0 = win.dw_player[0]
        win_area = win.width() * win.height()
        player_area = dw0.width() * dw0.height()
        assert player_area / win_area >= 0.40, f"Player ratio too small: {player_area / win_area:.3f}"

        # All transport controls have Qt.NoFocus
        for ctrl in (
            stage.btn_play,
            stage.btn_back_5s,
            stage.btn_back_1s,
            stage.btn_prev_frame,
            stage.btn_next_frame,
            stage.btn_fwd_1s,
            stage.btn_fwd_5s,
            stage.btn_replay_snippet,
            stage.cb_speed,
            stage.btn_slowmo,
            stage.btn_zoom,
            stage.btn_snapshot,
            stage.btn_mute,
            stage.sl_volume,
            win.video_slider,
        ):
            assert ctrl.focusPolicy() == Qt.FocusPolicy.NoFocus

        # Relative seek & Shift+Arrow & Q slow-mo toggle
        stage.btn_fwd_5s.click()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(5.0, abs=0.05)
        stage.btn_back_1s.click()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(4.0, abs=0.05)

        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier))
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(5.0, abs=0.05)
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier))
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(4.0, abs=0.05)

        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier, "q"))
        assert win.play_rate == pytest.approx(0.5)
        assert stage.btn_slowmo.isChecked()
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier, "q"))
        assert win.play_rate == pytest.approx(1.0)
        assert not stage.btn_slowmo.isChecked()

        # Speed combo updates play_rate
        stage.cb_speed.setCurrentIndex(studio_stage.SPEED_PRESETS.index(2.0))
        assert win.play_rate == pytest.approx(2.0)

        # Q respects assigned ethogram key when 'q' is bound to a behavior
        win.pj[cfg.ETHOGRAM]["0"][cfg.BEHAVIOR_KEY] = "q"
        assert stage.can_use_slowmo_key("q") is False
        win.pj[cfg.ETHOGRAM]["0"][cfg.BEHAVIOR_KEY] = "r"

        # Multi-camera active player outline & Offset button visibility
        dw1 = _StubPlayerDock(1, win)
        win.dw_player.append(dw1)
        stage.mount_media_players(win.dw_player)
        assert stage.btn_offset.isVisible()
        assert "border:2px solid" in win.dw_player[0].styleSheet()
        assert "border:none" in win.dw_player[1].styleSheet()
        win.current_player = 1
        stage.sync_active_player()
        assert "border:2px solid" in win.dw_player[1].styleSheet()

        # ±1.5s snippet replay seeks to [t-1.5, t+1.5] and auto-pauses at end
        ev = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: ""}
        assert write_event.write_event(win, ev, dec("10.000")) == 0
        win.tv_events.selectRow(0)
        stage.replay_selected_snippet()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(8.5, abs=0.05)
        assert not win.dw_player[0].player.pause
        stage.sync_media_time(11.6, 125.0, 290)
        assert win.dw_player[0].player.pause is True

        assert observation_operations.close_observation(win, check_unpaired=False) is True
        assert stage.currentIndex() == studio_stage.PAGE_HUB
    finally:
        _teardown(qapp, win)


def test_live_and_images_studio_subpages_and_clean_teardown(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        img_dir = tmp_path / "pics"
        img_dir.mkdir()
        for name, color in (("a.png", "#224466"), ("b.png", "#664422")):
            im = QImage(320, 200, QImage.Format.Format_RGB32)
            im.fill(QColor(color))
            assert im.save(str(img_dir / name))

        pj = _sample_project(img_dir=str(img_dir))
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        win.show()
        qapp.processEvents()

        # LIVE sub-page
        assert observation_operations.load_observation(win, "obs_live", cfg.OBS_START) == ""
        qapp.processEvents()
        stage = win.studio_stage
        assert stage.currentIndex() == studio_stage.PAGE_STUDIO
        assert stage.studio_stack.currentIndex() == studio_stage.STUDIO_LIVE
        assert stage.lb_live_timer.isVisible()
        assert stage.btn_live_toggle.isVisible()
        assert stage.lb_live_scan.isVisible()
        assert not stage.transport_bar.isVisible()
        assert observation_operations.close_observation(win, check_unpaired=False) is True
        assert stage.currentIndex() == studio_stage.PAGE_HUB

        # IMAGES sub-page
        assert observation_operations.load_observation(win, "obs_images", cfg.OBS_START) == ""
        qapp.processEvents()
        assert stage.currentIndex() == studio_stage.PAGE_STUDIO
        assert stage.studio_stack.currentIndex() == studio_stage.STUDIO_IMAGES
        assert stage.images_bar.isVisible()
        assert not stage.transport_bar.isVisible()
        assert "Image 1 / 2" in stage.lb_images_info.text()
        stage.btn_img_next.click()
        assert "Image 2 / 2" in stage.lb_images_info.text()
        assert observation_operations.close_observation(win, check_unpaired=False) is True
        assert stage.currentIndex() == studio_stage.PAGE_HUB
        assert win.dw_player == []
    finally:
        _teardown(qapp, win)


def test_save_state_pill_transitions_and_clean_undo_clears_star(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        proj_path = tmp_path / "save_state.boris"
        pj = _sample_project()
        win.load_project(str(proj_path), False, pj)
        assert win.save_project_json(str(proj_path), wait=True) == 0
        qapp.processEvents()

        states: list[str] = []
        win.persistence.save_state_changed.connect(lambda st, _ts: states.append(st))
        assert "Saved" in win.lb_save_state.text()
        assert "*" not in win.windowTitle()

        assert observation_operations.load_observation(win, "obs_live", cfg.OBS_START) == ""
        ev = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: ""}
        assert write_event.write_event(win, ev, dec("1.000")) == 0
        assert "unsaved" in states
        assert "Unsaved" in win.lb_save_state.text()
        assert "*" in win.windowTitle()

        # Undo back to clean state removes * and restores Saved indicator
        event_operations.undo_event_operation(win)
        assert win.undo_stack.isClean() is True
        assert "*" not in win.windowTitle()
        assert "Saved" in win.lb_save_state.text()

        # Redo -> unsaved -> save -> saving -> saved
        event_operations.redo_event_operation(win)
        assert "*" in win.windowTitle()
        assert "Unsaved" in win.lb_save_state.text()
        states.clear()
        assert win.save_project_json(str(proj_path), wait=True) == 0
        qapp.processEvents()
        assert "saving" in states and states[-1] == "saved"
        assert "Saved" in win.lb_save_state.text()
        assert "*" not in win.windowTitle()
        assert observation_operations.close_observation(win, check_unpaired=False) is True
    finally:
        _teardown(qapp, win)


def test_observations_list_auto_selects_row0_and_guards_empty_selection(qapp):
    dlg = observations_list.observationsList_widget(
        data=[["obs_a", "2026-01-01"], ["obs_b", "2026-01-02"]],
        header=["id", "date"],
        column_type=[cfg.TEXT, cfg.TEXT],
    )
    try:
        assert dlg.view.selectionModel().selectedRows()
        assert dlg.view.selectionModel().selectedRows()[0].row() == 0
        assert dlg.pbOpen.isEnabled()

        dlg.view.clearSelection()
        assert not dlg.pbOpen.isEnabled()
        assert not dlg.pbEdit.isEnabled()
        assert not dlg.pbView.isEnabled()

        called = []
        dlg.done = lambda code: called.append(code)
        dlg.pbOpen_clicked()
        dlg.pbEdit_clicked()
        dlg.pbView_clicked()
        assert called == []

        dlg.view.selectRow(1)
        assert dlg.pbOpen.isEnabled()
        dlg.pbOpen_clicked()
        assert called == [2]
    finally:
        dlg.close()
        dlg.deleteLater()


def test_theme_disabled_qss_cinema_stage_badges_and_disabled_tooltips(qapp, tmp_path, monkeypatch):
    for mode in ("light", "dark"):
        qss = theme.build_stylesheet(mode)
        assert "QMenu::item:disabled" in qss
        assert "QToolButton:disabled" in qss
        assert "#studioMediaStage" in qss
        assert "#0c0f0e" in qss

    badges = theme.format_state_badges_html(["Pacing ()", "Walk (fast)"], "light")
    assert "Pacing ()" not in badges
    assert ">Pacing<" in badges
    assert "Walk (fast)" in badges

    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        assert not win.actionShow_the_sound_waveform.isEnabled()
        assert "waveform" in win.actionShow_the_sound_waveform.toolTip().lower()
        assert "spectrogram" in win.actionShow_spectrogram.toolTip().lower()
        assert "real time" in win.actionPlot_events_in_real_time.toolTip().lower()
        assert win.menuTools.toolTipsVisible() is True
    finally:
        _teardown(qapp, win)
