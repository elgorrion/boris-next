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
import datetime as dt
import logging
import math
import os
import pathlib as pl
from decimal import Decimal as dec

import tablib
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox

from . import (
    async_workers,
    db_functions,
    dialog,
    export_observation,
    observation_operations,
    project_functions,
    select_observations,
    select_subj_behav,
)
from . import config as cfg
from . import utilities as util

logger = logging.getLogger(__name__)


def _dispatch_export(self, status_label: str, done_msg: str, fn, on_finished, err_prefix: str = "") -> None:
    task_id = self.start_async_task(status_label) if hasattr(self, "start_async_task") else None

    def _done(res) -> None:
        if hasattr(self, "finish_async_task"):
            self.finish_async_task(done_msg, task_id=task_id)
        on_finished(res)

    def _err(err: str) -> None:
        if hasattr(self, "finish_async_task"):
            self.finish_async_task("", task_id=task_id)
        QMessageBox.critical(
            None,
            cfg.programName,
            f"{err_prefix}{err}",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
            QMessageBox.StandardButton.NoButton,
        )

    async_workers.run_in_thread_pool(fn, on_finished=_done, on_error=_err)


def _select_export_scope(
    self,
    title: str,
    *,
    show_include_modifiers: bool = False,
    empty_warning: str = "Select subject(s) and behavior(s) to analyze",
    require_timestamp: bool = False,
) -> tuple[list[str], dict] | None:
    _, selected_observations = select_observations.select_observations2(self, cfg.MULTIPLE, windows_title=title)
    if not selected_observations:
        return None
    if require_timestamp:
        max_obs_length, _ = observation_operations.observation_length(self.pj, selected_observations)
        if max_obs_length.is_nan():
            QMessageBox.critical(
                None,
                cfg.programName,
                "This function is not available for observations with events that do not have timestamp",
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
                QMessageBox.StandardButton.NoButton,
            )
            return None
    if project_functions.check_coded_behaviors_in_obs_list(self.pj, selected_observations):
        return None
    not_ok, selected_observations = project_functions.check_state_events(self.pj, selected_observations)
    if not_ok or not selected_observations:
        return None

    if len(selected_observations) == 1:
        max_media_duration_all_obs, _ = observation_operations.media_duration(self.pj[cfg.OBSERVATIONS], selected_observations)
        start_coding, end_coding, _ = observation_operations.coding_time(self.pj[cfg.OBSERVATIONS], selected_observations)
        start_interval, end_interval = observation_operations.time_intervals_range(self.pj[cfg.OBSERVATIONS], selected_observations)
    else:
        max_media_duration_all_obs, start_coding, end_coding, start_interval, end_interval = None, dec("NaN"), dec("NaN"), None, None

    parameters = select_subj_behav.choose_obs_subj_behav_category(
        self,
        selected_observations,
        start_coding=start_coding,
        end_coding=end_coding,
        start_interval=start_interval,
        end_interval=end_interval,
        maxTime=max_media_duration_all_obs,
        show_include_modifiers=show_include_modifiers,
        show_exclude_non_coded_behaviors=False,
        n_observations=len(selected_observations),
    )
    if parameters == {}:
        return None
    if not parameters[cfg.SELECTED_SUBJECTS] or not parameters[cfg.SELECTED_BEHAVIORS]:
        QMessageBox.warning(None, cfg.programName, empty_warning)
        return None
    return selected_observations, parameters


def export_events_as_behavioral_sequences(self, separated_subjects=False, timed=False):
    """
    export events from selected observations by subject as behavioral sequences (plain text file)
    behaviors are separated by character specified in self.config_param['behav_seq_separator'] (usually pipe |)
    for use with Behatrix (see https://www.boris.unito.it/pages/behatrix)
    """
    scope = _select_export_scope(self, "Select observations to export as behavioral sequences", show_include_modifiers=True)
    if scope is None:
        return
    selected_observations, parameters = scope

    file_name, _ = QFileDialog.getSaveFileName(self, "Export events as behavioral sequences", "", "Text files (*.txt);;All files (*)")

    if not file_name:
        return

    pj_snap = async_workers.snapshot_project(self.pj, selected_observations)
    obs_snap, params_snap, separator = list(selected_observations), copy.deepcopy(parameters), self.config_param["behav_seq_separator"]

    def _on_finished(result: tuple[bool, str]) -> None:
        r, msg = result
        if not r:
            logger.critical(f"Error while exporting events as behavioral sequences: {msg}")
            QMessageBox.critical(
                None,
                cfg.programName,
                f"Error while exporting events as behavioral sequences:<br>{msg}",
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
                QMessageBox.StandardButton.NoButton,
            )

    _dispatch_export(
        self,
        "Exporting behavioral sequences...",
        "Behavioral sequences exported",
        lambda: export_observation.observation_to_behavioral_sequences(
            pj=pj_snap,
            selected_observations=obs_snap,
            parameters=params_snap,
            behaviors_separator=separator,
            separated_subjects=separated_subjects,
            timed=timed,
            file_name=file_name,
        ),
        _on_finished,
        "Error while exporting events as behavioral sequences:<br>",
    )


def export_tabular_events(self, mode: str = "tabular") -> None:
    """
    * select observations
    * export events from the selected observations in various formats: TSV, CSV, ODS, XLSX, XLS, HTML

    Args:
        mode (str): export mode: must be ["tabular", "jwatcher"]
    """
    scope = _select_export_scope(self, "Select observations for exporting events", require_timestamp=(mode == "jwatcher"))
    if scope is None:
        return
    selected_observations, parameters = scope

    if mode == "tabular":
        available_formats = (
            cfg.TSV,
            cfg.CSV,
            cfg.ODS,
            cfg.XLSX,
            cfg.XLS,
            cfg.HTML,
            cfg.PANDAS_DF,
            cfg.RDS,
        )
        if len(selected_observations) > 1:  # choose directory for exporting observations
            item, ok = QInputDialog.getItem(
                self,
                "Export events format",
                "Available formats",
                available_formats,
                0,
                False,
            )
            if not ok:
                return
            output_format = cfg.FILE_NAME_SUFFIX[item]

            exportDir = QFileDialog().getExistingDirectory(
                self,
                "Choose a directory to export events",
                os.path.expanduser("~"),
                options=QFileDialog.Option.ShowDirsOnly,
            )
            if not exportDir:
                return

        if len(selected_observations) == 1:
            file_name, filter_ = QFileDialog.getSaveFileName(
                self, "Export events", "", ";;".join(available_formats), options=QFileDialog.Option.DontConfirmOverwrite
            )
            if not file_name:
                return

            output_format = cfg.FILE_NAME_SUFFIX[filter_]
            if pl.Path(file_name).suffix != "." + output_format:
                file_name = str(pl.Path(file_name)) + "." + output_format
                # check if file with new extension already exists
                if pl.Path(file_name).exists():
                    if (
                        dialog.MessageDialog(cfg.programName, f"The file {file_name} already exists.", (cfg.CANCEL, cfg.OVERWRITE))
                        == cfg.CANCEL
                    ):
                        return

    if mode == "jwatcher":
        exportDir = QFileDialog().getExistingDirectory(
            self, "Choose a directory to export events", os.path.expanduser("~"), options=QFileDialog.Option.ShowDirsOnly
        )
        if not exportDir:
            return

        output_format = "dat"

    mem_command = ""  # remember user choice when file already exists
    jobs: list[tuple[str, str]] = []
    for obs_id in selected_observations:
        if len(selected_observations) > 1 or mode == "jwatcher":
            target_file = f"{pl.Path(exportDir) / util.safeFileName(obs_id)}.{output_format}"
            if mem_command != cfg.OVERWRITE_ALL and pl.Path(target_file).is_file():
                if mem_command == cfg.SKIP_ALL:
                    continue
                mem_command = dialog.MessageDialog(
                    cfg.programName,
                    f"The file {target_file} already exists.",
                    (cfg.OVERWRITE, cfg.OVERWRITE_ALL, cfg.SKIP, cfg.SKIP_ALL, cfg.CANCEL),
                )
                if mem_command == cfg.CANCEL:
                    return
                if mem_command in (cfg.SKIP, cfg.SKIP_ALL):
                    continue
        else:
            target_file = file_name
        jobs.append((obs_id, target_file))

    if not jobs:
        return

    if mode == "jwatcher":
        for obs_id, target_file in jobs:
            r, msg = export_observation.export_events_jwatcher(
                parameters, obs_id, self.pj[cfg.OBSERVATIONS][obs_id], self.pj[cfg.ETHOGRAM], target_file, output_format
            )
            if not r and msg:
                QMessageBox.critical(
                    None,
                    cfg.programName,
                    msg,
                    QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
                    QMessageBox.StandardButton.NoButton,
                )
        return

    pj_snap = async_workers.snapshot_project(self.pj, [obs_id for obs_id, _ in jobs])
    params_snap = copy.deepcopy(parameters)

    def _run_tabular_jobs() -> list[str]:
        errors: list[str] = []
        for obs_id, target_file in jobs:
            r, msg = export_observation.export_tabular_events(
                pj_snap, params_snap, obs_id, pj_snap[cfg.OBSERVATIONS][obs_id], pj_snap[cfg.ETHOGRAM], target_file, output_format
            )
            if not r and msg:
                errors.append(msg)
        return errors

    def _on_finished(errors: list[str]) -> None:
        for msg in errors:
            QMessageBox.critical(
                None,
                cfg.programName,
                msg,
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
                QMessageBox.StandardButton.NoButton,
            )

    _dispatch_export(self, "Exporting tabular events...", "Tabular events exported", _run_tabular_jobs, _on_finished)


def _aggregated_fields_type(pj: dict, max_modif_number: int) -> dict:
    fields_type_dict: dict = {
        "Observation id": str,
        "Observation date": dt.datetime,
        "Description": str,
        "Observation type": str,
        "Source": str,
        "Time offset (s)": str,
        "Coding duration": float,
        "Media duration (s)": str,
        "FPS (frame/s)": str,
    }
    if cfg.INDEPENDENT_VARIABLES in pj:
        for idx in util.sorted_keys(pj[cfg.INDEPENDENT_VARIABLES]):
            iv = pj[cfg.INDEPENDENT_VARIABLES][idx]
            if iv["type"] == "timestamp":
                fields_type_dict[iv["label"]] = dt.datetime
            elif iv["type"] == "numeric":
                fields_type_dict[iv["label"]] = float
            else:
                fields_type_dict[iv["label"]] = str

    fields_type_dict.update(
        {
            "Subject": str,
            "Observation duration by subject by observation": float,
            "Behavior": str,
            "Behavioral category": str,
        }
    )
    for i in range(max_modif_number):
        fields_type_dict[f"Modifier #{i + 1}"] = str

    fields_type_dict.update(
        {
            "Behavior type": str,
            "Start (s)": float,
            "Stop (s)": float,
            "Duration (s)": float,
            "Media file name": str,
            "Image index start": float,
            "Image index stop": float,
            "Image file path start": str,
            "Image file path stop": str,
            "Comment start": str,
            "Comment stop": str,
        }
    )
    return fields_type_dict


def _compute_and_write_aggregated_events(
    pj: dict,
    selected_observations: list[str],
    parameters: dict,
    flag_group: bool,
    output_format: str,
    file_name: str,
    export_dir: str,
    per_obs_paths: dict[str, str],
) -> list[tuple[str, str]]:
    """Pure worker body for aggregated events export. Returns list of ``(severity, message)`` errors."""
    errors: list[tuple[str, str]] = []
    if output_format == cfg.SQL_EXT:
        _, _, conn = db_functions.load_aggregated_events_in_db(
            pj, parameters[cfg.SELECTED_SUBJECTS], selected_observations, parameters[cfg.SELECTED_BEHAVIORS]
        )
        try:
            with open(file_name, "w") as f:
                f.writelines(f"{line}\n" for line in conn.iterdump())
        except OSError:
            errors.append(("critical", f"The file {file_name} can not be saved"))
        finally:
            if conn is not None:
                conn.close()
        return errors

    tot_max_modifiers: int = 0
    for obs_id in selected_observations:
        _, max_modifiers = export_observation.export_aggregated_events(pj, parameters, obs_id)
        tot_max_modifiers = max(tot_max_modifiers, max_modifiers)

    logger.debug(f"tot_max_modifiers: {tot_max_modifiers}")

    dtype_map = _aggregated_fields_type(pj, tot_max_modifiers)
    header = list(dtype_map.keys())
    data_grouped_obs = tablib.Dataset()

    for obs_id in selected_observations:
        logger.debug(f"Exporting aggregated events for obs Id: {obs_id}")
        data_single_obs, _ = export_observation.export_aggregated_events(
            pj, parameters, obs_id, force_number_modifiers=tot_max_modifiers
        )
        try:
            index = header.index("Start (s)")
            if cfg.NA not in [x[index] for x in list(data_single_obs)]:
                data_single_obs_sorted = tablib.Dataset(*sorted(data_single_obs, key=lambda x: float(x[index])), headers=header)
            else:
                index = header.index("Image index start")
                data_single_obs_sorted = tablib.Dataset(*sorted(data_single_obs, key=lambda x: float(x[index])), headers=header)
        except (ValueError, TypeError, IndexError):
            data_single_obs_sorted = tablib.Dataset(*list(data_single_obs), headers=header)

        data_single_obs_sorted.title = obs_id

        if (not flag_group) and (output_format not in (cfg.SDIS_EXT, cfg.TBS_EXT)):
            target_file = per_obs_paths.get(obs_id)
            if target_file:
                r, msg = export_observation.dataset_write(data_single_obs_sorted, target_file, output_format, dtype=dtype_map)
                if not r:
                    errors.append(("warning", msg))

        data_grouped_obs.extend(data_single_obs_sorted)

    data_grouped_obs_all = tablib.Dataset(headers=header)
    data_grouped_obs_all.extend(data_grouped_obs)
    data_grouped_obs_all.title = "Aggregated events"

    start_idx = header.index("Start (s)")
    stop_idx = header.index("Stop (s)")

    if output_format == cfg.TBS_EXT:
        out: str = ""
        for obs_id in selected_observations:
            out += f"# {obs_id}\n"
            for event in list(data_grouped_obs_all):
                if event[0] == obs_id:
                    behavior = event[header.index("Behavior")]
                    subject = event[header.index("Subject")]
                    for char in (" ", "-", "/"):
                        behavior = behavior.replace(char, "_")
                        subject = subject.replace(char, "_")
                    event_start = f"{float(event[start_idx]):.3f}"
                    event_stop = f"{float(event[start_idx]) + 0.001:.3f}" if not event[stop_idx] else f"{float(event[stop_idx]):.3f}"
                    bs_timed = [f"{subject}_{behavior}"] * round((float(event_stop) - float(event_start)) * 100)
                    out += "|".join(bs_timed)
            out += "\n"
            if not flag_group:
                target_file = f"{pl.Path(export_dir) / util.safeFileName(obs_id)}.{output_format}"
                try:
                    with open(target_file, "wb") as f:
                        f.write(str.encode(out))
                except OSError as e:
                    errors.append(("critical", f"The file {target_file} can not be saved: {e}"))
                out = ""
        if flag_group:
            try:
                with open(file_name, "wb") as f:
                    f.write(str.encode(out))
            except OSError as e:
                errors.append(("critical", f"The file {file_name} can not be saved: {e}"))
        return errors

    if output_format == cfg.SDIS_EXT:
        sdis_header = f"% SDIS file created by BORIS (www.boris.unito.it) at {util.datetime_iso8601(dt.datetime.now())}\nTimed <seconds>;\n"
        out = sdis_header
        for obs_id in selected_observations:
            out += f"\n<{obs_id}>\n"
            for event in list(data_grouped_obs_all):
                if event[0] == obs_id:
                    behavior = event[header.index("Behavior")]
                    subject = event[header.index("Subject")]
                    for char in (" ", "-", "/"):
                        behavior = behavior.replace(char, "_")
                        subject = subject.replace(char, "_")
                    event_start = f"{float(event[start_idx]):.3f}"
                    event_stop = f"{float(event[start_idx]) + 0.001:.3f}" if not event[stop_idx] else f"{float(event[stop_idx]):.3f}"
                    out += f"{subject}_{behavior},{event_start}-{event_stop} "
            out += "/\n\n"
            if not flag_group:
                target_file = f"{pl.Path(export_dir) / util.safeFileName(obs_id)}.{output_format}"
                with open(target_file, "wb") as f:
                    f.write(str.encode(out))
                out = sdis_header
        if flag_group:
            with open(file_name, "wb") as f:
                f.write(str.encode(out))
        return errors

    if flag_group:
        r, msg = export_observation.dataset_write(data_grouped_obs_all, file_name, output_format, dtype=dtype_map)
        if not r:
            errors.append(("warning", msg))
    return errors


def export_aggregated_events(self):
    """
    - select observations.
    - select subjects and behaviors
    - export events in aggregated format

    Formats can be SQL (sql), SDIS (sds), Tabular format (tsv, csv, ods, xlsx, xls, html) or Pandas dataframe
    """
    scope = _select_export_scope(
        self,
        "Select observations for exporting events",
        empty_warning="Select subject(s) and behavior(s) to export",
    )
    if scope is None:
        return
    selected_observations, parameters = scope

    # check for grouping results
    flag_group = True
    if len(selected_observations) > 1:
        flag_group = (
            dialog.MessageDialog(cfg.programName, "Group events from selected observations in one file?", (cfg.YES, cfg.NO)) == cfg.YES
        )

    fileName = ""
    exportDir = ""
    if flag_group:
        file_formats = (
            cfg.TSV,
            cfg.CSV,
            cfg.ODS,
            cfg.XLSX,
            cfg.XLS,
            cfg.HTML,
            cfg.SDIS,
            cfg.TBS,
            cfg.SQL,
            cfg.PANDAS_DF,
            cfg.RDS,
        )

        fileName, filter_ = QFileDialog.getSaveFileName(
            self, "Export aggregated events", "", ";;".join(file_formats), options=QFileDialog.Option.DontConfirmOverwrite
        )

        if not fileName:
            return

        outputFormat = cfg.FILE_NAME_SUFFIX[filter_]
        if pl.Path(fileName).suffix != "." + outputFormat:
            # check if file with new extension already exists
            fileName = str(pl.Path(fileName)) + "." + outputFormat
            if pl.Path(fileName).exists():
                if dialog.MessageDialog(cfg.programName, f"The file {fileName} already exists.", (cfg.CANCEL, cfg.OVERWRITE)) == cfg.CANCEL:
                    return

    else:  # not grouping
        file_formats = (
            cfg.TSV,
            cfg.CSV,
            cfg.ODS,
            cfg.XLSX,
            cfg.XLS,
            cfg.HTML,
            cfg.SDIS,
            cfg.TBS,
            cfg.PANDAS_DF,
            cfg.RDS,
        )
        item, ok = QInputDialog.getItem(self, "Export events format", "Available formats", file_formats, 0, False)
        if not ok:
            return
        # read the output format code
        outputFormat = cfg.FILE_NAME_SUFFIX[item]

        exportDir = QFileDialog().getExistingDirectory(
            self, "Choose a directory to export events", os.path.expanduser("~"), options=QFileDialog.Option.ShowDirsOnly
        )
        if not exportDir:
            return

    per_obs_paths: dict[str, str] = {}
    if (not flag_group) and (outputFormat not in (cfg.SDIS_EXT, cfg.TBS_EXT)):
        mem_command: str = ""
        for obs_id in selected_observations:
            target_file = f"{pl.Path(exportDir) / util.safeFileName(obs_id)}.{outputFormat}"
            if mem_command != cfg.OVERWRITE_ALL and pl.Path(target_file).is_file():
                if mem_command == cfg.SKIP_ALL:
                    continue
                mem_command = dialog.MessageDialog(
                    cfg.programName,
                    f"The file {target_file} already exists.",
                    (cfg.OVERWRITE, cfg.OVERWRITE_ALL, cfg.SKIP, cfg.SKIP_ALL, cfg.CANCEL),
                )
                if mem_command == cfg.CANCEL:
                    return
                if mem_command in (cfg.SKIP, cfg.SKIP_ALL):
                    continue
            per_obs_paths[obs_id] = target_file
        if not per_obs_paths:
            return

    pj_snap = async_workers.snapshot_project(self.pj, selected_observations)
    obs_snap, params_snap = list(selected_observations), copy.deepcopy(parameters)

    def _on_finished(errors: list[tuple[str, str]]) -> None:
        for severity, msg in errors:
            box = QMessageBox.critical if severity == "critical" else QMessageBox.warning
            box(
                self if severity == "critical" else None,
                cfg.programName,
                msg,
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
                QMessageBox.StandardButton.NoButton,
            )

    _dispatch_export(
        self,
        "Exporting aggregated events...",
        "Aggregated events exported",
        lambda: _compute_and_write_aggregated_events(
            pj_snap, obs_snap, params_snap, flag_group, outputFormat, fileName, exportDir, per_obs_paths
        ),
        _on_finished,
        "Error while exporting aggregated events: ",
    )


class ExportTextGridWorker(QObject):
    log = Signal(str)  # messaggi di log (HTML) da mostrare nel ptText
    finished = Signal(int, str)  # file_count, export_dir
    error = Signal(str)  # errori generali non gestiti

    def __init__(self, pj, selected_observations, parameters, export_dir, parent=None):
        super().__init__(parent)
        self.pj = pj
        self.selected_observations = selected_observations
        self.parameters = parameters
        self.export_dir = export_dir

    def run(self):
        """
        export events as textgrid
        """
        db_connector = None
        try:
            # header/template come nel tuo codice
            interval_subject_header = (
                "    item [{subject_index}]:\n"
                '        class = "IntervalTier"\n'
                '        name = "{subject}"\n'
                "        xmin = 0.0\n"
                "        xmax = {intervalsMax}\n"
                "        intervals: size = {intervalsSize}\n"
            )

            interval_template = (
                '        intervals [{count}]:\n            xmin = {xmin}\n            xmax = {xmax}\n            text = "{name}"\n'
            )

            point_subject_header = (
                "    item [{subject_index}]:\n"
                '        class = "TextTier"\n'
                '        name = "{subject}"\n'
                "        xmin = {intervalsMin}\n"
                "        xmax = {intervalsMax}\n"
                "        points: size = {intervalsSize}\n"
            )

            point_template = '        points [{count}]:\n            number = {number}\n            mark = "{mark}"\n'

            # load aggregated events
            ok, msg, db_connector = db_functions.load_aggregated_events_in_db(
                self.pj,
                self.parameters[cfg.SELECTED_SUBJECTS],
                self.selected_observations,
                self.parameters[cfg.SELECTED_BEHAVIORS],
            )

            if db_connector is None:
                logger.critical("Error when loading aggregated events in DB")
                self.error.emit("Error when loading aggregated events in DB")
                self.finished.emit(0, self.export_dir)
                return

            cursor = db_connector.cursor()

            file_count: int = 0

            for obs_id in self.selected_observations:
                if self.parameters["time"] == cfg.TIME_EVENTS:
                    start_coding, end_coding, coding_duration = observation_operations.coding_time(self.pj[cfg.OBSERVATIONS], [obs_id])
                    if start_coding is None and end_coding is None:  # no events
                        self.log.emit(f"The observation <b>{obs_id}</b> does not have events.")
                        continue

                    if math.isnan(start_coding) or math.isnan(end_coding):  # obs with no timestamp
                        self.log.emit(f"The observation <b>{obs_id}</b> does not have timestamp.")
                        continue

                    min_time = float(start_coding)
                    max_time = float(end_coding)

                elif self.parameters["time"] == cfg.TIME_FULL_OBS:
                    if self.pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.MEDIA:
                        max_media_duration, _ = observation_operations.media_duration(self.pj[cfg.OBSERVATIONS], [obs_id])
                        min_time = float(0)
                        max_time = float(max_media_duration)
                        coding_duration = max_media_duration

                    elif self.pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] in (
                        cfg.LIVE,
                        cfg.IMAGES,
                    ):
                        start_coding, end_coding, coding_duration = observation_operations.coding_time(self.pj[cfg.OBSERVATIONS], [obs_id])
                        if start_coding is None and end_coding is None:  # no events
                            self.log.emit(f"The observation <b>{obs_id}</b> does not have events.")
                            continue
                        if math.isnan(start_coding) or math.isnan(end_coding):  # obs with no timestamp
                            self.log.emit(f"The observation <b>{obs_id}</b> does not have timestamp.")
                            continue

                        min_time = float(start_coding)
                        max_time = float(end_coding)

                    else:
                        self.log.emit(f"Unknown type of observation <b>{obs_id}</b>, skip.")
                        continue

                elif self.parameters["time"] == cfg.TIME_ARBITRARY_INTERVAL:
                    min_time = float(self.parameters[cfg.START_TIME])
                    max_time = float(self.parameters[cfg.END_TIME])

                elif self.parameters["time"] == cfg.TIME_OBS_INTERVAL:
                    max_media_duration, _ = observation_operations.media_duration(self.pj[cfg.OBSERVATIONS], [obs_id])
                    obs_interval = self.pj[cfg.OBSERVATIONS][obs_id].get(cfg.OBSERVATION_TIME_INTERVAL, [0, 0])
                    offset = float(self.pj[cfg.OBSERVATIONS][obs_id][cfg.TIME_OFFSET])
                    min_time = float(obs_interval[0]) + offset
                    # Use max media duration for max time if no interval is defined (=0)
                    max_time = float(obs_interval[1]) + offset if obs_interval[1] != 0 else float(max_media_duration)

                else:
                    self.log.emit(f"Time parameter unknown for <b>{obs_id}</b>.")
                    continue

                cursor.execute(
                    "DELETE FROM aggregated_events WHERE (observation = ?) AND ((start < ? AND stop < ?) OR (start > ? AND stop > ?))",
                    (
                        obs_id,
                        min_time,
                        min_time,
                        max_time,
                        max_time,
                    ),
                )
                cursor.execute(
                    "UPDATE aggregated_events SET start = ? WHERE observation = ? AND start < ? AND stop BETWEEN ? AND ?",
                    (
                        min_time,
                        obs_id,
                        min_time,
                        min_time,
                        max_time,
                    ),
                )
                cursor.execute(
                    "UPDATE aggregated_events SET stop = ? WHERE observation = ? AND stop > ? AND start BETWEEN ? AND ?",
                    (
                        max_time,
                        obs_id,
                        max_time,
                        min_time,
                        max_time,
                    ),
                )
                cursor.execute(
                    "UPDATE aggregated_events SET start = ?, stop = ? WHERE observation = ? AND start < ? AND stop > ?",
                    (
                        min_time,
                        max_time,
                        obs_id,
                        min_time,
                        max_time,
                    ),
                )

                next_obs: bool = False

                cursor.execute(
                    (
                        "SELECT COUNT(*) FROM (SELECT * FROM aggregated_events "
                        f"WHERE observation = ? AND subject IN ({','.join(['?'] * len(self.parameters[cfg.SELECTED_SUBJECTS]))}) GROUP BY subject, behavior) "
                    ),
                    [obs_id] + self.parameters[cfg.SELECTED_SUBJECTS],
                )

                subjects_num = int(cursor.fetchone()[0])
                subjects_max = max_time

                out = (
                    'File type = "ooTextFile"\n'
                    'Object class = "TextGrid"\n'
                    "\n"
                    f"xmin = 0.0\n"
                    f"xmax = {subjects_max}\n"
                    "tiers? <exists>\n"
                    f"size = {subjects_num}\n"
                    "item []:\n"
                )

                subject_index: int = 0
                for subject in self.parameters[cfg.SELECTED_SUBJECTS]:
                    if subject not in [
                        x[cfg.EVENT_SUBJECT_FIELD_IDX] if x[cfg.EVENT_SUBJECT_FIELD_IDX] else cfg.NO_FOCAL_SUBJECT
                        for x in self.pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]
                    ]:
                        continue

                    intervalsMin = min_time
                    intervalsMax = max_time

                    # STATE events
                    cursor.execute(
                        (
                            "SELECT start, stop, behavior FROM aggregated_events "
                            "WHERE observation = ? AND subject = ? AND type = 'STATE' ORDER BY start"
                        ),
                        (obs_id, subject),
                    )

                    rows = [
                        {
                            "start": util.float2decimal(r["start"]),
                            "stop": util.float2decimal(r["stop"]),
                            "code": r["behavior"],
                        }
                        for r in cursor.fetchall()
                    ]
                    if rows:
                        out += interval_subject_header

                        count = 0

                        # se il primo evento non parte da 0, aggiungi null
                        if rows[0]["start"] > 0:
                            count += 1
                            out += interval_template.format(
                                count=count,
                                name="null",
                                xmin=0.0,
                                xmax=rows[0]["start"],
                            )

                        for idx, row in enumerate(rows):
                            # overlapping
                            if (idx + 1 < len(rows)) and (row["stop"] > rows[idx + 1]["start"]):
                                self.log.emit(
                                    f"The events overlap for subject <b>{subject}</b> in the observation <b>{obs_id}</b>. "
                                    "It is not possible to create the Praat TextGrid file."
                                )
                                next_obs = True
                                break

                            count += 1

                            if (idx + 1 < len(rows)) and (rows[idx + 1]["start"] - dec("0.001") <= row["stop"] < rows[idx + 1]["start"]):
                                xmax = rows[idx + 1]["start"]
                            else:
                                xmax = row["stop"]

                            out += interval_template.format(
                                count=count,
                                name=row["code"],
                                xmin=row["start"],
                                xmax=xmax,
                            )

                            # intervalli null
                            if (idx + 1 < len(rows)) and (row["stop"] < rows[idx + 1]["start"] - dec("0.001")):
                                count += 1
                                out += interval_template.format(
                                    count=count,
                                    name="null",
                                    xmin=row["stop"],
                                    xmax=rows[idx + 1]["start"],
                                )

                        if next_obs:
                            break

                        # last event finish before a max_time
                        if rows[-1]["stop"] < max_time:
                            count += 1
                            out += interval_template.format(
                                count=count,
                                name="null",
                                xmin=rows[-1]["stop"],
                                xmax=max_time,
                            )

                        subject_index += 1
                        out = out.format(
                            subject_index=subject_index,
                            subject=subject,
                            intervalsSize=count,
                            intervalsMin=intervalsMin,
                            intervalsMax=intervalsMax,
                        )

                    # POINT events
                    cursor.execute(
                        (
                            "SELECT start, behavior FROM aggregated_events "
                            "WHERE observation = ? AND subject = ? AND type = 'POINT' ORDER BY start"
                        ),
                        (obs_id, subject),
                    )

                    rows = [
                        {
                            "start": util.float2decimal(r["start"]),
                            "code": r["behavior"],
                        }
                        for r in cursor.fetchall()
                    ]
                    if not rows:
                        continue

                    out += point_subject_header

                    count = 0
                    for idx, row in enumerate(rows):
                        count += 1
                        out += point_template.format(
                            count=count,
                            mark=row["code"],
                            number=row["start"],
                        )

                    subject_index += 1
                    out = out.format(
                        subject_index=subject_index,
                        subject=subject,
                        intervalsSize=count,
                        intervalsMin=intervalsMin,
                        intervalsMax=intervalsMax,
                    )

                if next_obs:
                    continue

                out_path = pl.Path(self.export_dir) / f"{util.safeFileName(obs_id)}.TextGrid"

                try:
                    with open(out_path, "w", encoding="utf-8") as f:
                        f.write(out)
                    file_count += 1
                    # self.log.emit(f"File {out_path} created.")
                except Exception as e:
                    self.log.emit(f"The file {out_path} cannot be created: {e!r}")
                    self.error.emit(f"The file {out_path} cannot be created: {e!r}")

            self.finished.emit(file_count, self.export_dir)

        except Exception as e:
            logger.exception("Unhandled exception in ExportTextGridWorker")
            self.error.emit(str(e))
            self.finished.emit(0, self.export_dir)
        finally:
            if db_connector is not None:
                db_connector.close()


def export_events_as_textgrid(self) -> None:
    """
    * select observations
    * select subjects, behaviors and time interval
    * export state events of selected observations as Praat textgrid
    """

    _, selected_observations = select_observations.select_observations2(self, mode=cfg.MULTIPLE, windows_title="")
    if not selected_observations:
        return

    # check if coded behaviors are defined in ethogram
    if project_functions.check_coded_behaviors_in_obs_list(self.pj, selected_observations):
        return

    # check if state events are paired
    not_ok, selected_observations = project_functions.check_state_events(self.pj, selected_observations)
    if not_ok or not selected_observations:
        return

    max_obs_length, _ = observation_operations.observation_length(self.pj, selected_observations)

    # exit with message if events do not have timestamp
    if max_obs_length.is_nan():
        QMessageBox.critical(
            None,
            cfg.programName,
            ("This function is not available for observations with events that do not have timestamp"),
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
            QMessageBox.StandardButton.NoButton,
        )
        return

    start_coding, end_coding, _ = observation_operations.coding_time(self.pj[cfg.OBSERVATIONS], selected_observations)
    start_interval, end_interval = observation_operations.time_intervals_range(self.pj[cfg.OBSERVATIONS], selected_observations)

    parameters = select_subj_behav.choose_obs_subj_behav_category(
        self,
        selected_observations,
        start_coding=start_coding,
        end_coding=end_coding,
        start_interval=None,
        end_interval=None,
        show_include_modifiers=False,
        show_exclude_non_coded_behaviors=False,
        maxTime=max_obs_length,
        n_observations=len(selected_observations),
    )
    if parameters == {}:
        return
    if not parameters[cfg.SELECTED_SUBJECTS] or not parameters[cfg.SELECTED_BEHAVIORS]:
        QMessageBox.warning(None, cfg.programName, "Select subject(s) and behavior(s) to export")
        return

    export_dir = QFileDialog.getExistingDirectory(
        self,
        "Export events as Praat TextGrid",
        os.path.expanduser("~"),
        options=QFileDialog.Option.ShowDirsOnly,
    )
    if not export_dir:
        return

    # check if textgrid files already exists with same name
    flag_already_exist: bool = False
    for obs_id in selected_observations:
        out_path = pl.Path(export_dir) / f"{util.safeFileName(obs_id)}.TextGrid"
        if out_path.is_file():
            flag_already_exist = True
            break
    if (
        flag_already_exist
        and dialog.MessageDialog(cfg.programName, "One or more TextGrid files already exist. Overwrite them?", (cfg.YES, cfg.NO)) == cfg.NO
    ):
        return

    # widget for results
    self.remove_closed_results_objects()
    self.results_objects.append(dialog.Results_widget())
    results_widget = self.results_objects[-1]
    results_widget.setWindowTitle(f"{cfg.programName} - Export events as Praat TextGrid")
    results_widget.show()

    worker = ExportTextGridWorker(
        pj=async_workers.snapshot_project(self.pj, selected_observations),
        selected_observations=list(selected_observations),
        parameters=copy.deepcopy(parameters),
        export_dir=export_dir,
    )

    task_id = self.start_async_task("Exporting Praat TextGrid...") if hasattr(self, "start_async_task") else None

    def _append_log(html_msg: str) -> None:
        try:
            results_widget.ptText.appendHtml(html_msg)
        except RuntimeError:
            pass

    def on_worker_error(msg: str) -> None:
        QMessageBox.critical(self, cfg.programName, msg)

    def on_worker_finished(file_count: int, target_dir: str) -> None:
        if hasattr(self, "finish_async_task"):
            self.finish_async_task("Praat TextGrid export completed", task_id=task_id)
        _append_log(f"Done. {file_count} file(s) were created in {target_dir}.")
        if getattr(self, "_export_textgrid_worker", None) is worker:
            self._export_textgrid_worker = None
        worker.deleteLater()

    worker.log.connect(_append_log, Qt.ConnectionType.QueuedConnection)
    worker.error.connect(on_worker_error, Qt.ConnectionType.QueuedConnection)
    worker.finished.connect(on_worker_finished, Qt.ConnectionType.QueuedConnection)

    self._export_textgrid_worker = worker
    async_workers.run_in_thread_pool(worker.run)
