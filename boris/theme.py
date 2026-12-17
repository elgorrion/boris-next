# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Token-based Light, Dark, and High-Contrast theme engine and tabular typography."""

from __future__ import annotations

import contextlib
import html
import weakref
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QFont, QFontDatabase, QGuiApplication, QIcon, QPalette
from PySide6.QtWidgets import QApplication

from . import config as cfg

THEME_OPTIONS: tuple[tuple[str, str], ...] = (("system", "System"), ("light", "Light"), ("dark", "Dark"), ("high_contrast", "High Contrast"))
THEME_PREFERENCES: tuple[str, ...] = tuple(k for k, _ in THEME_OPTIONS)
_KEYS = ("bg", "surface", "surface_alt", "text", "text_muted", "border", "accent", "accent_fg", "selection_bg", "selection_fg", "start_badge_bg", "start_badge_fg", "stop_badge_bg", "stop_badge_fg", "focus_ring", "amber_bg", "amber_fg")
THEME_TOKENS: dict[str, dict[str, str]] = {
    "light": dict(zip(_KEYS, ("#f5f7fa", "#ffffff", "#edf0f5", "#161a20", "#4b5563", "#c5ccd6", "#1d4ed8", "#ffffff", "#1d4ed8", "#ffffff", "#dcfce7", "#14532d", "#fee2e2", "#7f1d1d", "#1d4ed8", "#fef3c7", "#78350f"))),
    "dark": dict(zip(_KEYS, ("#14181f", "#1c222d", "#242b38", "#f1f5f9", "#9ca7b8", "#3b4659", "#60a5fa", "#0b1120", "#1d4ed8", "#ffffff", "#123524", "#86efac", "#451418", "#fca5a5", "#60a5fa", "#451a03", "#fde68a"))),
    "high_contrast": dict(zip(_KEYS, ("#000000", "#0a0a0a", "#171717", "#ffffff", "#d4d4d8", "#facc15", "#fde047", "#000000", "#fde047", "#000000", "#052e16", "#86efac", "#450a0a", "#fecaca", "#38bdf8", "#000000", "#fde047"))),
}
_ACTIVE_MODE = _SYSTEM_FALLBACK = _TABULAR_FONT = None
_APPLYING_THEME = _FONTS_LOADED = False
_LOADED_FONT_FAMILIES: set[str] = set()
UI_FONT_FAMILY, CONDENSED_FONT_FAMILY, MONO_FONT_FAMILY = "Fira Sans", "Fira Sans Condensed", "Fira Mono"
_CACHE: dict[tuple[str, str], Any] = {}
_TAB_COLORS: dict[str, str] = {
    "tab:blue": "#1f77b4", "tab:orange": "#ff7f0e", "tab:green": "#2ca02c", "tab:red": "#d62728", "tab:purple": "#9467bd",
    "tab:brown": "#8c564b", "tab:pink": "#e377c2", "tab:gray": "#7f7f7f", "tab:olive": "#bcbd22", "tab:cyan": "#17becf",
}


def resolve_qt_color(raw: str) -> QColor:
    """Resolve a hex, CSS/SVG color name, or matplotlib 'tab:*' name into a QColor."""
    s = str(raw or "").strip()
    return QColor(_TAB_COLORS.get(s.lower(), s)) if s else QColor()
_QSS = (
    "QMainWindow,QDialog,QWidget{{background-color:{bg};color:{text};}}QLabel{{background-color:transparent;color:{text};}}"
    "QDockWidget::title{{background-color:{surface_alt};color:{text};padding:4px 8px;border-bottom:{bw} solid {border};}}"
    "QToolBar,QMenuBar{{background-color:{surface};color:{text};border-bottom:{bw} solid {border};spacing:4px;padding:2px 4px;}}QMenuBar::item{{padding:4px 8px;background:transparent;}}"
    "QMenuBar::item:selected,QMenu::item:selected{{background-color:{selection_bg};color:{selection_fg};}}QMenu{{background-color:{surface};color:{text};border:{bw} solid {border};padding:2px;}}QMenu::item{{padding:4px 16px;}}QMenu::item:disabled{{color:{text_muted};background-color:transparent;}}"
    "QToolButton:disabled{{color:{text_muted};}}"
    "QTableView,QTableWidget,QListWidget,QPlainTextEdit,QTextEdit{{background-color:{surface};alternate-background-color:{surface_alt};color:{text};gridline-color:{border};border:{bw} solid {border};selection-background-color:{selection_bg};selection-color:{selection_fg};}}"
    "QHeaderView::section{{background-color:{surface_alt};color:{text};padding:3px 6px;border:none;border-right:{bw} solid {border};border-bottom:{bw} solid {border};}}"
    "QLineEdit,QComboBox,QSpinBox,QDoubleSpinBox{{background-color:{surface};color:{text};border:{bw} solid {border};border-radius:3px;padding:2px 6px;selection-background-color:{selection_bg};selection-color:{selection_fg};}}"
    "QLineEdit:focus,QComboBox:focus,QSpinBox:focus,QDoubleSpinBox:focus,QPushButton:focus{{border:2px solid {focus_ring};}}QComboBox QAbstractItemView{{background-color:{surface};color:{text};selection-background-color:{selection_bg};selection-color:{selection_fg};}}"
    "QPushButton{{background-color:{surface_alt};color:{text};border:{bw} solid {border};border-radius:3px;padding:3px 10px;}}QPushButton:hover{{border-color:{accent};}}QPushButton:pressed{{background-color:{accent};color:{accent_fg};}}QPushButton:disabled{{color:{text_muted};}}"
    "QPushButton#exclChip{{background-color:{surface};color:{text};border:{bw} solid {border};border-radius:10px;padding:2px 8px;}}QPushButton#exclChip:hover{{border-color:{accent};}}QPushButton#exclChip:checked{{background-color:{accent};color:{accent_fg};border:2px solid {accent};font-weight:600;}}"
    "QTabWidget::pane{{border:{bw} solid {border};background-color:{bg};}}QTabBar::tab{{background-color:{surface_alt};color:{text_muted};border:{bw} solid {border};padding:4px 10px;margin-right:2px;}}QTabBar::tab:selected{{background-color:{surface};color:{text};border-bottom:2px solid {accent};}}"
    "QScrollBar:vertical{{background:{bg};width:12px;margin:0;}}QScrollBar:horizontal{{background:{bg};height:12px;margin:0;}}QScrollBar::handle:vertical,QScrollBar::handle:horizontal{{background:{border};border-radius:4px;min-height:24px;min-width:24px;}}QScrollBar::handle:hover{{background:{text_muted};}}QScrollBar::add-line,QScrollBar::sub-line{{width:0;height:0;}}"
    "QStatusBar{{background-color:{surface};color:{text};border-top:{bw} solid {border};}}QSplitter::handle{{background-color:{border};width:4px;height:4px;}}"
    "#studioWelcome,#studioHub{{background-color:{bg};}}"
    "#studioWelcomeCard,#studioLiveStage{{background-color:{surface};border:{bw} solid {border};border-radius:10px;}}"
    "#studioWelcomePrimary{{background-color:{accent};color:{accent_fg};border:{bw} solid {accent};border-radius:5px;padding:7px 16px;font-weight:600;}}"
    "#studioWelcomeSecondary{{background-color:{surface_alt};color:{text};border:{bw} solid {border};border-radius:5px;padding:7px 16px;font-weight:600;}}"
    "#studioHubBanner{{background-color:{stop_badge_bg};color:{stop_badge_fg};border:{bw} solid {border};border-radius:6px;padding:6px 10px;}}"
    "#studioMediaStage,#studioImageStage{{background-color:#0c0f0e;border:1px solid #1f2937;border-radius:4px;}}"
    "#studioTransportBar,#studioImagesBar{{background-color:{surface};border-top:{bw} solid {border};}}"
    "#studioTimecode{{padding:0 4px;}}"
    "#studioTransportBar QToolButton,#studioTransportBar QPushButton,#studioImagesBar QPushButton{{background-color:{surface_alt};color:{text};border:{bw} solid {border};border-radius:4px;padding:2px 6px;}}"
    "#studioTransportBar QToolButton:hover,#studioTransportBar QPushButton:hover,#studioImagesBar QPushButton:hover{{border-color:{accent};}}"
    "#studioTransportBar QToolButton:checked,#studioTransportBar QPushButton:checked{{background-color:{accent};color:{accent_fg};border-color:{accent};}}"
    "#studioSavePill{{background-color:{surface_alt};color:{text_muted};border:{bw} solid {border};border-radius:10px;padding:2px 10px;font-size:11px;font-weight:600;}}"
    '#studioSavePill[saveState="saved"]{{background-color:{start_badge_bg};color:{start_badge_fg};}}'
    '#studioSavePill[saveState="unsaved"]{{background-color:{surface_alt};color:{text};border-color:{accent};}}'
    '#studioSavePill[saveState="saving"]{{background-color:{surface_alt};color:{accent};border-color:{accent};}}'
    '#studioSavePill[saveState="failed"]{{background-color:{stop_badge_bg};color:{stop_badge_fg};border-color:{stop_badge_fg};}}'
    "#studioBlindPill{{background-color:{accent};color:{accent_fg};border-radius:10px;padding:2px 10px;font-size:11px;font-weight:600;}}"
    "#studioActiveStatesBar{{background-color:{amber_bg};color:{amber_fg};border-top:{bw} solid #f59e0b;border-bottom:{bw} solid #f59e0b;}}"
    "#studioActiveStatesBar QLabel{{color:{amber_fg};font-weight:600;}}"
    "#studioActiveStatesBar QToolButton{{background-color:{surface};color:{text};border:{bw} solid #f59e0b;border-radius:3px;padding:1px 6px;font-weight:600;}}"
    "#codingSubjectBar QToolButton{{background-color:{surface_alt};color:{text};border:{bw} solid {border};border-radius:10px;padding:2px 8px;}}"
    "#codingSubjectBar QToolButton:checked{{background-color:{accent};color:{accent_fg};border-color:{accent};font-weight:600;}}"
    "#codingOpDefCard,#codingEventInspector{{background-color:{surface};border:{bw} solid {border};border-radius:4px;}}"
    "#codingInspectorError{{background-color:{stop_badge_bg};color:{stop_badge_fg};border:{bw} solid {stop_badge_fg};border-radius:3px;padding:2px 6px;}}"
    "#eventsUnpairedPill{{background-color:{amber_bg};color:{amber_fg};border:{bw} solid #f59e0b;border-radius:9px;padding:1px 8px;font-weight:600;}}"
    '#dwEthogram,#dwEvents,#dwSubjects,#dwEthogram QTableWidget,#dwEvents QTableView,#dwSubjects QTableWidget,'
    '#codingPaletteHeader QWidget,#codingEventsHeader QWidget,#codingSubjectBar QToolButton,'
    'QHeaderView::section,QTabBar::tab,QToolBar QToolButton,'
    '#studioTransportBar QToolButton,#studioTransportBar QPushButton,#studioTransportBar QComboBox,#studioImagesBar QPushButton,'
    '#studioActiveStatesBar QLabel,#studioActiveStatesBar QToolButton{{font-family:"{condensed_font}","{ui_font}",sans-serif;}}'
)
def contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """Return WCAG 2.1 contrast ratio between two #RRGGBB colors."""
    def _lum(hx: str) -> float:
        c = hx.lstrip("#")
        lin = [v / 12.92 if (v := int(c[i : i + 2], 16) / 255.0) <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for i in (0, 2, 4)]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    l1, l2 = _lum(fg_hex), _lum(bg_hex)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)
def normalize_preference(preference: str | None) -> str:
    return p if (p := (preference or cfg.UI_THEME_DEFAULT).strip().lower()) in THEME_PREFERENCES else cfg.UI_THEME_DEFAULT
def resolve_theme(preference: str = "system", *, color_scheme: Any = None, palette: QPalette | None = None) -> str:
    """Resolve user preference ('system'|'light'|'dark'|'high_contrast') to an active token palette."""
    if (pref := normalize_preference(preference)) in THEME_TOKENS:
        return pref
    scheme = color_scheme if color_scheme is not None else (h.colorScheme() if (h := QGuiApplication.styleHints()) is not None else None)
    if scheme in (Qt.ColorScheme.Dark, Qt.ColorScheme.Light):
        return "dark" if scheme == Qt.ColorScheme.Dark else "light"
    if palette is None and _SYSTEM_FALLBACK is not None:
        return _SYSTEM_FALLBACK
    ref = palette if palette is not None else (app.palette() if (app := QGuiApplication.instance()) is not None else None)
    return "dark" if (ref is not None and ref.window().color().lightness() < 128) else "light"
def active_theme() -> str:
    return _ACTIVE_MODE if _ACTIVE_MODE is not None else resolve_theme("system")
def icon_theme_mode(resolved_mode: str | None = None) -> str:
    return "dark" if (resolved_mode or active_theme()) in ("dark", "high_contrast") else "light"
def build_stylesheet(resolved_mode: str) -> str:
    m = resolved_mode if resolved_mode in THEME_TOKENS else "light"
    return _QSS.format(bw="2px" if m == "high_contrast" else "1px", condensed_font=CONDENSED_FONT_FAMILY, ui_font=UI_FONT_FAMILY, **THEME_TOKENS[m])
def build_palette(resolved_mode: str) -> QPalette:
    t, pal = THEME_TOKENS[resolved_mode if resolved_mode in THEME_TOKENS else "light"], QPalette()
    for rn, key in (("Window", "bg"), ("WindowText", "text"), ("Base", "surface"), ("AlternateBase", "surface_alt"), ("ToolTipBase", "surface"), ("ToolTipText", "text"), ("Text", "text"), ("Button", "surface"), ("ButtonText", "text"), ("BrightText", "accent_fg"), ("Link", "accent"), ("Highlight", "selection_bg"), ("HighlightedText", "selection_fg"), ("PlaceholderText", "text_muted"), ("Mid", "border"), ("Dark", "border")):
        pal.setColor(getattr(QPalette.ColorRole, rn), QColor(t[key]))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText, QPalette.ColorRole.WindowText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, QColor(t["text_muted"]))
    return pal
def ensure_bundled_fonts() -> set[str]:
    """Load bundled SIL OFL Fira fonts into Qt once a GUI application exists."""
    global _FONTS_LOADED, _TABULAR_FONT
    if _FONTS_LOADED or QGuiApplication.instance() is None:
        return set(_LOADED_FONT_FAMILIES)
    _FONTS_LOADED = True
    if (fonts_dir := Path(__file__).resolve().parent / "fonts").is_dir():
        for ttf in sorted(fonts_dir.glob("*.ttf")):
            if (fid := QFontDatabase.addApplicationFont(str(ttf))) >= 0:
                _LOADED_FONT_FAMILIES.update(QFontDatabase.applicationFontFamilies(fid))
    if MONO_FONT_FAMILY in _LOADED_FONT_FAMILIES:
        _TABULAR_FONT = None
    return set(_LOADED_FONT_FAMILIES)
def tabular_monospace_font(base_font: QFont | None = None, point_size: int | None = None) -> QFont:
    """Return a fixed-pitch monospace QFont suited for aligned numeric timestamps and frame indices."""
    ensure_bundled_fonts()
    font = QFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)) if QGuiApplication.instance() else QFont(base_font or "monospace")
    if MONO_FONT_FAMILY in _LOADED_FONT_FAMILIES:
        font.setFamily(MONO_FONT_FAMILY)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    if point_size is not None or (base_font is not None and base_font.pointSize() > 0):
        font.setPointSize(point_size if point_size is not None else base_font.pointSize())
    return font
def cached_tabular_font() -> QFont:
    global _TABULAR_FONT
    return _TABULAR_FONT if _TABULAR_FONT is not None else (_TABULAR_FONT := tabular_monospace_font())
def state_cell_brush(state: str, *, is_bg: bool, resolved_mode: str | None = None) -> QBrush:
    mode = resolved_mode or active_theme()
    if (b := _CACHE.get(("b", mode))) is None:
        t = THEME_TOKENS[mode if mode in THEME_TOKENS else "light"]
        b = _CACHE[("b", mode)] = tuple(QBrush(QColor(t[k])) for k in ("start_badge_bg", "start_badge_fg", "stop_badge_bg", "stop_badge_fg"))
    return b[(0 if state == cfg.START else 2) + (0 if is_bg else 1)]
def timeline_palette(resolved_mode: str | None = None) -> dict[str, QColor]:
    mode = resolved_mode or active_theme()
    if (pal := _CACHE.get(("t", mode))) is None:
        t = THEME_TOKENS[mode if mode in THEME_TOKENS else "light"]
        pal = _CACHE[("t", mode)] = {k: QColor(t[k]) for k in ("bg", "surface", "surface_alt", "text", "text_muted", "border", "accent", "accent_fg")}
    return pal
def format_state_badges_html(states: list[str] | tuple[str, ...], resolved_mode: str | None = None) -> str:
    """Render active state behaviors as subtle WCAG-AA pill badges for lbCurrentStates."""
    if not states:
        return "Observed behaviors: "
    t = THEME_TOKENS[resolved_mode if resolved_mode in THEME_TOKENS else active_theme()]
    st = f"background-color:{t['start_badge_bg']};color:{t['start_badge_fg']};padding:1px 6px;border-radius:3px;font-weight:600;"
    cleaned = [s[:-3] if (s := str(raw)).endswith(" ()") else s for raw in states]
    return "Observed behaviors: " + " ".join(f'<span style="{st}">{html.escape(label)}</span>' for label in cleaned)

def refresh_window_theme(win: Any, resolved_mode: str) -> None:
    """Refresh icons, player mute buttons, state badges, events view, and timeline on a MainWindow."""
    from . import gui_utilities
    im = icon_theme_mode(resolved_mode)
    gui_utilities.set_icons(win, theme_mode=im)
    if (act := getattr(win, "actionPlay", None)) is not None:
        act.setIcon(QIcon(f":/{'pause' if act.text() == 'Pause' else 'play'}_{im}"))
    for dw in getattr(win, "dw_player", ()) or ():
        if (m := getattr(dw, "mute_action", None)) is not None:
            m.setIcon(QIcon(f":/volume_{'off' if getattr(getattr(dw, 'player', None), 'mute', False) else 'xmark'}_{im}"))
    if hasattr(win, "lbCurrentStates") and getattr(win, "observationId", ""):
        subj = getattr(win, "currentSubject", "")
        win.lbCurrentStates.setText(format_state_badges_html(getattr(win, "currentStates", {}).get(getattr(win, "subject_name_index", {}).get(subj, "") if subj else "", ()), resolved_mode))
    stage = getattr(win, "studio_stage", None)
    for w in (
        getattr(getattr(win, "tv_events", None), "viewport", lambda: None)(),
        getattr(win, "plot_events", None),
        getattr(stage, "live_timeline", None),
        getattr(stage, "media_timeline", None),
    ):
        if w is not None and hasattr(w, "update"):
            w.update()
    if (ci := getattr(win, "coding_inspector", None)) is not None:
        ci.refresh_active_states()
    if stage is not None:
        stage.sync_play_state()
        stage.sync_active_player()
        stage.relayout()
def apply_theme(app_or_win: Any, preference: str = "system", *, palette: QPalette | None = None) -> str:
    """Apply resolved theme palette, QSS, and window icon/widget refreshes with re-entrancy guard."""
    global _ACTIVE_MODE, _APPLYING_THEME, _SYSTEM_FALLBACK
    if _APPLYING_THEME or getattr(app_or_win, "_applying_theme", False):
        return active_theme()
    app = app_or_win if isinstance(app_or_win, QApplication) else QApplication.instance()
    win = None if (app_or_win is None or isinstance(app_or_win, QApplication)) else app_or_win
    if (_SYSTEM_FALLBACK is None and app is not None) or palette is not None:
        _SYSTEM_FALLBACK = "dark" if (palette or app.palette()).window().color().lightness() < 128 else "light"
    resolved, _APPLYING_THEME = resolve_theme(preference, palette=palette), True
    time_lb = getattr(win, "lb_current_media_time", None) if win is not None else None
    time_pt = time_lb.font().pointSize() if time_lb is not None and hasattr(time_lb, "font") else -1
    if win is not None:
        win._applying_theme = True
    try:
        _ACTIVE_MODE = resolved
        if app is not None:
            if UI_FONT_FAMILY in ensure_bundled_fonts() and app.font().family() != UI_FONT_FAMILY:
                f = QFont(app.font())
                f.setFamily(UI_FONT_FAMILY)
                app.setFont(f)
            app.setPalette(build_palette(resolved))
            app.setStyleSheet(build_stylesheet(resolved))
        if win is not None:
            win._active_theme = resolved
            if time_lb is not None and hasattr(time_lb, "setFont"):
                time_lb.setFont(tabular_monospace_font(point_size=time_pt if time_pt > 0 else 15))
            refresh_window_theme(win, resolved)
    finally:
        if win is not None:
            win._applying_theme = False
        _APPLYING_THEME = False
    return resolved
def sync_system_theme(win: Any, *, from_palette_event: bool = False) -> None:
    if getattr(win, "_applying_theme", False) or _APPLYING_THEME or normalize_preference(getattr(win, "config_param", {}).get(cfg.UI_THEME, cfg.UI_THEME_DEFAULT)) != "system":
        return
    pal = QGuiApplication.palette() if from_palette_event else None
    if resolve_theme("system", palette=pal) != getattr(win, "_active_theme", None):
        win._active_theme = apply_theme(win, "system", palette=pal)
def install_os_theme_tracker(win: Any):
    if (hints := QGuiApplication.styleHints()) is None:
        return None
    win_ref, active = weakref.ref(win), [True]
    def _on_scheme(_scheme=None) -> None:
        if (w := win_ref()) is not None:
            sync_system_theme(w)
    def _disconnect(*_args) -> None:
        if active[0]:
            active[0] = False
            with contextlib.suppress(RuntimeError, TypeError):
                hints.colorSchemeChanged.disconnect(_on_scheme)
    hints.colorSchemeChanged.connect(_on_scheme)
    win.destroyed.connect(_disconnect)
    return _disconnect
