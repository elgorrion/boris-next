# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Native Qt6 workspace presets, command palette, inline event filter, drop handler, and unpaired-state navigation."""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections.abc import Callable
from decimal import Decimal as dec
from decimal import InvalidOperation
from pathlib import Path
from typing import Any

from PySide6 import QtWidgets as qtw
from PySide6.QtCore import QByteArray, QEvent, Qt
from PySide6.QtGui import QAction, QKeySequence, QShortcut

from . import config as cfg
from . import gui_utilities, menu_options
from . import utilities as util
from .select_modifiers import ModifierPopover, active_popover, format_selected_modifiers  # noqa: F401

logger = logging.getLogger(__name__)
WORKSPACE_PRESETS = ("coding", "multi_cam", "bioacoustics", "review")
WORKSPACE_PRESET_LABELS = {"coding": "Coding", "multi_cam": "Multi-Cam", "bioacoustics": "Bioacoustics", "review": "Review"}
PROJECT_SUFFIXES = (".boris", ".boris.gz")
MEDIA_SUFFIXES = (
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".mpg", ".mpeg", ".wmv", ".flv", ".mts", ".m2ts", ".ts", ".ogv", ".3gp",
    ".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".opus", ".wma",
)
_TS_RE = re.compile(r"^(?:(?:go\s+to\s+|t\s+|@))?(\d+):(\d{1,2})(?::(\d{1,2}(?:\.\d+)?))?(?:\.(\d+))?$")
_SEC_RE = re.compile(r"^(?:(?:go\s+to\s+|t\s+|@))?(\d+(?:\.\d+)?)\s*s?$")
_TEXT_INPUTS = (qtw.QLineEdit, qtw.QTextEdit, qtw.QPlainTextEdit, qtw.QAbstractSpinBox)
_L, _R, _T, _B = (
    Qt.DockWidgetArea.LeftDockWidgetArea, Qt.DockWidgetArea.RightDockWidgetArea,
    Qt.DockWidgetArea.TopDockWidgetArea, Qt.DockWidgetArea.BottomDockWidgetArea,
)
_H, _V = Qt.Orientation.Horizontal, Qt.Orientation.Vertical


def _dock(win, w: qtw.QDockWidget | None, area: Qt.DockWidgetArea, visible: bool = True) -> None:
    if w is not None:
        w.setFloating(False)
        win.addDockWidget(area, w)
        w.setVisible(visible)

def apply_workspace_preset(window, preset: str) -> bool:
    """Apply a named native Qt6 QDockWidget workspace preset to MainWindow."""
    if preset not in WORKSPACE_PRESET_LABELS:
        raise ValueError(f"Unknown workspace preset: {preset!r}")
    stage = getattr(window, "studio_stage", None)
    players = [
        d for d in getattr(window, "dw_player", ())
        if isinstance(d, qtw.QDockWidget) and not (stage is not None and stage.is_player_mounted(d))
    ]
    for i, p in enumerate(players):
        _dock(window, p, _T, True)
        if i > 0:
            window.tabifyDockWidget(players[0], p) if preset == "review" else window.splitDockWidget(
                players[i - (2 if preset == "multi_cam" and i >= 2 else 1)], p, _V if preset == "multi_cam" and i == 2 else _H
            )
    eth_area = _R if preset == "multi_cam" else _L
    for d in (window.dwEthogram, window.dwSubjects):
        _dock(window, d, eth_area, True)
    window.splitDockWidget(window.dwEthogram, window.dwSubjects, _V) if preset == "coding" else window.tabifyDockWidget(window.dwEthogram, window.dwSubjects)
    _dock(window, window.dwEvents, _B if preset == "multi_cam" else _R, True)
    _dock(window, window.dw_info, _B, preset == "review")
    if preset == "review":
        window.resizeDocks([window.dwEvents], [max(420, window.width() // 2)], _H)
    if preset in ("bioacoustics", "review") and getattr(window, "observationId", "") and getattr(window, "pj", None):
        window.show_plot_widget(cfg.EVENTS_PLOT)
        if preset == "bioacoustics" and getattr(window, "playerType", "") == cfg.MEDIA:
            for attr, act, ptype in (("waveform", window.actionShow_the_sound_waveform, cfg.WAVEFORM_PLOT), ("spectro", window.actionShow_spectrogram, cfg.SPECTROGRAM_PLOT)):
                if getattr(window, attr, None):
                    act.setChecked(True)
                    window.show_plot_widget(ptype)
    window._active_workspace_preset = window.config_param["workspace_preset"] = preset
    return True


def save_workspace_layout(window) -> bool:
    window.saved_state = window.saveState()
    window.config_param["workspace_saved_state"] = bytes(window.saved_state.toBase64()).decode("ascii")
    return True

def restore_workspace_layout(window) -> bool:
    raw = window.config_param.get("workspace_saved_state")
    state = QByteArray.fromBase64(raw.encode("ascii")) if isinstance(raw, str) and raw else getattr(window, "saved_state", None)
    return bool(window.restoreState(state)) if isinstance(state, QByteArray) and not state.isEmpty() else False


def parse_timestamp_query(text: str) -> dec | None:
    """Parse 'mm:ss(.fff)', 'hh:mm:ss(.fff)', or '<seconds>' query into Decimal seconds."""
    q = text.strip().lower()
    try:
        if m := _TS_RE.match(q):
            a, b, c, frac = m.groups()
            if c is not None:
                return None if (int(b) >= 60 or dec(c) >= 60) else dec(int(a) * 3600 + int(b) * 60) + dec(c)
            secs = dec(f"{b}.{frac}" if frac else b)
            return None if secs >= 60 else dec(int(a) * 60) + secs
        return dec(m.group(1)) if (m := _SEC_RE.match(q)) else None
    except InvalidOperation:
        return None


def _fuzzy_score(query: str, label: str) -> int | None:
    if not query:
        return 0
    q, low = query.casefold(), label.casefold()
    if (pos := low.find(q)) >= 0:
        return 0 if pos == 0 else 1 + pos
    qi, first = 0, -1
    for i, ch in enumerate(low):
        if ch == q[qi]:
            first, qi = (i if first < 0 else first), qi + 1
            if qi == len(q):
                return 100 + (i - first)
    return None


def _switch_observation(window, obs_id: str) -> None:
    from . import observation_operations
    if getattr(window, "observationId", "") != obs_id:
        if (pop := active_popover()) is not None:
            pop.reject()
        if getattr(window, "observationId", ""):
            observation_operations.close_observation(window, check_unpaired=False)
        observation_operations.load_observation(window, obs_id, cfg.OBS_START)

def _walk_menu_actions(menu: qtw.QMenu, seen: set[int], out: list[tuple[str, str, Callable[[], Any]]]) -> None:
    for act in menu.actions():
        if not act.isSeparator() and act.isEnabled():
            if (sub := act.menu()) is not None:
                _walk_menu_actions(sub, seen, out)
            elif id(act) not in seen and (label := act.text().replace("&", "").strip()):
                seen.add(id(act))
                out.append((label, act.shortcut().toString(QKeySequence.SequenceFormat.NativeText), act.trigger))

def collect_commands(window, query: str = "") -> list[tuple[str, str, Callable[[], Any]]]:
    """Build ranked command palette entries for MainWindow."""
    raw: list[tuple[str, str, Callable[[], Any]]] = []
    q, ts = query.strip(), parse_timestamp_query(query)
    if ts is not None and getattr(window, "observationId", "") and getattr(window, "playerType", "") == cfg.MEDIA:
        raw.append((f"Go to time: {q}", "Seek", lambda t=ts: window.seek_mediaplayer(t)))
    raw.extend((f"Workspace: {t}", "", lambda k=k: apply_workspace_preset(window, k)) for k, t in WORKSPACE_PRESET_LABELS.items())
    if getattr(window, "observationId", ""):
        raw.append(("Jump to next unpaired state", "", lambda: jump_next_unpaired_state(window)))
    raw.extend((f"Open observation: {oid}", "", lambda o=oid: _switch_observation(window, o)) for oid in sorted((getattr(window, "pj", None) or {}).get(cfg.OBSERVATIONS, {})))
    seen: set[int] = set()
    for top in (window.menuBar().actions() if window.menuBar() is not None else ()):
        if (sub := top.menu()) is not None:
            _walk_menu_actions(sub, seen, raw)
    scored = [(sc, i, e) for i, e in enumerate(raw) if (sc := (-1 if ts is not None and e[0].startswith("Go to time:") else _fuzzy_score(q, f"{e[0]} {e[1]}"))) is not None]
    return [item[2] for item in sorted(scored, key=lambda item: (item[0], item[1]))]


class CommandPalette(qtw.QFrame):
    """Keyboard-first popup command palette (Ctrl+K / Cmd+K)."""

    def __init__(self, window) -> None:
        super().__init__(window, Qt.WindowType.Popup)
        self._window, self._entries = window, []
        self.setFrameShape(qtw.QFrame.Shape.StyledPanel)
        self.setMinimumWidth(460)
        lay = qtw.QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)
        self.search, self.list_widget = qtw.QLineEdit(self), qtw.QListWidget(self)
        self.search.setPlaceholderText("Type a command, observation, or timestamp (e.g. 1:23)…")
        self.search.textChanged.connect(self.refresh)
        self.list_widget.setMaximumHeight(280)
        self.list_widget.itemActivated.connect(lambda _item: self.execute_selected())
        for w in (self.search, self.list_widget):
            w.installEventFilter(self)
            lay.addWidget(w)

    def open_palette(self) -> None:
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self.refresh("")
        geo, w = self._window.frameGeometry(), min(540, max(440, self._window.width() // 2))
        self.setGeometry(geo.center().x() - w // 2, geo.top() + 56, w, 330)
        self.show()
        self.raise_()
        self.search.setFocus()
    def refresh(self, query: str = "") -> None:
        self._entries = collect_commands(self._window, query)
        self.list_widget.clear()
        self.list_widget.addItems([f"{lbl}   [{h}]" if h else lbl for lbl, h, _ in self._entries])
        if self._entries:
            self.list_widget.setCurrentRow(0)
    def execute_selected(self) -> bool:
        row = 0 if self.list_widget.currentRow() < 0 and self._entries else self.list_widget.currentRow()
        if not (0 <= row < len(self._entries)):
            return False
        self.hide()
        self._entries[row][2]()
        return True
    def eventFilter(self, receiver, event) -> bool:
        if event.type() == QEvent.Type.KeyPress:
            ek = event.key()
            if ek in (Qt.Key.Key_Escape, Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.hide() if ek == Qt.Key.Key_Escape else self.execute_selected()
                return True
            if ek in (Qt.Key.Key_Down, Qt.Key.Key_Up) and self.list_widget.count():
                self.list_widget.setCurrentRow(max(0, min(self.list_widget.count() - 1, self.list_widget.currentRow() + (1 if ek == Qt.Key.Key_Down else -1))))
                return True
        return super().eventFilter(receiver, event)


def should_open_inline_filter_on_slash(window) -> bool:
    fw, pj = qtw.QApplication.focusWidget(), getattr(window, "pj", None) or {}
    if isinstance(fw, _TEXT_INPUTS) or (isinstance(fw, qtw.QComboBox) and fw.isEditable()):
        return False
    return not (any(b.get(cfg.BEHAVIOR_KEY) == "/" for b in pj.get(cfg.ETHOGRAM, {}).values()) or any(s.get(cfg.SUBJECT_KEY) == "/" for s in pj.get(cfg.SUBJECTS, {}).values()))


class InlineEventFilterBar(qtw.QWidget):
    """Compact inline event filter bar docked directly above tv_events inside dwEvents."""

    def __init__(self, window) -> None:
        super().__init__(window.dockWidgetContents_2)
        self._window = window
        lay = qtw.QHBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(4)
        self.search_edit, self.state_combo, self.clear_btn = qtw.QLineEdit(self), qtw.QComboBox(self), qtw.QToolButton(self)
        self.search_edit.setPlaceholderText("Filter events… (Esc to clear)")
        self.search_edit.textChanged.connect(lambda _t: self.apply_filter())
        self.state_combo.addItems(["All", cfg.START, cfg.STOP])
        self.state_combo.currentIndexChanged.connect(lambda _i: self.apply_filter())
        self.clear_btn.setText("×")
        self.clear_btn.setToolTip("Clear inline filter (Esc)")
        self.clear_btn.clicked.connect(self.clear_and_close)
        for w in (self.search_edit, self.state_combo):
            w.installEventFilter(self)
        lay.addWidget(self.search_edit, 1)
        lay.addWidget(self.state_combo)
        lay.addWidget(self.clear_btn)
        self.setVisible(False)

    def is_active(self) -> bool:
        return bool(self.search_edit.text().strip() or self.state_combo.currentText() in (cfg.START, cfg.STOP))
    def filter_kwargs(self, *, subjects=(), behaviors=()) -> dict[str, Any]:
        sv = self.state_combo.currentText()
        return {
            "subjects": () if subjects is tuple or not subjects else subjects, "behaviors": () if behaviors is tuple or not behaviors else behaviors,
            "state_types": (sv,) if sv in (cfg.START, cfg.STOP) else (), "text_query": self.search_edit.text().strip(),
        }
    def apply_filter(self) -> None:
        if (proxy := self._window.tv_events.model() if hasattr(self._window, "tv_events") else None) is not None and hasattr(proxy, "set_filters"):
            proxy.set_filters(**self.filter_kwargs(subjects=getattr(self._window, "filtered_subjects", ()), behaviors=getattr(self._window, "filtered_behaviors", ())))
    def open_and_focus(self) -> None:
        if getattr(self._window, "observationId", ""):
            self._window.dwEvents.setVisible(True)
        self.setVisible(True)
        self.search_edit.setFocus()
        self.search_edit.selectAll()
        if (ci := getattr(self._window, "coding_inspector", None)) is not None:
            ci.refresh_events_header()
    def clear_and_close(self) -> None:
        for flag in (True, False):
            self.search_edit.blockSignals(flag)
            self.state_combo.blockSignals(flag)
            if flag:
                self.search_edit.clear()
                self.state_combo.setCurrentIndex(0)
        self.apply_filter()
        self.setVisible(False)
        self._window.tv_events.setFocus()
        if (ci := getattr(self._window, "coding_inspector", None)) is not None:
            ci.refresh_events_header()
    def eventFilter(self, receiver, event) -> bool:
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.clear_and_close()
            return True
        return super().eventFilter(receiver, event)


def unpaired_state_rows(window) -> list[int]:
    store = getattr(window, "event_store", None)
    if not getattr(window, "observationId", "") or not getattr(window, "pj", None) or store is None or not store.events:
        return []
    if not (state_codes := set(util.state_behavior_codes(window.pj.get(cfg.ETHOGRAM, {})))):
        return []
    events = store.events
    if getattr(store, "has_nan_time", False):
        counts: dict[tuple[str, str, str], int] = {}
        last_idx: dict[tuple[str, str, str], int] = {}
        for idx, ev in enumerate(events):
            if (code := ev[cfg.EVENT_BEHAVIOR_FIELD_IDX]) in state_codes:
                key = (ev[cfg.EVENT_SUBJECT_FIELD_IDX], code, ev[cfg.EVENT_MODIFIER_FIELD_IDX])
                counts[key], last_idx[key] = counts.get(key, 0) + 1, idx
        return sorted(last_idx[k] for k, cnt in counts.items() if cnt & 1)
    rows = []
    for subj, code, mod in store.unpaired_states_in_range(state_codes, dec("-Infinity")):
        for idx in range(min(store.last_state_row_index(subj, code, mod), len(events) - 1), -1, -1):
            ev = events[idx]
            if (ev[cfg.EVENT_SUBJECT_FIELD_IDX], ev[cfg.EVENT_BEHAVIOR_FIELD_IDX], ev[cfg.EVENT_MODIFIER_FIELD_IDX]) == (subj, code, mod):
                rows.append(idx)
                break
    return sorted(rows)

def update_unpaired_badge(window) -> list[int]:
    rows, btn = unpaired_state_rows(window), getattr(window, "btn_unpaired_states", None)
    if btn is not None:
        btn.setText(f"Unpaired: {len(rows)}" if rows else "")
        btn.setVisible(bool(rows))
    if (ci := getattr(window, "coding_inspector", None)) is not None:
        ci.btn_events_unpaired.setText(f"⚠ Unpaired: {len(rows)}" if rows else "")
        ci.btn_events_unpaired.setVisible(bool(rows))
    return rows

def jump_next_unpaired_state(window) -> int | None:
    if not (rows := update_unpaired_badge(window)):
        return None
    window._unpaired_jump_cursor = (getattr(window, "_unpaired_jump_cursor", -1) + 1) % len(rows)
    src_row = rows[window._unpaired_jump_cursor]
    if (proxy := window.tv_events.model()) is not None and hasattr(proxy, "map_source_to_proxy"):
        proxy_row = proxy.map_source_to_proxy(src_row)
        if proxy_row < 0 and hasattr(window, "inline_event_filter") and window.inline_event_filter.is_active():
            window.inline_event_filter.clear_and_close()
            proxy_row = proxy.map_source_to_proxy(src_row)
        if proxy_row >= 0:
            window.tv_events.selectRow(proxy_row)
            window.tv_events.setCurrentIndex(idx := proxy.index(proxy_row, 0))
            window.tv_events.scrollTo(idx, qtw.QAbstractItemView.ScrollHint.PositionAtCenter)
    if getattr(window, "playerType", "") == cfg.MEDIA and getattr(window, "dw_player", None):
        t = window.event_store.events[src_row][cfg.EVENT_TIME_FIELD_IDX]
        t_dec = t if isinstance(t, dec) else dec(str(t))
        if not t_dec.is_nan():
            obs = (getattr(window, "pj", None) or {}).get(cfg.OBSERVATIONS, {}).get(window.observationId, {})
            window.seek_mediaplayer(max(dec(0), t_dec - dec(obs.get(cfg.TIME_OFFSET, 0))))
    return src_row


def is_droppable_path(path: str) -> bool:
    return path.lower().endswith(PROJECT_SUFFIXES + MEDIA_SUFFIXES)

def _probe_media_meta(ffmpeg_bin: str, media_path: str) -> dict[str, Any]:
    if ffmpeg_bin:
        try:
            info = util.accurate_media_analysis(ffmpeg_bin, media_path)
            if isinstance(info, dict) and "error" not in info and info.get("duration") is not None:
                return info
        except (OSError, ValueError, RuntimeError) as exc:
            logger.debug("Media probe fallback for %s: %s", media_path, exc)
    return {"duration": 0.0, "fps": 0.0, "has_video": True, "has_audio": False}


def handle_dropped_paths(window, paths: list[str], *, auto_load: bool = True) -> dict[str, Any]:
    """Handle dropped project (.boris/.boris.gz) and media files without modal interruptions."""
    project_files, media_files = [p for p in paths if p.lower().endswith(PROJECT_SUFFIXES)], [p for p in paths if p.lower().endswith(MEDIA_SUFFIXES)]
    result: dict[str, Any] = {"opened_project": "", "created_observation": "", "loaded_observation": False}
    if project_files:
        if not window.open_project_file(project_files[0]):
            return {"opened_project": "", "created_observation": "", "loaded_observation": False, "cancelled": True}
        result["opened_project"] = project_files[0]
    if not media_files:
        return result
    if not getattr(window, "project", False) or not isinstance(getattr(window, "pj", None), dict):
        window.statusbar.showMessage("Open or create a project before dropping media files", 5000)
        return result
    observations, base_id = window.pj.setdefault(cfg.OBSERVATIONS, {}), Path(media_files[0]).stem or "media_observation"
    obs_id = next(cand for i in range(len(observations) + 1) if (cand := base_id if i == 0 else f"{base_id}_{i}") not in observations)
    meta = {mp: _probe_media_meta(getattr(window, "ffmpeg_bin", ""), mp) for mp in media_files}
    observations[obs_id] = {
        cfg.FILE: {str(i): (list(media_files) if i == 1 else []) for i in range(1, 9)}, cfg.TYPE: cfg.MEDIA,
        "date": dt.datetime.now().replace(microsecond=0).isoformat(), cfg.DESCRIPTION: "", cfg.TIME_OFFSET: dec("0.000"),
        cfg.EVENTS: [], cfg.OBSERVATION_TIME_INTERVAL: [0, 0], cfg.INDEPENDENT_VARIABLES: {}, cfg.VISUALIZE_SPECTROGRAM: False,
        cfg.VISUALIZE_WAVEFORM: False, cfg.MEDIA_CREATION_DATE_AS_OFFSET: False, cfg.MEDIA_SCAN_SAMPLING_DURATION: 0,
        cfg.IMAGE_DISPLAY_DURATION: 1, cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS: False,
        cfg.MEDIA_INFO: {
            cfg.LENGTH: {mp: m.get("duration", 0.0) for mp, m in meta.items()}, cfg.FPS: {mp: m.get("fps", 0.0) for mp, m in meta.items()},
            cfg.HAS_VIDEO: {mp: bool(m.get("has_video", True)) for mp, m in meta.items()}, cfg.HAS_AUDIO: {mp: bool(m.get("has_audio", False)) for mp, m in meta.items()},
            cfg.MEDIA_INFO_OFFSET: {"1": 0.0}, cfg.PLAYER_PLOT_DISPLAY: {mp: cfg.NOTHING for mp in media_files},
        },
    }
    window.project_changed()
    menu_options.update_menu(window)
    result["created_observation"] = obs_id
    if auto_load and not getattr(window, "observationId", ""):
        from . import observation_operations
        result["loaded_observation"] = observation_operations.load_observation(window, obs_id, cfg.OBS_START) == ""
    else:
        if (stage := getattr(window, "studio_stage", None)) is not None and not getattr(window, "observationId", ""):
            stage.refresh_hub()
        window.statusbar.showMessage(f"Added media observation '{obs_id}'", 5000)
    return result


def relink_missing_media_action(window, search_dirs=None, *, prompt_if_missing: bool = True) -> dict[str, Any]:
    from . import project_functions

    if not getattr(window, "project", False) or not getattr(window, "pj", None):
        return {"relinked": [], "still_missing": []}
    summary = project_functions.relink_missing_media(window.pj, getattr(window, "projectFileName", ""), search_dirs)
    if search_dirs is None and prompt_if_missing and summary["still_missing"] and (folder := qtw.QFileDialog.getExistingDirectory(window, "Select folder to search for missing media")):
        extra = project_functions.relink_missing_media(window.pj, getattr(window, "projectFileName", ""), [folder])
        summary = {"relinked": summary["relinked"] + extra["relinked"], "still_missing": extra["still_missing"]}
    if summary["relinked"]:
        window.project_changed()
    window.statusbar.showMessage(f"Relinked {len(summary['relinked'])} media file(s); {len(summary['still_missing'])} still missing", 6000)
    return summary


def _add_act(window, menu: qtw.QMenu, label: str, cb: Callable[[], Any]) -> QAction:
    act = QAction(label, window)
    act.triggered.connect(lambda _c=False, f=cb: f())
    menu.addAction(act)
    return act

def install_workspace_ux(window) -> None:
    """Attach Workspace submenu, Command Palette, Inline Event Filter, Unpaired Badge, and Drag-and-Drop."""
    window._active_workspace_preset, window._unpaired_jump_cursor = "", -1
    window.menuWorkspace = qtw.QMenu("Workspace", window.menuTools)
    window.workspace_preset_actions = {k: _add_act(window, window.menuWorkspace, t, lambda k=k: apply_workspace_preset(window, k)) for k, t in WORKSPACE_PRESET_LABELS.items()}
    window.menuWorkspace.addSeparator()
    window.actionSaveWorkspaceLayout = _add_act(window, window.menuWorkspace, "Save current layout", lambda: save_workspace_layout(window))
    window.actionRestoreWorkspaceLayout = _add_act(window, window.menuWorkspace, "Restore saved layout", lambda: restore_workspace_layout(window))
    window.menuTools.addSeparator()
    window.menuTools.addMenu(window.menuWorkspace)
    window.actionRelinkMissingMedia = _add_act(window, window.menuTools, "Relink missing media...", lambda: relink_missing_media_action(window))
    window.command_palette, window.inline_event_filter = CommandPalette(window), InlineEventFilterBar(window)
    window.actionCommandPalette = _add_act(window, window.menuTools, "Command palette...", window.command_palette.open_palette)
    window.verticalLayout.insertWidget(0, window.inline_event_filter)
    for attr, seq, cb in (("_sc_command_palette", "Ctrl+K", window.command_palette.open_palette), ("_sc_inline_filter", "Ctrl+Shift+F", window.inline_event_filter.open_and_focus)):
        (sc := QShortcut(QKeySequence(seq), window)).activated.connect(cb)
        setattr(window, attr, sc)
    btn = window.btn_unpaired_states = qtw.QToolButton(window)
    btn.setObjectName("btn_unpaired_states")
    btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    btn.setToolTip("Jump to next unpaired state event")
    btn.setVisible(False)
    btn.clicked.connect(lambda _c=False: jump_next_unpaired_state(window))
    window.statusbar.addPermanentWidget(btn)
    window.setAcceptDrops(True)
    gui_utilities.set_icons(window, theme_mode=gui_utilities.theme_mode(window))
