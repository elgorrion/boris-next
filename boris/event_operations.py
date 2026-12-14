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

import copy
import logging
import time
from decimal import ROUND_DOWN, InvalidOperation
from decimal import Decimal as dec

from PySide6.QtCore import Qt, QTime
from PySide6.QtGui import QClipboard
from PySide6.QtWidgets import QAbstractItemView, QApplication, QInputDialog, QLineEdit, QMessageBox

from . import config as cfg
from . import dialog, event_store, event_undo, select_modifiers, select_subj_behav, theme, write_event
from . import utilities as util
from .edit_event import DlgEditEvent, EditSelectedEvents

logger = logging.getLogger(__name__)


def add_event(self):
    """
    manually add event to observation
    """

    if not self.observationId:
        self.no_observation()
        return

    if (
        self.config_param["pause_before_addevent"]
        and self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA
        and self.playerType == cfg.MEDIA
    ):
        memState = self.is_playing()
        if memState:
            self.pause_video()

    if not self.pj[cfg.ETHOGRAM]:
        QMessageBox.warning(self, cfg.programName, "The ethogram is not set!")
        return

    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
        current_time = self.image_idx + 1
    else:
        current_time = self.getLaps()

    editWindow = DlgEditEvent(
        observation_type=self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE],
        time_value=dec("NaN"),
        image_idx=0,
        current_time=current_time,
        time_format=self.config_param["time_format"],
        show_set_current_time=True,
    )
    editWindow.setWindowTitle("Add a new event")

    sortedSubjects = [cfg.NO_FOCAL_SUBJECT] + sorted([self.pj[cfg.SUBJECTS][x][cfg.SUBJECT_NAME] for x in self.pj[cfg.SUBJECTS]])

    editWindow.cobSubject.addItems(sortedSubjects)
    if self.currentSubject:
        editWindow.cobSubject.setCurrentIndex(editWindow.cobSubject.findText(self.currentSubject, Qt.MatchFlag.MatchFixedString))

    sortedCodes = sorted([self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] for x in self.pj[cfg.ETHOGRAM]])

    editWindow.cobCode.addItems(sortedCodes)

    if editWindow.exec_():  # button OK
        # MEDIA / LIVE
        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.MEDIA, cfg.LIVE):
            newTime = editWindow.time_widget.get_time()
            if newTime is None:
                QMessageBox.warning(
                    self,
                    cfg.programName,
                    ("Select a time format"),
                )
                return

            for idx in self.pj[cfg.ETHOGRAM]:
                if self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE] == editWindow.cobCode.currentText():
                    event = self.full_event(idx)

                    event[cfg.SUBJECT] = (
                        "" if editWindow.cobSubject.currentText() == cfg.NO_FOCAL_SUBJECT else editWindow.cobSubject.currentText()
                    )
                    if editWindow.leComment.toPlainText():
                        event[cfg.COMMENT] = editWindow.leComment.toPlainText()

                    # determine the frame index
                    if self.playerType == cfg.MEDIA:
                        mem_time = self.getLaps()
                        if not self.seek_mediaplayer(newTime):
                            time.sleep(0.1)
                            frame_idx = self.get_frame_index()
                            event[cfg.FRAME_INDEX] = frame_idx
                            self.seek_mediaplayer(mem_time)

                    write_event.write_event(self, event, newTime)
                    break

            self.update_realtime_plot(force_plot=True)

        # IMAGES
        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
            new_index = editWindow.sb_image_idx.value()
            if new_index == 0:
                QMessageBox.warning(self, cfg.programName, "The image index cannot be null")
                return

            for idx in self.pj[cfg.ETHOGRAM]:
                if self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE] == editWindow.cobCode.currentText():
                    event = self.full_event(idx)

                    event[cfg.SUBJECT] = (
                        "" if editWindow.cobSubject.currentText() == cfg.NO_FOCAL_SUBJECT else editWindow.cobSubject.currentText()
                    )
                    if editWindow.leComment.toPlainText():
                        event[cfg.COMMENT] = editWindow.leComment.toPlainText()

                    if self.playerType != cfg.VIEWER_IMAGES:
                        event[cfg.IMAGE_PATH] = self.images_list[new_index]
                    else:
                        event[cfg.IMAGE_PATH] = ""

                    event[cfg.IMAGE_INDEX] = new_index

                    time_ = dec("NaN")
                    if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.USE_EXIF_DATE, False):
                        if self.playerType != cfg.VIEWER_IMAGES:
                            exif_date_time = util.extract_exif_DateTimeOriginal(self.images_list[new_index])
                            if exif_date_time != -1:
                                time_ = exif_date_time

                                # check if first value must be substracted
                                if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.SUBSTRACT_FIRST_EXIF_DATE, True):
                                    time_ -= self.image_time_ref

                    elif self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.TIME_LAPSE, 0):
                        time_ = new_index * self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.TIME_LAPSE, 0)

                    write_event.write_event(self, event, dec(time_).quantize(dec("0.001"), rounding=ROUND_DOWN))

                    break

    if (
        self.config_param["pause_before_addevent"]
        and self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA
        and self.playerType == cfg.MEDIA
        and memState
    ):
        self.play_video()


def find_events(self):
    """
    find in events
    """

    self.find_dialog = dialog.FindInEvents()
    # list of rows to find
    self.find_dialog.rowsToFind = set([self.tv_idx2events_idx[item.row()] for item in self.tv_events.selectedIndexes()])
    self.find_dialog.currentIdx = -1
    self.find_dialog.clickSignal.connect(self.click_signal_find_in_events)
    self.find_dialog.setWindowFlags(Qt.WindowType.WindowStaysOnTopHint)
    self.find_dialog.show()


def find_replace_events(self):
    """
    find and replace in events
    """
    fill_events_undo_list(self, "Undo Find/Replace operations")
    self.find_replace_dialog = dialog.FindReplaceEvents()
    self.find_replace_dialog.currentIdx = -1
    self.find_replace_dialog.currentIdx_idx = -1
    # list of rows to find/replace
    self.find_replace_dialog.rowsToFind = set([self.tv_idx2events_idx[item.row()] for item in self.tv_events.selectedIndexes()])
    self.find_replace_dialog.clickSignal.connect(self.click_signal_find_replace_in_events)
    self.find_replace_dialog.setWindowFlags(Qt.WindowType.WindowStaysOnTopHint)
    self.find_replace_dialog.show()


def filter_events(self):
    """
    filter coded events and subjects
    """

    parameters = select_subj_behav.choose_obs_subj_behav_category(
        self,
        selected_observations=[],  # empty selection of observations for selecting all subjects and behaviors
        show_include_modifiers=False,
        show_exclude_non_coded_behaviors=False,
        by_category=False,
    )
    if parameters == {}:
        return

    self.filtered_subjects = parameters[cfg.SELECTED_SUBJECTS][:]
    if cfg.NO_FOCAL_SUBJECT in self.filtered_subjects:
        self.filtered_subjects.append("")
    self.filtered_behaviors = parameters[cfg.SELECTED_BEHAVIORS][:]

    logger.debug(f"self.filtered_behaviors: {self.filtered_behaviors}")

    self.load_tw_events(self.observationId)
    self.dwEvents.setWindowTitle(f"Events for “{self.observationId}” observation (filtered)")


def show_all_events(self) -> None:
    """
    show all events (disable filter)
    """
    self.filtered_subjects = []
    self.filtered_behaviors = []
    self.load_tw_events(self.observationId)
    self.dwEvents.setWindowTitle(f"Events for “{self.observationId}” observation")


def fill_events_undo_list(self, operation_description: str) -> None:
    """Fill the legacy undo queue for stub windows without QUndoStack."""
    if event_undo.has_undo_stack(self):
        return
    self.undo_queue.append(copy.deepcopy(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS]))
    self.undo_description.append(operation_description)
    self.actionUndo.setText(operation_description)
    self.actionUndo.setEnabled(True)
    if len(self.undo_queue) > cfg.MAX_UNDO_QUEUE:
        self.undo_queue.popleft()
        self.undo_description.popleft()


def _refresh_active_states(self) -> None:
    if not getattr(self, "observationId", "") or not hasattr(self, "getLaps") or not hasattr(self, "pj"):
        return
    obs = self.pj.get(cfg.OBSERVATIONS, {}).get(self.observationId)
    if obs is None:
        return
    obs_type = obs.get(cfg.TYPE)
    time_pos = self.getLaps()
    if obs_type in (cfg.IMAGES, cfg.VIEWER_IMAGES) and hasattr(self, "image_idx"):
        if (isinstance(time_pos, dec) and time_pos.is_nan()) or event_store.for_window(self).has_nan_time:
            time_pos = dec(self.image_idx + 1)
    elif obs_type in (cfg.MEDIA, cfg.VIEWER_MEDIA) and isinstance(time_pos, dec) and not time_pos.is_nan():
        time_pos = time_pos + dec(obs.get(cfg.TIME_OFFSET, 0))
    self.currentStates = util.get_current_states_modifiers_by_subject(
        getattr(self, "state_behaviors_codes", []),
        obs[cfg.EVENTS],
        dict(self.pj.get(cfg.SUBJECTS, {}), **{"": {"name": ""}}),
        time_pos,
        include_modifiers=True,
    )
    current_subj = getattr(self, "currentSubject", "")
    subject_idx = getattr(self, "subject_name_index", {}).get(current_subj, "") if current_subj else ""
    if hasattr(self, "lbCurrentStates"):
        self.lbCurrentStates.setText(theme.format_state_badges_html(self.currentStates.get(subject_idx, ()), getattr(self, "_active_theme", None)))
    if hasattr(self, "show_current_states_in_subjects_table"):
        self.show_current_states_in_subjects_table()


def _finish_undo_redo(self, message: str) -> None:
    self.statusbar.showMessage(message, 5000)
    logger.debug(message)
    self.load_tw_events(self.observationId)
    _refresh_active_states(self)
    if hasattr(self, "update_realtime_plot"):
        self.update_realtime_plot(force_plot=True)


def undo_event_operation(self) -> None:
    """Undo operation on event(s)."""
    logger.debug("Undo event operation function")
    if event_undo.has_undo_stack(self):
        stack = self.undo_stack
        if not stack.canUndo():
            self.statusbar.showMessage("The Undo buffer is empty", 5000)
            return
        desc = stack.undoText()
        stack.undo()
        _finish_undo_redo(self, f"Undo {desc}" if desc else "Undo")
        return

    if len(self.undo_queue) == 0:
        self.statusbar.showMessage("The Undo buffer is empty", 5000)
        return
    events = self.undo_queue.pop()
    operation_description = self.undo_description.pop()
    event_store.for_window(self).replace_all(events[:])
    self.project_changed()
    _finish_undo_redo(self, operation_description)
    if not len(self.undo_queue):
        self.actionUndo.setText("Undo")
        self.actionUndo.setEnabled(False)
    else:
        self.actionUndo.setText(self.undo_description[-1])


def redo_event_operation(self) -> None:
    """Redo operation on event(s)."""
    logger.debug("Redo event operation function")
    if not event_undo.has_undo_stack(self) or not self.undo_stack.canRedo():
        self.statusbar.showMessage("The Redo buffer is empty", 5000)
        return
    desc = self.undo_stack.redoText()
    self.undo_stack.redo()
    _finish_undo_redo(self, f"Redo {desc}" if desc else "Redo")


def delete_all_events(self):
    """
    delete all (filtered) events in current observation
    """

    if not self.observationId:
        self.no_observation()
        return

    if not self.tv_idx2events_idx:
        QMessageBox.warning(self, cfg.programName, "No events to delete")
        return

    if (
        dialog.MessageDialog(
            cfg.programName,
            ("Confirm the deletion of all (filtered) events in the current observation?<br>Filters do not apply!"),
            (cfg.YES, cfg.NO),
        )
        == cfg.YES
    ):
        fill_events_undo_list(self, "Undo 'Delete all events'")
        store = event_store.for_window(self)
        with event_undo.capture_deltas(self, store, "'Delete all events'"):
            store.delete_indices(self.tv_idx2events_idx)

        self.update_realtime_plot(force_plot=True)

        event_undo.mark_undoable_change(self)
        self.load_tw_events(self.observationId)


def delete_selected_events(self):
    """
    delete selected events
    """

    if not self.observationId:
        self.no_observation()
        return

    logger.debug("begin function delete_selected_events")

    if not self.tv_events.selectedIndexes():
        QMessageBox.warning(self, cfg.programName, "No event selected!")
    else:
        fill_events_undo_list(self, "Undo 'Delete selected events'")
        rows_to_delete = (
            self.selected_event_indices()
            if hasattr(self, "selected_event_indices")
            else [self.tv_idx2events_idx[row] for row in {item.row() for item in self.tv_events.selectedIndexes()}]
        )
        store = event_store.for_window(self)
        with event_undo.capture_deltas(self, store, "'Delete selected events'"):
            store.delete_indices(rows_to_delete)

        self.update_realtime_plot(force_plot=True)

        event_undo.mark_undoable_change(self)
        self.load_tw_events(self.observationId)


def select_events_between_activated(self):
    """
    select events between a time interval
    """

    def parseTime(txt):
        """
        parse time in string (should be 00:00:00.000 or in seconds)
        """
        if ":" in txt:
            qtime = QTime.fromString(txt, "hh:mm:ss.zzz")

            if qtime.toString():
                timeSeconds = util.time2seconds(qtime.toString("hh:mm:ss.zzz"))
            else:
                return None
        else:
            try:
                timeSeconds = dec(txt)
            except InvalidOperation:
                return None
        return timeSeconds

    if not self.tv_idx2events_idx:
        QMessageBox.warning(self, cfg.programName, "There are no events to select")
        return

    text, ok = QInputDialog.getText(
        self,
        "Select events in time interval",
        "Interval: (example: 12.5-14.7 or 02:45.780-03:15.120)",
        QLineEdit.EchoMode.Normal,
        "",
    )

    if ok and text != "":
        if "-" not in text:
            QMessageBox.critical(self, cfg.programName, "Use minus sign (-) to separate initial value from final value")
            return

        while " " in text:
            text = text.replace(" ", "")

        from_, to_ = text.split("-")[0:2]
        from_sec = parseTime(from_)
        if not from_sec:
            QMessageBox.critical(self, cfg.programName, f"Time value not recognized: {from_}")
            return
        to_sec = parseTime(to_)
        if not to_sec:
            QMessageBox.critical(self, cfg.programName, f"Time value not recognized: {to_}")
            return
        if to_sec < from_sec:
            QMessageBox.critical(self, cfg.programName, "The initial time is greater than the final time")
            return

        self.tv_events.clearSelection()
        self.tv_events.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)

        # for r in range(self.tv_events.rowCount()):
        # for idx, event in enumerate(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS]):
        for tv_idx in range(len(self.tv_idx2events_idx)):
            time = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][self.tv_idx2events_idx[tv_idx]][
                cfg.PJ_OBS_FIELDS[self.playerType][cfg.TIME]
            ]

            if from_sec <= time <= to_sec:
                self.tv_events.selectRow(tv_idx)

        self.tv_events.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)


def add_comment(self):
    """
    add a comment to the selected events
    operation can be undone with Undo
    """
    tvevents_rows_to_edit = set([index.row() for index in self.tv_events.selectionModel().selectedIndexes()])
    if not len(tvevents_rows_to_edit):
        QMessageBox.warning(self, cfg.programName, "No event selected!")
        return

    comment_str: str = ""
    if len(tvevents_rows_to_edit) == 1:
        pj_event_idx = self.tv_idx2events_idx[self.tv_events.selectionModel().selectedIndexes()[0].row()]
        comment_str = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][
            cfg.PJ_OBS_FIELDS[self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]][cfg.COMMENT]
        ]
    else:
        # check if comment is the same in all selected events

        if (
            len(
                set(
                    [
                        self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][self.tv_idx2events_idx[tvevents_row]][
                            cfg.PJ_OBS_FIELDS[self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]][cfg.COMMENT]
                        ]
                        for tvevents_row in tvevents_rows_to_edit
                    ]
                )
            )
            == 1
        ):
            pj_event_idx = self.tv_idx2events_idx[self.tv_events.selectionModel().selectedIndexes()[0].row()]
            comment_str = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][
                cfg.PJ_OBS_FIELDS[self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]][cfg.COMMENT]
            ]

    new_comment, ok = QInputDialog.getText(self, "Add/Edit a comment", "Comment:", text=comment_str)
    if not ok:
        return

    fill_events_undo_list(self, "Undo last comment operation")

    store = event_store.for_window(self)
    comment_col = cfg.PJ_OBS_FIELDS[self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]][cfg.COMMENT]
    with event_undo.capture_deltas(self, store, "last comment operation"):
        for tvevents_row in tvevents_rows_to_edit:
            pj_event_idx = self.tv_idx2events_idx[tvevents_row]
            updated = list(store.events[pj_event_idx])
            updated[comment_col] = new_comment
            store.replace(pj_event_idx, updated)

    # reload all events in tw
    self.load_tw_events(self.observationId)


def edit_selected_events(self):
    """
    edit one or more selected events for subject, behavior and/or comment
    """
    # list of rows to edit

    tvevents_rows_to_edit = set([index.row() for index in self.tv_events.selectionModel().selectedIndexes()])

    if not len(tvevents_rows_to_edit):
        QMessageBox.warning(self, cfg.programName, "No event selected!")

    elif len(tvevents_rows_to_edit) == 1:  # 1 event selected
        edit_event(self)

    else:  # editing of more events
        dialog_window = EditSelectedEvents()
        dialog_window.all_behaviors = sorted([self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] for x in self.pj[cfg.ETHOGRAM]])

        dialog_window.all_subjects = [cfg.NO_FOCAL_SUBJECT] + [
            self.pj[cfg.SUBJECTS][str(k)][cfg.SUBJECT_NAME] for k in sorted([int(x) for x in self.pj[cfg.SUBJECTS].keys()])
        ]

        if dialog_window.exec_():
            fill_events_undo_list(self, "Undo 'Edit selected event(s)'")

            store = event_store.for_window(self)
            tsb_to_edit_set = {self.tv_idx2events_idx[row] for row in tvevents_rows_to_edit}

            behavior_codes: list = []
            modifiers_mem: list = []
            mem_event_idx: list = []
            with event_undo.capture_deltas(self, store, "'Edit selected event(s)'"):
                for idx, event in enumerate(list(store.events)):
                    if idx in tsb_to_edit_set:
                        new_event = list(event)
                        if dialog_window.rbSubject.isChecked():
                            if dialog_window.newText.selectedItems()[0].text() == cfg.NO_FOCAL_SUBJECT:
                                new_event[cfg.EVENT_SUBJECT_FIELD_IDX] = ""
                            else:
                                new_event[cfg.EVENT_SUBJECT_FIELD_IDX] = dialog_window.newText.selectedItems()[0].text()
                        if dialog_window.rbBehavior.isChecked():
                            new_event[cfg.EVENT_BEHAVIOR_FIELD_IDX] = dialog_window.newText.selectedItems()[0].text()
                        if dialog_window.rbComment.isChecked():
                            new_event[cfg.EVENT_COMMENT_FIELD_IDX] = dialog_window.commentText.text()

                        if new_event[cfg.EVENT_BEHAVIOR_FIELD_IDX] not in behavior_codes:
                            behavior_codes.append(new_event[cfg.EVENT_BEHAVIOR_FIELD_IDX])

                        if new_event[cfg.EVENT_MODIFIER_FIELD_IDX] not in modifiers_mem:
                            modifiers_mem.append(new_event[cfg.EVENT_MODIFIER_FIELD_IDX])

                        store.replace(idx, new_event)
                        mem_event_idx.append(idx)
                        self.project_changed()

                # check if behavior is unique for editing modifiers
                if len(behavior_codes) == 1:
                    # get behavior index
                    for idx in self.pj[cfg.ETHOGRAM]:
                        if self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE] == behavior_codes[0]:
                            break
                    else:
                        return

                    event = self.full_event(idx)
                    current_modifier = modifiers_mem[0] if len(modifiers_mem) == 1 else ""

                    modifier_str = ""
                    if event["modifiers"]:
                        modifiers_selector = select_modifiers.ModifiersList(
                            behavior_codes[0], eval(str(event["modifiers"])), current_modifier
                        )
                        if modifiers_selector.exec_():
                            selected_modifiers = modifiers_selector.get_modifiers()
                            for idx1 in util.sorted_keys(selected_modifiers):
                                if modifier_str:
                                    modifier_str += "|"
                                if selected_modifiers[idx1]["type"] in (cfg.SINGLE_SELECTION, cfg.MULTI_SELECTION):
                                    modifier_str += ",".join(selected_modifiers[idx1].get("selected", ""))
                                if selected_modifiers[idx1]["type"] in (cfg.NUMERIC_MODIFIER, cfg.EXTERNAL_DATA_MODIFIER):
                                    modifier_str += selected_modifiers[idx1].get("selected", "NA")

                    # set new modifier
                    for idx in mem_event_idx:
                        updated = list(store.events[idx])
                        updated[cfg.EVENT_MODIFIER_FIELD_IDX] = modifier_str
                        store.replace(idx, updated)

            self.load_tw_events(self.observationId)
            self.update_realtime_plot(force_plot=True)


def edit_event(self):
    """
    edit event corresponding to the selected row in tv_events
    """

    if not self.observationId:
        self.no_observation()
        return

    if not self.tv_events.selectionModel().selectedIndexes():
        QMessageBox.warning(self, cfg.programName, "Select an event to edit")
        return

    if (
        self.config_param["pause_before_addevent"]
        and self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA
        and self.playerType == cfg.MEDIA
    ):
        player_mem_state = self.is_playing()
        if player_mem_state:
            self.pause_video()

    tvevents_row = self.tv_events.selectionModel().selectedIndexes()[0].row()

    pj_event_idx = self.tv_idx2events_idx[tvevents_row]

    time_value = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][
        cfg.PJ_OBS_FIELDS[self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]][cfg.TIME]
    ]

    image_idx = None
    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.IMAGES):
        image_idx = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][
            cfg.PJ_OBS_FIELDS[self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]][cfg.IMAGE_INDEX]
        ]

    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
        current_value = self.image_idx + 1
    else:
        current_value = self.getLaps()

    # get exif date time
    if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.USE_EXIF_DATE, False):
        exif_date_time = util.extract_exif_DateTimeOriginal(self.images_list[self.image_idx])
    else:
        exif_date_time = None

    edit_window = DlgEditEvent(
        observation_type=self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE],
        time_value=time_value,
        image_idx=image_idx,
        current_time=current_value,
        time_format=self.config_param["time_format"],
        show_set_current_time=True,
        exif_date_time=exif_date_time,
    )
    edit_window.setWindowTitle("Edit event")

    # time
    if time_value.is_nan():
        edit_window.cb_set_time_na.setChecked(True)

    # remove visibility of 'set current time' widget if VIEWER mode
    if self.playerType in (cfg.VIEWER_MEDIA, cfg.VIEWER_LIVE, cfg.VIEWER_IMAGES):
        edit_window.pb_set_to_current_time.setVisible(False)

    # subjects
    sorted_subjects = [cfg.NO_FOCAL_SUBJECT] + sorted([self.pj[cfg.SUBJECTS][x][cfg.SUBJECT_NAME] for x in self.pj[cfg.SUBJECTS]])
    edit_window.cobSubject.addItems(sorted_subjects)
    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][cfg.EVENT_SUBJECT_FIELD_IDX] == "":  # no focal subject
        edit_window.cobSubject.setCurrentIndex(sorted_subjects.index(cfg.NO_FOCAL_SUBJECT))
    elif self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][cfg.EVENT_SUBJECT_FIELD_IDX] in sorted_subjects:
        edit_window.cobSubject.setCurrentIndex(
            sorted_subjects.index(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][cfg.EVENT_SUBJECT_FIELD_IDX])
        )
    else:
        QMessageBox.warning(
            self,
            cfg.programName,
            (
                "The subject "
                f"<b>{self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][cfg.EVENT_SUBJECT_FIELD_IDX]}</b> "
                "does not exist more in the subject's list"
            ),
        )
        edit_window.cobSubject.setCurrentIndex(0)

    # behaviors
    sortedCodes = sorted([self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] for x in self.pj[cfg.ETHOGRAM]])
    edit_window.cobCode.addItems(sortedCodes)
    # check if selected code is in code's list (no modification of codes)
    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][cfg.EVENT_BEHAVIOR_FIELD_IDX] in sortedCodes:
        edit_window.cobCode.setCurrentIndex(
            sortedCodes.index(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][cfg.EVENT_BEHAVIOR_FIELD_IDX])
        )
    else:
        msg: str = (
            f"The behaviour {self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][cfg.EVENT_BEHAVIOR_FIELD_IDX]} "
            "does not exist longer in the ethogram"
        )
        logger.warning(msg)

        QMessageBox.warning(
            self,
            cfg.programName,
            msg,
        )
        edit_window.cobCode.setCurrentIndex(0)

    logger.debug(
        f"original modifiers: {self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][cfg.EVENT_MODIFIER_FIELD_IDX]}"
    )

    # comment
    edit_window.leComment.setPlainText(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][cfg.EVENT_COMMENT_FIELD_IDX])

    flag_ok = False  # for looping until event is OK or Cancel pressed
    while True:
        if edit_window.exec():  # button OK
            event_undo.mark_undoable_change(self)

            new_time = edit_window.time_widget.get_time()

            if edit_window.cb_set_time_na.isChecked():
                new_time = dec("NaN")

            # MEDIA / LIVE
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (cfg.MEDIA, cfg.LIVE):
                if new_time.is_nan():
                    QMessageBox.warning(
                        self,
                        cfg.programName,
                        ("Select a time format"),
                    )
                    continue

                for key in self.pj[cfg.ETHOGRAM]:
                    if self.pj[cfg.ETHOGRAM][key][cfg.BEHAVIOR_CODE] == edit_window.cobCode.currentText():
                        event = self.full_event(key)
                        # subject
                        event[cfg.SUBJECT] = (
                            "" if edit_window.cobSubject.currentText() == cfg.NO_FOCAL_SUBJECT else edit_window.cobSubject.currentText()
                        )

                        event[cfg.COMMENT] = edit_window.leComment.toPlainText()

                        # determine the new frame index
                        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA and self.playerType == cfg.MEDIA:
                            mem_time = self.getLaps()
                            if not self.seek_mediaplayer(new_time):
                                time.sleep(0.1)
                                frame_idx = self.get_frame_index()
                                event[cfg.FRAME_INDEX] = frame_idx
                                self.seek_mediaplayer(mem_time)

                        event["row"] = pj_event_idx
                        event["original_modifiers"] = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][
                            cfg.PJ_OBS_FIELDS[self.playerType][cfg.MODIFIER]
                        ]

                        r = write_event.write_event(self, event, new_time)

                        # scroll tv events to updated row index
                        target_idx = event["row"]
                        tv_row = self.map_event_idx_to_tv_row(target_idx) if hasattr(self, "map_event_idx_to_tv_row") else target_idx
                        if tv_row >= 0 and self.tv_events.model() is not None:
                            index = self.tv_events.model().index(tv_row, 0)
                            self.tv_events.scrollTo(index, QAbstractItemView.ScrollHint.EnsureVisible)
                            if target_idx != pj_event_idx:
                                self.tv_events.selectRow(tv_row)

                        if r == 1:  # same event already present
                            continue
                        if not r:
                            flag_ok = True
                        break

                self.update_realtime_plot(force_plot=True)

            # IMAGES
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
                new_index = edit_window.sb_image_idx.value()

                for key in self.pj[cfg.ETHOGRAM]:
                    if self.pj[cfg.ETHOGRAM][key][cfg.BEHAVIOR_CODE] == edit_window.cobCode.currentText():
                        event = self.full_event(key)
                        event[cfg.TIME] = new_time

                        event[cfg.SUBJECT] = (
                            "" if edit_window.cobSubject.currentText() == cfg.NO_FOCAL_SUBJECT else edit_window.cobSubject.currentText()
                        )
                        event[cfg.COMMENT] = edit_window.leComment.toPlainText()
                        event["row"] = pj_event_idx
                        event["original_modifiers"] = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx][
                            cfg.PJ_OBS_FIELDS[self.playerType][cfg.MODIFIER]
                        ]

                        # not editable yet. Read previous value
                        event[cfg.IMAGE_PATH] = read_event_field(
                            self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS][pj_event_idx],
                            self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE],
                            cfg.IMAGE_PATH,
                        )

                        event[cfg.IMAGE_INDEX] = new_index

                        r = write_event.write_event(self, event, event[cfg.TIME].quantize(dec("0.001"), rounding=ROUND_DOWN))
                        if r == 1:  # same event already present
                            continue
                        if not r:
                            flag_ok = True
                        break

        else:  # Cancel button
            flag_ok = True

        if flag_ok:
            break

    if (
        self.config_param["pause_before_addevent"]
        and self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA
        and self.playerType == cfg.MEDIA
        and player_mem_state
    ):
        self.play_video()


def edit_time_selected_events(self):
    """
    shift time of one or more selected events
    """

    tvevents_rows_to_shift = set([index.row() for index in self.tv_events.selectionModel().selectedIndexes()])
    if not len(tvevents_rows_to_shift):
        QMessageBox.warning(self, cfg.programName, "No event selected!")
        return

    w = dialog.Ask_time(0)
    w.setWindowTitle("Shift time of selected event(s)")
    w.label.setText("Amount of time to add or substract")

    if not w.exec_():
        return

    d = w.time_widget.get_time()
    if d is None or not d or d.is_nan():
        return

    if ":" in util.smart_time_format(abs(d)):
        smart_d = f"{util.smart_time_format(abs(d))}"
    else:
        smart_d = f"{d} seconds"

    if (
        dialog.MessageDialog(
            cfg.programName,
            (f"Confirm the {'addition' if d > 0 else 'subtraction'} of {smart_d} to all selected events in the current observation?"),
            (cfg.YES, cfg.NO),
        )
        == cfg.NO
    ):
        return

    fill_events_undo_list(self, "Undo 'Edit time'")

    store = event_store.for_window(self)
    time_col = cfg.PJ_OBS_FIELDS[self.playerType][cfg.TIME]
    mem_time = self.getLaps()
    selected_indices = sorted(self.tv_idx2events_idx[tw_event_idx] for tw_event_idx in tvevents_rows_to_shift)
    updated_rows: list = []
    for pj_event_idx in selected_indices:
        updated = list(store.events[pj_event_idx])
        updated[time_col] += dec(f"{d:.3f}")
        if self.playerType == cfg.MEDIA and not self.seek_mediaplayer(updated[time_col]):
            time.sleep(0.1)
            frame_idx = self.get_frame_index()
            if len(updated) == 6:
                updated[-1] = frame_idx
            elif len(updated) == 5:
                updated.append(frame_idx)
        updated_rows.append(updated)

    if self.playerType == cfg.MEDIA:
        self.seek_mediaplayer(mem_time)

    if self.playerType in (cfg.IMAGES, cfg.VIEWER_IMAGES):
        with event_undo.capture_deltas(self, store, "'Edit time'"):
            for pj_event_idx, updated in zip(selected_indices, updated_rows):
                store.replace(pj_event_idx, updated)
    elif store._index_valid and store._pos_sorted:
        removed = store.delete_indices(selected_indices)
        inserted = sorted((idx, store.events[idx][:]) for idx in store.insert_many(updated_rows, keep_sorted=True))
        event_undo.push_delta(self, "'Edit time'", removed=removed, inserted=inserted)
    else:
        with event_undo.capture_deltas(self, store, "'Edit time'"):
            for pj_event_idx, updated in zip(selected_indices, updated_rows):
                store.replace(pj_event_idx, updated)
            store.sort()
    if updated_rows:
        event_undo.mark_undoable_change(self)
    self.load_tw_events(self.observationId)
    self.update_realtime_plot(force_plot=True)


def copy_selected_events(self):
    """
    copy selected events from project to clipboard
    """

    logger.debug("Copy selected events to clipboard")

    tvevents_rows_to_copy = set([index.row() for index in self.tv_events.selectionModel().selectedIndexes()])
    if not len(tvevents_rows_to_copy):
        QMessageBox.warning(self, cfg.programName, "No event selected!")
        return

    pj_event_idx_to_copy: list = [self.tv_idx2events_idx[row] for row in tvevents_rows_to_copy]

    copied_events: list = []
    for idx, event in enumerate(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS]):
        if idx in pj_event_idx_to_copy:
            if self.playerType in (cfg.MEDIA, cfg.VIEWER_MEDIA) and len(event) < len(cfg.MEDIA_PJ_EVENTS_FIELDS):
                copied_events.append("\t".join([str(x) for x in event + [cfg.NA]]))
            else:
                copied_events.append("\t".join([str(x) for x in event]))

    cb = QApplication.clipboard()
    cb.clear(mode=QClipboard.Mode.Clipboard)
    cb.setText("\n".join(copied_events), mode=QClipboard.Mode.Clipboard)

    logger.debug("Selected events copied in clipboard")


def paste_clipboard_to_events(self):
    """
    paste clipboard to events
    """

    cb = QApplication.clipboard()
    cb_text = cb.text()
    cb_text_splitted = cb_text.split("\n")
    length: list = []
    content: list = []
    for line in cb_text_splitted:
        length.append(len(line.split("\t")))
        content.append(line.split("\t"))

    if set(length) != set([len(cfg.PJ_EVENTS_FIELDS[self.playerType])]):
        msg_box = QMessageBox(
            QMessageBox.Warning,
            cfg.programName,
            (
                "The clipboard does not contain events!<br>"
                f"For an observation from <b>{self.playerType}</b> "
                f"the events must be organized in {len(cfg.PJ_EVENTS_FIELDS[self.playerType])} columns separated by <TAB> character"
            ),
        )
        msg_box.setWindowFlags(msg_box.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        msg_box.exec()

        return

    store = event_store.for_window(self)
    def _row_key(r: list) -> tuple:
        return tuple(event_store._NAN_SENTINEL if event_store._is_nan(x) else x for x in r)

    existing_keys = {_row_key(r) for r in store.events}
    rows_to_add: list = []
    for event in content:
        # convert time in decimal
        event[cfg.EVENT_TIME_FIELD_IDX] = dec(event[cfg.EVENT_TIME_FIELD_IDX])
        for idx, _ in enumerate(event):
            if cfg.PJ_EVENTS_FIELDS[self.playerType][idx] in (cfg.FRAME_INDEX, cfg.IMAGE_INDEX):
                try:
                    event[idx] = int(event[idx])
                except ValueError:
                    pass

        # skip if event already present (NaN-safe for untimed IMAGES rows)
        key = _row_key(event)
        if key in existing_keys:
            continue
        existing_keys.add(key)

        rows_to_add.append(event)

    if not rows_to_add:
        return

    with event_undo.capture_deltas(self, store, "'Paste events'"):
        store.insert_many(rows_to_add, keep_sorted=True)
        self.project_changed()
    self.load_tw_events(self.observationId)

    self.update_realtime_plot(force_plot=True)


def read_event_field(event: list, player_type: str, field_type: str) -> str | None | int | dec:
    """
    return value of field for event or NA if not available
    """
    if field_type not in cfg.PJ_EVENTS_FIELDS[player_type]:
        return None
    if cfg.PJ_OBS_FIELDS[player_type][field_type] < len(event):
        return event[cfg.PJ_OBS_FIELDS[player_type][field_type]]
    else:
        return cfg.NA


def add_frame_indexes(self):
    """
    add frame indexes for all events
    """
    if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] != cfg.MEDIA:
        return
    if self.playerType != cfg.MEDIA:
        return

    store = event_store.for_window(self)
    frame_col = cfg.PJ_OBS_FIELDS[cfg.MEDIA][cfg.FRAME_INDEX]
    mem_time = self.getLaps()
    with event_undo.capture_deltas(self, store, "'Add frame indexes'"):
        for idx, event in enumerate(list(store.events)):
            if event[0] == "NA":
                continue
            if not self.seek_mediaplayer(event[0]):
                time.sleep(0.1)
                updated = list(event)
                if len(updated) <= frame_col:
                    updated.extend([cfg.NA] * (frame_col - len(updated) + 1))
                updated[frame_col] = self.get_frame_index()
                store.replace(idx, updated)

    self.seek_mediaplayer(mem_time)

    self.load_tw_events(self.observationId)
