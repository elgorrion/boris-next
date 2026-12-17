# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Headless PySide6 tests for dual-format Studio Timecode, Studio hot-path caching, and Ethogram dock columns UX."""

from __future__ import annotations

import copy
from decimal import Decimal as dec
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics
from PySide6.QtWidgets import QApplication, QHeaderView, QStyleOptionViewItem

from boris import (
    coding_inspector,
    column_visibility,
    core,
    observation_operations,
    player_dock_widget,
    studio_stage,
    theme,
)
from boris import config as cfg


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _StubPlayer:
    def __init__(self, duration: float = 600.0, fps: float = 30.0) -> None:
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
        self.estimated_frame_number = round(self.time_pos * self.fps)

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
    col_ini = tmp_path / ".boris_cols_test"
    monkeypatch.setattr(column_visibility, "_settings", lambda: QSettings(str(col_ini), QSettings.Format.IniFormat))
    win = core.MainWindow("")
    win.resize(1920, 1080)
    return win


def _sample_project(media_path: str) -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj[cfg.PROJECT_VERSION] = cfg.project_format_version
    pj[cfg.PROJECT_NAME] = "Feedback Study"
    pj[cfg.BEHAVIORAL_CATEGORIES] = ["Social", "Play"]
    pj[cfg.ETHOGRAM] = {
        "0": {
            cfg.TYPE: cfg.STATE_EVENT,
            cfg.BEHAVIOR_KEY: "a",
            cfg.BEHAVIOR_CODE: "Approach",
            cfg.DESCRIPTION: "Moves directly toward partner",
            cfg.COLOR: "#2563eb",
            cfg.BEHAVIOR_CATEGORY: "Social",
            cfg.MODIFIERS: {"0": {"name": "Intensity", "type": cfg.SINGLE_SELECTION, "values": ["Low", "High"]}},
            cfg.EXCLUDED: "Retreat",
            cfg.CODING_MAP: "",
        },
        "1": {
            cfg.TYPE: cfg.POINT_EVENT,
            cfg.BEHAVIOR_KEY: "b",
            cfg.BEHAVIOR_CODE: "Bark",
            cfg.DESCRIPTION: "Single vocalization",
            cfg.COLOR: "#10b981",
            cfg.BEHAVIOR_CATEGORY: "Play",
            cfg.MODIFIERS: {},
            cfg.EXCLUDED: "",
            cfg.CODING_MAP: "",
        },
    }
    pj[cfg.SUBJECTS] = {"0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "Dog_A", cfg.DESCRIPTION: ""}}
    pj[cfg.OBSERVATIONS]["obs_media"] = {
        cfg.FILE: {str(i): ([media_path] if i == 1 else []) for i in range(1, 9)},
        cfg.TYPE: cfg.MEDIA,
        "date": "2026-01-01T10:00:00",
        cfg.DESCRIPTION: "",
        cfg.TIME_OFFSET: dec("0.000"),
        cfg.EVENTS: [],
        cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
        cfg.INDEPENDENT_VARIABLES: {},
        cfg.MEDIA_INFO: {
            cfg.LENGTH: {media_path: 125.0},
            cfg.FPS: {media_path: 30.0},
            cfg.HAS_VIDEO: {media_path: True},
            cfg.HAS_AUDIO: {media_path: False},
            cfg.MEDIA_INFO_OFFSET: {"1": 0.0},
            cfg.PLAYER_PLOT_DISPLAY: {media_path: cfg.NOTHING},
        },
    }
    pj[cfg.OBSERVATIONS]["obs_empty_live"] = {
        cfg.FILE: {},
        cfg.TYPE: cfg.LIVE,
        "date": "2026-01-02T10:00:00",
        cfg.DESCRIPTION: "",
        cfg.TIME_OFFSET: dec("0.000"),
        cfg.EVENTS: [],
        cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
        cfg.INDEPENDENT_VARIABLES: {},
    }
    return pj


def test_dual_format_studio_timecode_helpers_edge_cases_and_themes(qapp, tmp_path: Path, monkeypatch):
    # Pure formatting helpers
    assert studio_stage.format_seconds_ms(83.456) == "83.456"
    assert studio_stage.format_seconds_ms(dec("600.0")) == "600.000"
    assert studio_stage.format_seconds_ms(0) == "0.000"
    assert studio_stage.format_seconds_ms(-12.5) == "0.000"
    assert studio_stage.format_seconds_ms(None) == "0.000"
    assert studio_stage.format_seconds_ms(float("nan")) == "0.000"
    assert studio_stage.format_seconds_ms(float("inf")) == "0.000"
    assert studio_stage.format_seconds_ms(dec("NaN")) == "0.000"
    assert studio_stage.format_seconds_ms("invalid") == "0.000"

    assert (
        studio_stage.format_studio_timecode_plain(83.456, 600.0, 2504)
        == "00:01:23.456 / 00:10:00.000 · 83.456 / 600.000 s · #2504"
    )
    assert (
        studio_stage.format_studio_timecode_plain(None, float("nan"), cfg.NA)
        == "00:00:00.000 / 00:00:00.000 · 0.000 / 0.000 s · #0"
    )

    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        stage = win.studio_stage
        lb = stage.lb_studio_timecode
        assert lb.textFormat() == Qt.TextFormat.RichText
        assert lb.toolTip() == "00:00:00.000 / 00:00:00.000 · 0.000 / 0.000 s · #0"
        assert "00:00:00.000 / 00:00:00.000" in lb.text()
        assert "0.000 / 0.000 s" in lb.text()
        assert "#0" in lb.text()

        stage.sync_media_time(83.456, 600.0, 2504)
        assert lb.toolTip() == "00:01:23.456 / 00:10:00.000 · 83.456 / 600.000 s · #2504"
        assert "00:01:23.456 / 00:10:00.000" in lb.text()
        assert "83.456 / 600.000 s" in lb.text()
        assert "#2504" in lb.text()

        # Re-renders with WCAG-AA contrast tokens across all themes
        for mode in ("light", "dark", "high_contrast"):
            theme.apply_theme(win, mode)
            qapp.processEvents()
            tokens = theme.THEME_TOKENS[mode]
            assert tokens["text"] in lb.text()
            assert tokens["text_muted"] in lb.text()
            assert theme.contrast_ratio(tokens["text"], tokens["surface"]) >= 4.5
            assert theme.contrast_ratio(tokens["text_muted"], tokens["surface"]) >= 4.5
            assert "00:01:23.456 / 00:10:00.000" in lb.text()
            assert "83.456 / 600.000 s" in lb.text()
            assert "#2504" in lb.text()

        # Safe fallback on None / NaN
        stage.sync_media_time(None, float("nan"), "")
        assert lb.toolTip() == "00:00:00.000 / 00:00:00.000 · 0.000 / 0.000 s · #0"
    finally:
        theme.apply_theme(qapp, "light")
        _teardown(qapp, win)


def test_hub_duration_cell_preserves_mmss_and_exposes_seconds_tooltip(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        win.load_project(str(tmp_path / "study.boris"), False, _sample_project(str(media)))
        stage = win.studio_stage
        by_id = {
            stage.hub_table.item(r, 0).data(Qt.ItemDataRole.UserRole): stage.hub_table.item(r, 3)
            for r in range(stage.hub_table.rowCount())
        }
        assert by_id["obs_media"].text() == "02:05"
        assert by_id["obs_media"].toolTip() == "02:05 (125.000 s)"
        assert by_id["obs_empty_live"].text() == "—"
        assert by_id["obs_empty_live"].toolTip() == ""
    finally:
        _teardown(qapp, win)


def test_ethogram_columns_compact_show_all_persistence_stretch_and_button(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _sample_project(str(media))
        pj[cfg.OBSERVATIONS]["obs_media"][cfg.EVENTS] = [[dec("5.000"), "Dog_A", "Approach", "", "", 150]]
        win.load_project(str(tmp_path / "etho.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        win.show()
        win.resizeDocks([win.dwEthogram, win.dwEvents], [360, 380], Qt.Orientation.Horizontal)
        qapp.processEvents()

        ci, tw, hdr = win.coding_inspector, win.twEthogram, win.twEthogram.horizontalHeader()
        assert ci.btn_ethogram_columns.isVisible()
        assert ci.btn_ethogram_columns.text() == "Cols 3/8"
        assert "Description" in ci.btn_ethogram_columns.toolTip()

        # Compact default: Key, Code, Type visible; cols 3..7 hidden; Code stretches, Key/Type interactive
        assert [c for c in range(tw.columnCount()) if not tw.isColumnHidden(c)] == [0, 1, 2]
        assert hdr.sectionResizeMode(0) == QHeaderView.ResizeMode.Interactive
        assert hdr.sectionResizeMode(1) == QHeaderView.ResizeMode.Stretch
        assert hdr.sectionResizeMode(2) == QHeaderView.ResizeMode.Interactive
        assert hdr.stretchLastSection() is False

        # Trigger "Show all columns" via the columns menu
        menu = column_visibility.columns_menu(tw, column_visibility.ETHOGRAM)
        show_all_act = next(a for a in menu.actions() if a.text() == "Show all columns")
        show_all_act.trigger()
        qapp.processEvents()

        assert [c for c in range(tw.columnCount()) if not tw.isColumnHidden(c)] == list(range(8))
        assert ci.btn_ethogram_columns.text() == "Cols 8/8"
        assert all(hdr.sectionResizeMode(c) == QHeaderView.ResizeMode.Interactive for c in range(8))
        assert hdr.stretchLastSection() is True
        assert column_visibility.has_saved_columns(column_visibility.ETHOGRAM) is True
        assert column_visibility.hidden_columns(column_visibility.ETHOGRAM) == []

        # Active state highlighting preserves Color swatch (col 4) and highlights extra visible columns
        win.currentSubject = "Dog_A"
        win.dw_player[0].player.time_pos = 10.0
        ci.refresh_active_states()
        assert tw.item(0, 4).background().color() == QColor("#2563eb")
        assert tw.item(0, 3).background().color() == theme.state_cell_brush(cfg.START, is_bg=True).color()

        # Stretching dwEthogram widens the visible table area and allows interactive column resizing
        assert win.studio_stage.minimumSizeHint().width() <= 400
        narrow_vp_w = tw.viewport().width()
        win.resizeDocks([win.dwEthogram], [650], Qt.Orientation.Horizontal)
        for _ in range(3):
            qapp.processEvents()
        assert tw.viewport().width() > narrow_vp_w + 150
        assert win.dwEthogram.width() >= 600
        tw.setColumnWidth(3, 260)
        assert tw.columnWidth(3) == 260

        # Persistence across configure_ethogram_table() and full observation reload
        ci.configure_ethogram_table()
        assert [c for c in range(tw.columnCount()) if not tw.isColumnHidden(c)] == list(range(8))
        assert ci.btn_ethogram_columns.text() == "Cols 8/8"

        assert observation_operations.close_observation(win, check_unpaired=False) is True
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        qapp.processEvents()
        assert [c for c in range(tw.columnCount()) if not tw.isColumnHidden(c)] == list(range(8))
        assert ci.btn_ethogram_columns.text() == "Cols 8/8"
        assert all(hdr.sectionResizeMode(c) == QHeaderView.ResizeMode.Interactive for c in range(8))
        assert hdr.stretchLastSection() is True

        # With 4 columns (Key, Code, Type, Description), stretching dwEthogram expands Description automatically
        for label in ("Color", "Category", "Modifiers", "Excluded"):
            column_visibility.set_column_visible(tw, column_visibility.ETHOGRAM, label, False)
        win.resizeDocks([win.dwEthogram], [650], Qt.Orientation.Horizontal)
        for _ in range(3):
            qapp.processEvents()
        assert ci.btn_ethogram_columns.text() == "Cols 4/8"
        assert tw.columnWidth(3) > 200

        # Hiding Description returns smoothly to compact stretch mode
        column_visibility.set_column_visible(tw, column_visibility.ETHOGRAM, "Description", False)
        qapp.processEvents()
        assert [c for c in range(tw.columnCount()) if not tw.isColumnHidden(c)] == [0, 1, 2]
        assert ci.btn_ethogram_columns.text() == "Cols 3/8"
        assert hdr.sectionResizeMode(1) == QHeaderView.ResizeMode.Stretch
        assert hdr.stretchLastSection() is False
    finally:
        _teardown(qapp, win)


def test_studio_hot_path_save_state_repolish_and_timeline_cache(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        win.load_project(str(tmp_path / "perf.boris"), False, _sample_project(str(media)))
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        stage = win.studio_stage

        # 1) on_save_state_changed only updates property & re-polishes when state actually changes
        prop_calls: list[tuple[str, object]] = []
        orig_set_prop = stage.lb_save_state.setProperty

        def _spy_set_prop(name, val):
            prop_calls.append((name, val))
            return orig_set_prop(name, val)

        monkeypatch.setattr(stage.lb_save_state, "setProperty", _spy_set_prop)
        stage.on_save_state_changed("unsaved", 0.0)
        stage.on_save_state_changed("unsaved", 0.0)
        stage.on_save_state_changed("unsaved", 0.0)
        assert prop_calls == [("saveState", "unsaved")]
        stage.on_save_state_changed("saving", 0.0)
        stage.on_save_state_changed("saved", 1234.0)
        stage.on_save_state_changed("saved", 1235.0)
        assert prop_calls == [("saveState", "unsaved"), ("saveState", "saving"), ("saveState", "saved")]

        # 2) sync_media_timeline caches behavior_colors, state_behavior_codes, and _obs_duration_seconds across repeated ticks
        theme.apply_theme(win, "light")
        color_calls = 0
        dur_calls = 0
        orig_colors = coding_inspector.behavior_colors
        orig_dur = studio_stage._obs_duration_seconds

        def _spy_colors(eth):
            nonlocal color_calls
            color_calls += 1
            return orig_colors(eth)

        def _spy_dur(obs):
            nonlocal dur_calls
            dur_calls += 1
            return orig_dur(obs)

        monkeypatch.setattr(coding_inspector, "behavior_colors", _spy_colors)
        monkeypatch.setattr(studio_stage, "_obs_duration_seconds", _spy_dur)

        stage._tl_eth_key = stage._media_dur_key = None
        for t in (1.0, 1.016, 1.033, 1.050, 1.066):
            stage.sync_media_timeline(t)
        assert color_calls == 1
        assert dur_calls == 1

        # force=True refreshes both
        stage.sync_media_timeline(2.0, force=True)
        assert color_calls == 2
        assert dur_calls == 2

        # Theme switch invalidates ethogram color cache on next tick
        next_mode = "dark" if theme.active_theme() != "dark" else "light"
        theme.apply_theme(win, next_mode)
        stage.sync_media_timeline(2.5)
        assert color_calls == 3

        # In-place ethogram color edit invalidates cache without requiring force=True
        win.pj[cfg.ETHOGRAM]["0"][cfg.COLOR] = "#dc2626"
        stage.sync_media_timeline(3.0)
        assert color_calls == 4
    finally:
        theme.apply_theme(qapp, "light")
        _teardown(qapp, win)


def test_bundled_fira_fonts_cyrillic_condensed_width_and_notices(qapp):
    loaded = theme.ensure_bundled_fonts()
    db_fams = set(QFontDatabase.families())
    for fam in ("Fira Sans", "Fira Sans Condensed", "Fira Mono"):
        assert fam in loaded
        assert fam in db_fams

    # tabular_monospace_font resolves to Fira Mono and apply_theme sets Fira Sans on QApplication
    mono = theme.tabular_monospace_font(point_size=9)
    assert mono.family() == "Fira Mono"
    assert mono.fixedPitch() is True
    theme.apply_theme(qapp, "light")
    assert qapp.font().family() == "Fira Sans"

    # Condensed QSS rules apply Fira Sans Condensed to side docks, headers, and transport controls
    qss = theme.build_stylesheet("light")
    assert '"Fira Sans Condensed"' in qss
    assert "#dwEthogram" in qss and "#studioTransportBar QToolButton" in qss

    # Full Cyrillic + Latin glyph coverage and Condensed width savings vs Regular
    sample = "Поведение · Собака"
    widths: dict[str, int] = {}
    for fam in ("Fira Sans", "Fira Sans Condensed", "Fira Mono"):
        fm = QFontMetrics(QFont(fam, 10))
        for ch in ("П", "о", "ё", "A", "0"):
            assert fm.inFontUcs4(ord(ch)), f"{fam} missing glyph {ch!r}"
        w = fm.horizontalAdvance(sample)
        assert w > 0
        widths[fam] = w
    assert widths["Fira Sans Condensed"] < widths["Fira Sans"]

    # SIL OFL 1.1 license bundled and referenced in THIRD_PARTY_NOTICES.md
    repo_root = Path(__file__).resolve().parent.parent
    lic_path = repo_root / "boris" / "fonts" / "LICENSE"
    assert lic_path.is_file()
    assert "SIL Open Font License" in lic_path.read_text(encoding="utf-8")
    notices = (repo_root / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "boris/fonts/LICENSE" in notices and "FIRA-OFL-LICENSE.TXT" in notices


def test_hd_two_row_transport_timecode_restore_state_mount_and_modifier_delegate(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        win.load_project(str(tmp_path / "hd.boris"), False, _sample_project(str(media)))
        assert observation_operations.load_observation(win, "obs_media", cfg.OBS_START) == ""
        stage = win.studio_stage
        stage.sync_media_time(83.456, 600.0, 2504)

        # 1) Simulate classic saved_state docking dw_player[0] to TopDockWidgetArea before mount_media_players
        dw0 = win.dw_player[0]
        win.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, dw0)
        qapp.processEvents()
        stage.mount_media_players(win.dw_player)
        qapp.processEvents()
        assert dw0.parentWidget() is stage.media_stage
        assert win.dockWidgetArea(dw0) == Qt.DockWidgetArea.NoDockWidgetArea
        assert dw0.isVisibleTo(stage.media_stage)

        # 2) At HD 1280x720, 2-row transport bar keeps dual-format timecode unclipped (>= sizeHint)
        win.resize(1280, 720)
        win.show()
        win.resizeDocks([win.dwEthogram, win.dwEvents], [260, 280], Qt.Orientation.Horizontal)
        for _ in range(3):
            qapp.processEvents()
        lb = stage.lb_studio_timecode
        assert lb.isVisible()
        assert lb.width() >= lb.sizeHint().width()

        # 3) _EthogramPaletteDelegate formats col 6 Modifiers cleanly without raw dict repr (raw item text preserved)
        tw = win.twEthogram
        assert tw.item(0, 6).text().startswith("{")
        opt_mod, opt_empty = QStyleOptionViewItem(), QStyleOptionViewItem()
        tw.itemDelegate().initStyleOption(opt_mod, tw.model().index(0, 6))
        tw.itemDelegate().initStyleOption(opt_empty, tw.model().index(1, 6))
        assert opt_mod.text == "Intensity"
        assert "{" not in opt_mod.text
        assert opt_empty.text == ""
    finally:
        _teardown(qapp, win)
