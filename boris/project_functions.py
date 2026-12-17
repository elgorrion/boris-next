"""
BORIS
Behavioral Observation Research Interactive Software
Copyright 2012-2026 Olivier Friard

  This program is free software; you can redistribute it and/or modify
  it under the terms of the GNU General Public License as published by
  the Free Software Foundation; either version 2 of the License, or
  (at your option) any later version.

  This program is distributed in the hope that it will be useful,
  but WITHOUT ANY WARRANTY; without even the implied warranty of
  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
  GNU General Public License for more details.

  You should have received a copy of the GNU General Public License
  along with this program; if not, write to the Free Software
  Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston,
  MA 02110-1301, USA.
"""

import gzip
import io
import json
import logging
import math
import os
import pickle
import sys
import unicodedata
from collections.abc import Sequence
from decimal import Decimal as dec
from pathlib import Path, PurePosixPath
from shutil import copyfile
from typing import Any

from PySide6.QtCore import QFileDevice, QIODevice, QSaveFile, Qt
from PySide6.QtWidgets import QAbstractItemView, QMessageBox, QTableWidgetItem

from . import config as cfg
from . import dialog, version
from . import utilities as util

logger = logging.getLogger(__name__)


def check_observation_exhaustivity(
    events: list[list],
    state_events_list: list = [],
) -> float:
    """
    calculate the observation exhaustivity
    if ethogram not empty state events list is determined else

    Args:
        events (List[list]): events
        ethogram (list):
    """

    from . import portion as I

    def interval_len(interval: Any) -> dec:
        """ "
        returns duration of an interval or a set of intervals
        """
        if interval.empty:
            return dec(0)
        else:
            return dec(sum([x.upper - x.lower for x in interval]))

    events_interval: dict = {}
    mem_events_interval: dict = {}

    for event in events:
        if event[cfg.EVENT_SUBJECT_FIELD_IDX] not in events_interval:
            events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]] = {}
            mem_events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]] = {}

        if event[cfg.EVENT_BEHAVIOR_FIELD_IDX] not in events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]]:
            events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]][event[cfg.EVENT_BEHAVIOR_FIELD_IDX]] = I.empty()
            mem_events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]][event[cfg.EVENT_BEHAVIOR_FIELD_IDX]] = []

        # state event
        if event[cfg.EVENT_BEHAVIOR_FIELD_IDX] in state_events_list:
            mem_events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]][event[cfg.EVENT_BEHAVIOR_FIELD_IDX]].append(
                event[cfg.EVENT_TIME_FIELD_IDX]
            )
            if len(mem_events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]][event[cfg.EVENT_BEHAVIOR_FIELD_IDX]]) == 2:
                events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]][event[cfg.EVENT_BEHAVIOR_FIELD_IDX]] |= I.closedopen(
                    mem_events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]][event[cfg.EVENT_BEHAVIOR_FIELD_IDX]][0],
                    mem_events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]][event[cfg.EVENT_BEHAVIOR_FIELD_IDX]][1],
                )
                mem_events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]][event[cfg.EVENT_BEHAVIOR_FIELD_IDX]] = []
        # point event
        else:
            events_interval[event[cfg.EVENT_SUBJECT_FIELD_IDX]][event[cfg.EVENT_BEHAVIOR_FIELD_IDX]] |= I.singleton(
                event[cfg.EVENT_TIME_FIELD_IDX]
            )

    if events:
        # coding duration
        event_timestamps = [event[cfg.EVENT_TIME_FIELD_IDX] for event in events]
        obs_theo_dur = dec(str(max(event_timestamps))) - dec(str(min(event_timestamps)))
    else:
        obs_theo_dur = dec("0")

    total_duration = 0
    for subject in events_interval:
        tot_behav_for_subject = I.empty()
        for behav in events_interval[subject]:
            tot_behav_for_subject |= events_interval[subject][behav]

        obs_real_dur = interval_len(tot_behav_for_subject)

        if obs_real_dur >= obs_theo_dur:
            obs_real_dur = obs_theo_dur

        total_duration += obs_real_dur

    if len(events_interval) and obs_theo_dur:
        exhausivity_percent = total_duration / (len(events_interval) * obs_theo_dur) * 100
    else:
        exhausivity_percent = 0

    return round(exhausivity_percent, 1)


def check_observation_exhaustivity_pictures(obs) -> float | str:
    """
    check exhaustivity of coding for observations from pictures
    """
    if obs[cfg.TYPE] != cfg.IMAGES:
        return -1
    tot_images_number = 0

    for dir_path in obs.get(cfg.DIRECTORIES_LIST, []):
        result = util.dir_images_number(dir_path)
        tot_images_number += result.get("number of images", 0)

    if not tot_images_number:
        return "No pictures found"

    # list of paths of coded images
    coded_images_number = len(set([x[cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_PATH]] for x in obs[cfg.EVENTS]]))

    return round(coded_images_number / tot_images_number * 100, 1)


def behavior_category(ethogram: dict) -> dict[str, str]:
    """
    returns a dictionary containing the behavioral category of each behavior

    Args:
        ethogram (dict): ethogram

    Returns:
        dict: dictionary containing behavioral category (value) for each behavior code (key)
    """

    behavioral_category = {}
    for idx in ethogram:
        if cfg.BEHAVIOR_CATEGORY in ethogram[idx]:
            behavioral_category[ethogram[idx][cfg.BEHAVIOR_CODE]] = ethogram[idx][cfg.BEHAVIOR_CATEGORY]
        else:
            behavioral_category[ethogram[idx][cfg.BEHAVIOR_CODE]] = ""
    return behavioral_category


def check_if_media_available(observation: dict, project_file_name: str) -> tuple[bool, str]:
    """
    check if media files available for media and images observations

    Args:
        observation (dict): observation to be checked

    Returns:
        bool: True if media files found or for live observation
               else False
        str: error message
    """
    if observation[cfg.TYPE] == cfg.LIVE:
        return (True, "")

    # TODO: check all files before returning False
    if observation[cfg.TYPE] == cfg.IMAGES:
        for img_dir in observation.get(cfg.DIRECTORIES_LIST, []):
            if not full_path(img_dir, project_file_name):
                return (False, f"The images directory <b>{img_dir}</b> was not found")
        return (True, "")

    if observation[cfg.TYPE] == cfg.MEDIA:
        for nplayer in cfg.ALL_PLAYERS:
            if nplayer in observation.get(cfg.FILE, {}):
                if not isinstance(observation[cfg.FILE][nplayer], list):
                    return (False, "error")
                for media_file in observation[cfg.FILE][nplayer]:
                    if not full_path(media_file, project_file_name):
                        return (False, f"Media file <b>{media_file}</b> was not found")
        return (True, "")

    return (False, "Observation type not found")


def check_directories_availability(observation: dict, project_file_name: str) -> tuple[bool, str]:
    """
    check if directories are available

    Args:
        observation (dict): observation to be checked

    Returns:
        bool: True if all directories were found or for live observation
               else False
        str: error message
    """
    if observation[cfg.TYPE] == cfg.LIVE:
        return (True, "")

    for dir_path in observation.get(cfg.DIRECTORIES_LIST, []):
        if not full_path(dir_path, project_file_name):
            return (False, f"Directory <b>{dir_path}</b> not found")

    return (True, "")


def check_coded_behaviors_in_obs_list(pj: dict, observations_list: list) -> bool:
    """
    check if coded behaviors in a list of observations are defined in the ethogram
    """
    out = ""
    ethogram_behavior_codes = {pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE] for idx in pj[cfg.ETHOGRAM]}
    behaviors_not_defined = []
    out = ""  # will contain the output
    for obs_id in observations_list:
        for event in pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]:
            if event[cfg.EVENT_BEHAVIOR_FIELD_IDX] not in ethogram_behavior_codes:
                behaviors_not_defined.append(event[cfg.EVENT_BEHAVIOR_FIELD_IDX])
    if set(sorted(behaviors_not_defined)):
        out += f"The following behaviors are not defined in the ethogram: <b>{', '.join(set(sorted(behaviors_not_defined)))}</b><br><br>"
        results = dialog.Results_dialog()
        results.setWindowTitle(f"{cfg.programName} - Check selected observations")
        results.ptText.setReadOnly(True)
        results.ptText.appendHtml(out)
        results.pbSave.setVisible(False)
        results.pbCancel.setVisible(True)
        if not results.exec_():
            return True
    return False


def get_modifiers_of_behavior(ethogram, behavior: str) -> list:
    """
    get all modifiers for a behavior (if any)
    """

    return [
        [ethogram[x][cfg.MODIFIERS][y]["values"] for y in ethogram[x][cfg.MODIFIERS]]
        for x in ethogram
        if ethogram[x][cfg.BEHAVIOR_CODE] == behavior
    ]


def check_coded_behaviors(pj: dict) -> set:
    """
    check if behaviors coded in events are defined in ethogram for all observations

    Args:
        pj (dict): project dictionary

    Returns:
        set: behaviors present in observations that are not defined in ethogram
    """

    # set of behaviors defined in ethogram
    ethogram_behavior_codes = {pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE] for idx in pj[cfg.ETHOGRAM]}
    behaviors_not_defined = []

    for obs_id in pj[cfg.OBSERVATIONS]:
        for event in pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]:
            if event[cfg.EVENT_BEHAVIOR_FIELD_IDX] not in ethogram_behavior_codes:
                behaviors_not_defined.append(event[cfg.EVENT_BEHAVIOR_FIELD_IDX])
    return set(sorted(behaviors_not_defined))


def check_state_events_obs(obsId: str, ethogram: dict, observation: dict, time_format: str = cfg.HHMMSS) -> tuple[bool, str]:
    """
    check state events for the observation obsId
    check if behaviors in observation are defined in ethogram
    check if number is odd

    Args:
        obsId (str): id of observation to check
        ethogram (dict): ethogram of project
        observation (dict): observation to be checked
        time_format (str): time format

    Returns:
        tuple (bool, str): if OK True else False , message
    """

    out: str = ""

    # check if behaviors are defined as "state event"
    event_types = {ethogram[idx]["type"] for idx in ethogram}

    if not event_types or event_types == {"Point event"}:
        return (True, "No behavior is defined as `State event`")

    subjects = [event[cfg.EVENT_SUBJECT_FIELD_IDX] for event in observation[cfg.EVENTS]]
    ethogram_behaviors = {ethogram[idx][cfg.BEHAVIOR_CODE] for idx in ethogram}
    state_behaviors = set(util.state_behavior_codes(ethogram))

    for subject in sorted(set(subjects)):
        behaviors = [
            event[cfg.EVENT_BEHAVIOR_FIELD_IDX] for event in observation[cfg.EVENTS] if event[cfg.EVENT_SUBJECT_FIELD_IDX] == subject
        ]

        for behavior in sorted(set(behaviors)):
            if behavior not in ethogram_behaviors:
                # return (False, "The behaviour <b>{}</b> is not defined in the ethogram.<br>".format(behavior))
                continue
            else:
                if behavior not in state_behaviors:
                    continue

                lst: list = []
                memTime: dict = {}
                for event in [
                    event
                    for event in observation[cfg.EVENTS]
                    if event[cfg.EVENT_BEHAVIOR_FIELD_IDX] == behavior and event[cfg.EVENT_SUBJECT_FIELD_IDX] == subject
                ]:
                    behav_modif = [
                        event[cfg.EVENT_BEHAVIOR_FIELD_IDX],
                        event[cfg.EVENT_MODIFIER_FIELD_IDX],
                    ]

                    if behav_modif in lst:
                        lst.remove(behav_modif)
                        del memTime[str(behav_modif)]
                    else:
                        lst.append(behav_modif)
                        memTime[str(behav_modif)] = event[cfg.EVENT_TIME_FIELD_IDX]

                for event in lst:
                    out += (
                        f"The behavior <b>{behavior}</b> "
                        f"{('(modifier ' + event[1] + ') ') if event[1] else ''} is not PAIRED "
                        f'for subject "<b>{subject if subject else cfg.NO_FOCAL_SUBJECT}</b>" at '
                        f"<b>{memTime[str(event)] if time_format == cfg.S else util.seconds2time(memTime[str(event)])}</b><br>"
                    )

    return (False, out) if out else (True, "No problem detected")


def check_state_events(pj: dict, observations_list: list) -> tuple[bool, list]:
    """
    check if state events are paired in a list of observations
    use check_state_events_obs function
    """

    logger.info("Check state events function")

    out = ""
    not_paired_obs_list = []
    for obs_id in observations_list:
        r, msg = check_state_events_obs(obs_id, pj[cfg.ETHOGRAM], pj[cfg.OBSERVATIONS][obs_id])

        if not r:
            out += f"Observation: <strong>{obs_id}</strong><br>{msg}<br>"
            not_paired_obs_list.append(obs_id)

    if out:
        out = f"The observations with UNPAIRED state events will be removed from the analysis<br><br>{out}"
        results = dialog.Results_dialog()
        results.setWindowTitle(f"{cfg.programName} - Check selected observations")
        results.ptText.setReadOnly(True)
        results.ptText.appendHtml(out)
        results.pbSave.setVisible(False)
        results.pbCancel.setVisible(True)
        if not results.exec_():
            return True, []

    # remove observations with unpaired state events
    new_observations_list = [x for x in observations_list if x not in not_paired_obs_list]
    if not new_observations_list:
        QMessageBox.warning(None, cfg.programName, "The observation list is empty")

    logger.info("Check state events done")

    return False, new_observations_list  # no state events are unpaired


def check_project_integrity(
    pj: dict,
    time_format: str,
    project_file_name: str,
    media_file_available: bool = True,
) -> str:
    """
    check project integrity:
    * check if coded behaviors are defined in ethogram
    * check unpaired state events
    * check if timestamp between -2147483647 and 2147483647 (2**31 - 1)
    * check if behavior belong to behavioral category that do not more exist
    * check for leading and trailing spaces and special chars in modifiers
    * check if media file are available (optional)
    * check if media length available
    * check independent variables
    * check if coded subjects are defined

    Args:
        pj (dict): BORIS project
        time_format (str): time format
        project_file_name (str): project file name
        media_file_access(bool): check if media file are available

    Returns:
        str: message


    TODO: implement check on order of events (for live and media)

    """
    out: str = ""

    # check if coded behaviors are defined in ethogram
    r = check_coded_behaviors(pj)
    if r:
        out += f"The following behaviors are not defined in the ethogram: <b>{', '.join(r)}</b><br>"
    #    flag_all_behaviors_defined = False
    # else:
    #    flag_all_behaviors_defined = True

    # check for unpaired state events
    for obs_id in pj[cfg.OBSERVATIONS]:
        ok, msg = check_state_events_obs(obs_id, pj[cfg.ETHOGRAM], pj[cfg.OBSERVATIONS][obs_id], time_format)
        if not ok:
            out += "<br><br>" if out else ""
            out += f"Observation: <b>{obs_id}</b><br>{msg}"

    # check if behavior belong to category that is not in categories list
    for idx in pj[cfg.ETHOGRAM]:
        if cfg.BEHAVIOR_CATEGORY in pj[cfg.ETHOGRAM][idx]:
            if pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CATEGORY]:
                if pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CATEGORY] not in pj[cfg.BEHAVIORAL_CATEGORIES]:
                    out += "<br><br>" if out else ""
                    out += (
                        f"The behavior <b>{pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE]}</b> belongs "
                        f"to the behavioral category <b>{pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CATEGORY]}</b> "
                        "that is no more in behavioral categories list."
                    )

    # check for leading/trailing spaces/special chars in modifiers defined in ethogram
    for idx in pj[cfg.ETHOGRAM]:
        for k in pj[cfg.ETHOGRAM][idx][cfg.MODIFIERS]:
            for value in pj[cfg.ETHOGRAM][idx][cfg.MODIFIERS][k]["values"]:
                modifier_code = value.split(" (")[0]
                if modifier_code.strip() != modifier_code:
                    out += "<br><br>" if out else ""
                    out += (
                        "The following <b>modifier</b> defined in ethogram "
                        "has leading/trailing spaces or special chars: "
                        f"<b>{util.replace_leading_trailing_chars(modifier_code, old_char=' ', new_char='&#9608;')}</b>"
                    )

    # check if all media are available
    if media_file_available:
        for obs_id in pj[cfg.OBSERVATIONS]:
            ok, msg = check_if_media_available(pj[cfg.OBSERVATIONS][obs_id], project_file_name)
            if not ok:
                out += "<br><br>" if out else ""
                out += f"Observation: <b>{obs_id}</b><br>{msg}"

    out_events: str = ""
    for obs_id in pj[cfg.OBSERVATIONS]:
        # check if timestamp between -2147483647 and 2147483647
        for event in pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]:
            timestamp = dec(str(event[cfg.PJ_OBS_FIELDS[pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE]][cfg.TIME]]))
            if not timestamp.is_nan() and not (-2147483647 <= timestamp <= 2147483647):
                out_events += f"Observation: <b>{obs_id}</b><br>The timestamp {timestamp} is not between -2147483647 and 2147483647.<br>"

    out += "<br><br>" if out else ""
    out += out_events

    # check for leading/trailing spaces/special chars in observation id
    for obs_id in pj[cfg.OBSERVATIONS]:
        if obs_id != obs_id.strip():
            out += "<br><br>" if out else ""
            out += (
                "The following <b>observation id</b> "
                "has leading/trailing spaces or special chars: "
                f"<b>{util.replace_leading_trailing_chars(obs_id, ' ', '&#9608;')}</b>"
            )

    # check independent variables present in observations are defined
    defined_var_label = [pj[cfg.INDEPENDENT_VARIABLES][idx]["label"] for idx in pj.get(cfg.INDEPENDENT_VARIABLES, {})]
    not_defined: dict = {}
    for obs_id in pj[cfg.OBSERVATIONS]:
        if cfg.INDEPENDENT_VARIABLES not in pj[cfg.OBSERVATIONS][obs_id]:
            continue
        for var_label in pj[cfg.OBSERVATIONS][obs_id][cfg.INDEPENDENT_VARIABLES]:
            if var_label not in defined_var_label:
                if var_label not in not_defined:
                    not_defined[var_label] = [obs_id]
                else:
                    not_defined[var_label].append(obs_id)
    if not_defined:
        out += "<br><br>" if out else ""
        for var_label in not_defined:
            out += (
                f"The independent variable <b>{util.replace_leading_trailing_chars(var_label, ' ', '&#9608;')}</b> "
                f"present in {len(not_defined[var_label])} observation(s) is not defined.<br>"
            )

    # check values of independent variables
    defined_set_var_label: dict = dict(
        [
            (
                pj[cfg.INDEPENDENT_VARIABLES][idx]["label"],
                pj[cfg.INDEPENDENT_VARIABLES][idx]["possible values"],
            )
            for idx in pj.get(cfg.INDEPENDENT_VARIABLES, {})
            if pj[cfg.INDEPENDENT_VARIABLES][idx]["type"] == "value from set"
        ]
    )

    tmp_out: str = ""
    for obs_id in pj[cfg.OBSERVATIONS]:
        if cfg.INDEPENDENT_VARIABLES not in pj[cfg.OBSERVATIONS][obs_id]:
            continue
        for var_label in pj[cfg.OBSERVATIONS][obs_id][cfg.INDEPENDENT_VARIABLES]:
            if var_label in defined_set_var_label:
                if pj[cfg.OBSERVATIONS][obs_id][cfg.INDEPENDENT_VARIABLES][var_label] not in defined_set_var_label[var_label].split(","):
                    tmp_out += (
                        f"{obs_id}: the <b>{pj[cfg.OBSERVATIONS][obs_id][cfg.INDEPENDENT_VARIABLES][var_label]}</b> value "
                        f" is not allowed for {var_label} (choose between {defined_set_var_label[var_label]})<br>"
                    )
    if tmp_out:
        out += "<br><br>" if out else ""
        out += tmp_out

    # check if coded subjects are defined in the subjects list
    tmp_out: str = ""
    subjects_list: list = [pj[cfg.SUBJECTS][x]["name"] for x in pj[cfg.SUBJECTS]]
    coded_subjects = set(util.flatten_list([[y[1] for y in pj[cfg.OBSERVATIONS][x].get(cfg.EVENTS, [])] for x in pj[cfg.OBSERVATIONS]]))

    for subject in coded_subjects:
        if subject and subject not in subjects_list:
            tmp_out += f"The coded subject <b>{subject}</b> is not defined in the subjects list.<br>You can use the <b>Explore project</b> to fix it.<br><br>"
    if tmp_out:
        out += "<br><br>" if out else ""
        out += tmp_out

    # check if media file have info in media_info section of project
    tmp_out: str = ""
    for obs_id in pj[cfg.OBSERVATIONS]:
        obs = pj[cfg.OBSERVATIONS][obs_id]
        if obs.get(cfg.TYPE) != cfg.MEDIA or not isinstance(obs.get(cfg.FILE), dict):
            continue
        media_info = obs.get(cfg.MEDIA_INFO) or {}
        for file_list in obs[cfg.FILE].values():
            for media_file in file_list or ():
                for info in (cfg.LENGTH, cfg.FPS, cfg.HAS_AUDIO, cfg.HAS_VIDEO):
                    if media_file not in media_info.get(info, {}):
                        tmp_out += f"Observation <b>{obs_id}</b>:<br>"
                        tmp_out += f"The media file {media_file} has no <b>{info}</b> info.<br>"
    if tmp_out:
        tmp_out += "<br>You should repick the media file to fix this issue."
        out += "<br><br>" if out else ""
        out += tmp_out

    # check if the number of coded modifiers correspond to the number of sets of modifier
    obs_results: dict = {}
    for obs_id in pj[cfg.OBSERVATIONS]:
        for event_idx, event in enumerate(pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]):
            for idx in pj[cfg.ETHOGRAM]:
                if pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE] == event[cfg.EVENT_BEHAVIOR_FIELD_IDX]:
                    break
            else:
                # behavior not defined in ethogram
                continue

            if (not event[cfg.EVENT_MODIFIER_FIELD_IDX]) and not pj[cfg.ETHOGRAM][idx][cfg.MODIFIERS]:  # no modifiers
                continue

            if len(event[cfg.EVENT_MODIFIER_FIELD_IDX].split("|")) != len(pj[cfg.ETHOGRAM][idx][cfg.MODIFIERS]):
                # print("behavior", event[cfg.EVENT_BEHAVIOR_FIELD_IDX])
                # print(f"modifier(s) #{event[cfg.EVENT_MODIFIER_FIELD_IDX]}#", len(event[cfg.EVENT_MODIFIER_FIELD_IDX].split("|")))
                # print(pj[cfg.ETHOGRAM][idx]["code"], pj[cfg.ETHOGRAM][idx][cfg.MODIFIERS])
                # print()
                if obs_id not in obs_results:
                    obs_results[obs_id] = []

                obs_results[obs_id].append(
                    (
                        f"Event #{event_idx}: the coded modifiers for {event[cfg.EVENT_BEHAVIOR_FIELD_IDX]} are {len(event[cfg.EVENT_MODIFIER_FIELD_IDX].split('|'))} "
                        f"but {len(pj[cfg.ETHOGRAM][idx][cfg.MODIFIERS])} sets were defined in ethogram."
                    )
                )

    if obs_results:
        out += "<br><br>" if out else ""
        for o in obs_results:
            out += f"<br>Observation <b>{o}</b>:<br>"
            out += "<br>".join(obs_results[o])
            out += "<br><br>"

    return out


def create_subtitles(pj: dict, selected_observations: list, parameters: dict, export_dir: str) -> tuple[bool, str]:
    """
    create subtitles for selected observations, subjects and behaviors

    Args:
        pj (dict): project
        selected_observations (list): list of observations
        parameters (dict):
        export_dir (str): directory to save subtitles

    Returns:
        bool: True if OK else False
        str: error message
    """

    def subject_color(subject: str) -> tuple[str, str]:
        """
        subject color

        Args:
            subject (str): subject name

        Returns:
            str: HTML tag for color font (beginning)
            str: HTML tag for color font (closing)
        """
        if subject == cfg.NO_FOCAL_SUBJECT:
            return "", ""
        else:
            return (
                f"""<font color="{
                    cfg.subtitlesColors[parameters[cfg.SELECTED_SUBJECTS].index(row["subject"]) % len(cfg.subtitlesColors)]
                }">""",
                "</font>",
            )

    from . import db_functions

    ok, msg, db_connector = db_functions.load_aggregated_events_in_db(
        pj,
        parameters[cfg.SELECTED_SUBJECTS],
        selected_observations,
        parameters[cfg.SELECTED_BEHAVIORS],
    )
    if not ok:
        return False, msg

    cursor = db_connector.cursor()
    flag_ok = True
    msg = ""
    mem_command = ""
    for obs_id in selected_observations:
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.LIVE:
            out = ""
            if parameters["time"] in (cfg.TIME_EVENTS, cfg.TIME_FULL_OBS):
                cursor.execute(
                    (
                        "SELECT subject, behavior, start, stop, type, modifiers FROM aggregated_events "
                        "WHERE observation = ? "
                        "AND subject in ({}) "
                        "AND behavior in ({}) "
                        "ORDER BY start"
                    ).format(
                        ",".join(["?"] * len(parameters[cfg.SELECTED_SUBJECTS])),
                        ",".join(["?"] * len(parameters[cfg.SELECTED_BEHAVIORS])),
                    ),
                    [
                        obs_id,
                    ]
                    + parameters[cfg.SELECTED_SUBJECTS]
                    + parameters[cfg.SELECTED_BEHAVIORS],
                )

            else:  # arbitrary 'time interval'
                cursor.execute(
                    (
                        "SELECT subject, behavior, start, stop, type, modifiers FROM aggregated_events "
                        "WHERE observation = ? "
                        "AND (start BETWEEN ? AND ?) "
                        "AND subject in ({}) "
                        "AND behavior in ({}) "
                        "ORDER BY start"
                    ).format(
                        ",".join(["?"] * len(parameters[cfg.SELECTED_SUBJECTS])),
                        ",".join(["?"] * len(parameters[cfg.SELECTED_BEHAVIORS])),
                    ),
                    [
                        obs_id,
                        float(parameters[cfg.START_TIME]),
                        float(parameters[cfg.END_TIME]),
                    ]
                    + parameters[cfg.SELECTED_SUBJECTS]
                    + parameters[cfg.SELECTED_BEHAVIORS],
                )

            for idx, row in enumerate(cursor.fetchall()):
                col1, col2 = subject_color(row["subject"])
                if parameters["include modifiers"]:
                    modifiers_str = f"\n{row['modifiers'].replace('|', ', ')}"
                else:
                    modifiers_str = ""
                out += ("{idx}\n{start} --> {stop}\n{col1}{subject}: {behavior}{modifiers}{col2}\n\n").format(
                    idx=idx + 1,
                    start=util.seconds2time(row["start"]).replace(".", ","),
                    stop=util.seconds2time(row["stop"] if row["type"] == cfg.STATE else row["stop"] + cfg.POINT_EVENT_ST_DURATION).replace(
                        ".", ","
                    ),
                    col1=col1,
                    col2=col2,
                    subject=row["subject"],
                    behavior=row["behavior"],
                    modifiers=modifiers_str,
                )

            file_name = Path(export_dir) / Path(util.safeFileName(obs_id)).with_suffix(".srt")

            if mem_command not in (cfg.OVERWRITE_ALL, cfg.SKIP_ALL) and file_name.is_file():
                mem_command = dialog.MessageDialog(
                    cfg.programName,
                    f"The file {file_name} already exists.",
                    (
                        cfg.OVERWRITE,
                        cfg.OVERWRITE_ALL,
                        cfg.SKIP,
                        cfg.SKIP_ALL,
                        cfg.CANCEL,
                    ),
                )
                if mem_command == cfg.CANCEL:
                    return False, ""
                if mem_command in (cfg.SKIP, cfg.SKIP_ALL):
                    continue

            try:
                with file_name.open("w", encoding="utf-8") as f_out:
                    f_out.write(out)
            except Exception:
                flag_ok = False
                msg += f"observation: {obs_id}\ngave the following error:\n{str(sys.exc_info()[1])}\n"

        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.MEDIA:
            for nplayer in cfg.ALL_PLAYERS:
                if not pj[cfg.OBSERVATIONS][obs_id][cfg.FILE][nplayer]:
                    continue
                init = 0
                for media_file in pj[cfg.OBSERVATIONS][obs_id][cfg.FILE][nplayer]:
                    try:
                        end = init + pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO][cfg.LENGTH][media_file]
                    except KeyError:
                        return (
                            False,
                            f"The length for media file {media_file} is not available",
                        )
                    out = ""

                    if parameters["time"] in (cfg.TIME_EVENTS, cfg.TIME_FULL_OBS):
                        cursor.execute(
                            (
                                "SELECT subject, behavior, start, stop, type, modifiers FROM aggregated_events "
                                "WHERE observation = ? "
                                "AND (start BETWEEN ? AND ?) "
                                "AND subject in ({}) "
                                "AND behavior in ({}) "
                                "ORDER BY start"
                            ).format(
                                ",".join(["?"] * len(parameters[cfg.SELECTED_SUBJECTS])),
                                ",".join(["?"] * len(parameters[cfg.SELECTED_BEHAVIORS])),
                            ),
                            [
                                obs_id,
                                init,
                                end,
                            ]
                            + parameters[cfg.SELECTED_SUBJECTS]
                            + parameters[cfg.SELECTED_BEHAVIORS],
                        )

                    else:  # arbitrary 'time interval'
                        cursor.execute(
                            (
                                "SELECT subject, behavior, type, start, stop, modifiers FROM aggregated_events "
                                "WHERE observation = ? "
                                "AND (start BETWEEN ? AND ?) "
                                "AND (start BETWEEN ? AND ?) "
                                "AND subject in ({}) "
                                "AND behavior in ({}) "
                                "ORDER BY start"
                            ).format(
                                ",".join(["?"] * len(parameters[cfg.SELECTED_SUBJECTS])),
                                ",".join(["?"] * len(parameters[cfg.SELECTED_BEHAVIORS])),
                            ),
                            [
                                obs_id,
                                init,
                                end,
                                float(parameters[cfg.START_TIME]),
                                float(parameters[cfg.END_TIME]),
                            ]
                            + parameters[cfg.SELECTED_SUBJECTS]
                            + parameters[cfg.SELECTED_BEHAVIORS],
                        )

                    for idx, row in enumerate(cursor.fetchall()):
                        col1, col2 = subject_color(row["subject"])
                        if parameters["include modifiers"]:
                            modifiers_str = f"\n{row['modifiers'].replace('|', ', ')}"
                        else:
                            modifiers_str = ""

                        out += ("{idx}\n{start} --> {stop}\n{col1}{subject}: {behavior}{modifiers}{col2}\n\n").format(
                            idx=idx + 1,
                            start=util.seconds2time(row["start"] - init).replace(".", ","),
                            stop=util.seconds2time(
                                (row["stop"] if row["type"] == cfg.STATE else row["stop"] + cfg.POINT_EVENT_ST_DURATION) - init
                            ).replace(".", ","),
                            col1=col1,
                            col2=col2,
                            subject=row["subject"],
                            behavior=row["behavior"],
                            modifiers=modifiers_str,
                        )
                    file_name = Path(export_dir) / Path(Path(media_file).stem).with_suffix(".srt")

                    if mem_command not in (cfg.OVERWRITE_ALL, cfg.SKIP_ALL) and file_name.is_file():
                        mem_command = dialog.MessageDialog(
                            cfg.programName,
                            f"The file {file_name} already exists.",
                            (
                                cfg.OVERWRITE,
                                cfg.OVERWRITE_ALL,
                                cfg.SKIP,
                                cfg.SKIP_ALL,
                                cfg.CANCEL,
                            ),
                        )
                        if mem_command == cfg.CANCEL:
                            return False, ""
                        if mem_command in (cfg.SKIP, cfg.SKIP_ALL):
                            continue
                    try:
                        with file_name.open("w", encoding="utf-8") as f_out:
                            f_out.write(out)
                    except Exception:
                        flag_ok = False
                        msg += f"observation: {obs_id}\ngave the following error:\n{sys.exc_info()[1]}\n"

                    init = end

    return flag_ok, msg


def export_observations_list(pj: dict, selected_observations: list, file_name: str, output_format: str) -> tuple[int, str]:
    """
    create file with a list of selected observations

    Args:
        pj (dict): project dictionary
        selected_observations (list): list of observations to export
        file_name (str): path of file to save list of observations
        output_format (str): format output

    Returns:
        bool: True if OK else False
    """

    import tablib

    data = tablib.Dataset()
    data.headers = [
        "Observation id",
        "Date",
        "Description",
        "Subjects",
        "Observation duration (s)",
        "Observation exhaustivity %",
        "Media files/Live observation",
    ]

    indep_var_header: list = []
    if cfg.INDEPENDENT_VARIABLES in pj:
        for idx in util.sorted_keys(pj[cfg.INDEPENDENT_VARIABLES]):
            indep_var_header.append(pj[cfg.INDEPENDENT_VARIABLES][idx]["label"])
    data.headers.extend(indep_var_header)

    state_events_list = util.state_behavior_codes(pj[cfg.ETHOGRAM])

    for obs_id in selected_observations:
        subjects_list = sorted(list(set([x[cfg.EVENT_SUBJECT_FIELD_IDX] for x in pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]])))
        if "" in subjects_list:
            subjects_list = [cfg.NO_FOCAL_SUBJECT] + subjects_list
            subjects_list.remove("")
        subjects = ", ".join(subjects_list)

        media_files: list = []
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.LIVE:
            media_files = ["Live observation"]
        elif pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.MEDIA:
            if pj[cfg.OBSERVATIONS][obs_id][cfg.FILE]:
                for player in sorted(pj[cfg.OBSERVATIONS][obs_id][cfg.FILE].keys()):
                    for media in pj[cfg.OBSERVATIONS][obs_id][cfg.FILE][player]:
                        media_files.append(f"#{player}: {media}")

        # independent variables
        indep_var: list = []
        if cfg.INDEPENDENT_VARIABLES in pj[cfg.OBSERVATIONS][obs_id]:
            for var_label in indep_var_header:
                if var_label in pj[cfg.OBSERVATIONS][obs_id][cfg.INDEPENDENT_VARIABLES]:
                    indep_var.append(pj[cfg.OBSERVATIONS][obs_id][cfg.INDEPENDENT_VARIABLES][var_label])
                else:
                    indep_var.append("")

        # observed time interval
        interval = observed_interval(pj[cfg.OBSERVATIONS][obs_id])
        observed_interval_str = str(round(interval[1] - interval[0], 3))

        # check exhaustivity of observation
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] in (cfg.MEDIA, cfg.LIVE):
            exhaustivity = check_observation_exhaustivity(pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS], state_events_list)
        elif pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.IMAGES:
            exhaustivity = check_observation_exhaustivity_pictures(pj[cfg.OBSERVATIONS][obs_id])

        data.append(
            [
                obs_id,
                pj[cfg.OBSERVATIONS][obs_id]["date"],
                pj[cfg.OBSERVATIONS][obs_id]["description"],
                subjects,
                observed_interval_str,
                str(exhaustivity),
                ", ".join(media_files),
            ]
            + indep_var
        )

    if output_format in (cfg.TSV_EXT, cfg.CSV_EXT, cfg.HTML_EXT):
        try:
            with open(file_name, "wb") as f:
                f.write(str.encode(data.export(output_format)))
        except Exception as e:
            return 1, e
    if output_format in (cfg.ODS_EXT, cfg.XLS_EXT, cfg.XLSX_EXT):
        try:
            with open(file_name, "wb") as f:
                f.write(data.export(output_format))
        except Exception as e:
            return 2, e

    return 0, ""


def set_media_paths_relative_to_project_dir(pj: dict, project_file_name: str) -> bool:
    """
    set path from media files and path of images directory relative to the project directory

    Args:
        pj (dict): project
        project_file_name (str): path of the project file

    Returns:
        bool: True if project changed else False
    """

    # chek if media and images dir are relative to project dir
    for obs_id in pj[cfg.OBSERVATIONS]:
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.IMAGES:
            for img_dir in pj[cfg.OBSERVATIONS][obs_id][cfg.DIRECTORIES_LIST]:
                try:
                    Path(img_dir).relative_to(Path(project_file_name).parent)
                except ValueError:
                    if Path(img_dir).is_absolute() or not (Path(project_file_name).parent / Path(img_dir)).is_dir():
                        QMessageBox.critical(
                            None,
                            cfg.programName,
                            f"Observation <b>{obs_id}</b>:<br>the path of <b>{img_dir}</b> is not relative to <b>{project_file_name}</b>.",
                        )
                        return False

        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.MEDIA:
            for n_player in cfg.ALL_PLAYERS:
                if n_player in pj[cfg.OBSERVATIONS][obs_id][cfg.FILE]:
                    for idx, media_file in enumerate(pj[cfg.OBSERVATIONS][obs_id][cfg.FILE][n_player]):
                        try:
                            Path(media_file).relative_to(Path(project_file_name).parent)
                        except ValueError:
                            if Path(media_file).is_absolute() or not (Path(project_file_name).parent / Path(media_file)).is_file():
                                QMessageBox.critical(
                                    None,
                                    cfg.programName,
                                    (
                                        f"Observation <b>{obs_id}</b>:"
                                        f"<br>the path of <b>{media_file}</b> is not relative to <b>{project_file_name}</b>"
                                    ),
                                )
                                return False

    # set media path and image dir relative to project dir
    flag_changed = False
    for obs_id in pj[cfg.OBSERVATIONS]:
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.IMAGES:
            new_dir_list = []
            for img_dir in pj[cfg.OBSERVATIONS][obs_id][cfg.DIRECTORIES_LIST]:
                try:
                    new_dir_list.append(str(Path(img_dir).relative_to(Path(project_file_name).parent)))
                except ValueError:
                    if not Path(img_dir).is_absolute() and (Path(project_file_name).parent / Path(img_dir)).is_dir():
                        new_dir_list.append(img_dir)

            if pj[cfg.OBSERVATIONS][obs_id][cfg.DIRECTORIES_LIST] != new_dir_list:
                flag_changed = True
            pj[cfg.OBSERVATIONS][obs_id][cfg.DIRECTORIES_LIST] = new_dir_list

        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.MEDIA:
            for n_player in cfg.ALL_PLAYERS:
                if n_player in pj[cfg.OBSERVATIONS][obs_id][cfg.FILE]:
                    for idx, media_file in enumerate(pj[cfg.OBSERVATIONS][obs_id][cfg.FILE][n_player]):
                        try:
                            p = str(Path(media_file).relative_to(Path(project_file_name).parent))
                        except ValueError:
                            if not Path(media_file).is_absolute() and (Path(project_file_name).parent / Path(media_file)).is_file():
                                p = media_file
                        if p != media_file:
                            flag_changed = True
                            pj[cfg.OBSERVATIONS][obs_id][cfg.FILE][n_player][idx] = p
                            if cfg.MEDIA_INFO in pj[cfg.OBSERVATIONS][obs_id]:
                                for info in [
                                    cfg.LENGTH,
                                    cfg.HAS_AUDIO,
                                    cfg.HAS_VIDEO,
                                    cfg.FPS,
                                ]:
                                    if (
                                        info in pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO]
                                        and media_file in pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO][info]
                                    ):
                                        # add new file path
                                        pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO][info][p] = pj[cfg.OBSERVATIONS][obs_id][
                                            cfg.MEDIA_INFO
                                        ][info][media_file]
                                        # remove old path
                                        del pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO][info][media_file]
    return flag_changed


def set_data_paths_relative_to_project_dir(pj: dict, project_file_name: str) -> bool:
    """
    set path from media files and path of images directory relative to the project directory

        Args:
        pj (dict): project
        project_file_name (str): path of the project file

    Returns:
        bool: True if project changed else False
    """
    # chek if data paths are relative to project dir
    for obs_id in pj[cfg.OBSERVATIONS]:
        for _, v in pj[cfg.OBSERVATIONS][obs_id].get(cfg.PLOT_DATA, {}).items():
            if cfg.FILE_PATH in v:
                try:
                    Path(v[cfg.FILE_PATH]).relative_to(Path(project_file_name).parent)
                except ValueError:
                    # check if file is in project dir
                    if Path(v[cfg.FILE_PATH]).is_absolute() or not (Path(project_file_name).parent / Path(v[cfg.FILE_PATH])).is_file():
                        QMessageBox.critical(
                            None,
                            cfg.programName,
                            (
                                f"Observation <b>{obs_id}</b>:"
                                f"<br>the path of <b>{v[cfg.FILE_PATH]}</b> "
                                f"is not relative to <b>{project_file_name}</b>."
                            ),
                        )
                        return False

    flag_changed = False
    for obs_id in pj[cfg.OBSERVATIONS]:
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] != cfg.MEDIA:
            continue
        for idx, v in pj[cfg.OBSERVATIONS][obs_id].get(cfg.PLOT_DATA, {}).items():
            if cfg.FILE_PATH in v:
                try:
                    p = str(Path(v[cfg.FILE_PATH]).relative_to(Path(project_file_name).parent))
                except ValueError:
                    # check if file is in project dir
                    if not Path(v[cfg.FILE_PATH]).is_absolute() and (Path(project_file_name).parent / Path(v[cfg.FILE_PATH])).is_file():
                        p = v[cfg.FILE_PATH]

                if p != v[cfg.FILE_PATH]:
                    pj[cfg.OBSERVATIONS][obs_id][cfg.PLOT_DATA][idx][cfg.FILE_PATH] = p
                    flag_changed = True

    return flag_changed


def remove_data_files_path(pj: dict) -> None:
    """
    remove path from data files

    Args:
        pj (dict): project file

    Returns:
        None
    """

    for obs_id in pj[cfg.OBSERVATIONS]:
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] != cfg.MEDIA:
            continue
        if cfg.PLOT_DATA in pj[cfg.OBSERVATIONS][obs_id]:
            for idx in pj[cfg.OBSERVATIONS][obs_id][cfg.PLOT_DATA]:
                if "file_path" in pj[cfg.OBSERVATIONS][obs_id][cfg.PLOT_DATA][idx]:
                    p = str(Path(pj[cfg.OBSERVATIONS][obs_id][cfg.PLOT_DATA][idx]["file_path"]).name)
                    if p != pj[cfg.OBSERVATIONS][obs_id][cfg.PLOT_DATA][idx]["file_path"]:
                        pj[cfg.OBSERVATIONS][obs_id][cfg.PLOT_DATA][idx]["file_path"] = p


def remove_media_files_path(pj: dict, project_file_name: str) -> bool:
    """
    remove path from media files and from images directory
    tested

    Args:
        pj (dict): project file

    Returns:
        None
    """

    file_not_found = []
    # check if media and images dir
    for obs_id in pj[cfg.OBSERVATIONS]:
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.IMAGES:
            for img_dir in pj[cfg.OBSERVATIONS][obs_id][cfg.DIRECTORIES_LIST]:
                if full_path(Path(img_dir).name, project_file_name) == "":
                    file_not_found.append(img_dir)

        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.MEDIA:
            for n_player in cfg.ALL_PLAYERS:
                if n_player in pj[cfg.OBSERVATIONS][obs_id][cfg.FILE]:
                    for idx, media_file in enumerate(pj[cfg.OBSERVATIONS][obs_id][cfg.FILE][n_player]):
                        if full_path(Path(media_file).name, project_file_name) == "":
                            file_not_found.append(media_file)

    file_not_found = set(file_not_found)
    if file_not_found:
        if (
            dialog.MessageDialog(
                cfg.programName,
                (
                    "Some media files / images directories will not be found after this operation:<br><br>"
                    f"{',<br>'.join(file_not_found)}"
                    "<br><br>Are you sure to continue?"
                ),
                (cfg.YES, cfg.NO),
            )
            == cfg.NO
        ):
            return False

    flag_changed = False
    for obs_id in pj[cfg.OBSERVATIONS]:
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.IMAGES:
            new_img_dir_list = []
            for img_dir in pj[cfg.OBSERVATIONS][obs_id][cfg.DIRECTORIES_LIST]:
                if img_dir != Path(img_dir).name:
                    flag_changed = True
                new_img_dir_list.append(str(Path(img_dir).name))
            pj[cfg.OBSERVATIONS][obs_id][cfg.DIRECTORIES_LIST] = new_img_dir_list

        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] == cfg.MEDIA:
            for n_player in cfg.ALL_PLAYERS:
                if n_player in pj[cfg.OBSERVATIONS][obs_id][cfg.FILE]:
                    for idx, media_file in enumerate(pj[cfg.OBSERVATIONS][obs_id][cfg.FILE][n_player]):
                        p = Path(media_file).name
                        if p != media_file:
                            flag_changed = True
                            pj[cfg.OBSERVATIONS][obs_id][cfg.FILE][n_player][idx] = p
                            if cfg.MEDIA_INFO in pj[cfg.OBSERVATIONS][obs_id]:
                                for info in [
                                    cfg.LENGTH,
                                    cfg.HAS_AUDIO,
                                    cfg.HAS_VIDEO,
                                    cfg.FPS,
                                ]:
                                    if (
                                        info in pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO]
                                        and media_file in pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO][info]
                                    ):
                                        # add new file path
                                        pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO][info][p] = pj[cfg.OBSERVATIONS][obs_id][
                                            cfg.MEDIA_INFO
                                        ][info][media_file]
                                        # remove old path
                                        del pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO][info][media_file]

    return flag_changed


def full_path(path: str, project_file_name: str) -> str:
    """
    returns the media/data full path or the images directory full path
    add path of BORIS project if media/data/pictures dir with relative path

    Args:
        path (str): file path or images directory path
        project_file_name (str): project file name

    Returns:
        str: full path
    """

    source_path = Path(path)
    if source_path.exists():
        return str(source_path)
    else:
        # check relative path (to project path)
        project_path = Path(project_file_name)
        if (project_path.parent / source_path).exists():
            return str(project_path.parent / source_path)
        else:
            return ""


def observed_interval(observation: dict) -> tuple[dec, dec] | None:
    """
    Observed interval for observation

    Args:
        observation (dict): observation dictionary

    Returns:
        Tuple of 2 Decimals: time of first observed event, time of last observed event
    """
    if not observation[cfg.EVENTS]:
        return (dec("0.0"), dec("0.0"))

    if observation[cfg.TYPE] in (cfg.MEDIA, cfg.LIVE):
        event_timestamp = [event[cfg.PJ_OBS_FIELDS[observation[cfg.TYPE]][cfg.TIME]] for event in observation[cfg.EVENTS]]

        return (
            min(event_timestamp),
            max(event_timestamp),
        )
    if observation[cfg.TYPE] == cfg.IMAGES:
        events = [x[cfg.PJ_OBS_FIELDS[observation[cfg.TYPE]][cfg.IMAGE_INDEX]] for x in observation[cfg.EVENTS]]
        # test if indexes contain NA
        try:
            dec(min(events))
            return (dec(min(events)), dec(max(events)))
        except Exception:
            return (dec("NaN"), dec("NaN"))


def events_start_stop(ethogram: dict, events: list, obs_type: str) -> list[tuple]:
    """
    returns events with status (START/STOP or POINT)

    Args:
        events (list): list of events

    Returns:
        list: list of events with type (POINT or STATE)
    """

    state_events_set = set(util.state_behavior_codes(ethogram))
    seen: dict[tuple, int] = {}

    events_flagged: list = []
    for event in events:
        _, subject, code, modifier = event[: cfg.EVENT_MODIFIER_FIELD_IDX + 1]

        if code in state_events_set:
            key = (subject, code, modifier)
            count = seen.get(key, 0)
            flag = cfg.STOP if count % 2 else cfg.START
            seen[key] = count + 1
        else:
            flag = cfg.POINT

        # no frame_index
        if obs_type == cfg.MEDIA and len(event) == 5:
            events_flagged.append(
                tuple(event)
                + (
                    cfg.NA,
                    flag,
                )
            )
        else:
            events_flagged.append(tuple(event) + (flag,))

    return events_flagged


def extract_observed_subjects(pj: dict, selected_observations: list) -> list:
    """
    extract unique subjects present in observations list

    return: list
    """

    observed_subjects = []

    # extract events from selected observations
    for events in [pj[cfg.OBSERVATIONS][x][cfg.EVENTS] for x in pj[cfg.OBSERVATIONS] if x in selected_observations]:
        for event in events:
            observed_subjects.append(event[cfg.EVENT_SUBJECT_FIELD_IDX])

    # remove duplicate
    return list(set(observed_subjects))


def write_project_json(project_file_name: str, project: dict, indentation: int | None) -> None:
    """Replace the previous project only after its complete contents have been written."""
    contents = json.dumps(project, default=util.decimal_default, indent=indentation).encode("utf-8")
    if project_file_name.endswith(".boris.gz"):
        contents = gzip.compress(contents, compresslevel=9)

    output = QSaveFile(project_file_name)
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        if output.error() == QFileDevice.FileError.PermissionsError:
            raise PermissionError(output.errorString())
        raise OSError(output.errorString())
    if output.write(contents) != len(contents) or not output.commit():
        raise OSError(output.errorString())


class _ProjectUnpickler(pickle.Unpickler):
    """Read an exported project. Other types are refused because loading them can execute code."""

    def find_class(self, module: str, name: str) -> Any:
        if (module, name) != ("decimal", "Decimal"):
            raise pickle.UnpicklingError(f"this pickle file is not a BORIS project (it contains {module}.{name})")
        return dec


def open_project_json(project_file_name: str) -> tuple:
    """
    open BORIS project file in json format, GZ compressed json format or pickle format (Export project as pickle)

    Args:
        projectFileName (str): path of project

    Returns:
        str: project path
        bool: True if project changed
        dict: BORIS project
        str: message
    """

    logger.debug(f"open_project_json function: {project_file_name}")

    projectChanged: bool = False
    msg: str = ""

    if not Path(project_file_name).is_file():
        return (
            project_file_name,
            projectChanged,
            {"error": f"File {project_file_name} not found"},
            msg,
        )

    try:
        contents = Path(project_file_name).read_bytes()
        if is_pickle := contents.startswith(pickle.PROTO):
            file_content = json.dumps(_ProjectUnpickler(io.BytesIO(contents)).load(), default=util.decimal_default)
        else:
            file_content = (gzip.decompress(contents) if project_file_name.endswith(".boris.gz") else contents).decode("utf-8")
        pj = json.loads(file_content)
    except PermissionError:
        return (
            project_file_name,
            projectChanged,
            {"error": f"File {project_file_name}: Permission denied"},
            msg,
        )
    except json.JSONDecodeError:
        return (
            project_file_name,
            projectChanged,
            {"error": "This project file seems corrupted"},
            msg,
        )
    except Exception:
        return (
            project_file_name,
            projectChanged,
            {"error": f"Error on file {project_file_name}: {sys.exc_info()[1]}"},
            msg,
        )

    # transform time to decimal
    pj = util.convert_time_to_decimal(pj)

    # add coding_map key to old project files (in-memory default; not a dirty edit)
    if "coding_map" not in pj:
        pj["coding_map"] = {}

    # add subject description (in-memory default; not a dirty edit)
    if cfg.PROJECT_VERSION in pj:
        for idx in [x for x in pj[cfg.SUBJECTS]]:
            if "description" not in pj[cfg.SUBJECTS][idx]:
                pj[cfg.SUBJECTS][idx]["description"] = ""

    # check if project file version is newer than current BORIS project file version
    if cfg.PROJECT_VERSION in pj and util.versiontuple(pj[cfg.PROJECT_VERSION]) > util.versiontuple(version.__version__):
        return (
            project_file_name,
            projectChanged,
            {
                "error": (
                    "This project file was created with a more recent version of BORIS.<br>"
                    f"You must update BORIS to <b>v. >= {pj[cfg.PROJECT_VERSION]}</b> to open this project"
                )
            },
            msg,
        )

    # check if old version  v. 0 *.obs
    if cfg.PROJECT_VERSION not in pj:
        # convert VIDEO, AUDIO -> MEDIA
        pj[cfg.PROJECT_VERSION] = cfg.project_format_version
        projectChanged = True

        for obs in [x for x in pj[cfg.OBSERVATIONS]]:
            # remove 'replace audio' key
            if "replace audio" in pj[cfg.OBSERVATIONS][obs]:
                del pj[cfg.OBSERVATIONS][obs]["replace audio"]

            if pj[cfg.OBSERVATIONS][obs][cfg.TYPE] in ["VIDEO", "AUDIO"]:
                pj[cfg.OBSERVATIONS][obs][cfg.TYPE] = cfg.MEDIA

            # convert old media list in new one
            d1: dict = {}
            if len(pj[cfg.OBSERVATIONS][obs][cfg.FILE]):
                d1 = {cfg.PLAYER1: [pj[cfg.OBSERVATIONS][obs][cfg.FILE][0]]}

            if len(pj[cfg.OBSERVATIONS][obs][cfg.FILE]) == 2:
                d1[cfg.PLAYER2] = [pj[cfg.OBSERVATIONS][obs][cfg.FILE][1]]

            pj[cfg.OBSERVATIONS][obs][cfg.FILE] = d1

        # convert VIDEO, AUDIO -> MEDIA
        for idx in [x for x in pj[cfg.SUBJECTS]]:
            key, name = pj[cfg.SUBJECTS][idx]
            pj[cfg.SUBJECTS][idx] = {"key": key, "name": name, "description": ""}

        msg = (
            f"The project file was converted to the new format (v. {cfg.project_format_version}) in use with your version of BORIS.<br>"
            "Choose a new file name for saving it."
        )
        project_file_name = ""

    # update modifiers to JSON format

    # check if project format version < 4 (modifiers were str)
    project_lowerthan4 = False
    if cfg.PROJECT_VERSION in pj and util.versiontuple(pj[cfg.PROJECT_VERSION]) < util.versiontuple("4.0"):
        for idx in pj[cfg.ETHOGRAM]:
            if pj[cfg.ETHOGRAM][idx]["modifiers"]:
                if isinstance(pj[cfg.ETHOGRAM][idx]["modifiers"], str):
                    project_lowerthan4 = True
                    modif_set_list = pj[cfg.ETHOGRAM][idx]["modifiers"].split("|")
                    modif_set_dict = {}
                    for modif_set in modif_set_list:
                        modif_set_dict[str(len(modif_set_dict))] = {
                            "name": "",
                            "type": cfg.SINGLE_SELECTION,
                            "values": modif_set.split(","),
                        }
                    pj[cfg.ETHOGRAM][idx]["modifiers"] = dict(modif_set_dict)
            else:
                pj[cfg.ETHOGRAM][idx]["modifiers"] = {}

        if not project_lowerthan4:
            msg = "The project version was updated from {} to {}".format(pj[cfg.PROJECT_VERSION], cfg.project_format_version)
            pj[cfg.PROJECT_VERSION] = cfg.project_format_version
            projectChanged = True

    # check if BEHAVIORAL_CATEGORIES is present (in-memory default; not a dirty edit)
    if cfg.BEHAVIORAL_CATEGORIES not in pj:
        pj[cfg.BEHAVIORAL_CATEGORIES] = []
        logger.info("Behavioral categories section was added to project")

    # check if behavioral categories config are stored as a list
    if cfg.BEHAVIORAL_CATEGORIES_CONF in pj:
        if isinstance(pj[cfg.BEHAVIORAL_CATEGORIES_CONF], list):
            # convert to dict
            pj[cfg.BEHAVIORAL_CATEGORIES_CONF] = {str(idx): {"name": bc} for idx, bc in enumerate(pj[cfg.BEHAVIORAL_CATEGORIES_CONF])}
            logger.info("Behavioral categories was converted from a list to a dictionary")
            projectChanged = True
    else:
        pj[cfg.BEHAVIORAL_CATEGORIES_CONF] = dict()
        logger.info("Behavioral categories config section was added to project")

    # add behavioral category key if not found
    for idx in pj[cfg.ETHOGRAM]:
        if cfg.BEHAVIOR_CATEGORY not in pj[cfg.ETHOGRAM][idx]:
            pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CATEGORY] = ""

    # if one file is present in player #1 -> set "media_info" key with value of media_file_info
    for obs in pj[cfg.OBSERVATIONS]:
        if pj[cfg.OBSERVATIONS][obs][cfg.TYPE] in [cfg.MEDIA] and cfg.MEDIA_INFO not in pj[cfg.OBSERVATIONS][obs]:
            pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO] = {
                cfg.LENGTH: {},
                cfg.FPS: {},
                cfg.HAS_VIDEO: {},
                cfg.HAS_AUDIO: {},
            }
            for player in (cfg.PLAYER1, cfg.PLAYER2):
                # fix bug Anne Maijer 2017-07-17
                if pj[cfg.OBSERVATIONS][obs][cfg.FILE] == []:
                    pj[cfg.OBSERVATIONS][obs][cfg.FILE] = {"1": [], "2": []}

                for media_file_path in pj[cfg.OBSERVATIONS][obs]["file"][player]:
                    # FIX: ffmpeg path
                    ret, ffmpeg_bin = util.check_ffmpeg_path()
                    if not ret:
                        return (
                            project_file_name,
                            projectChanged,
                            {"error": "FFmpeg path not found"},
                            "",
                        )
                    else:
                        ffmpeg_bin = msg

                    r = util.accurate_media_analysis(ffmpeg_bin, media_file_path)

                    if "duration" in r and r["duration"]:
                        pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO][cfg.LENGTH][media_file_path] = float(r["duration"])
                        pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO][cfg.FPS][media_file_path] = float(r["fps"])
                        pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO][cfg.HAS_VIDEO][media_file_path] = r["has_video"]
                        pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO][cfg.HAS_AUDIO][media_file_path] = r["has_audio"]
                        projectChanged = True
                    else:  # file path not found
                        if (
                            cfg.MEDIA_FILE_INFO in pj[cfg.OBSERVATIONS][obs]
                            and len(pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_FILE_INFO]) == 1
                            and len(pj[cfg.OBSERVATIONS][obs][cfg.FILE][cfg.PLAYER1]) == 1
                            and len(pj[cfg.OBSERVATIONS][obs][cfg.FILE][cfg.PLAYER2]) == 0
                        ):
                            media_md5_key = list(pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_FILE_INFO].keys())[0]
                            # duration
                            pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO] = {
                                cfg.LENGTH: {
                                    media_file_path: pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_FILE_INFO][media_md5_key]["video_length"] / 1000
                                }
                            }
                            projectChanged = True

                            # FPS
                            if "nframe" in pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_FILE_INFO][media_md5_key]:
                                pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO][cfg.FPS] = {
                                    media_file_path: pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_FILE_INFO][media_md5_key]["nframe"]
                                    / (pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_FILE_INFO][media_md5_key]["video_length"] / 1000)
                                }
                            else:
                                pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO][cfg.FPS] = {media_file_path: 0}

    # update project to v.7 for time offset second player
    project_lowerthan7 = False
    for obs in pj[cfg.OBSERVATIONS]:
        if "time offset second player" in pj[cfg.OBSERVATIONS][obs]:
            if cfg.MEDIA_INFO not in pj[cfg.OBSERVATIONS][obs]:
                pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO] = {}
            if cfg.OFFSET not in pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO]:
                pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO][cfg.OFFSET] = {}
            for player in pj[cfg.OBSERVATIONS][obs][cfg.FILE]:
                pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO][cfg.OFFSET][player] = 0.0
            if pj[cfg.OBSERVATIONS][obs]["time offset second player"]:
                pj[cfg.OBSERVATIONS][obs][cfg.MEDIA_INFO][cfg.OFFSET]["2"] = float(pj[cfg.OBSERVATIONS][obs]["time offset second player"])

            del pj[cfg.OBSERVATIONS][obs]["time offset second player"]
            project_lowerthan7 = True

            msg = (
                f"The project file was converted to the new format (v. {cfg.project_format_version}) in use with your version of BORIS.<br>"
                f"Please note that this new version will NOT be compatible with previous BORIS versions "
                f"(&lt; v. {cfg.project_format_version}).<br>"
            )

            projectChanged = True

    if project_lowerthan7:
        msg = f"The project was updated to the current project version ({cfg.project_format_version})."

        try:
            old_project_file_name = project_file_name.replace(".boris", f".v{pj['project_format_version']}.boris")
            copyfile(project_file_name, old_project_file_name)
            msg += f"\n\nThe old file project was saved as {old_project_file_name}"
        except Exception:
            QMessageBox.critical(None, cfg.programName, f"Error saving old project to {old_project_file_name}")

        pj[cfg.PROJECT_VERSION] = cfg.project_format_version

    # check new display parameters for spectrogram and waveform
    for obs_id in pj[cfg.OBSERVATIONS]:
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] != cfg.MEDIA:
            continue
        if cfg.PLAYER_PLOT_DISPLAY not in pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO]:
            pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO][cfg.PLAYER_PLOT_DISPLAY] = {}
            visualizations: list = []
            if pj[cfg.OBSERVATIONS][obs_id].get(cfg.VISUALIZE_SPECTROGRAM, False):
                visualizations.append(cfg.SPECTROGRAM_PLOT)
            if pj[cfg.OBSERVATIONS][obs_id].get(cfg.VISUALIZE_WAVEFORM, False):
                visualizations.append(cfg.WAVEFORM_PLOT)
            visualizations_str: str = cfg.NOTHING
            if visualizations:
                visualizations_str = ",".join(visualizations)
            for media in pj[cfg.OBSERVATIONS][obs_id][cfg.FILE].get(cfg.PLAYER1, []):
                pj[cfg.OBSERVATIONS][obs_id][cfg.MEDIA_INFO][cfg.PLAYER_PLOT_DISPLAY][media] = visualizations_str
                if visualizations_str != cfg.NOTHING:
                    projectChanged = True

    # sort events by time asc
    for obs_id in pj[cfg.OBSERVATIONS]:
        if pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] in (cfg.LIVE, cfg.MEDIA):
            # sort events list using the first 3 items (time, subject, behavior)
            pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS].sort(key=lambda x: x[:3])

    if is_pickle:
        # no file name: saving must not replace the opened file
        msg = f"This file is a project exported in pickle format. The project was recovered from it.<br>Choose a new file name for saving it.<br>{msg}"
        return "", True, pj, msg

    return project_file_name, projectChanged, pj, msg


def event_type(code: str, ethogram: dict) -> str | None:
    """
    returns type of event for behavior code

    Args:
        ethogram (dict); ethogram of project
        code (str): behavior code

    Returns:
        str: behavior type
    """

    for idx in ethogram:
        if ethogram[idx][cfg.BEHAVIOR_CODE] == code:
            return ethogram[idx][cfg.TYPE]
    return None


def _fix_unpaired_state_events(ethogram: dict, events: list, fix_at_time: dec, time_increment: dec = dec(0), *, clamp_max: bool = False) -> list:
    closing_events_to_add, unpaired = [], []
    note = "Event automatically added by the fix unpaired state events function"
    ethogram_behaviors: set = {ethogram[idx][cfg.BEHAVIOR_CODE] for idx in ethogram}
    for subject in sorted({e[cfg.EVENT_SUBJECT_FIELD_IDX] for e in events}):
        for behavior in sorted({e[cfg.EVENT_BEHAVIOR_FIELD_IDX] for e in events if e[cfg.EVENT_SUBJECT_FIELD_IDX] == subject}):
            if behavior not in ethogram_behaviors or event_type(behavior, ethogram) not in cfg.STATE_EVENT_TYPES:
                continue
            starts: dict[str, dec] = {}
            for event in events:
                if event[cfg.EVENT_BEHAVIOR_FIELD_IDX] == behavior and event[cfg.EVENT_SUBJECT_FIELD_IDX] == subject:
                    mod = event[cfg.EVENT_MODIFIER_FIELD_IDX]
                    starts.pop(mod) if mod in starts else starts.__setitem__(mod, event[cfg.EVENT_TIME_FIELD_IDX])
            unpaired.extend((subject, behavior, mod, start_t) for mod, start_t in starts.items())
    if clamp_max and unpaired:
        step = abs(time_increment) if time_increment else dec("0.001")
        ordered = sorted(unpaired, key=lambda u: (u[3] if isinstance(u[3], dec) and not u[3].is_nan() else dec(0), u[0], u[1], u[2]))
        n = len(ordered)
        for i, (subject, behavior, mod, start_t) in enumerate(ordered):
            if isinstance(start_t, dec) and not start_t.is_nan() and start_t >= fix_at_time:
                continue
            ts = fix_at_time - step * (n - 1 - i)
            if isinstance(start_t, dec) and not start_t.is_nan() and ts <= start_t:
                ts = min(fix_at_time, start_t + step)
            closing_events_to_add.append([ts, subject, behavior, mod, note, cfg.NA])
        return closing_events_to_add
    for subject, behavior, mod, _start_t in unpaired:
        last_t = max([fix_at_time] + [x[0] for x in closing_events_to_add])
        closing_events_to_add.append([last_t + time_increment, subject, behavior, mod, note, cfg.NA])
    return closing_events_to_add


def fix_unpaired_state_events(ethogram: dict, observation: dict, fix_at_time: dec, *, clamp_max: bool = False) -> list:
    """Fix unpaired state events in observation."""
    return _fix_unpaired_state_events(ethogram, observation[cfg.EVENTS], fix_at_time, dec("0.001"), clamp_max=clamp_max)


def fix_unpaired_state_events2(ethogram: dict, events: list, fix_at_time: dec) -> list:
    """Fix unpaired state events in events list."""
    logger.debug("fix_unpaired_state_events2 function")
    return _fix_unpaired_state_events(ethogram, events, fix_at_time)


def has_audio(observation: dict, media_file_path: str) -> bool:
    """
    check if media file has audio
    """
    if cfg.HAS_AUDIO in observation[cfg.MEDIA_INFO]:
        if media_file_path in observation[cfg.MEDIA_INFO][cfg.HAS_AUDIO]:
            if observation[cfg.MEDIA_INFO][cfg.HAS_AUDIO][media_file_path]:
                return True
    return False


def event_source_info(observation: dict, event_time) -> tuple[object, object, object]:
    """
    Return source, media duration, and FPS for an event timestamp.
    """

    if observation[cfg.TYPE] == cfg.MEDIA:
        from . import observation_operations

        try:
            media_file = observation_operations.event2media_file_name(observation, dec(str(event_time)))
        except Exception:
            media_file = None

        if media_file is None:
            return "Not found", math.nan, math.nan

        media_info = observation.get(cfg.MEDIA_INFO, {})
        media_duration = media_info.get(cfg.LENGTH, {}).get(media_file, math.nan)
        fps = media_info.get(cfg.FPS, {}).get(media_file, math.nan)
        return media_file, media_duration, fps

    if observation[cfg.TYPE] == cfg.LIVE:
        return "Live observation", math.nan, math.nan

    if observation[cfg.TYPE] == cfg.IMAGES:
        return ";".join(observation.get(cfg.DIRECTORIES_LIST, [])), math.nan, math.nan

    return "", math.nan, math.nan


def explore_project(self) -> None:
    """
    search various elements (subjects, behaviors, modifiers, comments) in all observations
    """

    def double_click_explore_project(obs_id: str, event_idx: int) -> None:
        """
        manage double-click on tablewidget of explore project results
        """
        from . import observation_operations

        observation_operations.load_observation(self, obs_id, cfg.VIEW)

        self.tv_events.selectRow(event_idx - 1)
        index = self.tv_events.model().index(event_idx - 1, 0)
        self.tv_events.scrollTo(index, QAbstractItemView.ScrollHint.EnsureVisible)

    elements_list: tuple = ("Subject", "Behavior", "Modifier", "Comment")

    elements: list = [(cfg.LINE_EDIT, element) for element in elements_list]
    elements.append((cfg.CHECKBOX, "Case sensitive", False))

    explore_dlg = dialog.Input_dialog(
        label_caption="Search in all observations",
        elements_list=elements,
        title="Explore project",
    )
    explore_dlg.pbOK.setText("Find")
    if not explore_dlg.exec_():
        return

    nb_fields: int = 0
    results: list = []
    for element in elements_list:
        nb_fields += explore_dlg.elements[element].text() != ""

    for obs_id in sorted(self.pj[cfg.OBSERVATIONS]):
        for event_idx, event in enumerate(self.pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]):
            nb_results = 0
            for text, idx in (
                (explore_dlg.elements["Subject"].text(), cfg.EVENT_SUBJECT_FIELD_IDX),
                (explore_dlg.elements["Behavior"].text(), cfg.EVENT_BEHAVIOR_FIELD_IDX),
                (explore_dlg.elements["Modifier"].text(), cfg.EVENT_MODIFIER_FIELD_IDX),
                (explore_dlg.elements["Comment"].text(), cfg.EVENT_COMMENT_FIELD_IDX),
            ):
                if text:
                    if any(
                        (
                            (explore_dlg.elements["Case sensitive"].isChecked() and text in event[idx]),
                            (not explore_dlg.elements["Case sensitive"].isChecked() and text.upper() in event[idx].upper()),
                        )
                    ):
                        nb_results += 1

            if nb_results == nb_fields:
                results.append((obs_id, event_idx + 1))

    if results:
        self.remove_closed_results_objects()
        self.results_objects.append(dialog.View_explore_project_results())
        self.results_objects[-1].setWindowTitle(f"{cfg.programName} - Explore project results")
        self.results_objects[-1].setWindowFlags(Qt.WindowType.WindowStaysOnTopHint)
        self.results_objects[-1].double_click_signal.connect(double_click_explore_project)
        txt = f"<b>{len(results)}</b> events"
        txt2 = ""
        for element in elements_list:
            if explore_dlg.elements[element].text():
                txt2 += f"<b>{explore_dlg.elements[element].text()}</b> in {element}<br>"
        if txt2:
            txt += " for<br>"
        self.results_objects[-1].lb.setText(txt + txt2)
        self.results_objects[-1].tw.setColumnCount(2)
        self.results_objects[-1].tw.setRowCount(len(results))
        self.results_objects[-1].tw.setHorizontalHeaderLabels(["Observation id", "row index"])

        for row, result in enumerate(results):
            for i in range(0, 2):
                self.results_objects[-1].tw.setItem(row, i, QTableWidgetItem(str(result[i])))
                self.results_objects[-1].tw.item(row, i).setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)

        self.results_objects[-1].show()

    else:
        QMessageBox.information(self, cfg.programName, "No events found")


def project2dataframe(pj: dict, observations_list: list | None = None) -> tuple[str, Any]:
    """
    returns a pandas dataframe containing observations data
    """
    try:
        pd = util.require_optional_package("pandas", feature="DataFrame export / plugins")
    except ImportError as exc:
        return str(exc), None

    if observations_list is None:
        observations_list = []

    indep_variables = dict(
        [(pj[cfg.INDEPENDENT_VARIABLES][idx]["label"], pj[cfg.INDEPENDENT_VARIABLES][idx]["type"]) for idx in pj[cfg.INDEPENDENT_VARIABLES]]
    )

    # behavioral_categories
    behavioral_category = dict(
        [(pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE], pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CATEGORY]) for x in pj[cfg.ETHOGRAM]]
    )

    # check all modifiers
    all_modifier_sets: list = []
    for behavior_id in pj[cfg.ETHOGRAM]:
        modifier_names: list = []
        set_count = 0
        if pj[cfg.ETHOGRAM][behavior_id][cfg.MODIFIERS] == "":
            continue
        for modifier in pj[cfg.ETHOGRAM][behavior_id][cfg.MODIFIERS].values():
            if modifier["name"]:
                modifier_names.append((pj[cfg.ETHOGRAM][behavior_id][cfg.BEHAVIOR_CODE], modifier["name"]))
            else:
                set_count += 1
                modifier_names.append((pj[cfg.ETHOGRAM][behavior_id][cfg.BEHAVIOR_CODE], f"set #{set_count}"))

        # print(modifier_names)
        if modifier_names:
            all_modifier_sets.extend(modifier_names)

    # create df

    data = {
        "Observation id": [],
        "Observation date": [],
        "Description": [],
        "Observation type": [],
        "Observation interval start": [],
        "Observation interval stop": [],
        "Source": [],
        # "Time offset (s)": [],
        # "Coding duration": [],
        "Media duration (s)": [],
        "FPS (frame/s)": [],
    }

    for indep_var in indep_variables:
        data[f"independent variable '{indep_var}'"] = []

    data = data | {
        "Subject": [],
        "Observation duration by subject by observation": [],
        "Behavior": [],
        "Behavioral category": [],
    }

    for modifier_set in all_modifier_sets:
        data[modifier_set] = []

    data = data | {
        "Behavior type": [],
        "Start (s)": [],
        "Stop (s)": [],
        "Duration (s)": [],
        # "Media file name": [],
        # "Image index start": [],
        # "Image index stop": [],
        # "Image file path start": [],
        # "Image file path stop": [],
        "Comment start": [],
        "Comment stop": [],
    }

    #

    type_ = {
        "Observation id": "string",
        "Observation date": "string",
        "Description": "string",
        "Observation type": "string",
        "Observation interval start": "float64",
        "Observation interval stop": "float64",
        "Source": "string",
        # "Time offset (s)": "string",
        # "Coding duration": "float64",
        "Media duration (s)": "float64",
        "FPS (frame/s)": "float64",
    }

    # TODO: set correct type in base of the var type
    for indep_var in indep_variables:
        type_[f"independent variable '{indep_var}'"] = "float64" if indep_variables[indep_var] == cfg.NUMERIC else "string"

    type_ = type_ | {
        "Subject": "string",
        "Observation duration by subject by observation": "float64",
        "Behavior": "string",
        "Behavioral category": "string",
    }

    for modifer_set in all_modifier_sets:
        type_[modifer_set] = "string"

    type_ = type_ | {
        "Behavior type": "string",
        "Start (s)": "float64",
        "Stop (s)": "float64",
        "Duration (s)": "float64",
        # "Media file name": "string",
        # "Image index start": "float64",
        # "Image index stop": "float64",
        # "Image file path start": "string",
        # "Image file path stop": "string",
        "Comment start": "string",
        "Comment stop": "string",
    }

    state_behaviors = util.state_behavior_codes(pj[cfg.ETHOGRAM])

    for obs_id in pj[cfg.OBSERVATIONS]:
        if observations_list and obs_id not in observations_list:
            continue
        # print(obs_id)
        stop_event_idx = set()
        for idx_event, event in enumerate(pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]):
            if idx_event in stop_event_idx:
                continue
            data["Observation id"].append(obs_id)
            data["Observation date"].append(pj[cfg.OBSERVATIONS][obs_id]["date"])
            data["Description"].append(" ".join(pj[cfg.OBSERVATIONS][obs_id]["description"].splitlines()))
            data["Observation type"].append(pj[cfg.OBSERVATIONS][obs_id]["type"])

            data["Observation interval start"].append(pj[cfg.OBSERVATIONS][obs_id].get(cfg.OBSERVATION_TIME_INTERVAL, [None, None])[0])
            data["Observation interval stop"].append(pj[cfg.OBSERVATIONS][obs_id].get(cfg.OBSERVATION_TIME_INTERVAL, [None, None])[1])

            source, media_duration, fps = event_source_info(pj[cfg.OBSERVATIONS][obs_id], event[0])
            data["Source"].append(source)
            # data["Time offset (s)"].append(pj["observations"][obs_id]["time offset"])
            # data["Coding duration"].append("")
            data["Media duration (s)"].append(media_duration)
            data["FPS (frame/s)"].append(fps)

            for indep_var in indep_variables:
                data[f"independent variable '{indep_var}'"].append(
                    pj[cfg.OBSERVATIONS][obs_id][cfg.INDEPENDENT_VARIABLES].get(indep_var, None)
                )

            data["Subject"].append(event[cfg.EVENT_SUBJECT_FIELD_IDX] if event[cfg.EVENT_SUBJECT_FIELD_IDX] != "" else cfg.NO_FOCAL_SUBJECT)
            data["Observation duration by subject by observation"].append(-1)
            data["Behavior"].append(event[2])
            data["Behavioral category"].append(behavioral_category[event[2]])

            count_set = 0
            for modifier_set in all_modifier_sets:
                if event[2] == modifier_set[0]:
                    try:
                        data[modifier_set].append(event[3].split("|")[count_set])
                    except Exception:
                        return f"Modifier error for {event[2]} in observation {obs_id}", pd.DataFrame()
                    count_set += 1
                else:
                    data[modifier_set].append(math.nan)

            data["Behavior type"].append(cfg.STATE_EVENT if event[2] in state_behaviors else cfg.POINT_EVENT)
            data["Start (s)"].append(float(event[0]))
            if event[2] in state_behaviors:
                # search stop
                # print(f"==> {idx_event=} {event[1:4]=}")
                for idx_event2, event2 in enumerate(pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS][idx_event + 1 :], start=idx_event + 1):
                    # print(f"{idx_event2=} {event2[1:4]=}")
                    if event2[1:4] == event[1:4]:
                        # print("found")
                        stop_event_idx.add(idx_event2)
                        data["Stop (s)"].append(float(event2[0]))
                        data["Duration (s)"].append(float(event2[0] - event[0]))
                        data["Comment start"].append(event[4])
                        data["Comment stop"].append(event2[4])
                        break
                else:
                    return f"Some events are not paired in {obs_id}", pd.DataFrame()

            else:  # point
                data["Stop (s)"].append(float(event[0]))
                data["Duration (s)"].append(math.nan)
                data["Comment start"].append(event[4])
                data["Comment stop"].append(event[4])

    # Set the display option to show all rows and columns
    pd.set_option("display.max_rows", None)
    pd.set_option("display.max_columns", None)

    pd.DataFrame(data).info()

    return "", pd.DataFrame(data)


def _norm_filename(raw_path: str) -> str:
    return unicodedata.normalize("NFC", PurePosixPath(raw_path.replace("\\", "/")).name).casefold()


def _norm_path_parts(raw_path: str | Path) -> tuple[str, ...]:
    return tuple(
        unicodedata.normalize("NFC", p).casefold()
        for p in PurePosixPath(str(raw_path).replace("\\", "/")).parts
        if p not in ("", "/")
    )


def _suffix_match_len(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    n = 0
    for pa, pb in zip(reversed(a), reversed(b), strict=False):
        if pa != pb:
            break
        n += 1
    return n


def _pick_relink_candidate(raw_path: str, candidates: list[Path]) -> Path | None:
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    old_parts = _norm_path_parts(raw_path)
    scored = [(_suffix_match_len(old_parts, _norm_path_parts(c)), c) for c in candidates]
    best = max(s for s, _ in scored)
    winners = [c for s, c in scored if s == best]
    return winners[0] if len(winners) == 1 else None


def _canon_media_path(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path_str)))


def relink_missing_media(
    project: dict, project_file_name: str = "", search_dirs: Sequence[str | Path] | str | Path | None = None, *, max_depth: int = 4
) -> dict[str, list[dict[str, str]]]:
    """Relink missing observation media paths using cross-platform separators and NFC/NFD basename matching."""
    if search_dirs is None:
        roots = [Path(project_file_name).parent] if project_file_name else []
    else:
        roots = [Path(search_dirs)] if isinstance(search_dirs, (str, Path)) else [Path(d) for d in search_dirs]

    by_name: dict[str, list[Path]] = {}
    seen_candidates: set[str] = set()
    for root in (r for r in roots if r.is_dir()):
        base_depth = len(root.parts)
        for cur_dir, subdirs, files in os.walk(root):
            cur_path = Path(cur_dir)
            subdirs.sort()
            if len(cur_path.parts) - base_depth >= max_depth:
                subdirs[:] = []
            for fname in sorted(files):
                cand = cur_path / fname
                cand_key = str(cand)
                if cand_key not in seen_candidates:
                    seen_candidates.add(cand_key)
                    by_name.setdefault(_norm_filename(fname), []).append(cand)

    relinked, still_missing = [], []
    for obs_id, obs in project.get(cfg.OBSERVATIONS, {}).items():
        if obs.get(cfg.TYPE) != cfg.MEDIA or not isinstance(obs.get(cfg.FILE), dict):
            continue
        missing_slots: list[tuple[str, list, int, str]] = []
        blocked_raw: set[str] = set()
        blocked_canon: set[str] = set()
        for player_id, file_list in obs[cfg.FILE].items():
            if not isinstance(file_list, list):
                continue
            for i, raw_path in enumerate(file_list):
                if not raw_path:
                    continue
                if resolved := full_path(raw_path, project_file_name):
                    blocked_raw.add(raw_path)
                    blocked_canon.add(_canon_media_path(resolved))
                else:
                    missing_slots.append((str(player_id), file_list, i, raw_path))
        missing_raw_set = {slot[3] for slot in missing_slots}
        if isinstance(obs.get(cfg.MEDIA_INFO), dict):
            for sub_val in obs[cfg.MEDIA_INFO].values():
                if isinstance(sub_val, dict):
                    for k in sub_val:
                        if k not in missing_raw_set:
                            blocked_raw.add(k)
                            if res_k := full_path(k, project_file_name):
                                blocked_canon.add(_canon_media_path(res_k))
                            elif os.path.isabs(k):
                                blocked_canon.add(_canon_media_path(k))
        proposed: dict[str, str] = {}
        target_claims: dict[str, list[str]] = {}
        for old_p in dict.fromkeys(slot[3] for slot in missing_slots):
            match = _pick_relink_candidate(old_p, by_name.get(_norm_filename(old_p), []))
            if match is not None and (new_p := str(match)) not in blocked_raw and _canon_media_path(new_p) not in blocked_canon:
                proposed[old_p] = new_p
                target_claims.setdefault(new_p, []).append(old_p)
        replacements: dict[str, str] = {}
        for new_p, claimants in target_claims.items():
            if len(claimants) == 1:
                replacements[claimants[0]] = new_p
            else:
                new_parts = _norm_path_parts(new_p)
                scored = [(_suffix_match_len(_norm_path_parts(old_p), new_parts), old_p) for old_p in claimants]
                best = max(s for s, _ in scored)
                winners = [old_p for s, old_p in scored if s == best]
                if len(winners) == 1:
                    replacements[winners[0]] = new_p
        for player_id, file_list, i, raw_path in missing_slots:
            if (match_str := replacements.get(raw_path)) is not None:
                file_list[i] = match_str
                relinked.append({"obs_id": obs_id, "player": player_id, "old_path": raw_path, "new_path": match_str})
            else:
                still_missing.append({"obs_id": obs_id, "player": player_id, "path": raw_path})
        if replacements and isinstance(obs.get(cfg.MEDIA_INFO), dict):
            for info_key, sub_val in list(obs[cfg.MEDIA_INFO].items()):
                if isinstance(sub_val, dict):
                    obs[cfg.MEDIA_INFO][info_key] = {replacements.get(k, k): v for k, v in sub_val.items()}
    return {"relinked": relinked, "still_missing": still_missing}
