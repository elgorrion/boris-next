# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Three-page central StudioStage (Welcome, Project Hub, MEDIA/LIVE/IMAGES Studio) and view-level Blind Mode."""

from __future__ import annotations

import contextlib
import html
import math
import random
import time
from decimal import Decimal as dec
from pathlib import Path
from typing import Any

from PySide6 import QtWidgets as qtw
from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QFont, QIcon, QKeySequence, QPixmap

from . import coding_inspector, gui_utilities, menu_options, project_functions, theme, timeline_widget
from . import config as cfg
from . import utilities as util

PAGE_WELCOME, PAGE_HUB, PAGE_STUDIO = 0, 1, 2
STUDIO_MEDIA, STUDIO_LIVE, STUDIO_IMAGES, STUDIO_VIEWER = 0, 1, 2, 3
SPEED_PRESETS: tuple[float, ...] = (0.25, 0.5, 1.0, 1.5, 2.0, 4.0)
ZOOM_STEPS: tuple[float, ...] = (1.0, 2.0, 3.0)


def format_mmss(seconds: float | dec | None) -> str:
    """Format a non-negative duration in seconds as mm:ss (or h:mm:ss when >= 1 hour)."""
    try:
        total = round(float(seconds)) if seconds is not None else 0
    except (TypeError, ValueError):
        return "—"
    if total <= 0:
        return "—"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _clean_ms(seconds: float | dec | None) -> tuple[int, int]:
    try:
        val = max(0.0, float(seconds)) if seconds is not None else 0.0
    except (TypeError, ValueError):
        val = 0.0
    return (0, 0) if (math.isnan(val) or math.isinf(val)) else divmod(round(val * 1000), 1000)

def format_timecode_ms(seconds: float | dec | None) -> str:
    """Format seconds as fixed-width HH:MM:SS.mmm for the studio transport readout."""
    sec_total, ms = _clean_ms(seconds)
    h, rem = divmod(sec_total, 3600)
    return f"{h:02d}:{rem // 60:02d}:{rem % 60:02d}.{ms:03d}"

def format_seconds_ms(seconds: float | dec | None) -> str:
    """Format non-negative seconds with millisecond precision (e.g. '83.456')."""
    sec_total, ms = _clean_ms(seconds)
    return f"{sec_total}.{ms:03d}"

def _frame_badge(frame_idx: int | str | None) -> str:
    return "#0" if frame_idx in (None, "", cfg.NA) or (isinstance(frame_idx, float) and math.isnan(frame_idx)) else f"#{frame_idx}"

def format_studio_timecode_plain(cur_s: float | dec | None, dur_s: float | dec | None, frame_idx: int | str = 0) -> str:
    return f"{format_timecode_ms(cur_s)} / {format_timecode_ms(dur_s)} · {format_seconds_ms(cur_s)} / {format_seconds_ms(dur_s)} s · {_frame_badge(frame_idx)}"

def format_studio_timecode_html(cur_s: float | dec | None, dur_s: float | dec | None, frame_idx: int | str = 0, resolved_mode: str | None = None) -> str:
    t = theme.THEME_TOKENS[resolved_mode if resolved_mode in theme.THEME_TOKENS else theme.active_theme()]
    return (
        f"<span style='color:{t['text']};font-weight:600;'>{format_timecode_ms(cur_s)} / {format_timecode_ms(dur_s)}</span>"
        f"<span style='color:{t['text_muted']};font-size:8.5pt;'> · {format_seconds_ms(cur_s)} / {format_seconds_ms(dur_s)} s · {html.escape(_frame_badge(frame_idx))}</span>"
    )


def _no_focus(w: Any) -> Any:
    w.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    return w


def _box(cls, parent: qtw.QWidget | None = None, margins: tuple[int, int, int, int] = (0, 0, 0, 0), spacing: int = 4):
    lay = cls(parent) if parent is not None else cls()
    lay.setContentsMargins(*margins)
    lay.setSpacing(spacing)
    return lay


def _label(text: str, parent: qtw.QWidget, *, pt: int = 0, bold: bool = False, mono: bool = False, wrap: bool = False, center: bool = False, name: str = "") -> qtw.QLabel:
    lb = qtw.QLabel(text, parent)
    if name:
        lb.setObjectName(name)
    if mono:
        lb.setFont(theme.tabular_monospace_font(point_size=pt or 10))
    elif pt or bold:
        f = QFont(lb.font())
        if pt:
            f.setPointSize(pt)
        f.setBold(bold)
        lb.setFont(f)
    if wrap:
        lb.setWordWrap(True)
    else:
        lb.setSizePolicy(qtw.QSizePolicy.Policy.Preferred, qtw.QSizePolicy.Policy.Fixed)
    if center:
        lb.setAlignment(Qt.AlignmentFlag.AlignCenter)
    return lb


def _centered_card(parent: qtw.QWidget, card: qtw.QWidget, margin: int = 24) -> None:
    outer = _box(qtw.QVBoxLayout, parent, (margin, margin, margin, margin), 0)
    row = _box(qtw.QHBoxLayout, spacing=0)
    row.addStretch(1)
    row.addWidget(card)
    row.addStretch(1)
    outer.addStretch(1)
    outer.addLayout(row)
    outer.addStretch(1)


def _obs_duration_seconds(obs: dict[str, Any]) -> float:
    if obs.get(cfg.TYPE) == cfg.MEDIA:
        lengths = obs.get(cfg.MEDIA_INFO, {}).get(cfg.LENGTH, {})
        if (total := sum(float(lengths.get(fp, 0) or 0) for fp in obs.get(cfg.FILE, {}).get(cfg.PLAYER1, []))) > 0:
            return total
    valid = [float(ev[0]) for ev in obs.get(cfg.EVENTS, ()) if ev and not dec(str(ev[0])).is_nan()]
    return max(valid) if valid else 0.0


def _obs_media_status(obs: dict[str, Any], project_file: str) -> tuple[str, bool]:
    obs_type = obs.get(cfg.TYPE, "")
    if obs_type == cfg.LIVE:
        return "Live", False
    if obs_type == cfg.IMAGES:
        dirs = obs.get(cfg.DIRECTORIES_LIST, [])
        ok = bool(dirs) and all(Path(project_functions.full_path(d, project_file)).is_dir() for d in dirs)
        return ("Ready", False) if ok else ("Missing", True)
    paths = [fp for plist in obs.get(cfg.FILE, {}).values() for fp in (plist or ()) if isinstance(fp, str) and fp.strip()]
    ok = bool(paths) and all(Path(project_functions.full_path(fp, project_file)).is_file() for fp in paths)
    return ("Ready", False) if ok else ("Missing", True)


def _obs_status_label(obs_id: str, obs: dict[str, Any], ethogram: dict[str, Any], duration_s: float) -> str:
    events = obs.get(cfg.EVENTS, ())
    if not events:
        return "Not started"
    if not project_functions.check_state_events_obs(obs_id, ethogram, obs, cfg.HHMMSS)[0]:
        return "Unpaired"
    if obs.get(cfg.TYPE) == cfg.MEDIA and duration_s > 0:
        valid = [float(ev[0]) for ev in events if ev and not dec(str(ev[0])).is_nan()]
        if valid and max(valid) < duration_s * 0.9:
            return "In progress"
    return "Complete"


class StudioStage(qtw.QStackedWidget):
    """Central 3-page workspace (Welcome, Project Hub, MEDIA/LIVE/IMAGES Studio) with view-level Blind Mode."""

    def __init__(self, window: Any) -> None:
        super().__init__(window.centralwidget)
        self._win = window
        self.setObjectName("studioStage")
        self.setSizePolicy(qtw.QSizePolicy.Policy.Expanding, qtw.QSizePolicy.Policy.Expanding)
        self._mounted_players: list[qtw.QDockWidget] = []
        self._mounted_slider: qtw.QSlider | None = None
        self._blind_aliases: dict[str, str] = {}
        self._blind_project_sig: tuple[str, ...] = ()
        self._replay_stop_at: float | None = None
        self._pre_slowmo_rate, self._img_zoom_idx, self._save_state, self._last_saved_ts = 1.0, 0, "idle", 0.0
        self._audio_loader: Any = None
        self._audio_enabled, self._audio_loaded_path = False, ""
        self._last_timecode_args: tuple[Any, Any, Any] = (0.0, 0.0, 0)
        self._tl_eth_key, self._tl_eth_states, self._tl_eth_colors, self._media_dur_key = None, [], {}, None
        self._save_age_timer = QTimer(self)
        self._save_age_timer.setInterval(5000)
        self._save_age_timer.timeout.connect(self._refresh_save_pill_text)

        self._build_welcome_page()
        self._build_hub_page()
        self._build_studio_page()
        self._install_status_pills()
        self.setCurrentIndex(PAGE_WELCOME)
        window.blind_mode_enabled = False
        if (pers := getattr(window, "persistence", None)) is not None and hasattr(pers, "save_state_changed"):
            pers.save_state_changed.connect(self.on_save_state_changed)
        window.destroyed.connect(self._on_window_destroyed)

    def minimumSizeHint(self) -> QSize:
        return QSize(320, 240)

    def _on_window_destroyed(self) -> None:
        self._save_age_timer.stop()
        self.cancel_audio_loader()

    # --- Page 0: Welcome ---
    def _build_welcome_page(self) -> None:
        self.page_welcome = qtw.QWidget(self)
        self.page_welcome.setObjectName("studioWelcome")
        card = qtw.QFrame(self.page_welcome)
        card.setObjectName("studioWelcomeCard")
        card.setMaximumWidth(620)
        lay = _box(qtw.QVBoxLayout, card, (28, 24, 28, 24), 12)
        lay.addWidget(_label("BORIS-next", card, pt=22, bold=True))
        lay.addWidget(_label("Local-first behavioral observation studio — media stays on your machine", card, wrap=True))

        btn_row = _box(qtw.QHBoxLayout, spacing=10)
        self.btn_welcome_open = qtw.QPushButton("Open Project", card, objectName="studioWelcomePrimary")
        self.btn_welcome_open.clicked.connect(self._win.open_project_activated)
        self.btn_welcome_new = qtw.QPushButton("New Project", card, objectName="studioWelcomeSecondary")
        self.btn_welcome_new.clicked.connect(self._win.new_project_activated)
        for b in (self.btn_welcome_open, self.btn_welcome_new):
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        lay.addLayout(btn_row)

        self.recent_container = qtw.QWidget(card)
        rlay = _box(qtw.QVBoxLayout, self.recent_container, (0, 6, 0, 0), 4)
        rlay.addWidget(_label("Recent Projects", self.recent_container, bold=True))
        self.recent_list = qtw.QListWidget(self.recent_container)
        self.recent_list.setMaximumHeight(160)
        self.recent_list.itemClicked.connect(self._open_recent_item)
        self.recent_list.itemActivated.connect(self._open_recent_item)
        rlay.addWidget(self.recent_list)
        lay.addWidget(self.recent_container)
        lay.addWidget(_label("Space: Play/Pause · ←/→: ±1 frame · <span style='white-space:nowrap;'>Shift+←/→:&nbsp;±1s</span> · Ctrl+K: Commands", card, wrap=True))
        _centered_card(self.page_welcome, card)
        self.addWidget(self.page_welcome)

    def _open_recent_item(self, item: qtw.QListWidgetItem) -> None:
        if path := item.data(Qt.ItemDataRole.UserRole):
            self._win.open_project_file(path)

    def refresh_recent_projects(self) -> None:
        self.recent_list.clear()
        recents = [p for p in (getattr(self._win, "recent_projects", None) or ()) if p and Path(p).is_file()]
        for p in recents:
            item = qtw.QListWidgetItem(f"{Path(p).name}  —  {Path(p).parent}")
            item.setData(Qt.ItemDataRole.UserRole, p)
            item.setToolTip(p)
            self.recent_list.addItem(item)
        self.recent_container.setVisible(bool(recents))

    # --- Page 1: Project Hub Work Queue + Blind Mode ---
    def _build_hub_page(self) -> None:
        self.page_hub = qtw.QWidget(self, objectName="studioHub")
        lay = _box(qtw.QVBoxLayout, self.page_hub, (16, 12, 16, 12), 10)
        hdr = _box(qtw.QHBoxLayout, spacing=8)
        self.lb_hub_title = _label("Project", self.page_hub, pt=15, bold=True)
        self.lb_hub_count = qtw.QLabel("0 observations", self.page_hub)
        hdr.addWidget(self.lb_hub_title)
        hdr.addWidget(self.lb_hub_count)
        hdr.addStretch(1)

        def _hbtn(text: str, cb, *, checkable: bool = False, tip: str = "") -> qtw.QPushButton:
            b = qtw.QPushButton(text, self.page_hub, checkable=checkable, toolTip=tip)
            (b.toggled if checkable else b.clicked).connect(cb)
            hdr.addWidget(b)
            return b

        self.btn_hub_open = _hbtn("Open", lambda: self._open_hub_row(self.hub_table.currentRow()), tip="Select an observation in the list to open it")
        self.btn_hub_open.setEnabled(False)
        self.btn_hub_new_obs = _hbtn("+ New Observation", lambda: self._win.actionNew_observation.trigger())
        self.btn_hub_add_folder = _hbtn(
            "Add Folder",
            lambda: self._win.action_create_observations.trigger(),
            tip="Create observations from all media files in a folder",
        )
        self.btn_hub_edit_ethogram = _hbtn("Edit Ethogram", lambda: self._win.actionEdit_project.trigger())
        self.btn_hub_time_budget = _hbtn(
            "Results",
            lambda: (self._win.actionResults if hasattr(self._win, "actionResults") else self._win.actionTime_budget).trigger(),
        )
        self.btn_blind_mode = _hbtn("Blind Mode", self.set_blind_mode, checkable=True, tip="Mask observation IDs, filenames, and variables while coding (view-only)")
        self.btn_hub_next_uncoded = _hbtn("Open Next Uncoded (Random)", lambda: self.open_next_uncoded_random())
        lay.addLayout(hdr)

        self.hub_relink_banner = qtw.QFrame(self.page_hub, objectName="studioHubBanner")
        bl = _box(qtw.QHBoxLayout, self.hub_relink_banner, (10, 6, 10, 6), 8)
        self.lb_hub_relink = qtw.QLabel("", self.hub_relink_banner)
        self.btn_hub_relink = qtw.QPushButton("Relink Media", self.hub_relink_banner)
        self.btn_hub_relink.clicked.connect(self._relink_media_clicked)
        bl.addWidget(self.lb_hub_relink, 1)
        bl.addWidget(self.btn_hub_relink)
        self.hub_relink_banner.setVisible(False)
        lay.addWidget(self.hub_relink_banner)

        self.hub_table = qtw.QTableWidget(0, 7, self.page_hub)
        self.hub_table.setHorizontalHeaderLabels(["Observation", "Status", "Type", "Duration", "Events", "Media", "Variables"])
        self.hub_table.setSelectionBehavior(qtw.QAbstractItemView.SelectionBehavior.SelectRows)
        self.hub_table.setSelectionMode(qtw.QAbstractItemView.SelectionMode.SingleSelection)
        self.hub_table.setEditTriggers(qtw.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.hub_table.setAlternatingRowColors(True)
        self.hub_table.verticalHeader().setVisible(False)
        self.hub_table.horizontalHeader().setStretchLastSection(True)
        self.hub_table.horizontalHeader().setSectionResizeMode(0, qtw.QHeaderView.ResizeMode.Stretch)
        self.hub_table.itemSelectionChanged.connect(self._update_hub_buttons)
        self.hub_table.cellDoubleClicked.connect(lambda row, _col: self._open_hub_row(row))
        lay.addWidget(self.hub_table, 1)
        self.addWidget(self.page_hub)

    def _ensure_blind_aliases(self, *, seed: int | None = None) -> None:
        obs_ids = sorted((getattr(self._win, "pj", None) or {}).get(cfg.OBSERVATIONS, {}).keys())
        if seed is None and tuple(obs_ids) == self._blind_project_sig and len(self._blind_aliases) == len(obs_ids):
            return
        shuffled = list(obs_ids)
        (random.Random(seed) if seed is not None else random.Random()).shuffle(shuffled)
        self._blind_aliases = {oid: f"Blind #{i + 1:02d}" for i, oid in enumerate(shuffled)}
        self._blind_project_sig = tuple(obs_ids)

    def blind_label_for(self, obs_id: str) -> str:
        if not getattr(self._win, "blind_mode_enabled", False):
            return obs_id
        self._ensure_blind_aliases()
        return self._blind_aliases.get(obs_id, "Blind #00")

    def set_blind_mode(self, enabled: bool, *, seed: int | None = None) -> None:
        enabled = bool(enabled)
        self._win.blind_mode_enabled = enabled
        if enabled:
            self._ensure_blind_aliases(seed=seed)
        if self.btn_blind_mode.isChecked() != enabled:
            self.btn_blind_mode.blockSignals(True)
            self.btn_blind_mode.setChecked(enabled)
            self.btn_blind_mode.blockSignals(False)
        self._set_pill_visible(self.lb_blind_pill, self._blind_pill_action, enabled)
        if hasattr(self._win, "_events_source_model") and (src := self._win._events_source_model()) is not None:
            src.set_mask_image_paths(enabled)
        menu_options.update_windows_title(self._win)
        if getattr(self._win, "project", False) and not getattr(self._win, "observationId", ""):
            self.refresh_hub()
        elif getattr(self._win, "playerType", "") == cfg.IMAGES:
            self.sync_images_state()
            if getattr(self._win, "dw_player", None) and getattr(self._win, "images_list", None) and hasattr(self._win, "extract_frame"):
                self._win.extract_frame(self._win.dw_player[0])
        elif getattr(self._win, "playerType", "") in cfg.VIEWERS and getattr(self._win, "observationId", ""):
            self.lb_viewer_info.setText(f"View-only mode — {self.blind_label_for(self._win.observationId)}")

    def pick_next_uncoded_random(self, *, seed: int | None = None) -> str | None:
        obs_map = (getattr(self._win, "pj", None) or {}).get(cfg.OBSERVATIONS, {})
        uncoded = sorted(oid for oid, obs in obs_map.items() if not obs.get(cfg.EVENTS))
        return (random.Random(seed) if seed is not None else random).choice(uncoded) if uncoded else None

    def open_next_uncoded_random(self, *, seed: int | None = None) -> str | None:
        if not (obs_id := self.pick_next_uncoded_random(seed=seed)):
            self._win.statusbar.showMessage("All observations already have coded events", 4000)
            return None
        from . import observation_operations

        observation_operations.load_observation(self._win, obs_id, cfg.OBS_START)
        return obs_id

    def _relink_media_clicked(self) -> None:
        from . import workspace_ux

        workspace_ux.relink_missing_media_action(self._win)
        self.refresh_hub()

    def _update_hub_buttons(self) -> None:
        sel = self.hub_table.selectionModel()
        has_sel = bool(sel is not None and sel.selectedRows())
        self.btn_hub_open.setEnabled(has_sel)
        self.btn_hub_open.setToolTip(
            "Open the selected observation" if has_sel else "Select an observation in the list to open it"
        )

    def _open_hub_row(self, row: int) -> None:
        if 0 <= row < self.hub_table.rowCount() and (item := self.hub_table.item(row, 0)) is not None and (obs_id := item.data(Qt.ItemDataRole.UserRole)):
            from . import observation_operations

            observation_operations.load_observation(self._win, obs_id, cfg.OBS_START)

    def refresh_hub(self) -> None:
        pj = getattr(self._win, "pj", None) or {}
        obs_map, ethogram = pj.get(cfg.OBSERVATIONS, {}), pj.get(cfg.ETHOGRAM, {})
        proj_file, blind = getattr(self._win, "projectFileName", "") or "", bool(getattr(self._win, "blind_mode_enabled", False))
        if blind:
            self._ensure_blind_aliases()
            proj_title, ordered_ids = "Blind Session", sorted(obs_map.keys(), key=lambda oid: self._blind_aliases.get(oid, oid))
        else:
            proj_title = pj.get(cfg.PROJECT_NAME) or (Path(proj_file).stem if proj_file else "Unnamed project")
            ordered_ids = sorted(obs_map.keys())
        n = len(ordered_ids)
        self.lb_hub_title.setText(proj_title)
        self.lb_hub_count.setText(f"{n} observation{'s' * (n != 1)}")
        has_project = bool(getattr(self._win, "project", False))
        has_uncoded = any(not obs_map[oid].get(cfg.EVENTS) for oid in ordered_ids)
        self.btn_hub_add_folder.setEnabled(has_project)
        self.btn_hub_add_folder.setToolTip(
            "Create observations from all media files in a folder"
            if has_project
            else "Open or create a project before importing a media folder"
        )
        self.btn_hub_time_budget.setEnabled(n > 0)
        self.btn_hub_time_budget.setToolTip(
            "Compute time budget across observations in this project"
            if n > 0
            else "Add at least one observation to compute a time budget"
        )
        self.btn_hub_next_uncoded.setEnabled(has_uncoded)
        self.btn_hub_next_uncoded.setToolTip(
            "Open a random observation with no coded events yet"
            if has_uncoded
            else ("Add an observation first — no uncoded observations available" if n == 0 else "All observations already have coded events")
        )
        missing_count = 0
        self.hub_table.setRowCount(n)
        for row, oid in enumerate(ordered_ids):
            obs = obs_map[oid]
            dur_s = _obs_duration_seconds(obs)
            media_lbl, is_missing = _obs_media_status(obs, proj_file)
            missing_count += int(is_missing)
            iv_text = ", ".join(f"{k}={v}" for k, v in (obs.get(cfg.INDEPENDENT_VARIABLES) or {}).items() if str(v).strip()) or "—"
            vals = (
                self.blind_label_for(oid), _obs_status_label(oid, obs, ethogram, dur_s), str(obs.get(cfg.TYPE, "")),
                format_mmss(dur_s), str(len(obs.get(cfg.EVENTS, ()))), "Masked" if blind else media_lbl, "Masked" if blind else iv_text,
            )
            t_tokens = theme.THEME_TOKENS[theme.active_theme()]
            for col, text in enumerate(vals):
                cell = qtw.QTableWidgetItem(text)
                if col == 0:
                    cell.setData(Qt.ItemDataRole.UserRole, oid)
                elif col == 1 and text == "Unpaired":
                    cell.setBackground(QBrush(QColor(t_tokens["amber_bg"])))
                    cell.setForeground(QBrush(QColor(t_tokens["amber_fg"])))
                    f = QFont(cell.font())
                    f.setBold(True)
                    cell.setFont(f)
                elif col == 3 and dur_s > 0:
                    cell.setToolTip(f"{format_mmss(dur_s)} ({dur_s:.3f} s)")
                self.hub_table.setItem(row, col, cell)
        verb = "has" if missing_count == 1 else "have"
        self.lb_hub_relink.setText(f"{missing_count} observation{'s' * (missing_count != 1)} {verb} missing media files.")
        self.hub_relink_banner.setVisible(bool(missing_count and not blind))
        if n > 0 and self.hub_table.currentRow() < 0:
            self.hub_table.selectRow(0)
        self._update_hub_buttons()

    # --- Page 2: Observation Studio (MEDIA / LIVE / IMAGES / VIEWER) ---
    def _build_studio_page(self) -> None:
        self.page_studio = qtw.QWidget(self, objectName="studioPage")
        self.studio_stack = qtw.QStackedWidget(self.page_studio)
        self.active_states_bar = coding_inspector.ActiveStatesBar(self.page_studio)
        _box(qtw.QVBoxLayout, self.page_studio, spacing=0).addWidget(self.studio_stack, 1)
        self._build_media_subpage()
        self._build_live_subpage()
        self._build_images_subpage()
        self._build_viewer_subpage()
        self._media_states_slot.addWidget(self.active_states_bar)
        self.addWidget(self.page_studio)

    def _build_media_subpage(self) -> None:
        self.page_media = qtw.QWidget(self.studio_stack)
        mlay = _box(qtw.QVBoxLayout, self.page_media, spacing=0)
        self.media_splitter = qtw.QSplitter(Qt.Orientation.Vertical, self.page_media)
        self.media_splitter.setObjectName("studioMediaSplitter")
        media_top = qtw.QWidget(self.media_splitter)
        t_outer = _box(qtw.QVBoxLayout, media_top, spacing=0)
        self.media_stage = qtw.QWidget(media_top, objectName="studioMediaStage")
        self.media_stage.setSizePolicy(qtw.QSizePolicy.Policy.Expanding, qtw.QSizePolicy.Policy.Expanding)
        self.media_grid = qtw.QGridLayout(self.media_stage)
        self.media_grid.setContentsMargins(2, 2, 2, 2)
        self.media_grid.setSpacing(4)
        t_outer.addWidget(self.media_stage, 1)

        self.transport_bar = qtw.QWidget(media_top, objectName="studioTransportBar")
        self.transport_bar.setMinimumWidth(0)
        self.transport_bar.setSizePolicy(qtw.QSizePolicy.Policy.Ignored, qtw.QSizePolicy.Policy.Fixed)
        tlay = _box(qtw.QVBoxLayout, self.transport_bar, (6, 2, 6, 3), 2)
        self.scrub_layout = _box(qtw.QHBoxLayout, spacing=0)
        tlay.addLayout(self.scrub_layout)
        readout_row, ctrl = _box(qtw.QHBoxLayout, spacing=4), _box(qtw.QHBoxLayout, spacing=4)

        def _tbtn(label: str, tip: str, cb, *, checkable: bool = False, row: qtw.QHBoxLayout = ctrl) -> qtw.QToolButton:
            b = _no_focus(qtw.QToolButton(self.transport_bar, text=label, toolTip=tip, checkable=checkable))
            b.setFixedHeight(24)
            b.clicked.connect(cb)
            row.addWidget(b)
            return b

        self.lb_studio_timecode = _label("", self.transport_bar, pt=9, mono=True, name="studioTimecode")
        self.lb_studio_timecode.setTextFormat(Qt.TextFormat.RichText)
        self._render_studio_timecode()
        readout_row.addWidget(self.lb_studio_timecode)
        readout_row.addStretch(1)
        self.cb_speed = _no_focus(qtw.QComboBox(self.transport_bar, toolTip="Playback speed"))
        for rate in SPEED_PRESETS:
            self.cb_speed.addItem(f"{rate:g}×", rate)
        self.cb_speed.setCurrentIndex(SPEED_PRESETS.index(1.0))
        self.cb_speed.currentIndexChanged.connect(lambda i: self.set_play_rate(float(r)) if (r := self.cb_speed.itemData(i)) is not None else None)
        readout_row.addWidget(self.cb_speed)
        self.btn_slowmo = _tbtn("0.5×", "Toggle 0.5× / 1× slow motion (Q)", self.toggle_slowmo, checkable=True, row=readout_row)
        self.btn_zoom = _tbtn("1×", "Cycle video zoom (1× / 2× / 3×)", self.cycle_zoom, row=readout_row)
        self.btn_offset = _tbtn("Offset", "Adjust multi-camera player time offsets", self._open_player_offset, row=readout_row)
        self.btn_offset.setVisible(False)
        self.btn_mute = _tbtn("Mute", "Toggle mute on active player", self._toggle_active_mute, row=readout_row)
        self.sl_volume = _no_focus(qtw.QSlider(Qt.Orientation.Horizontal, self.transport_bar, toolTip="Active player volume"))
        self.sl_volume.setRange(0, 100)
        self.sl_volume.setValue(50)
        self.sl_volume.setMaximumWidth(80)
        self.sl_volume.sliderMoved.connect(self._on_volume_slider_moved)
        readout_row.addWidget(self.sl_volume)

        self.btn_play = _tbtn("Play", "Play / Pause (Space)", lambda: self._win.play_activated())
        self.btn_play.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_back_5s = _tbtn("−5s", "Jump backward 5 s", lambda: self.seek_relative(-5.0))
        self.btn_back_1s = _tbtn("−1s", "Jump backward 1 s (Shift+←)", lambda: self.seek_relative(-1.0))
        self.btn_prev_frame = _tbtn("◂1f", "Previous frame (←)", lambda: self._win.previous_frame())
        self.btn_next_frame = _tbtn("1f▸", "Next frame (→)", lambda: self._win.next_frame())
        self.btn_fwd_1s = _tbtn("+1s", "Jump forward 1 s (Shift+→)", lambda: self.seek_relative(1.0))
        self.btn_fwd_5s = _tbtn("+5s", "Jump forward 5 s", lambda: self.seek_relative(5.0))
        self.btn_replay_snippet = _tbtn("±1.5s", "Replay selected event (±1.5 s) and pause", self.replay_selected_snippet)
        ctrl.addStretch(1)
        self.btn_timeline = _tbtn("Timeline", "Show or hide bottom timeline strip", self.toggle_media_timeline, checkable=True)
        self.btn_timeline.setChecked(True)
        self.btn_snapshot = _tbtn("Snap", "Save video snapshot", self._take_snapshot)
        tlay.addLayout(readout_row)
        tlay.addLayout(ctrl)
        t_outer.addWidget(self.transport_bar, 0)
        self._media_states_slot = _box(qtw.QVBoxLayout, spacing=0)
        t_outer.addLayout(self._media_states_slot)

        self.media_timeline = timeline_widget.TimelineWidget(self.media_splitter)
        self.media_timeline.setObjectName("studioMediaTimeline")
        self.media_timeline.setMinimumHeight(128)
        self.media_timeline.observation_type = cfg.MEDIA
        if hasattr(self._win, "signal_from_widget"):
            self.media_timeline.sendEvent.connect(self._win.signal_from_widget)
        self.media_timeline.audioToggled.connect(self.toggle_media_audio)
        for w in (media_top, self.media_timeline):
            self.media_splitter.addWidget(w)
        self.media_splitter.setCollapsible(1, True)
        self.media_splitter.setStretchFactor(0, 4)
        self.media_splitter.setStretchFactor(1, 1)
        self.media_splitter.setSizes([855, 130])
        mlay.addWidget(self.media_splitter, 1)
        self.studio_stack.addWidget(self.page_media)

    def _build_live_subpage(self) -> None:
        self.page_live = qtw.QWidget(self.studio_stack)
        outer = _box(qtw.QVBoxLayout, self.page_live, (16, 12, 16, 12), 12)
        card = qtw.QFrame(self.page_live, objectName="studioLiveStage")
        card.setMaximumWidth(560)
        clay = _box(qtw.QVBoxLayout, card, (32, 24, 32, 24), 12)
        self.lb_live_timer = _label("00:00:00.000", card, pt=48, mono=True, center=True)
        self.lb_live_scan = _label("", card, center=True)
        self.lb_live_scan.setVisible(False)
        self.btn_live_toggle = _no_focus(qtw.QPushButton("Start live observation", card, objectName="studioWelcomePrimary"))
        self.btn_live_toggle.setMinimumHeight(46)
        self.btn_live_toggle.clicked.connect(lambda: self._win.start_live_observation())
        for w in (
            _label("LIVE OBSERVATION", card, center=True), self.lb_live_timer, self.lb_live_scan,
            self.btn_live_toggle, _label("Press Space to start or stop · Use ethogram keys to log events", card, wrap=True, center=True),
        ):
            clay.addWidget(w)
        row = _box(qtw.QHBoxLayout, spacing=0)
        row.addStretch(1)
        row.addWidget(card)
        row.addStretch(1)
        outer.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)
        self._live_states_slot = _box(qtw.QVBoxLayout, spacing=0)
        outer.addLayout(self._live_states_slot)
        self.live_timeline = timeline_widget.TimelineWidget(self.page_live)
        self.live_timeline.btn_audio.setVisible(False)
        self.live_timeline.setObjectName("studioLiveTimeline")
        self.live_timeline.setMinimumHeight(140)
        self.live_timeline.setMaximumHeight(240)
        self.live_timeline.groupby = "behaviors"
        self.live_timeline.interval = 60
        self.live_timeline.cursor_color = cfg.REALTIME_PLOT_CURSOR_COLOR
        self.live_timeline.observation_type = cfg.LIVE
        self.live_timeline.point_event_plot_duration = cfg.POINT_EVENT_PLOT_DURATION
        self.live_timeline.point_event_plot_color = cfg.POINT_EVENT_PLOT_COLOR
        if hasattr(self._win, "signal_from_widget"):
            self.live_timeline.sendEvent.connect(self._win.signal_from_widget)
        outer.addWidget(self.live_timeline, 1)
        self.studio_stack.addWidget(self.page_live)

    def _build_images_subpage(self) -> None:
        self.page_images = qtw.QWidget(self.studio_stack)
        ilay = _box(qtw.QVBoxLayout, self.page_images, spacing=0)
        self.image_stage = qtw.QWidget(self.page_images, objectName="studioImageStage")
        self.image_stage.setSizePolicy(qtw.QSizePolicy.Policy.Expanding, qtw.QSizePolicy.Policy.Expanding)
        self.image_grid = qtw.QGridLayout(self.image_stage)
        self.image_grid.setContentsMargins(4, 4, 4, 4)
        ilay.addWidget(self.image_stage, 1)

        self.images_bar = qtw.QWidget(self.page_images, objectName="studioImagesBar")
        bar = _box(qtw.QHBoxLayout, self.images_bar, (8, 6, 8, 6), 6)

        def _ibtn(label: str, tip: str, cb) -> qtw.QPushButton:
            b = _no_focus(qtw.QPushButton(label, self.images_bar, toolTip=tip))
            b.clicked.connect(cb)
            bar.addWidget(b)
            return b

        self.btn_img_prev_dir = _ibtn("Prev Folder", "Previous image directory (Page Down)", lambda: self._win.previous_media_file())
        self.btn_img_prev = _ibtn("Prev Image", "Previous image (←)", lambda: self._win.previous_frame())
        self.btn_img_next = _ibtn("Next Image", "Next image (→)", lambda: self._win.next_frame())
        self.btn_img_next_dir = _ibtn("Next Folder", "Next image directory (Page Up)", lambda: self._win.next_media_file())
        self.lb_images_info = _label("Image 0 / 0", self.images_bar, pt=10, mono=True)
        bar.addWidget(self.lb_images_info)
        bar.addStretch(1)
        self.btn_img_zoom = _ibtn("Fit", "Cycle image zoom", self._cycle_image_zoom)
        self.btn_img_snapshot = _ibtn("Snap", "Save copy of current image", self._take_snapshot)
        ilay.addWidget(self.images_bar, 0)
        self.studio_stack.addWidget(self.page_images)

    def _build_viewer_subpage(self) -> None:
        self.page_viewer = qtw.QWidget(self.studio_stack)
        box = qtw.QWidget(self.page_viewer)
        vlay = _box(qtw.QVBoxLayout, box, spacing=10)
        self.lb_viewer_info = _label("View-only observation mode", box, center=True)
        btn_close = _no_focus(qtw.QPushButton("Close Observation", box))
        btn_close.clicked.connect(lambda: self._win.actionClose_observation.trigger())
        vlay.addWidget(self.lb_viewer_info)
        vlay.addWidget(btn_close, alignment=Qt.AlignmentFlag.AlignCenter)
        _centered_card(self.page_viewer, box)
        self.studio_stack.addWidget(self.page_viewer)

    # --- Save-State & Blind-Mode Status Pills ---
    def _set_pill_visible(self, label: qtw.QLabel, action: Any, visible: bool) -> None:
        if action is not None:
            action.setVisible(visible)
        label.setVisible(visible)

    def _install_status_pills(self) -> None:
        self.lb_blind_pill = _label("Blind Mode", self._win, name="studioBlindPill")
        self.lb_blind_pill.setVisible(False)
        self.lb_save_state = _label("", self._win, name="studioSavePill")
        self.lb_save_state.setProperty("saveState", "idle")
        self.lb_save_state.setVisible(False)
        self._win.lb_save_state = self.lb_save_state
        self._blind_pill_action = self._save_pill_action = None
        if hasattr(self._win, "toolBar"):
            spacer = qtw.QWidget(self._win.toolBar)
            spacer.setObjectName("studioToolbarSpacer")
            spacer.setSizePolicy(qtw.QSizePolicy.Policy.Expanding, qtw.QSizePolicy.Policy.Preferred)
            self._win.toolBar.addWidget(spacer)
            self._blind_pill_action = self._win.toolBar.addWidget(self.lb_blind_pill)
            self._blind_pill_action.setVisible(False)
            self._save_pill_action = self._win.toolBar.addWidget(self.lb_save_state)
            self._save_pill_action.setVisible(False)
        elif hasattr(self._win, "statusbar"):
            self._win.statusbar.addPermanentWidget(self.lb_blind_pill)
            self._win.statusbar.addPermanentWidget(self.lb_save_state)

    def _render_studio_timecode(self) -> None:
        self.lb_studio_timecode.setText(format_studio_timecode_html(*self._last_timecode_args))
        self.lb_studio_timecode.setToolTip(format_studio_timecode_plain(*self._last_timecode_args))

    def relayout(self) -> None:
        """Invalidate nested layout caches after stylesheet border-width changes (e.g. high_contrast)."""
        self._render_studio_timecode()
        for w in self.findChildren(qtw.QWidget):
            if (lay := w.layout()) is not None:
                lay.invalidate()
            w.updateGeometry()
        if (cur := self.currentWidget()) is not None and cur.layout() is not None:
            cur.layout().activate()
        if (tb := getattr(self._win, "toolBar", None)) is not None and tb.layout() is not None:
            tb.layout().invalidate()
            tb.layout().activate()

    def on_save_state_changed(self, state: str, ts: float) -> None:
        prev_state = self._save_state
        self._save_state, self._last_saved_ts = state, ts
        if state != prev_state:
            self.lb_save_state.setProperty("saveState", state)
            with contextlib.suppress(RuntimeError):
                self.lb_save_state.style().unpolish(self.lb_save_state)
                self.lb_save_state.style().polish(self.lb_save_state)
        self._refresh_save_pill_text()
        if state == "saved" and ts > 0 and getattr(self._win, "project", False):
            if not self._save_age_timer.isActive():
                self._save_age_timer.start()
        else:
            self._save_age_timer.stop()

    def _refresh_save_pill_text(self) -> None:
        if self._save_state == "idle" or not getattr(self._win, "project", False):
            self._set_pill_visible(self.lb_save_state, self._save_pill_action, False)
            self.lb_save_state.setText("")
            self._save_age_timer.stop()
            return
        self._set_pill_visible(self.lb_save_state, self._save_pill_action, True)
        labels = {"saving": "● Saving…", "unsaved": "● Unsaved", "failed": "● Save failed"}
        if self._save_state == "saved":
            if self._last_saved_ts > 0:
                age = max(0, int(time.time() - self._last_saved_ts))
                self.lb_save_state.setText(f"● Saved · {f'{age} s ago' if age < 60 else f'{age // 60} m ago'}")
            else:
                self.lb_save_state.setText("● Saved")
        elif self._save_state in labels:
            self.lb_save_state.setText(labels[self._save_state])

    # --- Mounting & Player Lifecycle ---
    def mount_video_slider(self, slider: qtw.QSlider) -> None:
        self.unmount_video_slider()
        self._mounted_slider = _no_focus(slider)
        self.scrub_layout.addWidget(slider, 1)
        slider.setVisible(True)

    def unmount_video_slider(self, slider: qtw.QSlider | None = None) -> None:
        if (target := slider or self._mounted_slider) is not None:
            self.scrub_layout.removeWidget(target)
        if target is self._mounted_slider or slider is None:
            self._mounted_slider = None

    def is_player_mounted(self, dw: qtw.QDockWidget) -> bool:
        return dw in self._mounted_players

    def release_players(self) -> None:
        for dw in self._mounted_players:
            for ctrl_name in ("volume_slider", "mute_button"):
                if (cw := getattr(dw, ctrl_name, None)) is not None:
                    cw.setVisible(True)
        for grid in (self.media_grid, self.image_grid):
            while grid.count():
                if (item := grid.takeAt(0)) and (w := item.widget()) is not None:
                    w.setParent(None)
        self._mounted_players, self._replay_stop_at = [], None

    def mount_media_players(self, players: list[qtw.QDockWidget]) -> None:
        self.setCurrentIndex(PAGE_STUDIO)
        self.studio_stack.setCurrentIndex(STUDIO_MEDIA)
        for grid in (self.media_grid, self.image_grid):
            while grid.count():
                grid.takeAt(0)
        self._mounted_players, n = list(players), len(players)
        self._win.current_player = min(max(0, int(getattr(self._win, "current_player", 0))), max(0, n - 1))
        cols = 1 if n <= 1 else (2 if n <= 4 else (3 if n <= 6 else 4))
        for idx, dw in enumerate(players):
            if hasattr(self._win, "removeDockWidget"):
                self._win.removeDockWidget(dw)
            dw.setFloating(False)
            dw.setTitleBarWidget(qtw.QWidget(dw))
            dw.setSizePolicy(qtw.QSizePolicy.Policy.Expanding, qtw.QSizePolicy.Policy.Expanding)
            if hasattr(dw, "hlayout"):
                dw.hlayout.setContentsMargins(0, 0, 0, 0)
            for ctrl_name in ("volume_slider", "mute_button"):
                if (cw := getattr(dw, ctrl_name, None)) is not None:
                    cw.setVisible(False)
            self.media_grid.addWidget(dw, *divmod(idx, cols))
            dw.setVisible(True)
        self.btn_offset.setVisible(n > 1)
        self.sync_active_player()

    def mount_image_player(self, dw: qtw.QDockWidget) -> None:
        self.setCurrentIndex(PAGE_STUDIO)
        self.studio_stack.setCurrentIndex(STUDIO_IMAGES)
        self.release_players()
        if hasattr(self._win, "removeDockWidget"):
            self._win.removeDockWidget(dw)
        dw.setFloating(False)
        dw.setTitleBarWidget(qtw.QWidget(dw))
        dw.setSizePolicy(qtw.QSizePolicy.Policy.Expanding, qtw.QSizePolicy.Policy.Expanding)
        self.image_grid.addWidget(dw, 0, 0)
        self._mounted_players = [dw]
        dw.setVisible(True)

    # --- Transport & Studio Controls ---
    def _active_idx(self) -> int:
        return min(max(0, getattr(self._win, "current_player", 0)), len(self._win.dw_player) - 1)

    def seek_relative(self, delta_s: float) -> None:
        win = self._win
        if getattr(win, "playerType", "") != cfg.MEDIA or not getattr(win, "dw_player", None):
            return
        self._replay_stop_at = None
        cur = win.getLaps()
        target = max(dec(0), (dec(0) if cur is None or cur.is_nan() else cur) + dec(str(delta_s)))
        if getattr(win.dw_player[0], "media_durations", None) and (total := dec(sum(win.dw_player[0].media_durations)) / dec(1000)) > 0:
            target = min(total, target)
        win.seek_mediaplayer(target)

    def replay_selected_snippet(self) -> None:
        win = self._win
        if getattr(win, "playerType", "") != cfg.MEDIA or not getattr(win, "dw_player", None):
            return
        store, sel = getattr(win, "event_store", None), win.tv_events.selectionModel()
        if store is None or not store.events or sel is None or not sel.selectedRows():
            return
        model, p_row = win.tv_events.model(), sel.selectedRows()[0].row()
        src_row = model.map_proxy_to_source(p_row) if hasattr(model, "map_proxy_to_source") else p_row
        if not (0 <= src_row < len(store.events)) or (t_val := dec(str((ev := store.events[src_row])[cfg.EVENT_TIME_FIELD_IDX]))).is_nan():
            return
        t_start = t_end = float(t_val)
        if (code := ev[cfg.EVENT_BEHAVIOR_FIELD_IDX]) in set(getattr(win, "state_behaviors_codes", ()) or ()):
            key = (ev[cfg.EVENT_SUBJECT_FIELD_IDX], code, ev[cfg.EVENT_MODIFIER_FIELD_IDX])
            parity = store.state_occurrence_parity(src_row)
            if parity is None:
                parity = sum(
                    1
                    for prev in store.events[:src_row]
                    if (prev[cfg.EVENT_SUBJECT_FIELD_IDX], prev[cfg.EVENT_BEHAVIOR_FIELD_IDX], prev[cfg.EVENT_MODIFIER_FIELD_IDX]) == key
                ) & 1
            if parity == 1:
                for prev in reversed(store.events[:src_row]):
                    if (prev[cfg.EVENT_SUBJECT_FIELD_IDX], prev[cfg.EVENT_BEHAVIOR_FIELD_IDX], prev[cfg.EVENT_MODIFIER_FIELD_IDX]) == key:
                        if not (t_prev := dec(str(prev[cfg.EVENT_TIME_FIELD_IDX]))).is_nan():
                            t_start = float(t_prev)
                        break
            else:
                for nxt in store.events[src_row + 1 :]:
                    if (nxt[cfg.EVENT_SUBJECT_FIELD_IDX], nxt[cfg.EVENT_BEHAVIOR_FIELD_IDX], nxt[cfg.EVENT_MODIFIER_FIELD_IDX]) == key:
                        if not (t_nxt := dec(str(nxt[cfg.EVENT_TIME_FIELD_IDX]))).is_nan():
                            t_end = float(t_nxt)
                        break
            if t_start > t_end:
                t_start, t_end = t_end, t_start
        offset = float(win.pj.get(cfg.OBSERVATIONS, {}).get(win.observationId, {}).get(cfg.TIME_OFFSET, 0) or 0)
        seek_start = max(0.0, t_start - 1.5 - offset)
        self._replay_stop_at = max(seek_start + 0.1, t_end + 1.5 - offset)
        win.seek_mediaplayer(dec(f"{seek_start:.3f}"))
        win.play_video()

    def set_play_rate(self, rate: float) -> None:
        win = self._win
        if getattr(win, "playerType", "") != cfg.MEDIA or not getattr(win, "dw_player", None):
            return
        win.play_rate = float(rate)
        for dw in win.dw_player:
            dw.player.speed = win.play_rate
        from . import video_operations

        video_operations.display_play_rate(win)

    def has_assigned_coding_shortcut(self, seq: QKeySequence | None = None, text: str = "") -> bool:
        """Return True if seq or literal text matches any assigned behavior or subject key in the active project."""
        pj = getattr(self._win, "pj", None) or {}
        seq_portable = seq.toString(QKeySequence.SequenceFormat.PortableText) if seq is not None and not seq.isEmpty() else ""
        for bound in (
            *(b.get(cfg.BEHAVIOR_KEY, "") for b in pj.get(cfg.ETHOGRAM, {}).values()),
            *(s.get(cfg.SUBJECT_KEY, "") for s in pj.get(cfg.SUBJECTS, {}).values()),
        ):
            if not bound:
                continue
            if len(bound) == 1:
                if text and bound == text:
                    return True
            elif seq is not None and not seq.isEmpty():
                bseq = QKeySequence(bound)
                if bseq == seq or (seq_portable and bseq.toString(QKeySequence.SequenceFormat.PortableText) == seq_portable):
                    return True
            elif text == "Q" and QKeySequence(bound) == QKeySequence("Shift+Q"):
                return True
        return False

    def can_use_slowmo_key(self, ch: str, seq: QKeySequence | None = None) -> bool:
        return not self.has_assigned_coding_shortcut(seq=seq, text=ch)

    def toggle_slowmo(self) -> None:
        if getattr(self._win, "playerType", "") != cfg.MEDIA:
            return
        cur = float(getattr(self._win, "play_rate", 1.0))
        if abs(cur - 0.5) < 0.01:
            target = self._pre_slowmo_rate if abs(self._pre_slowmo_rate - 0.5) >= 0.01 else 1.0
        else:
            self._pre_slowmo_rate, target = cur, 0.5
        self.set_play_rate(target)

    def cycle_zoom(self) -> None:
        win = self._win
        if getattr(win, "playerType", "") != cfg.MEDIA or not getattr(win, "dw_player", None):
            return
        idx = self._active_idx()
        win.current_player = idx
        cur_scale = 2 ** float(win.dw_player[idx].player.video_zoom or 0.0)
        win.dw_player[idx].player.video_zoom = math.log2(next((z for z in ZOOM_STEPS if z > cur_scale + 0.1), ZOOM_STEPS[0]))
        if hasattr(win, "update_project_zoom_pan_values"):
            win.update_project_zoom_pan_values()
        else:
            from . import video_operations

            video_operations.display_zoom_level(win)

    def _cycle_image_zoom(self) -> None:
        self._img_zoom_idx = (self._img_zoom_idx + 1) % 3
        scale = (1.0, 1.5, 2.0)[self._img_zoom_idx]
        self.btn_img_zoom.setText("Fit" if scale == 1.0 else f"{scale:g}×")
        win = self._win
        if getattr(win, "playerType", "") == cfg.IMAGES and getattr(win, "dw_player", None) and getattr(win, "images_list", None):
            dw = win.dw_player[0]
            dw.frame_viewer.setPixmap(
                QPixmap(win.images_list[win.image_idx]).scaled(
                    dw.frame_viewer.size() * scale, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            )

    def _open_player_offset(self) -> None:
        from . import video_operations

        video_operations.change_player_offset(self._win)

    def _take_snapshot(self) -> None:
        from . import video_operations

        video_operations.snapshot(self._win)

    def _toggle_active_mute(self) -> None:
        if getattr(self._win, "playerType", "") == cfg.MEDIA and getattr(self._win, "dw_player", None):
            self._win.dw_player[self._active_idx()].mute_action_triggered()
            self.sync_active_player()

    def _on_volume_slider_moved(self, value: int) -> None:
        win = self._win
        if getattr(win, "playerType", "") == cfg.MEDIA and getattr(win, "dw_player", None):
            idx = self._active_idx()
            win.set_volume(idx, value)
            if (vs := getattr(win.dw_player[idx], "volume_slider", None)) is not None:
                vs.blockSignals(True)
                vs.setValue(value)
                vs.blockSignals(False)

    # --- State Synchronization Hooks ---
    def sync_play_state(self) -> None:
        playing = bool(self._win.is_playing()) if (hasattr(self._win, "is_playing") and getattr(self._win, "dw_player", None)) else False
        self.btn_play.setText("Pause" if playing else "Play")
        self.btn_play.setIcon(QIcon(f":/{'pause' if playing else 'play'}_{gui_utilities.theme_mode(self._win)}"))

    def sync_play_rate(self) -> None:
        rate = float(getattr(self._win, "play_rate", 1.0))
        self.btn_slowmo.setChecked(abs(rate - 0.5) < 0.01)
        self.cb_speed.blockSignals(True)
        if (matched := next((i for i, r in enumerate(SPEED_PRESETS) if abs(r - rate) < 0.02), -1)) >= 0:
            self.cb_speed.setCurrentIndex(matched)
        self.cb_speed.blockSignals(False)

    def sync_zoom(self) -> None:
        if not (players := getattr(self._win, "dw_player", ()) or ()):
            return
        scale = 2 ** float(getattr(getattr(players[self._active_idx()], "player", None), "video_zoom", 0) or 0.0)
        self.btn_zoom.setText(f"{scale:.1f}×" if scale % 1 else f"{int(scale)}×")

    def sync_active_player(self) -> None:
        players = getattr(self._win, "dw_player", ()) or ()
        multi, accent = len(players) > 1, theme.THEME_TOKENS[theme.active_theme()]["accent"]
        self.btn_offset.setVisible(multi)
        cur = self._active_idx() if players else 0
        for i, dw in enumerate(players):
            if isinstance(dw, qtw.QDockWidget):
                dw.setStyleSheet(f"QDockWidget{{border:2px solid {accent};}}" if (multi and i == cur) else "QDockWidget{border:none;}")
        if players:
            p = getattr(players[cur], "player", None)
            self.btn_mute.setText("Unmute" if bool(getattr(p, "mute", False)) else "Mute")
            if (vol := getattr(p, "volume", None)) is not None:
                self.sl_volume.blockSignals(True)
                self.sl_volume.setValue(max(0, min(100, int(vol))))
                self.sl_volume.blockSignals(False)
            self.sync_zoom()

    # --- Embedded Media Timeline & On-Demand AudioPeakLoader ---
    def toggle_media_timeline(self, visible: bool | None = None) -> None:
        show = (not self.media_timeline.isVisible()) if visible is None else bool(visible)
        self.media_timeline.setVisible(show)
        self.btn_timeline.blockSignals(True)
        self.btn_timeline.setChecked(show)
        self.btn_timeline.blockSignals(False)
        if show:
            self.sync_media_timeline(force=True)
    def cancel_audio_loader(self) -> None:
        if self._audio_loader is not None:
            with contextlib.suppress(RuntimeError):
                self._audio_loader.cancel()
        self._audio_loaded_path = ""
        self.media_timeline.set_audio_pyramid(None)
        self.media_timeline.set_audio_peaks(None, None, 0.0)
    def _set_audio_btn_checked(self, checked: bool, tooltip: str = "") -> None:
        self._audio_enabled = checked
        self.media_timeline.btn_audio.blockSignals(True)
        self.media_timeline.btn_audio.setChecked(checked)
        if tooltip:
            self.media_timeline.btn_audio.setToolTip(tooltip)
        self.media_timeline.btn_audio.blockSignals(False)
    def toggle_media_audio(self, enabled: bool) -> None:
        self._audio_enabled = bool(enabled)
        if not self._audio_enabled:
            self.cancel_audio_loader()
            return self._set_audio_btn_checked(False, "Show or hide audio waveform strip")
        self.sync_media_audio()
    def _on_audio_peaks(self, pyramid: Any) -> None:
        if not self._audio_enabled:
            return
        if (p_path := getattr(pyramid, "media_path", "")) and self._audio_loaded_path and p_path != self._audio_loaded_path:
            return
        win = self._win
        off = None
        if getattr(win, "observationId", "") and getattr(win, "dw_player", None):
            base = float((win.pj or {}).get(cfg.OBSERVATIONS, {}).get(win.observationId, {}).get(cfg.TIME_OFFSET, 0) or 0)
            p_idx, cumul = getattr(win.dw_player[0].player, "playlist_pos", 0) or 0, getattr(win.dw_player[0], "cumul_media_durations_sec", None) or ()
            off = base + (float(cumul[p_idx]) if 0 <= p_idx < len(cumul) else 0.0)
        self.media_timeline.set_audio_pyramid(pyramid, self._audio_loaded_path, start_time_s=off)
        self.media_timeline.btn_audio.setToolTip(f"Audio waveform active ({Path(self._audio_loaded_path).name})")
    def _on_audio_failed(self, message: str) -> None:
        msg = f"Audio waveform unavailable: {message}"
        self.cancel_audio_loader()
        self._set_audio_btn_checked(False, msg)
        if hasattr(self._win, "statusbar"):
            self._win.statusbar.showMessage(msg, 5000)
    def sync_media_audio(self) -> None:
        win = self._win
        if not self._audio_enabled or getattr(win, "playerType", "") != cfg.MEDIA or not getattr(win, "dw_player", None):
            return self.cancel_audio_loader() if not self._audio_enabled else None
        media_path = win.current_media_path(0)[1] if hasattr(win, "current_media_path") else ""
        if not media_path or not Path(media_path).is_file():
            return self._on_audio_failed("media file not found")
        has_audio_map = (win.pj or {}).get(cfg.OBSERVATIONS, {}).get(getattr(win, "observationId", ""), {}).get(cfg.MEDIA_INFO, {}).get(cfg.HAS_AUDIO, {})
        if media_path in has_audio_map and not has_audio_map[media_path]:
            return self._on_audio_failed("no audio stream in current media file")
        if media_path == self._audio_loaded_path and getattr(self.media_timeline, "_audio_pyramid", None) is not None:
            return
        self.media_timeline.set_audio_pyramid(None, "")
        self._audio_loaded_path = media_path
        ff_bin = getattr(win, "ffmpeg_bin", "") or (found if (found_ok := util.check_ffmpeg_path())[0] and (found := found_ok[1]) else "")
        self.media_timeline.btn_audio.setToolTip("Loading audio waveform peaks…")
        if self._audio_loader is None:
            from . import audio_stream

            self._audio_loader = audio_stream.AudioPeakLoader(self)
            self._audio_loader.peaks_updated.connect(self._on_audio_peaks)
            self._audio_loader.finished.connect(self._on_audio_peaks)
            self._audio_loader.failed.connect(self._on_audio_failed)
        self._audio_loader.start(media_path, ff_bin, cache_dir=win._audio_cache_dir() if hasattr(win, "_audio_cache_dir") else None)
    def _configure_timeline(self, tl: timeline_widget.TimelineWidget, eth: dict[str, Any], *, force: bool = False) -> None:
        key = (id(eth), tuple((k, v.get(cfg.BEHAVIOR_CODE), v.get(cfg.TYPE), v.get(cfg.COLOR)) for k, v in eth.items() if isinstance(v, dict)), theme.active_theme())
        if force or key != self._tl_eth_key:
            self._tl_eth_key, self._tl_eth_states, self._tl_eth_colors = key, util.state_behavior_codes(eth), coding_inspector.behavior_colors(eth)
        tl.state_events_list, tl.behav_color = self._tl_eth_states, self._tl_eth_colors
        if hasattr(self._win, "_bind_timeline_widget") and getattr(tl, "event_store", None) is not getattr(self._win, "event_store", None):
            self._win._bind_timeline_widget(tl)
    def sync_media_timeline(self, current_time: float | dec | None = None, *, force: bool = False) -> None:
        win = self._win
        if getattr(win, "playerType", "") != cfg.MEDIA or not getattr(win, "observationId", ""):
            return
        pj = getattr(win, "pj", None) or {}
        obs = pj.get(cfg.OBSERVATIONS, {}).get(win.observationId, {})
        self._configure_timeline(self.media_timeline, pj.get(cfg.ETHOGRAM, {}), force=force)
        dur_key = (win.observationId, id(obs), len(obs.get(cfg.EVENTS, ())))
        if force or dur_key != self._media_dur_key:
            self._media_dur_key = dur_key
            self.media_timeline.set_media_duration(_obs_duration_seconds(obs))
        if current_time is None and hasattr(win, "getLaps") and getattr(win, "dw_player", None) and not (cur := win.getLaps()).is_nan():
            current_time = cur + dec(str(obs.get(cfg.TIME_OFFSET, 0) or 0))
        if current_time is not None:
            with contextlib.suppress(TypeError, ValueError):
                if not math.isnan(t_val := float(current_time)):
                    self.media_timeline.plot_events(t_val, force)
        if self._audio_enabled and getattr(win, "dw_player", None) and hasattr(win, "current_media_path") and (cm := win.current_media_path(0)[1]) and cm != self._audio_loaded_path:
            self.sync_media_audio()

    def sync_media_time(self, cur_s: float | dec | None, dur_s: float | dec | None, frame_idx: int | str) -> None:
        self._last_timecode_args = (cur_s, dur_s, frame_idx)
        self._render_studio_timecode()
        if dur_s is not None:
            with contextlib.suppress(TypeError, ValueError):
                self.media_timeline.set_media_duration(float(dur_s))
        if self._replay_stop_at is not None and cur_s is not None:
            try:
                if float(cur_s) >= self._replay_stop_at:
                    self._replay_stop_at = None
                    self._win.pause_video("Snippet replay finished")
            except (TypeError, ValueError):
                self._replay_stop_at = None

    def sync_live_state(self, current_time: dec | None = None) -> None:
        win = self._win
        if getattr(win, "playerType", "") != cfg.LIVE:
            return
        self.lb_live_timer.setText(win.lb_current_media_time.text() or "00:00:00.000")
        self.btn_live_toggle.setText(win.pb_live_obs.text() or "Start live observation")
        pj = getattr(win, "pj", None) or {}
        obs = pj.get(cfg.OBSERVATIONS, {}).get(getattr(win, "observationId", ""), {})
        cur = current_time if current_time is not None else (win.getLaps() if getattr(win, "liveObservationStarted", False) else dec(0))
        cur_valid = cur is not None and not cur.is_nan()
        if scan := (obs.get(cfg.SCAN_SAMPLING_TIME, 0) or 0):
            rem = max(0, int(scan) - (int(cur) % int(scan))) if cur_valid else int(scan)
            self.lb_live_scan.setText(f"Scan sampling: every {scan}s · next in {rem}s")
            self.lb_live_scan.setVisible(True)
        else:
            self.lb_live_scan.setVisible(False)
        if getattr(win, "observationId", "") and hasattr(win, "_bind_timeline_widget"):
            self._configure_timeline(self.live_timeline, pj.get(cfg.ETHOGRAM, {}))
            t_cur = float((cur if cur_valid else dec(0)) + dec(obs.get(cfg.TIME_OFFSET, 0)))
            self.live_timeline.plot_events(t_cur, True)

    def sync_images_state(self) -> None:
        win = self._win
        if getattr(win, "playerType", "") != cfg.IMAGES:
            return
        imgs, idx = getattr(win, "images_list", ()) or (), getattr(win, "image_idx", 0)
        parts = [f"Image {idx + 1} / {len(imgs)}" if imgs else "Image 0 / 0"]
        if imgs and 0 <= idx < len(imgs):
            obs = (getattr(win, "pj", None) or {}).get(cfg.OBSERVATIONS, {}).get(getattr(win, "observationId", ""), {})
            if obs.get(cfg.USE_EXIF_DATE, False):
                ts = util.extract_exif_DateTimeOriginal(imgs[idx])
                parts.append(f"EXIF {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))}" if ts != -1 else "EXIF NA")
            if not getattr(win, "blind_mode_enabled", False):
                parts.append(Path(imgs[idx]).name)
        self.lb_images_info.setText(" · ".join(parts))

    def _reset_studio_session(self, w: Any) -> None:
        self._tl_eth_key = self._media_dur_key = None
        self.live_timeline.set_event_store(None)
        self.media_timeline.set_event_store(None)
        self.cancel_audio_loader()
        self._set_audio_btn_checked(False, "Show or hide audio waveform strip")
        self.active_states_bar.clear_states()
        if (ci := getattr(w, "coding_inspector", None)) is not None:
            ci.on_observation_closed()
        self.release_players()
        self.unmount_video_slider()

    def sync_state(self, win: Any = None) -> None:
        w = self._win if win is None else win
        if hasattr(w, "w_logo"):
            w.w_logo.setVisible(False)
        if not getattr(w, "project", False):
            self._reset_studio_session(w)
            self.set_blind_mode(False)
            self.refresh_recent_projects()
            self.setCurrentIndex(PAGE_WELCOME)
            return
        if not getattr(w, "observationId", ""):
            self._reset_studio_session(w)
            for d in (w.dwEthogram, w.dwSubjects, w.dwEvents, w.dw_info):
                d.setVisible(False)
            self.refresh_hub()
            self.setCurrentIndex(PAGE_HUB)
            return
        prev_page = self.currentIndex()
        self.setCurrentIndex(PAGE_STUDIO)
        ptype = getattr(w, "playerType", "")
        if ptype != cfg.LIVE:
            self.live_timeline.set_event_store(None)
        if ptype != cfg.MEDIA:
            self.media_timeline.set_event_store(None)
            self.cancel_audio_loader()
            self._set_audio_btn_checked(False, "Show or hide audio waveform strip")
        if ptype == cfg.MEDIA:
            self._media_states_slot.addWidget(self.active_states_bar)
            self.studio_stack.setCurrentIndex(STUDIO_MEDIA)
            self.sync_play_state()
            self.sync_play_rate()
            self.sync_active_player()
            self.sync_media_timeline(force=True)
        elif ptype == cfg.LIVE:
            self._live_states_slot.addWidget(self.active_states_bar)
            self.studio_stack.setCurrentIndex(STUDIO_LIVE)
            self.sync_live_state()
        elif ptype == cfg.IMAGES:
            self.active_states_bar.clear_states()
            self.studio_stack.setCurrentIndex(STUDIO_IMAGES)
            self.sync_images_state()
        else:
            self.active_states_bar.clear_states()
            self.studio_stack.setCurrentIndex(STUDIO_VIEWER)
            self.lb_viewer_info.setText(f"View-only mode — {self.blind_label_for(w.observationId)}")
        if (ci := getattr(w, "coding_inspector", None)) is not None:
            ci.on_observation_loaded()
        if prev_page != PAGE_STUDIO and hasattr(w, "resizeDocks") and hasattr(w, "dwEthogram") and hasattr(w, "dwEvents"):
            w.resizeDocks([w.dwEthogram, w.dwEvents], [355, 388], Qt.Orientation.Horizontal)
