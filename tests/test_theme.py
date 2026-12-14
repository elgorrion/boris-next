"""Tests for Wave 6 Step 18: Live OS Light/Dark/High-Contrast design system, typography, and DPI geometry."""

from __future__ import annotations

import copy
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from decimal import Decimal as dec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QIcon, QImage, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QWidget,
)

from boris import config as cfg
from boris import config_file, core, event_store, events_table_model, gui_utilities, observation_operations, preferences, theme
from boris.timeline_widget import TimelineWidget


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    theme.apply_theme(app, "light")


@pytest.fixture(autouse=True)
def _restore_theme_state(qapp):
    orig_font = QFont(qapp.font())
    yield
    qapp.setFont(orig_font)
    theme._ACTIVE_MODE = None
    theme._SYSTEM_FALLBACK = None
    theme.apply_theme(qapp, "light")


def _mean_luminance(img: QImage) -> float:
    rgba = img.convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = rgba.width(), rgba.height()
    assert w > 0 and h > 0
    buf = bytes(rgba.constBits())
    step = max(1, (w * h) // 4096)
    total = count = 0
    for idx in range(0, w * h, step):
        off = idx * 4
        total += 0.2126 * buf[off] + 0.7152 * buf[off + 1] + 0.0722 * buf[off + 2]
        count += 1
    return total / max(1, count)


def _pixel_variance(img: QImage) -> float:
    rgba = img.convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = rgba.width(), rgba.height()
    buf = bytes(rgba.constBits())
    step = max(1, (w * h) // 2048)
    lums = [0.2126 * buf[i * 4] + 0.7152 * buf[i * 4 + 1] + 0.0722 * buf[i * 4 + 2] for i in range(0, w * h, step)]
    mean = sum(lums) / max(1, len(lums))
    return sum((v - mean) ** 2 for v in lums) / max(1, len(lums))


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


def test_wcag_aa_and_high_contrast_token_ratios():
    assert theme.contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0, abs=0.05)
    assert theme.contrast_ratio("#777777", "#777777") == pytest.approx(1.0, abs=0.01)

    required_keys = {
        "bg", "surface", "surface_alt", "text", "text_muted", "border", "accent", "accent_fg",
        "selection_bg", "selection_fg", "start_badge_bg", "start_badge_fg", "stop_badge_bg", "stop_badge_fg", "focus_ring",
    }
    pairs = (
        ("text", "bg"), ("text", "surface"), ("text", "surface_alt"),
        ("text_muted", "bg"), ("text_muted", "surface"), ("text_muted", "surface_alt"),
        ("accent_fg", "accent"), ("selection_fg", "selection_bg"),
        ("start_badge_fg", "start_badge_bg"), ("stop_badge_fg", "stop_badge_bg"),
        ("accent", "surface"), ("focus_ring", "surface"), ("focus_ring", "bg"),
    )
    for mode, tokens in theme.THEME_TOKENS.items():
        assert required_keys.issubset(tokens.keys())
        min_ratio = 7.0 if mode == "high_contrast" else 4.5
        for fg, bg in pairs:
            ratio = theme.contrast_ratio(tokens[fg], tokens[bg])
            assert ratio >= min_ratio, f"{mode}: {fg}({tokens[fg]}) on {bg}({tokens[bg]}) ratio={ratio:.2f} < {min_ratio}"


def test_live_os_theme_tracking_reentrancy_and_manual_override(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    win = core.MainWindow("", no_first_launch_dialog=True)
    try:
        # Attach mock player dock, active states, and live TimelineWidget to verify full refresh fan-out
        mute_act_muted = Mock()
        mute_act_unmuted = Mock()
        win.dw_player = [
            SimpleNamespace(mute_action=mute_act_muted, player=SimpleNamespace(mute=True)),
            SimpleNamespace(mute_action=mute_act_unmuted, player=SimpleNamespace(mute=False)),
        ]
        win.observationId = "obs1"
        win.currentSubject = "Alice"
        win.subject_name_index = {"Alice": "0"}
        win.currentStates = {"0": ["Walk (fast)"]}
        win.actionPlay.setText("Pause")
        win.plot_events = TimelineWidget()
        timeline_updates: list[int] = []
        orig_update = win.plot_events.update
        win.plot_events.update = lambda: (timeline_updates.append(1), orig_update())

        # Start in 'system' mode with simulated OS Light -> Dark -> Light transitions
        win.config_param[cfg.UI_THEME] = "system"
        scheme_box = [Qt.ColorScheme.Light]
        hints = QApplication.styleHints()

        with patch.object(hints, "colorScheme", side_effect=lambda: scheme_box[0]):
            assert theme.apply_theme(win, "system") == "light"
            assert win._active_theme == "light"
            assert gui_utilities.theme_mode(win) == "light"

            # Re-entrancy guard: calling apply_theme while _applying_theme is True must be a no-op
            apply_calls = 0
            real_build_qss = theme.build_stylesheet

            def _counting_qss(mode: str) -> str:
                nonlocal apply_calls
                apply_calls += 1
                # Simulate Qt firing ThemeChange + PaletteChange synchronously mid-apply
                QApplication.sendEvent(win, QEvent(QEvent.Type.ThemeChange))
                QApplication.sendEvent(win, QEvent(QEvent.Type.PaletteChange))
                return real_build_qss(mode)

            with patch.object(theme, "build_stylesheet", side_effect=_counting_qss):
                scheme_box[0] = Qt.ColorScheme.Dark
                hints.colorSchemeChanged.emit(Qt.ColorScheme.Dark)
                assert win._active_theme == "dark"
                assert apply_calls == 1, f"Expected single non-reentrant apply, got {apply_calls}"

            assert gui_utilities.theme_mode(win) == "dark"
            assert theme.THEME_TOKENS["dark"]["bg"] in qapp.styleSheet()
            assert theme.THEME_TOKENS["dark"]["start_badge_bg"] in win.lbCurrentStates.text()
            assert "Walk (fast)" in win.lbCurrentStates.text()
            assert mute_act_muted.setIcon.called and mute_act_unmuted.setIcon.called
            assert len(timeline_updates) >= 1

            # Switch back to Light via ThemeChange event
            scheme_box[0] = Qt.ColorScheme.Light
            QApplication.sendEvent(win, QEvent(QEvent.Type.ThemeChange))
            assert win._active_theme == "light"
            assert gui_utilities.theme_mode(win) == "light"

            # Manual overrides stay locked despite OS colorSchemeChanged / ThemeChange
            for manual, expected_icon_mode in (("dark", "dark"), ("high_contrast", "dark"), ("light", "light")):
                win.config_param[cfg.UI_THEME] = manual
                assert theme.apply_theme(win, manual) == manual
                assert gui_utilities.theme_mode(win) == expected_icon_mode
                scheme_box[0] = Qt.ColorScheme.Light if manual != "light" else Qt.ColorScheme.Dark
                hints.colorSchemeChanged.emit(scheme_box[0])
                QApplication.sendEvent(win, QEvent(QEvent.Type.ThemeChange))
                assert win._active_theme == manual

        # Fallback when colorScheme() is Unknown uses palette lightness
        dark_pal = QPalette()
        dark_pal.setColor(QPalette.ColorRole.Window, QColor("#111111"))
        light_pal = QPalette()
        light_pal.setColor(QPalette.ColorRole.Window, QColor("#f0f0f0"))
        assert theme.resolve_theme("system", color_scheme=Qt.ColorScheme.Unknown, palette=dark_pal) == "dark"
        assert theme.resolve_theme("system", color_scheme=Qt.ColorScheme.Unknown, palette=light_pal) == "light"
    finally:
        _teardown_window(qapp, win)


def test_config_file_persistence_and_preferences_selector_binding(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    win = core.MainWindow("", no_first_launch_dialog=True)
    try:
        # Default preference is 'system'
        assert win.config_param[cfg.UI_THEME] == "system"

        # Round-trip each valid preference through config_file.save + config_file.read
        for pref in ("dark", "high_contrast", "light", "system"):
            win.config_param[cfg.UI_THEME] = pref
            config_file.save(win)
            win.config_param = {}
            config_file.read(win)
            assert win.config_param[cfg.UI_THEME] == pref

        # Preferences dialog exposes all 4 Theme options and applies live on accept
        dlg = preferences.Preferences()
        try:
            options = [(dlg.cb_ui_theme.itemData(i), dlg.cb_ui_theme.itemText(i)) for i in range(dlg.cb_ui_theme.count())]
            assert options == list(theme.THEME_OPTIONS)
        finally:
            dlg.close()
            dlg.deleteLater()

        win.config_param[cfg.UI_THEME] = "light"
        theme.apply_theme(win, "light")
        orig_cls = preferences.Preferences

        class _AcceptingPrefs(orig_cls):
            def exec(self):
                assert self.cb_ui_theme.currentData() == "light"
                idx = self.cb_ui_theme.findData("high_contrast")
                assert idx >= 0
                self.cb_ui_theme.setCurrentIndex(idx)
                return True

        monkeypatch.setattr(preferences, "Preferences", _AcceptingPrefs)
        monkeypatch.setattr(preferences.plugins, "load_plugins", lambda _w: None)
        monkeypatch.setattr(preferences.plugins, "add_plugins_to_menu", lambda _w: None)
        preferences.preferences(win)

        assert win.config_param[cfg.UI_THEME] == "high_contrast"
        assert win._active_theme == "high_contrast"
        assert gui_utilities.theme_mode(win) == "dark"

        # Confirm persisted to .boris
        win.config_param = {}
        config_file.read(win)
        assert win.config_param[cfg.UI_THEME] == "high_contrast"
    finally:
        _teardown_window(qapp, win)


def test_tabular_monospace_font_events_model_and_timeline_themes(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    win = core.MainWindow("", no_first_launch_dialog=True)
    try:
        # MainWindow init applies tabular monospace font to lb_current_media_time
        f_init = win.lb_current_media_time.font()
        assert f_init.fixedPitch() is True
        assert f_init.styleHint() == QFont.StyleHint.Monospace

        # Live observation init preserves tabular monospace at 48pt
        pj = copy.deepcopy(cfg.EMPTY_PROJECT)
        pj[cfg.OBSERVATIONS]["live1"] = {
            cfg.TYPE: cfg.LIVE, "date": "2026-12-14T00:00:00", cfg.DESCRIPTION: "", cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: [], cfg.OBSERVATION_TIME_INTERVAL: [0, 0], cfg.INDEPENDENT_VARIABLES: {},
        }
        win.load_project("live.boris", False, pj)
        win.observationId = "live1"
        observation_operations.initialize_new_live_observation(win)
        f_live = win.lb_current_media_time.font()
        assert f_live.fixedPitch() is True and f_live.pointSize() == 48
        # Live theme switch preserves 48pt tabular monospace font
        theme.apply_theme(win, "dark")
        f_live_after = win.lb_current_media_time.font()
        assert f_live_after.fixedPitch() is True and f_live_after.pointSize() == 48
    finally:
        _teardown_window(qapp, win)

    # EventsTableModel: cached tabular font on time & frame_index + WCAG AA START/STOP brushes
    media_events = [
        [dec("1.000"), "Alice", "Rest", "", "start-row", 24],
        [dec("2.000"), "Alice", "Call", "", "point-row", 48],
        [dec("3.500"), "Alice", "Rest", "", "stop-row", 84],
    ]
    store = event_store.EventStore(media_events, cfg.MEDIA)
    model = events_table_model.EventsTableModel()
    try:
        header = [f.capitalize() for f in cfg.TW_EVENTS_FIELDS[cfg.MEDIA]]
        model.bind(store, header=header, time_format=cfg.S, observation_type=cfg.MEDIA, state_codes=("Rest",))
        time_col = cfg.TW_OBS_FIELD[cfg.MEDIA]["time"]
        frame_col = cfg.TW_OBS_FIELD[cfg.MEDIA][cfg.FRAME_INDEX]
        subj_col = cfg.TW_OBS_FIELD[cfg.MEDIA]["subject"]
        type_col = cfg.TW_OBS_FIELD[cfg.MEDIA]["type"]

        f_time = model.data(model.index(0, time_col), Qt.ItemDataRole.FontRole)
        f_frame = model.data(model.index(0, frame_col), Qt.ItemDataRole.FontRole)
        assert isinstance(f_time, QFont) and f_time.fixedPitch() is True
        assert f_frame is f_time  # cached singleton: zero per-cell allocation
        assert model.data(model.index(0, subj_col), Qt.ItemDataRole.FontRole) is None

        for mode in ("light", "dark", "high_contrast"):
            theme.apply_theme(qapp, mode)
            start_bg = model.data(model.index(0, type_col), Qt.ItemDataRole.BackgroundRole)
            start_fg = model.data(model.index(0, type_col), Qt.ItemDataRole.ForegroundRole)
            stop_bg = model.data(model.index(2, type_col), Qt.ItemDataRole.BackgroundRole)
            stop_fg = model.data(model.index(2, type_col), Qt.ItemDataRole.ForegroundRole)
            assert isinstance(start_bg, QBrush) and isinstance(start_fg, QBrush)
            assert isinstance(stop_bg, QBrush) and isinstance(stop_fg, QBrush)
            assert start_bg.color().name().lower() == theme.THEME_TOKENS[mode]["start_badge_bg"]
            assert start_fg.color().name().lower() == theme.THEME_TOKENS[mode]["start_badge_fg"]
            assert stop_bg.color().name().lower() == theme.THEME_TOKENS[mode]["stop_badge_bg"]
            assert stop_fg.color().name().lower() == theme.THEME_TOKENS[mode]["stop_badge_fg"]
            assert model.data(model.index(1, type_col), Qt.ItemDataRole.BackgroundRole) is None
            assert model.data(model.index(1, type_col), Qt.ItemDataRole.ForegroundRole) is None
    finally:
        model.detach()
        store.detach()
        model.deleteLater()

    # TimelineWidget renders cleanly across Light, Dark, High-Contrast with distinct luminance
    tl_store = event_store.EventStore(
        [[dec("5.000"), "A", "Rest", "", ""], [dec("15.000"), "A", "Rest", "", ""], [dec("20.000"), "A", "Call", "", ""]],
        cfg.MEDIA,
    )
    tl = TimelineWidget()
    tl.resize(640, 220)
    tl.state_events_list = ["Rest"]
    tl.set_event_store(tl_store)
    tl.set_audio_peaks([-0.6, -0.3, -0.8], [0.6, 0.4, 0.9], duration_s=30.0, media_path="a.mp4")
    tl.set_view_range(0.0, 30.0)
    lums: dict[str, float] = {}
    try:
        for mode in ("light", "dark", "high_contrast"):
            theme.apply_theme(qapp, mode)
            tl.setPalette(theme.build_palette(mode))
            img = QImage(640, 220, QImage.Format.Format_ARGB32)
            tl.render(img)
            assert _pixel_variance(img) > 5.0
            lums[mode] = _mean_luminance(img)
        assert lums["light"] > lums["dark"] + 40.0
        assert lums["light"] > lums["high_contrast"] + 40.0
    finally:
        tl.close()
        tl.deleteLater()
        tl_store.detach()


def _assert_no_clipped_controls(root: QWidget, context: str) -> None:
    checked = 0
    for w in root.findChildren(QWidget):
        if not w.isVisible() or w.width() == 0 or w.height() == 0:
            continue
        if isinstance(w, (QPushButton, QComboBox, QSpinBox, QLineEdit, QLabel)):
            min_hint = w.minimumSizeHint()
            if min_hint.isValid():
                assert w.width() >= min_hint.width(), f"{context}: {w.objectName() or type(w).__name__} w={w.width()} < min={min_hint.width()}"
                assert w.height() >= min_hint.height(), f"{context}: {w.objectName() or type(w).__name__} h={w.height()} < min={min_hint.height()}"
            fm = QFontMetrics(w.font())
            if isinstance(w, QPushButton) and w.text():
                txt = w.text().replace("&", "")
                assert w.height() >= fm.height(), f"{context}: button {txt!r} h={w.height()} < fm={fm.height()}"
                assert w.width() >= fm.horizontalAdvance(txt), f"{context}: button {txt!r} w={w.width()} < text_w={fm.horizontalAdvance(txt)}"
                checked += 1
            elif isinstance(w, QLabel) and w.text() and not w.wordWrap() and "<" not in w.text():
                assert w.contentsRect().height() >= fm.height() - 1, f"{context}: label {w.text()!r} h={w.contentsRect().height()} < fm={fm.height()}"
                checked += 1
            elif isinstance(w, (QComboBox, QSpinBox, QLineEdit)):
                assert w.height() >= fm.height(), f"{context}: input {w.objectName()} h={w.height()} < fm={fm.height()}"
                checked += 1
    assert checked > 0, f"{context}: expected visible controls to verify"


def _run_real_dpi_screenshot_check(dpi_scale: float, out_dir: str) -> None:
    """Run inside a fresh subprocess with QT_SCALE_FACTOR=dpi_scale to test real Qt HiDPI rendering."""
    app = QApplication.instance() or QApplication([])
    out_path = Path(out_dir)
    win = core.MainWindow("", no_first_launch_dialog=True)
    prefs = preferences.Preferences()
    try:
        for w in (win.w_obs_info, win.dwEvents, win.dwEthogram, win.dwSubjects, win.dw_info):
            w.setVisible(True)
        win.lb_current_media_time.setText("00:12:34.567")
        win.lbCurrentStates.setText(theme.format_state_badges_html(["Walk", "Groom"], "light"))
        win.lb_obs_time_interval.setText("00:00:00 - 01:00:00")
        win.lbTimeOffset.setText("Offset: 0.000 s")

        mw_hint = win.minimumSizeHint()
        win.resize(max(1280, mw_hint.width() + 40), max(800, mw_hint.height() + 40))
        win.show()

        prefs.tabWidget.setCurrentWidget(prefs.tab_interface)
        pf_hint = prefs.minimumSizeHint()
        prefs.resize(max(760, pf_hint.width() + 40), max(520, pf_hint.height() + 40))
        prefs.show()
        app.processEvents()

        mw_lums: dict[str, float] = {}
        pf_lums: dict[str, float] = {}
        pct = round(dpi_scale * 100)
        for mode in ("light", "dark", "high_contrast"):
            assert theme.apply_theme(win, mode) == mode
            win.lbCurrentStates.setText(theme.format_state_badges_html(["Walk", "Groom"], mode))
            app.processEvents()

            for name, widget, store_lums in (("mainwindow", win, mw_lums), ("preferences", prefs, pf_lums)):
                assert widget.devicePixelRatioF() == pytest.approx(dpi_scale), (
                    f"{name} ({mode}): expected widget DPR {dpi_scale}, got {widget.devicePixelRatioF()}"
                )
                pm = widget.grab()
                assert pm.devicePixelRatioF() == pytest.approx(dpi_scale), (
                    f"{name} ({mode}): expected pixmap DPR {dpi_scale}, got {pm.devicePixelRatioF()}"
                )
                out_png = out_path / f"{name}_{mode}_{pct}pct.png"
                assert pm.save(str(out_png), "PNG") and out_png.stat().st_size > 0
                img = pm.toImage()
                assert _pixel_variance(img) > 1.0, f"{name} ({mode}, {dpi_scale}x) rendered blank"
                store_lums[mode] = _mean_luminance(img)
                _assert_no_clipped_controls(widget, f"{name}[{mode}@{pct}%]")

        assert mw_lums["light"] > mw_lums["dark"] + 40.0, f"MainWindow luminance delta too small: {mw_lums}"
        assert pf_lums["light"] > pf_lums["dark"] + 40.0, f"Preferences luminance delta too small: {pf_lums}"
        assert mw_lums["light"] > mw_lums["high_contrast"] + 40.0
        assert pf_lums["light"] > pf_lums["high_contrast"] + 40.0
    finally:
        prefs.close()
        prefs.deleteLater()
        _teardown_window(app, win)


@pytest.mark.parametrize("dpi_scale", [1.0, 1.5, 2.0])
def test_headless_screenshots_luminance_and_zero_clipping_across_dpi_and_themes(tmp_path: Path, dpi_scale: float):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QT_SCALE_FACTOR"] = str(dpi_scale)
    env["HOME"] = str(tmp_path)
    env["XDG_CONFIG_HOME"] = str(tmp_path)
    code = (
        f"from tests.test_theme import _run_real_dpi_screenshot_check; "
        f"_run_real_dpi_screenshot_check({dpi_scale!r}, {str(tmp_path)!r})"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Real HiDPI ({dpi_scale}x) check failed:\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    pct = round(dpi_scale * 100)
    for name in ("mainwindow", "preferences"):
        for mode in ("light", "dark", "high_contrast"):
            out_png = tmp_path / f"{name}_{mode}_{pct}pct.png"
            assert out_png.is_file() and out_png.stat().st_size > 0


def _painted_ink_stats(icon: QIcon, size: int = 24) -> tuple[int, float]:
    """Return (painted_pixel_count, alpha_weighted_mean_luminance) for a rendered QIcon."""
    pm = icon.pixmap(size, size)
    assert not pm.isNull() and pm.width() == size and pm.height() == size
    rgba = pm.convertToFormat(QImage.Format.Format_RGBA8888) if isinstance(pm, QImage) else pm.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    buf = bytes(rgba.constBits())
    painted = 0
    lum_sum = alpha_sum = 0.0
    for off in range(0, len(buf), 4):
        a = buf[off + 3]
        if a > 16:
            painted += 1
            lum_sum += (0.2126 * buf[off] + 0.7152 * buf[off + 1] + 0.0722 * buf[off + 2]) * a
            alpha_sum += a
    return painted, (lum_sum / alpha_sum if alpha_sum > 0 else -1.0)


def test_lucide_icon_resources_render_and_contrast_across_all_aliases(qapp):
    boris_dir = Path(core.__file__).resolve().parent
    qrc_path = boris_dir / "core.qrc"
    assert (boris_dir / "icons" / "lucide" / "LICENSE").is_file()
    assert not (boris_dir / "icons" / "fontawesome_free").exists()

    root = ET.parse(qrc_path).getroot()
    non_icon_aliases = {"small_logo", "logo", "boris_unito", "dbios_unito", "splash", "beep", "key_sound"}
    alias_files: dict[str, str] = {}
    bases: set[str] = set()
    for elem in root.findall(".//file"):
        alias = elem.attrib["alias"]
        rel = (elem.text or "").strip()
        if alias in non_icon_aliases:
            continue
        assert rel.startswith("icons/lucide/") and rel.endswith(".svg"), f"Unexpected icon path: {alias} -> {rel}"
        svg_root = ET.parse(boris_dir / rel).getroot()
        assert svg_root.attrib.get("viewBox") == "0 0 24 24", rel
        assert svg_root.attrib.get("stroke-width") == "1.75", rel
        assert svg_root.attrib.get("stroke-linecap") == "round", rel
        assert svg_root.attrib.get("stroke-linejoin") == "round", rel
        alias_files[alias] = rel
        assert alias.endswith(("_light", "_dark")), f"Icon alias missing mode suffix: {alias}"
        bases.add(alias.rsplit("_", 1)[0])

    assert len(bases) >= 47
    # Preserve BORIS mute semantics: volume_off is muted (volume-x), volume_xmark is audible (volume-2)
    assert alias_files["volume_off_light"] == "icons/lucide/volume-x_light.svg"
    assert alias_files["volume_xmark_light"] == "icons/lucide/volume-2_light.svg"

    for base in sorted(bases):
        assert f"{base}_light" in alias_files and f"{base}_dark" in alias_files, f"Incomplete light/dark pair for {base}"
        light_icon = QIcon(f":/{base}_light")
        dark_icon = QIcon(f":/{base}_dark")
        assert not light_icon.isNull(), f":/{base}_light is null"
        assert not dark_icon.isNull(), f":/{base}_dark is null"

        light_px, light_lum = _painted_ink_stats(light_icon, 24)
        dark_px, dark_lum = _painted_ink_stats(dark_icon, 24)
        assert light_px >= 12, f":/{base}_light rendered too few pixels ({light_px})"
        assert dark_px >= 12, f":/{base}_dark rendered too few pixels ({dark_px})"
        assert light_lum < 80.0, f":/{base}_light should use dark ink, got lum={light_lum:.1f}"
        assert dark_lum > 200.0, f":/{base}_dark should use light ink, got lum={dark_lum:.1f}"


def test_mainwindow_icons_applied_and_refreshed_across_themes(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    win = core.MainWindow("", no_first_launch_dialog=True)
    try:
        checked_attrs = (
            "action_obs_list", "actionPlay", "actionPreferences", "actionNew_project", "actionOpen_project",
            "actionSave_project", "actionEdit_project", "actionQuit", "actionNew_observation",
            "actionOpen_observation", "actionAdd_event", "actionDelete_selected_events", "actionUndo",
            "actionRedo", "actionShow_the_sound_waveform", "actionShow_spectrogram", "menuWorkspace",
            "actionRelinkMissingMedia", "actionCommandPalette", "btn_unpaired_states",
            "actionUser_guide", "actionAbout",
        )
        for attr in checked_attrs:
            assert not getattr(win, attr).icon().isNull(), f"{attr} missing icon at startup"
        for mode, expect_dark_ink in (("light", True), ("dark", False), ("high_contrast", False)):
            assert theme.apply_theme(win, mode) == mode
            for attr in checked_attrs:
                target = getattr(win, attr)
                icon = target.icon()
                assert not icon.isNull(), f"{attr} has null icon in {mode} mode"
                px, lum = _painted_ink_stats(icon, 24)
                assert px >= 12, f"{attr} icon blank in {mode} mode"
                if expect_dark_ink:
                    assert lum < 80.0, f"{attr} expected dark ink in {mode}, got {lum:.1f}"
                else:
                    assert lum > 200.0, f"{attr} expected light ink in {mode}, got {lum:.1f}"
    finally:
        _teardown_window(qapp, win)
