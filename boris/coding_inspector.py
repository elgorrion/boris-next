# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Wave 2 Coding Palette, Subject Pill Bar, ActiveStatesBar, OpDef Card & Instant-Apply Inspector."""

from __future__ import annotations

import ast
import contextlib
import math
from decimal import Decimal as dec
from typing import Any

from PySide6 import QtWidgets as qtw
from PySide6.QtCore import QEvent, QObject, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics

from . import column_visibility, event_operations, event_undo, theme, write_event
from . import config as cfg
from . import event_store as event_store_mod
from . import utilities as util

_NF = Qt.FocusPolicy.NoFocus
_ELAPSED_ROLE = int(Qt.ItemDataRole.UserRole) + 42


def behavior_colors(eth: dict[str, Any]) -> dict[str, str]:
    """Return canonical behavior -> Qt-valid hex color mapping for eth."""
    out: dict[str, str] = {}
    for i, b in enumerate(util.all_behaviors(eth)):
        raw = c if (c := util.behavior_user_color(eth, b)) is not None else cfg.BEHAVIORS_PLOT_COLORS[i % len(cfg.BEHAVIORS_PLOT_COLORS)]
        qc = theme.resolve_qt_color(raw)
        out[b] = qc.name() if qc.isValid() else raw
    return out


def _fmt_t(sec: float | dec, *, ms: bool = False) -> str:
    try:
        v = float(sec)
        if math.isnan(v) or math.isinf(v):
            raise ValueError
    except (TypeError, ValueError):
        return "NA" if ms else "00:00"
    tot, frac = divmod(round(abs(v) * 1000), 1000) if ms else (max(0, int(v)), 0)
    h, rem = divmod(tot, 3600)
    core = f"{h}:{rem // 60:02d}:{rem % 60:02d}" if h else f"{rem // 60:02d}:{rem % 60:02d}"
    return f"{'-' if v < 0 else ''}{core}.{frac:03d}" if ms else core


def _tbtn(parent: qtw.QWidget, text: str, tip: str, cb, *, checkable: bool = False, name: str = "") -> qtw.QToolButton:
    b = qtw.QToolButton(parent, text=text, toolTip=tip, checkable=checkable, focusPolicy=_NF, objectName=name)
    b.clicked.connect(cb)
    return b


def _box(cls, parent: qtw.QWidget | None = None, m: tuple[int, int, int, int] = (0, 0, 0, 0), s: int = 4, items: tuple = ()):
    lay = cls(parent) if parent is not None else cls()
    lay.setContentsMargins(*m)
    lay.setSpacing(s)
    for it in items:
        if it is None:
            lay.addStretch(1)
        elif isinstance(it, qtw.QLayout):
            lay.addLayout(it)
        else:
            lay.addWidget(it[0], it[1]) if isinstance(it, tuple) else lay.addWidget(it)
    return lay


def _clear_layout(lay: qtw.QLayout) -> None:
    while lay.count():
        if (w := lay.takeAt(0).widget()) is not None:
            w.setParent(None)
            w.deleteLater()


def _set_checked(btn: qtw.QAbstractButton, checked: bool) -> None:
    btn.blockSignals(True)
    btn.setChecked(checked)
    btn.blockSignals(False)


class _EthogramPaletteDelegate(qtw.QStyledItemDelegate):
    """Display-only [k], Pt/St, and active-state elapsed badge while keeping twEthogram.item(r, c).text() raw."""

    def initStyleOption(self, option, index) -> None:
        super().initStyleOption(option, index)
        col, txt = index.column(), str(option.text or "").strip()
        if col == 0 and txt:
            option.text = f"[{txt}]"
        elif col == 2:
            option.text = "St" if "state" in txt.lower() else ("Pt" if "point" in txt.lower() else txt)
        elif col == 6 and txt.startswith("{"):
            with contextlib.suppress(SyntaxError, ValueError):
                if isinstance(d := ast.literal_eval(txt), dict):
                    option.text = ", ".join(str(m.get("name") or f"Set {int(k) + 1 if str(k).isdigit() else k}") for k, m in d.items() if isinstance(m, dict))

    def paint(self, painter, option, index) -> None:
        elapsed = str(index.data(_ELAPSED_ROLE) or "") if index.column() == 1 else ""
        if not elapsed:
            return super().paint(painter, option, index)
        opt = qtw.QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        badge_w, style = opt.fontMetrics.horizontalAdvance(elapsed) + 12, (opt.widget.style() if opt.widget else qtw.QApplication.style())
        style.drawPrimitive(qtw.QStyle.PrimitiveElement.PE_PanelItemViewItem, opt, painter, opt.widget)
        text_opt = qtw.QStyleOptionViewItem(opt)
        text_opt.rect, text_opt.backgroundBrush = opt.rect.adjusted(0, 0, -badge_w, 0), QBrush(Qt.BrushStyle.NoBrush)
        super().paint(painter, text_opt, index)
        painter.save()
        painter.setFont(theme.cached_tabular_font())
        painter.setPen(opt.palette.highlightedText().color() if (opt.state & qtw.QStyle.StateFlag.State_Selected) else theme.state_cell_brush(cfg.START, is_bg=False).color())
        painter.drawText(opt.rect.adjusted(opt.rect.width() - badge_w, 0, -4, 0), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, elapsed)
        painter.restore()


class ActiveStatesBar(qtw.QFrame):
    """Conditional amber bar showing open states with direct End and Cancel buttons (0 px when idle)."""

    def __init__(self, parent: qtw.QWidget | None = None) -> None:
        super().__init__(parent, objectName="studioActiveStatesBar", visible=False)
        self._lay, self._sig, self._chip_labels = _box(qtw.QHBoxLayout, self, (8, 3, 8, 3), 6), [], []

    def clear_states(self) -> None:
        self._sig, self._chip_labels = [], []
        _clear_layout(self._lay)
        self.setVisible(False)

    def update_states(self, entries: list[tuple[str, str, str, int, dec, bool]], current_time: dec, on_end, on_cancel) -> None:
        if not entries:
            return self.clear_states() if (self._sig or self.isVisible()) else None
        sig = [(s, c, m, idx, paired) for s, c, m, idx, _t, paired in entries]
        if sig != self._sig:
            self.clear_states()
            self._sig = sig
            self._lay.addWidget(qtw.QLabel("Active:", self))
            for subj, code, mod, row_idx, start_t, is_paired in entries:
                chip = qtw.QWidget(self, objectName="activeStateChip")
                lb = qtw.QLabel(self._chip_text(subj, code, mod, start_t, current_time), chip)
                self._chip_labels.append(lb)
                items: tuple[qtw.QWidget, ...] = (lb,)
                if not is_paired:
                    b_end = _tbtn(chip, "End", f"Stop '{code}' now", lambda _c=False, s=subj, b=code, m=mod: on_end(s, b, m), name="btn_active_state_end")
                    b_del = _tbtn(chip, "×", f"Cancel unpaired start of '{code}'", lambda _c=False, r=row_idx: on_cancel(r), name="btn_active_state_cancel")
                    items = (lb, b_end, b_del)
                _box(qtw.QHBoxLayout, chip, s=3, items=items)
                self._lay.addWidget(chip)
            self._lay.addStretch(1)
        else:
            for lb, (subj, code, mod, _r, start_t, _p) in zip(self._chip_labels, entries):
                lb.setText(self._chip_text(subj, code, mod, start_t, current_time))
        self.setVisible(True)

    @staticmethod
    def _chip_text(subj: str, code: str, mod: str, start_t: dec, cur_t: dec) -> str:
        el = max(dec(0), cur_t - start_t) if (not cur_t.is_nan() and not start_t.is_nan()) else dec(0)
        mod_txt = " · ".join(mod.split("|")) if "|" in mod else mod
        return f"{f'{subj} · ' if subj else ''}{code}{f' ({mod_txt})' if mod_txt else ''} · {_fmt_t(start_t)} · {_fmt_t(el)}"


class CodingInspectorController(QObject):
    """Coordinates Left Dock Coding Palette, Subject Pills, ActiveStatesBar, Events Header & Instant-Apply Inspector."""

    def __init__(self, window: Any) -> None:
        super().__init__(window)
        self._win, self._subject_buttons, self._last_opdef_code = window, {}, ""
        self._eth_cols_compact, self._syncing_eth_cols, self._eth_vis_cols = None, False, ()
        self._active_row_idx = self._pair_start_idx = self._pair_end_idx = self._last_sel_model = self._last_events_click_pos = self._last_events_has_subj = None
        self._build_left_dock()
        self._build_right_dock()

    def _obs(self) -> dict[str, Any]:
        return (getattr(self._win, "pj", None) or {}).get(cfg.OBSERVATIONS, {}).get(getattr(self._win, "observationId", ""), {})

    def _meta(self) -> dict[str, dict[str, Any]]:
        return {str(v.get(cfg.BEHAVIOR_CODE, "")): v for v in ((getattr(self._win, "pj", None) or {}).get(cfg.ETHOGRAM, {})).values() if isinstance(v, dict)}

    def _build_left_dock(self) -> None:
        win = self._win
        self.subject_bar = qtw.QScrollArea(win.dockWidgetContents_3, objectName="codingSubjectBar", widgetResizable=True, visible=False, frameShape=qtw.QFrame.Shape.NoFrame, verticalScrollBarPolicy=Qt.ScrollBarPolicy.ScrollBarAlwaysOff, fixedHeight=32)
        self._subject_inner = qtw.QWidget(self.subject_bar)
        self._subject_lay = _box(qtw.QHBoxLayout, self._subject_inner, (0, 2, 0, 2), 4)
        self.subject_bar.setWidget(self._subject_inner)
        self.palette_header = qtw.QWidget(win.dockWidgetContents_3, objectName="codingPaletteHeader")
        self.ethogram_search = qtw.QLineEdit(self.palette_header, placeholderText="Filter behaviors...", clearButtonEnabled=True)
        self.ethogram_search.textChanged.connect(lambda _t: self.apply_ethogram_filter())
        self.ethogram_search.installEventFilter(self)
        self.ethogram_category = qtw.QComboBox(self.palette_header, focusPolicy=_NF, visible=False)
        self.ethogram_category.currentIndexChanged.connect(lambda _i: self.apply_ethogram_filter())
        self.btn_ethogram_columns = _tbtn(
            self.palette_header, "Cols 3/8",
            "Choose visible ethogram columns (Description, Type, Category, Modifiers, Excluded) — right-click column headers or click here",
            lambda: column_visibility.show_columns_menu(win.twEthogram, column_visibility.ETHOGRAM, self.btn_ethogram_columns.mapToGlobal(self.btn_ethogram_columns.rect().bottomLeft())),
            name="btnEthogramColumns",
        )
        self.btn_edit_ethogram = _tbtn(self.palette_header, "Edit", "Edit project ethogram", lambda: win.actionEdit_project.trigger())
        _box(qtw.QHBoxLayout, self.palette_header, (0, 2, 0, 2), 4, ((self.ethogram_search, 1), self.ethogram_category, self.btn_ethogram_columns, self.btn_edit_ethogram))
        if hasattr(win, "verticalLayout_5"):
            win.verticalLayout_5.setContentsMargins(4, 4, 4, 4)
        win.verticalLayout_4.insertWidget(0, self.subject_bar)
        win.verticalLayout_4.insertWidget(1, self.palette_header)
        win.twEthogram.verticalHeader().setVisible(False)
        win.twEthogram.setItemDelegate(_EthogramPaletteDelegate(win.twEthogram))
        win.twEthogram.setFocusPolicy(_NF)
        win.twEthogram.cellClicked.connect(lambda r, _c: self.show_behavior_definition(it.text()) if (it := win.twEthogram.item(r, 1)) else None)
        win.twEthogram.horizontalHeader().sectionResized.connect(self._on_ethogram_section_resized)

    def _build_right_dock(self) -> None:
        win = self._win
        self.events_header = qtw.QWidget(win.dockWidgetContents_2, objectName="codingEventsHeader")
        self.lb_events_count = qtw.QLabel("Events (0)", self.events_header)
        self.btn_events_unpaired = _tbtn(self.events_header, "", "Jump to next unpaired state event", self._jump_unpaired, name="eventsUnpairedPill")
        self.btn_events_unpaired.setVisible(False)
        self.btn_events_filter = _tbtn(self.events_header, "Filter (/)", "Toggle inline event filter (/)", lambda: (ief.clear_and_close() if ief.isVisible() else ief.open_and_focus(), self.refresh_events_header()) if (ief := getattr(win, "inline_event_filter", None)) is not None else None, checkable=True)
        _box(qtw.QHBoxLayout, self.events_header, (2, 2, 2, 2), 6, (self.lb_events_count, None, self.btn_events_unpaired, self.btn_events_filter))
        win.verticalLayout.insertWidget(0, self.events_header)
        self.inspector_panel = qtw.QWidget(win.splitter, objectName="codingInspectorPanel")
        self.opdef_card = qtw.QFrame(self.inspector_panel, objectName="codingOpDefCard")
        self.lb_opdef_title = qtw.QLabel("Operational Definition", self.opdef_card, wordWrap=True)
        f_bold = QFont(self.lb_opdef_title.font())
        f_bold.setBold(True)
        self.lb_opdef_title.setFont(f_bold)
        desc_scroll = qtw.QScrollArea(self.opdef_card, widgetResizable=True, frameShape=qtw.QFrame.Shape.NoFrame, maximumHeight=68)
        self.lb_opdef_desc = qtw.QLabel("Click a behavior or event to view its definition.", desc_scroll, wordWrap=True, alignment=Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        desc_scroll.setWidget(self.lb_opdef_desc)
        self.lb_opdef_excludes = qtw.QLabel("", self.opdef_card, wordWrap=True, visible=False)
        _box(qtw.QVBoxLayout, self.opdef_card, (8, 6, 8, 6), 3, (self.lb_opdef_title, desc_scroll, self.lb_opdef_excludes))
        self.event_editor = qtw.QFrame(self.inspector_panel, objectName="codingEventInspector")
        self.lb_inspector_header = qtw.QLabel("Select an event to inspect or nudge", self.event_editor, wordWrap=True, font=f_bold)
        mono = theme.tabular_monospace_font(point_size=9)
        self.row_primary, self.lb_primary_role, self.lb_primary_tc, self.btn_primary_m1f, self.btn_primary_p1f, self.btn_primary_go, self.btn_primary_set = self._make_boundary_row("Time", mono, False)
        self.row_end, self.lb_end_role, self.lb_end_tc, self.btn_end_m1f, self.btn_end_p1f, self.btn_end_go, self.btn_end_set = self._make_boundary_row("End", mono, True)
        self.btn_split = _tbtn(self.event_editor, "Split", "Split state bout at current playhead", self.split_selected_bout)
        self.btn_merge = _tbtn(self.event_editor, "Merge", "Merge with next consecutive bout of same behavior", self.merge_with_next_bout)
        self.btn_delete = _tbtn(self.event_editor, "Delete", "Delete selected event(s)", self.delete_selected_events)
        self.lb_inspector_error = qtw.QLabel("", self.event_editor, objectName="codingInspectorError", wordWrap=True, visible=False)
        _box(qtw.QVBoxLayout, self.event_editor, (8, 6, 8, 6), 4, (self.lb_inspector_header, self.row_primary, self.row_end, _box(qtw.QHBoxLayout, s=4, items=(self.btn_split, self.btn_merge, self.btn_delete, None)), self.lb_inspector_error))
        _box(qtw.QVBoxLayout, self.inspector_panel, (0, 4, 0, 0), 6, (self.opdef_card, self.event_editor, None))
        win.splitter.addWidget(self.inspector_panel)
        win.splitter.setCollapsible(1, True)
        win.splitter.setStretchFactor(0, 3)
        win.splitter.setStretchFactor(1, 2)
        for lay in (win.dockWidgetContents_2.layout(), win.verticalLayout):
            lay is not None and lay.setContentsMargins(0, 0, 0, 0)
        win.tv_events.verticalHeader().setVisible(False)
        win.tv_events.setIconSize(QSize(10, 10))
        win.tv_events.viewport().installEventFilter(self)
        win.tv_events.clicked.connect(self._on_events_clicked)
        self.refresh_inspector()

    def _make_boundary_row(self, label: str, mono: QFont, is_end: bool):
        row_w = qtw.QWidget(self.event_editor, visible=False)
        lb_role, lb_tc = qtw.QLabel(f"{label}:", row_w, minimumWidth=36), qtw.QLabel("00:00.000", row_w, font=mono)
        idx_fn = (lambda: self._pair_end_idx) if is_end else (lambda: self._pair_start_idx if self._pair_start_idx is not None else self._active_row_idx)
        btns = (
            _tbtn(row_w, "−1f", "Nudge 1 frame earlier", lambda: self.nudge_event(i, -1) if (i := idx_fn()) is not None else False),
            _tbtn(row_w, "+1f", "Nudge 1 frame later", lambda: self.nudge_event(i, 1) if (i := idx_fn()) is not None else False),
            _tbtn(row_w, "Go", "Seek playhead to this timestamp", lambda: self._seek_to_row(idx_fn())),
            _tbtn(row_w, "Set", "Move timestamp to current playhead", lambda: self.set_event_to_playhead(i) if (i := idx_fn()) is not None else False),
        )
        _box(qtw.QHBoxLayout, row_w, s=3, items=(lb_role, lb_tc, *btns, None))
        return (row_w, lb_role, lb_tc, *btns)

    def eventFilter(self, receiver, event) -> bool:
        ev_type = event.type()
        if ev_type == QEvent.Type.KeyPress and receiver is self.ethogram_search and event.key() == Qt.Key.Key_Escape:
            self.ethogram_search.clear()
            self.ethogram_search.clearFocus()
            return True
        if ev_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease) and receiver is self._win.tv_events.viewport():
            self._last_events_click_pos = event.position()
        return super().eventFilter(receiver, event)

    def _on_events_clicked(self, idx) -> None:
        if not idx.isValid():
            return
        win, click_pos, self._last_events_click_pos = self._win, self._last_events_click_pos, None
        m = win.tv_events.model()
        target_row = src_row = m.map_proxy_to_source(idx.row()) if hasattr(m, "map_proxy_to_source") else idx.row()
        if idx.column() == 0 and click_pos is not None and (store := getattr(win, "event_store", None)) is not None and 0 <= src_row < len(store.events):
            rect = win.tv_events.visualRect(idx)
            if rect.isValid() and rect.contains(int(click_pos.x()), int(click_pos.y())) and click_pos.x() >= rect.center().x():
                p_start, p_end = self._find_state_pair(store, src_row)
                target_row = p_end if (p_start == src_row and p_end is not None) else src_row
        self._seek_to_row(target_row)
        self.refresh_inspector()

    def _on_ethogram_section_resized(self, _col: int, old_size: int, new_size: int) -> None:
        if not self._syncing_eth_cols and (old_size == 0 or new_size == 0):
            tw = self._win.twEthogram
            if tuple(c for c in range(tw.columnCount()) if not tw.isColumnHidden(c)) != self._eth_vis_cols:
                self._sync_ethogram_column_layout()

    def _sync_ethogram_column_layout(self, *, reset_widths: bool = False) -> None:
        tw, total = self._win.twEthogram, self._win.twEthogram.columnCount()
        self._eth_vis_cols = vis = tuple(c for c in range(total) if not tw.isColumnHidden(c))
        self.btn_ethogram_columns.setText(f"Cols {len(vis)}/{total}" if total else "Cols")
        if total < 3:
            return
        compact = (1 in vis) and all(c < 3 for c in vis)
        mode_changed, self._eth_cols_compact = reset_widths or (compact != self._eth_cols_compact), compact
        hdr, fm = tw.horizontalHeader(), tw.fontMetrics()
        widths = (max(34, fm.horizontalAdvance("[W]") + 10), 180, max(44 if compact else 48, fm.horizontalAdvance("Type") + 16), 200, 48, 110, 110, 110)
        self._syncing_eth_cols = True
        try:
            hdr.setStretchLastSection(not compact)
            for c in range(total):
                hdr.setSectionResizeMode(c, qtw.QHeaderView.ResizeMode.Stretch if (compact and c == 1) else qtw.QHeaderView.ResizeMode.Interactive)
                if mode_changed and (not compact or c in (0, 2)) and c < len(widths):
                    tw.setColumnWidth(c, widths[c])
        finally:
            self._syncing_eth_cols = False

    def configure_ethogram_table(self) -> None:
        tw, eth, meta = self._win.twEthogram, (getattr(self._win, "pj", None) or {}).get(cfg.ETHOGRAM, {}), self._meta()
        colors, cats, prev = behavior_colors(eth), sorted({s for v in meta.values() if (s := str(v.get(cfg.BEHAVIOR_CATEGORY, "")).strip())}), self.ethogram_category.currentText()
        self.ethogram_category.blockSignals(True)
        self.ethogram_category.clear()
        self.ethogram_category.addItems(["All categories", *cats])
        if prev in cats:
            self.ethogram_category.setCurrentText(prev)
        self.ethogram_category.blockSignals(False)
        self.ethogram_category.setVisible(bool(cats))
        self._syncing_eth_cols = True
        try:
            if not column_visibility.has_saved_columns(column_visibility.ETHOGRAM):
                for c in range(tw.columnCount()):
                    tw.setColumnHidden(c, c >= 3)
            else:
                column_visibility.apply_hidden_columns(tw, column_visibility.ETHOGRAM)
        finally:
            self._syncing_eth_cols = False
        self._sync_ethogram_column_layout(reset_widths=self._eth_cols_compact is None)
        for r in range(tw.rowCount()):
            if (it1 := tw.item(r, 1)) is not None and (c_hex := colors.get(it1.text())) and (qcol := QColor(c_hex)).isValid():
                it1.setData(Qt.ItemDataRole.DecorationRole, qcol)
        self.apply_ethogram_filter()
        self.refresh_active_states()

    @staticmethod
    def _behavior_tooltip(info: dict[str, Any], code: str, elapsed_s: dec | None = None) -> str:
        key, btype = str(info.get(cfg.BEHAVIOR_KEY, "")).strip(), str(info.get(cfg.TYPE, "")).strip()
        lines = [f"{f'[{key}] ' if key else ''}{code}{f' ({btype})' if btype else ''}"] + [f"{p}{s}" for p, val in (("Category: ", info.get(cfg.BEHAVIOR_CATEGORY)), ("", info.get(cfg.DESCRIPTION)), ("Excludes: ", info.get(cfg.EXCLUDED))) if (s := str(val or "").strip())]
        if (mods := info.get(cfg.MODIFIERS)) and (names := [str(m.get("name") or f"Set {int(k) + 1}") for k, m in mods.items() if isinstance(m, dict)]):
            lines.append(f"Modifiers: {', '.join(names)}")
        return "\n".join(lines + ([f"Active · elapsed {_fmt_t(elapsed_s)}"] if elapsed_s is not None else []))

    def apply_ethogram_filter(self) -> None:
        tw, q = self._win.twEthogram, self.ethogram_search.text().strip().casefold()
        cat = self.ethogram_category.currentText() if self.ethogram_category.isVisible() and self.ethogram_category.currentIndex() > 0 else ""
        for r in range(tw.rowCount()):
            vals = [tw.item(r, c).text() if tw.item(r, c) else "" for c in (0, 1, 3, 5)]
            tw.setRowHidden(r, not ((not q or any(q in v.casefold() for v in vals)) and (not cat or vals[3].strip() == cat)))

    def show_behavior_definition(self, code: str) -> None:
        if not code:
            return
        self._last_opdef_code, info = code, self._meta().get(code, {})
        key, btype, cat = str(info.get(cfg.BEHAVIOR_KEY, "")).strip(), str(info.get(cfg.TYPE, "")).strip(), str(info.get(cfg.BEHAVIOR_CATEGORY, "")).strip()
        self.lb_opdef_title.setText(" · ".join([p for p in (f"[{key}] {code}" if key else code, "State" if "state" in btype.lower() else ("Point" if "point" in btype.lower() else btype), cat) if p]))
        self.lb_opdef_desc.setText(str(info.get(cfg.DESCRIPTION, "")).strip() or "No operational definition recorded.")
        excl = str(info.get(cfg.EXCLUDED, "")).strip()
        self.lb_opdef_excludes.setText(f"Excludes: {excl}" if excl else "")
        self.lb_opdef_excludes.setVisible(bool(excl))

    def refresh_subjects(self) -> None:
        win, subjects = self._win, (getattr(self._win, "pj", None) or {}).get(cfg.SUBJECTS, {})
        ordered = [(subjects[k].get(cfg.SUBJECT_KEY, ""), subjects[k].get(cfg.SUBJECT_NAME, "")) for k in util.sorted_keys(subjects)]
        _clear_layout(self._subject_lay)
        self._subject_buttons.clear()
        if len(ordered) <= 1:
            return self.subject_bar.setVisible(False)
        for key, name in ordered:
            label = f"[{key}] {name}" if key else name
            btn = _tbtn(self._subject_inner, label, f"Focus subject '{name}'", lambda _c=False, n=name: win.update_subject(n), checkable=True)
            btn.setProperty("baseLabel", label)
            self._subject_buttons[name] = btn
            self._subject_lay.addWidget(btn)
        self._subject_lay.addStretch(1)
        self.subject_bar.setVisible(True)
        self.sync_subject_selection()

    def sync_subject_selection(self, entries: list[tuple[str, str, str, int, dec, bool]] | None = None) -> None:
        cur, counts = getattr(self._win, "currentSubject", ""), {}
        for subj, *_ in (self._open_states_snapshot()[0] if entries is None else entries):
            counts[subj] = counts.get(subj, 0) + 1
        for name, btn in self._subject_buttons.items():
            btn.setText(f"{btn.property('baseLabel') or name!s}{f' · {counts[name]}' if counts.get(name) else ''}")
            _set_checked(btn, name == cur)

    def _current_obs_time(self) -> dec:
        win, obs = self._win, self._obs()
        if not obs or (obs.get(cfg.TYPE) == cfg.MEDIA and getattr(win, "playerType", "") == cfg.MEDIA and not getattr(win, "dw_player", None)):
            return dec("NaN")
        cur = win.getLaps() if hasattr(win, "getLaps") else dec("NaN")
        return (cur + dec(str(obs.get(cfg.TIME_OFFSET, 0) or 0))) if (obs.get(cfg.TYPE) in (cfg.MEDIA, cfg.LIVE) and isinstance(cur, dec) and not cur.is_nan()) else (cur if isinstance(cur, dec) else dec("NaN"))

    def _open_states_snapshot(self) -> tuple[list[tuple[str, str, str, int, dec, bool]], dec]:
        win, store, scodes = self._win, getattr(self._win, "event_store", None), set(getattr(self._win, "state_behaviors_codes", ()) or ())
        if not getattr(win, "observationId", "") or store is None or not store.events or not scodes:
            return [], dec("NaN")
        cur_t, open_map, paired_keys = self._current_obs_time(), {}, set()
        for idx, row in enumerate(store.events):
            if (code := row[2]) not in scodes:
                continue
            t_dec = row[0] if isinstance(row[0], dec) else dec(str(row[0]))
            key = (str(row[1]), str(code), str(row[3]))
            if not cur_t.is_nan() and not t_dec.is_nan() and t_dec > cur_t:
                if key in open_map:
                    paired_keys.add(key)
                continue
            open_map.pop(key) if key in open_map else open_map.__setitem__(key, (idx, t_dec))
        return sorted([(s, c, m, r_idx, t0, (s, c, m) in paired_keys) for (s, c, m), (r_idx, t0) in open_map.items()], key=lambda e: (e[4] if not e[4].is_nan() else dec(0), e[3])), cur_t

    def refresh_active_states(self) -> None:
        win, (entries, cur_t) = self._win, self._open_states_snapshot()
        cur_subj, active_focal = getattr(win, "currentSubject", ""), {}
        for subj, code, _m, _r, t0, _p in entries:
            if subj == cur_subj and code not in active_focal:
                active_focal[code] = max(dec(0), cur_t - t0) if (not cur_t.is_nan() and not t0.is_nan()) else dec(0)
        tw, meta, bg_br, fg_br, clr = win.twEthogram, self._meta(), theme.state_cell_brush(cfg.START, is_bg=True), theme.state_cell_brush(cfg.START, is_bg=False), QBrush()
        for r in range(tw.rowCount()):
            if (it1 := tw.item(r, 1)) is not None:
                code, is_act = it1.text(), it1.text() in active_focal
                f = QFont(it1.font())
                f.setBold(is_act)
                it1.setFont(f)
                it1.setData(_ELAPSED_ROLE, _fmt_t(active_focal[code]) if is_act else "")
                tip = self._behavior_tooltip(meta.get(code, {}), code, active_focal.get(code))
                for c in range(tw.columnCount()):
                    if (it := tw.item(r, c)) is not None:
                        if c != 4:
                            it.setBackground(bg_br if is_act else clr)
                            it.setForeground(fg_br if is_act else clr)
                        it.setToolTip(tip)
        self.sync_subject_selection(entries)
        if (stage := getattr(win, "studio_stage", None)) is not None and (bar := getattr(stage, "active_states_bar", None)) is not None:
            bar.update_states(entries, cur_t, self._end_open_state, self._cancel_open_state) if getattr(win, "playerType", "") in (cfg.MEDIA, cfg.LIVE) else bar.clear_states()

    def _end_open_state(self, subject: str, code: str, modifier: str | None = None) -> bool:
        win = self._win
        eth_idx = next((k for k, v in (win.pj or {}).get(cfg.ETHOGRAM, {}).items() if v.get(cfg.BEHAVIOR_CODE) == code), None) if getattr(win, "observationId", "") and getattr(win, "playerType", "") not in cfg.VIEWERS else None
        if eth_idx is None:
            return False
        entries, _ = self._open_states_snapshot()
        if not any(s == subject and c == code and (modifier is None or m == modifier) and not is_paired for s, c, m, _r, _t, is_paired in entries):
            return False
        prev_subj, win.currentSubject = win.currentSubject, subject
        try:
            ev, obs = win.full_event(eth_idx), self._obs()
            if obs[cfg.TYPE] == cfg.MEDIA:
                ev[cfg.FRAME_INDEX] = win.get_frame_index()
            elif obs[cfg.TYPE] == cfg.IMAGES:
                ev[cfg.IMAGE_INDEX], ev[cfg.IMAGE_PATH] = win.image_idx + 1, win.images_list[win.image_idx]
            write_event.write_event(win, ev, win.get_obs_time()[0] if (obs.get(cfg.MEDIA_CREATION_DATE_AS_OFFSET, False) and hasattr(win, "get_obs_time")) else win.getLaps())
            return True
        finally:
            win.currentSubject = prev_subj
            self.refresh_active_states()

    def _run_store_edit(self, desc: str, fn):
        win, store = self._win, getattr(self._win, "event_store", None)
        with event_undo.capture_deltas(win, store, desc):
            res = fn(store)
        event_undo.mark_undoable_change(win)
        win.load_tw_events(win.observationId)
        event_operations._refresh_active_states(win)
        self.refresh_events_header()
        self.refresh_inspector()
        return res

    def _cancel_open_state(self, row_idx: int) -> bool:
        if not getattr(self._win, "observationId", "") or (s := getattr(self._win, "event_store", None)) is None or not (0 <= row_idx < len(s.events)):
            return False
        row = s.events[row_idx]
        if row[2] not in set(getattr(self._win, "state_behaviors_codes", ()) or ()):
            return False
        occ = self._state_occurrences(s, row)
        if (pos := occ.index(row_idx)) % 2 != 0 or pos + 1 < len(occ):
            return False
        self._run_store_edit("Cancel open state", lambda st: st.delete_indices([row_idx]))
        return True

    def apply_default_events_columns(self, *, created_model: bool, cols_changed: bool) -> None:
        win, tv = self._win, self._win.tv_events
        src = m.sourceModel() if (m := tv.model()) is not None and hasattr(m, "sourceModel") else m
        if hasattr(src, "set_paired_time_display"):
            src.set_paired_time_display(True)
        fields = cfg.TW_EVENTS_FIELDS.get(getattr(win, "playerType", cfg.LIVE), ())
        has_subj = bool((getattr(win, "pj", None) or {}).get(cfg.SUBJECTS))
        if not column_visibility.has_saved_columns(column_visibility.EVENTS):
            for col, field in enumerate(fields):
                if field == cfg.SUBJECT:
                    tv.setColumnHidden(col, not has_subj)
                elif field in (cfg.FRAME_INDEX, "type", cfg.COMMENT):
                    tv.setColumnHidden(col, True)
        subj_changed = self._last_events_has_subj is not None and self._last_events_has_subj != has_subj
        self._last_events_has_subj = has_subj
        if created_model or cols_changed or subj_changed:
            fm_t = QFontMetrics(theme.cached_tabular_font())
            if has_subj:
                time_w = max(136, fm_t.horizontalAdvance("00:00.000–00:00.000") + 7)
                subj_w = 54
                eth = (getattr(win, "pj", None) or {}).get(cfg.ETHOGRAM) or {}
                fm_c = tv.fontMetrics()
                need_code = max((fm_c.horizontalAdvance(b) + 26 for b in util.all_behaviors(eth)), default=88)
                code_w = max(76, min(114, need_code))
                mod_w = max(76, 378 - time_w - subj_w - code_w)
            else:
                time_w = max(136, fm_t.horizontalAdvance("00:00.000–00:00.000") + 7)
                subj_w, code_w, mod_w = 58, 162, 76
            widths = {"time": time_w, cfg.FRAME_INDEX: 46, cfg.SUBJECT: subj_w, cfg.BEHAVIOR_CODE: code_w, "type": 44, cfg.MODIFIER: mod_w, cfg.COMMENT: 110}
            for col, field in enumerate(fields):
                if field in widths:
                    tv.setColumnWidth(col, widths[field])
            tv.horizontalHeader().setStretchLastSection(True)
        if (sel := tv.selectionModel()) is not None and sel is not self._last_sel_model:
            self._last_sel_model = sel
            sel.selectionChanged.connect(lambda *_a: self.refresh_inspector())

    def refresh_events_header(self) -> None:
        win, store = self._win, getattr(self._win, "event_store", None)
        total = len(store.events) if store is not None else 0
        shown = win.tv_events.model().rowCount() if (hasattr(win, "tv_events") and win.tv_events.model() is not None) else total
        self.lb_events_count.setText(f"Events ({shown}/{total})" if shown != total else f"Events ({total})")
        from . import workspace_ux

        unpaired = workspace_ux.unpaired_state_rows(win)
        self.btn_events_unpaired.setText(f"⚠ Unpaired: {len(unpaired)}" if unpaired else "")
        self.btn_events_unpaired.setVisible(bool(unpaired))
        if (ief := getattr(win, "inline_event_filter", None)) is not None:
            _set_checked(self.btn_events_filter, ief.isVisible())

    def _jump_unpaired(self) -> None:
        from . import workspace_ux

        workspace_ux.jump_next_unpaired_state(self._win)
        self.refresh_inspector()

    def _seek_to_row(self, row_idx: int | None) -> None:
        win, store = self._win, getattr(self._win, "event_store", None)
        if row_idx is None or store is None or not (0 <= row_idx < len(store.events)) or not getattr(win, "dw_player", None):
            return
        obs, row = self._obs(), store.events[row_idx]
        if getattr(win, "playerType", "") == cfg.MEDIA and not (t_dec := row[0] if isinstance(row[0], dec) else dec(str(row[0]))).is_nan():
            win.seek_mediaplayer(max(dec(0), t_dec - dec(str(obs.get(cfg.TIME_OFFSET, 0) or 0))))
            win.update_visualizations()
        elif getattr(win, "playerType", "") == cfg.IMAGES and (ic := cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_INDEX]) < len(row) and str(row[ic]).isdigit():
            win.image_idx = max(0, int(row[ic]) - 1)
            win.extract_frame(win.dw_player[0])

    @staticmethod
    def _state_occurrences(store: event_store_mod.EventStore, row: list[Any]) -> list[int]:
        key = (row[1], row[2], row[3])
        return [i for i, r in enumerate(store.events) if (r[1], r[2], r[3]) == key]

    def _find_state_pair(self, store: event_store_mod.EventStore, row_idx: int) -> tuple[int | None, int | None]:
        row = store.events[row_idx]
        if row[2] not in set(getattr(self._win, "state_behaviors_codes", ()) or ()):
            return None, None
        occ = self._state_occurrences(store, row)
        pos = occ.index(row_idx)
        return ((row_idx, occ[pos + 1]) if pos + 1 < len(occ) else (None, None)) if pos % 2 == 0 else (occ[pos - 1], row_idx)

    @staticmethod
    def _next_paired_start(store: event_store_mod.EventStore, p_end: int) -> int | None:
        r = store.events[p_end]
        key = (r[1], r[2], r[3])
        later = [i for i in range(p_end + 1, len(store.events)) if (store.events[i][1], store.events[i][2], store.events[i][3]) == key]
        return later[0] if len(later) >= 2 else None

    def _err(self, msg: str) -> bool:
        self.lb_inspector_error.setText(msg)
        self.lb_inspector_error.setVisible(bool(msg))
        return False

    def refresh_inspector(self) -> None:
        win, store = self._win, getattr(self._win, "event_store", None)
        sel = win.selected_event_indices() if (hasattr(win, "selected_event_indices") and win.tv_events.selectionModel() is not None) else []
        if store is None or not sel or not (0 <= sel[0] < len(store.events)):
            self._active_row_idx = self._pair_start_idx = self._pair_end_idx = None
            self.lb_inspector_header.setText("Select an event to inspect or nudge")
            for w in (self.row_primary, self.row_end, self.lb_inspector_error):
                w.setVisible(False)
            for b in (self.btn_split, self.btn_merge, self.btn_delete):
                b.setEnabled(False)
            return
        row_idx, row = sel[0], store.events[sel[0]]
        self._active_row_idx = row_idx
        self._err("")
        self.show_behavior_definition(str(row[2]))
        mod_txt = " · ".join(str(row[3]).split("|")) if "|" in str(row[3]) else str(row[3])
        self.lb_inspector_header.setText(" · ".join([str(row[2])] + ([str(row[1])] if row[1] else []) + ([mod_txt] if mod_txt else [])))
        p_start, p_end = self._pair_start_idx, self._pair_end_idx = self._find_state_pair(store, row_idx)
        editable, paired = getattr(win, "playerType", "") not in cfg.VIEWERS, p_start is not None and p_end is not None
        self.row_primary.setVisible(True)
        self.lb_primary_role.setText("Start:" if paired else "Time:")
        self.lb_primary_tc.setText(_fmt_t(store.events[p_start][0] if paired else row[0], ms=True))
        self.row_end.setVisible(paired)
        if paired:
            self.lb_end_tc.setText(_fmt_t(store.events[p_end][0], ms=True))
        nxt = self._next_paired_start(store, p_end) if paired else None
        self.btn_split.setEnabled(editable and paired)
        self.btn_merge.setEnabled(editable and paired and nxt is not None)
        for b in (self.btn_primary_m1f, self.btn_primary_p1f, self.btn_primary_set, self.btn_end_m1f, self.btn_end_p1f, self.btn_end_set, self.btn_delete):
            b.setEnabled(editable)

    def _with_frame(self, row: list[Any], obs: dict, ts: dec, offset: dec) -> list[Any]:
        out = row[:]
        out[0] = ts
        if obs.get(cfg.TYPE) == cfg.MEDIA and len(out) > (fcol := cfg.PJ_OBS_FIELDS[cfg.MEDIA][cfg.FRAME_INDEX]):
            from . import core

            out[fcol] = cfg.NA if (est := core.MainWindow._estimate_frame_index(self._win, obs, max(dec(0), ts - offset))) is None else est
        return out

    def _update_row_timestamp(self, row_idx: int, new_time: dec, desc: str) -> bool:
        win, store = self._win, getattr(self._win, "event_store", None)
        if store is None or not (0 <= row_idx < len(store.events)) or getattr(win, "playerType", "") in cfg.VIEWERS:
            return False
        obs, old_row = self._obs(), store.events[row_idx]
        offset = dec(str(obs.get(cfg.TIME_OFFSET, 0) or 0))
        quantized, (p_start, p_end) = max(min(dec("0.000"), offset), new_time.quantize(dec("0.001"))), self._find_state_pair(store, row_idx)
        if old_row[2] in set(getattr(win, "state_behaviors_codes", ()) or ()):
            occ = self._state_occurrences(store, old_row)
            pos = occ.index(row_idx)
            if pos > 0 and not (prev_t := dec(str(store.events[occ[pos - 1]][0]))).is_nan() and quantized <= prev_t:
                return self._err("End time must stay after Start time." if (p_end == row_idx and p_start == occ[pos - 1]) else "Timestamp cannot cross or overlap the previous bout.")
            if pos + 1 < len(occ) and not (next_t := dec(str(store.events[occ[pos + 1]][0]))).is_nan() and quantized >= next_t:
                return self._err("Start time must stay before End time." if (p_start == row_idx and p_end == occ[pos + 1]) else "Timestamp cannot cross or overlap the next bout.")
        if any(i != row_idx and r[0] == quantized and r[1] == old_row[1] and r[2] == old_row[2] for i, r in enumerate(store.events)):
            return self._err("Duplicate event timestamp for the same subject and behavior.")
        self._err("")
        new_idx = self._run_store_edit(desc, lambda s: s.replace(row_idx, self._with_frame(old_row, obs, quantized, offset), keep_sorted=True))
        if (tv_row := win.map_event_idx_to_tv_row(new_idx)) >= 0:
            win.tv_events.selectRow(tv_row)
        self._seek_to_row(new_idx)
        return True

    def nudge_event(self, row_idx: int, delta_frames: int) -> bool:
        win, store = self._win, getattr(self._win, "event_store", None)
        if store is None or not (0 <= row_idx < len(store.events)) or (cur := dec(str(store.events[row_idx][0]))).is_nan():
            return False
        pfps = getattr(win.dw_player[0].player, "fps", 0) if (getattr(win, "playerType", "") == cfg.MEDIA and getattr(win, "dw_player", None)) else 0
        fps = float(pfps) if (pfps and float(pfps) > 0) else next((float(v) for v in self._obs().get(cfg.MEDIA_INFO, {}).get(cfg.FPS, {}).values() if v and float(v) > 0), 25.0)
        return self._update_row_timestamp(row_idx, cur + (max(dec("0.001"), dec(f"{abs(delta_frames) / fps:.3f}")) * (1 if delta_frames > 0 else -1)), "Nudge event")

    def set_event_to_playhead(self, row_idx: int) -> bool:
        return self._err("Current playhead time is unavailable.") if (cur_t := self._current_obs_time()).is_nan() else self._update_row_timestamp(row_idx, cur_t, "Set event time")

    def split_selected_bout(self) -> bool:
        store = getattr(self._win, "event_store", None)
        if store is None or self._pair_start_idx is None or self._pair_end_idx is None:
            return False
        t_start, t_end, cur_t = dec(str(store.events[self._pair_start_idx][0])), dec(str(store.events[self._pair_end_idx][0])), self._current_obs_time()
        if cur_t.is_nan() or not (t_start < cur_t and cur_t + dec("0.001") < t_end):
            return self._err("Move playhead strictly between Start and End to split this bout.")
        obs, tmpl = self._obs(), store.events[self._pair_start_idx]
        offset = dec(str(obs.get(cfg.TIME_OFFSET, 0) or 0))
        self._err("")
        self._run_store_edit("Split state bout", lambda s: s.insert_many([self._with_frame(tmpl, obs, ts, offset) for ts in (cur_t.quantize(dec("0.001")), (cur_t + dec("0.001")).quantize(dec("0.001")))], keep_sorted=True))
        return True

    def merge_with_next_bout(self) -> bool:
        store = getattr(self._win, "event_store", None)
        if store is None or self._pair_start_idx is None or self._pair_end_idx is None:
            return False
        if (nxt := self._next_paired_start(store, self._pair_end_idx)) is None:
            return self._err("No following complete bout with matching subject, behavior, and modifier to merge.")
        self._err("")
        self._run_store_edit("Merge state bouts", lambda s: s.delete_indices([self._pair_end_idx, nxt]))
        return True

    def delete_selected_events(self) -> bool:
        win, store = self._win, getattr(self._win, "event_store", None)
        if store is None or not hasattr(win, "selected_event_indices") or not (indices := win.selected_event_indices()):
            return False
        self._err("")
        self._run_store_edit("Delete event", lambda s: s.delete_indices(indices))
        return True

    def on_observation_loaded(self) -> None:
        win = self._win
        self.refresh_subjects()
        if len((getattr(win, "pj", None) or {}).get(cfg.SUBJECTS, {})) <= 1 and hasattr(win, "dwSubjects"):
            win.dwSubjects.setVisible(False)
        self.configure_ethogram_table()
        self.refresh_events_header()
        self.refresh_inspector()
        self.refresh_active_states()
        if win.twEthogram.rowCount() > 0 and not self._last_opdef_code and (it := win.twEthogram.item(0, 1)) is not None:
            self.show_behavior_definition(it.text())

    def on_observation_closed(self) -> None:
        self._last_opdef_code = ""
        self.refresh_inspector()
        self.refresh_events_header()
        if (stage := getattr(self._win, "studio_stage", None)) is not None and (bar := getattr(stage, "active_states_bar", None)) is not None:
            bar.clear_states()
