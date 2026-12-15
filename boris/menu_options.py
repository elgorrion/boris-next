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

import logging

from PySide6.QtCore import QSize

from . import config as cfg

logger = logging.getLogger(__name__)


def update_windows_title(self):
    """
    update the main window title
    """

    blind_on = bool(getattr(self, "blind_mode_enabled", False))
    stage = getattr(self, "studio_stage", None)
    if not self.project:
        project_name = ""
    elif blind_on:
        project_name = "Blind Session"
    else:
        if self.pj[cfg.PROJECT_NAME]:
            project_name = self.pj[cfg.PROJECT_NAME]
        else:
            project_name = "Unnamed project"
            if self.projectFileName:
                project_name += f" ({self.projectFileName})"

    obs_label = self.observationId
    if obs_label and blind_on and stage is not None and hasattr(stage, "blind_label_for"):
        obs_label = stage.blind_label_for(obs_label)

    pers = getattr(self, "persistence", None)
    show_dirty = bool(self.projectChanged) and not (pers.is_display_clean(self) if (pers is not None and hasattr(pers, "is_display_clean")) else False)
    if blind_on and obs_label:
        self.setWindowTitle(f"{obs_label}{'*' * show_dirty} - {cfg.programName}")
    else:
        self.setWindowTitle(
            f"{obs_label + ' - ' * (obs_label != '')}{project_name}{'*' * show_dirty}{(' - ' * (project_name != ''))}{cfg.programName}"
        )
    if obs_label and hasattr(self, "dwEvents") and hasattr(self.dwEvents, "setWindowTitle"):
        self.dwEvents.setWindowTitle(f"Events — {obs_label}" if blind_on else f"Events for “{obs_label}” observation")


_DISABLED_ACTION_TIPS: dict[str, str] = {
    "actionShow_the_sound_waveform": "Open a media observation with audio to view the waveform",
    "actionShow_spectrogram": "Open a media observation with audio to view the spectrogram",
    "actionPlot_events_in_real_time": "Open a media or live observation to plot events in real time",
    "actionShow_data_files": "Open a media observation with external data files",
    "action_change_time_offset_of_players": "Open a media observation to adjust player time offsets",
    "actionMedia_file_information": "Open a media observation to inspect media information",
    "actionZoom_level": "Open a media observation to adjust video zoom",
    "actionRotate_current_video": "Open a media observation to rotate the video",
    "actionDisplay_subtitles": "Open a media observation to toggle subtitles",
    "actionVideo_equalizer": "Open a media observation to adjust video equalizer",
    "actionAdd_frame_indexes": "Open a media observation to add frame indexes",
    "actionPlay": "Open a media observation to control playback",
    "actionReset": "Open a media or images observation to navigate",
    "actionFaster": "Open a media observation to change playback speed",
    "actionSlower": "Open a media observation to change playback speed",
    "actionNormalSpeed": "Open a media observation to reset playback speed",
    "actionJumpForward": "Open a media or images observation to jump forward",
    "actionJumpBackward": "Open a media or images observation to jump backward",
    "actionJumpTo": "Open a media or images observation to jump to a time",
    "actionPrevious": "Open a media or images observation to go to previous media",
    "actionNext": "Open a media or images observation to go to next media",
    "actionSnapshot": "Open a media or images observation to capture a snapshot",
    "actionFrame_backward": "Open a media or images observation to step backward",
    "actionFrame_forward": "Open a media or images observation to step forward",
    "action_geometric_measurements": "Open an observation to take geometric measurements",
    "actionCoding_pad": "Open an observation to use the coding pad",
    "actionSubjects_pad": "Open an observation to use the subjects pad",
    "actionBehaviors_coding_map": "Open an observation to use a behaviors coding map",
    "actionResults": "Create or open an observation to inspect results, reliability, or exports",
    "actionTime_budget": "Create or open an observation to run time budget analysis",
    "actionTime_budget_by_behaviors_category": "Create or open an observation to run category time budget",
    "actionTime_budget_report": "Create or open an observation to create a time budget report",
    "actionSynthetic_binned_time_budget": "Create or open an observation to run binned time budget",
    "action_cooccurence": "Create or open an observation to run co-occurrence analysis",
    "action_latency": "Create or open an observation to run latency analysis",
    "action_advanced_event_filtering": "Create or open an observation to filter events",
    "action_behavior_binary_table": "Create or open an observation to export a binary table",
}


def _apply_disabled_tooltips(self) -> None:
    for menu_attr in ("menuFile", "menuEdit", "menuObservations", "menuView", "menuPlayback", "menuTools", "menuAnalyze", "menuHelp"):
        if (menu := getattr(self, menu_attr, None)) is not None and hasattr(menu, "setToolTipsVisible"):
            menu.setToolTipsVisible(True)
    for attr, reason in _DISABLED_ACTION_TIPS.items():
        if (act := getattr(self, attr, None)) is None:
            continue
        tip = act.text().replace("&", "") if act.isEnabled() else reason
        if hasattr(act, "setToolTip"):
            act.setToolTip(tip)
        if hasattr(act, "setStatusTip"):
            act.setStatusTip(tip)


def update_menu(self):
    """
    enable/disable menu option
    """
    logger.debug("function: menu_options")

    project_opened = self.project
    observation_is_active = self.observationId != ""
    project_contains_obs = self.pj[cfg.OBSERVATIONS] != {}

    update_windows_title(self)

    self.toolBar.setIconSize(
        QSize(
            self.config_param.get(cfg.TOOLBAR_ICON_SIZE, cfg.DEFAULT_TOOLBAR_ICON_SIZE_VALUE),
            self.config_param.get(cfg.TOOLBAR_ICON_SIZE, cfg.DEFAULT_TOOLBAR_ICON_SIZE_VALUE),
        )
    )

    # enabled if project loaded
    for action in (
        self.actionEdit_project,
        self.actionSave_project,
        self.actionSave_project_as,
        self.actionExport_project,
        self.actionCheck_project,
        self.actionClose_project,
        self.actionNew_observation,
        self.actionRemove_path_from_media_files,
        self.action_create_observations,
        self.action_obs_list,
        self.actionExport_observations_list,
        self.actionExplore_project,
        self.menuExport_events,
        self.actionLoad_observations_file,
        self.actionExportEvents_2,
        self.actionExport_aggregated_events,
        self.menuas_behavioural_sequences,
        self.actionExport_events_as_Praat_TextGrid,
        self.actionJWatcher,
        self.actionCheckStateEvents,
        self.actionCheckStateEventsSingleObs,
        self.actionClose_unpaired_events,
        self.actionRunEventOutside,
    ):
        action.setEnabled(project_opened)

    # observations

    # enabled if project contain one or more observations
    for w in (
        self.actionOpen_observation,
        self.actionEdit_observation_2,
        self.actionView_observation,
        self.actionObservationsList,
        self.action_obs_list,
        self.actionExport_observations_list,
        self.actionCheckStateEvents,
        self.actionExplore_project,
        self.actionClose_unpaired_events,
        self.menuExport_events,
        self.menuCreate_subtitles_2,
        self.actionExtract_events_from_media_files,
        self.actionExtract_frames_from_media_files,
        self.actionRemove_observations,
        self.menuMedia_file_Images_directories,
        # self.actionSet_paths_relative_to_project_directory,
    ):
        w.setEnabled(project_contains_obs)

    # enabled if current observation
    for action in (
        self.actionAdd_event,
        self.actionClose_observation,
        self.actionEdit_current_observation,
        self.actionDelete_all_events,
        self.actionSelect_observations,
        self.actionDelete_selected_events,
        self.actionEdit_event,
        self.actionEdit_event_time,
        self.actionCopy_events,
        self.actionPaste_events,
        self.actionFind_events,
        self.actionFind_replace_events,
        self.actionCloseObs,
        self.actionCurrent_Time_Budget,
        self.actionPlot_current_observation,
        self.actionFind_in_current_obs,
        self.actionEdit_selected_events,
        self.actionPlot_current_time_budget,
    ):
        action.setEnabled(observation_is_active)

    # enabled if media observation
    for action in (
        self.actionMedia_file_information,
        self.actionJumpForward,
        self.actionJumpBackward,
        self.actionJumpTo,
        self.action_change_time_offset_of_players,
        self.action_deinterlace,
        self.actionZoom_level,
        self.actionRotate_current_video,
        self.actionDisplay_subtitles,
        self.actionPlay,
        self.actionReset,
        self.actionFaster,
        self.actionSlower,
        self.actionNormalSpeed,
        self.actionPrevious,
        self.actionNext,
        self.actionSnapshot,
        self.actionFrame_backward,
        self.actionFrame_forward,
        self.actionVideo_equalizer,
        self.actionShow_spectrogram,
        self.actionShow_the_sound_waveform,
        self.actionShow_data_files,
        self.menuImage_overlay_on_video_2,
        self.actionAdd_image_overlay_on_video,
        self.actionRemove_image_overlay,
        self.actionAdd_frame_indexes,
    ):
        action.setEnabled(self.playerType == cfg.MEDIA)

    self.actionPlot_events_in_real_time.setEnabled(self.playerType in (cfg.MEDIA, cfg.LIVE))

    # geometric measurements
    self.action_geometric_measurements.setEnabled(observation_is_active and self.geometric_measurements_mode is False)
    self.actionCoding_pad.setEnabled(observation_is_active)
    self.actionSubjects_pad.setEnabled(observation_is_active)
    self.actionBehaviors_coding_map.setEnabled(observation_is_active)

    for action in (
        self.actionJumpForward,
        self.actionJumpBackward,
        self.actionJumpTo,
        self.actionReset,
        self.actionPrevious,
        self.actionNext,
        self.actionSnapshot,
        self.actionFrame_backward,
        self.actionFrame_forward,
    ):
        action.setEnabled(self.playerType in [cfg.MEDIA, cfg.IMAGES])

    # Analysis
    for w in [
        *( [self.actionResults] if hasattr(self, "actionResults") else [] ),
        self.actionTime_budget,
        self.actionTime_budget_by_behaviors_category,
        self.actionTime_budget_report,
        self.action_behavior_binary_table,
        self.action_advanced_event_filtering,
        self.action_latency,
        self.action_cooccurence,
        self.menuPlot_events,
        self.menuInter_rater_reliability,
        self.menuSimilarities,
        self.menuCreate_transitions_matrix,
        self.actionSynthetic_binned_time_budget,
    ]:
        w.setEnabled(project_contains_obs)

    # statusbar labels
    for w in (self.lbTimeOffset, self.lb_obs_time_interval):
        w.setVisible(self.playerType == cfg.MEDIA)

    _apply_disabled_tooltips(self)

    logger.debug("function: menu_options finished")
