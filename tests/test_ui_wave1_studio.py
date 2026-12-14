# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Headless PySide6 tests for UI Wave 1: StudioStage, Blind Mode, Save Pill, and P0 fixes."""

from __future__ import annotations

import copy
import sys
from decimal import Decimal as dec
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QColor, QImage, QKeyEvent, QKeySequence
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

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
    video_operations,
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


def test_blind_mode_masks_image_paths_and_snapshot_messages(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(player_dock_widget, "DW_player", _StubPlayerDock)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media_file = tmp_path / "secret_treatment.mp4"
        media_file.write_bytes(b"mp4")
        img_dir = tmp_path / "pics"
        img_dir.mkdir()
        im = QImage(64, 64, QImage.Format.Format_RGB32)
        im.fill(QColor("#335577"))
        assert im.save(str(img_dir / "img_01.png"))

        pj = _sample_project(str(media_file), img_dir=str(img_dir))
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        stage = win.studio_stage
        stage.set_blind_mode(True, seed=11)

        # VIEWER_IMAGES & IMAGES both mask IMAGE_PATH column without mutating stored event rows
        img_col = cfg.TW_OBS_FIELD[cfg.IMAGES][cfg.IMAGE_PATH]
        for mode in (cfg.VIEW, cfg.OBS_START):
            assert observation_operations.load_observation(win, "obs_images", mode) == ""
            model = win.tv_events.model()
            assert model.index(0, img_col).data() == "Masked"
            assert win.pj[cfg.OBSERVATIONS]["obs_images"][cfg.EVENTS][0][-1] == "img_01.png"

            changed_calls: list[int] = []
            src = win._events_source_model()
            assert src is not None
            src.dataChanged.connect(lambda *_a, calls=changed_calls: calls.append(1))
            stage.set_blind_mode(False)
            assert changed_calls
            assert model.index(0, img_col).data() == "img_01.png"
            stage.set_blind_mode(True, seed=11)
            assert model.index(0, img_col).data() == "Masked"
            assert observation_operations.close_observation(win, check_unpaired=False) is True

        # MEDIA snapshot does not reveal media path while Blind Mode is ON
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        saved_paths: list[str] = []
        win.dw_player[0].player.screenshot_to_file = lambda path: saved_paths.append(path)
        video_operations.snapshot(win)
        assert saved_paths
        assert win.statusbar.currentMessage() == "Snapshot saved"
        assert "secret_treatment" not in win.statusbar.currentMessage()

        stage.set_blind_mode(False)
        video_operations.snapshot(win)
        assert "secret_treatment" in win.statusbar.currentMessage()
        assert observation_operations.close_observation(win, check_unpaired=False) is True
    finally:
        _teardown(qapp, win)


def test_multicam_to_single_cam_resets_and_clamps_current_player_on_zoom(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(player_dock_widget, "DW_player", _StubPlayerDock)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        cam1 = tmp_path / "cam1.mp4"
        cam2 = tmp_path / "cam2.mp4"
        cam1.write_bytes(b"mp4")
        cam2.write_bytes(b"mp4")
        pj = _sample_project(str(cam1))
        pj[cfg.OBSERVATIONS]["obs_2cam"] = copy.deepcopy(pj[cfg.OBSERVATIONS]["obs_media"])
        pj[cfg.OBSERVATIONS]["obs_2cam"][cfg.FILE]["2"] = [str(cam2)]
        pj[cfg.OBSERVATIONS]["obs_2cam"][cfg.MEDIA_INFO][cfg.LENGTH][str(cam2)] = 125.0
        pj[cfg.OBSERVATIONS]["obs_2cam"][cfg.MEDIA_INFO][cfg.FPS][str(cam2)] = 25.0
        pj[cfg.OBSERVATIONS]["obs_2cam"][cfg.MEDIA_INFO][cfg.MEDIA_INFO_OFFSET]["2"] = 0.0

        win.load_project(str(tmp_path / "study.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs_2cam", cfg.OBS_START) == ""
        assert len(win.dw_player) == 2
        win.player_clicked(1, "MBTN_LEFT")
        assert win.current_player == 1
        assert observation_operations.close_observation(win, check_unpaired=False) is True
        assert win.current_player == 0

        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        assert len(win.dw_player) == 1
        assert win.current_player == 0
        # Even if current_player drifts out of range, cycle_zoom and update_project_zoom_pan_values clamp safely
        win.current_player = 3
        win.studio_stage.cycle_zoom()
        assert win.current_player == 0
        assert win.pj[cfg.OBSERVATIONS]["obs_media"][cfg.MEDIA_INFO][cfg.ZOOM_LEVEL]["1"] == pytest.approx(2.0)
        assert observation_operations.close_observation(win, check_unpaired=False) is True
    finally:
        _teardown(qapp, win)


def test_assigned_coding_shortcuts_take_precedence_over_shift_arrows_and_q(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(player_dock_widget, "DW_player", _StubPlayerDock)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media_file = tmp_path / "clip.mp4"
        media_file.write_bytes(b"mp4")
        pj = _sample_project(str(media_file))
        pj[cfg.ETHOGRAM]["0"][cfg.BEHAVIOR_KEY] = "Shift+Right"
        pj[cfg.ETHOGRAM]["1"][cfg.BEHAVIOR_KEY] = "Shift+Q"
        pj[cfg.SUBJECTS]["0"][cfg.SUBJECT_KEY] = "Shift+Left"

        win.load_project(str(tmp_path / "study.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        win.dw_player[0].player.seek(5.0)

        # Bound Shift+Left selects subject Alice instead of seeking -1s
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier))
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(5.0, abs=0.05)
        assert win.currentSubject == "Alice"

        # Bound Shift+Right logs Rest instead of seeking +1s
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier))
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(5.0, abs=0.05)
        assert len(win.pj[cfg.OBSERVATIONS]["obs_media"][cfg.EVENTS]) == 1
        assert win.pj[cfg.OBSERVATIONS]["obs_media"][cfg.EVENTS][0][cfg.EVENT_BEHAVIOR_FIELD_IDX] == "Rest"

        # Bound Shift+Q logs Call instead of toggling slow-mo
        win.dw_player[0].player.seek(6.0)
        assert win.studio_stage.can_use_slowmo_key("Q", QKeySequence("Shift+Q")) is False
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.ShiftModifier, "Q"))
        assert win.play_rate == pytest.approx(1.0)
        assert len(win.pj[cfg.OBSERVATIONS]["obs_media"][cfg.EVENTS]) == 2
        assert win.pj[cfg.OBSERVATIONS]["obs_media"][cfg.EVENTS][1][cfg.EVENT_BEHAVIOR_FIELD_IDX] == "Call"

        # Unbound lowercase q still toggles slow-mo
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Q, Qt.KeyboardModifier.NoModifier, "q"))
        assert win.play_rate == pytest.approx(0.5)
        assert observation_operations.close_observation(win, check_unpaired=False) is True
    finally:
        _teardown(qapp, win)


def test_dirty_loaded_project_shows_unsaved_in_top_toolbar(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        pj = _sample_project()
        win.load_project(str(tmp_path / "converted.boris"), True, pj)
        win.show()
        qapp.processEvents()

        assert win.projectChanged is True
        assert "*" in win.windowTitle()
        assert "Unsaved" in win.lb_save_state.text()
        assert "Saved" not in win.lb_save_state.text()
        assert win.lb_save_state.isVisible()
        assert win.lb_save_state.parentWidget() is win.toolBar
        assert win.lb_save_state.parentWidget() is not win.statusbar
    finally:
        _teardown(qapp, win)


def test_queued_fit_floating_docks_survives_immediate_window_teardown(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(player_dock_widget, "DW_player", _StubPlayerDock)

    errors: list[BaseException] = []
    orig_hook = sys.excepthook

    def _capture_exc(exc_type, exc_val, exc_tb):
        errors.append(exc_val)
        orig_hook(exc_type, exc_val, exc_tb)

    monkeypatch.setattr(sys, "excepthook", _capture_exc)

    media_file = tmp_path / "clip.mp4"
    media_file.write_bytes(b"mp4")
    img_dir = tmp_path / "pics"
    img_dir.mkdir()
    im = QImage(32, 32, QImage.Format.Format_RGB32)
    im.fill(QColor("#112233"))
    assert im.save(str(img_dir / "img_01.png"))

    for obs_id in ("obs_media", "obs_images"):
        win = _make_window(qapp, tmp_path, monkeypatch)
        pj = _sample_project(str(media_file), img_dir=str(img_dir))
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        assert observation_operations.load_observation(win, obs_id, cfg.OBS_START) == ""
        assert observation_operations.close_observation(win, check_unpaired=False) is True
        # Delete window BEFORE flushing the event loop where QTimer.singleShot(0, ...) fires
        win.hide()
        win.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()

    assert errors == [], f"Unexpected callback errors after window teardown: {errors}"


def test_hub_add_folder_refresh_disabled_tooltips_and_live_timeline(qapp, tmp_path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        # Empty project: disabled Hub buttons carry explicit reasons
        empty_pj = copy.deepcopy(cfg.EMPTY_PROJECT)
        empty_pj[cfg.PROJECT_NAME] = "Empty Study"
        empty_pj[cfg.ETHOGRAM] = _sample_project()[cfg.ETHOGRAM]
        win.load_project(str(tmp_path / "empty.boris"), False, empty_pj)
        win.show()
        qapp.processEvents()
        stage = win.studio_stage
        assert stage.currentIndex() == studio_stage.PAGE_HUB
        assert stage.btn_hub_add_folder.isVisible() and stage.btn_hub_add_folder.isEnabled()
        assert not stage.btn_hub_open.isEnabled() and stage.btn_hub_open.toolTip()
        assert not stage.btn_hub_time_budget.isEnabled() and stage.btn_hub_time_budget.toolTip()
        assert not stage.btn_hub_next_uncoded.isEnabled() and stage.btn_hub_next_uncoded.toolTip()

        # Hub Add Folder runs bulk folder import and refreshes Hub rows automatically
        media_dir = tmp_path / "batch_media"
        media_dir.mkdir()
        clip = media_dir / "trial_01.mp4"
        clip.write_bytes(b"mp4")

        orig_input_dialog = dialog.Input_dialog

        class _FakeInputDialog(orig_input_dialog):
            def exec_(self):
                return True

            exec = exec_

        class _FakeSignal:
            def __init__(self):
                self._cbs = []

            def connect(self, cb):
                self._cbs.append(cb)

            def emit(self, *args):
                for cb in list(self._cbs):
                    cb(*args)

        class _FakeQueue:
            def __init__(self, _ffmpeg_bin, paths, **_kwargs):
                self._paths = paths
                self.progress = _FakeSignal()
                self.canceled = _FakeSignal()
                self.finished = _FakeSignal()

            def cancel(self):
                return None

            def deleteLater(self):
                return None

            def start(self):
                self.finished.emit({p: {"frames_number": 250, "duration": 10.0, "fps": 25.0, "has_video": True, "has_audio": True} for p in self._paths})

        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_a, **_k: str(media_dir))
        monkeypatch.setattr(dialog, "Input_dialog", _FakeInputDialog)
        monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: QMessageBox.StandardButton.Ok)
        monkeypatch.setattr(observation_operations.async_workers, "MediaProbeQueue", _FakeQueue)

        stage.btn_hub_add_folder.click()
        assert stage.hub_table.rowCount() == 1
        assert stage.hub_table.item(0, 0).data(Qt.ItemDataRole.UserRole) == str(clip)
        stage.hub_table.clearSelection()
        assert not stage.btn_hub_open.isEnabled() and stage.btn_hub_open.toolTip()

        # LIVE studio page embeds live TimelineWidget and enables actionPlot_events_in_real_time
        pj = _sample_project()
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs_live", cfg.OBS_START) == ""
        qapp.processEvents()
        assert win.actionPlot_events_in_real_time.isEnabled() is True
        assert stage.live_timeline.isVisible()
        assert stage.live_timeline.event_store is win.event_store
        ev = {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_CODE: "Call", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: ""}
        assert write_event.write_event(win, ev, dec("4.500")) == 0
        assert len(stage.live_timeline.events_list) == 1
        win.liveObservationStarted = True
        monkeypatch.setattr(win, "getLaps", lambda: dec("7.250"))
        win.live_timer_out()
        assert stage.live_timeline.current_time == pytest.approx(7.25, abs=0.05)
        assert observation_operations.close_observation(win, check_unpaired=False) is True
        assert stage.live_timeline.event_store is None
    finally:
        _teardown(qapp, win)


def test_snippet_replay_consecutive_state_bouts_respects_start_stop_edges(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(player_dock_widget, "DW_player", _StubPlayerDock)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media_file = tmp_path / "clip.mp4"
        media_file.write_bytes(b"mp4")
        pj = _sample_project(str(media_file))
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""

        ev = {cfg.TYPE: cfg.STATE_EVENT, cfg.BEHAVIOR_CODE: "Rest", cfg.SUBJECT: "Alice", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.COMMENT: ""}
        for t in ("5.000", "10.000", "20.000", "25.000"):
            assert write_event.write_event(win, ev, dec(t)) == 0

        stage = win.studio_stage
        # Row 0 (START bout 1 @ 5s) -> [3.5, 11.5]
        win.tv_events.selectRow(0)
        stage.replay_selected_snippet()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(3.5, abs=0.05)
        assert stage._replay_stop_at == pytest.approx(11.5, abs=0.05)

        # Row 1 (STOP bout 1 @ 10s) -> searches backward to 5s -> [3.5, 11.5], NOT gap [8.5, 21.5]
        win.tv_events.selectRow(1)
        stage.replay_selected_snippet()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(3.5, abs=0.05)
        assert stage._replay_stop_at == pytest.approx(11.5, abs=0.05)

        # Row 2 (START bout 2 @ 20s) -> [18.5, 26.5]
        win.tv_events.selectRow(2)
        stage.replay_selected_snippet()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(18.5, abs=0.05)
        assert stage._replay_stop_at == pytest.approx(26.5, abs=0.05)

        # Row 3 (STOP bout 2 @ 25s) -> searches backward to 20s -> [18.5, 26.5]
        win.tv_events.selectRow(3)
        stage.replay_selected_snippet()
        assert float(win.dw_player[0].player.time_pos) == pytest.approx(18.5, abs=0.05)
        assert stage._replay_stop_at == pytest.approx(26.5, abs=0.05)

        assert observation_operations.close_observation(win, check_unpaired=False) is True
    finally:
        _teardown(qapp, win)


def test_r2_blind_mode_review_workspace_masks_image_info_and_keeps_stage_mounted(qapp, tmp_path, monkeypatch):
    from PySide6.QtGui import QImage

    from boris import workspace_ux

    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(player_dock_widget, "DW_player", _StubPlayerDock)
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        img_dir = tmp_path / "secret_subject_dir"
        img_dir.mkdir()
        img_file = img_dir / "secret_dog_01.png"
        QImage(32, 32, QImage.Format.Format_RGB32).save(str(img_file))
        media_file = tmp_path / "clip.mp4"
        media_file.write_bytes(b"mp4")
        pj = _sample_project(str(media_file), img_dir=str(img_dir))
        win.load_project(str(tmp_path / "study.boris"), False, pj)

        # A + B on IMAGES under Review workspace
        win.studio_stage.set_blind_mode(True, seed=1)
        assert observation_operations.load_observation(win, "obs_images", cfg.OBS_START) == ""
        assert workspace_ux.apply_workspace_preset(win, "review") is True
        assert win.studio_stage.image_grid.count() == 1
        assert "secret_dog_01.png" not in win.lb_current_media_time.text()
        assert "secret_subject_dir" not in win.lb_current_media_time.text()
        assert "Masked" in win.lb_current_media_time.text()

        # Restores immediately when Blind Mode is turned off
        win.studio_stage.set_blind_mode(False)
        assert "secret_dog_01.png" in win.lb_current_media_time.text()
        assert "secret_subject_dir" in win.lb_current_media_time.text()
        assert observation_operations.close_observation(win, check_unpaired=False) is True

        # B on MEDIA across coding / multi_cam / review presets
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        for preset in ("coding", "multi_cam", "review"):
            assert workspace_ux.apply_workspace_preset(win, preset) is True
            assert win.studio_stage.media_grid.count() == 1
            assert win.studio_stage.is_player_mounted(win.dw_player[0]) is True
        assert observation_operations.close_observation(win, check_unpaired=False) is True
    finally:
        _teardown(qapp, win)


def test_r2_screen_removed_after_window_teardown_raises_no_runtime_error(qapp, tmp_path, monkeypatch):
    import sys

    win = _make_window(qapp, tmp_path, monkeypatch)
    win.show()
    qapp.processEvents()
    _teardown(qapp, win)

    errors: list[BaseException] = []
    orig_hook = sys.excepthook
    monkeypatch.setattr(sys, "excepthook", lambda _t, exc, _tb: errors.append(exc))
    try:
        qapp.screenRemoved.emit(qapp.primaryScreen())
        qapp.processEvents()
    finally:
        monkeypatch.setattr(sys, "excepthook", orig_hook)
    assert not errors, f"screenRemoved raised after MainWindow teardown: {errors}"
