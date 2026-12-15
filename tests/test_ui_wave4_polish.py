# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Regression tests for UI Wave 4 P0/P1/P2 audit fixes."""

from __future__ import annotations

import copy
import json
from decimal import Decimal as dec
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QBrush, QColor, QImage, QKeyEvent, QPainter, QWheelEvent
from PySide6.QtWidgets import QApplication, QScrollArea, QStyleOptionViewItem

from boris import (
    cmd_arguments,
    core,
    events_cursor,
    events_table_model,
    observation_operations,
    player_dock_widget,
    project,
    project_functions,
    results_sheet,
    studio_stage,
    theme,
    timeline_widget,
    workspace_ux,
)
from boris import config as cfg
from boris.event_store import EventStore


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


def _base_project(*, n_behaviors: int = 3, with_subjects: bool = False) -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj[cfg.PROJECT_VERSION] = cfg.project_format_version
    pj[cfg.PROJECT_NAME] = "Wave4 Study"
    pj[cfg.BEHAVIORAL_CATEGORIES] = ["CatA"]
    pj[cfg.ETHOGRAM] = {}
    for i in range(n_behaviors):
        btype = cfg.STATE_EVENT if i % 2 == 0 else cfg.POINT_EVENT
        pj[cfg.ETHOGRAM][str(i)] = {
            cfg.TYPE: btype,
            cfg.BEHAVIOR_KEY: chr(97 + (i % 26)),
            cfg.BEHAVIOR_CODE: f"Behav_{i:02d}",
            cfg.DESCRIPTION: f"Desc {i}",
            cfg.COLOR: "#2563eb" if i == 0 else "",
            cfg.BEHAVIOR_CATEGORY: "CatA" if i < 4 else "",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        }
    if with_subjects:
        pj[cfg.SUBJECTS] = {
            "0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "Dog_A", cfg.DESCRIPTION: ""},
            "1": {cfg.SUBJECT_KEY: "2", cfg.SUBJECT_NAME: "Dog_B", cfg.DESCRIPTION: ""},
        }
    return pj


def test_p0_1_integrity_live_and_images_without_file_key(qapp, tmp_path: Path, monkeypatch):
    img_dir = tmp_path / "imgs"
    img_dir.mkdir()
    (img_dir / "frame_01.png").write_bytes(b"png")

    pj = _base_project()
    pj[cfg.OBSERVATIONS]["live_field_01"] = {
        cfg.TYPE: cfg.LIVE,
        "date": "2026-01-01T10:00:00",
        cfg.DESCRIPTION: "",
        cfg.TIME_OFFSET: 0.0,
        cfg.EVENTS: [[1.0, "", "Behav_00", "", ""], [3.0, "", "Behav_00", "", ""]],
        cfg.INDEPENDENT_VARIABLES: {},
    }
    pj[cfg.OBSERVATIONS]["images_trap_01"] = {
        cfg.TYPE: cfg.IMAGES,
        "date": "2026-01-01T10:05:00",
        cfg.DESCRIPTION: "",
        cfg.TIME_OFFSET: 0.0,
        cfg.DIRECTORIES_LIST: [str(img_dir)],
        cfg.EVENTS: [],
        cfg.INDEPENDENT_VARIABLES: {},
    }
    proj_path = tmp_path / "live_and_images.boris"
    proj_path.write_text(json.dumps(pj), encoding="utf-8")

    # Direct integrity check must not raise KeyError: 'file'
    _, _, loaded, _ = project_functions.open_project_json(str(proj_path))
    assert project_functions.check_project_integrity(loaded, cfg.HHMMSS, str(proj_path), media_file_available=True) == ""

    # Opening through MainWindow opens cleanly into Project Hub
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        assert win.open_project_file(str(proj_path), confirm_close=False) is True
        assert win.studio_stage.currentIndex() == studio_stage.PAGE_HUB
        assert win.studio_stage.hub_table.rowCount() == 2
    finally:
        _teardown(qapp, win)


def test_p1_1_and_p2_6_timeline_min_track_height_scroll_and_color_stability(qapp):
    events = []
    state_codes = []
    for i in range(16):
        code = f"VeryLongBehaviorTrackName_{i:02d}"
        state_codes.append(code)
        events.append([dec(f"{i + 1}.000"), "", code, "", ""])
        events.append([dec(f"{i + 5}.000"), "", code, "", ""])

    store = EventStore(events, cfg.MEDIA)
    w = timeline_widget.TimelineWidget()
    w.resize(760, 180)
    w.state_events_list = state_codes
    w.set_event_store(store)
    w.set_audio_peaks([-0.5, -0.3], [0.5, 0.3], duration_s=60.0, media_path="clip.mp4")
    w.set_view_range(0.0, 30.0)
    w.show()
    qapp.processEvents()

    img = QImage(760, 180, QImage.Format.Format_ARGB32)
    w.render(img)
    _, _, _, _, th, _ = w._geometry_metrics()
    lane_h, max_scroll = w._track_layout(th, len(w._cached_lanes))
    assert lane_h >= timeline_widget.MIN_TRACK_H
    assert max_scroll > 0.0
    assert w._vscroll.isVisible()

    # Vertical wheel scroll moves scroll offset without zooming
    iv_before = w.interval
    wev = QWheelEvent(
        QPointF(300.0, 100.0),
        QPointF(300.0, 100.0),
        QPoint(0, 0),
        QPoint(0, -120),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    w.wheelEvent(wev)
    assert w._scroll_y > 0.0
    assert w.interval == iv_before
    w.close()

    # P2-6: Unpaired diamond on lane 0 must NOT overwrite lane 1's green bar with orange (#f59e0b)
    ev2 = [
        [dec("2.000"), "Dog_A", "Play", "", ""],  # unpaired -> draws orange diamond on lane 0
        [dec("5.000"), "Dog_B", "Rest", "", ""],
        [dec("25.000"), "Dog_B", "Rest", "", ""],  # paired green bar on lane 1
    ]
    w2 = timeline_widget.TimelineWidget()
    w2.resize(600, 180)
    w2.state_events_list = ["Play", "Rest"]
    w2.behav_color = {"Play": "#2563eb", "Rest": "#22c55e"}
    w2.set_event_store(EventStore(ev2, cfg.MEDIA))
    w2.set_view_range(0.0, 30.0)
    img2 = QImage(600, 180, QImage.Format.Format_ARGB32)
    w2.render(img2)
    _, _, _, ty0, th2, _ = w2._geometry_metrics()
    lh2, _ = w2._track_layout(th2, 2)
    sample_x = int(w2.time_to_x(15.0))
    sample_y = int(ty0 + 1.5 * lh2)
    px = QColor(img2.pixel(sample_x, sample_y))
    # Green channel must dominate red (not orange #f59e0b where red >> green)
    assert px.green() > px.red(), f"Lane 1 bar corrupted to {px.name()}"
    # Fallback color for unknown code must not depend on lane_idx
    w2.behav_color = {}
    assert w2._color_for_code("Rest", 0) == w2._color_for_code("Rest", 5)
    w2.close()


def test_p1_2_paired_stop_row_marker_consistent_format_and_muted_fg(qapp):
    events = [
        [dec("10.000"), "Dog_A", "Play", "", ""],
        [dec("15.000"), "Dog_A", "Bark", "", ""],
        [dec("20.000"), "Dog_A", "Play", "", ""],
        [dec("3723.000"), "Dog_A", "Bark", "", ""],
    ]
    store = EventStore(events, cfg.MEDIA)
    model = events_table_model.EventsTableModel()
    model.bind(store, header=["Time", "Frame", "Subject", "Behavior", "Type", "Modifier", "Comment"], time_format=cfg.HHMMSS, observation_type=cfg.MEDIA, state_codes=["Play"])

    # Default paired_time_display=False leaves raw HH:MM:SS.mmm intact
    assert model.data(model.index(0, 0)) == "00:00:10.000"
    assert model.data(model.index(2, 0)) == "00:00:20.000"

    model.set_paired_time_display(True)
    assert model.data(model.index(0, 0)) == "00:10.000–00:20.000"
    assert model.data(model.index(1, 0)) == "00:15.000"
    assert model.data(model.index(2, 0)) == "↳ 00:20.000"
    assert model.data(model.index(3, 0)) == "01:02:03.000"
    fg_stop = model.data(model.index(2, 0), Qt.ItemDataRole.ForegroundRole)
    assert isinstance(fg_stop, QBrush)
    assert fg_stop.color() == theme.timeline_palette()["text_muted"]
    assert model.data(model.index(1, 0), Qt.ItemDataRole.ForegroundRole) is None


def test_p1_3_and_p2_4_multisubj_events_columns_and_ethogram_type_header(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _base_project(n_behaviors=6, with_subjects=True)
        pj[cfg.OBSERVATIONS]["obs1"] = {
            cfg.FILE: {str(i): ([str(media)] if i == 1 else []) for i in range(1, 9)},
            cfg.TYPE: cfg.MEDIA,
            "date": "2026-01-01T10:00:00",
            cfg.DESCRIPTION: "",
            cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: [[dec("2.000"), "Dog_A", "Behav_00", "Toy|High", "", 50]],
            cfg.MEDIA_INFO: {cfg.LENGTH: {str(media): 60.0}, cfg.FPS: {str(media): 25.0}, cfg.HAS_VIDEO: {str(media): True}, cfg.HAS_AUDIO: {str(media): False}},
        }
        win.load_project(str(tmp_path / "multi.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""
        win.show()
        win.resizeDocks([win.dwEthogram, win.dwEvents], [360, 380], Qt.Orientation.Horizontal)
        qapp.processEvents()

        # P1-3: Time, Subject, Code, Modifier all visible, paired timestamp fits un-elided, and sum <= 385 px
        fields = cfg.TW_EVENTS_FIELDS[cfg.MEDIA]
        vis_cols = [c for c, f in enumerate(fields) if not win.tv_events.isColumnHidden(c)]
        vis_fields = [fields[c] for c in vis_cols]
        assert vis_fields == ["time", cfg.SUBJECT, cfg.BEHAVIOR_CODE, cfg.MODIFIER]
        assert win.tv_events.horizontalHeader().stretchLastSection() is True
        from PySide6.QtGui import QFontMetrics

        fm_t = QFontMetrics(theme.cached_tabular_font())
        assert win.tv_events.columnWidth(0) >= fm_t.horizontalAdvance("00:00.000–00:00.000") + 7
        mod_col = fields.index(cfg.MODIFIER)
        assert win.tv_events.columnWidth(mod_col) >= 76
        assert win.tv_events.columnViewportPosition(mod_col) + win.tv_events.fontMetrics().horizontalAdvance("Toy · High") + 10 <= win.tv_events.viewport().width()
        total_w = sum(win.tv_events.columnWidth(c) for c in vis_cols)
        assert total_w <= 385, f"Multi-subject Events columns overflow 380px dock: {total_w}"

        # P2-4: Ethogram Type header unclipped + Code >= 240 px
        fm = win.twEthogram.fontMetrics()
        assert win.twEthogram.columnWidth(2) >= max(36, fm.horizontalAdvance("Type") + 14)
        assert win.twEthogram.columnWidth(1) >= 240

        # P2-5: Mounted player hides redundant vertical volume slider & mute button; release restores them
        dw = win.dw_player[0]
        assert not dw.volume_slider.isVisible()
        assert not dw.mute_button.isVisible()
        win.studio_stage.release_players()
        assert dw.volume_slider.isVisibleTo(dw)
        assert dw.mute_button.isVisibleTo(dw)
    finally:
        _teardown(qapp, win)


def test_p1_4_and_p1_5_ethogram_editor_scroll_chips_colors_and_tab_labels(qapp, tmp_path: Path):
    pj = _base_project(n_behaviors=20)
    pj[cfg.ETHOGRAM]["0"][cfg.EXCLUDED] = "Behav_01"
    dlg = project.projectDialog(pj, dict(cfg.INIT_PARAM), mode=cfg.EDIT, project_file_name=str(tmp_path / "study.boris"))
    try:
        dlg.show()
        qapp.processEvents()

        # P1-4: Detail pane in QScrollArea, compact exclusion scroll, Modifier Sets visible at 1100x680
        assert isinstance(dlg.detail_scroll, QScrollArea)
        assert dlg.detail_scroll.widgetResizable() is True
        assert dlg._excl_scroll.maximumHeight() <= 130
        assert dlg.cb_mod_ask_at_stop.isVisible()
        assert dlg.te_mod_values.isVisible()
        # Modifier Sets group fits within dialog height
        mod_bottom = dlg.grp_modifiers.mapTo(dlg, QPoint(0, dlg.grp_modifiers.height())).y()
        assert mod_bottom <= dlg.height() + 40

        # P1-5: Exclusion chips use exclChip objectName with distinct checked QSS in all themes
        chip = dlg.exclusion_chips["Behav_01"]
        assert chip.objectName() == "exclChip"
        assert chip.isChecked() is True
        for mode in ("light", "dark", "high_contrast"):
            qss = theme.build_stylesheet(mode)
            assert "QPushButton#exclChip:checked" in qss
            assert theme.THEME_TOKENS[mode]["accent"] in qss

        # P1-5: Color column has visible swatch icons (custom and default) and updates live
        col_idx = cfg.behavioursFields[cfg.COLOR]
        assert not dlg.twBehaviors.item(0, col_idx).icon().isNull()
        assert not dlg.twBehaviors.item(1, col_idx).icon().isNull()
        assert dlg.twBehaviors.item(1, col_idx).text() == ""
        dlg.set_behavior_color(1, "#10b981")
        assert dlg.twBehaviors.item(1, col_idx).text() == "#10b981"
        assert not dlg.twBehaviors.item(1, col_idx).icon().isNull()

        # P2-3: Escaped && renders literal '&' without mnemonic underscore
        assert dlg.tabProject.tabText(2) == "Variables && Categories"
    finally:
        dlg.close()


def test_p1_6_cli_positional_project_argument(tmp_path: Path):
    proj_file = tmp_path / "study.boris"
    proj_file.write_text("{}", encoding="utf-8")

    opts, _ = cmd_arguments.parse_arguments([str(proj_file)])
    assert opts.project == str(proj_file)

    gz_file = tmp_path / "study.boris.gz"
    opts_gz, _ = cmd_arguments.parse_arguments([str(gz_file)])
    assert opts_gz.project == str(gz_file)

    # Valid project filenames containing sn_0_ must NOT be discarded, even alongside macOS -psn_* launch tokens
    sn_file = tmp_path / "sn_0_session.boris"
    opts_sn, _ = cmd_arguments.parse_arguments([str(sn_file)])
    assert opts_sn.project == str(sn_file)
    assert cmd_arguments.parse_arguments(["-psn_0_123"])[0].project == ""
    assert cmd_arguments.parse_arguments(["-psn_0_123", str(sn_file)])[0].project == str(sn_file)
    assert cmd_arguments.parse_arguments(["-p", str(sn_file), "-psn_0_123"])[0].project == str(sn_file)

    # Explicit -p wins over positional arg
    opts_flag, _ = cmd_arguments.parse_arguments(["-p", "explicit.boris", str(proj_file)])
    assert opts_flag.project == "explicit.boris"


def test_p2_1_p2_2_p2_3_p2_7_clean_open_hub_results_and_images_arrows(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        # Unmodified v7.0+ project omitting optional empty defaults (coding_map, behavioral_categories_conf, display)
        # AND containing an unpaired state to verify non-blocking integrity notice + amber Hub status
        raw_pj = {
            cfg.PROJECT_VERSION: cfg.project_format_version,
            cfg.PROJECT_NAME: "Clean Study",
            cfg.PROJECT_DATE: "2026-01-01T10:00:00",
            cfg.PROJECT_DESCRIPTION: "",
            cfg.TIME_FORMAT: cfg.HHMMSS,
            cfg.ETHOGRAM: {
                "0": {cfg.TYPE: cfg.STATE_EVENT, cfg.BEHAVIOR_KEY: "w", cfg.BEHAVIOR_CODE: "Walk", cfg.DESCRIPTION: "", cfg.COLOR: "", cfg.BEHAVIOR_CATEGORY: "", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.CODING_MAP: ""},
                "1": {cfg.TYPE: cfg.POINT_EVENT, cfg.BEHAVIOR_KEY: "l", cfg.BEHAVIOR_CODE: "Lip_lick", cfg.DESCRIPTION: "", cfg.COLOR: "", cfg.BEHAVIOR_CATEGORY: "", cfg.MODIFIERS: {}, cfg.EXCLUDED: "", cfg.CODING_MAP: ""},
            },
            cfg.SUBJECTS: {"0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "Dog_A"}},
            cfg.INDEPENDENT_VARIABLES: {},
            cfg.OBSERVATIONS: {
                "obs_unpaired": {
                    cfg.TYPE: cfg.LIVE,
                    "date": "2026-01-01T10:00:00",
                    cfg.DESCRIPTION: "",
                    cfg.TIME_OFFSET: 0.0,
                    cfg.EVENTS: [[5.0, "Dog_A", "Walk", "", ""]],
                    cfg.INDEPENDENT_VARIABLES: {},
                }
            },
        }
        pfile = tmp_path / "clean_study.boris"
        pfile.write_text(json.dumps(raw_pj), encoding="utf-8")

        assert win.open_project_file(str(pfile), confirm_close=False) is True
        # P2-1: Unmodified project opens clean (Saved, no '*')
        assert win.projectChanged is False
        assert "*" not in win.windowTitle()
        assert "Saved" in win.lb_save_state.text()
        # P2-2: No legacy Project integrity results popup window spawned
        assert not any(w.windowTitle() == "Project integrity results" for w in win.results_objects)
        assert "Results → Check" in win.statusbar.currentMessage()

        # P2-7: Hub Open button is in top action bar and Unpaired status cell has amber tint
        stage = win.studio_stage
        assert stage.btn_hub_open.parentWidget() is stage.page_hub
        top_bar = stage.page_hub.layout().itemAt(0).layout()
        top_widgets = [top_bar.itemAt(i).widget() for i in range(top_bar.count())]
        assert stage.btn_hub_open in top_widgets
        status_item = stage.hub_table.item(0, 1)
        assert status_item.text() == "Unpaired"
        assert status_item.foreground().color() == QColor(theme.THEME_TOKENS[theme.active_theme()]["amber_fg"])

        # P2-7: Welcome card prevents mid-token wrap on Shift+←/→: ±1s
        welcome_texts = [lb.text() for lb in stage.page_welcome.findChildren(type(stage.lb_hub_title))]
        assert any("Shift+←/→:&nbsp;±1s" in t for t in welcome_texts)

        # P2-3: Shortcuts sheet tab label uses && and OpenStatesCloseDialog title is non-duplicated
        sc_dlg = workspace_ux.ShortcutsCheatsheetDialog(win)
        assert sc_dlg.tabs.tabText(0) == "Navigation && App"
        sc_dlg.close()
        os_dlg = observation_operations.OpenStatesCloseDialog("open", can_stop_last=True, can_stop_end=False)
        assert os_dlg.windowTitle() == "Open state behaviors"
        os_dlg.close()

        # P2-7: Results -> Time budget -> Subtract excluded lists state behaviors only
        res_dlg = results_sheet.ResultsSheetDialog(win, initial_tab="time_budget")
        assert "Walk" in res_dlg.excluded_behavior_actions
        assert "Lip_lick" not in res_dlg.excluded_behavior_actions
        res_dlg.close()

        # P2-7: Events playhead caret draws on column 0 only
        img_c0 = QImage(40, 20, QImage.Format.Format_ARGB32)
        img_c1 = QImage(40, 20, QImage.Format.Format_ARGB32)
        img_c0.fill(Qt.GlobalColor.white)
        img_c1.fill(Qt.GlobalColor.white)
        delegate = events_cursor.StyledItemDelegateTriangle(0)
        m = events_table_model.EventsTableModel()
        m.bind(EventStore([[dec("1.000"), "", "Walk", "", ""]], cfg.LIVE), header=["Time", "Subject", "Behavior", "Type", "Modifier", "Comment"], time_format=cfg.HHMMSS, observation_type=cfg.LIVE, state_codes=["Walk"])
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 40, 20)
        p0 = QPainter(img_c0)
        delegate.paint(p0, opt, m.index(0, 0))
        p0.end()
        p1 = QPainter(img_c1)
        delegate.paint(p1, opt, m.index(0, 1))
        p1.end()
        has_red = lambda im: any(QColor(im.pixel(x, y)).red() > 200 and QColor(im.pixel(x, y)).green() < 50 for x in range(20) for y in range(10))
        assert has_red(img_c0) is True
        assert has_red(img_c1) is False

        # P2-7: IMAGES mode Right/Left arrow (even with KeypadModifier) steps images with empty ethogram
        win.pj[cfg.ETHOGRAM] = {}
        win.observationId = "img_obs"
        win.pj[cfg.OBSERVATIONS]["img_obs"] = {cfg.TYPE: cfg.IMAGES, cfg.EVENTS: [], cfg.TIME_OFFSET: dec(0)}
        win.playerType = cfg.IMAGES
        win.images_list = ["f1.png", "f2.png", "f3.png"]
        win.image_idx = 0
        win.dw_player = [SimpleNamespace(id_=0)]
        extracted: list[int] = []
        monkeypatch.setattr(win, "extract_frame", lambda _dw: extracted.append(win.image_idx))
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.KeypadModifier, ""))
        assert win.image_idx == 1 and extracted == [1]
        win.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Left, Qt.KeyboardModifier.NoModifier, ""))
        assert win.image_idx == 0 and extracted == [1, 0]
    finally:
        _teardown(qapp, win)
