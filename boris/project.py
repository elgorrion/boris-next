"""
BORIS
Behavioral Observation Research Interactive Software
Copyright 2012-2026 Olivier Friard
Modified 2026 ElGorrion (non-destructive master-detail Project & Ethogram Editor)

This file is part of BORIS.

  BORIS is free software; you can redistribute it and/or modify
  it under the terms of the GNU General Public License as published by
  the Free Software Foundation; either version 3 of the License, or
  any later version.

  BORIS is distributed in the hope that it will be useful,
  but WITHOUT ANY WARRANTY; without even the implied warranty of
  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
  GNU General Public License for more details.

  You should have received a copy of the GNU General Public License
  along with this program; if not see <http://www.gnu.org/licenses/>.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from PySide6.QtCore import QDateTime, Qt
from PySide6.QtGui import QColor, QIcon, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSplitter,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import config as cfg
from . import project_import_export, theme
from . import utilities as util

_STATE_TYPES = set(cfg.STATE_EVENT_TYPES)
_INDVAR_TYPES = (cfg.TEXT, cfg.NUMERIC, cfg.SET_OF_VALUES, cfg.TIMESTAMP)


def _is_state_type(btype: str) -> bool:
    return btype in _STATE_TYPES or cfg.STATE in str(btype or "").upper()


def _color_swatch_icon(color_str: str) -> QIcon:
    col = theme.resolve_qt_color(color_str)
    if not col.isValid():
        return QIcon()
    pm = QPixmap(14, 14)
    pm.fill(col)
    return QIcon(pm)


def _parse_excluded(raw: str) -> list[str]:
    return [tok.strip() for tok in (raw or "").split(",") if tok.strip()]


def _format_excluded(items: list[str]) -> str:
    seen: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.append(item)
    return ",".join(seen)


def used_codes_and_subjects(pj: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Return behavior codes and subject names referenced by any coded event."""
    used_behaviors: set[str] = set()
    used_subjects: set[str] = set()
    for obs in (pj.get(cfg.OBSERVATIONS) or {}).values():
        for ev in obs.get(cfg.EVENTS) or ():
            if len(ev) > cfg.EVENT_BEHAVIOR_FIELD_IDX and ev[cfg.EVENT_BEHAVIOR_FIELD_IDX]:
                used_behaviors.add(str(ev[cfg.EVENT_BEHAVIOR_FIELD_IDX]))
            if len(ev) > cfg.EVENT_SUBJECT_FIELD_IDX and ev[cfg.EVENT_SUBJECT_FIELD_IDX]:
                used_subjects.add(str(ev[cfg.EVENT_SUBJECT_FIELD_IDX]))
    return used_behaviors, used_subjects


def propagate_renames(
    pj: dict[str, Any],
    behavior_renames: dict[str, str],
    subject_renames: dict[str, str],
    current_subject: str = "",
) -> str:
    """Propagate behavior and subject renames across observations, exclusions, and coding maps."""
    bmap = {old: new for old, new in behavior_renames.items() if old and new and old != new}
    smap = {old: new for old, new in subject_renames.items() if old and new and old != new}
    if not bmap and not smap:
        return current_subject

    for obs in (pj.get(cfg.OBSERVATIONS) or {}).values():
        for ev in obs.get(cfg.EVENTS) or ():
            if bmap and len(ev) > cfg.EVENT_BEHAVIOR_FIELD_IDX and ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] in bmap:
                ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] = bmap[ev[cfg.EVENT_BEHAVIOR_FIELD_IDX]]
            if smap and len(ev) > cfg.EVENT_SUBJECT_FIELD_IDX and ev[cfg.EVENT_SUBJECT_FIELD_IDX] in smap:
                ev[cfg.EVENT_SUBJECT_FIELD_IDX] = smap[ev[cfg.EVENT_SUBJECT_FIELD_IDX]]
        for key, mapping in (("filtered_behaviors", bmap), ("FILTERED_BEHAVIORS", bmap), ("filtered_subjects", smap), ("FILTERED_SUBJECTS", smap)):
            if mapping and isinstance(obs.get(key), list):
                obs[key] = [mapping.get(v, v) for v in obs[key]]

    if bmap:
        for beh in (pj.get(cfg.ETHOGRAM) or {}).values():
            if beh.get("excluded"):
                beh["excluded"] = _format_excluded([bmap.get(c, c) for c in _parse_excluded(beh["excluded"])])
        for bcm in pj.get(cfg.BEHAVIORS_CODING_MAP) or ():
            for area in (bcm.get("areas") or {}).values():
                if area.get("code") in bmap:
                    area["code"] = bmap[area["code"]]

    return smap.get(current_subject, current_subject)


class _ModifiersSummaryDelegate(QStyledItemDelegate):
    def displayText(self, value: Any, locale) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return raw
        if isinstance(data, dict) and data:
            return f"{len(data)} set{'s' * (len(data) != 1)}"
        return raw


class _ExcludedCountDelegate(QStyledItemDelegate):
    def displayText(self, value: Any, locale) -> str:
        items = _parse_excluded(str(value or ""))
        return f"{len(items)}" if items else ""


class projectDialog(QDialog):
    """Non-destructive resizable Master-Detail Project & Ethogram Editor."""

    def __init__(
        self,
        pj: dict[str, Any] | None = None,
        config_param: dict[str, Any] | None = None,
        *,
        mode: str = cfg.EDIT,
        project_file_name: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowMinimizeButtonHint
        )
        self.resize(1100, 680)
        self.setMinimumSize(820, 520)
        self.setWindowTitle("New project" if mode == cfg.NEW else "Project & Ethogram Editor")

        self.pj: dict[str, Any] = copy.deepcopy(pj) if pj is not None else copy.deepcopy(cfg.EMPTY_PROJECT)
        self.config_param: dict[str, Any] = dict(config_param) if config_param is not None else dict(cfg.INIT_PARAM)
        self._mode = mode
        self._project_file_name = project_file_name
        self._syncing_detail = False
        self._syncing_mod = False
        self.behavior_renames: dict[str, str] = {}
        self.subject_renames: dict[str, str] = {}
        self._row_id_seq = 0
        self._orig_behavior_rows: dict[int, dict[str, Any]] = {}
        self._orig_subject_rows: dict[int, dict[str, Any]] = {}
        self._orig_variable_rows: dict[int, dict[str, Any]] = {}
        self.exclusion_chips: dict[str, QPushButton] = {}
        self.lbObservationsState = QLabel("")

        self._build_ui()
        self.load_from_project(self.pj, project_file_name=project_file_name)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        self.tabProject = QTabWidget(self)
        root.addWidget(self.tabProject, 1)

        self._build_ethogram_tab()
        self._build_subjects_tab()
        self._build_vars_categories_tab()
        self._build_project_info_tab()

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.pbCancel = QPushButton("Cancel", self)
        self.pbCancel.clicked.connect(self.reject)
        self.pbOK = QPushButton("OK", self)
        self.pbOK.setDefault(True)
        self.pbOK.clicked.connect(self.pbOK_clicked)
        footer.addWidget(self.pbCancel)
        footer.addWidget(self.pbOK)
        root.addLayout(footer)

    # ---- Tab 1: Ethogram (Master-Detail) ----
    def _build_ethogram_tab(self) -> None:
        tab = QWidget(self)
        tlay = QVBoxLayout(tab)
        tlay.setContentsMargins(6, 6, 6, 6)

        splitter = QSplitter(Qt.Orientation.Horizontal, tab)
        tlay.addWidget(splitter, 1)

        # Left Master Pane
        left = QWidget(splitter)
        llay = QVBoxLayout(left)
        llay.setContentsMargins(0, 0, 4, 0)
        llay.setSpacing(6)

        bar = QHBoxLayout()
        self.pbAddBehavior = QPushButton("+ Add Behavior", left)
        self.pbAddBehavior.clicked.connect(self.add_behavior)
        self.pbCloneBehavior = QPushButton("Clone", left)
        self.pbCloneBehavior.clicked.connect(self.clone_behavior)
        self.pbRemoveBehavior = QPushButton("Delete", left)
        self.pbRemoveBehavior.clicked.connect(self.remove_behavior)
        self.pbMoveBehaviorUp = QPushButton("▲", left)
        self.pbMoveBehaviorUp.setToolTip("Move behavior up")
        self.pbMoveBehaviorUp.setMaximumWidth(32)
        self.pbMoveBehaviorUp.clicked.connect(lambda: self._move_behavior(-1))
        self.pbMoveBehaviorDown = QPushButton("▼", left)
        self.pbMoveBehaviorDown.setToolTip("Move behavior down")
        self.pbMoveBehaviorDown.setMaximumWidth(32)
        self.pbMoveBehaviorDown.clicked.connect(lambda: self._move_behavior(1))

        self.pbImportExportEthogram = QPushButton("Import / Export", left)
        ie_menu = QMenu(self.pbImportExportEthogram)
        ie_menu.addAction("Import from BORIS project…", lambda: self._run_ethogram_import(project_import_export.import_behaviors_from_project))
        ie_menu.addAction("Import from text file…", lambda: self._run_ethogram_import(project_import_export.import_behaviors_from_text_file))
        ie_menu.addAction("Import from spreadsheet…", lambda: self._run_ethogram_import(project_import_export.import_behaviors_from_spreadsheet))
        ie_menu.addAction("Import from clipboard", lambda: self._run_ethogram_import(project_import_export.import_behaviors_from_clipboard))
        ie_menu.addAction("Import from JWatcher…", lambda: self._run_ethogram_import(project_import_export.import_behaviors_from_JWatcher))
        ie_menu.addSeparator()
        ie_menu.addAction("Export ethogram…", lambda: project_import_export.export_ethogram(self))
        self.pbImportExportEthogram.setMenu(ie_menu)

        for w in (
            self.pbAddBehavior,
            self.pbCloneBehavior,
            self.pbRemoveBehavior,
            self.pbMoveBehaviorUp,
            self.pbMoveBehaviorDown,
        ):
            bar.addWidget(w)
        bar.addStretch(1)
        bar.addWidget(self.pbImportExportEthogram)
        llay.addLayout(bar)

        self.twBehaviors = QTableWidget(0, len(cfg.behavioursFields), left)
        self.twBehaviors.setHorizontalHeaderLabels(
            ["Type", "Key", "Behavior", "Description", "Color", "Category", "Modifiers", "Excluded", "Coding map"]
        )
        self.twBehaviors.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.twBehaviors.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.twBehaviors.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.twBehaviors.verticalHeader().setVisible(False)
        self.twBehaviors.setItemDelegateForColumn(cfg.behavioursFields[cfg.MODIFIERS], _ModifiersSummaryDelegate(self.twBehaviors))
        self.twBehaviors.setItemDelegateForColumn(cfg.behavioursFields["excluded"], _ExcludedCountDelegate(self.twBehaviors))
        # Visual order: Key, Behavior, Type, Category, Color, Modifiers, Excluded (hide Description & Coding map in master)
        hdr = self.twBehaviors.horizontalHeader()
        hdr.moveSection(hdr.visualIndex(cfg.behavioursFields["key"]), 0)
        hdr.moveSection(hdr.visualIndex(cfg.behavioursFields["code"]), 1)
        hdr.moveSection(hdr.visualIndex(cfg.behavioursFields[cfg.TYPE]), 2)
        hdr.moveSection(hdr.visualIndex(cfg.behavioursFields["category"]), 3)
        hdr.moveSection(hdr.visualIndex(cfg.behavioursFields[cfg.COLOR]), 4)
        self.twBehaviors.setColumnHidden(cfg.behavioursFields["description"], True)
        self.twBehaviors.setColumnHidden(cfg.behavioursFields["coding map"], True)
        self.twBehaviors.currentCellChanged.connect(lambda row, _c, _pr, _pc: self._load_behavior_detail(row))
        llay.addWidget(self.twBehaviors, 1)

        # Right Detail Pane (ScrollArea)
        scroll = self.detail_scroll = QScrollArea(splitter)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        detail = QWidget(scroll)
        self.detail_pane = detail
        dlay = QVBoxLayout(detail)
        dlay.setContentsMargins(8, 4, 8, 8)
        dlay.setSpacing(10)

        form = QFormLayout()
        self.ed_behav_code = QLineEdit(detail)
        self.ed_behav_code.setPlaceholderText("Unique behavior code")
        self.ed_behav_code.textEdited.connect(self._on_detail_edited)

        self.ed_behav_key = QLineEdit(detail)
        self.ed_behav_key.setPlaceholderText("Single key or shortcut (e.g. a, Shift+A)")
        self.ed_behav_key.textEdited.connect(self._on_detail_edited)

        self.cb_behav_type = QComboBox(detail)
        self.cb_behav_type.addItems(cfg.BEHAVIOR_TYPES)
        self.cb_behav_type.currentIndexChanged.connect(self._on_detail_edited)

        cat_row = QHBoxLayout()
        self.cb_behav_category = QComboBox(detail)
        self.cb_behav_category.currentIndexChanged.connect(self._on_detail_edited)
        self.btn_new_category = QPushButton("+ New", detail)
        self.btn_new_category.clicked.connect(self._quick_add_category)
        cat_row.addWidget(self.cb_behav_category, 1)
        cat_row.addWidget(self.btn_new_category)

        color_row = QHBoxLayout()
        self.btn_behav_color = QPushButton("Choose color…", detail)
        self.btn_behav_color.clicked.connect(self._pick_behavior_color)
        self.btn_behav_color_clear = QPushButton("Clear", detail)
        self.btn_behav_color_clear.clicked.connect(self._clear_behavior_color)
        color_row.addWidget(self.btn_behav_color, 1)
        color_row.addWidget(self.btn_behav_color_clear)

        self.te_behav_desc = QPlainTextEdit(detail)
        self.te_behav_desc.setMaximumHeight(58)
        self.te_behav_desc.setPlaceholderText("Operational definition shown while coding…")
        self.te_behav_desc.textChanged.connect(self._on_detail_edited)

        form.addRow("Behavior code:", self.ed_behav_code)
        form.addRow("Key:", self.ed_behav_key)
        form.addRow("Type:", self.cb_behav_type)
        form.addRow("Category:", cat_row)
        form.addRow("Color:", color_row)
        form.addRow("Description:", self.te_behav_desc)
        dlay.addLayout(form)

        # Exclusions chips
        self.grp_exclusions = QGroupBox("Mutually Exclusive Behaviors", detail)
        ex_lay = QVBoxLayout(self.grp_exclusions)
        ex_hdr = QHBoxLayout()
        self.btn_excl_category = QPushButton("Exclusive within category", self.grp_exclusions)
        self.btn_excl_category.clicked.connect(self.exclude_within_category)
        self.btn_excl_clear = QPushButton("Clear exclusions", self.grp_exclusions)
        self.btn_excl_clear.clicked.connect(self.clear_current_exclusions)
        ex_hdr.addWidget(self.btn_excl_category)
        ex_hdr.addWidget(self.btn_excl_clear)
        ex_hdr.addStretch(1)
        ex_lay.addLayout(ex_hdr)
        self._excl_scroll = QScrollArea(self.grp_exclusions)
        self._excl_scroll.setWidgetResizable(True)
        self._excl_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._excl_scroll.setMaximumHeight(120)
        self._excl_grid_host = QWidget(self._excl_scroll)
        self._excl_grid = QGridLayout(self._excl_grid_host)
        self._excl_grid.setContentsMargins(0, 2, 0, 2)
        self._excl_grid.setSpacing(4)
        self._excl_scroll.setWidget(self._excl_grid_host)
        ex_lay.addWidget(self._excl_scroll)
        dlay.addWidget(self.grp_exclusions)

        # Inline Modifier Sets
        self.grp_modifiers = QGroupBox("Modifier Sets", detail)
        mlay = QVBoxLayout(self.grp_modifiers)
        mbar = QHBoxLayout()
        self.btn_mod_add = QPushButton("+ Add Set", self.grp_modifiers)
        self.btn_mod_add.clicked.connect(self.add_modifier_set)
        self.btn_mod_del = QPushButton("Delete Set", self.grp_modifiers)
        self.btn_mod_del.clicked.connect(self.delete_modifier_set)
        self.btn_mod_copy = QPushButton("Copy sets from…", self.grp_modifiers)
        self._mod_copy_menu = QMenu(self.btn_mod_copy)
        self._mod_copy_menu.aboutToShow.connect(self._populate_copy_modifiers_menu)
        self.btn_mod_copy.setMenu(self._mod_copy_menu)
        mbar.addWidget(self.btn_mod_add)
        mbar.addWidget(self.btn_mod_del)
        mbar.addWidget(self.btn_mod_copy)
        mbar.addStretch(1)
        mlay.addLayout(mbar)

        msplit = QHBoxLayout()
        self.lw_mod_sets = QListWidget(self.grp_modifiers)
        self.lw_mod_sets.setMaximumWidth(185)
        self.lw_mod_sets.setMaximumHeight(140)
        self.lw_mod_sets.currentRowChanged.connect(self._load_modifier_set_detail)
        msplit.addWidget(self.lw_mod_sets)

        mform = QFormLayout()
        self.ed_mod_name = QLineEdit(self.grp_modifiers)
        self.ed_mod_name.setPlaceholderText("e.g. Owner, Toy, Intensity")
        self.ed_mod_name.textEdited.connect(self._on_mod_detail_edited)
        self.cb_mod_type = QComboBox(self.grp_modifiers)
        for mkey, mlabel in cfg.MODIFIERS_STR.items():
            self.cb_mod_type.addItem(mlabel, mkey)
        self.cb_mod_type.currentIndexChanged.connect(self._on_mod_detail_edited)
        self.cb_mod_ask_at_stop = QCheckBox("Ask at stop (state behaviors)", self.grp_modifiers)
        self.cb_mod_ask_at_stop.toggled.connect(self._on_mod_detail_edited)
        self.te_mod_values = QPlainTextEdit(self.grp_modifiers)
        self.te_mod_values.setMaximumHeight(74)
        self.te_mod_values.setPlaceholderText("One modifier value per line (optional key in parens, e.g. Fast (f))")
        self.te_mod_values.textChanged.connect(self._on_mod_detail_edited)
        mform.addRow("Set name:", self.ed_mod_name)
        mform.addRow("Type:", self.cb_mod_type)
        mform.addRow("", self.cb_mod_ask_at_stop)
        mform.addRow("Values:", self.te_mod_values)
        msplit.addLayout(mform, 1)
        mlay.addLayout(msplit)
        dlay.addWidget(self.grp_modifiers)
        dlay.addStretch(1)

        scroll.setWidget(detail)
        splitter.addWidget(left)
        splitter.addWidget(scroll)
        splitter.setSizes([540, 520])
        self.tabProject.addTab(tab, "Ethogram")

    # ---- Tab 2: Subjects ----
    def _build_subjects_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)
        bar = QHBoxLayout()
        self.pbAddSubject = QPushButton("+ Add Subject", tab)
        self.pbAddSubject.clicked.connect(self.add_subject)
        self.pbRemoveSubject = QPushButton("Delete", tab)
        self.pbRemoveSubject.clicked.connect(self.remove_subject)
        self.pbMoveSubjectUp = QPushButton("▲", tab)
        self.pbMoveSubjectUp.setMaximumWidth(32)
        self.pbMoveSubjectUp.clicked.connect(lambda: self._move_subject(-1))
        self.pbMoveSubjectDown = QPushButton("▼", tab)
        self.pbMoveSubjectDown.setMaximumWidth(32)
        self.pbMoveSubjectDown.clicked.connect(lambda: self._move_subject(1))
        self.pbImportExportSubjects = QPushButton("Import / Export", tab)
        smenu = QMenu(self.pbImportExportSubjects)
        smenu.addAction("Import from BORIS project…", lambda: project_import_export.import_subjects_from_project(self))
        smenu.addAction("Import from text file…", lambda: project_import_export.import_subjects_from_text_file(self))
        smenu.addAction("Import from spreadsheet…", lambda: project_import_export.import_subjects_from_spreadsheet(self))
        smenu.addAction("Import from clipboard", lambda: project_import_export.import_subjects_from_clipboard(self))
        smenu.addSeparator()
        smenu.addAction("Export subjects…", lambda: project_import_export.export_subjects(self))
        self.pbImportExportSubjects.setMenu(smenu)
        for w in (self.pbAddSubject, self.pbRemoveSubject, self.pbMoveSubjectUp, self.pbMoveSubjectDown):
            bar.addWidget(w)
        bar.addStretch(1)
        bar.addWidget(self.pbImportExportSubjects)
        lay.addLayout(bar)

        self.twSubjects = QTableWidget(0, 3, tab)
        self.twSubjects.setHorizontalHeaderLabels(["Key", "Subject name", "Description"])
        self.twSubjects.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.twSubjects.horizontalHeader().setStretchLastSection(True)
        lay.addWidget(self.twSubjects, 1)
        self.tabProject.addTab(tab, "Subjects")

    # ---- Tab 3: Variables & Categories ----
    def _build_vars_categories_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)
        splitter = QSplitter(Qt.Orientation.Horizontal, tab)
        lay.addWidget(splitter, 1)

        # Independent Variables
        vw = QWidget(splitter)
        vlay = QVBoxLayout(vw)
        vbar = QHBoxLayout()
        vbar.addWidget(QLabel("<b>Independent Variables</b>", vw))
        vbar.addStretch(1)
        self.pbAddVariable = QPushButton("+ Add Variable", vw)
        self.pbAddVariable.clicked.connect(self.add_variable)
        self.pbRemoveVariable = QPushButton("Delete", vw)
        self.pbRemoveVariable.clicked.connect(self.remove_variable)
        self.pbImportVariables = QPushButton("Import…", vw)
        self.pbImportVariables.clicked.connect(lambda: project_import_export.import_indep_variables_from_project(self))
        for w in (self.pbAddVariable, self.pbRemoveVariable, self.pbImportVariables):
            vbar.addWidget(w)
        vlay.addLayout(vbar)

        self.twVariables = QTableWidget(0, len(cfg.tw_indVarFields), vw)
        self.twVariables.setHorizontalHeaderLabels(["Label", "Description", "Type", "Default value", "Possible values (comma-sep)"])
        self.twVariables.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.twVariables.horizontalHeader().setStretchLastSection(True)
        vlay.addWidget(self.twVariables, 1)

        # Behavioral Categories
        cw = QWidget(splitter)
        clay = QVBoxLayout(cw)
        cbar = QHBoxLayout()
        cbar.addWidget(QLabel("<b>Behavioral Categories</b>", cw))
        cbar.addStretch(1)
        self.pbAddCategory = QPushButton("+ Add", cw)
        self.pbAddCategory.clicked.connect(self._quick_add_category)
        self.pbRenameCategory = QPushButton("Rename", cw)
        self.pbRenameCategory.clicked.connect(self.rename_category)
        self.pbRemoveCategory = QPushButton("Delete", cw)
        self.pbRemoveCategory.clicked.connect(self.remove_category)
        for w in (self.pbAddCategory, self.pbRenameCategory, self.pbRemoveCategory):
            cbar.addWidget(w)
        clay.addLayout(cbar)
        self.lw_categories = QListWidget(cw)
        clay.addWidget(self.lw_categories, 1)

        splitter.addWidget(vw)
        splitter.addWidget(cw)
        splitter.setSizes([720, 320])
        self.tabProject.addTab(tab, "Variables && Categories")

    # ---- Tab 4: Project Info ----
    def _build_project_info_tab(self) -> None:
        tab = QWidget(self)
        form = QFormLayout(tab)
        self.leProjectName = QLineEdit(tab)
        self.dteDate = QDateTimeEdit(QDateTime.currentDateTime(), tab)
        self.dteDate.setDisplayFormat("yyyy-MM-dd hh:mm:ss")
        self.teDescription = QPlainTextEdit(tab)
        self.teDescription.setMaximumHeight(120)
        tf_row = QHBoxLayout()
        self.rbHMS = QRadioButton("HH:MM:SS.mmm", tab)
        self.rbSeconds = QRadioButton("Seconds", tab)
        tf_row.addWidget(self.rbHMS)
        tf_row.addWidget(self.rbSeconds)
        tf_row.addStretch(1)
        self.lbProjectFilePath = QLabel("", tab)
        self.lb_project_format_version = QLabel(f"Project format version: {cfg.project_format_version}", tab)
        form.addRow("Project name:", self.leProjectName)
        form.addRow("Date:", self.dteDate)
        form.addRow("Description:", self.teDescription)
        form.addRow("Time format:", tf_row)
        form.addRow("File:", self.lbProjectFilePath)
        form.addRow("Format:", self.lb_project_format_version)
        self.tabProject.addTab(tab, "Project Info")

    # ---- Compatibility helpers for project_import_export ----
    def not_editable_column_color(self) -> QColor:
        c = QApplication.instance().palette().window().color()
        return QColor(max(0, c.red() - 5), max(0, c.green() - 5), max(0, c.blue() - 5))

    def twBehaviors_cellChanged(self, _row: int, _col: int) -> None:
        if not self._syncing_detail and self.twBehaviors.currentRow() >= 0:
            self._load_behavior_detail(self.twBehaviors.currentRow())

    def _run_ethogram_import(self, fn) -> None:
        fn(self)
        self._refresh_category_widgets()
        if self.twBehaviors.rowCount() > 0:
            self.twBehaviors.selectRow(max(0, self.twBehaviors.currentRow()))
            self._load_behavior_detail(self.twBehaviors.currentRow())

    def _register_orig_row(self, bucket: dict[int, dict[str, Any]], data: dict[str, Any]) -> int:
        self._row_id_seq += 1
        bucket[self._row_id_seq] = copy.deepcopy(data)
        return self._row_id_seq

    # ---- Loading project data ----
    def load_from_project(self, pj: dict[str, Any], *, project_file_name: str = "") -> None:
        self.pj = copy.deepcopy(pj)
        self._orig_behavior_rows.clear()
        self._orig_subject_rows.clear()
        self._orig_variable_rows.clear()
        self.leProjectName.setText(self.pj.get(cfg.PROJECT_NAME, ""))
        self.teDescription.setPlainText(self.pj.get(cfg.PROJECT_DESCRIPTION, ""))
        dt_str = self.pj.get(cfg.PROJECT_DATE, "")
        qdt = QDateTime.fromString(dt_str, "yyyy-MM-ddThh:mm:ss") if dt_str else QDateTime.currentDateTime()
        self.dteDate.setDateTime(qdt if qdt.isValid() else QDateTime.currentDateTime())
        self.rbSeconds.setChecked(self.pj.get(cfg.TIME_FORMAT, cfg.HHMMSS) == cfg.S)
        self.rbHMS.setChecked(self.pj.get(cfg.TIME_FORMAT, cfg.HHMMSS) != cfg.S)
        self.lbProjectFilePath.setText(project_file_name or "(Unsaved project)")
        self.lb_project_format_version.setText(f"Project format version: {self.pj.get(cfg.PROJECT_VERSION, cfg.project_format_version)}")

        # Categories
        cats = list(self.pj.get(cfg.BEHAVIORAL_CATEGORIES) or [])
        for b in (self.pj.get(cfg.ETHOGRAM) or {}).values():
            if (cat := b.get("category", "")) and cat not in cats:
                cats.append(cat)
        self.pj[cfg.BEHAVIORAL_CATEGORIES] = cats
        self._refresh_category_widgets()

        # Behaviors
        self.twBehaviors.setRowCount(0)
        for idx in util.sorted_keys(self.pj.get(cfg.ETHOGRAM) or {}):
            beh = self.pj[cfg.ETHOGRAM][idx]
            self._append_behavior_row(beh, original_identity=(beh.get(cfg.BEHAVIOR_CODE, ""), _is_state_type(beh.get(cfg.TYPE, ""))))
        self.twBehaviors.resizeColumnsToContents()
        if self.twBehaviors.rowCount() > 0:
            self.twBehaviors.selectRow(0)
            self._load_behavior_detail(0)
        else:
            self._load_behavior_detail(-1)

        # Subjects
        self.twSubjects.setRowCount(0)
        for idx in util.sorted_keys(self.pj.get(cfg.SUBJECTS) or {}):
            sub = self.pj[cfg.SUBJECTS][idx]
            r = self.twSubjects.rowCount()
            self.twSubjects.insertRow(r)
            row_id = self._register_orig_row(self._orig_subject_rows, sub)
            for c, field in enumerate(cfg.subjectsFields):
                item = QTableWidgetItem(str(sub.get(field, "")))
                if field == cfg.SUBJECT_NAME:
                    item.setData(Qt.ItemDataRole.UserRole, str(sub.get(field, "")))
                    item.setData(Qt.ItemDataRole.UserRole + 1, row_id)
                self.twSubjects.setItem(r, c, item)
        self.twSubjects.resizeColumnsToContents()

        # Independent Variables
        self.twVariables.setRowCount(0)
        for idx in util.sorted_keys(self.pj.get(cfg.INDEPENDENT_VARIABLES) or {}):
            var = self.pj[cfg.INDEPENDENT_VARIABLES][idx]
            self._append_variable_row(var)
        self.twVariables.resizeColumnsToContents()

    def _cell_text(self, table: QTableWidget, row: int, col: int) -> str:
        item = table.item(row, col)
        return item.text() if item is not None else ""

    def _set_cell_text(self, table: QTableWidget, row: int, col: int, text: str) -> QTableWidgetItem:
        item = table.item(row, col)
        if item is None:
            item = QTableWidgetItem()
            table.setItem(row, col, item)
        item.setText(text)
        return item

    def _append_behavior_row(self, beh: dict[str, Any], *, original_identity: tuple[str, bool] | None = None) -> int:
        r = self.twBehaviors.rowCount()
        self.twBehaviors.insertRow(r)
        row_id = self._register_orig_row(self._orig_behavior_rows, beh)
        for field, col in cfg.behavioursFields.items():
            val = beh.get(field, cfg.DEFAULT_BEHAVIOR_TYPE if field == cfg.TYPE else "")
            txt = json.dumps(val) if (field == cfg.MODIFIERS and isinstance(val, dict) and val) else ("" if field == cfg.MODIFIERS else str(val or ""))
            item = QTableWidgetItem(txt)
            if field == cfg.BEHAVIOR_CODE:
                item.setData(Qt.ItemDataRole.UserRole, original_identity)
                item.setData(Qt.ItemDataRole.UserRole + 1, row_id)
            if field == cfg.COLOR:
                disp_col = txt if theme.resolve_qt_color(txt).isValid() else cfg.BEHAVIORS_PLOT_COLORS[r % len(cfg.BEHAVIORS_PLOT_COLORS)]
                item.setIcon(_color_swatch_icon(disp_col))
            self.twBehaviors.setItem(r, col, item)
        return r

    def _append_variable_row(self, var: dict[str, Any]) -> int:
        r = self.twVariables.rowCount()
        self.twVariables.insertRow(r)
        row_id = self._register_orig_row(self._orig_variable_rows, var)
        for c, field in enumerate(cfg.tw_indVarFields):
            val = str(var.get(field, cfg.TEXT if field == "type" else ""))
            item = QTableWidgetItem(val)
            if c == 0:
                item.setData(Qt.ItemDataRole.UserRole + 1, row_id)
            self.twVariables.setItem(r, c, item)
        cb = QComboBox(self.twVariables)
        cb.addItems(list(_INDVAR_TYPES))
        cur_type = str(var.get("type", cfg.TEXT))
        if cur_type in _INDVAR_TYPES:
            cb.setCurrentText(cur_type)
        cb.currentTextChanged.connect(lambda t, row_ref=cb: self._sync_var_type(row_ref, t))
        self.twVariables.setCellWidget(r, 2, cb)
        return r

    def _sync_var_type(self, combo: QComboBox, text: str) -> None:
        for r in range(self.twVariables.rowCount()):
            if self.twVariables.cellWidget(r, 2) is combo:
                self._set_cell_text(self.twVariables, r, 2, text)
                break

    # ---- Behavior Master CRUD ----
    def add_behavior(self) -> int:
        existing = {self._cell_text(self.twBehaviors, r, cfg.behavioursFields["code"]) for r in range(self.twBehaviors.rowCount())}
        n = self.twBehaviors.rowCount() + 1
        code = f"Behavior_{n}"
        while code in existing:
            n += 1
            code = f"Behavior_{n}"
        row = self._append_behavior_row(
            {
                cfg.TYPE: cfg.DEFAULT_BEHAVIOR_TYPE,
                "key": "",
                "code": code,
                "description": "",
                cfg.COLOR: "",
                "category": "",
                cfg.MODIFIERS: {},
                "excluded": "",
                "coding map": "",
            },
            original_identity=None,
        )
        self.twBehaviors.selectRow(row)
        self._load_behavior_detail(row)
        self.ed_behav_code.setFocus()
        self.ed_behav_code.selectAll()
        return row

    def clone_behavior(self) -> int | None:
        r = self.twBehaviors.currentRow()
        if r < 0:
            return None
        beh = self._row_to_behavior_dict(r)
        existing = {self._cell_text(self.twBehaviors, i, cfg.behavioursFields["code"]) for i in range(self.twBehaviors.rowCount())}
        base = beh["code"] or "Behavior"
        cand = f"{base}_copy"
        k = 2
        while cand in existing:
            cand = f"{base}_copy_{k}"
            k += 1
        beh["code"] = cand
        beh["key"] = ""
        row = self._append_behavior_row(beh, original_identity=None)
        self.twBehaviors.selectRow(row)
        self._load_behavior_detail(row)
        return row

    def remove_behavior(self) -> None:
        r = self.twBehaviors.currentRow()
        if r < 0:
            return
        removed_code = self._cell_text(self.twBehaviors, r, cfg.behavioursFields["code"])
        self.twBehaviors.removeRow(r)
        # Clean symmetric exclusions referencing removed code
        if removed_code:
            ex_col = cfg.behavioursFields["excluded"]
            for i in range(self.twBehaviors.rowCount()):
                ex = [c for c in _parse_excluded(self._cell_text(self.twBehaviors, i, ex_col)) if c != removed_code]
                self._set_cell_text(self.twBehaviors, i, ex_col, _format_excluded(ex))
        nxt = min(r, self.twBehaviors.rowCount() - 1)
        if nxt >= 0:
            self.twBehaviors.selectRow(nxt)
        self._load_behavior_detail(nxt)

    def _swap_rows(self, table: QTableWidget, r1: int, r2: int) -> None:
        for c in range(table.columnCount()):
            i1 = table.takeItem(r1, c)
            i2 = table.takeItem(r2, c)
            table.setItem(r1, c, i2)
            table.setItem(r2, c, i1)

    def _move_behavior(self, delta: int) -> None:
        r = self.twBehaviors.currentRow()
        target = r + delta
        if r < 0 or not (0 <= target < self.twBehaviors.rowCount()):
            return
        self._swap_rows(self.twBehaviors, r, target)
        self.twBehaviors.selectRow(target)
        self._load_behavior_detail(target)

    # ---- Behavior Detail Live-Sync ----
    def _load_behavior_detail(self, row: int) -> None:
        self._syncing_detail = True
        try:
            enabled = 0 <= row < self.twBehaviors.rowCount()
            self.detail_pane.setEnabled(enabled)
            if not enabled:
                self.ed_behav_code.clear()
                self.ed_behav_key.clear()
                self.te_behav_desc.clear()
                self.lw_mod_sets.clear()
                self._rebuild_exclusion_chips(-1)
                return

            f = cfg.behavioursFields
            self.ed_behav_code.setText(self._cell_text(self.twBehaviors, row, f["code"]))
            self.ed_behav_key.setText(self._cell_text(self.twBehaviors, row, f["key"]))
            btype = self._cell_text(self.twBehaviors, row, f[cfg.TYPE]) or cfg.DEFAULT_BEHAVIOR_TYPE
            idx_t = self.cb_behav_type.findText(btype)
            self.cb_behav_type.setCurrentIndex(max(0, idx_t))
            cat = self._cell_text(self.twBehaviors, row, f["category"])
            idx_c = self.cb_behav_category.findData(cat)
            self.cb_behav_category.setCurrentIndex(max(0, idx_c))
            self._update_color_button(self._cell_text(self.twBehaviors, row, f[cfg.COLOR]))
            self.te_behav_desc.setPlainText(self._cell_text(self.twBehaviors, row, f["description"]))
            self._rebuild_exclusion_chips(row)
            self._reload_modifiers_list(row)
        finally:
            self._syncing_detail = False

    def _on_detail_edited(self) -> None:
        if self._syncing_detail:
            return
        row = self.twBehaviors.currentRow()
        if row < 0:
            return
        f = cfg.behavioursFields
        old_code = self._cell_text(self.twBehaviors, row, f["code"])
        new_code = self.ed_behav_code.text().strip()
        self._set_cell_text(self.twBehaviors, row, f["code"], new_code)
        self._set_cell_text(self.twBehaviors, row, f["key"], self.ed_behav_key.text())
        self._set_cell_text(self.twBehaviors, row, f[cfg.TYPE], self.cb_behav_type.currentText())
        self._set_cell_text(self.twBehaviors, row, f["category"], self.cb_behav_category.currentData() or "")
        self._set_cell_text(self.twBehaviors, row, f["description"], self.te_behav_desc.toPlainText())
        if old_code and new_code and old_code != new_code:
            # Keep live exclusion lists pointing to new code while editing
            ex_col = f["excluded"]
            for i in range(self.twBehaviors.rowCount()):
                ex = _parse_excluded(self._cell_text(self.twBehaviors, i, ex_col))
                if old_code in ex:
                    self._set_cell_text(self.twBehaviors, i, ex_col, _format_excluded([new_code if c == old_code else c for c in ex]))
        self._rebuild_exclusion_chips(row)

    def _update_color_button(self, color_str: str) -> None:
        col = QColor(color_str) if color_str else QColor()
        if col.isValid():
            fg = "#111" if (0.299 * col.red() + 0.587 * col.green() + 0.114 * col.blue()) > 155 else "#fff"
            self.btn_behav_color.setText(color_str)
            self.btn_behav_color.setStyleSheet(f"background-color: {color_str}; color: {fg};")
        else:
            self.btn_behav_color.setText("Choose color…")
            self.btn_behav_color.setStyleSheet("")

    def _pick_behavior_color(self) -> None:
        row = self.twBehaviors.currentRow()
        if row < 0:
            return
        cur = self._cell_text(self.twBehaviors, row, cfg.behavioursFields[cfg.COLOR])
        chosen = QColorDialog.getColor(QColor(cur) if cur else QColor("#3b82f6"), self, "Select behavior color")
        if chosen.isValid():
            self.set_behavior_color(row, chosen.name())

    def set_behavior_color(self, row: int, color_hex: str) -> None:
        col = cfg.behavioursFields[cfg.COLOR]
        item = self._set_cell_text(self.twBehaviors, row, col, color_hex)
        disp_col = color_hex if theme.resolve_qt_color(color_hex).isValid() else cfg.BEHAVIORS_PLOT_COLORS[row % len(cfg.BEHAVIORS_PLOT_COLORS)]
        item.setIcon(_color_swatch_icon(disp_col))
        if row == self.twBehaviors.currentRow():
            self._update_color_button(color_hex)

    def _clear_behavior_color(self) -> None:
        if (row := self.twBehaviors.currentRow()) >= 0:
            self.set_behavior_color(row, "")

    # ---- Exclusions Chips (Symmetric) ----
    def _rebuild_exclusion_chips(self, row: int) -> None:
        while self._excl_grid.count():
            child = self._excl_grid.takeAt(0)
            if child.widget() is not None:
                child.widget().deleteLater()
        self.exclusion_chips.clear()
        if row < 0:
            return
        f = cfg.behavioursFields
        cur_code = self._cell_text(self.twBehaviors, row, f["code"])
        cur_excl = set(_parse_excluded(self._cell_text(self.twBehaviors, row, f["excluded"])))
        others = [
            self._cell_text(self.twBehaviors, i, f["code"])
            for i in range(self.twBehaviors.rowCount())
            if i != row and self._cell_text(self.twBehaviors, i, f["code"])
        ]
        cols = 3
        for idx, code in enumerate(others):
            chip = QPushButton(code, self._excl_grid_host)
            chip.setObjectName("exclChip")
            chip.setCheckable(True)
            chip.setChecked(code in cur_excl)
            chip.toggled.connect(lambda checked, other=code: self._toggle_exclusion_symmetric(other, checked))
            self._excl_grid.addWidget(chip, idx // cols, idx % cols)
            self.exclusion_chips[code] = chip
        self.btn_excl_category.setEnabled(bool(self._cell_text(self.twBehaviors, row, f["category"])))
        self.grp_exclusions.setTitle(f"Mutually Exclusive Behaviors ({len(cur_excl)} selected)" if cur_code else "Mutually Exclusive Behaviors")

    def _find_behavior_row(self, code: str) -> int:
        col = cfg.behavioursFields["code"]
        for i in range(self.twBehaviors.rowCount()):
            if self._cell_text(self.twBehaviors, i, col) == code:
                return i
        return -1

    def _set_pair_exclusion(self, row_a: int, code_b: str, active: bool) -> None:
        f = cfg.behavioursFields
        code_a = self._cell_text(self.twBehaviors, row_a, f["code"])
        if not code_a or not code_b or code_a == code_b:
            return
        for r, peer in ((row_a, code_b), (self._find_behavior_row(code_b), code_a)):
            if r < 0:
                continue
            items = _parse_excluded(self._cell_text(self.twBehaviors, r, f["excluded"]))
            if active and peer not in items:
                items.append(peer)
            elif not active and peer in items:
                items = [x for x in items if x != peer]
            self._set_cell_text(self.twBehaviors, r, f["excluded"], _format_excluded(items))

    def _toggle_exclusion_symmetric(self, other_code: str, checked: bool) -> None:
        row = self.twBehaviors.currentRow()
        if row < 0:
            return
        self._set_pair_exclusion(row, other_code, checked)
        ex = _parse_excluded(self._cell_text(self.twBehaviors, row, cfg.behavioursFields["excluded"]))
        self.grp_exclusions.setTitle(f"Mutually Exclusive Behaviors ({len(ex)} selected)")

    def exclude_within_category(self) -> None:
        row = self.twBehaviors.currentRow()
        if row < 0:
            return
        f = cfg.behavioursFields
        cat = self._cell_text(self.twBehaviors, row, f["category"])
        if not cat:
            return
        for i in range(self.twBehaviors.rowCount()):
            if i != row and self._cell_text(self.twBehaviors, i, f["category"]) == cat:
                self._set_pair_exclusion(row, self._cell_text(self.twBehaviors, i, f["code"]), True)
        self._rebuild_exclusion_chips(row)

    def clear_current_exclusions(self) -> None:
        row = self.twBehaviors.currentRow()
        if row < 0:
            return
        for other in _parse_excluded(self._cell_text(self.twBehaviors, row, cfg.behavioursFields["excluded"])):
            self._set_pair_exclusion(row, other, False)
        self._rebuild_exclusion_chips(row)

    # ---- Inline Modifier Sets ----
    def _row_modifiers_dict(self, row: int) -> dict[str, dict[str, Any]]:
        raw = self._cell_text(self.twBehaviors, row, cfg.behavioursFields[cfg.MODIFIERS]).strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _write_row_modifiers_dict(self, row: int, mods: dict[str, dict[str, Any]]) -> None:
        normalized = {str(i): mods[k] for i, k in enumerate(util.sorted_keys(mods))}
        self._set_cell_text(self.twBehaviors, row, cfg.behavioursFields[cfg.MODIFIERS], json.dumps(normalized) if normalized else "")

    def _reload_modifiers_list(self, row: int, select_idx: int = 0) -> None:
        self._syncing_mod = True
        try:
            self.lw_mod_sets.clear()
            mods = self._row_modifiers_dict(row) if row >= 0 else {}
            for k in util.sorted_keys(mods):
                m = mods[k]
                name = m.get("name") or f"Set #{int(k) + 1}"
                mtype = cfg.MODIFIERS_STR.get(m.get("type", cfg.SINGLE_SELECTION), "Single")
                suffix = " [stop]" if m.get("ask at stop") else ""
                self.lw_mod_sets.addItem(f"{name} ({mtype.split()[0]}){suffix}")
            if self.lw_mod_sets.count() > 0:
                self.lw_mod_sets.setCurrentRow(min(select_idx, self.lw_mod_sets.count() - 1))
            self._load_modifier_set_detail(self.lw_mod_sets.currentRow())
        finally:
            self._syncing_mod = False

    def _load_modifier_set_detail(self, mod_row: int) -> None:
        self._syncing_mod = True
        try:
            brow = self.twBehaviors.currentRow()
            mods = self._row_modifiers_dict(brow) if brow >= 0 else {}
            keys = util.sorted_keys(mods)
            valid = 0 <= mod_row < len(keys)
            for w in (self.ed_mod_name, self.cb_mod_type, self.cb_mod_ask_at_stop, self.te_mod_values, self.btn_mod_del):
                w.setEnabled(valid)
            if not valid:
                self.ed_mod_name.clear()
                self.te_mod_values.clear()
                self.cb_mod_ask_at_stop.setChecked(False)
                return
            m = mods[keys[mod_row]]
            self.ed_mod_name.setText(str(m.get("name", "")))
            t_idx = self.cb_mod_type.findData(m.get("type", cfg.SINGLE_SELECTION))
            self.cb_mod_type.setCurrentIndex(max(0, t_idx))
            self.cb_mod_ask_at_stop.setChecked(bool(m.get("ask at stop", False)))
            self.te_mod_values.setPlainText("\n".join(str(v) for v in (m.get("values") or ())))
            self.te_mod_values.setEnabled(m.get("type", cfg.SINGLE_SELECTION) != cfg.NUMERIC_MODIFIER)
        finally:
            self._syncing_mod = False

    def _on_mod_detail_edited(self) -> None:
        if self._syncing_mod:
            return
        brow, mrow = self.twBehaviors.currentRow(), self.lw_mod_sets.currentRow()
        if brow < 0 or mrow < 0:
            return
        mods = self._row_modifiers_dict(brow)
        keys = util.sorted_keys(mods)
        if not (0 <= mrow < len(keys)):
            return
        mtype = self.cb_mod_type.currentData()
        vals = [] if mtype == cfg.NUMERIC_MODIFIER else [ln.strip() for ln in self.te_mod_values.toPlainText().splitlines() if ln.strip()]
        entry = dict(mods.get(keys[mrow]) or {})
        entry.update(
            {
                "name": self.ed_mod_name.text().strip(),
                "type": mtype,
                "values": vals,
                "ask at stop": self.cb_mod_ask_at_stop.isChecked(),
            }
        )
        mods[keys[mrow]] = entry
        self._write_row_modifiers_dict(brow, mods)
        self.te_mod_values.setEnabled(mtype != cfg.NUMERIC_MODIFIER)
        if (item := self.lw_mod_sets.item(mrow)) is not None:
            name = mods[keys[mrow]]["name"] or f"Set #{mrow + 1}"
            short_t = cfg.MODIFIERS_STR.get(mtype, "Single").split()[0]
            item.setText(f"{name} ({short_t}){' [stop]' if mods[keys[mrow]]['ask at stop'] else ''}")

    def add_modifier_set(self) -> int | None:
        brow = self.twBehaviors.currentRow()
        if brow < 0:
            return None
        mods = self._row_modifiers_dict(brow)
        nxt = str(len(mods))
        mods[nxt] = {"name": f"Modifier {len(mods) + 1}", "type": cfg.SINGLE_SELECTION, "values": [], "ask at stop": False}
        self._write_row_modifiers_dict(brow, mods)
        self._reload_modifiers_list(brow, select_idx=len(mods) - 1)
        return len(mods) - 1

    def delete_modifier_set(self) -> None:
        brow, mrow = self.twBehaviors.currentRow(), self.lw_mod_sets.currentRow()
        if brow < 0 or mrow < 0:
            return
        mods = self._row_modifiers_dict(brow)
        keys = util.sorted_keys(mods)
        if 0 <= mrow < len(keys):
            del mods[keys[mrow]]
            self._write_row_modifiers_dict(brow, mods)
            self._reload_modifiers_list(brow, select_idx=max(0, mrow - 1))

    def _populate_copy_modifiers_menu(self) -> None:
        self._mod_copy_menu.clear()
        brow = self.twBehaviors.currentRow()
        added = 0
        for i in range(self.twBehaviors.rowCount()):
            if i == brow:
                continue
            mods = self._row_modifiers_dict(i)
            if mods:
                code = self._cell_text(self.twBehaviors, i, cfg.behavioursFields["code"])
                self._mod_copy_menu.addAction(
                    f"{code} ({len(mods)} set{'s' * (len(mods) != 1)})",
                    lambda src_row=i: self.copy_modifier_sets_from_row(src_row),
                )
                added += 1
        if not added:
            act = self._mod_copy_menu.addAction("(No other behavior has modifier sets)")
            act.setEnabled(False)

    def copy_modifier_sets_from_row(self, src_row: int) -> bool:
        dst_row = self.twBehaviors.currentRow()
        if dst_row < 0 or src_row < 0 or src_row == dst_row:
            return False
        src_mods = self._row_modifiers_dict(src_row)
        if not src_mods:
            return False
        dst_mods = self._row_modifiers_dict(dst_row)
        base = len(dst_mods)
        for offset, k in enumerate(util.sorted_keys(src_mods)):
            dst_mods[str(base + offset)] = copy.deepcopy(src_mods[k])
        self._write_row_modifiers_dict(dst_row, dst_mods)
        self._reload_modifiers_list(dst_row, select_idx=base)
        return True

    # ---- Subjects CRUD ----
    def add_subject(self) -> int:
        r = self.twSubjects.rowCount()
        self.twSubjects.insertRow(r)
        name = f"Subject_{r + 1}"
        for c, txt in enumerate(("", name, "")):
            item = QTableWidgetItem(txt)
            if c == 1:
                item.setData(Qt.ItemDataRole.UserRole, None)
            self.twSubjects.setItem(r, c, item)
        self.twSubjects.selectRow(r)
        return r

    def remove_subject(self) -> None:
        if (r := self.twSubjects.currentRow()) >= 0:
            self.twSubjects.removeRow(r)

    def _move_subject(self, delta: int) -> None:
        r = self.twSubjects.currentRow()
        target = r + delta
        if r < 0 or not (0 <= target < self.twSubjects.rowCount()):
            return
        self._swap_rows(self.twSubjects, r, target)
        self.twSubjects.selectRow(target)

    # ---- Variables & Categories CRUD ----
    def add_variable(self) -> int:
        return self._append_variable_row({"label": f"var_{self.twVariables.rowCount() + 1}", "description": "", "type": cfg.TEXT, "default value": "", "possible values": ""})

    def remove_variable(self) -> None:
        if (r := self.twVariables.currentRow()) >= 0:
            self.twVariables.removeRow(r)

    def _refresh_category_widgets(self) -> None:
        cats = list(self.pj.get(cfg.BEHAVIORAL_CATEGORIES) or [])
        cur_cat = self.cb_behav_category.currentData() if hasattr(self, "cb_behav_category") else ""
        self.cb_behav_category.blockSignals(True)
        self.cb_behav_category.clear()
        self.cb_behav_category.addItem("(None)", "")
        for c in cats:
            self.cb_behav_category.addItem(c, c)
        idx = self.cb_behav_category.findData(cur_cat or "")
        self.cb_behav_category.setCurrentIndex(max(0, idx))
        self.cb_behav_category.blockSignals(False)
        self.lw_categories.clear()
        self.lw_categories.addItems(cats)

    def _quick_add_category(self) -> None:
        name, ok = QInputDialog.getText(self, "New Behavioral Category", "Category name:")
        name = name.strip()
        if ok and name:
            cats = self.pj.setdefault(cfg.BEHAVIORAL_CATEGORIES, [])
            if name not in cats:
                cats.append(name)
            self._refresh_category_widgets()
            if (idx := self.cb_behav_category.findData(name)) >= 0:
                self.cb_behav_category.setCurrentIndex(idx)

    def rename_category(self) -> None:
        if (item := self.lw_categories.currentItem()) is None:
            return
        old = item.text()
        new, ok = QInputDialog.getText(self, "Rename Category", "New category name:", text=old)
        new = new.strip()
        if not ok or not new or new == old:
            return
        cats = self.pj.setdefault(cfg.BEHAVIORAL_CATEGORIES, [])
        self.pj[cfg.BEHAVIORAL_CATEGORIES] = [new if c == old else c for c in cats]
        col = cfg.behavioursFields["category"]
        for r in range(self.twBehaviors.rowCount()):
            if self._cell_text(self.twBehaviors, r, col) == old:
                self._set_cell_text(self.twBehaviors, r, col, new)
        self._refresh_category_widgets()
        if self.twBehaviors.currentRow() >= 0:
            self._load_behavior_detail(self.twBehaviors.currentRow())

    def remove_category(self) -> None:
        if (item := self.lw_categories.currentItem()) is None:
            return
        old = item.text()
        self.pj[cfg.BEHAVIORAL_CATEGORIES] = [c for c in self.pj.get(cfg.BEHAVIORAL_CATEGORIES, []) if c != old]
        col = cfg.behavioursFields["category"]
        for r in range(self.twBehaviors.rowCount()):
            if self._cell_text(self.twBehaviors, r, col) == old:
                self._set_cell_text(self.twBehaviors, r, col, "")
        self._refresh_category_widgets()

    # ---- Validation & Save ----
    def _row_to_behavior_dict(self, row: int) -> dict[str, Any]:
        f = cfg.behavioursFields
        code_item = self.twBehaviors.item(row, f["code"])
        row_id = code_item.data(Qt.ItemDataRole.UserRole + 1) if code_item is not None else None
        base = copy.deepcopy(self._orig_behavior_rows.get(row_id, {})) if row_id is not None else {}
        base.update(
            {
                cfg.TYPE: self._cell_text(self.twBehaviors, row, f[cfg.TYPE]) or cfg.DEFAULT_BEHAVIOR_TYPE,
                "key": self._cell_text(self.twBehaviors, row, f["key"]),
                "code": self._cell_text(self.twBehaviors, row, f["code"]).strip(),
                "description": self._cell_text(self.twBehaviors, row, f["description"]),
                cfg.COLOR: self._cell_text(self.twBehaviors, row, f[cfg.COLOR]),
                "category": self._cell_text(self.twBehaviors, row, f["category"]),
                cfg.MODIFIERS: self._row_modifiers_dict(row),
                "excluded": self._cell_text(self.twBehaviors, row, f["excluded"]),
                "coding map": self._cell_text(self.twBehaviors, row, f["coding map"]),
            }
        )
        return base

    def check_ethogram(self) -> dict[str, Any]:
        etho: dict[str, Any] = {}
        seen: set[str] = set()
        for r in range(self.twBehaviors.rowCount()):
            beh = self._row_to_behavior_dict(r)
            code = beh["code"]
            if not code:
                QMessageBox.warning(self, cfg.programName, f"Behavior at row #{r + 1} has an empty code.")
                return {cfg.CANCEL: True}
            if "|" in code:
                QMessageBox.warning(self, cfg.programName, f"The '|' character is not allowed in behavior code '{code}'.")
                return {cfg.CANCEL: True}
            if code in seen:
                QMessageBox.warning(self, cfg.programName, f"Duplicate behavior code '{code}' at row #{r + 1}.")
                return {cfg.CANCEL: True}
            seen.add(code)
            etho[str(r)] = beh
        return etho

    def _confirm_destructive_changes(self, messages: list[str]) -> bool:
        ans = QMessageBox.warning(
            self,
            cfg.programName,
            "Some changes affect behaviors or subjects already used in coded observations:\n\n• "
            + "\n• ".join(messages)
            + "\n\nApply these changes anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return ans == QMessageBox.StandardButton.Yes

    def pbOK_clicked(self) -> None:
        new_etho = self.check_ethogram()
        if cfg.CANCEL in new_etho:
            return

        # Subjects validation
        new_subjects: dict[str, dict[str, str]] = {}
        seen_subjs: set[str] = set()
        subject_renames: dict[str, str] = {}
        surviving_orig_subjs: set[str] = set()
        for r in range(self.twSubjects.rowCount()):
            name = self._cell_text(self.twSubjects, r, 1).strip()
            if not name:
                QMessageBox.warning(self, cfg.programName, f"Subject at row #{r + 1} has an empty name.")
                return
            if name in seen_subjs:
                QMessageBox.warning(self, cfg.programName, f"Duplicate subject name '{name}' at row #{r + 1}.")
                return
            seen_subjs.add(name)
            name_item = self.twSubjects.item(r, 1)
            orig_name = name_item.data(Qt.ItemDataRole.UserRole) if name_item is not None else None
            if orig_name:
                surviving_orig_subjs.add(orig_name)
                if orig_name != name:
                    subject_renames[orig_name] = name
            s_row_id = name_item.data(Qt.ItemDataRole.UserRole + 1) if name_item is not None else None
            s_base = copy.deepcopy(self._orig_subject_rows.get(s_row_id, {})) if s_row_id is not None else {}
            s_base.update(
                {
                    cfg.SUBJECT_KEY: self._cell_text(self.twSubjects, r, 0),
                    cfg.SUBJECT_NAME: name,
                    cfg.DESCRIPTION: self._cell_text(self.twSubjects, r, 2),
                }
            )
            new_subjects[str(r)] = s_base

        # Track behavior renames & destructive changes against coded events
        behavior_renames: dict[str, str] = {}
        surviving_orig_codes: set[str] = set()
        type_changed_codes: list[str] = []
        used_behaviors, used_subjects = used_codes_and_subjects(self.pj)

        for r in range(self.twBehaviors.rowCount()):
            code_item = self.twBehaviors.item(r, cfg.behavioursFields["code"])
            orig = code_item.data(Qt.ItemDataRole.UserRole) if code_item is not None else None
            new_code = new_etho[str(r)]["code"]
            new_is_state = _is_state_type(new_etho[str(r)][cfg.TYPE])
            if orig:
                orig_code, orig_is_state = orig
                surviving_orig_codes.add(orig_code)
                if orig_code != new_code:
                    behavior_renames[orig_code] = new_code
                if orig_code in used_behaviors and orig_is_state != new_is_state:
                    type_changed_codes.append(orig_code)

        orig_etho_codes = {b.get(cfg.BEHAVIOR_CODE, "") for b in (self.pj.get(cfg.ETHOGRAM) or {}).values()}
        orig_subj_names = {s.get(cfg.SUBJECT_NAME, "") for s in (self.pj.get(cfg.SUBJECTS) or {}).values()}
        deleted_used_behaviors = sorted((orig_etho_codes - surviving_orig_codes) & used_behaviors)
        deleted_used_subjects = sorted((orig_subj_names - surviving_orig_subjs) & used_subjects)

        warnings: list[str] = []
        if deleted_used_behaviors:
            warnings.append(f"Deleted behavior(s) used in events: {', '.join(deleted_used_behaviors)}")
        if type_changed_codes:
            warnings.append(f"Point/State type changed for coded behavior(s): {', '.join(type_changed_codes)}")
        if deleted_used_subjects:
            warnings.append(f"Deleted subject(s) used in events: {', '.join(deleted_used_subjects)}")
        if warnings and not self._confirm_destructive_changes(warnings):
            return

        # Independent variables
        new_vars: dict[str, dict[str, Any]] = {}
        for r in range(self.twVariables.rowCount()):
            lbl = self._cell_text(self.twVariables, r, 0).strip()
            if not lbl:
                continue
            cb = self.twVariables.cellWidget(r, 2)
            vtype = cb.currentText() if isinstance(cb, QComboBox) else (self._cell_text(self.twVariables, r, 2) or cfg.TEXT)
            lbl_item = self.twVariables.item(r, 0)
            v_row_id = lbl_item.data(Qt.ItemDataRole.UserRole + 1) if lbl_item is not None else None
            v_base = copy.deepcopy(self._orig_variable_rows.get(v_row_id, {})) if v_row_id is not None else {}
            v_base.update(
                {
                    "label": lbl,
                    "description": self._cell_text(self.twVariables, r, 1),
                    "type": vtype,
                    "default value": self._cell_text(self.twVariables, r, 3),
                    "possible values": self._cell_text(self.twVariables, r, 4),
                }
            )
            new_vars[str(len(new_vars))] = v_base

        self.pj[cfg.PROJECT_NAME] = self.leProjectName.text().strip()
        self.pj[cfg.PROJECT_DATE] = self.dteDate.dateTime().toString("yyyy-MM-ddThh:mm:ss")
        self.pj[cfg.PROJECT_DESCRIPTION] = self.teDescription.toPlainText()
        self.pj[cfg.TIME_FORMAT] = cfg.S if self.rbSeconds.isChecked() else cfg.HHMMSS
        self.pj[cfg.ETHOGRAM] = new_etho
        self.pj[cfg.SUBJECTS] = new_subjects
        self.pj[cfg.INDEPENDENT_VARIABLES] = new_vars

        self.behavior_renames = behavior_renames
        self.subject_renames = subject_renames
        propagate_renames(self.pj, behavior_renames, subject_renames)
        self.accept()


ProjectEditorDialog = projectDialog
