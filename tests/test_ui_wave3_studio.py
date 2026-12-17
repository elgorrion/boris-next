# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Headless Qt tests for UI Wave 3 (Steps 6, 7, 8): keymaps/chrome, Master-Detail project editor, and 4-tab Results sheet."""

from __future__ import annotations

import copy
import json
from decimal import Decimal as dec
from pathlib import Path
from unittest.mock import Mock

import tablib
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent, QKeySequence
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QToolButton

from boris import config as cfg
from boris import (
    config_file,
    core,
    event_undo,
    export_observation,
    project,
    project_import_export,
    results_sheet,
    time_budget_widget,
    workspace_ux,
)


def _key_event(key: Qt.Key, text: str = "", mods: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> QKeyEvent:
    return QKeyEvent(QEvent.Type.KeyPress, int(key), mods, text)


def _make_window(qapp, tmp_path: Path, monkeypatch) -> core.MainWindow:
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    win = core.MainWindow("", no_first_launch_dialog=True)
    qapp.processEvents()
    return win


def _teardown(qapp, win: core.MainWindow) -> None:
    win.projectChanged = False
    win.observationId = ""
    win.close()
    win.deleteLater()
    qapp.processEvents()


def _multi_obs_project(media_path: str, missing_path: str) -> dict:
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj[cfg.PROJECT_NAME] = "Wave 3 Multi-Obs Study"
    pj[cfg.BEHAVIORAL_CATEGORIES] = ["Locomotion", "Play", "Visibility"]
    pj[cfg.ETHOGRAM] = {
        "0": {
            cfg.TYPE: cfg.STATE_EVENT,
            "key": "w",
            "code": "Walk",
            "description": "Quadrupedal locomotion across arena",
            cfg.COLOR: "#3b82f6",
            "category": "Locomotion",
            cfg.MODIFIERS: {},
            "excluded": "Rest",
            "coding map": "",
        },
        "1": {
            cfg.TYPE: cfg.STATE_EVENT,
            "key": "r",
            "code": "Rest",
            "description": "Stationary resting posture",
            cfg.COLOR: "#10b981",
            "category": "Locomotion",
            cfg.MODIFIERS: {},
            "excluded": "Walk",
            "coding map": "",
        },
        "2": {
            cfg.TYPE: cfg.STATE_EVENT,
            "key": "p",
            "code": "Play",
            "description": "Interactive object play",
            cfg.COLOR: "#f59e0b",
            "category": "Play",
            cfg.MODIFIERS: {
                "0": {"name": "Owner", "type": cfg.SINGLE_SELECTION, "values": ["Alice (a)", "Bob (b)"], "ask at stop": False},
                "1": {"name": "Toy", "type": cfg.SINGLE_SELECTION, "values": ["Ball", "Rope"], "ask at stop": True},
            },
            "excluded": "",
            "coding map": "",
        },
        "3": {
            cfg.TYPE: cfg.STATE_EVENT,
            "key": "o",
            "code": "OutOfSight",
            "description": "Subject occluded from camera",
            cfg.COLOR: "#64748b",
            "category": "Visibility",
            cfg.MODIFIERS: {},
            "excluded": "",
            "coding map": "",
        },
        "4": {
            cfg.TYPE: cfg.POINT_EVENT,
            "key": "b",
            "code": "Bark",
            "description": "Single vocalization",
            cfg.COLOR: "#ef4444",
            "category": "Play",
            cfg.MODIFIERS: {},
            "excluded": "",
            "coding map": "",
        },
        "5": {
            cfg.TYPE: cfg.POINT_EVENT,
            "key": "y",
            "code": "Yawn",
            "description": "Never coded in fixture",
            cfg.COLOR: "",
            "category": "",
            cfg.MODIFIERS: {},
            "excluded": "",
            "coding map": "",
        },
    }
    pj[cfg.SUBJECTS] = {
        "0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "DogA", cfg.DESCRIPTION: "Focal dog A"},
        "1": {cfg.SUBJECT_KEY: "2", cfg.SUBJECT_NAME: "DogB", cfg.DESCRIPTION: "Focal dog B"},
    }
    pj[cfg.INDEPENDENT_VARIABLES] = {
        "0": {"label": "Group", "description": "Study arm", "type": cfg.SET_OF_VALUES, "default value": "Control", "possible values": "Control,Treatment"},
        "1": {"label": "Session", "description": "Trial number", "type": cfg.NUMERIC, "default value": "1", "possible values": ""},
    }
    pj[cfg.BEHAVIORS_CODING_MAP] = [{"name": "Arena", "areas": {"0": {"code": "Walk"}}}]

    def _obs(events, group, session, mpath=media_path, length=100.0):
        return {
            cfg.FILE: {"1": [mpath], **{str(i): [] for i in range(2, 9)}},
            cfg.TYPE: cfg.MEDIA,
            "date": "2026-12-15T10:00:00",
            cfg.DESCRIPTION: f"{group} session {session}",
            cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: events,
            cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
            cfg.INDEPENDENT_VARIABLES: {"Group": group, "Session": session},
            cfg.VISUALIZE_SPECTROGRAM: False,
            cfg.VISUALIZE_WAVEFORM: False,
            cfg.MEDIA_CREATION_DATE_AS_OFFSET: False,
            cfg.MEDIA_SCAN_SAMPLING_DURATION: 0,
            cfg.IMAGE_DISPLAY_DURATION: 1,
            cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS: False,
            cfg.MEDIA_INFO: {
                cfg.LENGTH: {mpath: length},
                cfg.FPS: {mpath: 25.0},
                cfg.HAS_VIDEO: {mpath: True},
                cfg.HAS_AUDIO: {mpath: False},
                cfg.MEDIA_INFO_OFFSET: {"1": 0.0},
                cfg.PLAYER_PLOT_DISPLAY: {mpath: cfg.NOTHING},
            },
        }

    pj[cfg.OBSERVATIONS] = {
        "obs_01_ctrl": _obs(
            [
                [dec("10.000"), "DogA", "Walk", "", "start walk", 250],
                [dec("30.000"), "DogA", "Walk", "", "end walk", 750],
                [dec("40.000"), "DogA", "OutOfSight", "", "hidden", 1000],
                [dec("60.000"), "DogA", "OutOfSight", "", "back", 1500],
                [dec("65.000"), "DogA", "Play", "Alice|Ball", "fetch", 1625],
                [dec("75.000"), "DogA", "Play", "Alice|Ball", "", 1875],
                [dec("80.000"), "DogA", "Bark", "", "loud", 2000],
            ],
            "Control",
            "1",
        ),
        "obs_02_treat_unpaired": _obs(
            [
                [dec("5.000"), "DogA", "Walk", "", "never stopped", 125],
                [dec("12.000"), "DogA", "Bark", "", "", 300],
            ],
            "Treatment",
            "1",
        ),
        "obs_03_empty": _obs([], "Treatment", "2", mpath=missing_path),
        "coder_A": _obs(
            [
                [dec("0.000"), "DogA", "Walk", "", "", 0],
                [dec("10.000"), "DogA", "Walk", "", "", 250],
                [dec("12.000"), "DogA", "Rest", "", "", 300],
                [dec("20.000"), "DogA", "Rest", "", "", 500],
            ],
            "Control",
            "2",
            length=25.0,
        ),
        "coder_B": _obs(
            [
                [dec("0.000"), "DogA", "Walk", "", "", 0],
                [dec("9.000"), "DogA", "Walk", "", "", 225],
                [dec("12.000"), "DogA", "Rest", "", "", 300],
                [dec("20.000"), "DogA", "Rest", "", "", 500],
            ],
            "Control",
            "2",
            length=25.0,
        ),
    }
    return pj


# =============================================================================
# PART 1 — Step 6: Menus, Toolbar, Keymaps, Keys Lock, ? Cheatsheet, Quit Guard
# =============================================================================


def test_step6_menus_toolbar_keymaps_and_persistence(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        # 6 streamlined top-level menus
        top_titles = [a.text().replace("&", "") for a in win.menubar.actions()]
        assert top_titles == ["File", "Edit", "Observation", "View", "Analysis", "Help"]
        assert win.menuTools.toolTipsVisible() is True
        assert win.menuView.toolTipsVisible() is True

        # Streamlined toolbar: Qt.NoFocus on all toolbuttons + save pill intact
        assert win.lb_save_state.parentWidget() is win.toolBar
        tool_buttons = win.toolBar.findChildren(QToolButton)
        assert tool_buttons
        assert all(btn.focusPolicy() == Qt.FocusPolicy.NoFocus for btn in tool_buttons)
        assert win.btn_keys_lock.isCheckable() and win.btn_keys_lock.isChecked()

        # Default Standard OS keymap
        assert win.config_param[cfg.KEYMAP_PRESET] == cfg.KEYMAP_STANDARD
        assert win.actionOpen_project.shortcut() == QKeySequence("Ctrl+O")
        assert win.actionNew_project.shortcut() == QKeySequence("Ctrl+N")
        assert win.actionSave_project.shortcut() == QKeySequence("Ctrl+S")
        assert win.actionQuit.shortcut() == QKeySequence("Ctrl+Q")
        assert win.actionAdd_event.shortcut() == QKeySequence("Ctrl+Shift+A")
        assert win.actionJumpForward.shortcut() == QKeySequence("Alt+Right")
        assert win._sc_inline_filter.key() == QKeySequence("Ctrl+F")

        # Classic BORIS keymap switch & config_file persistence
        win.apply_keymap_preset(cfg.KEYMAP_CLASSIC)
        assert win.actionJumpForward.shortcut() == QKeySequence("Ctrl+F")
        assert win.actionOpen_observation.shortcut() == QKeySequence("Ctrl+O")
        assert win.actionNew_observation.shortcut() == QKeySequence("Ctrl+N")
        assert win.actionClose_observation.shortcut() == QKeySequence("Ctrl+Q")
        assert win.actionAdd_event.shortcut() == QKeySequence("Ctrl+A")
        assert win._sc_inline_filter.key() == QKeySequence("Ctrl+Shift+F")

        config_file.save(win)
        win.config_param = {}
        config_file.read(win)
        assert win.config_param[cfg.KEYMAP_PRESET] == cfg.KEYMAP_CLASSIC

        # Theme cycle button
        win.config_param[cfg.UI_THEME] = "system"
        win.btn_theme_toggle.click()
        assert win.config_param[cfg.UI_THEME] == "light"
        win.btn_theme_toggle.click()
        assert win.config_param[cfg.UI_THEME] == "dark"
    finally:
        _teardown(qapp, win)


def test_step6_keys_lock_cheatsheet_and_quit_guard(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        win.observationId = "obs_01_ctrl"
        win.playerType = cfg.MEDIA
        win.load_tw_events("obs_01_ctrl")
        ts_counter = [50]

        def _next_ts():
            ts_counter[0] += 1
            return dec(f"{ts_counter[0]}.000")

        monkeypatch.setattr(win, "getLaps", _next_ts)
        monkeypatch.setattr(win, "get_frame_index", lambda: 1250)
        monkeypatch.setattr(win, "is_playing", lambda: False)

        # Lock coding keys -> single-key 'b' (Bark) suppressed, Space & coding-pad clicks still work
        before = len(win.event_store.events)
        win.btn_keys_lock.setChecked(False)
        assert win.coding_keys_enabled is False
        win.keyPressEvent(_key_event(Qt.Key.Key_B, "b"))
        assert len(win.event_store.events) == before
        assert "locked" in win.statusbar.currentMessage().lower()

        played = Mock()
        monkeypatch.setattr(win, "play_video", played)
        win.keyPressEvent(_key_event(Qt.Key.Key_Space, " "))
        played.assert_called_once()

        # Coding pad click (Key_unknown) still writes event while keys are locked
        win.keyPressEvent(_key_event(Qt.Key.Key_unknown, "Bark"))
        assert len(win.event_store.events) == before + 1

        # Unlock keys -> 'b' works again
        win.btn_keys_lock.setChecked(True)
        win.keyPressEvent(_key_event(Qt.Key.Key_B, "b"))
        assert len(win.event_store.events) == before + 2

        # '?' Cheatsheet opens when '?' is unassigned in ethogram
        opened_sheets: list[workspace_ux.ShortcutsCheatsheetDialog] = []

        def _fake_show():
            dlg = workspace_ux.ShortcutsCheatsheetDialog(win)
            opened_sheets.append(dlg)
            return dlg

        monkeypatch.setattr(win, "show_shortcuts_cheatsheet", _fake_show)
        win.keyPressEvent(_key_event(Qt.Key.Key_Question, "?"))
        assert len(opened_sheets) == 1
        dlg = opened_sheets[0]
        assert "Standard OS" in dlg.lb_header.text()
        assert dlg.tbl_ethogram.rowCount() == len(pj[cfg.ETHOGRAM])
        assert dlg.tbl_subjects.rowCount() == len(pj[cfg.SUBJECTS])
        dlg.deleteLater()

        # When '?' IS assigned to a behavior key in ethogram, pressing '?' must NOT hijack it
        win.pj[cfg.ETHOGRAM]["4"]["key"] = "?"
        win.keyPressEvent(_key_event(Qt.Key.Key_Question, "?"))
        assert len(opened_sheets) == 1
        assert len(win.event_store.events) == before + 3

        # Quit confirmation guard when observation is open
        closed_obs = Mock()
        closed_win = Mock()
        monkeypatch.setattr(core.observation_operations, "close_observation", closed_obs)
        monkeypatch.setattr(win, "close", closed_win)

        monkeypatch.setattr(win, "_confirm_quit_with_open_observation", lambda: "cancel")
        win.actionQuit_activated()
        closed_obs.assert_not_called()
        closed_win.assert_not_called()

        monkeypatch.setattr(win, "_confirm_quit_with_open_observation", lambda: "close_obs")
        win.actionQuit_activated()
        closed_obs.assert_called_once_with(win)
        closed_win.assert_not_called()

        monkeypatch.setattr(win, "_confirm_quit_with_open_observation", lambda: "quit")
        win.actionQuit_activated()
        closed_win.assert_called_once()
    finally:
        win.close = core.MainWindow.close.__get__(win, core.MainWindow)
        _teardown(qapp, win)


# =============================================================================
# PART 2 — Step 7: Non-Destructive Master-Detail Project & Ethogram Editor
# =============================================================================


def test_step7_master_detail_editor_exclusions_modifiers_and_cascading_rename(qapp, tmp_path: Path, monkeypatch):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"mp4")
    pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))

    dlg = project.projectDialog(pj, dict(cfg.INIT_PARAM), mode=cfg.EDIT, project_file_name=str(tmp_path / "study.boris"))
    try:
        assert dlg.width() == 1100 and dlg.height() == 680
        assert [dlg.tabProject.tabText(i) for i in range(dlg.tabProject.count())] == [
            "Ethogram",
            "Subjects",
            "Variables && Categories",
            "Project Info",
        ]

        # 1) Add new behavior, set category, color swatch, and "Exclusive within category"
        new_row = dlg.add_behavior()
        dlg.ed_behav_code.setText("Trot")
        dlg.ed_behav_key.setText("t")
        dlg.cb_behav_type.setCurrentText(cfg.STATE_EVENT)
        cat_idx = dlg.cb_behav_category.findData("Locomotion")
        dlg.cb_behav_category.setCurrentIndex(cat_idx)
        dlg.set_behavior_color(new_row, "#8b5cf6")
        dlg._on_detail_edited()
        dlg.exclude_within_category()

        # Verify symmetry: Trot excludes Walk & Rest, and Walk & Rest both exclude Trot!
        trot_excl = set(dlg._cell_text(dlg.twBehaviors, new_row, cfg.behavioursFields["excluded"]).split(","))
        assert {"Walk", "Rest"} <= trot_excl
        walk_row = dlg._find_behavior_row("Walk")
        rest_row = dlg._find_behavior_row("Rest")
        assert "Trot" in dlg._cell_text(dlg.twBehaviors, walk_row, cfg.behavioursFields["excluded"]).split(",")
        assert "Trot" in dlg._cell_text(dlg.twBehaviors, rest_row, cfg.behavioursFields["excluded"]).split(",")

        # 2) Inline modifier set with ask_at_stop + Copy modifier sets from Play
        dlg.add_modifier_set()
        dlg.ed_mod_name.setText("Speed")
        dlg.cb_mod_ask_at_stop.setChecked(True)
        dlg.te_mod_values.setPlainText("Slow\nFast")
        dlg._on_mod_detail_edited()
        play_row = dlg._find_behavior_row("Play")
        assert dlg.copy_modifier_sets_from_row(play_row) is True
        trot_mods = dlg._row_modifiers_dict(new_row)
        assert len(trot_mods) == 3
        assert trot_mods["0"]["name"] == "Speed" and trot_mods["0"]["ask at stop"] is True
        assert trot_mods["1"]["name"] == "Owner" and trot_mods["2"]["name"] == "Toy"

        # 3) Safe cascading rename of Walk -> Stride and DogA -> Rex (NO destructive confirmation!)
        confirm_spy = Mock(return_value=False)
        monkeypatch.setattr(dlg, "_confirm_destructive_changes", confirm_spy)
        dlg.twBehaviors.selectRow(walk_row)
        dlg._load_behavior_detail(walk_row)
        dlg.ed_behav_code.setText("Stride")
        dlg._on_detail_edited()

        dlg.twSubjects.item(0, 1).setText("Rex")

        dlg.pbOK_clicked()
        confirm_spy.assert_not_called()
        assert dlg.result() == int(QDialog.DialogCode.Accepted)
        assert dlg.behavior_renames == {"Walk": "Stride"}
        assert dlg.subject_renames == {"DogA": "Rex"}

        # Verify cascading propagation across events, exclusions, and coding map
        obs1_events = dlg.pj[cfg.OBSERVATIONS]["obs_01_ctrl"][cfg.EVENTS]
        assert obs1_events[0][cfg.EVENT_BEHAVIOR_FIELD_IDX] == "Stride"
        assert obs1_events[0][cfg.EVENT_SUBJECT_FIELD_IDX] == "Rex"
        assert dlg.pj[cfg.BEHAVIORS_CODING_MAP][0]["areas"]["0"]["code"] == "Stride"
        rest_entry = next(b for b in dlg.pj[cfg.ETHOGRAM].values() if b["code"] == "Rest")
        assert "Stride" in rest_entry["excluded"].split(",") and "Walk" not in rest_entry["excluded"].split(",")
    finally:
        dlg.deleteLater()


def test_step7_destructive_delete_guard_and_edit_without_closing_obs(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        win.observationId = "obs_01_ctrl"
        win.playerType = cfg.MEDIA
        win.currentSubject = "DogA"
        win.load_tw_events("obs_01_ctrl")

        # Part A: Deleting a behavior used in coded events triggers destructive guard
        dlg = project.projectDialog(copy.deepcopy(win.pj), dict(win.config_param), mode=cfg.EDIT)
        confirm_calls: list[list[str]] = []
        monkeypatch.setattr(dlg, "_confirm_destructive_changes", lambda msgs: (confirm_calls.append(msgs), False)[1])
        walk_row = dlg._find_behavior_row("Walk")
        dlg.twBehaviors.selectRow(walk_row)
        dlg.remove_behavior()
        dlg.pbOK_clicked()
        assert len(confirm_calls) == 1 and any("Walk" in m for m in confirm_calls[0])
        assert dlg.result() != int(QDialog.DialogCode.Accepted)
        dlg.deleteLater()

        # Part B: MainWindow.edit_project(EDIT) keeps active observation OPEN and propagates renames live!
        orig_cls = project.projectDialog

        class _AutoAcceptEditor(orig_cls):
            def exec(self):
                self.add_behavior()
                self.ed_behav_code.setText("Sniff")
                self._on_detail_edited()
                self.twSubjects.item(0, 1).setText("Rex")
                self.pbOK_clicked()
                return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(project, "projectDialog", _AutoAcceptEditor)
        clear_spy = Mock()
        monkeypatch.setattr(win, "clear_interface", clear_spy)

        win.edit_project(cfg.EDIT)

        # Active observation stayed open, clear_interface NOT called, Sniff added & DogA -> Rex updated live
        assert win.observationId == "obs_01_ctrl"
        clear_spy.assert_not_called()
        assert win.currentSubject == "Rex"
        assert any(b["code"] == "Sniff" for b in win.pj[cfg.ETHOGRAM].values())
        assert win.event_store.events[0][cfg.EVENT_SUBJECT_FIELD_IDX] == "Rex"
    finally:
        _teardown(qapp, win)


# =============================================================================
# PART 3 — Step 8: Single-Sheet 4-Tab Results Window (Check/TimeBudget/IRR/Export)
# =============================================================================


def test_step8_results_sheet_all_four_tabs_and_tidy_export(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _multi_obs_project(str(media), str(tmp_path / "missing_video.mp4"))
        win.load_project(str(tmp_path / "study.boris"), False, pj)

        # Open ResultsSheetDialog directly (no active obs -> auto-selects coded observations)
        dlg = results_sheet.ResultsSheetDialog(win, initial_tab="check")
        try:
            # 1) Selector Rail: Independent-variable filter
            g_idx = dlg.cb_indep_var_key.findData("Group")
            assert g_idx > 0
            dlg.cb_indep_var_key.setCurrentIndex(g_idx)
            t_idx = dlg.cb_indep_var_val.findData("Treatment")
            dlg.cb_indep_var_val.setCurrentIndex(t_idx)
            visible_ids = [
                dlg.lw_observations.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(dlg.lw_observations.count())
                if not dlg.lw_observations.item(i).isHidden()
            ]
            assert set(visible_ids) == {"obs_02_treat_unpaired", "obs_03_empty"}

            # Reset filter & select all 5 observations
            dlg.cb_indep_var_key.setCurrentIndex(0)
            dlg._bulk_check_obs("all")
            assert len(dlg.checked_observation_ids()) == 5

            # 2) Tab 1 (Check): Blocking vs Advisory + 1-click Fix unpaired states
            blocking, advisories = results_sheet.diagnose_observations(win.pj, dlg.checked_observation_ids())
            assert any(d["obs_id"] == "obs_02_treat_unpaired" and "Unpaired" in d["issue"] for d in blocking)
            assert any(d["obs_id"] == "obs_03_empty" and "Empty" in d["issue"] for d in advisories)
            assert any(d["obs_id"] == "obs_03_empty" and "Missing media" in d["issue"] for d in advisories)
            assert any("Yawn" in d["details"] for d in advisories)
            assert dlg.btn_fix_unpaired.isEnabled()

            added = dlg.fix_unpaired_selected()
            assert added == 1
            blocking_after, _ = results_sheet.diagnose_observations(win.pj, dlg.checked_observation_ids())
            assert blocking_after == []
            assert not dlg.btn_fix_unpaired.isEnabled()

            # 3) Tab 2 (Time budget): live % of total + inline Subtract excluded behavior denominator
            # Check only obs_01_ctrl (100 s total, Walk=20 s, OutOfSight=20 s)
            for i in range(dlg.lw_observations.count()):
                it = dlg.lw_observations.item(i)
                it.setCheckState(
                    Qt.CheckState.Checked if it.data(Qt.ItemDataRole.UserRole) == "obs_01_ctrl" else Qt.CheckState.Unchecked
                )
            headers, rows = dlg._last_tb_data
            assert "% of total" in headers
            pct_col = headers.index("% of total")
            beh_col = headers.index("Behavior")
            subj_col = headers.index("Subject")
            walk_row = next(r for r in rows if r[subj_col] == "DogA" and r[beh_col] == "Walk")
            assert walk_row[pct_col] == "20.0"

            # Exclude OutOfSight (20 s) -> denominator becomes 80 s -> Walk = 20 / 80 = 25.0%
            dlg.set_excluded_behaviors(["OutOfSight"])
            _, rows_excl = dlg._last_tb_data
            walk_row_excl = next(r for r in rows_excl if r[subj_col] == "DogA" and r[beh_col] == "Walk")
            assert walk_row_excl[pct_col] == "25.0"

            # Copy Table puts TSV on clipboard
            dlg.btn_tb_copy.click()
            assert "Walk" in QApplication.clipboard().text()

            # 4) Tab 3 (Reliability): Cohen's kappa + Needleman-Wunsch + per-behavior breakdown + Copy methods text
            for i in range(dlg.lw_observations.count()):
                it = dlg.lw_observations.item(i)
                it.setCheckState(
                    Qt.CheckState.Checked
                    if it.data(Qt.ItemDataRole.UserRole) in {"coder_A", "coder_B"}
                    else Qt.CheckState.Unchecked
                )
            dlg.cb_irr_obs_a.setCurrentIndex(dlg.cb_irr_obs_a.findData("coder_A"))
            dlg.cb_irr_obs_b.setCurrentIndex(dlg.cb_irr_obs_b.findData("coder_B"))
            dlg.sb_irr_interval.setValue(1.0)
            rep = dlg.refresh_reliability_tab()
            assert 0.5 < rep["kappa"] <= 1.0
            assert 50.0 < rep["nw_identity"] <= 100.0
            assert "Time-unit alignment" in dlg.lb_irr_semantics.text()
            assert dlg.tw_irr_breakdown.rowCount() >= 2
            per_beh = {b["behavior"]: b for b in rep["per_behavior"]}
            assert "Walk" in per_beh and "Rest" in per_beh
            assert per_beh["Rest"]["kappa"] == 1.0

            methods_txt = dlg.copy_methods_text()
            assert "BORIS-next" in methods_txt
            assert "Cohen's κ" in methods_txt
            assert "Needleman-Wunsch" in methods_txt
            assert QApplication.clipboard().text() == methods_txt

            # 5) Tab 4 (Export): Tidy long-format with NAMED modifier columns + independent variables + CSV/XLSX round-trip
            exp_headers, exp_rows = results_sheet.build_tidy_long_export(
                win.pj, ["obs_01_ctrl"], include_indep_vars=True, include_frame_index=True
            )
            assert "Owner" in exp_headers and "Toy" in exp_headers
            assert "Modifier #1" not in exp_headers
            assert "Frame index" in exp_headers
            assert "Group" in exp_headers and "Session" in exp_headers
            assert "Duration (s)" in exp_headers

            play_start = next(
                r for r in exp_rows if r[exp_headers.index("Behavior")] == "Play" and r[exp_headers.index("Behavior type")] == cfg.START
            )
            assert play_start[exp_headers.index("Owner")] == "Alice"
            assert play_start[exp_headers.index("Toy")] == "Ball"
            assert play_start[exp_headers.index("Duration (s)")] == "10.000"
            assert play_start[exp_headers.index("Frame index")] == "1625"
            assert play_start[exp_headers.index("Group")] == "Control"
            assert play_start[exp_headers.index("Session")] == "1"

            # Verify CSV and XLSX write round-trip via export_observation.dataset_write
            for ext in (cfg.CSV_EXT, cfg.XLSX_EXT):
                out_file = tmp_path / f"tidy.{ext}"
                ds = tablib.Dataset(title="Events")
                ds.headers = list(exp_headers)
                for row in exp_rows:
                    ds.append(list(row))
                ok, err = export_observation.dataset_write(ds, str(out_file), ext)
                assert ok, err
                assert out_file.is_file() and out_file.stat().st_size > 0
        finally:
            dlg.deleteLater()

        # Verify legacy time_budget_widget.time_budget delegates cleanly to ResultsSheetDialog
        opened = Mock(return_value=None)
        monkeypatch.setattr(results_sheet, "open_results_sheet", opened)
        time_budget_widget.time_budget(win, mode="by_category", mode2="current")
        opened.assert_called_once_with(win, initial_tab="time_budget", by_category=True, current_only=True)
    finally:
        _teardown(qapp, win)


# =============================================================================
# PART 4 — Regression Tests for Wave 3 Repair Findings (F1–F10)
# =============================================================================


def test_f1_undo_redo_preserves_renamed_subject_and_behavior(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        win.observationId = "obs_02_treat_unpaired"
        win.playerType = cfg.MEDIA
        win.currentSubject = "DogA"
        win.load_tw_events("obs_02_treat_unpaired")

        # Insert Bark at 20 s for DogA via capture_deltas before renaming subject
        store = win.get_event_store("obs_02_treat_unpaired")
        with event_undo.capture_deltas(win, store, "Insert Bark"):
            store.insert([dec("20.000"), "DogA", "Bark", "", "", 500], keep_sorted=True)
        assert [ev[cfg.EVENT_SUBJECT_FIELD_IDX] for ev in win.event_store.events] == ["DogA", "DogA", "DogA"]

        # Rename DogA -> Rex and Bark -> Yip through edit_project(EDIT)
        orig_cls = project.projectDialog

        class _RenameEditor(orig_cls):
            def exec(self):
                bark_row = self._find_behavior_row("Bark")
                self.twBehaviors.selectRow(bark_row)
                self._load_behavior_detail(bark_row)
                self.ed_behav_code.setText("Yip")
                self._on_detail_edited()
                self.twSubjects.item(0, 1).setText("Rex")
                self.pbOK_clicked()
                return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(project, "projectDialog", _RenameEditor)
        win.edit_project(cfg.EDIT)

        assert [ev[cfg.EVENT_SUBJECT_FIELD_IDX] for ev in win.event_store.events] == ["Rex", "Rex", "Rex"]
        assert [ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] for ev in win.event_store.events] == ["Walk", "Yip", "Yip"]

        # Undo and Redo must NEVER restore DogA or Bark
        win.undo_stack.undo()
        assert [ev[cfg.EVENT_SUBJECT_FIELD_IDX] for ev in win.event_store.events] == ["Rex", "Rex"]
        assert [ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] for ev in win.event_store.events] == ["Walk", "Yip"]

        win.undo_stack.redo()
        assert [ev[cfg.EVENT_SUBJECT_FIELD_IDX] for ev in win.event_store.events] == ["Rex", "Rex", "Rex"]
        assert [ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] for ev in win.event_store.events] == ["Walk", "Yip", "Yip"]
    finally:
        _teardown(qapp, win)


def test_f2_project_editor_preserves_unknown_extension_fields(qapp, tmp_path: Path):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"mp4")
    pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))
    pj[cfg.ETHOGRAM]["0"]["extension"] = "value"
    pj[cfg.ETHOGRAM]["2"][cfg.MODIFIERS]["0"]["custom_mod_meta"] = 42
    pj[cfg.SUBJECTS]["0"]["subject_ext"] = {"tag": "alpha"}
    pj[cfg.INDEPENDENT_VARIABLES]["0"]["var_ext"] = "keep_me"

    dlg = project.projectDialog(pj, dict(cfg.INIT_PARAM), mode=cfg.EDIT)
    try:
        # Accept unchanged editor -> every unknown field survives
        dlg.pbOK_clicked()
        assert dlg.result() == int(QDialog.DialogCode.Accepted)
        walk = next(b for b in dlg.pj[cfg.ETHOGRAM].values() if b["code"] == "Walk")
        play = next(b for b in dlg.pj[cfg.ETHOGRAM].values() if b["code"] == "Play")
        dog_a = next(s for s in dlg.pj[cfg.SUBJECTS].values() if s[cfg.SUBJECT_NAME] == "DogA")
        grp_var = next(v for v in dlg.pj[cfg.INDEPENDENT_VARIABLES].values() if v["label"] == "Group")
        assert walk["extension"] == "value"
        assert play[cfg.MODIFIERS]["0"]["custom_mod_meta"] == 42
        assert dog_a["subject_ext"] == {"tag": "alpha"}
        assert grp_var["var_ext"] == "keep_me"
    finally:
        dlg.deleteLater()


def test_f3_import_then_export_preserves_behavioral_categories_conf_dict(qapp, tmp_path: Path, monkeypatch):
    src_pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    src_pj[cfg.BEHAVIORAL_CATEGORIES] = ["Locomotion", "Play"]
    src_pj[cfg.BEHAVIORAL_CATEGORIES_CONF] = {
        "0": {"name": "Locomotion", "color": "#3b82f6"},
        "1": {"name": "Play", "color": "#f59e0b"},
    }
    src_pj[cfg.ETHOGRAM] = {
        "0": {
            cfg.TYPE: cfg.STATE_EVENT,
            "key": "w",
            "code": "Walk",
            "description": "",
            cfg.COLOR: "#3b82f6",
            "category": "Locomotion",
            cfg.MODIFIERS: {},
            "excluded": "",
            "coding map": "",
        },
        "1": {
            cfg.TYPE: cfg.STATE_EVENT,
            "key": "p",
            "code": "Play",
            "description": "",
            cfg.COLOR: "#f59e0b",
            "category": "Play",
            cfg.MODIFIERS: {
                "0": {"name": "Owner", "type": cfg.SINGLE_SELECTION, "values": ["Alice", "Bob"]},
            },
            "excluded": "",
            "coding map": "",
        },
    }

    dlg = project.projectDialog(copy.deepcopy(cfg.EMPTY_PROJECT), dict(cfg.INIT_PARAM), mode=cfg.EDIT)
    try:
        monkeypatch.setattr(project_import_export, "select_behaviors", lambda **_kw: ["Walk", "Play"])
        project_import_export.import_ethogram_from_dict(dlg, src_pj)
        assert isinstance(dlg.pj[cfg.BEHAVIORAL_CATEGORIES_CONF], dict)
        assert dlg.pj[cfg.BEHAVIORAL_CATEGORIES_CONF] == src_pj[cfg.BEHAVIORAL_CATEGORIES_CONF]

        out_boris = tmp_path / "exported_etho.boris"
        monkeypatch.setattr(
            QFileDialog,
            "getSaveFileName",
            lambda *_a, **_kw: (str(out_boris), "BORIS project file (*.boris)"),
        )
        project_import_export.export_ethogram(dlg)
        assert out_boris.is_file()
        exported = json.loads(out_boris.read_text(encoding="utf-8"))
        assert isinstance(exported[cfg.BEHAVIORAL_CATEGORIES_CONF], dict)
        assert exported[cfg.BEHAVIORAL_CATEGORIES_CONF] == src_pj[cfg.BEHAVIORAL_CATEGORIES_CONF]
    finally:
        dlg.deleteLater()


def test_f4_f5_blind_mode_masking_and_reliability_selection_gate(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        missing_named = tmp_path / "obs_02_treat_unpaired.mp4"
        pj = _multi_obs_project(str(media), str(missing_named))
        pj[cfg.OBSERVATIONS]["obs_02_treat_unpaired"][cfg.FILE][cfg.PLAYER1] = [str(missing_named)]
        pj[cfg.OBSERVATIONS]["5"] = {
            cfg.TYPE: cfg.LIVE,
            "date": "2026-12-15T10:00:00",
            cfg.DESCRIPTION: "numeric id",
            cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: [[dec("5.000"), "DogA", "Walk", "", ""]],
            cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
            cfg.INDEPENDENT_VARIABLES: {"Group": "Treatment", "Session": "2"},
        }
        win.load_project(str(tmp_path / "study.boris"), False, pj)
        win.studio_stage.set_blind_mode(True, seed=1)

        aliases = {oid: win.studio_stage.blind_label_for(oid) for oid in pj[cfg.OBSERVATIONS]}
        assert all(lbl.startswith("Blind #") for lbl in aliases.values())

        dlg = results_sheet.ResultsSheetDialog(win, initial_tab="check")
        try:
            assert not dlg.cb_indep_var_key.isEnabled()
            assert not dlg.cb_indep_var_val.isEnabled()
            dlg._bulk_check_obs("all")

            # Left selector masks every observation ID
            for i in range(dlg.lw_observations.count()):
                it = dlg.lw_observations.item(i)
                oid = it.data(Qt.ItemDataRole.UserRole)
                assert aliases[oid] in it.text()
                if len(oid) > 1:
                    assert oid not in it.text()

            # Check tab table & Copy Table mask observation IDs AND missing-media filenames without corrupting timestamps
            dlg.btn_check_copy.click()
            check_tsv = QApplication.clipboard().text()
            for oid in aliases:
                if len(oid) > 1:
                    assert oid not in check_tsv
            assert "obs_02_treat_unpaired.mp4" not in check_tsv
            assert "masked in Blind Mode" in check_tsv
            assert "5.000" in check_tsv and f"{aliases['5']}.000" not in check_tsv
            assert aliases["obs_02_treat_unpaired"] in check_tsv

            # Time budget ungrouped rows & Copy Table mask observation IDs
            dlg.cb_tb_group.setChecked(False)
            dlg.btn_tb_copy.click()
            tb_tsv = QApplication.clipboard().text()
            for oid in aliases:
                if len(oid) > 1:
                    assert oid not in tb_tsv
            assert aliases["obs_01_ctrl"] in tb_tsv

            # Reliability dropdowns & Copy methods text mask observation IDs
            dlg.cb_irr_obs_a.setCurrentIndex(dlg.cb_irr_obs_a.findData("coder_A"))
            dlg.cb_irr_obs_b.setCurrentIndex(dlg.cb_irr_obs_b.findData("coder_B"))
            assert dlg.cb_irr_obs_a.currentText() == aliases["coder_A"]
            assert dlg.cb_irr_obs_b.currentText() == aliases["coder_B"]
            dlg.refresh_reliability_tab()
            methods_txt = dlg.copy_methods_text()
            assert "coder_A" not in methods_txt and "coder_B" not in methods_txt
            assert aliases["coder_A"] in methods_txt and aliases["coder_B"] in methods_txt

            # Export preview table & Copy Table mask observation IDs, descriptions, media paths, AND independent variables
            # in BOTH default BORIS standard Aggregated mode and optional experimental Tidy long mode
            for fmt in (results_sheet.EXPORT_FMT_AGGREGATED, results_sheet.EXPORT_FMT_TIDY_LONG):
                dlg.cb_exp_format.setCurrentIndex(dlg.cb_exp_format.findData(fmt))
                dlg.btn_exp_copy.click()
                exp_tsv = QApplication.clipboard().text()
                for oid in aliases:
                    if len(oid) > 1:
                        assert oid not in exp_tsv
                assert "Treatment" not in exp_tsv and "Control" not in exp_tsv
                assert "Masked" in exp_tsv
                assert aliases["obs_01_ctrl"] in exp_tsv
                assert dlg.tw_export_preview.item(0, 0).text() in set(aliases.values())
            dlg.cb_exp_format.setCurrentIndex(dlg.cb_exp_format.findData(results_sheet.EXPORT_FMT_AGGREGATED))

            # F5: Clicking None leaves 0 checked -> Reliability selectors empty & disabled, Compute disabled
            dlg._bulk_check_obs("none")
            assert dlg.checked_observation_ids() == []
            assert dlg.cb_irr_obs_a.count() == 0
            assert dlg.cb_irr_obs_b.count() == 0
            assert not dlg.cb_irr_obs_a.isEnabled()
            assert not dlg.cb_irr_obs_b.isEnabled()
            assert not dlg.btn_irr_compute.isEnabled()
            assert "Select at least 2 observations" in dlg.lb_irr_headline.text()

            # Checking only 1 observation still keeps Reliability selectors empty & disabled
            dlg.lw_observations.item(0).setCheckState(Qt.CheckState.Checked)
            assert len(dlg.checked_observation_ids()) == 1
            assert dlg.cb_irr_obs_a.count() == 0
            assert not dlg.btn_irr_compute.isEnabled()

            # Checking a 2nd observation populates Reliability selectors ONLY with the 2 checked obs
            dlg.lw_observations.item(1).setCheckState(Qt.CheckState.Checked)
            assert dlg.cb_irr_obs_a.count() == 2
            assert dlg.cb_irr_obs_b.count() == 2
            assert dlg.btn_irr_compute.isEnabled()
            assert {dlg.cb_irr_obs_a.itemData(i) for i in range(dlg.cb_irr_obs_a.count())} == set(dlg.checked_observation_ids())
        finally:
            dlg.deleteLater()
    finally:
        _teardown(qapp, win)


def test_f6_f7_fix_unpaired_active_obs_undo_and_media_boundary(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))
        # Add F7 edge cases: closed 100 s MEDIA obs with unpaired Walk at 100 s and at 101 s, Decimal/str lengths, plus LIVE obs
        pj[cfg.OBSERVATIONS]["obs_at_end"] = copy.deepcopy(pj[cfg.OBSERVATIONS]["obs_02_treat_unpaired"])
        pj[cfg.OBSERVATIONS]["obs_at_end"][cfg.EVENTS] = [[dec("100.000"), "DogA", "Walk", "", "at end", 2500]]
        pj[cfg.OBSERVATIONS]["obs_past_end"] = copy.deepcopy(pj[cfg.OBSERVATIONS]["obs_02_treat_unpaired"])
        pj[cfg.OBSERVATIONS]["obs_past_end"][cfg.EVENTS] = [[dec("101.000"), "DogA", "Walk", "", "past end", 2525]]
        for bad_len in (dec("100.0"), "100.0"):
            obs_alt = copy.deepcopy(pj[cfg.OBSERVATIONS]["obs_at_end"])
            obs_alt[cfg.MEDIA_INFO][cfg.LENGTH][str(media)] = bad_len
            obs_alt[cfg.TIME_OFFSET] = dec("5.000")
            assert results_sheet._obs_media_end_time(obs_alt) == dec("105.000")
        pj[cfg.OBSERVATIONS]["obs_live_unpaired"] = {
            cfg.TYPE: cfg.LIVE,
            "date": "2026-12-15T10:00:00",
            cfg.DESCRIPTION: "live",
            cfg.TIME_OFFSET: dec("0.000"),
            cfg.EVENTS: [[dec("15.000"), "DogA", "Walk", "", "open"]],
            cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
            cfg.INDEPENDENT_VARIABLES: {},
        }
        win.load_project(str(tmp_path / "study.boris"), False, pj)

        # F6: Active observation fix uses EventStore + capture_deltas (undoable!)
        win.observationId = "obs_02_treat_unpaired"
        win.playerType = cfg.MEDIA
        win.load_tw_events("obs_02_treat_unpaired")
        before_len = len(win.event_store.events)

        dlg = results_sheet.ResultsSheetDialog(win, initial_tab="check")
        try:
            assert dlg.checked_observation_ids() == ["obs_02_treat_unpaired"]
            added = dlg.fix_unpaired_selected()
            assert added == 1
            assert len(win.event_store.events) == before_len + 1
            assert win.event_store.events[-1][cfg.EVENT_TIME_FIELD_IDX] <= dec("100.000")
            assert win.undo_stack.canUndo()
            win.undo_stack.undo()
            assert len(win.event_store.events) == before_len
            win.undo_stack.redo()
            assert len(win.event_store.events) == before_len + 1

            # F7: MEDIA obs with unpaired start at 100 s or 101 s on 100 s media must NOT write stops past 100 s
            for i in range(dlg.lw_observations.count()):
                it = dlg.lw_observations.item(i)
                it.setCheckState(
                    Qt.CheckState.Checked
                    if it.data(Qt.ItemDataRole.UserRole) in {"obs_at_end", "obs_past_end"}
                    else Qt.CheckState.Unchecked
                )
            added_boundary = dlg.fix_unpaired_selected()
            assert added_boundary == 0
            assert dlg._last_fix_unpaired_skipped == 2
            assert len(win.pj[cfg.OBSERVATIONS]["obs_at_end"][cfg.EVENTS]) == 1
            assert len(win.pj[cfg.OBSERVATIONS]["obs_past_end"][cfg.EVENTS]) == 1
            assert "skipped 2" in dlg.lb_check_summary.text()

            # LIVE obs still closes at last_t + 0.001
            for i in range(dlg.lw_observations.count()):
                it = dlg.lw_observations.item(i)
                it.setCheckState(
                    Qt.CheckState.Checked
                    if it.data(Qt.ItemDataRole.UserRole) == "obs_live_unpaired"
                    else Qt.CheckState.Unchecked
                )
            added_live = dlg.fix_unpaired_selected()
            assert added_live == 1
            live_evs = win.pj[cfg.OBSERVATIONS]["obs_live_unpaired"][cfg.EVENTS]
            assert len(live_evs) == 2
            assert live_evs[1][cfg.EVENT_TIME_FIELD_IDX] == dec("15.001")
        finally:
            dlg.deleteLater()
    finally:
        _teardown(qapp, win)


def test_f8_time_budget_merges_overlapping_excluded_intervals(tmp_path: Path):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"mp4")
    pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))
    # Add Rest from 45 to 55 s inside OutOfSight (40 to 60 s) for DogA on 100 s obs_01_ctrl
    pj[cfg.OBSERVATIONS]["obs_01_ctrl"][cfg.EVENTS].extend(
        [
            [dec("45.000"), "DogA", "Rest", "", "overlap start", 1125],
            [dec("55.000"), "DogA", "Rest", "", "overlap end", 1375],
        ]
    )
    pj[cfg.OBSERVATIONS]["obs_01_ctrl"][cfg.EVENTS].sort(key=lambda e: e[0])

    headers, rows, total_s = results_sheet.compute_time_budget_table(
        pj,
        ["obs_01_ctrl"],
        group_observations=True,
        excluded_behaviors=["OutOfSight", "Rest"],
    )
    assert total_s == 100.0
    pct_col = headers.index("% of total")
    beh_col = headers.index("Behavior")
    subj_col = headers.index("Subject")
    walk_row = next(r for r in rows if r[subj_col] == "DogA" and r[beh_col] == "Walk")
    # Union([40, 60], [45, 55]) = 20 s -> Walk = 20 / (100 - 20) = 25.0% (NOT 28.6%)
    assert walk_row[pct_col] == "25.0"


def test_f9_reliability_undefined_binary_kappa_at_zero_variance(qapp, tmp_path: Path, monkeypatch):
    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))
        # Identical Walk 10..30 s for 1 subject -> all 21 bins positive -> p_e = 1 -> binary kappa undefined
        pj[cfg.SUBJECTS] = {"0": {cfg.SUBJECT_KEY: "1", cfg.SUBJECT_NAME: "DogA", cfg.DESCRIPTION: ""}}
        pj[cfg.OBSERVATIONS]["coder_A"][cfg.EVENTS] = [
            [dec("10.000"), "DogA", "Walk", "", "", 250],
            [dec("30.000"), "DogA", "Walk", "", "", 750],
        ]
        pj[cfg.OBSERVATIONS]["coder_B"][cfg.EVENTS] = [
            [dec("10.000"), "DogA", "Walk", "", "", 250],
            [dec("30.000"), "DogA", "Walk", "", "", 750],
        ]
        win.load_project(str(tmp_path / "study.boris"), False, pj)

        rep = results_sheet.compute_reliability_report(
            pj, "coder_A", "coder_B", interval=dec("1.0"), selected_subjects=["DogA"]
        )
        walk_entry = next(b for b in rep["per_behavior"] if b["behavior"] == "Walk")
        assert walk_entry["agreement_pct"] == 100.0
        assert walk_entry["kappa"] is None

        dlg = results_sheet.ResultsSheetDialog(win, initial_tab="reliability")
        try:
            for i in range(dlg.lw_observations.count()):
                it = dlg.lw_observations.item(i)
                it.setCheckState(
                    Qt.CheckState.Checked
                    if it.data(Qt.ItemDataRole.UserRole) in {"coder_A", "coder_B"}
                    else Qt.CheckState.Unchecked
                )
            dlg.cb_irr_obs_a.setCurrentIndex(dlg.cb_irr_obs_a.findData("coder_A"))
            dlg.cb_irr_obs_b.setCurrentIndex(dlg.cb_irr_obs_b.findData("coder_B"))
            dlg.sb_irr_interval.setValue(1.0)
            dlg.refresh_reliability_tab()
            assert dlg.tw_irr_breakdown.item(0, 3).text() == "100.0%"
            assert dlg.tw_irr_breakdown.item(0, 4).text() == "NA"
            tsv = dlg._copy_irr_table()
            assert "100.0%\tNA" in tsv
        finally:
            dlg.deleteLater()
    finally:
        _teardown(qapp, win)


def test_f10_tidy_export_disambiguates_colliding_headers(tmp_path: Path):
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"mp4")
    pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))
    # Rename Play modifiers to collide with independent var "Group" and fixed column "Subject"
    pj[cfg.ETHOGRAM]["2"][cfg.MODIFIERS] = {
        "0": {"name": "Group", "type": cfg.SINGLE_SELECTION, "values": ["Alice", "Bob"], "ask at stop": False},
        "1": {"name": "Subject", "type": cfg.SINGLE_SELECTION, "values": ["Ball", "Rope"], "ask at stop": True},
    }
    # Add an independent variable colliding with fixed column "Comment"
    pj[cfg.INDEPENDENT_VARIABLES]["2"] = {
        "label": "Comment",
        "description": "Extra note",
        "type": cfg.TEXT,
        "default value": "meta",
        "possible values": "",
    }

    headers, rows = results_sheet.build_tidy_long_export(pj, ["obs_01_ctrl"], include_indep_vars=True, include_frame_index=True)
    assert len(headers) == len(set(headers))
    assert "Subject" in headers and "Modifier: Subject" in headers
    assert "Group" in headers and "Modifier: Group" in headers
    assert "Comment" in headers and "Var: Comment" in headers

    ds = tablib.Dataset()
    ds.headers = headers
    for r in rows:
        ds.append(r)
    play_dict = next(d for d in ds.dict if d["Behavior"] == "Play" and d["Behavior type"] == cfg.START)
    assert play_dict["Subject"] == "DogA"
    assert play_dict["Modifier: Subject"] == "Ball"
    assert play_dict["Group"] == "Control"
    assert play_dict["Modifier: Group"] == "Alice"
    assert play_dict["Comment"] == "fetch"
    assert play_dict["Var: Comment"] == "meta"


def test_results_export_defaults_to_boris_aggregated_and_experimental_tidy_opt_in(qapp, tmp_path: Path, monkeypatch):
    import openpyxl

    from boris import export_events

    win = _make_window(qapp, tmp_path, monkeypatch)
    try:
        media = tmp_path / "clip.mp4"
        media.write_bytes(b"mp4")
        pj = _multi_obs_project(str(media), str(tmp_path / "missing.mp4"))
        win.load_project(str(tmp_path / "study.boris"), False, pj)

        dlg = results_sheet.ResultsSheetDialog(win, initial_tab="export")
        try:
            # Default export format is BORIS standard Aggregated events; tidy-only toggles are hidden
            assert dlg.export_format() == results_sheet.EXPORT_FMT_AGGREGATED
            assert "BORIS standard" in dlg.cb_exp_format.currentText()
            assert not dlg.cb_exp_indep.isVisibleTo(dlg)
            assert not dlg.cb_exp_frame.isVisibleTo(dlg)
            assert "Standard BORIS Aggregated events" in dlg.lb_exp_note.text()
            # Fixture includes obs_02_treat_unpaired -> cleanly skipped with Check-tab hint
            assert "unpaired" in dlg.lb_exp_note.text().lower()
            assert "Check" in dlg.lb_exp_note.text()

            # Headers match classic BORIS export_events._aggregated_fields_type exactly
            headers, rows = dlg._last_export_data
            expected_headers = list(export_events._aggregated_fields_type(win.pj, 2).keys())
            assert headers == expected_headers
            assert "Start (s)" in headers and "Stop (s)" in headers and "Duration (s)" in headers
            assert "Modifier #1" in headers and "Modifier #2" in headers
            assert "Owner" not in headers and "Toy" not in headers
            play_row = next(r for r in rows if r[headers.index("Behavior")] == "Play")
            assert play_row[headers.index("Behavior type")] == cfg.STATE
            assert play_row[headers.index("Modifier #1")] == "Alice"
            assert play_row[headers.index("Modifier #2")] == "Ball"
            assert play_row[headers.index("Duration (s)")] == "10.000"

            # Verify exact 24-column schema when an observation has zero modifiers & no independent variables
            pj_nomod = copy.deepcopy(win.pj)
            pj_nomod[cfg.INDEPENDENT_VARIABLES] = {}
            pj_nomod[cfg.OBSERVATIONS]["obs_01_ctrl"][cfg.INDEPENDENT_VARIABLES] = {}
            pj_nomod[cfg.OBSERVATIONS]["obs_01_ctrl"][cfg.EVENTS] = [
                [dec("10.000"), "", "Walk", "", "", 250],
                [dec("30.000"), "", "Walk", "", "", 750],
                [dec("35.000"), "", "Bark", "", "", 875],
            ]
            h24, r24, skipped24 = results_sheet.build_boris_aggregated_export(pj_nomod, ["obs_01_ctrl"])
            assert skipped24 == []
            assert h24 == list(export_events._aggregated_fields_type(pj_nomod, 0).keys())
            assert len(h24) == 24
            assert r24[0][h24.index("Subject")] == cfg.NO_FOCAL_SUBJECT
            assert r24[0][h24.index("Behavior type")] == cfg.STATE
            assert r24[0][h24.index("Duration (s)")] == "20.000"
            assert r24[0][h24.index("Image index start")] == 250
            assert r24[1][h24.index("Behavior type")] == cfg.POINT
            assert r24[1][h24.index("Duration (s)")] == cfg.NA

            # Saving XLSX in default mode produces sheet "Aggregated events" with classic headers
            out_agg = tmp_path / "agg_out.xlsx"
            monkeypatch.setattr(
                results_sheet.QFileDialog,
                "getSaveFileName",
                lambda *a, **kw: (str(out_agg), "Microsoft Excel (*.xlsx)"),
            )
            assert dlg._export_events_clicked() is True
            wb = openpyxl.load_workbook(out_agg)
            assert wb.sheetnames == ["Aggregated events"]
            ws = wb["Aggregated events"]
            assert [ws.cell(1, c).value for c in range(1, ws.max_column + 1)] == expected_headers

            # Selecting ONLY an unpaired observation warns instead of writing an empty BORIS file
            for i in range(dlg.lw_observations.count()):
                it = dlg.lw_observations.item(i)
                it.setCheckState(
                    Qt.CheckState.Checked
                    if it.data(Qt.ItemDataRole.UserRole) == "obs_02_treat_unpaired"
                    else Qt.CheckState.Unchecked
                )
            warned = Mock()
            monkeypatch.setattr(results_sheet.QMessageBox, "warning", warned)
            assert dlg._export_events_clicked() is False
            warned.assert_called_once()

            # Switching to opt-in experimental Tidy long format shows experimental notice & toggles
            dlg._bulk_check_obs("coded")
            tidy_idx = dlg.cb_exp_format.findData(results_sheet.EXPORT_FMT_TIDY_LONG)
            assert "experimental" in dlg.cb_exp_format.itemText(tidy_idx).lower()
            dlg.cb_exp_format.setCurrentIndex(tidy_idx)
            assert dlg.export_format() == results_sheet.EXPORT_FMT_TIDY_LONG
            assert dlg.cb_exp_indep.isVisibleTo(dlg)
            assert dlg.cb_exp_frame.isVisibleTo(dlg)
            assert "experimental" in dlg.lb_exp_note.text().lower()
            tidy_headers, _ = dlg._last_export_data
            assert "Owner" in tidy_headers and "Toy" in tidy_headers and "Frame index" in tidy_headers
        finally:
            dlg.deleteLater()
    finally:
        _teardown(qapp, win)
