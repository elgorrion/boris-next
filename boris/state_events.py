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

import time
from decimal import Decimal as dec

from PySide6.QtWidgets import QAbstractItemView, QMessageBox

from . import config as cfg
from . import dialog, event_store, event_undo, project_functions, select_observations


def check_state_events(self, mode: str = "all") -> None:
    """
    check state events for each subject
    use check_state_events_obs function in project_functions.py

    Args:
        mode (str): current: check current observation / all: ask user to select observations
    """

    tot_out = ""
    if mode == "current":
        if self.observationId:
            _, msg = project_functions.check_state_events_obs(
                self.observationId,
                self.pj[cfg.ETHOGRAM],
                self.pj[cfg.OBSERVATIONS][self.observationId],
                self.config_param["time_format"],
            )
            tot_out = f"Observation: <strong>{self.observationId}</strong><br>{msg}<br><br>"

    if mode == "all":
        if not self.pj[cfg.OBSERVATIONS]:
            QMessageBox.warning(
                self,
                cfg.programName,
                "The project does not contain any observation",
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
                QMessageBox.StandardButton.NoButton,
            )
            return

        # ask user observations to analyze
        _, selectedObservations = select_observations.select_observations2(self, mode=cfg.MULTIPLE, windows_title="")
        if not selectedObservations:
            return

        for obsId in sorted(selectedObservations):
            r, msg = project_functions.check_state_events_obs(
                obsId, self.pj[cfg.ETHOGRAM], self.pj[cfg.OBSERVATIONS][obsId], self.config_param["time_format"]
            )

            tot_out += f"<strong>{obsId}</strong><br>{msg}<br>"

    results = dialog.Results_dialog()
    results.setWindowTitle("Check state events")
    results.ptText.clear()
    results.ptText.setReadOnly(True)
    results.ptText.appendHtml(tot_out)
    results.exec_()


def fix_unpaired_events(self, silent_mode: bool = False):
    """
    fix unpaired state events
    """

    if self.observationId:
        r, msg = project_functions.check_state_events_obs(
            self.observationId, self.pj[cfg.ETHOGRAM], self.pj[cfg.OBSERVATIONS][self.observationId]
        )
        if not silent_mode and "not PAIRED" not in msg:
            QMessageBox.information(
                None,
                cfg.programName,
                "All state events are already paired",
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
                QMessageBox.StandardButton.NoButton,
            )
            return

        w = dialog.Ask_time(0)
        w.setWindowTitle("Fix UNPAIRED state events")
        w.label.setText("Fix UNPAIRED events at time:")
        if self.config_param["time_format"] == cfg.S:
            w.time_widget.rb_seconds.setChecked(True)
            w.time_widget.le_seconds.setFocus()
        if self.config_param["time_format"] == cfg.HHMMSS:
            w.time_widget.rb_time.setChecked(True)

        if not w.exec_():
            return

        fix_at_time = w.time_widget.get_time()
        if fix_at_time.is_nan():
            QMessageBox.warning(
                self,
                cfg.programName,
                ("Select a time format"),
            )
            return

        events_to_add = project_functions.fix_unpaired_state_events(
            self.pj[cfg.ETHOGRAM],
            self.pj[cfg.OBSERVATIONS][self.observationId],
            fix_at_time - dec("0.001"),
        )

        if events_to_add:
            # determine the new frame index
            if (self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA) and self.playerType == cfg.MEDIA:
                mem_time = self.getLaps()
                for event in events_to_add:
                    if not self.seek_mediaplayer(event[0]):
                        time.sleep(0.1)
                        frame_idx = self.get_frame_index()
                        event[cfg.PJ_OBS_FIELDS[cfg.MEDIA][cfg.FRAME_INDEX]] = frame_idx
                self.seek_mediaplayer(mem_time)

            store = event_store.for_window(self)
            with event_undo.capture_deltas(self, store, "'Fix unpaired state events'"):
                inserted_indices = store.insert_many(events_to_add, keep_sorted=True)
                self.project_changed()
            self.load_tw_events(self.observationId)

            if inserted_indices and self.tv_events.model() is not None:
                src_row = min(inserted_indices)
                tv_row = self.map_event_idx_to_tv_row(src_row) if hasattr(self, "map_event_idx_to_tv_row") else src_row
                if tv_row >= 0:
                    index = self.tv_events.model().index(tv_row, 0)
                    self.tv_events.scrollTo(index, QAbstractItemView.EnsureVisible)

    # selected observations
    else:
        _, selected_observations = select_observations.select_observations2(self, mode=cfg.MULTIPLE, windows_title="")
        if not selected_observations:
            return

        # check if state events are paired
        out: str = ""
        for obs_id in selected_observations:
            r, msg = project_functions.check_state_events_obs(obs_id, self.pj[cfg.ETHOGRAM], self.pj[cfg.OBSERVATIONS][obs_id])
            if "NOT PAIRED" in msg.upper():
                # determine max time of events
                fix_at_time = max(x[0] for x in self.pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS])
                # list of events to add to fix unpaired events
                events_to_add = project_functions.fix_unpaired_state_events(
                    self.pj[cfg.ETHOGRAM], self.pj[cfg.OBSERVATIONS][obs_id], fix_at_time
                )
                if events_to_add:
                    store = event_store.for_window(self, obs_id)
                    events_backup = [row[:] for row in store.events]
                    store.insert_many(events_to_add)

                    # check if modified obs if fixed
                    r, msg = project_functions.check_state_events_obs(obs_id, self.pj[cfg.ETHOGRAM], self.pj[cfg.OBSERVATIONS][obs_id])
                    if "NOT PAIRED" in msg.upper():
                        out += f"The observation <b>{obs_id}</b> can not be automatically fixed.<br><br>"
                        store.replace_all(events_backup)
                    else:
                        out += f"<b>{obs_id}</b><br>"
                        if obs_id == getattr(self, "observationId", ""):
                            event_undo.reset_undo_stack(self)
                        self.project_changed()
        if out:
            out = "The following observations were modified to fix the unpaired state events:<br><br>" + out
            self.results = dialog.Results_dialog()
            self.results.setWindowTitle(cfg.programName + " - Fixed observations")
            self.results.ptText.setReadOnly(True)
            self.results.ptText.appendHtml(out)
            self.results.pbSave.setVisible(False)
            self.results.pbCancel.setVisible(True)
            self.results.exec_()
        else:
            QMessageBox.information(
                None,
                cfg.programName,
                "All state events are already paired",
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
                QMessageBox.StandardButton.NoButton,
            )
