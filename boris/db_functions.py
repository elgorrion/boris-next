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

import contextlib
import logging
import math
import sqlite3

from . import config as cfg
from . import event_operations, project_functions

logger = logging.getLogger(__name__)


def load_events_in_db(
    pj: dict,
    selected_subjects: list,
    selected_observations: list,
    selected_behaviors: list,
    time_interval: str = cfg.TIME_FULL_OBS,
):
    """
    populate a memory sqlite database with events from selected_observations,
    selected_subjects and selected_behaviors
    include modifiers

    Args:
        pj (dict): project dictionary
        selected_observations (list):
        selected_subjects (list):
        selected_behaviors (list):
        time_interval (str): time interval for loading events (cfg.TIME_FULL_OBS / TIME_cfg.EVENTS / TIME_ARBITRARY_INTERVAL)

    Returns:
        database cursor:

    """

    # selected behaviors defined as state event
    state_behaviors_codes = [
        pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE]
        for x in pj[cfg.ETHOGRAM]
        if cfg.STATE in pj[cfg.ETHOGRAM][x][cfg.TYPE].upper() and pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] in selected_behaviors
    ]

    db = sqlite3.connect(":memory:", isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        cursor = db.cursor()
        cursor.execute(
            "CREATE TABLE events (observation TEXT, subject TEXT, code TEXT, type TEXT, "
            "modifiers TEXT, occurence FLOAT, comment TEXT, image_index INTEGER, image_path TEXT)"
        )
        for col in ("observation", "subject", "code", "modifiers"):
            cursor.execute(f"CREATE INDEX {col}_idx ON events({col})")

        for subject_to_analyze in selected_subjects:
            for obs_id in selected_observations:
                obs = pj[cfg.OBSERVATIONS][obs_id]
                obs_type = obs[cfg.TYPE]
                for event in obs[cfg.EVENTS]:
                    if event[cfg.EVENT_BEHAVIOR_FIELD_IDX] not in selected_behaviors:
                        continue
                    ev_subj = event[cfg.EVENT_SUBJECT_FIELD_IDX]
                    if not ((subject_to_analyze == cfg.NO_FOCAL_SUBJECT and ev_subj == "") or ev_subj == subject_to_analyze):
                        continue
                    subj_val = cfg.NO_FOCAL_SUBJECT if ev_subj == "" else ev_subj
                    ev_code = event[cfg.EVENT_BEHAVIOR_FIELD_IDX]
                    ev_type = cfg.STATE if ev_code in state_behaviors_codes else cfg.POINT
                    ev_time = float(event[cfg.EVENT_TIME_FIELD_IDX]) if not math.isnan(event[cfg.EVENT_TIME_FIELD_IDX]) else None
                    if obs_type in (cfg.MEDIA, cfg.LIVE):
                        cursor.execute(
                            "INSERT INTO events (observation, subject, code, type, modifiers, occurence, comment, image_index) VALUES (?,?,?,?,?,?,?,?)",
                            (
                                obs_id,
                                subj_val,
                                ev_code,
                                ev_type,
                                event[cfg.EVENT_MODIFIER_FIELD_IDX],
                                ev_time,
                                event[cfg.EVENT_COMMENT_FIELD_IDX],
                                event_operations.read_event_field(event, obs_type, cfg.FRAME_INDEX),
                            ),
                        )
                    elif obs_type == cfg.IMAGES:
                        cursor.execute(
                            "INSERT INTO events (observation, subject, code, type, modifiers, occurence, comment, image_index, image_path) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (
                                obs_id,
                                subj_val,
                                ev_code,
                                ev_type,
                                event[cfg.EVENT_MODIFIER_FIELD_IDX],
                                ev_time,
                                event[cfg.EVENT_COMMENT_FIELD_IDX],
                                event[cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_INDEX]],
                                event[cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_PATH]],
                            ),
                        )
        db.commit()
    except Exception:
        db.close()
        raise
    return cursor


def load_aggregated_events_in_db(
    pj: dict, selected_subjects: list, selected_observations: list, selected_behaviors: list
) -> tuple[bool, str, sqlite3.Connection | None]:
    """
    populate a memory sqlite database with aggregated events from selected_observations, selected_subjects and selected_behaviors

    Args:
        pj (dict): project dictionary
        selected_observations (list):
        selected_subjects (list):
        selected_behaviors (list):

    Returns:
        bool: True if OK else False
        str: error message
        database connector: db connector if bool True else None

    """

    logger.debug("function: load_aggregated_events_in_db")

    # if no observation selected select all
    if not selected_observations:
        selected_observations = sorted([x for x in pj[cfg.OBSERVATIONS]])

    # if no subject selected select all
    if not selected_subjects:
        selected_subjects = sorted([pj[cfg.SUBJECTS][x][cfg.SUBJECT_NAME] for x in pj[cfg.SUBJECTS]] + [cfg.NO_FOCAL_SUBJECT])

    # if no behavior selected select all
    if not selected_behaviors:
        selected_behaviors = sorted([pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] for x in pj[cfg.ETHOGRAM]])

    # check if state events are paired
    out: str = ""
    for obs_id in selected_observations:
        r, msg = project_functions.check_state_events_obs(obs_id, pj[cfg.ETHOGRAM], pj[cfg.OBSERVATIONS][obs_id], cfg.HHMMSS)
        if not r:
            out += f"Observation: <strong>{obs_id}</strong><br>{msg}<br>"
    if out:
        return False, out, None

    # selected behaviors defined as state event
    state_behaviors_codes = [
        pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE]
        for x in pj[cfg.ETHOGRAM]
        if cfg.STATE in pj[cfg.ETHOGRAM][x][cfg.TYPE].upper() and pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] in selected_behaviors
    ]

    # selected behaviors defined as point event
    point_behaviors_codes = [
        pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE]
        for x in pj[cfg.ETHOGRAM]
        if cfg.POINT in pj[cfg.ETHOGRAM][x][cfg.TYPE].upper() and pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] in selected_behaviors
    ]

    db = sqlite3.connect(":memory:")
    try:
        db.row_factory = sqlite3.Row
        cursor2 = db.cursor()
        cursor2.execute(
            "CREATE TABLE aggregated_events (id INTEGER PRIMARY KEY ASC, observation TEXT, subject TEXT, behavior TEXT, "
            "type TEXT, modifiers TEXT, start FLOAT, stop FLOAT, comment TEXT, comment_stop TEXT, "
            "image_index_start INTEGER, image_index_stop INTEGER, image_path_start TEXT, image_path_stop TEXT)"
        )
        for col in ("observation", "subject", "behavior", "modifiers"):
            cursor2.execute(f"CREATE INDEX {col}_idx ON aggregated_events({col})")

        insert_sql = (
            "INSERT INTO aggregated_events (observation, subject, behavior, type, modifiers, start, stop, comment, "
            "comment_stop, image_index_start, image_index_stop, image_path_start, image_path_stop) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )

        for obs_id in selected_observations:
            cursor1 = load_events_in_db(pj, selected_subjects, [obs_id], selected_behaviors)
            with contextlib.closing(cursor1.connection):
                for subject in selected_subjects:
                    for behavior in selected_behaviors:
                        cursor1.execute(
                            "SELECT DISTINCT modifiers FROM events WHERE subject=? AND code=? ORDER BY modifiers",
                            (subject, behavior),
                        )
                        for distinct_modifiers in [x[0] for x in cursor1.fetchall()]:
                            cursor1.execute(
                                "SELECT occurence, comment, image_index, image_path FROM events "
                                "WHERE subject = ? AND code = ? AND modifiers = ? ORDER by occurence",
                                (subject, behavior, distinct_modifiers),
                            )
                            rows = list(cursor1.fetchall())
                            for idx, row in enumerate(rows):
                                if behavior in point_behaviors_codes:
                                    cursor2.execute(
                                        insert_sql,
                                        (
                                            obs_id, subject, behavior, cfg.POINT, distinct_modifiers,
                                            row["occurence"], row["occurence"], row["comment"], "",
                                            row["image_index"], row["image_index"], row["image_path"], row["image_path"],
                                        ),
                                    )
                                if behavior in state_behaviors_codes and idx % 2 == 0:
                                    nxt = rows[idx + 1]
                                    cursor2.execute(
                                        insert_sql,
                                        (
                                            obs_id, subject, behavior, cfg.STATE, distinct_modifiers,
                                            row["occurence"], nxt["occurence"], row["comment"], nxt["comment"],
                                            row["image_index"], nxt["image_index"], row["image_path"], nxt["image_path"],
                                        ),
                                    )
        db.commit()
    except Exception:
        db.close()
        raise

    return True, "", db
