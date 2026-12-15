"""BORIS - Non-modal, keyboard-first modifier selector popover (GPL-3.0-or-later)."""

from __future__ import annotations

import re
import weakref
from collections.abc import Callable
from typing import Any

from PySide6 import QtWidgets as qtw
from PySide6.QtCore import QEvent, QEventLoop, Qt
from PySide6.QtGui import QCursor

from . import config as cfg
from . import utilities as util

_ACTIVE_POPOVER: weakref.ReferenceType[ModifiersList] | None = None
_NON_SHIFT = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier
_STRIP_SC, _CLEAN_SC = re.compile(r" \(.*\)"), re.compile(r" \(.\)")
_ACC, _REJ = int(qtw.QDialog.DialogCode.Accepted), int(qtw.QDialog.DialogCode.Rejected)


def active_popover() -> ModifiersList | None:
    pop = None if _ACTIVE_POPOVER is None else _ACTIVE_POPOVER()
    return pop if pop is not None and pop.isVisible() else None


def format_selected_modifiers(selected: dict[str, dict[str, Any]], *, strip_shortcuts: bool = False) -> str:
    """Format selected modifier dict into canonical BORIS pipe/comma string."""
    out = ""
    for idx in util.sorted_keys(selected):
        out = f"{out}|" if out else out
        entry, mtype = selected[idx], selected[idx]["type"]
        if mtype in (cfg.SINGLE_SELECTION, cfg.MULTI_SELECTION):
            out += ",".join(entry.get("selected", ""))
        elif mtype in (cfg.NUMERIC_MODIFIER, cfg.EXTERNAL_DATA_MODIFIER):
            out += entry.get("selected", "NA")
    return _STRIP_SC.sub("", out) if strip_shortcuts else out


class ModifiersList(qtw.QDialog):
    """Non-modal, keyboard-first modifier selector popover (100% ModifiersList API compatible)."""

    def __init__(self, code: str, modifiers_dict: dict, currentModifier: str, parent=None):
        super().__init__(parent if isinstance(parent, qtw.QWidget) else None)
        self.setWindowTitle(cfg.programName)
        self.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.modifiers_dict, cur_list = dict(modifiers_dict), currentModifier.split("|")
        self._result_code, self._event_loop, self._callback, self._prev_window, self._prev_focus = _REJ, None, None, None, None
        self._list_widgets: list[tuple[int, qtw.QListWidget]] = []
        self._numeric_widgets: list[qtw.QLineEdit] = []

        v1 = qtw.QVBoxLayout(self)
        v1.setContentsMargins(8, 8, 8, 8)
        v1.setSpacing(6)
        self.filter_edit = qtw.QLineEdit(self)
        self.filter_edit.setPlaceholderText("Filter modifiers… (1-9 pick, Enter OK, Esc cancel)")
        self.filter_edit.textChanged.connect(self._apply_filter)
        self.filter_edit.installEventFilter(self)
        v1.addWidget(qtw.QLabel(f"Choose the modifier{'s' * (len(self.modifiers_dict) > 1)} for <b>{code}</b> behavior"))
        v1.addWidget(self.filter_edit)

        h_lay, self.modifiersSetNumber = qtw.QHBoxLayout(), 0
        for idx in util.sorted_keys(modifiers_dict):
            entry, mtype = self.modifiers_dict[idx], self.modifiers_dict[idx]["type"]
            if mtype not in (cfg.SINGLE_SELECTION, cfg.MULTI_SELECTION, cfg.NUMERIC_MODIFIER):
                continue
            v2, self.modifiersSetNumber = qtw.QVBoxLayout(), self.modifiersSetNumber + 1
            for field, tmpl in (("name", "Modifier <b>{}</b>"), ("description", "<small>{}</small>")):
                if val := entry.get(field, ""):
                    v2.addWidget(qtw.QLabel(tmpl.format(val[:50] if field == "description" else val)))
            cur_val = cur_list[int(idx)] if cur_list != [""] and int(idx) < len(cur_list) else None
            if mtype in (cfg.SINGLE_SELECTION, cfg.MULTI_SELECTION):
                lw = entry["widget"] = qtw.QListWidget(self)
                lw.setObjectName(f"lw_modifiers_({mtype})")
                lw.installEventFilter(self)
                self._list_widgets.append((mtype, lw))
                if mtype == cfg.SINGLE_SELECTION:
                    lw.addItem(none_item := qtw.QListWidgetItem("None"))
                    none_item.setSelected(True)
                cur_multi = cur_val.split(",") if cur_val is not None else []
                for modifier in entry["values"]:
                    item, clean = qtw.QListWidgetItem(modifier), _CLEAN_SC.sub("", modifier)
                    if mtype == cfg.MULTI_SELECTION:
                        item.setCheckState(Qt.CheckState.Checked if clean in cur_multi else Qt.CheckState.Unchecked)
                    lw.addItem(item)
                    if mtype == cfg.SINGLE_SELECTION and cur_val is not None and clean == cur_val:
                        item.setSelected(True)
                v2.addWidget(lw)
            else:
                le = entry["widget"] = qtw.QLineEdit(self)
                le.setObjectName(f"le_modifiers_({mtype})")
                le.installEventFilter(self)
                self._numeric_widgets.append(le)
                if cur_val not in (None, "None"):
                    le.setText(cur_val)
                v2.addWidget(le)
                v2.addItem(qtw.QSpacerItem(20, 40, qtw.QSizePolicy.Policy.Minimum, qtw.QSizePolicy.Policy.Expanding))
            h_lay.addLayout(v2)

        self.filter_edit.setVisible(bool(self._list_widgets))
        v1.addLayout(h_lay)
        self.lb_error = qtw.QLabel(self)
        self.lb_error.setStyleSheet("color: #c62828;")
        self.lb_error.setVisible(False)
        v1.addWidget(self.lb_error)
        h2 = qtw.QHBoxLayout()
        h2.addStretch(1)
        for text, cb, default in ((cfg.CANCEL, self.reject, False), (cfg.OK, self.pbOK_clicked, True)):
            btn = qtw.QPushButton(text, self)
            btn.setDefault(default)
            btn.clicked.connect(cb)
            h2.addWidget(btn)
        v1.addLayout(h2)
        self.installEventFilter(self)
        self.setMaximumSize(1024, 960)
    def _active_list(self) -> tuple[int, qtw.QListWidget] | None:
        fw = qtw.QApplication.focusWidget()
        return next((p for p in self._list_widgets if p[1] is fw), self._list_widgets[0] if self._list_widgets else None)
    def _visible_rows(self, lw: qtw.QListWidget) -> list[int]:
        return [i for i in range(lw.count()) if not lw.item(i).isHidden()]
    def _select_row(self, lw: qtw.QListWidget, mtype: int, row: int, *, toggle_multi: bool = False) -> None:
        item = lw.item(row)
        lw.setCurrentRow(row)
        lw.scrollToItem(item, qtw.QAbstractItemView.ScrollHint.EnsureVisible)
        if mtype == cfg.SINGLE_SELECTION:
            lw.clearSelection()
            item.setSelected(True)
        elif toggle_multi:
            item.setCheckState(Qt.CheckState.Unchecked if item.checkState() == Qt.CheckState.Checked else Qt.CheckState.Checked)
    def _apply_filter(self, text: str) -> None:
        q = text.strip().casefold()
        for mtype, lw in self._list_widgets:
            first = -1
            for i in range(lw.count()):
                item = lw.item(i)
                hidden = bool(q and q not in item.text().casefold())
                item.setHidden(hidden)
                if not hidden and first < 0 and (mtype != cfg.SINGLE_SELECTION or item.text() != "None" or not q):
                    first = i
            if first >= 0:
                self._select_row(lw, mtype, first)
    def _pick_by_digit(self, digit: int, mtype: int, lw: qtw.QListWidget) -> bool:
        visible = self._visible_rows(lw)
        if mtype == cfg.SINGLE_SELECTION and digit == 0:
            if lw.count() and lw.item(0).text() == "None" and not lw.item(0).isHidden():
                self._select_row(lw, mtype, 0)
                return True
            return False
        cands = [r for r in visible if not (mtype == cfg.SINGLE_SELECTION and r == 0 and lw.item(r).text() == "None")]
        if 1 <= digit <= len(cands):
            self._select_row(lw, mtype, cands[digit - 1], toggle_multi=True)
            return True
        return False

    def eventFilter(self, receiver, event):
        if event.type() != QEvent.Type.KeyPress or not self.isVisible():
            return False
        ek, ek_text = event.key(), event.text()
        if ek in (Qt.Key.Key_Escape, Qt.Key.Key_Enter, Qt.Key.Key_Return):
            self.reject() if ek == Qt.Key.Key_Escape else self.pbOK_clicked()
            return True
        if receiver in self._numeric_widgets:
            return False
        in_filter, active, no_ctrl = receiver is self.filter_edit, self._active_list(), not (event.modifiers() & _NON_SHIFT)
        if ek in (Qt.Key.Key_Up, Qt.Key.Key_Down) and active is not None:
            if vis := self._visible_rows(active[1]):
                cur, delta = active[1].currentRow(), (1 if ek == Qt.Key.Key_Down else -1)
                pos = vis.index(cur) if cur in vis else (0 if delta > 0 else len(vis) - 1)
                self._select_row(active[1], active[0], vis[max(0, min(len(vis) - 1, pos + delta))])
            return True
        if (
            no_ctrl and len(ek_text) == 1 and ek_text in "0123456789" and active is not None
            and not any(f"({ek_text})" in active[1].item(i).text() for i in range(active[1].count()))
            and (not in_filter or not self.filter_edit.text()) and self._pick_by_digit(int(ek_text), active[0], active[1])
        ):
            return True
        if ek == Qt.Key.Key_Space and active is not None and active[0] == cfg.MULTI_SELECTION and (not in_filter or not self.filter_edit.text()) and active[1].currentRow() >= 0:
            self._select_row(active[1], active[0], active[1].currentRow(), toggle_multi=True)
            return True
        if in_filter:
            return False
        for set_pos, (mtype, lw) in enumerate(self._list_widgets, start=1):
            for i in range(lw.count()):
                txt = lw.item(i).text()
                if (ek in cfg.function_keys and f"({cfg.function_keys[ek]})" in txt.upper()) or (ek_text and ek < 1114112 and f"({ek_text})" in txt):
                    self._select_row(lw, mtype, i, toggle_multi=True)
                    if mtype == cfg.SINGLE_SELECTION:
                        self.accept() if self.modifiersSetNumber == 1 else (set_pos < self.modifiersSetNumber and self.focusNextChild())
                    return True
        if len(self._list_widgets) == 1 and ek_text and no_ctrl and not any("(" in self._list_widgets[0][1].item(i).text() for i in range(self._list_widgets[0][1].count())):
            for i in self._visible_rows(self._list_widgets[0][1]):
                if self._list_widgets[0][1].item(i).text().upper().startswith(ek_text.upper()):
                    self._select_row(self._list_widgets[0][1], self._list_widgets[0][0], i)
                    return True
        return True

    def show_non_modal(self, callback: Callable[[bool, dict], None] | None = None) -> None:
        global _ACTIVE_POPOVER
        self._callback, self._result_code = callback, _REJ
        self.adjustSize()
        anchor = self.parentWidget() or qtw.QApplication.activeWindow()
        active_win = qtw.QApplication.activeWindow()
        prev_win = active_win if (active_win is not None and active_win is not self) else (self.parentWidget() if self.parentWidget() is not self else None)
        prev_focus = qtw.QApplication.focusWidget()
        self._prev_window = weakref.ref(prev_win) if prev_win is not None else None
        self._prev_focus = weakref.ref(prev_focus) if (prev_focus is not None and prev_focus is not self and not self.isAncestorOf(prev_focus)) else None
        x, y = (
            (anchor.frameGeometry().center().x() - self.width() // 2, anchor.frameGeometry().top() + max(48, (anchor.height() - self.height()) // 3))
            if anchor is not None and anchor.isVisible()
            else (QCursor.pos().x() - self.width() // 2, QCursor.pos().y() + 12)
        )
        if (screen := qtw.QApplication.screenAt(QCursor.pos()) or qtw.QApplication.primaryScreen()) is not None:
            av = screen.availableGeometry()
            x, y = max(av.left(), min(x, av.right() - self.width())), max(av.top(), min(y, av.bottom() - self.height()))
        self.move(x, y)
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.show()
        self.raise_()
        self.activateWindow()
        _ACTIVE_POPOVER = weakref.ref(self)
        if focus_target := (self.filter_edit if self._list_widgets else (self._numeric_widgets[0] if self._numeric_widgets else None)):
            focus_target.setFocus()

    def done(self, r: int) -> None:
        global _ACTIVE_POPOVER
        self._result_code = int(r)
        self.setResult(self._result_code)
        self.hide()
        if _ACTIVE_POPOVER is not None and _ACTIVE_POPOVER() is self:
            _ACTIVE_POPOVER = None
        prev_ref, self._prev_window = self._prev_window, None
        focus_ref, self._prev_focus = self._prev_focus, None
        prev = None if prev_ref is None else prev_ref()
        focus_w = None if focus_ref is None else focus_ref()
        if prev is not None and prev is not self:
            try:
                if prev.isVisible():
                    prev.raise_()
                    prev.activateWindow()
                    prev.setFocus()
                    if focus_w is not None and focus_w is not prev and focus_w.isVisible() and prev.isAncestorOf(focus_w):
                        focus_w.setFocus()
            except RuntimeError:
                pass
        cb, self._callback = self._callback, None
        if cb is not None:
            cb(self._result_code == _ACC, self.get_modifiers() if self._result_code == _ACC else {})
        if self._event_loop is not None and self._event_loop.isRunning():
            self._event_loop.quit()

    def accept(self) -> None: self.done(_ACC)
    def reject(self) -> None: self.done(_REJ)
    def closeEvent(self, event) -> None:
        if self._event_loop is not None and self._event_loop.isRunning():
            self.reject()
        super().closeEvent(event)
    def exec(self) -> int:
        self.show_non_modal()
        self._event_loop = QEventLoop(self)
        try:
            self._event_loop.exec()
        finally:
            self._event_loop = None
        return self._result_code
    exec_ = exec

    def get_modifiers(self):
        for idx in util.sorted_keys(self.modifiers_dict):
            entry, mtype = self.modifiers_dict[idx], self.modifiers_dict[idx]["type"]
            if mtype == cfg.MULTI_SELECTION:
                lw = entry["widget"]
                entry["selected"] = [_STRIP_SC.sub("", lw.item(j).text()) for j in range(lw.count()) if lw.item(j).checkState() == Qt.CheckState.Checked] or ["None"]
            elif mtype == cfg.SINGLE_SELECTION:
                entry["selected"] = [_STRIP_SC.sub("", it.text()) for it in entry["widget"].selectedItems()]
            elif mtype == cfg.NUMERIC_MODIFIER:
                entry["selected"] = entry["widget"].text() or "None"
        return self.modifiers_dict

    def pbOK_clicked(self):
        self.lb_error.setVisible(False)
        for idx in util.sorted_keys(self.modifiers_dict):
            entry = self.modifiers_dict[idx]
            if entry["type"] == cfg.NUMERIC_MODIFIER and entry["widget"].text():
                try:
                    float(entry["widget"].text())
                except ValueError:
                    self.lb_error.setText(f"'{entry['widget'].text()}' is not a numeric value")
                    self.lb_error.setVisible(True)
                    entry["widget"].setFocus()
                    return False
        self.accept()
        return True


ModifierPopover = ModifiersList
