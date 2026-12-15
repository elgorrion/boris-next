# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Headless Qt tests for UI Wave 3 (Steps 6, 7, 8): keymaps/chrome, Master-Detail project editor, and 4-tab Results sheet."""

from __future__ import annotations

import copy
from decimal import Decimal as dec
from pathlib import Path
from unittest.mock import Mock

import tablib
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent, QKeySequence
from PySide6.QtWidgets import QApplication, QDialog, QToolButton

from boris import config as cfg
from boris import (
    config_file,
    core,
    export_observation,
    project,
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
            "Variables & Categories",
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
