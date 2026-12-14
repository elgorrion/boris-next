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

import logging
import pathlib as pl
import re
from bisect import bisect_right
from decimal import Decimal as dec

from . import config as cfg
from . import dialog, event_operations, event_store, event_undo, select_modifiers
from . import utilities as util

logger = logging.getLogger(__name__)


def write_event(self, event: dict, mem_time: dec) -> int:
    """
    add event from pressed key to observation
    offset is added to event time
    ask for modifiers if configured
    load events in tableview
    scroll to active event

    Args:
        event (dict): event parameters
        memTime (Decimal): time

    """

    logger.debug(f"write event - event: {event}  memtime: {mem_time}")

    if event is None:
        return 1

    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.LIVE:
        # live observation finished (end of time interval reached)
        if not self.liveObservationStarted and mem_time.is_nan():
            _ = dialog.MessageDialog(
                cfg.programName,
                (
                    "The live observation is finished.<br>"
                    "The observation interval is "
                    f"{self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.OBSERVATION_TIME_INTERVAL, [0, 0])[0]} - "
                    f"{self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.OBSERVATION_TIME_INTERVAL, [0, 0])[1]}"
                ),
                (cfg.OK,),
            )
            return 1

        if mem_time < self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.OBSERVATION_TIME_INTERVAL, [0, 0])[0]:
            _ = dialog.MessageDialog(
                cfg.programName,
                (
                    "The live observation has not began.<br>"
                    "The observation interval is "
                    f"{self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.OBSERVATION_TIME_INTERVAL, [0, 0])[0]} - "
                    f"{self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.OBSERVATION_TIME_INTERVAL, [0, 0])[1]}"
                ),
                (cfg.OK,),
            )
            return 1

    editing_event = "row" in event

    # add time offset if not from editing
    if not editing_event:
        # add offset
        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.MEDIA, cfg.LIVE):
            mem_time += dec(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TIME_OFFSET]).quantize(dec(".001"))

        # add media creation time
        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.MEDIA):
            if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.MEDIA_CREATION_DATE_AS_OFFSET, False):
                media_file_name = self.dw_player[0].player.playlist[self.dw_player[0].player.playlist_pos]["filename"]

                logger.debug(f"{media_file_name=}")

                media_file_name_posix = pl.Path(media_file_name).as_posix()

                logger.debug(f"{media_file_name_posix=}")

                # add media creation date/time

                mem_time += dec(
                    self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.MEDIA_CREATION_TIME][media_file_name_posix]
                )

    # check if time > 2**31 - 1 (2147483647)
    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.MEDIA, cfg.VIEWER_MEDIA, cfg.LIVE, cfg.VIEWER_LIVE):
        if (not mem_time.is_nan()) and ((mem_time < -2147483647) or (mem_time > 2147483647)):
            _ = dialog.MessageDialog(
                cfg.programName,
                (f"The timestamp must be between -2147483647 and 2147483647.<br>The current timestamp is {mem_time}"),
                (cfg.OK,),
            )
            return 1

    # remove key code from modifiers
    subject = event.get(cfg.SUBJECT, self.currentSubject)
    comment = event.get(cfg.COMMENT, "")

    if self.playerType in (cfg.IMAGES, cfg.VIEWER_IMAGES):
        image_idx = event.get(cfg.IMAGE_INDEX, "")
        image_path = event.get(cfg.IMAGE_PATH, "")
        # check if pictures dir is relative
        if str(pl.Path(image_path).parent) not in self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.DIRECTORIES_LIST, []):
            image_path = str(pl.Path(image_path).relative_to(pl.Path(self.projectFileName).parent))

    if self.playerType in (cfg.MEDIA, cfg.VIEWER_MEDIA):
        frame_idx = event.get(cfg.FRAME_INDEX, cfg.NA)

    # check if a same event is already in events list (time, subject, code)

    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.MEDIA, cfg.LIVE):
        # adding event
        if (not editing_event) and self.checkSameEvent(
            self.observationId,
            mem_time,
            subject,
            event[cfg.BEHAVIOR_CODE],
        ):
            _ = dialog.MessageDialog(cfg.programName, "The same event already exists (same time, behavior code and subject).", (cfg.OK,))
            return 1

        # modifying event and time was changed
        if editing_event and mem_time != self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][event["row"]][0]:
            if self.checkSameEvent(
                self.observationId,
                mem_time,
                subject,
                event[cfg.BEHAVIOR_CODE],
            ):
                _ = dialog.MessageDialog(
                    cfg.programName,
                    "The same event already exists (same time, behavior code and subject).",
                    [cfg.OK],
                )
                return 1

    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
        # adding event
        if (not editing_event) and self.checkSameEvent(
            self.observationId,
            image_idx,
            subject,
            event[cfg.BEHAVIOR_CODE],
        ):
            _ = dialog.MessageDialog(
                cfg.programName,
                "The same event already exists (same image index, behavior code and subject).",
                [cfg.OK],
            )
            return 1

        # modifying event and time was changed
        if (
            editing_event
            and image_idx
            != self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][event["row"]][cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_INDEX]]
        ):
            if self.checkSameEvent(
                self.observationId,
                image_idx,
                subject,
                event[cfg.BEHAVIOR_CODE],
            ):
                _ = dialog.MessageDialog(
                    cfg.programName,
                    "The same event already exists (same image index, behavior code and subject).",
                    (cfg.OK,),
                )
                return 1

    # extract State events
    state_behaviors_codes = util.state_behavior_codes(self.pj[cfg.ETHOGRAM])

    # index of current subject
    # subject_idx = self.subject_name_index[self.currentSubject] if self.currentSubject else ""

    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.LIVE, cfg.MEDIA):
        position = mem_time
    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
        position = dec(image_idx)  # decimal to pass to util.get_current_states_modifiers_by_subject

    current_states: dict = util.get_current_states_modifiers_by_subject(
        state_behaviors_codes,
        self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS],
        dict(self.pj[cfg.SUBJECTS], **{"": {"name": ""}}),
        position,
        include_modifiers=False,
    )

    # check if ask modifiers at stop is enabled
    flag_ask_at_stop = False
    if event["type"] == cfg.STATE_EVENT:
        for idx in event[cfg.MODIFIERS]:
            if event[cfg.MODIFIERS][idx].get("ask at stop", False):
                flag_ask_at_stop = True
                break

    flag_ask_modifier = False
    if flag_ask_at_stop:
        # TODO: check if new event is a STOP one

        idx_subject: str = ""
        for idx in current_states:
            if idx in self.pj[cfg.SUBJECTS] and self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_NAME] == self.currentSubject:
                idx_subject = idx
                break

        if event[cfg.BEHAVIOR_CODE] in current_states[idx_subject]:
            flag_ask_modifier = True
    else:
        flag_ask_modifier = True

    if flag_ask_modifier:
        if "from map" in event:  # modifiers only for behaviors without coding map
            modifier_str = event["from map"]
        else:
            # check if event has modifiers
            modifier_str: str = ""

            if event[cfg.MODIFIERS]:
                selected_modifiers: dict = {}
                modifiers_external_data: dict = {}
                # check if modifiers are from external data
                for idx in event[cfg.MODIFIERS]:
                    if event[cfg.MODIFIERS][idx]["type"] == cfg.EXTERNAL_DATA_MODIFIER:
                        if editing_event:
                            original_modifiers_list = event.get("original_modifiers", "").split("|")
                            modifiers_external_data[idx] = dict(event[cfg.MODIFIERS][idx])
                            modifiers_external_data[idx]["selected"] = original_modifiers_list[int(idx)]

                        else:  # no edit
                            for idx2 in self.plot_data:
                                if self.plot_data[idx2].y_label.upper() == event[cfg.MODIFIERS][idx]["name"].upper():
                                    modifiers_external_data[idx] = dict(event[cfg.MODIFIERS][idx])
                                    modifiers_external_data[idx]["selected"] = self.plot_data[idx2].lb_value.text()

                # check if modifiers are in single, multiple or numeric
                if [x for x in event[cfg.MODIFIERS] if event[cfg.MODIFIERS][x]["type"] != cfg.EXTERNAL_DATA_MODIFIER]:
                    # pause media
                    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.MEDIA):
                        if self.playerType == cfg.MEDIA:
                            if self.dw_player[0].player.pause:
                                memState = cfg.PAUSED
                            elif self.dw_player[0].player.time_pos is not None:
                                memState = cfg.PLAYING
                            else:
                                memState = cfg.STOPPED
                            if memState == cfg.PLAYING:
                                self.pause_video()

                    # check if editing (original_modifiers key)
                    currentModifiers = event.get("original_modifiers", "")

                    modifiers_selector = select_modifiers.ModifiersList(
                        event[cfg.BEHAVIOR_CODE], eval(str(event[cfg.MODIFIERS])), currentModifiers
                    )

                    r = modifiers_selector.exec_()
                    if r:
                        selected_modifiers = modifiers_selector.get_modifiers()

                    # restart media
                    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
                        if self.playerType == cfg.MEDIA:
                            if memState == cfg.PLAYING:
                                self.play_video()
                    if not r:  # cancel button pressed
                        return

                all_modifiers = {**selected_modifiers, **modifiers_external_data}

                modifier_str: str = ""
                for idx in util.sorted_keys(all_modifiers):
                    if modifier_str:
                        modifier_str += "|"
                    if all_modifiers[idx]["type"] in (cfg.SINGLE_SELECTION, cfg.MULTI_SELECTION):
                        modifier_str += ",".join(all_modifiers[idx].get("selected", ""))
                    if all_modifiers[idx]["type"] in (cfg.NUMERIC_MODIFIER, cfg.EXTERNAL_DATA_MODIFIER):
                        modifier_str += all_modifiers[idx].get("selected", "NA")

        modifier_str = re.sub(r" \(.*\)", "", modifier_str)
    else:  # do not ask modifier
        modifier_str = ""

    undo_desc = "last event edition" if editing_event else "last event insertion"
    if not event_undo.has_undo_stack(self):
        event_operations.fill_events_undo_list(self, f"Undo {undo_desc}")

    store = event_store.for_window(self)

    with event_undo.capture_deltas(self, store, undo_desc):
        if not editing_event:
            if self.currentSubject:
                csj: list = []  # list of current state for the current subject
                for idx, subj_states in current_states.items():
                    if idx in self.pj[cfg.SUBJECTS] and self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_NAME] == self.currentSubject:
                        csj = subj_states
                        break
            else:  # no focal subject
                csj = current_states.get("", [])

            logger.debug(f"{csj=}")

            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.LIVE, cfg.MEDIA):
                check_index = cfg.PJ_OBS_FIELDS[self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]][cfg.TIME]
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
                check_index = cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_INDEX]

            excluded_set = set(event[cfg.EXCLUDED].split(",")) if event[cfg.EXCLUDED] else set()
            need_cm = {cs for cs in csj if cs == event[cfg.BEHAVIOR_CODE] or cs in excluded_set}
            cm: dict = {}  # modifiers for current behaviors
            if need_cm:
                events_seq = store.events
                if store._index_valid and store._state_sorted and store._state_key_col == check_index:
                    hi = bisect_right(store._state_keys, position)
                    pending = set(need_cm)
                    for i in range(hi - 1, -1, -1):
                        ev = events_seq[i]
                        if ev[cfg.EVENT_SUBJECT_FIELD_IDX] == self.currentSubject and ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] in pending:
                            code = ev[cfg.EVENT_BEHAVIOR_FIELD_IDX]
                            cm[code] = ev[cfg.EVENT_MODIFIER_FIELD_IDX]
                            pending.remove(code)
                            if not pending:
                                break
                else:
                    for cs in need_cm:
                        for ev in events_seq:
                            if ev[check_index] > position:
                                break
                            if ev[cfg.EVENT_SUBJECT_FIELD_IDX] == self.currentSubject and ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] == cs:
                                cm[cs] = ev[cfg.EVENT_MODIFIER_FIELD_IDX]

            if flag_ask_at_stop and event[cfg.BEHAVIOR_CODE] in csj:
                # set modifier to START behavior
                mem_idx = -1
                for idx, e in enumerate(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS]):
                    if e[0] >= mem_time:
                        break
                    # same behavior, same subject and modifier(s) not set
                    if e[2] == event[cfg.BEHAVIOR_CODE] and e[1] == self.currentSubject and e[3] == "":
                        mem_idx = idx
                if mem_idx != -1:
                    updated_start = list(store.events[mem_idx])
                    updated_start[3] = modifier_str
                    store.replace(mem_idx, updated_start)
                    csj.remove(event[cfg.BEHAVIOR_CODE])

            for cs in csj:
                # close state if same state without modifier
                if (
                    self.config_param["close_the_same_current_event"]
                    and (event[cfg.BEHAVIOR_CODE] == cs)
                    and modifier_str.replace("None", "").replace("|", "") == ""
                ):
                    modifier_str = cm[cs]
                    continue

                if (event[cfg.EXCLUDED] and cs in excluded_set) or (
                    event[cfg.BEHAVIOR_CODE] == cs and cm[cs] != modifier_str
                ):
                    # check if behavior to stop is a 'ask modifier at stop'
                    behavior_to_stop = [
                        self.pj[cfg.ETHOGRAM][x]
                        for x in self.pj[cfg.ETHOGRAM]
                        if self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] == cs
                        and self.pj[cfg.ETHOGRAM][x]["type"] in (cfg.STATE_EVENT, cfg.STATE_EVENT_WITH_CODING_MAP)
                    ]
                    if behavior_to_stop:
                        behavior_to_stop = behavior_to_stop[0]

                        flag_behavior_ask_at_stop = False
                        for idx in behavior_to_stop[cfg.MODIFIERS]:
                            if behavior_to_stop[cfg.MODIFIERS][idx].get("ask at stop", False):
                                flag_behavior_ask_at_stop = True
                                break
                        if flag_behavior_ask_at_stop:
                            modifiers_selector = select_modifiers.ModifiersList(
                                behavior_to_stop[cfg.BEHAVIOR_CODE],
                                eval(str(behavior_to_stop[cfg.MODIFIERS])),
                                currentModifier="",
                            )

                            r = modifiers_selector.exec_()
                            if not r:
                                return
                            selected_modifiers = modifiers_selector.get_modifiers()

                            behavior_to_stop_modifier_str: str = ""
                            for idx in util.sorted_keys(selected_modifiers):
                                if behavior_to_stop_modifier_str:
                                    behavior_to_stop_modifier_str += "|"
                                if selected_modifiers[idx]["type"] in (cfg.SINGLE_SELECTION, cfg.MULTI_SELECTION):
                                    behavior_to_stop_modifier_str += ",".join(selected_modifiers[idx].get("selected", ""))
                                if selected_modifiers[idx]["type"] in (cfg.NUMERIC_MODIFIER, cfg.EXTERNAL_DATA_MODIFIER):
                                    behavior_to_stop_modifier_str += selected_modifiers[idx].get("selected", "NA")

                            # set the start modifier
                            mem_idx = -1
                            for idx, e in enumerate(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS]):
                                if e[0] >= mem_time - dec("0.001"):
                                    break
                                if e[2] == behavior_to_stop[cfg.BEHAVIOR_CODE] and e[1] == self.currentSubject and e[3] == "":
                                    mem_idx = idx
                            if mem_idx != -1:
                                updated_start = list(store.events[mem_idx])
                                updated_start[3] = behavior_to_stop_modifier_str
                                store.replace(mem_idx, updated_start)
                        else:
                            behavior_to_stop_modifier_str = cm[cs]

                    # add excluded state event to observations (= STOP them)
                    obs_type = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]
                    if obs_type == cfg.IMAGES:
                        store.insert(
                            [mem_time, self.currentSubject, cs, behavior_to_stop_modifier_str, "", image_idx, image_path],
                            keep_sorted=True,
                        )
                    elif obs_type in (cfg.LIVE, cfg.MEDIA):
                        stop_row = [mem_time - dec("0.001"), self.currentSubject, cs, behavior_to_stop_modifier_str, ""]
                        if obs_type == cfg.MEDIA:
                            stop_row.append(cfg.NA)
                        store.insert(stop_row, keep_sorted=True)

        # add event to pj
        obs_type = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]
        new_row = [mem_time, subject, event[cfg.BEHAVIOR_CODE], modifier_str, comment]
        if obs_type == cfg.MEDIA:
            new_row.append(frame_idx)
        elif obs_type == cfg.IMAGES:
            new_row.extend((image_idx, image_path))
        old_row_idx, was_pos_sorted = (event["row"] if editing_event else -1), store._pos_sorted
        selected_src: list[int] = []
        if editing_event and (tv := getattr(self, "tv_events", None)) is not None and (sel := tv.selectionModel()) is not None:
            selected_src = self.selected_event_indices() if hasattr(self, "selected_event_indices") else sorted({i.row() for i in sel.selectedIndexes()})
        other_refs = [] if was_pos_sorted else [store.events[s] for s in selected_src if s != old_row_idx and 0 <= s < len(store.events)]
        if obs_type in (cfg.MEDIA, cfg.LIVE, cfg.IMAGES):
            if editing_event:
                event["row"] = store.replace(old_row_idx, new_row, keep_sorted=True)
            else:
                store.insert(new_row, keep_sorted=True)

    # reload all events in tw
    self.load_tw_events(self.observationId)

    event_undo.mark_undoable_change(self)

    if editing_event:
        new_idx = event["row"]
        if selected_src and (new_idx != old_row_idx or not was_pos_sorted) and (tv := getattr(self, "tv_events", None)) is not None and (sel := tv.selectionModel()) is not None and (model := tv.model()) is not None:
            from PySide6.QtCore import QItemSelection, QItemSelectionModel

            if was_pos_sorted:
                remapped = [
                    new_idx if s == old_row_idx else (s - 1 if old_row_idx < s <= new_idx else (s + 1 if new_idx <= s < old_row_idx else s))
                    for s in selected_src
                ]
            else:
                other_ids = {id(r) for r in other_refs}
                remapped = [i for i, r in enumerate(store.events) if id(r) in other_ids] + ([new_idx] if old_row_idx in selected_src else [])
            selection, last_col = QItemSelection(), max(0, model.columnCount() - 1)
            for src_idx in sorted(set(remapped)):
                tv_row = self.map_event_idx_to_tv_row(src_idx) if hasattr(self, "map_event_idx_to_tv_row") else src_idx
                if tv_row >= 0:
                    selection.select(model.index(tv_row, 0), model.index(tv_row, last_col))
            if not selection.isEmpty():
                sel.select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)
    else:
        ct = self.getLaps() if getattr(self, "tv_events", None) is not None else None
        if ct is None or (
            isinstance(ct, dec)
            and not ct.is_nan()
            and isinstance(mem_time, dec)
            and not mem_time.is_nan()
            and abs(mem_time - (ct + dec(self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.TIME_OFFSET, 0)))) <= dec("1.0")
        ):
            self.get_events_current_row()

    # index of current subject selected by observer
    subject_idx = self.subject_name_index[self.currentSubject] if self.currentSubject else ""

    self.currentStates = util.get_current_states_modifiers_by_subject(
        self.state_behaviors_codes,
        self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS],
        dict(self.pj[cfg.SUBJECTS], **{"": {"name": ""}}),
        self.getLaps(),
        include_modifiers=True,
    )

    self.lbCurrentStates.setText(f"Observed behaviors: {', '.join(self.currentStates[subject_idx])}")
    # show current states in subjects table
    self.show_current_states_in_subjects_table()

    return 0
