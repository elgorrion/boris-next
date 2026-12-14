"""
BORIS
Behavioral Observation Research Interactive Software
Copyright 2012-2026 Olivier Friard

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

import copy
import logging
import pathlib as pl

from PySide6.QtGui import QFont, QTextCursor, QTextOption
from PySide6.QtWidgets import QFileDialog, QMessageBox

from . import (
    async_workers,
    dialog,
    observation_operations,
    project_functions,
    select_observations,
    select_subj_behav,
    time_budget_functions,
)
from . import config as cfg


def _show_and_save_synthetic_report(self, data_report, title: str, save_title: str) -> None:
    results = dialog.Results_dialog()
    results.dataset = True
    results.setWindowTitle(title)
    results.ptText.setFont(QFont("Courier", 12))
    results.ptText.setWordWrapMode(QTextOption.WrapMode.NoWrap)
    results.ptText.setReadOnly(True)
    results.ptText.appendPlainText(data_report.export("cli", tablefmt="grid"))
    results.ptText.moveCursor(QTextCursor.MoveOperation.Start)
    results.resize(960, 640)

    if results.exec_() != cfg.SAVE_DATASET:
        return

    file_formats = [cfg.TSV, cfg.CSV, cfg.ODS, cfg.XLSX, cfg.XLS, cfg.HTML, cfg.TEXT_FILE]
    file_name, filter_ = QFileDialog().getSaveFileName(self, save_title, "", ";;".join(file_formats))
    if not file_name:
        return

    output_format = cfg.FILE_NAME_SUFFIX[filter_]
    if pl.Path(file_name).suffix != "." + output_format:
        file_name = str(pl.Path(file_name)) + ("" if filter_ == cfg.TEXT_FILE else "." + output_format)
        if (
            pl.Path(file_name).is_file()
            and dialog.MessageDialog(cfg.programName, f"The file {file_name} already exists.", [cfg.CANCEL, cfg.OVERWRITE]) == cfg.CANCEL
        ):
            return
    try:
        with open(file_name, "wb") as f:
            if filter_ in (cfg.TSV, cfg.CSV, cfg.HTML, cfg.TEXT_FILE):
                f.write(str.encode(data_report.export(output_format)))
            elif filter_ in (cfg.ODS, cfg.XLSX, cfg.XLS):
                f.write(data_report.export(output_format))
    except OSError as e:
        QMessageBox.critical(None, cfg.programName, f"Error during file saving: {e}", QMessageBox.StandardButton.Ok)


def synthetic_time_budget(self) -> None:
    """
    Synthetic time budget
    """

    logging.debug("synthetic time budget function")

    _, selected_observations = select_observations.select_observations2(
        self, mode=cfg.MULTIPLE, windows_title="Select observations for synthetic time budget"
    )

    if not selected_observations:
        return

    # check if coded behaviors are defined in ethogram
    if project_functions.check_coded_behaviors_in_obs_list(self.pj, selected_observations):
        return

    # check if state events are paired
    not_ok, selected_observations = project_functions.check_state_events(self.pj, selected_observations)
    if not_ok or not selected_observations:
        return

    max_media_duration_all_obs, _ = observation_operations.media_duration(self.pj[cfg.OBSERVATIONS], selected_observations)

    start_coding, end_coding, _ = observation_operations.coding_time(self.pj[cfg.OBSERVATIONS], selected_observations)

    start_interval, end_interval = observation_operations.time_intervals_range(self.pj[cfg.OBSERVATIONS], selected_observations)

    synth_tb_param = select_subj_behav.choose_obs_subj_behav_category(
        self,
        selected_observations,
        start_coding=start_coding,
        end_coding=end_coding,
        # start_interval=start_interval,
        # end_interval=end_interval,
        start_interval=None,
        end_interval=None,
        maxTime=max_media_duration_all_obs,
        show_exclude_non_coded_behaviors=False,
        by_category=False,
        n_observations=len(selected_observations),
        show_exclude_non_coded_modifiers=True,
    )

    if synth_tb_param == {}:
        return

    if not synth_tb_param[cfg.SELECTED_SUBJECTS] or not synth_tb_param[cfg.SELECTED_BEHAVIORS]:
        QMessageBox.warning(None, cfg.programName, "Select subject(s) and behavior(s) to analyze")
        return

    # ask for excluding behaviors durations from total time
    if not start_coding.is_nan():
        cancel_pressed, synth_tb_param[cfg.EXCLUDED_BEHAVIORS] = self.filter_behaviors(
            title="Select behaviors to exclude from the total time",
            text="The duration of the selected behaviors will be subtracted from the total time",
            table="",
            behavior_type=cfg.STATE_EVENT_TYPES,
        )
        if cancel_pressed:
            return
    else:
        synth_tb_param[cfg.EXCLUDED_BEHAVIORS] = []

    pj_snap = async_workers.snapshot_project(self.pj, selected_observations)
    obs_snap = list(selected_observations)
    params_snap = copy.deepcopy(synth_tb_param)
    task_id = self.start_async_task("Computing synthetic time budget...") if hasattr(self, "start_async_task") else None

    def _on_finished(payload) -> None:
        if hasattr(self, "finish_async_task"):
            self.finish_async_task("", task_id=task_id)
        ok, msg, data_report = payload
        if not ok:
            results = dialog.Results_dialog()
            results.setWindowTitle("Synthetic time budget")
            results.ptText.clear()
            results.ptText.setReadOnly(True)
            results.ptText.appendHtml(msg.replace("\n", "<br>"))
            results.show()
            return
        _show_and_save_synthetic_report(self, data_report, "Synthetic time budget", "Synthetic time budget")

    def _on_error(err: str) -> None:
        if hasattr(self, "finish_async_task"):
            self.finish_async_task("", task_id=task_id)
        QMessageBox.critical(self, cfg.programName, f"Error during synthetic time budget: {err}")

    async_workers.run_in_thread_pool(
        time_budget_functions.synthetic_time_budget,
        pj_snap,
        obs_snap,
        params_snap,
        on_finished=_on_finished,
        on_error=_on_error,
    )


def synthetic_binned_time_budget(self) -> None:
    """
    Synthetic time budget with time bin
    """

    _, selected_observations = select_observations.select_observations2(
        self, mode=cfg.MULTIPLE, windows_title="Select observations for synthetic binned time budget"
    )

    if not selected_observations:
        return

    # check if coded behaviors are defined in ethogram
    if project_functions.check_coded_behaviors_in_obs_list(self.pj, selected_observations):
        return

    # check if state events are paired
    not_ok, selected_observations = project_functions.check_state_events(self.pj, selected_observations)
    if not_ok or not selected_observations:
        return

    max_media_duration_all_obs, total_media_duration_all_obs = observation_operations.media_duration(
        self.pj[cfg.OBSERVATIONS], selected_observations
    )

    start_coding, end_coding, _ = observation_operations.coding_time(self.pj[cfg.OBSERVATIONS], selected_observations)

    start_interval, end_interval = observation_operations.time_intervals_range(self.pj[cfg.OBSERVATIONS], selected_observations)

    # exit with message if events do not have timestamp
    if start_coding.is_nan():
        QMessageBox.critical(
            None,
            cfg.programName,
            ("This function is not available for observations with events that do not have timestamp"),
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
            QMessageBox.StandardButton.NoButton,
        )
        return

    synth_tb_param = select_subj_behav.choose_obs_subj_behav_category(
        self,
        selected_observations,
        start_coding=start_coding,
        end_coding=end_coding,
        # start_interval=start_interval,
        # end_interval=end_interval,
        start_interval=None,
        end_interval=None,
        maxTime=max_media_duration_all_obs,
        show_exclude_non_coded_behaviors=False,
        by_category=False,
        n_observations=len(selected_observations),
        show_time_bin_size=True,
        show_exclude_non_coded_modifiers=True,
    )

    if synth_tb_param == {}:
        return

    if not synth_tb_param[cfg.SELECTED_SUBJECTS] or not synth_tb_param[cfg.SELECTED_BEHAVIORS]:
        QMessageBox.warning(None, cfg.programName, "Select subject(s) and behavior(s) to analyze")
        return

    # ask for excluding behaviors durations from total time
    cancel_pressed, synth_tb_param[cfg.EXCLUDED_BEHAVIORS] = self.filter_behaviors(
        title="Select behaviors to exclude",
        text=("The duration of the selected behaviors will be subtracted from the total time"),
        table="",
        behavior_type=cfg.STATE_EVENT_TYPES,
    )
    if cancel_pressed:
        return

    pj_snap = async_workers.snapshot_project(self.pj, selected_observations)
    obs_snap = list(selected_observations)
    params_snap = copy.deepcopy(synth_tb_param)
    task_id = self.start_async_task("Computing binned synthetic time budget...") if hasattr(self, "start_async_task") else None

    def _on_finished(payload) -> None:
        if hasattr(self, "finish_async_task"):
            self.finish_async_task("", task_id=task_id)
        ok, data_report = payload
        if not ok:
            results = dialog.Results_dialog()
            results.setWindowTitle("Synthetic time budget with time bin")
            results.ptText.appendHtml("Error during the creation of the synthetic time budget with time bin")
            results.exec_()
            return
        _show_and_save_synthetic_report(
            self,
            data_report,
            "Synthetic time budget by time bin",
            "Save the Synthetic time budget with time bin",
        )

    def _on_error(err: str) -> None:
        if hasattr(self, "finish_async_task"):
            self.finish_async_task("", task_id=task_id)
        QMessageBox.critical(self, cfg.programName, f"Error during binned synthetic time budget: {err}")

    async_workers.run_in_thread_pool(
        time_budget_functions.synthetic_time_budget_bin,
        pj_snap,
        obs_snap,
        params_snap,
        on_finished=_on_finished,
        on_error=_on_error,
    )
