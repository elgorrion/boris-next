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

import contextlib
import copy
import datetime
import importlib
import json
import locale
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from decimal import ROUND_DOWN
from decimal import Decimal as dec
from pathlib import Path

from PySide6.QtCore import QDateTime, QElapsedTimer, QEvent, QRectF, QSettings, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QCursor, QDesktopServices, QFont, QIcon, QKeyEvent, QKeySequence, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDockWidget,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplashScreen,
    QTableWidgetItem,
    QWidget,
)

from . import (
    coding_inspector,
    column_visibility,
    config_file,
    connections,
    core_qrc,  # noqa: F401
    dialog,
    event_undo,
    events_cursor,
    events_table_model,
    gui_utilities,
    media_backend,
    menu_options,
    playback_sync,
    project_persistence,
    studio_stage,
    theme,
    version,
    workspace_ux,
)
from . import config as cfg
from . import event_store as event_store_mod
from . import utilities as util
from .core_ui import Ui_MainWindow


class _LazyModule:
    __slots__ = ("_attr", "_mod")

    def __init__(self, mod: str, attr: str | None = None):
        object.__setattr__(self, "_mod", mod)
        object.__setattr__(self, "_attr", attr or mod.lstrip("."))

    def _load(self):
        mod_name = object.__getattribute__(self, "_mod")
        attr = object.__getattribute__(self, "_attr")
        mod = importlib.import_module(mod_name, __package__ if mod_name.startswith(".") else None)
        if globals().get(attr) is self:
            globals()[attr] = mod
        return mod

    def __getattr__(self, name: str):
        return getattr(self._load(), name)

    def __setattr__(self, name: str, value):
        setattr(self._load(), name, value)

    def __delattr__(self, name: str):
        delattr(self._load(), name)


advanced_event_filtering = _LazyModule(".advanced_event_filtering")
cmd_arguments = _LazyModule(".cmd_arguments")
event_operations = _LazyModule(".event_operations")
geometric_measurement = _LazyModule(".geometric_measurement")
keyboard_utils = _LazyModule(".keyboard_utils")
modifier_coding_map_creator = _LazyModule(".modifier_coding_map_creator")
modifiers_coding_map = _LazyModule(".modifiers_coding_map")
observation_operations = _LazyModule(".observation_operations")
otx_parser = _LazyModule(".otx_parser")
param_panel = _LazyModule(".param_panel")
plot_events = _LazyModule(".plot_events")
timeline_widget = _LazyModule(".timeline_widget")
plugins = _LazyModule(".plugins")
project = _LazyModule(".project")
project_functions = _LazyModule(".project_functions")
select_observations = _LazyModule(".select_observations")
select_subj_behav = _LazyModule(".select_subj_behav")
subjects_pad = _LazyModule(".subjects_pad")
video_operations = _LazyModule(".video_operations")
write_event = _LazyModule(".write_event")

logger = logging.getLogger(__name__)

__version__ = version.__version__
__version_date__ = version.__version_date__

# minimal version of python
MIN_PYTHON_VERSION = "3.12"


def excepthook(exception_type, exception_value, traceback_object):
    """
    global error management
    """
    logger.debug("excepthook function")

    dialog.global_error_message(exception_type, exception_value, traceback_object)


def bootstrap(argv=None):
    """
    Parse command-line arguments, configure logging/runtime checks, and install excepthook.
    """
    options, args = cmd_arguments.parse_arguments(argv)

    if options.debug:
        logging.basicConfig(
            format="%(asctime)s,%(msecs)d  %(module)s l.%(lineno)d %(levelname)s %(message)s",
            datefmt="%H:%M:%S",
            level=logging.DEBUG,
        )
    else:
        logging.basicConfig(
            format="%(asctime)s,%(msecs)d  %(message)s",
            datefmt="%H:%M:%S",
            level=logging.INFO,
        )

    if util.versiontuple(platform.python_version()) < util.versiontuple(MIN_PYTHON_VERSION):
        msg = f"BORIS requires Python {MIN_PYTHON_VERSION}+! You are using Python v. {platform.python_version()}\n"
        logger.critical(msg)
        sys.exit()

    if sys.platform.startswith("darwin"):  # for MacOS
        os.environ["LC_ALL"] = "en_US.UTF-8"

    if options.version:
        print(f"version {__version__} release date: {__version_date__}")
        sys.exit(0)

    media_backend.ensure_misc_on_path()
    package_dir = str(Path(__file__).resolve().parent)
    if package_dir not in sys.path:
        sys.path.insert(0, package_dir)

    logger.debug("BORIS started")
    logger.info(util.get_systeminfo(argv))
    sys.excepthook = excepthook
    return options, args


TableModel = events_table_model.EventsTableModel


class MainWindow(QMainWindow, Ui_MainWindow):
    """
    Main BORIS window
    """

    # check first launch dialog
    no_first_launch_dialog: bool = True

    pj: dict = dict(cfg.EMPTY_PROJECT)
    project: bool = False  # project is loaded?
    geometric_measurements_mode = False  # geometric measurement mode active?

    state_behaviors_codes: tuple = tuple()
    results_objects: list = []

    time_observer_signal = Signal(float)
    mpv_eof_reached_signal = Signal(float)
    video_click_signal = Signal(int, str)
    secondary_playlist_seek_signal = Signal(int)

    processes: list = []  # list of QProcess processes
    overlays: dict = {}  # dict for storing video overlays

    current_player: int = 0  # id of the selected (left click) video player

    mem_media_name: str = ""  # record current media name. Use to check if media changed
    mem_playlist_index: int | None = None
    saved_state = None
    user_move_slider: bool = False
    observationId: str = ""  # current observation id
    event_store: event_store_mod.EventStore | None = None
    _event_store_obs_id: str = ""
    timeOffset: float = 0.0
    confirmSound: bool = False  # if True each keypress will be confirmed by a beep
    spectro: dict = {}
    waveform: dict = {}
    spectrogram_time_interval = cfg.SPECTROGRAM_DEFAULT_TIME_INTERVAL
    spectrogram_color_map = cfg.SPECTROGRAM_DEFAULT_COLOR_MAP
    alertNoFocalSubject: bool = False  # if True an alert will show up if no focal subject
    trackingCursorAboveEvent: bool = False  # if True the cursor will appear above the current event in events table
    checkForNewVersion: bool = False  # if True BORIS will check for new version every 15 days
    pause_before_addevent: bool = False  # pause before "Add event" command CTRL + A
    timeFormat: str = cfg.HHMMSS  # 's' or 'hh:mm:ss'
    repositioningTimeOffset = 0
    automaticBackup: int = 0  # automatic backup interval (0 no backup)
    events_current_row: int = -1
    projectChanged: bool = False  # store if project was changed
    liveObservationStarted = False
    # data structures for external data plot
    plot_data: dict = {}
    ext_data_timer_list: list = []
    projectFileName: str = ""
    mediaTotalLength = None
    beep_every: float = 0.0

    plot_colors = cfg.BEHAVIORS_PLOT_COLORS
    behav_category_colors = cfg.CATEGORY_COLORS_LIST

    # measurement_w = None
    current_image_size = None

    media_scan_sampling_mem: list = []
    # time laps
    fast = 10

    currentStates: dict = {}
    subject_name_index: dict = {}
    flag_slow = False
    play_rate: float = 1
    play_rate_step: float = 0.1
    currentSubject: str = ""  # contains the current subject of observation

    # geometric measurements
    mem_player = -1

    # path for ffmpeg/ffmpeg.exe program
    ffmpeg_bin: str = ""
    ffmpeg_cache_dir: str = ""

    # dictionary for FPS storing
    fps = 0

    playerType: str = ""  # cfg.MEDIA, cfg.LIVE, cfg.VIEWER

    # spectrogram
    chunk_length: float = 60  # spectrogram chunk length in seconds

    close_the_same_current_event: bool = False
    tcp_port: int = 0
    bcm_dict: dict = {}  # handle behavior coding map
    recent_projects: list = []

    filtered_subjects: list = []
    filtered_behaviors: list = []

    dw_player: list = []

    save_project_json_started: bool = False

    mem_hash_obs: int = 0

    # variables for list of observations
    data: list = []
    not_paired: list = []

    def __init__(self, ffmpeg_bin, parent=None, no_first_launch_dialog: bool = True):
        super(MainWindow, self).__init__(parent)
        self.no_first_launch_dialog = no_first_launch_dialog
        self.setupUi(self)

        self.pb_live_obs.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.ffmpeg_bin = ffmpeg_bin
        # set icons
        self.setWindowIcon(QIcon(":/small_logo"))

        gui_utilities.set_icons(self, theme_mode=gui_utilities.theme_mode())

        self.setWindowTitle(f"{cfg.programName} ({__version__})")

        self.lbLogoBoris.setPixmap(QPixmap(":/logo"))
        self.lbLogoBoris.setScaledContents(False)
        self.lbLogoBoris.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.toolBar.setEnabled(True)

        # start with dock widget invisible
        for w in (self.w_obs_info, self.dwEvents, self.dwEthogram, self.dwSubjects, self.dw_info):
            w.setVisible(False)
            w.keyPressEvent = self.keyPressEvent

        # BORIS macOS: the dock widgets are not locked by default anymore (like on Windows and Linux)
        # They can be locked with Tools > Lock dockwidgets

        font = QFont()
        font.setPointSize(15)
        for w in (
            self.lb_player_status,
            self.lb_current_media_time,
            self.lb_video_info,
            self.lb_zoom_level,
            self.lbFocalSubject,
            self.lbCurrentStates,
        ):
            w.clear()
            w.setFont(font)
        self.lb_current_media_time.setFont(theme.tabular_monospace_font(font, 15))
        self.lbFocalSubject.setText(cfg.NO_FOCAL_SUBJECT)

        # statusbat font
        self.statusBar().setFont(font)

        # observation time interval
        self.lb_obs_time_interval = QLabel()
        self.lb_obs_time_interval.setFrameStyle(QFrame.Shape.StyledPanel)
        self.lb_obs_time_interval.setMinimumWidth(160)
        self.statusbar.addPermanentWidget(self.lb_obs_time_interval)

        # time offset
        self.lbTimeOffset = QLabel()
        self.lbTimeOffset.setFrameStyle(QFrame.Shape.StyledPanel)
        self.lbTimeOffset.setMinimumWidth(160)
        self.statusbar.addPermanentWidget(self.lbTimeOffset)

        self._active_probe_queues: list = []
        self._async_task_widgets: tuple | None = None
        self._async_task_cancel_cb = None
        self._observer_coalescer = playback_sync.ObserverCoalescer()
        self._multicam_sync = playback_sync.MultiCamSyncController()
        self._pending_playlist_seek: dict[int, tuple[int, float]] = {}
        self._pending_seek_retry_scheduled: set[int] = set()
        self._applied_master_seek: tuple[int, float] | None = None
        self._in_mpv_timer_out: bool = False
        self._last_geom_frame: tuple | None = None
        self._async_task_id: int = 0

        self.tv_events.setItemDelegate(events_cursor.StyledItemDelegateTriangle(self.events_current_row, self.tv_events))

        self.event_store = None
        self._event_store_obs_id = ""
        event_undo.init_undo_stack(self)
        self.persistence = project_persistence.ProjectSaveCoordinator(self)

        self.automaticBackupTimer = QTimer(self)
        self.automaticBackupTimer.timeout.connect(self.automatic_backup)

        self.config_param = dict(cfg.INIT_PARAM)
        config_file.read(self)
        self.horizontalLayout_2.setContentsMargins(0, 0, 0, 0)
        self.horizontalLayout.setContentsMargins(0, 0, 0, 0)
        self.verticalLayout_3.setContentsMargins(0, 0, 0, 0)
        self.w_logo.setVisible(False)
        self.studio_stage = studio_stage.StudioStage(self)
        self.verticalLayout_3.addWidget(self.studio_stage)
        self._applying_theme = False
        self._active_theme = theme.apply_theme(self, self.config_param.get(cfg.UI_THEME, cfg.UI_THEME_DEFAULT))
        self._disconnect_theme_cb = theme.install_os_theme_tracker(self)
        connections.connections(self)
        menu_options.update_menu(self)
        workspace_ux.install_workspace_ux(self)
        self.coding_inspector = coding_inspector.CodingInspectorController(self)
        self.studio_stage.sync_state(self)

        # bring back on screen the floating dock widgets (video players included) when a monitor is disconnected.
        # Delayed: the windows of the removed screen are moved by the system after the signal
        QApplication.instance().screenRemoved.connect(self._on_screen_removed)

        self._plugins_loaded = False
        self.menu_plugins.aboutToShow.connect(self._ensure_plugins_loaded)

    def _on_screen_removed(self, _screen=None) -> None:
        QTimer.singleShot(1000, self, self._fit_floating_docks_safe)

    def _fit_floating_docks_safe(self) -> None:
        gui_utilities.fit_floating_dock_widgets(self)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event is not None and event.type() in (QEvent.Type.ThemeChange, QEvent.Type.PaletteChange):
            theme.sync_system_theme(self, from_palette_event=(event.type() == QEvent.Type.PaletteChange))

    def dragEnterEvent(self, event) -> None:
        ok = event.mimeData().hasUrls() and any(u.isLocalFile() and workspace_ux.is_droppable_path(u.toLocalFile()) for u in event.mimeData().urls())
        event.acceptProposedAction() if ok else event.ignore()

    def dropEvent(self, event) -> None:
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile() and u.toLocalFile()]
        if paths and self.handle_dropped_paths(paths):
            event.acceptProposedAction()

    def handle_dropped_paths(self, paths: list[str], *, auto_load: bool = True) -> dict:
        return workspace_ux.handle_dropped_paths(self, paths, auto_load=auto_load)

    def _ensure_plugins_loaded(self):
        if self._plugins_loaded:
            return
        plugins.load_plugins(self)
        plugins.add_plugins_to_menu(self)
        self._plugins_loaded = True

    def block_dockwidgets(self):
        """
        allow to block Qdockwidgets on main window because they can have a strange behavior specially on Mac
        """
        for w in (self.dwEvents, self.dwEthogram, self.dwSubjects, self.dw_info):
            if self.action_block_dockwidgets.isChecked():
                w.setFloating(False)
                w.setFeatures(QDockWidget.DockWidgetFeature.NoDockWidgetFeatures)
            else:
                w.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetMovable | QDockWidget.DockWidgetFeature.DockWidgetFloatable)

    def advanced_event_filtering(self):
        """
        advanced filter for coded event
        """

        advanced_event_filtering.event_filtering(self)

    def twEthogram_sorted(self, index, order):
        """
        Sort ethogram widget
        """

        self.twEthogram.sortItems(index, order)

    def sort_twSubjects(self, index, order):
        """
        Sort subjects widget
        """

        self.twSubjects.sortItems(index, order)

    def check_project_integrity(self):
        """
        launch check project integrity function
        """

        ib = dialog.Input_dialog(
            "Select the elements to be checked",
            [
                ("cb", "Test media file accessibility", True),
            ],
            "Check project integrity",
        )
        if not ib.exec_():
            return

        msg = project_functions.check_project_integrity(
            self.pj,
            self.config_param["time_format"],
            self.projectFileName,
            media_file_available=ib.elements["Test media file accessibility"].isChecked(),
        )
        if msg:
            self.remove_closed_results_objects()
            self.results_objects.append(dialog.Results_widget())
            self.results_objects[-1].setWindowTitle("Check project integrity")
            self.results_objects[-1].ptText.clear()
            self.results_objects[-1].ptText.appendHtml(f"Some issues were found in the project<br><br>{msg}")
            self.results_objects[-1].show()
        else:
            QMessageBox.information(self, cfg.programName, "The current project has no issues")

    def project_changed(self):
        """
        project was changed
        """
        in_event_mutation = bool(getattr(self, "_undo_recording_depth", 0))
        if not in_event_mutation:
            event_undo.mark_external_dirty(self)
        self.projectChanged = True
        if hasattr(self, "persistence"):
            if not in_event_mutation and getattr(self, "project", False) and isinstance(getattr(self, "pj", None), dict):
                self.persistence.record_metadata_change(self.pj)
            else:
                self.persistence.schedule_autosave()
        menu_options.update_windows_title(self)

    def _confirm_path_transform(self, prompt: str, fn, *args) -> None:
        if dialog.MessageDialog(cfg.programName, prompt, (cfg.YES, cfg.NO)) != cfg.NO and fn(*args):
            self.project_changed()

    def remove_media_files_path(self):
        self._confirm_path_transform(
            "Removing the path of media files and image directories from the project file is irreversible.<br>Are you sure to continue?",
            project_functions.remove_media_files_path,
            self.pj,
            self.projectFileName,
        )

    def remove_data_files_path(self):
        self._confirm_path_transform(
            "Removing the path of external data files is irreversible.<br>Are you sure to continue?",
            project_functions.remove_data_files_path,
            self.pj,
        )

    def set_media_files_path_relative_to_project_dir(self):
        self._confirm_path_transform(
            "Are you sure to continue?",
            project_functions.set_media_paths_relative_to_project_dir,
            self.pj,
            self.projectFileName,
        )

    def set_data_files_path_relative_to_project_dir(self):
        self._confirm_path_transform(
            "Are you sure to continue?",
            project_functions.set_data_paths_relative_to_project_dir,
            self.pj,
            self.projectFileName,
        )

    def view_behavior(self):
        """
        show details about the selected behavior
        """

        if self.twEthogram.selectedIndexes():
            behav = dict(self.pj[cfg.ETHOGRAM][str(self.twEthogram.selectedIndexes()[0].row())])
            if behav[cfg.MODIFIERS]:
                modifiers = ""
                for idx in util.sorted_keys(behav[cfg.MODIFIERS]):
                    if behav[cfg.MODIFIERS][idx]["name"]:
                        modifiers += (
                            f"<br>Name: {behav[cfg.MODIFIERS][idx]['name'] if behav[cfg.MODIFIERS][idx]['name'] else '-'}"
                            f"<br>Type: {cfg.MODIFIERS_STR[behav[cfg.MODIFIERS][idx]['type']]}<br>"
                        )

                    if behav[cfg.MODIFIERS][idx]["values"]:
                        modifiers += "Values:<br>"
                        for m in behav[cfg.MODIFIERS][idx]["values"]:
                            modifiers += f"{m}, "
                        modifiers = modifiers.strip(" ,") + "<br>"
            else:
                modifiers = "-"

            results = dialog.Results_dialog()
            results.setWindowTitle("View behavior")
            results.ptText.clear()
            results.ptText.setReadOnly(True)
            txt = (
                f"Code: <b>{behav['code']}</b><br>"
                f"Type: {behav['type']}<br>"
                f"Key: <b>{behav['key']}</b><br><br>"
                f"Description: {behav['description']}<br><br>"
                f"Category: {behav['category'] if behav['category'] else '-'}<br><br>"
                f"Exclude: {behav['excluded']}<br><br><br>"
                f"Modifiers:<br>{modifiers}"
            )
            results.ptText.appendHtml(txt)
            results.exec_()

    def click_signal_from_coding_pad(self, behavior_code: str) -> None:
        """
        handle click received from coding pad
        """
        # return Key_unknown and no modifier to indicate to the keypress function that this event is coming from coding pad
        q = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_unknown, Qt.KeyboardModifier.NoModifier, text=behavior_code)
        self.keyPressEvent(q)

    def close_signal_from_coding_pad(self, geometry, preferences):
        """
        save coding pad geometry after close
        """
        self.config_param[cfg.CODING_PAD_GEOMETRY] = geometry
        self.config_param[cfg.CODING_PAD_CONFIG] = preferences

    def click_signal_from_subjects_pad(self, subject_name: str):
        """
        handle click received from subjects pad
        """
        # send Key_unknown and ShiftModifier to indicate to the keypress function that this event is coming from subject pad
        q = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_unknown, Qt.KeyboardModifier.ShiftModifier, text=subject_name)
        self.keyPressEvent(q)

    def signal_from_subjects_pad(self, event):
        """
        receive signal from subjects pad
        """
        self.keyPressEvent(event)

    def close_signal_from_subjects_pad(self, geom):
        """
        save subjects pad geometry after close
        """
        self.subjectspad_geometry_memory = geom

    def show_subjects_pad(self):
        """
        show subjects pad window
        """
        if not self.pj[cfg.SUBJECTS]:
            QMessageBox.warning(self, cfg.programName, "No subjects are defined")
            return

        if self.playerType in cfg.VIEWERS:
            QMessageBox.warning(
                self,
                cfg.programName,
                "The subjects pad is not available in <b>VIEW</b> mode",
            )
            return

        if hasattr(self, "subjects_pad"):
            self.subjects_pad.filtered_subjects = [
                self.twSubjects.item(i, cfg.EVENT_SUBJECT_FIELD_IDX).text() for i in range(self.twSubjects.rowCount())
            ]
            if not self.subjects_pad.filtered_subjects:
                QMessageBox.warning(self, cfg.programName, "No subjects to show")
                return
            self.subjects_pad.compose()
            self.subjects_pad.show()
            self.subjects_pad.setGeometry(
                self.subjectspad_geometry_memory.x(),
                self.subjectspad_geometry_memory.y(),
                self.subjectspad_geometry_memory.width(),
                self.subjectspad_geometry_memory.height(),
            )
        else:
            filtered_subjects = [self.twSubjects.item(i, cfg.EVENT_SUBJECT_FIELD_IDX).text() for i in range(self.twSubjects.rowCount())]
            if not filtered_subjects:
                QMessageBox.warning(self, cfg.programName, "No subjects to show")
                return
            self.subjects_pad = subjects_pad.SubjectsPad(self.pj, filtered_subjects)
            self.subjects_pad.setWindowFlags(Qt.WindowType.WindowStaysOnTopHint)
            self.subjects_pad.sendEventSignal.connect(self.signal_from_subjects_pad)
            self.subjects_pad.click_signal.connect(self.click_signal_from_subjects_pad)
            self.subjects_pad.close_signal.connect(self.close_signal_from_subjects_pad)
            self.subjects_pad.show()

    def show_all_behaviors(self):
        """
        show all behaviors in ethogram
        """

        changed = self.twEthogram.rowCount() != len(self.pj[cfg.ETHOGRAM])
        self.load_behaviors_in_twEthogram([self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] for x in self.pj[cfg.ETHOGRAM]])
        if changed:
            self.project_changed()

        # update coding pad
        if hasattr(self, "codingpad"):
            self.codingpad.filtered_behaviors = [self.twEthogram.item(i, 1).text() for i in range(self.twEthogram.rowCount())]
            self.codingpad.compose()

    def show_all_subjects(self):
        """
        show all subjects in subjects list
        """
        self.load_subjects_in_twSubjects([self.pj[cfg.SUBJECTS][x][cfg.SUBJECT_NAME] for x in self.pj[cfg.SUBJECTS]])

    def filter_behaviors(
        self,
        title: str = "Select the behaviors to show in the ethogram table",
        text: str = "Behaviors to show in ethogram list",
        table: str = cfg.ETHOGRAM,
        behavior_type: list = cfg.STATE_EVENT_TYPES,
    ) -> tuple[bool, list]:
        """
        allow user to:
            filter behaviors in ethogram widget
            or
            select behaviors to remove from the total time

        Args:
            title (str): title of dialog box
            text (str): text of dialog box
            table (str): table where behaviors will be filtered
            behavior_type

        Returns:
            (None if table = ETHOGRAM)
            boolean: True if Cancel button pressed else False
            list: list of selected behaviors
        """

        if not self.pj[cfg.ETHOGRAM]:
            return True, []

        # behavior_type = [x.upper() for x in behavior_type]

        paramPanelWindow = param_panel.Param_panel()
        paramPanelWindow.setWindowTitle(title)
        paramPanelWindow.lbBehaviors.setText(text)
        for w in (
            paramPanelWindow.lwSubjects,
            paramPanelWindow.pbSelectAllSubjects,
            paramPanelWindow.pbUnselectAllSubjects,
            paramPanelWindow.pbReverseSubjectsSelection,
            paramPanelWindow.lbSubjects,
            paramPanelWindow.cbIncludeModifiers,
            paramPanelWindow.cbExcludeBehaviors,
            paramPanelWindow.frm_time,
            paramPanelWindow.frm_time_bin_size,
        ):
            w.setVisible(False)

        gui_utilities.restore_geometry(paramPanelWindow, "filter behaviors", (800, 600))

        # behaviors filtered
        if table == cfg.ETHOGRAM:
            filtered_behaviors = [self.twEthogram.item(i, 1).text() for i in range(self.twEthogram.rowCount())]
        else:
            filtered_behaviors = []

        if cfg.BEHAVIORAL_CATEGORIES in self.pj:
            categories = self.pj[cfg.BEHAVIORAL_CATEGORIES][:]
            # check if behavior not included in a category
            if "" in [
                self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CATEGORY]
                for idx in self.pj[cfg.ETHOGRAM]
                if cfg.BEHAVIOR_CATEGORY in self.pj[cfg.ETHOGRAM][idx]
            ]:
                categories += [""]
        else:
            categories = ["###no category###"]

        for category in categories:
            if category == "###no category###":
                continue
            if category == "":
                paramPanelWindow.item = QListWidgetItem("No category")
                paramPanelWindow.item.setData(34, "No category")
            else:
                paramPanelWindow.item = QListWidgetItem(category)
                paramPanelWindow.item.setData(34, category)

            font = QFont()
            font.setBold(True)
            paramPanelWindow.item.setFont(font)
            paramPanelWindow.item.setData(33, "category")
            paramPanelWindow.item.setData(35, False)

            paramPanelWindow.lwBehaviors.addItem(paramPanelWindow.item)

            # check if behavior type must be shown
            for behavior in [self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] for x in util.sorted_keys(self.pj[cfg.ETHOGRAM])]:
                if project_functions.event_type(behavior, self.pj[cfg.ETHOGRAM]) not in behavior_type:
                    continue

                if (categories == ["###no category###"]) or (
                    behavior
                    in [
                        self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE]
                        for x in self.pj[cfg.ETHOGRAM]
                        if cfg.BEHAVIOR_CATEGORY in self.pj[cfg.ETHOGRAM][x] and self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CATEGORY] == category
                    ]
                ):
                    paramPanelWindow.item = QListWidgetItem(behavior)
                    if behavior in filtered_behaviors:
                        paramPanelWindow.item.setCheckState(Qt.CheckState.Checked)
                    else:
                        paramPanelWindow.item.setCheckState(Qt.CheckState.Unchecked)

                    if category != "###no category###":
                        paramPanelWindow.item.setData(33, "behavior")
                        if category == "":
                            paramPanelWindow.item.setData(34, "No category")
                        else:
                            paramPanelWindow.item.setData(34, category)

                    paramPanelWindow.lwBehaviors.addItem(paramPanelWindow.item)

        if paramPanelWindow.exec_():
            gui_utilities.save_geometry(paramPanelWindow, "filter behaviors")

            if table == cfg.ETHOGRAM:
                self.load_behaviors_in_twEthogram(paramPanelWindow.selectedBehaviors)
                if self.observationId and set(paramPanelWindow.selectedBehaviors) != set(filtered_behaviors):
                    self.project_changed()
                # update coding pad
                if hasattr(self, "codingpad"):
                    self.codingpad.filtered_behaviors = [self.twEthogram.item(i, 1).text() for i in range(self.twEthogram.rowCount())]
                    self.codingpad.compose()
                return False, []
            else:
                return False, paramPanelWindow.selectedBehaviors
        else:
            return True, []

    def filter_subjects(self):
        """
        allow user to select subjects to show in the subjects widget
        """

        paramPanelWindow = param_panel.Param_panel()
        paramPanelWindow.setWindowTitle("Select the subjects to show in the subjects list")
        paramPanelWindow.lbBehaviors.setText("Subjects")

        for w in [
            paramPanelWindow.lwSubjects,
            paramPanelWindow.pbSelectAllSubjects,
            paramPanelWindow.pbUnselectAllSubjects,
            paramPanelWindow.pbReverseSubjectsSelection,
            paramPanelWindow.lbSubjects,
            paramPanelWindow.cbIncludeModifiers,
            paramPanelWindow.cbExcludeBehaviors,
            paramPanelWindow.frm_time,
            paramPanelWindow.frm_time_bin_size,
        ]:
            w.setVisible(False)

        gui_utilities.restore_geometry(paramPanelWindow, "filter subjects", (800, 600))

        # subjects filtered
        filtered_subjects = [self.twSubjects.item(i, cfg.EVENT_SUBJECT_FIELD_IDX).text() for i in range(self.twSubjects.rowCount())]

        for subject in [self.pj[cfg.SUBJECTS][x][cfg.SUBJECT_NAME] for x in util.sorted_keys(self.pj[cfg.SUBJECTS])]:
            paramPanelWindow.item = QListWidgetItem(subject)
            if subject in filtered_subjects:
                paramPanelWindow.item.setCheckState(Qt.CheckState.Checked)
            else:
                paramPanelWindow.item.setCheckState(Qt.CheckState.Unchecked)

            paramPanelWindow.lwBehaviors.addItem(paramPanelWindow.item)

        if paramPanelWindow.exec_():
            self.load_subjects_in_twSubjects(paramPanelWindow.selectedBehaviors)
            if self.observationId and set(paramPanelWindow.selectedBehaviors) != set(filtered_subjects):
                self.project_changed()

            gui_utilities.save_geometry(paramPanelWindow, "filter subjects")

            # update subjects pad
            if hasattr(self, "subjects_pad"):
                self.subjects_pad.filtered_subjects = [
                    self.twSubjects.item(i, cfg.EVENT_SUBJECT_FIELD_IDX).text() for i in range(self.twSubjects.rowCount())
                ]
                self.subjects_pad.compose()

    def _audio_cache_dir(self) -> str | None:
        return self.ffmpeg_cache_dir if self.ffmpeg_cache_dir and os.path.isdir(self.ffmpeg_cache_dir) else None

    def _active_audio_start_s(self) -> float:
        obs = self.pj.get(cfg.OBSERVATIONS, {}).get(getattr(self, "observationId", ""), {})
        start_s = float(dec(obs.get(cfg.TIME_OFFSET, 0)))
        if getattr(self, "dw_player", None):
            p_idx = self.current_media_path(0)[0]
            if p_idx is None:
                p_idx = getattr(getattr(self.dw_player[0], "player", None), "playlist_pos", None)
            durs = getattr(self.dw_player[0], "media_durations", None) or ()
            if p_idx and p_idx > 0 and durs:
                start_s += sum(durs[:p_idx]) / 1000.0
        return start_s

    def _on_waveform_peaks_ready(self, media_path: str, pyramid) -> None:
        if getattr(self, "plot_events", None) is None or (self.dw_player and self.current_media_path(0)[1] != media_path):
            return
        mins, maxs, dur = pyramid.normalized_overview()
        self.plot_events.set_audio_peaks(mins, maxs, dur, media_path=media_path, start_time_s=MainWindow._active_audio_start_s(self))

    def _sync_timeline_audio_peaks(self) -> None:
        if getattr(self, "plot_events", None) is None:
            return
        cur_path = self.current_media_path(0)[1] if self.dw_player else ""
        wf = self.waveform.get(cur_path)
        if wf is not None and getattr(wf, "pyramid", None) is not None:
            mins, maxs, dur = wf.pyramid.normalized_overview()
            self.plot_events.set_audio_peaks(mins, maxs, dur, media_path=cur_path, start_time_s=MainWindow._active_audio_start_s(self))
        else:
            self.plot_events.set_audio_peaks(None, None, 0.0)

    def show_plot_widget_action_triggered(self, plot_type: str, warning: bool = False) -> None:
        if plot_type == cfg.SPECTROGRAM_PLOT:
            for w in self.spectro.values():
                w.hidden = not self.actionShow_spectrogram.isChecked()
        if plot_type == cfg.WAVEFORM_PLOT:
            for w in self.waveform.values():
                w.hidden = not self.actionShow_the_sound_waveform.isChecked()
        self.plot_timer_out()

    def show_plot_widget(self, plot_type: str, warning: bool = False) -> None:
        """Show plot widgets (spectrogram, waveform, plot events), creating plot_events if needed."""
        logger.debug("function: show_plot_widget")
        if plot_type not in (cfg.WAVEFORM_PLOT, cfg.SPECTROGRAM_PLOT, cfg.EVENTS_PLOT):
            logger.critical(f"Error on plot type: {plot_type}")
            return
        if (self.playerType == cfg.LIVE or self.playerType in cfg.VIEWERS) and plot_type in (cfg.WAVEFORM_PLOT, cfg.SPECTROGRAM_PLOT):
            QMessageBox.warning(self, cfg.programName, f"The sound signal visualization is not available in <b>{self.playerType}</b> mode")
            return
        if plot_type in (cfg.SPECTROGRAM_PLOT, cfg.WAVEFORM_PLOT):
            is_wf = plot_type == cfg.WAVEFORM_PLOT
            widgets = self.waveform if is_wf else self.spectro
            visible = self.actionShow_the_sound_waveform.isChecked() if is_wf else self.actionShow_spectrogram.isChecked()
            for w in widgets.values():
                w.hidden = not visible
                if not visible:
                    getattr(w, "cancel", lambda: None)()
                    w.hide()
            if not visible:
                return
            for player, media_list in self.pj[cfg.OBSERVATIONS][self.observationId][cfg.FILE].items():
                if not media_list:
                    continue
                _, current_media_path_ = self.current_media_path(int(player) - 1)
                for media in media_list:
                    if (w := widgets.get(mfp := project_functions.full_path(media, self.projectFileName))) is not None:
                        w.show() if (mfp == current_media_path_ and not w.hidden) else w.hide()
        if plot_type == cfg.EVENTS_PLOT:
            if not hasattr(self, "plot_events"):
                logger.debug("create real-time events timeline widget")
                pe = self.plot_events = timeline_widget.TimelineWidget()
                pe.setWindowFlags((pe.windowFlags() | Qt.WindowType.WindowStaysOnTopHint) & ~Qt.WindowMinimizeButtonHint)
                pe.groupby, pe.interval, pe.cursor_color, pe.observation_type = "behaviors", 60, cfg.REALTIME_PLOT_CURSOR_COLOR, self.playerType
                pe.point_event_plot_duration, pe.point_event_plot_color = cfg.POINT_EVENT_PLOT_DURATION, cfg.POINT_EVENT_PLOT_COLOR
                pe.state_events_list = util.state_behavior_codes(self.pj[cfg.ETHOGRAM])
                pe.behav_color = {
                    b: (
                        c if (c := util.behavior_user_color(self.pj[cfg.ETHOGRAM], b)) is not None
                        else cfg.BEHAVIORS_PLOT_COLORS[i % len(cfg.BEHAVIORS_PLOT_COLORS)]
                    )
                    for i, b in enumerate(util.all_behaviors(self.pj[cfg.ETHOGRAM]))
                }
                pe.sendEvent.connect(self.signal_from_widget)
            self._bind_timeline_widget(self.plot_events)
            if hasattr(self, "_sync_timeline_audio_peaks"):
                self._sync_timeline_audio_peaks()
            self.plot_events.show()
            self.update_realtime_plot(force_plot=True)
            if self.playerType == cfg.MEDIA and self.dw_player and not self.dw_player[0].player.pause:
                self.plot_timer.start()

    def _timeline_seek(self, obs_local_time: dec) -> None:
        if self.playerType == cfg.MEDIA and self.observationId:
            self.seek_mediaplayer(obs_local_time)
            self.update_visualizations()

    def _estimate_frame_index(self, obs: dict, obs_local_time: dec) -> int | None:
        files = list((obs.get(cfg.FILE) or {}).get("1") or ())
        mi = obs.get(cfg.MEDIA_INFO) or {}
        mi_len, mi_fps, dw0 = mi.get(cfg.LENGTH) or {}, mi.get(cfg.FPS) or {}, (getattr(self, "dw_player", None) or (None,))[0]
        durs = getattr(dw0, "media_durations", None) or (
            [float(mi_len[f]) * 1000.0 for f in files] if (files and all(f in mi_len for f in files))
            else [float(v) * 1000.0 for v in mi_len.values()]
        )
        clip_idx, local_s = playback_sync.resolve_playlist_position(obs_local_time, durs)
        clip_key = files[clip_idx] if clip_idx < len(files) else None
        for src in (getattr(dw0, "fps", None), mi_fps):
            cand = src if isinstance(src, (int, float)) else (
                src[clip_key] if (isinstance(src, dict) and clip_key in src)
                else (list(src.values())[clip_idx if clip_idx < len(src) else 0] if (isinstance(src, dict) and src) else None)
            )
            if isinstance(cand, (int, float)) and not isinstance(cand, bool) and cand > 0:
                return round(local_s * dec(str(cand)))
        return None

    def _timeline_commit_edit(self, row_idx: int, new_time: dec) -> None:
        if not self.observationId or self.observationId not in self.pj.get(cfg.OBSERVATIONS, {}):
            return
        store = event_store_mod.for_window(self)
        if not (0 <= row_idx < len(store.events)):
            return
        quantized, old_row = new_time.quantize(dec("0.001")), store.events[row_idx]
        if old_row[cfg.EVENT_TIME_FIELD_IDX] == quantized or store.has_duplicate(
            quantized, old_row[cfg.EVENT_SUBJECT_FIELD_IDX], old_row[cfg.EVENT_BEHAVIOR_FIELD_IDX]
        ):
            return
        updated_row = old_row[:]
        updated_row[cfg.EVENT_TIME_FIELD_IDX] = quantized
        obs, fcol = self.pj[cfg.OBSERVATIONS][self.observationId], cfg.PJ_OBS_FIELDS[cfg.MEDIA][cfg.FRAME_INDEX]
        if (
            obs.get(cfg.TYPE, getattr(self, "playerType", None)) == cfg.MEDIA
            and len(updated_row) > fcol
            and isinstance(updated_row[fcol], (int, float))
            and not isinstance(updated_row[fcol], bool)
        ):
            est = MainWindow._estimate_frame_index(self, obs, max(dec(0), quantized - dec(obs.get(cfg.TIME_OFFSET, 0))))
            updated_row[fcol] = cfg.NA if est is None else est
        with event_undo.capture_deltas(self, store, "Move event"):
            store.replace(row_idx, updated_row, keep_sorted=True)
        event_undo.mark_undoable_change(self)

    def _bind_timeline_widget(self, widget) -> None:
        if not self.observationId or self.observationId not in self.pj.get(cfg.OBSERVATIONS, {}):
            return
        obs = self.pj[cfg.OBSERVATIONS][self.observationId]
        widget.observation_type = self.playerType
        widget.set_event_store(
            event_store_mod.for_window(self), time_offset=dec(obs.get(cfg.TIME_OFFSET, 0)),
            seek_cb=self._timeline_seek, commit_edit_cb=self._timeline_commit_edit,
        )

    def update_realtime_plot(self, force_plot: bool = False):
        """Update real-time events plot (if any)."""
        if hasattr(self, "plot_events") and self.observationId and self.plot_events.isVisible():
            obs, store = self.pj[cfg.OBSERVATIONS][self.observationId], event_store_mod.for_window(self)
            if getattr(self.plot_events, "event_store", None) is not store:
                self._bind_timeline_widget(self.plot_events)
            if not (ct := self.getLaps()).is_nan():
                self.plot_events.plot_events(float(ct + dec(obs.get(cfg.TIME_OFFSET, 0))), force_plot)

    def plot_timer_out(self):
        """Timer for plotting visualizations: spectrogram, waveform, plot events."""
        self.update_realtime_plot()
        if self.playerType != cfg.MEDIA or not self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO].get(cfg.PLAYER_PLOT_DISPLAY, {}):
            return
        active = {self.current_media_path(int(p) - 1)[1]: p for p, ml in self.pj[cfg.OBSERVATIONS][self.observationId][cfg.FILE].items() if ml}
        cache_dir = self._audio_cache_dir()
        for checked, widgets, plot_fn, label, use_cache in (
            (self.actionShow_the_sound_waveform.isChecked(), self.waveform, "plot_waveform", "Waveform", True),
            (self.actionShow_spectrogram.isChecked(), self.spectro, "plot_spectro", "Spectrogram", False),
        ):
            for media, w in widgets.items():
                if checked and media in active and not w.hidden:
                    if getattr(w, "media_path", "") != media:
                        w.load_media(media, self.ffmpeg_bin, cache_dir=cache_dir) if use_cache else w.load_media(media, self.ffmpeg_bin)
                    getattr(w, plot_fn)(self.dw_player[int(active[media]) - 1].player.time_pos, window_title=f"{label} of {Path(media).name}")
                    w.show()
                else:
                    if not checked:
                        w.hidden = True
                    getattr(w, "cancel", lambda: None)()
                    w.hide()
        if hasattr(self, "plot_events") and self.dw_player:
            cur0 = self.current_media_path(0)[1]
            if getattr(self.plot_events, "_audio_media_path", "") != cur0 or (
                getattr(self.plot_events, "_audio_min", None) is not None
                and getattr(self.plot_events, "_audio_start_s", None) != MainWindow._active_audio_start_s(self)
            ):
                self._sync_timeline_audio_peaks()

    def show_data_files(self):
        """Show plot of data files (if any)."""
        for idx in self.plot_data:
            self.plot_data[idx].show()

    def hide_data_files(self):
        """Hide plot of data files (if any)."""
        for idx in self.plot_data:
            self.plot_data[idx].hide()

    def modifiers_coding_map_creator(self):
        """Show modifiers coding map creator window and hide program main window."""
        self.mapCreatorWindow = modifier_coding_map_creator.ModifiersMapCreatorWindow()
        self.mapCreatorWindow.move(self.pos())
        self.mapCreatorWindow.resize(cfg.CODING_MAP_RESIZE_W, cfg.CODING_MAP_RESIZE_H)
        self.mapCreatorWindow.show()

    def behaviors_coding_map_creator_signal_addtoproject(self, behav_coding_map):
        """
        add the behav coding map received from behav_coding_map_creator to current project

        Args:
            behav_coding_map (dict):
        """

        if not self.project:
            QMessageBox.warning(
                self,
                cfg.programName,
                "No project found",
                QMessageBox.StandardButton.Ok,
                QMessageBox.StandardButton.NoButton,
            )
            return

        if cfg.BEHAVIORS_CODING_MAP not in self.pj:
            self.pj[cfg.BEHAVIORS_CODING_MAP] = []

        if [bcm for bcm in self.pj[cfg.BEHAVIORS_CODING_MAP] if bcm["name"] == behav_coding_map["name"]]:
            response = dialog.MessageDialog(
                f"{cfg.programName} - Behaviors map creator",
                (
                    "The current project already contains a behaviors coding map "
                    f"with the same name (<b>{behav_coding_map['name']}</b>).<br>"
                    "What do you want to do?"
                ),
                ("Replace the coding map", cfg.CANCEL),
            )
            if response == cfg.CANCEL:
                return

            for idx, bcm in enumerate(self.pj[cfg.BEHAVIORS_CODING_MAP]):
                if bcm["name"] == behav_coding_map["name"]:
                    break
            self.pj[cfg.BEHAVIORS_CODING_MAP][idx] = dict(behav_coding_map)
            self.project_changed()
            return

        self.pj[cfg.BEHAVIORS_CODING_MAP].append(behav_coding_map)
        QMessageBox.information(
            self,
            cfg.programName,
            f"The behaviors coding map <b>{behav_coding_map['name']}</b> was added to current project",
        )
        self.project_changed()

    def actionCheckUpdate_activated(self, flagMsgOnlyIfNew=False):
        """
        Check BORIS-next GitHub releases for updates (read-only, never overwrites in place).
        """

        import urllib.error
        import urllib.request

        releases_url = "https://github.com/elgorrion/boris-next/releases"
        api_url = "https://api.github.com/repos/elgorrion/boris-next/releases/latest"
        try:
            req = urllib.request.Request(api_url, headers={"Accept": "application/vnd.github+json", "User-Agent": "boris-next"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                config_file.save(self, lastCheckForNewVersion=int(time.mktime(time.localtime())))
                if not flagMsgOnlyIfNew:
                    QMessageBox.information(
                        self,
                        cfg.programName,
                        f"You are running BORIS-next (base v. <b>{__version__}</b>).<br><br>"
                        f'Check <a href="{releases_url}">{releases_url}</a> for releases.',
                    )
                return
            if not flagMsgOnlyIfNew:
                QMessageBox.warning(self, cfg.programName, "Can not check for updates. Check your connection.")
            return
        except (OSError, ValueError, urllib.error.URLError):
            if not flagMsgOnlyIfNew:
                QMessageBox.warning(self, cfg.programName, "Can not check for updates. Check your connection.")
            return

        # record check timestamp
        config_file.save(self, lastCheckForNewVersion=int(time.mktime(time.localtime())))

        tag = str(payload.get("tag_name") or "").lstrip("vV")
        html_url = str(payload.get("html_url") or releases_url)
        if tag and util.versiontuple(tag) > util.versiontuple(__version__):
            QMessageBox.information(
                self,
                cfg.programName,
                f"A new BORIS-next release is available: <b>{tag}</b>.<br><br>"
                f'Download it from <a href="{html_url}">{html_url}</a>.',
            )
        elif not flagMsgOnlyIfNew:
            QMessageBox.information(
                self,
                cfg.programName,
                f"You are running the latest version: <b>{__version__}</b>.",
            )

    def _reset_playback_sync(self) -> None:
        self._observer_coalescer.reset()
        self._multicam_sync.reset(user_speed=float(getattr(self, "play_rate", 1.0)))
        self._pending_playlist_seek.clear()
        self._pending_seek_retry_scheduled.clear()
        self._applied_master_seek = None
        self._last_geom_frame = None

    def _apply_pending_playlist_seek(self, player: int, *, from_retry: bool = False) -> float | None:
        pending = self._pending_playlist_seek.get(player)
        if pending is None or not (0 <= player < len(self.dw_player)):
            if player > 0 and self.geometric_measurements_mode:
                geometric_measurement.refresh_overlays_if_changed(self)
            return None
        target_idx, target_local_s = pending
        mpv_player = self.dw_player[player].player
        if mpv_player.playlist_pos != target_idx or mpv_player.time_pos is None:
            return None
        try:
            playback_sync.exact_seek(mpv_player, target_local_s)
        except (SystemError, RuntimeError, OSError):
            logger.debug("Retrying deferred playlist seek for player #%d after transient error", player + 1)
            if not from_retry:
                self._schedule_pending_seek_retry(player, delay_ms=15, attempt=0)
            return None
        self._pending_playlist_seek.pop(player, None)
        if player == 0:
            self._applied_master_seek = (target_idx, target_local_s)
            if self.observationId and not self._in_mpv_timer_out:
                self.mpv_timer_out(value=target_local_s, force=True)
        elif self.geometric_measurements_mode:
            geometric_measurement.refresh_overlays_if_changed(self)
        return target_local_s

    def _schedule_pending_seek_retry(self, player: int, delay_ms: int = 0, attempt: int = 0) -> None:
        if player in self._pending_seek_retry_scheduled or player not in self._pending_playlist_seek:
            return
        self._pending_seek_retry_scheduled.add(player)

        def _tick(p: int = player, n: int = attempt) -> None:
            self._pending_seek_retry_scheduled.discard(p)
            if p not in self._pending_playlist_seek:
                return
            if self._apply_pending_playlist_seek(p, from_retry=True) is None and n < 40 and p in self._pending_playlist_seek:
                self._schedule_pending_seek_retry(p, delay_ms=15, attempt=n + 1)

        QTimer.singleShot(delay_ms, _tick)

    def _flush_pending_playlist_seeks(self) -> dict[int, float]:
        applied: dict[int, float] = {}
        for player_idx in tuple(self._pending_playlist_seek):
            sought = self._apply_pending_playlist_seek(player_idx)
            if sought is not None:
                applied[player_idx] = sought
        return applied

    def _seek_player_playlist_item(self, player: int, target_idx: int, item_time_s: dec) -> None:
        mpv_player = self.dw_player[player].player
        target_local_s = float(item_time_s)
        if mpv_player.playlist_pos == target_idx and mpv_player.time_pos is not None:
            self._pending_playlist_seek.pop(player, None)
            try:
                playback_sync.exact_seek(mpv_player, target_local_s)
            except (SystemError, RuntimeError, OSError):
                logger.debug("Deferring same-item playlist seek for player #%d after transient error", player + 1)
                self._pending_playlist_seek[player] = (target_idx, target_local_s)
                self._schedule_pending_seek_retry(player, delay_ms=15, attempt=0)
                return
            if player == 0:
                self._applied_master_seek = None
            return

        if mpv_player.playlist_pos != target_idx:
            was_paused = bool(mpv_player.pause)
            mpv_player.playlist_pos = target_idx
            if was_paused:
                mpv_player.pause = True

        self._pending_playlist_seek[player] = (target_idx, target_local_s)
        if mpv_player.playlist_pos == target_idx and mpv_player.time_pos is not None:
            try:
                playback_sync.exact_seek(mpv_player, target_local_s)
            except (SystemError, RuntimeError, OSError):
                logger.debug("Deferring playlist seek for player #%d until media loads", player + 1)
            else:
                if mpv_player.time_pos is not None and abs(mpv_player.time_pos - target_local_s) <= 0.05:
                    self._pending_playlist_seek.pop(player, None)
                    if player == 0:
                        self._applied_master_seek = None
                    return

        self._schedule_pending_seek_retry(player, delay_ms=0, attempt=0)

    def seek_mediaplayer(self, new_time: dec, player: int = 0) -> int | None:
        """
        change media position in player

        Args:
            new_time (dec): time in seconds

        Returns:
            int: error code:
                0 OK
                1 time greater than duration

        """
        logger.debug(f"paused? {self.is_playing()}")

        dw = self.dw_player[player]
        playlist_count = dw.player.playlist_count
        if not playlist_count:
            return None

        target_s = playback_sync.to_decimal(new_time)
        try:
            if playlist_count == 1:
                duration_ = dw.player.duration
                if duration_ is None:
                    logger.debug("seek_mediaplayer skipped: media duration is not available yet")
                    return None
                if target_s >= playback_sync.to_decimal(duration_):
                    return 1

                clamped_s = max(dec(0), target_s)
                if player == 0:
                    self._applied_master_seek = None
                    self._observer_coalescer.clear_eof()
                playback_sync.exact_seek(dw.player, float(clamped_s))

                if player == 0:
                    if not self.user_move_slider and duration_ > 0:
                        pos_now = dw.player.time_pos
                        if pos_now is not None:
                            self.video_slider.setValue(round(pos_now / duration_ * (cfg.SLIDER_MAXIMUM - 1)))
                    self.mpv_timer_out(value=float(clamped_s), force=True)
                return 0

            media_durations = dw.media_durations
            total_s = playback_sync.total_duration_s(media_durations) if media_durations else dw.cumul_media_durations_sec[-1]
            if target_s >= total_s:
                QMessageBox.warning(
                    self,
                    cfg.programName,
                    f"The indicated position is greater than the total media duration ({util.seconds2time(total_s)})",
                )
                return 1

            clamped_s = max(dec(0), target_s)
            target_idx, local_s = playback_sync.resolve_playlist_position(clamped_s, media_durations)
            if player == 0:
                self._observer_coalescer.clear_eof()
            self._seek_player_playlist_item(player, target_idx, local_s)

            if player == 0:
                if not self.user_move_slider and dw.player.time_pos is not None and dw.player.duration:
                    self.video_slider.setValue(round(dw.player.time_pos / dw.player.duration * (cfg.SLIDER_MAXIMUM - 1)))
                self.mpv_timer_out(value=float(local_s) if dw.player.playlist_pos == target_idx else None, force=True)
            return 0
        except Exception as e:
            print(f"error in seek mediaplayer function: {e}")
            return 0

    def jump_to(self) -> None:
        """
        jump to the user specified media position
        """

        if self.playerType != cfg.MEDIA:
            return

        jt = dialog.Ask_time(0)
        jt.setWindowTitle("Jump to specific time")
        jt.label.setText("Set the time")
        if self.config_param["time_format"] == cfg.S:
            jt.time_widget.rb_seconds.setChecked(True)
            jt.time_widget.le_seconds.setFocus()
        if self.config_param["time_format"] == cfg.HHMMSS:
            jt.time_widget.rb_time.setChecked(True)

        if jt.exec():
            new_time = jt.time_widget.get_time()
            if new_time < 0:
                return
            self.seek_mediaplayer(new_time)
            self.update_visualizations()

    def previous_media_file(self):
        """
        go to previous media file (if any)
        """

        logger.debug("previous media file")

        if self.playerType == cfg.MEDIA:
            # if len(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.FILE][cfg.PLAYER1]) == 1:
            #    self.seek_mediaplayer(dec(0))
            #    return

            playlist_pos = self.dw_player[0].player.playlist_pos
            playlist_count = self.dw_player[0].player.playlist_count
            if playlist_pos is None or playlist_count is None:
                return

            # check if media not first media
            if playlist_pos > 0:
                self.dw_player[0].player.playlist_prev()

            elif playlist_count == 1:
                self.seek_mediaplayer(dec(0))

        if self.playerType == cfg.IMAGES:
            if len(self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.DIRECTORIES_LIST, [])) <= 1:
                return
            if self.image_idx == 0:
                return

            current_dir = Path(self.images_list[self.image_idx]).parent
            for image_path in self.images_list[self.image_idx - 1 :: -1]:
                if Path(image_path).parent != current_dir:
                    self.image_idx = self.images_list.index(image_path)

                    # seek to first image of directory
                    current_dir2 = Path(self.images_list[self.image_idx]).parent
                    for image_path2 in self.images_list[self.image_idx - 1 :: -1]:
                        if Path(image_path2).parent != current_dir2:
                            self.image_idx = self.images_list.index(image_path2) + 1
                            break
                        if self.images_list.index(image_path2) == 0:
                            self.image_idx = 0
                            break

                    self.extract_frame(self.dw_player[0])
                    break

    def next_media_file(self):
        """
        go to next media file (if any) in first player
        """

        logger.debug("next media file")

        if self.playerType == cfg.MEDIA:
            if len(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.FILE][cfg.PLAYER1]) == 1:
                return

            if self.dw_player[0].player.playlist_pos is None:
                return

            # check if media not last media
            if self.dw_player[0].player.playlist_pos < self.dw_player[0].player.playlist_count - 1:
                self.dw_player[0].player.playlist_next()

            else:
                if self.dw_player[0].player.playlist_count == 1:
                    self.statusbar.showMessage("There is only one media file", 5000)

            self.update_visualizations()

        if self.playerType == cfg.IMAGES:
            if len(self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.DIRECTORIES_LIST, [])) <= 1:
                return
            current_dir = Path(self.images_list[self.image_idx]).parent
            for image_path in self.images_list[self.image_idx + 1 :]:
                if Path(image_path).parent != current_dir:
                    self.image_idx = self.images_list.index(image_path)
                    self.extract_frame(self.dw_player[0])
                    break

    def set_volume(self, nplayer, new_volume):
        """
        set volume for player nplayer

        Args:
            nplayer (str): player to set
            new_volume (int): volume to set
        """
        if self.playerType == cfg.MEDIA:
            logger.debug(f"set volume to {new_volume}")
            self.dw_player[nplayer].player.volume = new_volume
            if (stage := getattr(self, "studio_stage", None)) is not None and nplayer == self.current_player:
                stage.sync_active_player()

    def set_mute(self, nplayer):
        """
        set mute on/off for player nplayer

        Args:
            nplayer (str): player to mute
        """
        if self.playerType == cfg.MEDIA:
            dw = self.dw_player[nplayer]
            enabled = getattr(dw, "_media_enabled", True)
            new_mute = not bool(dw.player.mute if enabled else getattr(dw, "_user_muted", False))
            dw._user_muted = new_mute
            if enabled:
                dw.player.mute = new_mute
                dw._mute_forced_by_disable = False
            logger.debug(f"{nplayer} set mute {'ON' if dw.player.mute else 'OFF'}")
            if (stage := getattr(self, "studio_stage", None)) is not None and nplayer == self.current_player:
                stage.sync_active_player()

    def automatic_backup(self):
        """
        save project every x minutes if observation is running
        and if the project file name is defined
        """

        if self.observationId and self.projectFileName:
            if not self.save_project_json(self.projectFileName, is_autosave=True):
                logger.info("project autosaved")
            else:
                logger.warning("Error autosaving project")
        else:
            logger.debug((f"project not autosaved: observation id: {self.observationId} project file name: {self.projectFileName}"))

    def update_subject(self, subject: str) -> None:
        """
        update the self.currentSubject variable with subject
        update label lbFocalSubject with subject

        Args:
            subject (str): subject
        """
        if (not subject) or (subject == cfg.NO_FOCAL_SUBJECT) or (self.currentSubject == subject):
            self.currentSubject = ""
            self.lbFocalSubject.setText(cfg.NO_FOCAL_SUBJECT)
        else:
            self.currentSubject = subject
            self.lbFocalSubject.setText(f" Focal subject: <b>{self.currentSubject}</b>")
        if (ci := getattr(self, "coding_inspector", None)) is not None:
            ci.refresh_active_states()

    def extract_frame(self, dw) -> None:
        """
        for MEDIA obs: extract frame from video and visualize it in frame_viewer
        for IMAGES obs: load picture and visualize it in frame_viewer, extract EXIF Date/Time Original tag if available
        """

        logger.debug("extract_frame")

        if self.playerType == cfg.MEDIA:
            dw.frame_viewer.setPixmap(
                util.pil2pixmap(dw.player.screenshot_raw()).scaled(
                    dw.frame_viewer.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            )

        if self.playerType == cfg.IMAGES:
            if self.image_idx >= len(self.images_list):
                QMessageBox.critical(
                    None,
                    cfg.programName,
                    ("The picture directory has changed since the creation of observation."),
                    QMessageBox.StandardButton.Ok,
                    QMessageBox.StandardButton.NoButton,
                )
                return

            pixmap = QPixmap(self.images_list[self.image_idx])
            self.current_image_size = (pixmap.size().width(), pixmap.size().height())

            msg = f"Image index: <b>{self.image_idx + 1} / {len(self.images_list)}</b>"

            # extract EXIF tag
            if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.USE_EXIF_DATE, False):
                date_time_original = util.extract_exif_DateTimeOriginal(self.images_list[self.image_idx])

                if date_time_original != -1:
                    msg += f"<br>EXIF Date/Time Original: <b>{datetime.datetime.fromtimestamp(date_time_original):%Y-%m-%d %H:%M:%S}</b>"

                    if self.image_idx == 0:
                        self.image_time_ref = date_time_original

                    if self.image_time_ref is not None:
                        seconds_from_1st = date_time_original - self.image_time_ref

                    if self.config_param["time_format"] == cfg.HHMMSS:
                        seconds_from_1st_formated = util.seconds2time(seconds_from_1st).split(".")[0]  # remove milliseconds
                    else:
                        seconds_from_1st_formated = seconds_from_1st

                else:
                    msg += "<br>EXIF Date/Time Original: <b>NA</b>"
                    seconds_from_1st_formated = cfg.NA

                msg += f"<br>Time from 1st image: <b>{seconds_from_1st_formated}</b>"

            # image path
            if getattr(self, "blind_mode_enabled", False):
                msg += "<br><br>Directory: <b>Masked</b>"
                msg += "<br>File name: <b>Masked</b>"
            else:
                msg += f"<br><br>Directory: <b>{Path(self.images_list[self.image_idx]).parent}</b>"
                msg += f"<br>File name: <b>{Path(self.images_list[self.image_idx]).name}</b>"
            msg += f"<br><small>Image resolution: <b>{pixmap.size().width()}x{pixmap.size().height()}</b></small>"

            self.lb_current_media_time.setText(msg)

            dw.frame_viewer.setPixmap(pixmap.scaled(dw.frame_viewer.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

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

        self.lbCurrentStates.setText(theme.format_state_badges_html(self.currentStates[subject_idx], getattr(self, "_active_theme", None)))
        # show current states in subjects table
        self.show_current_states_in_subjects_table()
        if (stage := getattr(self, "studio_stage", None)) is not None and self.playerType == cfg.IMAGES:
            stage.sync_images_state()

    def frame_image_clicked(self, n_player, event) -> None:
        geometric_measurement.image_clicked(self, n_player, event)

    def timer_plot_data_out(self, w) -> None:
        """
        update plot in w (Plot_data class)
        triggered by timers in self.ext_data_timer_list
        """
        w.update_plot(self.getLaps())

    def signal_from_widget(self, event) -> None:
        """
        The keypress event is received from widget and reemitted
        """
        self.keyPressEvent(event)

    def reload_frame(self) -> None:
        """
        receive signal to reload frames from geometric measurements
        """

        # reload frame
        if self.playerType == cfg.IMAGES:
            if self.image_idx < len(self.images_list) - 1:
                self.extract_frame(self.dw_player[0])

        if self.playerType == cfg.MEDIA:
            for idx, dw in enumerate(self.dw_player):
                if geometric_measurement._is_dock_enabled(self, idx, dw) and not geometric_measurement._is_opengl_video_dock(self, dw):
                    self.extract_frame(dw)

        geometric_measurement.redraw_measurements(self)

    def save_picture_with_measurements(self, mode: str) -> None:
        """
        receive signal to save picture from geometric measurements
        """

        from .qt_media_player import paint_geometric_vectors

        def draw_element(painter, element):
            dev = painter.device()
            w, h = float(dev.width()), float(dev.height())
            paint_geometric_vectors(painter, QRectF(0.0, 0.0, w, h), w, h, [element])
            return painter

        output_dir = QFileDialog.getExistingDirectory(
            self,
            "Select a directory to save the frames",
            os.path.expanduser("~"),
            options=QFileDialog.Option.ShowDirsOnly,
        )
        if not output_dir:
            return

        if mode == "current":
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
                pixmap = QPixmap(self.images_list[self.image_idx])
                # draw measurements
                # RADIUS = 6
                painter = QPainter()
                painter.begin(pixmap)
                for element in self.measurement_w.draw_mem.get(self.image_idx, []):
                    painter = draw_element(painter, element)
                painter.end()

                image_file_path = str(Path(output_dir) / f"{Path(self.images_list[self.image_idx]).stem}.jpg")
                # check if file already exists
                if Path(image_file_path).is_file():
                    if (
                        dialog.MessageDialog(cfg.programName, f"The file {image_file_path} already exists.", (cfg.CANCEL, cfg.OVERWRITE))
                        == cfg.CANCEL
                    ):
                        return

                pixmap.save(image_file_path, "JPG")

            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
                for n_player, dw in enumerate(self.dw_player):
                    pixmap = util.pil2pixmap(dw.player.screenshot_raw())

                    p = Path(dw.player.playlist[dw.player.playlist_pos]["filename"])
                    image_file_path = str(Path(output_dir) / f"{p.stem}_{n_player}_{dw.player.estimated_frame_number:06}.jpg")

                    # draw measurements
                    # RADIUS = 6
                    painter = QPainter()
                    painter.begin(pixmap)

                    for element in self.measurement_w.draw_mem.get(dw.player.estimated_frame_number, []):
                        if element["player"] != n_player:
                            continue
                        painter = draw_element(painter, element)

                    painter.end()
                    # check if file already exists
                    if Path(image_file_path).is_file():
                        if (
                            dialog.MessageDialog(
                                cfg.programName, f"The file {image_file_path} already exists.", (cfg.CANCEL, cfg.OVERWRITE)
                            )
                            == cfg.CANCEL
                        ):
                            return

                    pixmap.save(image_file_path, "JPG")

        if mode == "all":
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
                for frame_idx in self.measurement_w.draw_mem:
                    pixmap = QPixmap(self.images_list[frame_idx])

                    # draw measurements
                    # RADIUS = 6
                    painter = QPainter()
                    painter.begin(pixmap)
                    for element in self.measurement_w.draw_mem.get(frame_idx, []):
                        painter = draw_element(painter, element)
                    painter.end()

                    image_file_path = str(Path(output_dir) / f"{Path(self.images_list[frame_idx]).stem}.jpg")
                    # check if file already exists
                    if Path(image_file_path).is_file():
                        if (
                            dialog.MessageDialog(
                                cfg.programName, f"The file {image_file_path} already exists.", (cfg.CANCEL, cfg.OVERWRITE)
                            )
                            == cfg.CANCEL
                        ):
                            return

                    pixmap.save(image_file_path, "JPG")

            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
                d: dict = {}
                for frame_idx in self.measurement_w.draw_mem:
                    if frame_idx not in d:
                        d[frame_idx] = {}
                    for element in self.measurement_w.draw_mem[frame_idx]:
                        if element["player"] not in d[frame_idx]:
                            d[frame_idx][element["player"]] = []
                        d[frame_idx][element["player"]].append(element)

                for frame_idx in d:
                    for n_player in d[frame_idx]:
                        media_path = Path(
                            self.dw_player[n_player].player.playlist[self.dw_player[n_player].player.playlist_pos]["filename"]
                        )
                        file_name = Path(f"{media_path.stem}_{n_player}_{frame_idx:06}")

                        ffmpeg_command = [
                            self.ffmpeg_bin,
                            "-y",
                            "-i",
                            str(media_path),
                            "-vf",
                            rf"select=gte(n\, {frame_idx})",
                            "-frames:v",
                            "1",
                            str(Path(output_dir) / file_name.with_suffix(".jpg")),
                        ]

                        p = subprocess.Popen(ffmpeg_command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # do not use shell=True!
                        out, error = p.communicate()

                        pixmap = QPixmap(str(Path(output_dir) / file_name.with_suffix(".jpg")))
                        # RADIUS = 6
                        painter = QPainter()
                        painter.begin(pixmap)

                        for element in d[frame_idx][n_player]:
                            painter = draw_element(painter, element)

                        painter.end()
                        # check if file already exists
                        if (Path(output_dir) / file_name.with_suffix(".jpg")).is_file():
                            answer = dialog.MessageDialog(
                                cfg.programName,
                                f"The file {Path(output_dir) / file_name.with_suffix('.jpg')} already exists.",
                                (cfg.CANCEL, cfg.OVERWRITE, cfg.ABORT),
                            )
                            if answer == cfg.CANCEL:
                                continue
                            if answer == cfg.ABORT:
                                return

                        pixmap.save(str(Path(output_dir) / file_name.with_suffix(".jpg")), "JPG")

    def resize_dw(self, dw_id) -> None:
        """
        dockwidget was resized. Adapt overlay if any
        """

        def reduce_opacity(im, opacity):
            """
            Returns an image with reduced opacity.
            opacity = 1 -> 0% transparent
            opacity = 0 -> 100% transparent
            """
            import PIL.ImageEnhance

            if im.mode != "RGBA":
                im = im.convert("RGBA")
            else:
                im = im.copy()
            alpha = im.split()[3]
            alpha = PIL.ImageEnhance.Brightness(alpha).enhance(opacity)
            im.putalpha(alpha)
            return im

        if self.geometric_measurements_mode and 0 <= dw_id < len(self.dw_player):
            dw = self.dw_player[dw_id]
            if geometric_measurement._uses_opengl_overlay(self, dw):
                dw.videoframe.update()

        if self.playerType not in (cfg.MEDIA):
            return

        if not self.observationId:
            return

        if not self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO].get(cfg.OVERLAY, {}):
            return

        try:
            from PIL.ImageQt import Image

            img = Image.open(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.OVERLAY][str(dw_id + 1)]["file name"])
        except Exception:
            return

        w = self.dw_player[dw_id].player.width
        h = self.dw_player[dw_id].player.height

        fw = self.dw_player[dw_id].videoframe.size().width()
        fh = self.dw_player[dw_id].videoframe.size().height()
        if sys.platform.startswith("darwin") or hasattr(self.dw_player[dw_id].videoframe, "set_geometric_overlay"):
            # the mpv OSD (overlay) uses physical pixels
            dpr = self.dw_player[dw_id].videoframe.devicePixelRatioF()
            fw = round(fw * dpr)
            fh = round(fh * dpr)

        if fw / fh <= w / h:
            w_r = fw
            h_r = w_r / (w / h)
            x1 = 0
            y1 = int((fh - h_r) / 2)
            x2 = int(w_r)
            y2 = int(y1 + h_r)

        if fw / fh > w / h:
            h_r = fh
            w_r = h_r * (w / h)
            x1 = int((fw - w_r) / 2)
            y1 = 0
            x2 = int(x1 + w_r)
            y2 = int(h_r)

        img_resized = img.resize((x2 - x1, y2 - y1))

        opacity = -1 / 100 * self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.OVERLAY][str(dw_id + 1)]["transparency"] + 1

        img_resized = reduce_opacity(img_resized, opacity)

        # check position
        x_offset, y_offset = 0, 0
        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.OVERLAY][str(dw_id + 1)]["overlay position"]:
            try:
                x_offset = int(
                    self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.OVERLAY][str(dw_id + 1)]["overlay position"]
                    .split(",")[0]
                    .strip()
                )
                y_offset = int(
                    self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.OVERLAY][str(dw_id + 1)]["overlay position"]
                    .split(",")[1]
                    .strip()
                )
            except Exception:
                logger.warning("error in overlay position")

        try:
            self.overlays[dw_id].remove()
        except Exception:
            logger.debug("error removing overlay")
        try:
            self.overlays[dw_id].update(img_resized, pos=(x1 + x_offset, y1 + y_offset))
        except Exception:
            logger.debug("error updating overlay")

    def player_clicked(self, player_id: int, cmd: str) -> None:
        """
        receive signal from dock widget when player clicked.
        """

        def get_pan_for_zoom_in_clicked_coordinates(player, videoframe, zoom, pan_x, pan_y, new_zoom):
            """
            returns the pan (pan_x, pan_y) necessary to zoom in or zoom out in the clicked coordinates
            actual zoom is 2**zoom
            """
            # video width and height
            vw = player.width
            vh = player.height

            # dockable window width and height
            dw = videoframe.size().width()
            dh = videoframe.size().height()

            # click coordinates in dialog reference frame
            dx = self.dw_player[player_id].player.mouse_pos["x"]
            dy = self.dw_player[player_id].player.mouse_pos["y"]

            # convert to float for operations
            vw = float(vw)
            vh = float(vh)
            dw = float(dw)
            dh = float(dh)
            dx = float(dx)
            dy = float(dy)

            if dw / dh >= vw / vh:  # vertical black lanes
                dialog_to_video_ratio = dh / vh
            else:  # horizontal black lanes
                dialog_to_video_ratio = dw / vw

            # clicked coordinates in video reference frame for the current zoom/pan
            actual_zoom = 2**zoom
            vx = (dx - dw / 2) / dialog_to_video_ratio / actual_zoom - pan_x * vw + vw / 2
            vy = (dy - dh / 2) / dialog_to_video_ratio / actual_zoom - pan_y * vh + vh / 2

            # new pan to zoom in or out in the clicked coordinates
            actual_zoom = 2**new_zoom
            pan_x = ((dx - dw / 2) / dialog_to_video_ratio / actual_zoom - vx + vw / 2) / vw
            pan_y = ((dy - dh / 2) / dialog_to_video_ratio / actual_zoom - vy + vh / 2) / vh

            return pan_x, pan_y

        def get_current_pan_and_zoom():
            # CURRENT PAN/ZOOM
            pan_x = self.dw_player[player_id].player.video_pan_x
            pan_y = self.dw_player[player_id].player.video_pan_y
            zoom = self.dw_player[player_id].player.video_zoom
            return pan_x, pan_y, zoom

        def set_and_update_pan_and_zoom(pan_x, pan_y, zoom):
            # SET
            self.dw_player[player_id].player.video_pan_x = pan_x
            self.dw_player[player_id].player.video_pan_y = pan_y
            self.dw_player[player_id].player.video_zoom = zoom
            # UPDATE
            self.update_project_zoom_pan_values()

        def do_zoom_in_clicked_coords(zoom_increment):
            """
            The video is zoomed at the clicked coords X 2**zoom_increment
            eg.
                zoom_increment=+1 -> zoom in,  x 2
                zoom_increment=-1 -> zoom out,  x (1/2)

            """
            # CURRENT PAN/ZOOM
            pan_x, pan_y, zoom = get_current_pan_and_zoom()
            # NEW ZOOM (ZOOM IN by a factor of 2)
            new_zoom = zoom + zoom_increment
            # COMPUTE NEW PAN
            new_pan_x, new_pan_y = get_pan_for_zoom_in_clicked_coordinates(
                self.dw_player[player_id].player, self.dw_player[player_id].videoframe, zoom, pan_x, pan_y, new_zoom
            )
            # SET NEW VALUES AND UPDATE
            set_and_update_pan_and_zoom(new_pan_x, new_pan_y, new_zoom)

        def do_pan_in_clicked_coords(pan_x_increment, pan_y_increment):
            """
            The video is panned at the clicked coords
            pan_x and pan_y are relative to width and height
            eg.
                pan_x_increment=0.01 -> pan to the right 1% of video_width
            """
            # CURRENT PAN/ZOOM
            pan_x, pan_y, zoom = get_current_pan_and_zoom()

            new_pan_x = pan_x + pan_x_increment
            new_pan_y = pan_y + pan_y_increment
            new_zoom = zoom

            # SET NEW VALUES AND UPDATE
            set_and_update_pan_and_zoom(new_pan_x, new_pan_y, new_zoom)

        if cmd == "MBTN_LEFT":
            logger.debug(f"set player #{player_id} active")
            self.current_player = player_id
            if (stage := getattr(self, "studio_stage", None)) is not None:
                stage.sync_active_player()

        if cmd == "MBTN_LEFT_DBL":
            logger.debug("MBTN_LEFT_DBL")
            # ZOOM IN x2
            do_zoom_in_clicked_coords(zoom_increment=1)
            return
        if cmd == "MBTN_RIGHT_DBL":
            logger.debug("MBTN_RIGHT_DBL")
            # ZOOM OUT x2
            do_zoom_in_clicked_coords(zoom_increment=-1)
            return
        if cmd == "Ctrl+WHEEL_UP":
            logger.debug("Ctrl+WHEEL_UP")
            # ZOOM IN (3 wheel steps to zoom X2)
            do_zoom_in_clicked_coords(zoom_increment=1.0 / 3.0)
            return
        if cmd == "Ctrl+WHEEL_DOWN":
            logger.debug("Ctrl+WHEEL_DOWN")
            # ZOOM OUT (3 wheel steps to zoom X2)
            do_zoom_in_clicked_coords(zoom_increment=-1.0 / 3.0)
            return
        if cmd == "WHEEL_UP":
            logger.debug("WHEEL_UP")
            # PAN UP (VIDEO MOVES DOWN)
            do_pan_in_clicked_coords(pan_x_increment=0, pan_y_increment=+0.01)
            return
        if cmd == "WHEEL_DOWN":
            logger.debug("WHEEL_DOWN")
            # PAN DOWN (VIDEO MOVES UP)
            do_pan_in_clicked_coords(pan_x_increment=0, pan_y_increment=-0.01)
            return
        if cmd == "Shift+WHEEL_UP":
            logger.debug("Shift+WHEEL_UP")
            # PAN LEFT (VIDEO MOVES TO THE RIGHT)
            do_pan_in_clicked_coords(pan_x_increment=+0.01, pan_y_increment=0)
            return
        if cmd == "Shift+WHEEL_DOWN":
            logger.debug("Shift+WHEEL_DOWN")
            # PAN RIGHT (VIDEO MOVES TO THE LEFT)
            do_pan_in_clicked_coords(pan_x_increment=-0.01, pan_y_increment=0)
            return
        if cmd == "Shift+MBTN_LEFT":
            logger.debug("Shift+MBTN_LEFT")
            # RESET PAN AND ZOOM TO DEFAULT
            set_and_update_pan_and_zoom(pan_x=0, pan_y=0, zoom=0)
            return

    def configure_tvevents_columns(self):
        """
        show the list of the columns of the events table with check boxes to show / hide them
        (also with a right click on the header of the events table)
        """
        column_visibility.show_columns_menu(self.tv_events, column_visibility.EVENTS, QCursor.pos())

    def _events_proxy(self) -> events_table_model.EventsFilterProxyModel | None:
        model = self.tv_events.model() if hasattr(self, "tv_events") else None
        return model if isinstance(model, events_table_model.EventsFilterProxyModel) else None

    def _events_source_model(self) -> events_table_model.EventsTableModel | None:
        proxy = self._events_proxy()
        source = proxy.sourceModel() if proxy is not None else None
        return source if isinstance(source, events_table_model.EventsTableModel) else None

    def map_tv_row_to_event_idx(self, tv_row: int) -> int:
        """Map a visible tv_events proxy row to its authoritative EventStore source row index."""
        proxy = self._events_proxy()
        if proxy is not None:
            return proxy.map_proxy_to_source(tv_row)
        return self.tv_idx2events_idx[tv_row] if 0 <= tv_row < len(self.tv_idx2events_idx) else -1

    def map_event_idx_to_tv_row(self, event_idx: int) -> int:
        """Map an authoritative EventStore source row index to its visible tv_events proxy row (-1 if filtered out)."""
        proxy = self._events_proxy()
        if proxy is not None:
            return proxy.map_source_to_proxy(event_idx)
        try:
            return self.tv_idx2events_idx.index(event_idx)
        except ValueError:
            return -1

    def selected_event_indices(self) -> list[int]:
        """Return sorted unique authoritative EventStore row indices for the current tv_events selection."""
        tv_rows = {item.row() for item in self.tv_events.selectedIndexes()}
        proxy = self._events_proxy()
        if proxy is not None:
            return sorted(src for row in tv_rows if (src := proxy.map_proxy_to_source(row)) >= 0)
        return sorted(self.tv_idx2events_idx[row] for row in tv_rows)

    def populate_tv_events(self, obs_id: str, header: list, time_format: str, behaviors_filter=(), subjects_filter=()) -> None:
        """
        populate table view with events using one persistent incremental model and filter proxy
        """
        if hasattr(self, "get_event_store"):
            store = self.get_event_store(obs_id)
        else:
            obs = self.pj[cfg.OBSERVATIONS][obs_id]
            obs_type = obs.get(cfg.TYPE, getattr(self, "playerType", cfg.LIVE))
            store = event_store_mod.lookup_store(obs[cfg.EVENTS])
            if store is None or store.obs_type != obs_type:
                store = event_store_mod.EventStore(obs[cfg.EVENTS], obs_type)

        proxy = self.tv_events.model()
        created_model = False
        if isinstance(proxy, events_table_model.EventsFilterProxyModel) and isinstance(
            proxy.sourceModel(), events_table_model.EventsTableModel
        ):
            source_model = proxy.sourceModel()
        else:
            created_model = True
            if proxy is not None:
                self.tv_events.setModel(None)
                proxy.deleteLater()
            proxy = events_table_model.EventsFilterProxyModel(self.tv_events)
            source_model = events_table_model.EventsTableModel(proxy)
            proxy.setSourceModel(source_model)
            for sig in (source_model.modelReset, source_model.rowsInserted, source_model.rowsRemoved, source_model.dataChanged):
                sig.connect(lambda *_args: workspace_ux.update_unpaired_badge(self))
                sig.connect(lambda *_args: getattr(self, "coding_inspector", None) and self.coding_inspector.refresh_events_header())
            self.tv_events.setSortingEnabled(False)
            self.tv_events.setModel(proxy)
            self.tv_events.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)

        prev_cols = source_model.columnCount()
        reset_occurred = source_model.bind(
            store,
            header=header,
            time_format=time_format,
            observation_type=self.playerType,
            state_codes=util.state_behavior_codes(self.pj[cfg.ETHOGRAM]),
        )
        source_model.set_mask_image_paths(bool(getattr(self, "blind_mode_enabled", False)))
        source_model.set_behavior_colors(coding_inspector.behavior_colors(self.pj.get(cfg.ETHOGRAM, {})))

        beh_filter = () if behaviors_filter is tuple or not behaviors_filter else behaviors_filter
        subj_filter = () if subjects_filter is tuple or not subjects_filter else subjects_filter
        if (ief := getattr(self, "inline_event_filter", None)) is not None:
            proxy.set_filters(**ief.filter_kwargs(subjects=subj_filter, behaviors=beh_filter))
        else:
            proxy.set_filters(subjects=subj_filter, behaviors=beh_filter)

        if not isinstance(getattr(self, "tv_idx2events_idx", None), events_table_model.ProxyIndexMap) or (
            self.tv_idx2events_idx._proxy() is not proxy
        ):
            self.tv_idx2events_idx = events_table_model.ProxyIndexMap(proxy)
        if not isinstance(getattr(self, "event_state", None), events_table_model.EventStateView) or (
            self.event_state._proxy_ref() is not proxy
        ):
            self.event_state = events_table_model.EventStateView(source_model, proxy)

        cols_changed = reset_occurred and source_model.columnCount() != prev_cols
        if created_model or reset_occurred:
            column_visibility.apply_hidden_columns(self.tv_events, column_visibility.EVENTS)
        if (ci := getattr(self, "coding_inspector", None)) is not None:
            ci.apply_default_events_columns(created_model=created_model, cols_changed=cols_changed)
            ci.refresh_events_header()
            ci.refresh_inspector()
        workspace_ux.update_unpaired_badge(self)

    def get_event_store(self, obs_id: str | None = None) -> event_store_mod.EventStore:
        """Return the authoritative EventStore for obs_id, rebinding if observation or events list changed."""
        target_obs_id = self.observationId if obs_id is None else obs_id
        obs = self.pj[cfg.OBSERVATIONS][target_obs_id]
        events = obs[cfg.EVENTS]
        obs_type = obs.get(cfg.TYPE, getattr(self, "playerType", cfg.LIVE))
        if (
            self.event_store is not None
            and self._event_store_obs_id == target_obs_id
            and self.event_store.events is events
            and self.event_store.obs_type == obs_type
        ):
            if hasattr(self, "persistence"):
                self.persistence.attach_event_store(self.event_store, target_obs_id)
            return self.event_store
        if target_obs_id == self.observationId:
            if self.event_store is not None:
                self.event_store.detach()
            store = event_store_mod.EventStore(events, obs_type)
            self.event_store = store
            self._event_store_obs_id = target_obs_id
            if hasattr(self, "persistence"):
                self.persistence.attach_event_store(store, target_obs_id)
            return store
        store = event_store_mod.EventStore.for_observation(self.pj, target_obs_id)
        if hasattr(self, "persistence"):
            self.persistence.track_store(store, target_obs_id)
        return store

    def detach_event_store(self) -> None:
        """Detach and release the active observation EventStore."""
        if hasattr(self, "persistence"):
            self.persistence.detach_event_store()
        source_model = self._events_source_model()
        if source_model is not None:
            source_model.detach()
        if self.event_store is not None:
            self.event_store.detach()
            self.event_store = None
            self._event_store_obs_id = ""
        self.event_state = []
        self.tv_idx2events_idx = []
        self._unpaired_jump_cursor = -1
        workspace_ux.update_unpaired_badge(self)
        if (ci := getattr(self, "coding_inspector", None)) is not None:
            ci.refresh_events_header()
            ci.refresh_inspector()

    def load_tw_events(self, obs_id) -> None:
        """
        load events in table view and update START/STOP

        if self.filtered_behaviors is populated and event not in self.filtered_behaviors then the event is not shown
        if self.filtered_subjects is populated and event not in self.filtered_subjects then the event is not shown

        Args:
            obsId (str): observation to load
        """

        logger.debug(f"begin load events from obs in tableView: {obs_id}")

        self.get_event_store(obs_id)

        # t1 = time.time()
        self.populate_tv_events(
            obs_id,
            [s.capitalize() for s in cfg.TW_EVENTS_FIELDS[self.playerType]],
            self.config_param["time_format"],
            self.filtered_behaviors,
            self.filtered_subjects,
        )

    def close_observation_tools(self):
        """
        close observation tools objects
        """
        logger.debug("function: close_observation_tools")

        for widgets in (self.spectro, self.waveform):
            for widget in widgets.values():
                if hasattr(widget, "cancel"):
                    widget.cancel()
                widget.setParent(None)
                widget.close()
                widget.deleteLater()
            widgets.clear()

        try:
            for x in self.ext_data_timer_list:
                x.stop()
        except Exception:
            pass

        try:
            for pd in self.plot_data:
                self.plot_data[pd].close_plot()

        except Exception:
            logger.warning("Error closing plot window")

        for attr, label in (
            ("measurement_w", "measurement"),
            ("codingpad", "coding pad"),
            ("subjects_pad", "subjects pad"),
            ("plot_events", "plot events"),
            ("video_equalizer_wgt", "video equalizer"),
        ):
            if hasattr(self, attr):
                try:
                    getattr(self, attr).close()
                    delattr(self, attr)
                except (RuntimeError, AttributeError):
                    logger.warning(f"Error closing {label} window")

        # delete behavior coding map
        for idx in self.bcm_dict:
            if self.bcm_dict[idx] is not None:
                self.bcm_dict[idx].close()
            self.bcm_dict[idx] = None

        if hasattr(self, "results"):
            try:
                self.results.close()
                del self.results
            except Exception:
                logger.warning("Error closing results window")

        if hasattr(self, "_observer_coalescer"):
            self._reset_playback_sync()

        logger.debug("end function: close_observation_tools")

    def close_tool_windows(self):
        """
        close tool windows:
            spectrogram
            measurements
            coding pad
            video_equalizer
        """

        logger.debug("function: close_tool_windows")

        self.close_observation_tools()

        try:
            del self.iw
        except Exception:
            pass

        if hasattr(self, "mapCreatorWindow"):
            try:
                self.mapCreatorWindow.close()
                del self.mapCreatorWindow
            except Exception:
                logger.warning("Error closing map creator window")

        if hasattr(self, "view_dataframe"):
            try:
                self.view_dataframe.close()
                del self.view_dataframe
            except Exception:
                logger.warning("Error closing the plugin results window")

        while self.results_objects:
            w = self.results_objects.pop()
            w.close()
            w.deleteLater()

        logger.debug("function: close_tool_windows finished")

    def set_recent_projects_menu(self):
        """
        set the recent projects submenu
        """
        self.menuRecent_projects.clear()
        for project_file_path in self.recent_projects:
            if Path(project_file_path).is_file():
                action = QAction(self, visible=False, triggered=self.open_project_activated)
                action.setText(project_file_path)
                action.setVisible(True)
                self.menuRecent_projects.addAction(action)
        if (stage := getattr(self, "studio_stage", None)) is not None:
            stage.refresh_recent_projects()

    def edit_project_activated(self):
        """
        edit project menu option triggered
        """
        self.edit_project(cfg.EDIT)

    def display_statusbar_info(self, obs_id: str):
        """
        display information about obs_id observation in status bar:
        time offset, observation time interval
        """

        logger.debug(f"function: display statusbar info: {obs_id}")

        try:
            if self.pj[cfg.OBSERVATIONS][obs_id][cfg.TIME_OFFSET]:
                time_offset = 0
                if self.config_param["time_format"] == cfg.S:
                    time_offset = self.pj[cfg.OBSERVATIONS][obs_id][cfg.TIME_OFFSET]
                if self.config_param["time_format"] == cfg.HHMMSS:
                    time_offset = util.seconds2time(self.pj[cfg.OBSERVATIONS][obs_id][cfg.TIME_OFFSET])
                self.lbTimeOffset.setText(f"Time offset: <b>{time_offset}</b>")
            else:
                self.lbTimeOffset.clear()
        except Exception:
            logger.debug("error in time offset display")
            pass

        try:
            if cfg.OBSERVATION_TIME_INTERVAL in self.pj[cfg.OBSERVATIONS][obs_id]:
                if self.pj[cfg.OBSERVATIONS][obs_id][cfg.OBSERVATION_TIME_INTERVAL] != [
                    0,
                    0,
                ]:
                    if self.config_param["time_format"] == cfg.HHMMSS:
                        start_time = util.seconds2time(self.pj[cfg.OBSERVATIONS][obs_id][cfg.OBSERVATION_TIME_INTERVAL][0])
                        stop_time = util.seconds2time(self.pj[cfg.OBSERVATIONS][obs_id][cfg.OBSERVATION_TIME_INTERVAL][1])
                    if self.config_param["time_format"] == cfg.S:
                        start_time = f"{self.pj[cfg.OBSERVATIONS][obs_id][cfg.OBSERVATION_TIME_INTERVAL][0]:.3f}"
                        stop_time = f"{self.pj[cfg.OBSERVATIONS][obs_id][cfg.OBSERVATION_TIME_INTERVAL][1]:.3f}"

                    self.lb_obs_time_interval.setText((f"Observation time interval: {start_time} - {stop_time}"))
                else:
                    self.lb_obs_time_interval.clear()
            else:
                self.lb_obs_time_interval.clear()
        except Exception:
            logger.debug("error in observation time interval")

    def extract_observed_behaviors(self, selected_observations, selectedSubjects):
        """
        extract unique behaviors codes from obs_id observation
        """

        observed_behaviors: list = []

        # extract events from selected observations
        all_events = [self.pj[cfg.OBSERVATIONS][x][cfg.EVENTS] for x in self.pj[cfg.OBSERVATIONS] if x in selected_observations]

        for events in all_events:
            for event in events:
                if event[cfg.EVENT_SUBJECT_FIELD_IDX] in selectedSubjects or (
                    not event[cfg.EVENT_SUBJECT_FIELD_IDX] and cfg.NO_FOCAL_SUBJECT in selectedSubjects
                ):
                    observed_behaviors.append(event[cfg.EVENT_BEHAVIOR_FIELD_IDX])

        # remove duplicate
        observed_behaviors = list(set(observed_behaviors))

        return observed_behaviors

    def plot_events_triggered(self, mode: str = "list"):
        """
        plot events in time diagram

        Args:
            mode (str): current or list
        """

        if mode == "list":
            _, selected_observations = select_observations.select_observations2(
                self,
                cfg.MULTIPLE,
                windows_title="Select observations for plotting events",
            )

            if not selected_observations:
                return

        if mode == "current":
            if self.observationId:
                selected_observations = [self.observationId]
            else:
                return

        # check if coded behaviors are defined in ethogram
        if project_functions.check_coded_behaviors_in_obs_list(self.pj, selected_observations):
            return

        # check if state events are paired
        not_ok, selected_observations = project_functions.check_state_events(self.pj, selected_observations)
        if not_ok or not selected_observations:
            return

        (max_obs_length, _) = observation_operations.observation_length(self.pj, selected_observations)
        if max_obs_length == dec(-1):  # media length not available, user choose to not use events
            return

        # exit with message if events do not have timestamp
        if max_obs_length.is_nan():
            QMessageBox.critical(
                None,
                cfg.programName,
                ("This function is not available for observations with events that do not have timestamp"),
                QMessageBox.StandardButton.Ok,
                QMessageBox.StandardButton.NoButton,
            )
            return

        # select dir if many observations
        plot_directory: str = ""
        file_format: str = "png"
        if len(selected_observations) > 1:
            plot_directory = QFileDialog.getExistingDirectory(
                self,
                "Choose a directory to save the plots",
                os.path.expanduser("~"),
                options=QFileDialog.Option.ShowDirsOnly,
            )

            if not plot_directory:
                return

            item, ok = QInputDialog.getItem(
                self,
                "Select the file format",
                "Available formats",
                ["PNG", "SVG", "PDF", "EPS", "PS"],
                0,
                False,
            )
            if ok and item:
                file_format = item.lower()
            else:
                return
        start_coding, end_coding, _ = observation_operations.coding_time(self.pj[cfg.OBSERVATIONS], selected_observations)

        start_interval, end_interval = observation_operations.time_intervals_range(self.pj[cfg.OBSERVATIONS], selected_observations)

        parameters = select_subj_behav.choose_obs_subj_behav_category(
            self,
            selected_observations,
            start_coding=start_coding,
            end_coding=end_coding,
            start_interval=start_interval,
            end_interval=end_interval,
            maxTime=max_obs_length,
            show_exclude_non_coded_behaviors=True,
            by_category=False,
            n_observations=len(selected_observations),
        )
        if parameters == {}:
            return

        if not parameters[cfg.SELECTED_SUBJECTS] or not parameters[cfg.SELECTED_BEHAVIORS]:
            QMessageBox.warning(self, cfg.programName, "Select subject(s) and behavior(s) to plot")
            return

        try:
            plot_events.create_events_plot(
                self,
                selected_observations,
                parameters,
                plot_colors=self.config_param["plot_colors"],
                plot_directory=plot_directory,
                file_format=file_format,
            )
        except ImportError as exc:
            QMessageBox.warning(self, cfg.programName, str(exc))

    def behaviors_bar_plot(self, mode: str = "list"):
        """
        plot time budget (bar plot)

        Args:
            mode (str): current or list

        """
        if mode == "list":
            _, selected_observations = select_observations.select_observations2(
                self,
                cfg.MULTIPLE,
                windows_title="Select observation(s) for time budget bar plot",
            )

            if not selected_observations:
                return

        if mode == "current":
            if self.observationId:
                selected_observations = [self.observationId]
            else:
                return

        # check if coded behaviors are defined in ethogram
        if project_functions.check_coded_behaviors_in_obs_list(self.pj, selected_observations):
            return

        # check if state events are paired
        not_ok, selected_observations = project_functions.check_state_events(self.pj, selected_observations)
        if not_ok or not selected_observations:
            return

        # check if almost one selected observation has events
        flag_no_events = True
        for obsId in selected_observations:
            if self.pj[cfg.OBSERVATIONS][obsId][cfg.EVENTS]:
                flag_no_events = False
                break
        if flag_no_events:
            QMessageBox.warning(self, cfg.programName, "No events found in the selected observations")
            return

        (
            max_obs_length,
            selectedObsTotalMediaLength,
        ) = observation_operations.observation_length(self.pj, selected_observations)

        if max_obs_length == dec(-1):  # media length not available, user choose to not use events
            QMessageBox.warning(
                None,
                cfg.programName,
                ("The duration of one or more observation is not available"),
                QMessageBox.StandardButton.Ok,
                QMessageBox.StandardButton.NoButton,
            )
            return

        logger.debug(f"max_obs_length: {max_obs_length}, selectedObsTotalMediaLength: {selectedObsTotalMediaLength}")

        # exit with message if events do not have timestamp
        if max_obs_length.is_nan():
            QMessageBox.critical(
                None,
                cfg.programName,
                ("This function is not available for observations with events that do not have timestamp"),
                QMessageBox.StandardButton.Ok,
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
            start_interval=start_interval,
            end_interval=end_interval,
            maxTime=max_obs_length if len(selected_observations) > 1 else selectedObsTotalMediaLength,
            show_include_modifiers=False,
            show_exclude_non_coded_behaviors=True,
            n_observations=len(selected_observations),
        )

        if parameters == {}:
            return

        if not parameters[cfg.SELECTED_SUBJECTS] or not parameters[cfg.SELECTED_BEHAVIORS]:
            QMessageBox.warning(self, cfg.programName, "Select subject(s) and behavior(s) to plot")
            return

        plot_directory = ""
        output_format = ""
        if len(selected_observations) > 1:
            plot_directory = QFileDialog.getExistingDirectory(
                self,
                "Choose a directory to save the plots",
                os.path.expanduser("~"),
                options=QFileDialog.Option.ShowDirsOnly,
            )
            if not plot_directory:
                return

            item, ok = QInputDialog.getItem(
                self,
                "Select the file format",
                "Available formats",
                ["PNG", "SVG", "PDF", "EPS", "PS"],
                0,
                False,
            )
            if ok and item:
                output_format = item.lower()
            else:
                return

        r = plot_events.create_behaviors_bar_plot(
            self.pj,
            selected_observations,
            parameters,
            plot_directory,
            output_format,
            plot_colors=self.config_param["plot_colors"],
        )
        if "error" in r:
            QMessageBox.warning(self, cfg.programName, r.get("message", "Error on time budget bar plot"))

    def _maybe_recover_project(self, project_path: str, pj: dict) -> tuple[bool, int | None, int | None]:
        """Detect unmerged crash-recovery journal records and offer one-click recovery."""
        if project_persistence.sync_save_enabled():
            return False, None, None
        plan = project_persistence.inspect_recovery(project_path, pj)
        if plan is None:
            return False, None, None
        file_sha = project_persistence.sha256_file(project_path)
        if plan.external_modification:
            msg = (
                "A crash-recovery journal was found for this project, but the project file on disk was modified outside BORIS."
                f"<br><br>{plan.summary}<br><br>Discard the stale journal or keep it on disk?"
            )
            if dialog.MessageDialog(cfg.programName, msg, ("Discard journal", "Keep journal")) == "Discard journal":
                self.persistence.journal.discard_journal(plan.project_id, project_path, file_sha)
            else:
                self.persistence.journal.archive_journal(plan.project_id, project_path, file_sha)
            return False, None, None
        if not plan.has_pending:
            return False, None, None
        msg = f"Unmerged crash-recovery edits were found for this project.<br><br>{plan.summary}<br><br>What do you want to do?"
        response = dialog.MessageDialog(cfg.programName, msg, ("Recover", cfg.DISCARD, "Keep journal"))
        if response == "Recover":
            return True, project_persistence.apply_recovery(pj, plan), plan.loaded_revision
        if response == cfg.DISCARD:
            self.persistence.journal.discard_journal(plan.project_id, project_path, file_sha, revision=plan.loaded_revision)
        else:
            self.persistence.journal.archive_journal(plan.project_id, project_path, file_sha)
        return False, None, None

    def _cancel_probe_queues(self) -> None:
        for queue in list(getattr(self, "_active_probe_queues", ())):
            queue.cancel()
        if hasattr(self, "_active_probe_queues"):
            self._active_probe_queues.clear()

    def _flush_or_confirm_unsaved(self, prompt: str = "What to do about the current unsaved project?") -> bool:
        if self.projectChanged:
            response = dialog.MessageDialog(cfg.programName, prompt, (cfg.SAVE, cfg.DISCARD, cfg.CANCEL))
            if response == cfg.SAVE:
                if self.save_project_activated() in ("not saved", "Not saved", 1, 2, 4):
                    return False
                if not self.persistence.flush_and_wait()[0]:
                    return False
            elif response == cfg.DISCARD:
                self.persistence.discard_unsaved()
            else:
                return False
        return self.persistence.flush_and_wait()[0]

    def _confirm_close_current_project(self) -> bool:
        """Close active observation and handle unsaved changes before switching/closing project."""
        if self.observationId:
            if (
                dialog.MessageDialog(
                    cfg.programName,
                    "There is a current observation. What do you want to do?",
                    ("Close observation", "Continue observation"),
                )
                == "Close observation"
            ):
                if observation_operations.close_observation(self) is False:
                    return False
            else:
                return False
        return self._flush_or_confirm_unsaved()

    def load_project(
        self,
        project_path: str,
        project_changed,
        pj: dict,
        *,
        recovered_revision: int | None = None,
        loaded_revision: int | None = None,
    ):
        """
        load project into widgets from pj dict
        """
        self._cancel_probe_queues()
        self.detach_event_store()
        self.pj = dict(pj)
        self.clear_interface()
        self.projectChanged = project_changed
        event_undo.reset_undo_stack(self)
        self.load_behaviors_in_twEthogram([self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] for x in self.pj[cfg.ETHOGRAM]])
        self.load_subjects_in_twSubjects([self.pj[cfg.SUBJECTS][x][cfg.SUBJECT_NAME] for x in self.pj[cfg.SUBJECTS]])
        self.projectFileName = str(Path(project_path).absolute()) if project_path else ""
        self.project = True
        if hasattr(self, "persistence"):
            self.persistence.bind_project(
                self.projectFileName,
                self.pj,
                recovered_revision=recovered_revision,
                loaded_revision=loaded_revision,
                project_changed=bool(project_changed),
            )
            if project_changed:
                event_undo.mark_external_dirty(self)
                self.persistence.schedule_autosave()
        if self.projectFileName and str(self.projectFileName) not in self.recent_projects:
            self.recent_projects = [str(self.projectFileName)] + self.recent_projects
            self.recent_projects = self.recent_projects[:10]
            self.set_recent_projects_menu()
        menu_options.update_menu(self)
        if (stage := getattr(self, "studio_stage", None)) is not None:
            stage.sync_state(self)

    def new_project_activated(self):
        """Create a new project."""
        self.edit_project(cfg.NEW)

    def open_project_activated(self):
        """Open a project from File menu, Welcome screen, or recent projects submenu."""
        action = self.sender()
        is_open_dialog = action is None or not hasattr(action, "text") or action.text().strip().lower() == "open project"
        file_name = (
            QFileDialog.getOpenFileName(self, "Open project", "", "Project files (*.boris *.boris.gz);;All files (*)")[0]
            if is_open_dialog
            else action.text()
        )
        if file_name:
            self.open_project_file(file_name)

    def open_project_file(self, file_name: str, *, confirm_close: bool = True) -> bool:
        """Open a .boris / .boris.gz project file from menu, recent projects, or drag-and-drop."""
        if not file_name or (confirm_close and not self._confirm_close_current_project()):
            return False
        project_path, project_changed, pj, msg = project_functions.open_project_json(file_name)
        if "error" in pj:
            logger.debug(pj["error"])
            QMessageBox.critical(self, cfg.programName, pj["error"])
            return False
        else:
            if msg:
                QMessageBox.information(self, cfg.programName, msg)

            recovered, recovered_rev, loaded_rev = self._maybe_recover_project(project_path, pj)
            if recovered:
                project_changed = True

            # check behavior keys
            if project_changed and not recovered:
                flag_all_upper = True
                if pj[cfg.ETHOGRAM]:
                    for idx in pj[cfg.ETHOGRAM]:
                        if pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY].islower():
                            flag_all_upper = False

                if pj[cfg.SUBJECTS]:
                    for idx in pj[cfg.SUBJECTS]:
                        if pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY].islower():
                            flag_all_upper = False

                if (
                    flag_all_upper
                    and dialog.MessageDialog(
                        cfg.programName,
                        (
                            "It is now possible to use <b>lower keys</b> to code behaviors, subjects and modifiers.<br><br>"
                            "In this project all the behavior and subject keys are upper case.<br>"
                            "Do you want to convert them in lower case?"
                        ),
                        (cfg.YES, cfg.NO),
                    )
                    == cfg.YES
                ):
                    for idx in pj[cfg.ETHOGRAM]:
                        pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY] = pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY].lower()
                        # convert modifier short cuts to lower case
                        for modifier_set in pj[cfg.ETHOGRAM][idx][cfg.MODIFIERS]:
                            try:
                                for idx2, value in enumerate(pj[cfg.ETHOGRAM][idx][cfg.MODIFIERS][modifier_set]["values"]):
                                    if re.findall(r"\((\w+)\)", value):
                                        pj[cfg.ETHOGRAM][idx][cfg.MODIFIERS][modifier_set]["values"][idx2] = (
                                            value.split("(")[0]
                                            + "("
                                            + re.findall(r"\((\w+)\)", value)[0].lower()
                                            + ")"
                                            + value.split(")")[-1]
                                        )
                            except Exception:
                                logger.warning("error during convertion of modifier short cut to lower case")

                    for idx in pj[cfg.SUBJECTS]:
                        pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY] = pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY].lower()

            # check project integrity
            if self.config_param.get(cfg.CHECK_PROJECT_INTEGRITY, True):
                msg = project_functions.check_project_integrity(
                    pj,
                    self.config_param["time_format"],
                    project_path,
                    media_file_available=True,
                )
                if msg:
                    self.remove_closed_results_objects()
                    self.results_objects.append(dialog.Results_widget())
                    self.results_objects[-1].setWindowTitle("Project integrity results")
                    self.results_objects[-1].ptText.clear()
                    self.results_objects[-1].ptText.appendHtml(f"Some issues were found in the project<br><br>{msg}")
                    self.results_objects[-1].show()

            self.load_project(
                project_path,
                project_changed,
                pj,
                recovered_revision=recovered_rev,
                loaded_revision=loaded_rev,
            )
            del pj
            return True

    def import_project_from_observer_template(self):
        """
        import a project from a Noldus Observer (OTX/OTB or ODX)
        """
        file_name, _ = QFileDialog.getOpenFileName(
            self,
            "Import project from Noldus The Observer",
            "",
            "Noldus Observer files (*.otx *.otb *.odx);;All files (*)",
        )
        if not file_name:
            return
        if not self._confirm_close_current_project():
            return
        pj, error_list = otx_parser.otx_to_boris(file_name)
        if error_list or "fatal" in pj:
            self.remove_closed_results_objects()
            self.results_objects.append(dialog.Results_widget())
            self.results_objects[-1].setWindowTitle("Import project from Noldus the Observer XT")
            self.results_objects[-1].ptText.clear()
            self.results_objects[-1].ptText.appendHtml("<br>".join(error_list))
            self.results_objects[-1].show()

        if "fatal" in pj:
            return
        self.load_project("", True, pj)

    def clear_interface(self, flag_new: bool = True):
        """
        initialize interface and variables for a new or edited project
        """
        logger.debug("initialize new project...")

        self.detach_event_store()
        event_undo.reset_undo_stack(self)
        if getattr(self, "studio_stage", None) is not None:
            self.w_logo.setVisible(False)
            self.dwEthogram.setVisible(False)
            self.dwSubjects.setVisible(False)
        else:
            self.w_logo.setVisible(not flag_new)
            self.dwEthogram.setVisible(flag_new)
            self.dwSubjects.setVisible(flag_new)

    def close_project(self):
        """
        close current project
        """
        if not self._confirm_close_current_project():
            return
        self._cancel_probe_queues()

        self.projectChanged = False
        self.projectFileName = ""
        self.setWindowTitle(cfg.programName)

        self.pj = copy.deepcopy(cfg.EMPTY_PROJECT)

        self.project = False
        if hasattr(self, "persistence"):
            self.persistence.bind_project("", self.pj)
        config_file.read(self)
        menu_options.update_menu(self)

        self.clear_interface(flag_new=False)

        self.w_obs_info.setVisible(False)
        if (stage := getattr(self, "studio_stage", None)) is not None:
            stage.sync_state(self)

    def not_editable_column_color(self):
        """
        return a color for the not editable column
        """
        window_color = QApplication.instance().palette().window().color()
        return QColor(window_color.red() - 5, window_color.green() - 5, window_color.blue() - 5)

    def edit_project(self, mode: str):
        """
        project management

        Args:
            mode (str): new/edit
        """

        # ask if current observation should be closed to edit the project
        if self.observationId:
            # hide data plot
            self.hide_data_files()
            response = dialog.MessageDialog(
                cfg.programName,
                "The current observation will be closed. Do you want to continue?",
                (cfg.YES, cfg.NO),
            )
            if response == cfg.NO:
                self.show_data_files()
                return
            else:
                observation_operations.close_observation(self)

        if mode == cfg.NEW:
            if not self._flush_or_confirm_unsaved("What to do with the current unsaved project?"):
                return

            # empty main window tables
            for w in (self.twEthogram, self.twSubjects):
                w.setRowCount(0)

        newProjectWindow = project.projectDialog()

        # pass deep copy of self.pj so Cancel never mutates live state and diffs are exact
        newProjectWindow.pj = copy.deepcopy(self.pj)

        # pass config_param
        newProjectWindow.config_param = dict(self.config_param)

        gui_utilities.restore_geometry(newProjectWindow, "project window", (800, 400))

        newProjectWindow.setWindowTitle(f"{mode.capitalize()} project")
        newProjectWindow.tabProject.setCurrentIndex(0)  # project information

        newProjectWindow.obs = newProjectWindow.pj[cfg.ETHOGRAM]
        newProjectWindow.subjects_conf = newProjectWindow.pj[cfg.SUBJECTS]

        newProjectWindow.rbSeconds.setChecked(newProjectWindow.pj[cfg.TIME_FORMAT] == cfg.S)
        newProjectWindow.rbHMS.setChecked(newProjectWindow.pj[cfg.TIME_FORMAT] == cfg.HHMMSS)

        if mode == cfg.NEW:
            newProjectWindow.dteDate.setDateTime(QDateTime.currentDateTime())
            newProjectWindow.lbProjectFilePath.setText("")
            newProjectWindow.lb_project_format_version.setText(f"Project format version: {cfg.project_format_version}")

        if mode == cfg.EDIT:
            if newProjectWindow.pj[cfg.PROJECT_NAME]:
                newProjectWindow.leProjectName.setText(newProjectWindow.pj[cfg.PROJECT_NAME])

            newProjectWindow.lbProjectFilePath.setText(f"Project file path: {self.projectFileName}")

            newProjectWindow.lb_project_format_version.setText(f"Project format version: {newProjectWindow.pj[cfg.PROJECT_VERSION]}")

            if newProjectWindow.pj[cfg.PROJECT_DESCRIPTION]:
                newProjectWindow.teDescription.setPlainText(newProjectWindow.pj[cfg.PROJECT_DESCRIPTION])

            if newProjectWindow.pj[cfg.PROJECT_DATE]:
                newProjectWindow.dteDate.setDateTime(QDateTime.fromString(newProjectWindow.pj[cfg.PROJECT_DATE], "yyyy-MM-ddThh:mm:ss"))
            else:
                newProjectWindow.dteDate.setDateTime(QDateTime.currentDateTime())

            # load subjects in editor
            if newProjectWindow.pj[cfg.SUBJECTS]:
                for idx in util.sorted_keys(newProjectWindow.pj[cfg.SUBJECTS]):
                    newProjectWindow.twSubjects.setRowCount(newProjectWindow.twSubjects.rowCount() + 1)
                    for i, field in enumerate(cfg.subjectsFields):
                        item = QTableWidgetItem(newProjectWindow.pj[cfg.SUBJECTS][idx][field])
                        newProjectWindow.twSubjects.setItem(newProjectWindow.twSubjects.rowCount() - 1, i, item)

                newProjectWindow.twSubjects.resizeColumnsToContents()

            # ethogram
            if newProjectWindow.pj[cfg.ETHOGRAM]:
                for i in util.sorted_keys(newProjectWindow.pj[cfg.ETHOGRAM]):
                    newProjectWindow.twBehaviors.setRowCount(newProjectWindow.twBehaviors.rowCount() + 1)
                    for field in cfg.behavioursFields:
                        item = QTableWidgetItem()
                        if field == cfg.TYPE:
                            item.setText(cfg.DEFAULT_BEHAVIOR_TYPE)
                        if field in newProjectWindow.pj[cfg.ETHOGRAM][i]:
                            if field == cfg.MODIFIERS:
                                item.setText(
                                    json.dumps(newProjectWindow.pj[cfg.ETHOGRAM][i][field])
                                    if newProjectWindow.pj[cfg.ETHOGRAM][i][field]
                                    else ""
                                )
                            else:
                                item.setText(newProjectWindow.pj[cfg.ETHOGRAM][i][field])
                        else:
                            item.setText("")
                        # cell with gray background (not editable but double-click needed to change value)
                        if field in (
                            cfg.TYPE,
                            "category",
                            "excluded",
                            "coding map",
                            cfg.MODIFIERS,
                        ):
                            item.setFlags(Qt.ItemIsEnabled)
                            # item.setBackground(QColor(230, 230, 230))
                            item.setBackground(self.not_editable_column_color())

                        if field == cfg.COLOR:
                            item.setFlags(Qt.ItemIsEnabled)
                            if QColor(newProjectWindow.pj[cfg.ETHOGRAM][i].get(field, "")).isValid():
                                item.setBackground(QColor(newProjectWindow.pj[cfg.ETHOGRAM][i][field]))
                            else:
                                # item.setBackground(QColor(230, 230, 230))
                                item.setBackground(self.not_editable_column_color())

                        newProjectWindow.twBehaviors.setItem(
                            newProjectWindow.twBehaviors.rowCount() - 1,
                            cfg.behavioursFields[field],
                            item,
                        )

            # load independent variables
            if cfg.INDEPENDENT_VARIABLES in newProjectWindow.pj:
                for i in util.sorted_keys(newProjectWindow.pj[cfg.INDEPENDENT_VARIABLES]):
                    newProjectWindow.twVariables.setRowCount(newProjectWindow.twVariables.rowCount() + 1)
                    for idx, field in enumerate(cfg.tw_indVarFields):
                        item = QTableWidgetItem("")
                        if field in newProjectWindow.pj[cfg.INDEPENDENT_VARIABLES][i]:
                            item.setText(newProjectWindow.pj[cfg.INDEPENDENT_VARIABLES][i][field])

                        newProjectWindow.twVariables.setItem(newProjectWindow.twVariables.rowCount() - 1, idx, item)

                newProjectWindow.twVariables.resizeColumnsToContents()

            # behaviors coding map
            if cfg.BEHAVIORS_CODING_MAP in newProjectWindow.pj:
                for bcm in newProjectWindow.pj[cfg.BEHAVIORS_CODING_MAP]:
                    newProjectWindow.twBehavCodingMap.setRowCount(newProjectWindow.twBehavCodingMap.rowCount() + 1)
                    newProjectWindow.twBehavCodingMap.setItem(
                        newProjectWindow.twBehavCodingMap.rowCount() - 1,
                        0,
                        QTableWidgetItem(bcm["name"]),
                    )
                    codes = ", ".join([bcm["areas"][idx]["code"] for idx in bcm["areas"]])
                    newProjectWindow.twBehavCodingMap.setItem(
                        newProjectWindow.twBehavCodingMap.rowCount() - 1,
                        1,
                        QTableWidgetItem(codes),
                    )

            # time converters
            if cfg.CONVERTERS in newProjectWindow.pj:
                newProjectWindow.converters = newProjectWindow.pj[cfg.CONVERTERS]
                newProjectWindow.load_converters_in_table()

        newProjectWindow.dteDate.setDisplayFormat("yyyy-MM-dd hh:mm:ss")

        if mode == cfg.NEW:
            newProjectWindow.pj = copy.deepcopy(cfg.EMPTY_PROJECT)

        # warning
        if (
            mode == cfg.EDIT
            and self.pj[cfg.OBSERVATIONS]
            and dialog.MessageDialog(
                cfg.programName,
                (
                    "Please note that editing the project may interfere with the coded events in your previous observations.<br>"
                    "For example modifying a behavior code, renaming a subject or modifying the modifiers sets "
                    "can invalidate your previous observations.<br>"
                    "Remember to make a backup of your project."
                ),
                (cfg.CANCEL, "Edit"),
            )
            == cfg.CANCEL
        ):
            return

        if newProjectWindow.exec_():  # button OK returns True
            changed = mode == cfg.NEW or (self.pj != newProjectWindow.pj)

            # retrieve project dict from window
            self.pj = copy.deepcopy(newProjectWindow.pj)
            self.project = True

            if mode == cfg.NEW:
                self.projectFileName = ""
                if hasattr(self, "persistence"):
                    self.persistence.bind_project("", self.pj)
                self.project_changed()
            elif changed:
                self.project_changed()

            # time format
            if newProjectWindow.rbSeconds.isChecked():
                self.config_param["time_format"] = cfg.S

            if newProjectWindow.rbHMS.isChecked():
                self.config_param["time_format"] = cfg.HHMMSS

            # configuration
            if newProjectWindow.lbObservationsState.text() != "":
                QMessageBox.warning(self, cfg.programName, newProjectWindow.lbObservationsState.text())
            else:
                # ethogram
                self.load_behaviors_in_twEthogram([self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] for x in self.pj[cfg.ETHOGRAM]])
                # subjects
                self.load_subjects_in_twSubjects([self.pj[cfg.SUBJECTS][x][cfg.SUBJECT_NAME] for x in self.pj[cfg.SUBJECTS]])

            self.clear_interface()

            menu_options.update_menu(self)
            if (stage := getattr(self, "studio_stage", None)) is not None:
                stage.sync_state(self)

        gui_utilities.save_geometry(newProjectWindow, "project window")

        del newProjectWindow

    def save_project_json(self, project_file_name: str, *, is_autosave: bool = False, wait: bool = False) -> int | None:
        """
        Save project to JSON/.boris.gz file via revision-tracked background atomic QSaveFile.
        """
        logger.debug(f"init save_project_json function {project_file_name}")

        if self.save_project_json_started:
            logger.warning("Function save_project_json already launched")
            return

        self.save_project_json_started = True

        try:
            file_indentation = self.config_param.get(cfg.PROJECT_FILE_INDENTATION, cfg.PROJECT_FILE_INDENTATION_DEFAULT_VALUE)
            rc = self.persistence.save_project(project_file_name, self.pj, file_indentation, is_autosave=is_autosave, wait=wait)
            logger.debug("end save_project_json function")
            return rc
        except PermissionError:
            if not is_autosave:
                QMessageBox.critical(
                    None, cfg.programName, "Permission denied to save the project file. Try another directory",
                    QMessageBox.StandardButton.Ok, QMessageBox.StandardButton.NoButton,
                )
            return 1
        except Exception as exc:  # noqa: BLE001
            if not is_autosave:
                QMessageBox.critical(None, cfg.programName, f"Error saving the project file: {exc}", QMessageBox.StandardButton.Ok)
            return 4 if isinstance(exc, OSError) else 2
        finally:
            self.save_project_json_started = False

    def _resolve_save_path(self, title: str, initial_path: str) -> str:
        """Prompt for a .boris / .boris.gz destination path and confirm overwrite when extension is appended."""
        file_name, filtr = QFileDialog().getSaveFileName(
            self,
            title,
            initial_path,
            "Project files (*.boris);;Compressed project files (*.boris.gz);;All files (*)",
        )
        if not file_name:
            return ""
        ext_map = {"Project files (*.boris)": ".boris", "Compressed project files (*.boris.gz)": ".boris.gz"}
        target_ext = ext_map.get(filtr, "")
        if target_ext and not file_name.endswith(target_ext):
            for other_ext in (".boris.gz", ".boris"):
                if file_name.endswith(other_ext):
                    file_name = file_name[: -len(other_ext)]
                    break
            file_name += target_ext
            if (
                Path(file_name).is_file()
                and dialog.MessageDialog(cfg.programName, f"The file {file_name} already exists.", (cfg.CANCEL, cfg.OVERWRITE)) == cfg.CANCEL
            ):
                return ""
        return file_name

    def save_project_as_activated(self):
        """
        save current project asking for a new file name
        """
        logger.debug("function: save_project_as_activated")

        if not self.persistence.flush_and_wait()[0]:
            return "Not saved"
        project_new_file_name = self._resolve_save_path("Save project as", os.path.dirname(self.projectFileName))
        if not project_new_file_name:
            return "Not saved"

        if self.save_project_json(project_new_file_name, wait=True) == 0:
            self.projectFileName = project_new_file_name
            self.check_project_integrity_open_save()
            menu_options.update_windows_title(self)
        else:
            return "Not saved"

    def check_project_integrity_open_save(self) -> None:
        """
        check project integrity
        to be used after opening or saving the current project
        """

        logger.debug("check project integrity open save")

        if self.config_param.get(cfg.CHECK_PROJECT_INTEGRITY, True):
            msg = project_functions.check_project_integrity(
                self.pj,
                self.config_param["time_format"],
                self.projectFileName,
                media_file_available=True,
            )
            if msg:
                self.remove_closed_results_objects()
                self.results_objects.append(dialog.Results_dialog())
                self.results_objects[-1].setWindowTitle("Project integrity results")
                self.results_objects[-1].ptText.clear()
                self.results_objects[-1].ptText.appendHtml(f"Some issues were found in the project<br><br>{msg}")
                self.results_objects[-1].show()

    def save_project_activated(self):
        """
        save current project
        """
        logger.debug("function: save project activated")
        logger.debug(f"Project file name: {self.projectFileName}")

        if not self.projectFileName:
            txt = (self.pj[cfg.PROJECT_NAME] or "NONAME") + ".boris"
            os.chdir(os.path.expanduser("~"))
            chosen_path = self._resolve_save_path("Save project", txt)
            if not chosen_path:
                return "not saved"
            r = self.save_project_json(chosen_path, wait=True)
            if r:
                return r
            self.projectFileName = chosen_path
            menu_options.update_windows_title(self)
            self.check_project_integrity_open_save()
            return ""

        r = self.save_project_json(self.projectFileName)
        self.check_project_integrity_open_save()
        return r

    def live_timer_out(self):
        """
        timer for live observation
        """

        if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.START_FROM_CURRENT_TIME, False):
            current_time = util.seconds_of_day(datetime.datetime.now())
        elif self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.START_FROM_CURRENT_EPOCH_TIME, False):
            current_time = dec(time.time())
        else:
            current_time = self.getLaps()

        # check if observation time interval
        if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.OBSERVATION_TIME_INTERVAL, [0, 0])[1]:
            # check if current time outside of interval
            if current_time >= self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.OBSERVATION_TIME_INTERVAL, [None, None])[1]:
                self.beep("beep")
                self.live_timer.stop()
                self.liveObservationStarted = False
                # set current time to end of observation interval
                current_time = dec(self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.OBSERVATION_TIME_INTERVAL, [None, None])[1])
                self.pb_live_obs.setText("Live observation finished")

        self.lb_current_media_time.setText(util.convertTime(self.config_param["time_format"], current_time))

        # extract State events
        self.currentStates = {}
        # add states for no focal subject

        self.currentStates = util.get_current_states_modifiers_by_subject(
            util.state_behavior_codes(self.pj[cfg.ETHOGRAM]),
            self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS],
            dict(self.pj[cfg.SUBJECTS], **{"": {cfg.SUBJECT_NAME: ""}}),
            current_time,
            include_modifiers=True,
        )

        # show current states
        # index of current subject
        idx = self.subject_name_index[self.currentSubject] if self.currentSubject else ""
        self.lbCurrentStates.setText(theme.format_state_badges_html(self.currentStates[idx], getattr(self, "_active_theme", None)))
        self.show_current_states_in_subjects_table()

        self.plot_timer_out()

        # check scan sampling
        if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.SCAN_SAMPLING_TIME, 0):
            if int(current_time) % self.pj[cfg.OBSERVATIONS][self.observationId][cfg.SCAN_SAMPLING_TIME] == 0:
                self.beep("beep")
                self.live_timer.stop()
                self.pb_live_obs.setText("Live observation stopped (scan sampling)")

        if (stage := getattr(self, "studio_stage", None)) is not None:
            stage.sync_live_state(current_time)

    def start_live_observation(self):
        """
        activate the live observation mode
        """

        if "scan sampling" in self.pb_live_obs.text():
            self.pb_live_obs.setText("Stop live observation")
            self.live_timer.start(50)
            if (stage := getattr(self, "studio_stage", None)) is not None:
                stage.sync_live_state()
            return

        if self.liveObservationStarted:
            # stop live obs
            self.pb_live_obs.setText("Start live observation")

            self.live_timer.stop()

            self.liveStartTime = None

            if self.config_param["time_format"] == cfg.HHMMSS:
                if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.START_FROM_CURRENT_TIME, False):
                    self.lb_current_media_time.setText(datetime.datetime.now().isoformat(" ").split(" ")[1][:12])
                elif self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.START_FROM_CURRENT_EPOCH_TIME, False):
                    self.lb_current_media_time.setText(
                        datetime.datetime.fromtimestamp(time.time()).isoformat(sep=" ", timespec="milliseconds")
                    )
                else:
                    self.lb_current_media_time.setText("00:00:00.000")

            if self.config_param["time_format"] == cfg.S:
                self.lb_current_media_time.setText("0.000")

        else:
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS]:
                if dialog.MessageDialog(cfg.programName, "Delete the current events?", (cfg.YES, cfg.NO)) == cfg.YES:
                    event_store_mod.for_window(self).replace_all([])
                    event_undo.reset_undo_stack(self)
                    event_undo.mark_external_dirty(self)
                self.project_changed()
                self.load_tw_events(self.observationId)

            self.pb_live_obs.setText("Stop live observation")

            self.liveStartTime = QElapsedTimer()
            # set to now
            self.liveStartTime.start()
            # start timer
            self.live_timer.start(50)

        self.liveObservationStarted = not self.liveObservationStarted
        if (stage := getattr(self, "studio_stage", None)) is not None:
            stage.sync_live_state()

    def create_subtitles(self):
        """
        create subtitles for selected observations, subjects and behaviors
        """

        _, selected_observations = select_observations.select_observations2(
            self,
            cfg.MULTIPLE,
            windows_title="Select observations for creating subtitles",
        )

        if not selected_observations:
            return

        # remove observations that are not from media file or live
        selected_observations = [
            obs_id for obs_id in selected_observations if self.pj[cfg.OBSERVATIONS][obs_id][cfg.TYPE] in (cfg.LIVE, cfg.MEDIA)
        ]

        if not selected_observations:
            QMessageBox.warning(
                None,
                cfg.programName,
                "This function requires observations from media file(s)",
            )
            return

        # check if state events are paired
        not_ok, selected_observations = project_functions.check_state_events(self.pj, selected_observations)
        if not_ok or not selected_observations:
            return

        max_media_duration_all_obs, _ = observation_operations.media_duration(self.pj[cfg.OBSERVATIONS], selected_observations)

        start_coding, end_coding, _ = observation_operations.coding_time(self.pj[cfg.OBSERVATIONS], selected_observations)

        start_interval, end_interval = observation_operations.time_intervals_range(self.pj[cfg.OBSERVATIONS], selected_observations)

        if start_coding.is_nan():
            QMessageBox.critical(
                None,
                cfg.programName,
                ("This function is not available for observations with events that do not have timestamp"),
                QMessageBox.StandardButton.Ok,
                QMessageBox.StandardButton.NoButton,
            )
            return

        parameters = select_subj_behav.choose_obs_subj_behav_category(
            self,
            selected_observations,
            start_coding=start_coding,
            end_coding=end_coding,
            # start_interval=start_interval,
            # end_interval=end_interval,
            start_interval=None,
            end_interval=None,
            maxTime=max_media_duration_all_obs,
            show_include_modifiers=False,
            show_exclude_non_coded_behaviors=False,
            n_observations=len(selected_observations),
        )
        if parameters == {}:
            return

        if not parameters[cfg.SELECTED_SUBJECTS] or not parameters[cfg.SELECTED_BEHAVIORS]:
            QMessageBox.warning(
                None,
                cfg.programName,
                "Select subject(s) and behavior(s) to include in subtitles",
            )
            return

        export_dir = QFileDialog.getExistingDirectory(
            self,
            "Choose a directory to save subtitles",
            os.path.expanduser("~"),
            options=QFileDialog.Option.ShowDirsOnly,
        )
        if not export_dir:
            return
        ok, msg = project_functions.create_subtitles(self.pj, selected_observations, parameters, export_dir)
        if not ok:
            logger.critical(f"Error creating subtitles. {msg}")
            QMessageBox.critical(
                None,
                cfg.programName,
                f"Error creating subtitles: {msg}",
                QMessageBox.StandardButton.Ok,
                QMessageBox.StandardButton.NoButton,
            )

    def _refresh_after_frame_step(self, *, force_legacy: bool = True) -> None:
        if not self.observationId or self.playerType != cfg.MEDIA or not self.dw_player:
            return
        prev_geom = getattr(self, "_last_geom_frame", None)
        self.mpv_timer_out(force=True)
        changed = getattr(self, "_last_geom_frame", None) != prev_geom
        geometric_measurement.refresh_overlays_if_changed(self, force=force_legacy and not changed)
        self.plot_timer_out()
        for idx in self.plot_data:
            self.timer_plot_data_out(self.plot_data[idx])

    def _after_frame_step(self) -> None:
        self._refresh_after_frame_step(force_legacy=True)
        QTimer.singleShot(0, lambda: self._refresh_after_frame_step(force_legacy=False))

    def _step_frame(self, delta: int) -> None:
        if self.playerType == cfg.IMAGES:
            new_idx = self.image_idx + delta
            if 0 <= new_idx < len(self.images_list):
                self.image_idx = new_idx
                self.extract_frame(self.dw_player[0])
            if self.geometric_measurements_mode:
                geometric_measurement.redraw_measurements(self)
        elif self.playerType == cfg.MEDIA:
            for idx, dw in enumerate(self.dw_player):
                if not geometric_measurement._is_dock_enabled(self, idx, dw):
                    continue
                dw.player.frame_step() if delta > 0 else dw.player.frame_back_step()
            self._after_frame_step()
        if self.geometric_measurements_mode:
            self.actionPlay.setIcon(QIcon(f":/play_{gui_utilities.theme_mode()}"))

    def next_frame(self) -> None:
        """show next frame"""
        self._step_frame(1)

    def previous_frame(self) -> None:
        """show previous frame"""
        self._step_frame(-1)

    def run_event_outside(self):
        """
        run external prog with events information
        """
        QMessageBox.warning(self, cfg.programName, "Function not yet implemented")
        return

    def no_observation(self):
        QMessageBox.warning(self, cfg.programName, "There is no current observation")

    def twEthogram_doubleClicked(self):
        """
        add event by double-clicking the ethogram list
        """
        if not self.observationId:
            self.no_observation()
            return
        if self.playerType in cfg.VIEWERS:
            QMessageBox.critical(
                self,
                cfg.programName,
                ("The current observation is opened in VIEW mode.\nIt is not allowed to log events in this mode."),
            )
            return

        if self.twEthogram.selectedIndexes():
            if not self.currentSubject and self.config_param.get("alert_if_no_focal_subject", False):
                was_playing = False
                if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA and self.playerType == cfg.MEDIA and self.is_playing():
                    was_playing = True
                    self.pause_video()
                response = dialog.MessageDialog(
                    cfg.programName,
                    ("The focal subject is not defined. Do you want to continue?\nUse Preferences menu option to modify this behaviour."),
                    (cfg.YES, cfg.NO),
                )
                if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA and was_playing:
                    self.play_video()
                if response == cfg.NO:
                    return

            ethogram_row = self.twEthogram.selectedIndexes()[0].row()
            code = self.twEthogram.item(ethogram_row, 1).text()

            ethogram_idx = [x for x in self.pj[cfg.ETHOGRAM] if self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_CODE] == code][0]

            event = self.full_event(ethogram_idx)

            # IMAGES
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
                event[cfg.IMAGE_INDEX] = self.image_idx + 1
                event[cfg.IMAGE_PATH] = self.images_list[self.image_idx]

            # MEDIA
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
                event[cfg.FRAME_INDEX] = self.get_frame_index()

            time_, cumulative_time = self.get_obs_time()

            if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.MEDIA_CREATION_DATE_AS_OFFSET, False):
                write_event.write_event(self, event, time_)
            else:
                write_event.write_event(self, event, cumulative_time)
            # write_event.write_event(self, event, self.getLaps())

    def get_frame_index(self, player_idx: int = 0) -> int | str:
        """
        returns frame index for player player_idx
        """

        estimated_frame_number = self.dw_player[player_idx].player.estimated_frame_number

        if estimated_frame_number is not None:
            return estimated_frame_number
        else:
            return cfg.NA

    def actionUser_guide_triggered(self):
        """
        open user guide file if it exists otherwise open online user guide URL
        """
        user_guide_file = os.path.dirname(os.path.realpath(__file__)) + "/boris_user_guide.pdf"
        if os.path.isfile(user_guide_file):
            QDesktopServices.openUrl(QUrl.fromLocalFile(user_guide_file))
        else:
            QDesktopServices.openUrl(QUrl("https://www.boris.unito.it/user_guide"))

    def click_signal_from_behaviors_coding_map(self, bcm_name, behavior_codes_list: list):
        """
        handle click signal from BehaviorsCodingMapWindowClass widget
        """

        for code in behavior_codes_list:
            try:
                behavior_idx = [key for key in self.pj[cfg.ETHOGRAM] if self.pj[cfg.ETHOGRAM][key][cfg.BEHAVIOR_CODE] == code][0]
            except Exception:
                msg_box = QMessageBox(
                    QMessageBox.Critical, cfg.programName, f"The code <b>{code}</b> of behavior coding map does not exist in ethogram."
                )
                msg_box.setWindowFlags(msg_box.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
                msg_box.exec()
                return

            event = self.full_event(behavior_idx)

            # IMAGES
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
                event[cfg.IMAGE_INDEX] = self.image_idx + 1
                event[cfg.IMAGE_PATH] = self.images_list[self.image_idx]

            # MEDIA
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
                event[cfg.FRAME_INDEX] = self.get_frame_index()

            time_, cumulative_time = self.get_obs_time()

            if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.MEDIA_CREATION_DATE_AS_OFFSET, False):
                write_event.write_event(self, event, time_)
            else:
                write_event.write_event(self, event, cumulative_time)

    def video_slider_sliderMoved(self):
        """
        media position slider moved
        adjust media position
        """

        if self.playerType != cfg.MEDIA:
            return

        logger.debug(f"video_slider moved: {self.video_slider.value() / (cfg.SLIDER_MAXIMUM - 1)}")

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
            self.user_move_slider = True
            d = self.dw_player[0].player.duration
            if d is None:
                return
            video_position = (self.video_slider.value() / (cfg.SLIDER_MAXIMUM - 1)) * d
            playback_sync.exact_seek(self.dw_player[0].player, video_position)
            master_time_s = playback_sync.obs_time_from_playlist(
                self.dw_player[0].player.playlist_pos or 0, video_position, self.dw_player[0].media_durations
            )
            self._sync_secondary_players(master_time_s=master_time_s, force_hard_seek=not self.is_playing())
            self.plot_timer_out()

    def video_slider_sliderReleased(self):
        """
        adjust frame when slider is moved by user
        """

        logger.debug(f"video_slider released: {self.video_slider.value() / (cfg.SLIDER_MAXIMUM - 1)}")
        self.user_move_slider = False
        if self.playerType == cfg.MEDIA and self.observationId and self.dw_player:
            self.mpv_timer_out(force=True)

    def get_events_current_row(self):
        """
        get events current row corresponding to video/frame-by-frame position
        paint tv_events with tracking cursor (red triangle)
        scroll to corresponding event
        """

        # logger.debug("get_events_current_row")

        store = event_store_mod.for_window(self)
        if not store.events:
            return
        ct = self.getLaps()

        if ct.is_nan():
            self.events_current_row = -1
            return

        # check if NaN in time column for observation from images
        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES and store.has_nan_time:
            return

        # add time offset if any
        ct += dec(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TIME_OFFSET])

        row = store.cursor_row(
            ct,
            tracking_cursor_above_event=self.config_param["tracking_cursor_above_event"],
        )
        if row is None:
            return

        self.events_current_row = row
        at_end = row == len(store.events)
        proxy = self._events_proxy()
        visible_count = len(self.tv_idx2events_idx)
        if at_end:
            delegate_row = visible_count
        elif proxy is not None and proxy.is_filtered:
            delegate_row = proxy.nearest_proxy_row_for_source(row)
        else:
            delegate_row = row

        delegate = self.tv_events.itemDelegate()
        if isinstance(delegate, events_cursor.StyledItemDelegateTriangle):
            if delegate.row != delegate_row:
                delegate.row = delegate_row
                self.tv_events.viewport().update()
        else:
            self.tv_events.setItemDelegate(events_cursor.StyledItemDelegateTriangle(delegate_row, self.tv_events))

        if at_end or (visible_count > 0 and delegate_row >= visible_count):
            self.tv_events.scrollToBottom()
            return

        if delegate_row >= 0 and self.tv_events.model() is not None:
            index = self.tv_events.model().index(delegate_row, 0)
            self.tv_events.scrollTo(index, QAbstractItemView.EnsureVisible)

    def show_current_states_in_subjects_table(self):
        """
        show current state(s) for all subjects (including "No focal subject") in subjects table
        """

        for i in range(self.twSubjects.rowCount()):
            try:
                if self.twSubjects.item(i, 1).text() == cfg.NO_FOCAL_SUBJECT:
                    self.twSubjects.item(i, len(cfg.subjectsFields)).setText(",".join(self.currentStates[""]))
                else:
                    self.twSubjects.item(i, len(cfg.subjectsFields)).setText(
                        ",".join(self.currentStates[self.subject_name_index[self.twSubjects.item(i, 1).text()]])
                    )
            except KeyError:
                self.twSubjects.item(i, len(cfg.subjectsFields)).setText("")
        if (ci := getattr(self, "coding_inspector", None)) is not None:
            ci.refresh_active_states()

    def media_player_enabled(self, n_player: int, enable: bool):
        """
        enable or disable video if any and audio if any
        """
        dw = self.dw_player[n_player]
        prev_enabled = getattr(dw, "_media_enabled", True)
        transition = enable != prev_enabled
        dw._media_enabled = enable
        if not enable:
            if transition and not getattr(dw, "_mute_forced_by_disable", False):
                dw._user_muted = bool(getattr(dw.player, "mute", False))
            if dw.player.audio_bitrate:
                dw.player.mute = True
                dw._mute_forced_by_disable = True
            if dw.player.video_format:
                if self.geometric_measurements_mode and hasattr(dw, "frame_viewer"):
                    dw.frame_viewer.clear()
                dw.stack.setCurrentIndex(cfg.PICTURE_VIEWER)
            return

        if dw.player.audio_bitrate and (transition or getattr(dw, "_mute_forced_by_disable", False)):
            dw.player.mute = bool(getattr(dw, "_user_muted", False))
            dw._mute_forced_by_disable = False
        if dw.player.video_format:
            if self.geometric_measurements_mode:
                if geometric_measurement._is_opengl_video_dock(self, dw):
                    dw.stack.setCurrentIndex(cfg.VIDEO_VIEWER)
                    dw.setWindowTitle("Geometric measurements")
                else:
                    dw.stack.setCurrentIndex(cfg.PICTURE_VIEWER)
            else:
                dw.stack.setCurrentIndex(cfg.VIDEO_VIEWER)

    def _apply_sync_action(self, n_player: int, action: playback_sync.SyncAction) -> None:
        mpv_player = self.dw_player[n_player].player
        if action.mode == "disable":
            self.media_player_enabled(n_player, enable=False)
            if action.target_speed is not None and getattr(mpv_player, "speed", None) != action.target_speed:
                mpv_player.speed = action.target_speed
        elif action.mode == "hard_seek":
            if action.target_speed is not None and getattr(mpv_player, "speed", None) != action.target_speed:
                mpv_player.speed = action.target_speed
            if action.playlist_idx is not None and action.item_time_s is not None:
                self._seek_player_playlist_item(n_player, action.playlist_idx, action.item_time_s)
            self.media_player_enabled(n_player, enable=True)
        elif action.mode == "slew":
            self.media_player_enabled(n_player, enable=True)
            if action.target_speed is not None:
                cur_speed = getattr(mpv_player, "speed", None)
                if cur_speed is None or abs(cur_speed - action.target_speed) > 1e-4:
                    mpv_player.speed = action.target_speed
        elif action.mode == "restore_speed":
            self.media_player_enabled(n_player, enable=True)
            if action.target_speed is not None and getattr(mpv_player, "speed", None) != action.target_speed:
                mpv_player.speed = action.target_speed
        elif action.enable:
            self.media_player_enabled(n_player, enable=True)

    def sync_time(self, n_player: int, new_time: float | dec, *, force_hard_seek: bool = True) -> playback_sync.SyncAction:
        """Synchronize player ``n_player`` to master time ``new_time`` (in seconds)."""
        dw = self.dw_player[n_player]
        obs = self.pj[cfg.OBSERVATIONS][self.observationId]
        offset_s = playback_sync.to_decimal(obs.get(cfg.MEDIA_INFO, {}).get(cfg.OFFSET, {}).get(str(n_player + 1), 0))
        media_durations = dw.media_durations
        if not media_durations and dw.player.duration is not None:
            media_durations = [dw.player.duration * 1000]

        cur_pos = dw.player.playlist_pos
        cur_tp = dw.player.time_pos
        sec_time_s = (
            playback_sync.obs_time_from_playlist(0 if cur_pos is None else cur_pos, cur_tp, media_durations)
            if cur_tp is not None
            else None
        )
        action = self._multicam_sync.compute_action(
            n_player=n_player,
            master_time_s=playback_sync.to_decimal(new_time),
            secondary_time_s=sec_time_s,
            secondary_offset_s=offset_s,
            media_durations_ms=media_durations,
            cur_playlist_pos=cur_pos,
            is_playing=self.is_playing(),
            force_hard_seek=force_hard_seek,
        )
        self._apply_sync_action(n_player, action)
        if not self._in_mpv_timer_out and self.geometric_measurements_mode:
            geometric_measurement.refresh_overlays_if_changed(self)
        return action

    def _sync_secondary_players(self, master_time_s: dec | None = None, *, force_hard_seek: bool = False) -> None:
        if len(self.dw_player) <= 1 or not self.observationId:
            return
        if master_time_s is None:
            p0 = self.dw_player[0]
            if 0 in self._pending_playlist_seek:
                p_idx, p_local = self._pending_playlist_seek[0]
                master_time_s = playback_sync.obs_time_from_playlist(p_idx, p_local, p0.media_durations)
            elif p0.player.time_pos is not None:
                master_time_s = playback_sync.obs_time_from_playlist(p0.player.playlist_pos or 0, p0.player.time_pos, p0.media_durations)
            else:
                return
        if master_time_s.is_nan():
            return
        for n_player in range(1, len(self.dw_player)):
            self.sync_time(n_player, master_time_s, force_hard_seek=force_hard_seek)

    def activate_main_window(self):
        """
        activate main window in order to capture keyboard events
        called only in IPC mode
        """
        # check if eof reached
        if self.dw_player[0].player.eof_reached and self.dw_player[0].player.core_idle:
            logger.debug("end of playlist reached")
            if self.dw_player[0].player.playlist_pos is not None and self.dw_player[0].player.playlist_count is not None:
                if self.dw_player[0].player.playlist_pos == self.dw_player[0].player.playlist_count - 1:
                    self.pause_video()
        # disabled because not usable
        # self.activateWindow()

    def current_media_path(self, player: int = 0) -> tuple[int | None, str]:
        """
        returns current media path and current playlist index

        returns:
            int: current playlist index
            str: current media path
        """
        current_media_path_: str = ""
        current_playlist_index: int | None = None
        playlist = self.dw_player[player].player.playlist
        playlist_pos = self.dw_player[player].player.playlist_pos
        if playlist is not None and playlist_pos is not None and playlist:
            current_media_path_ = playlist[playlist_pos]["filename"]
            current_playlist_index = playlist_pos

        return current_playlist_index, current_media_path_

    def mpv_timer_out(self, value: float | None = None, scroll_slider=True, force: bool = False):
        """
        print the media current position and total length for MPV player
        update player dockwidget title
        scroll video slider to video position
        update spectro, waveform and data (if any)
        Time offset is NOT added!
        """

        if not self.observationId or not self.dw_player or self._in_mpv_timer_out:
            return

        self._in_mpv_timer_out = True
        try:
            flushed = self._flush_pending_playlist_seeks()
            player0 = self.dw_player[0].player
            if 0 in flushed:
                value = flushed[0]
                force = True
            elif value is not None and getattr(self, "_applied_master_seek", None) is not None:
                applied_idx, applied_local = self._applied_master_seek
                live_pos = player0.time_pos
                if player0.playlist_pos == applied_idx and live_pos is not None and abs(float(live_pos) - applied_local) <= 0.05:
                    if abs(float(value) - float(live_pos)) > 0.005:
                        value = live_pos
                else:
                    self._applied_master_seek = None

            if not getattr(player0, "eof_reached", False) and player0.time_pos is not None:
                self._observer_coalescer.should_handle_eof(player0.playlist_pos, False)

            now = self._observer_coalescer.now()
            observed_pos = value if value is not None else player0.time_pos
            paused_pos_changed = (
                not self.is_playing()
                and value is not None
                and value != self._observer_coalescer.latest_time_pos
            )
            effective_force = force or (value is None and player0.time_pos is None) or paused_pos_changed
            if not self._observer_coalescer.should_update_cursor(now, force=effective_force, value=observed_pos):
                return

            if 0 in flushed:
                cumulative_time_pos = playback_sync.obs_time_from_playlist(
                    player0.playlist_pos or 0, flushed[0], self.dw_player[0].media_durations
                ).quantize(dec("0.001"))
            else:
                cumulative_time_pos = self.getLaps()

            if cumulative_time_pos.is_nan():
                if 0 in self._pending_playlist_seek:
                    p_idx, p_local = self._pending_playlist_seek[0]
                    master_exact = playback_sync.obs_time_from_playlist(p_idx, p_local, self.dw_player[0].media_durations)
                    self._sync_secondary_players(master_time_s=master_exact, force_hard_seek=force)
                elif player0.time_pos is None:
                    self.plot_timer.stop()
                    for data_timer in self.ext_data_timer_list:
                        data_timer.stop()
                    self.actionPlay.setIcon(QIcon(f":/play_{gui_utilities.theme_mode()}"))
                return

            current_media_time_pos = player0.time_pos if value is None else value
            obs = self.pj[cfg.OBSERVATIONS][self.observationId]

            # observation time interval
            interval_end = obs.get(cfg.OBSERVATION_TIME_INTERVAL, [0, 0])[1]
            if interval_end and cumulative_time_pos >= interval_end and self.is_playing():
                self.pause_video("End of observation interval reached. Player paused")
                self.beep("beep")

            # alarm
            if self.config_param["beep_every"] and cumulative_time_pos % self.config_param["beep_every"] <= 0.1:
                self.beep("beep")

            # scan sampling
            scan_dur = obs.get(cfg.MEDIA_SCAN_SAMPLING_DURATION, 0)
            if scan_dur:
                while self.media_scan_sampling_mem and self.media_scan_sampling_mem[-1] > cumulative_time_pos:
                    self.media_scan_sampling_mem.pop(-1)
                if int(cumulative_time_pos) % scan_dur == 0:
                    scan_sampling_step = int(cumulative_time_pos / scan_dur) * scan_dur
                    if scan_sampling_step not in self.media_scan_sampling_mem:
                        self.media_scan_sampling_mem.append(scan_sampling_step)
                        self.media_scan_sampling_mem.sort()
                        self.pause_video(msg=f"Player paused. Scan sampling at {scan_sampling_step} s")

            # highlight current event in tw events and scroll event list
            self.get_events_current_row()

            if 0 in self._pending_playlist_seek:
                p_idx, p_local = self._pending_playlist_seek[0]
                master_exact = playback_sync.obs_time_from_playlist(p_idx, p_local, self.dw_player[0].media_durations)
                self._sync_secondary_players(master_time_s=master_exact, force_hard_seek=force)
            elif current_media_time_pos is not None:
                master_exact = playback_sync.obs_time_from_playlist(
                    player0.playlist_pos or 0, current_media_time_pos, self.dw_player[0].media_durations
                )
                self._sync_secondary_players(master_time_s=master_exact, force_hard_seek=force)

            currentTimeOffset = dec(cumulative_time_pos + obs[cfg.TIME_OFFSET])
            all_media_duration = float(playback_sync.total_duration_s(self.dw_player[0].media_durations))
            current_media_duration = player0.duration
            self.mediaTotalLength = current_media_duration

            subject_idx = self.subject_name_index[self.currentSubject] if self.currentSubject else ""
            self.currentStates = util.get_current_states_modifiers_by_subject(
                self.state_behaviors_codes,
                obs[cfg.EVENTS],
                dict(self.pj[cfg.SUBJECTS], **{"": {"name": ""}}),
                currentTimeOffset,
                include_modifiers=True,
            )
            self.lbCurrentStates.setText(theme.format_state_badges_html(self.currentStates[subject_idx], getattr(self, "_active_theme", None)))
            self.show_current_states_in_subjects_table()

            current_playlist_index, current_media_path_ = self.current_media_path(player=0)
            current_media_name = Path(current_media_path_).name if current_media_path_ else ""
            prev_playlist_index = self.mem_playlist_index
            self.mem_media_name, self.mem_playlist_index = current_media_name, current_playlist_index

            # check for ongoing state events between media or at the end of last media
            if (
                obs.get(cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS, cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS_DEFAULT_VALUE)
                and prev_playlist_index is not None
                and current_playlist_index != prev_playlist_index
            ):
                min_ = self.dw_player[0].cumul_media_durations_sec[player0.playlist_pos - 1]
                max_ = self.dw_player[0].cumul_media_durations_sec[player0.playlist_pos]
                if self._auto_stop_unpaired_states(
                    min_, max_, max_ - dec("0.001"), "The media changed. Some ongoing state events were stopped automatically"
                ):
                    self.pause_video()
                    self.update_visualizations()

            if self.geometric_measurements_mode:
                geometric_measurement.refresh_overlays_if_changed(self)

            if hasattr(self, "plot_events") and self.plot_events.isVisible():
                self.plot_events.plot_events(float(currentTimeOffset))
            if (stage := getattr(self, "studio_stage", None)) is not None and stage.media_timeline.isVisible():
                stage.sync_media_timeline(currentTimeOffset)

            if scroll_slider and not self.user_move_slider and current_media_time_pos is not None and current_media_duration:
                self.video_slider.setValue(round(current_media_time_pos / current_media_duration * (cfg.SLIDER_MAXIMUM - 1)))

            if self._observer_coalescer.should_update_status(now, force=force or paused_pos_changed):
                display_media = "Masked" if getattr(self, "blind_mode_enabled", False) else current_media_name
                self.dw_player[0].setWindowTitle(f"Player #{1} ({display_media})")
                frame_idx = self.get_frame_index()
                playlist_length = len(player0.playlist) if player0.playlist else 0
                msg = ""
                playlist_pos = player0.playlist_pos
                fmt = self.config_param["time_format"]
                if playlist_pos is not None:
                    msg = (
                        f"Current media name: <b>{display_media}</b> (#{playlist_pos + 1} / {playlist_length})<br>"
                        f"Media position: <b>{util.convertTime(fmt, current_media_time_pos)}</b> / "
                        f"{util.convertTime(fmt, current_media_duration)} frame: <b>{frame_idx}</b>"
                    )
                if obs[cfg.TIME_OFFSET]:
                    off = float(obs[cfg.TIME_OFFSET])
                    msg += (
                        "<br>Media position with offset: "
                        f"<b>{util.convertTime(fmt, current_media_time_pos + off)}</b> / "
                        f"{util.convertTime(fmt, current_media_duration + off)}"
                    )
                if player0.playlist_count > 1:
                    msg += f"<br>Total: <b>{util.convertTime(fmt, cumulative_time_pos)} / {util.convertTime(fmt, all_media_duration)}</b>"
                if msg:
                    self.lb_current_media_time.setText(msg)
                if (stage := getattr(self, "studio_stage", None)) is not None:
                    stage.sync_media_time(
                        cumulative_time_pos if player0.playlist_count > 1 else current_media_time_pos,
                        all_media_duration if player0.playlist_count > 1 else current_media_duration,
                        frame_idx,
                    )
        finally:
            self._in_mpv_timer_out = False

    def _auto_stop_unpaired_states(self, min_time, max_time, time_to_stop, status_msg: str) -> bool:
        """Close ongoing state events in [min_time, max_time) via EventStore and record undo deltas."""
        store = event_store_mod.for_window(self)
        state_codes = getattr(self, "state_behaviors_codes", None) or [
            v[cfg.BEHAVIOR_CODE] for v in self.pj[cfg.ETHOGRAM].values() if v.get(cfg.TYPE) in cfg.STATE_EVENT_TYPES
        ]
        unpaired = store.unpaired_states_in_range(state_codes, min_time, max_time)
        if not unpaired:
            return False
        events_to_add = [
            [time_to_stop, subj, code, mod, "Event automatically added by the fix unpaired state events function", cfg.NA]
            for subj, code, mod in unpaired
        ]
        self.statusbar.showMessage(status_msg, 0)
        with event_undo.capture_deltas(self, store, "Auto-stop state event"):
            store.insert_many(events_to_add, keep_sorted=True)
            self.project_changed()
        self.load_tw_events(self.observationId)
        return True

    def mpv_eof_reached(self, value: float | bool | None = None):
        """
        mpv file or playlist is at end
        close all started state events if option activated
        """

        if not self.observationId or not self.dw_player:
            return

        player0 = self.dw_player[0].player
        eof_flag = bool(player0.eof_reached) if value is None else bool(value)
        eligible = eof_flag and bool(getattr(player0, "core_idle", False))
        if not self._observer_coalescer.should_handle_eof(player0.playlist_pos, eligible):
            return

        logger.info("Media end reached")

        if (
            self.pj[cfg.OBSERVATIONS][self.observationId].get(
                cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS, cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS_DEFAULT_VALUE
            )
            and player0.eof_reached
            and player0.core_idle
            and player0.playlist_pos == len(player0.playlist) - 1
        ):
            logger.debug("End of playlist reached")

            self.pause_video()

            self.lb_player_status.setText("End of playlist reached")

            min_ = self.dw_player[0].cumul_media_durations_sec[player0.playlist_pos]
            time_to_stop = self.dw_player[0].cumul_media_durations_sec[-1]
            if self._auto_stop_unpaired_states(
                min_, None, time_to_stop, "The playlist has finished. Some ongoing state events were stopped automatically"
            ):
                self.update_visualizations()

    def load_behaviors_in_twEthogram(self, behaviors_to_show: list) -> None:
        """
        fill ethogram table with ethogram from pj
        """

        self.twEthogram.setRowCount(0)
        if self.pj[cfg.ETHOGRAM]:
            for idx in util.sorted_keys(self.pj[cfg.ETHOGRAM]):
                if self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE] in behaviors_to_show:
                    self.twEthogram.setRowCount(self.twEthogram.rowCount() + 1)
                    for idx_col in cfg.ETHOGRAM_TABLE_COLUMNS:
                        field = cfg.ETHOGRAM_TABLE_COLUMNS[idx_col]
                        if field == cfg.COLOR:
                            item = QTableWidgetItem("")
                            if QColor(self.pj[cfg.ETHOGRAM][idx].get(field, "")).isValid():
                                item.setBackground(QColor(self.pj[cfg.ETHOGRAM][idx].get(field, "")))
                            self.twEthogram.setItem(self.twEthogram.rowCount() - 1, idx_col, item)
                        else:
                            self.twEthogram.setItem(
                                self.twEthogram.rowCount() - 1,
                                idx_col,
                                QTableWidgetItem(str(self.pj[cfg.ETHOGRAM][idx].get(field, ""))),
                            )
        if self.twEthogram.rowCount() < len(self.pj[cfg.ETHOGRAM].keys()):
            self.dwEthogram.setWindowTitle(f"Ethogram (filtered {self.twEthogram.rowCount()}/{len(self.pj[cfg.ETHOGRAM].keys())})")

            if self.observationId:
                self.pj[cfg.OBSERVATIONS][self.observationId][cfg.FILTERED_BEHAVIORS] = behaviors_to_show
        else:
            self.dwEthogram.setWindowTitle("Ethogram")
            if self.observationId:
                self.pj[cfg.OBSERVATIONS][self.observationId].pop(cfg.FILTERED_BEHAVIORS, None)
        if (ci := getattr(self, "coding_inspector", None)) is not None:
            ci.configure_ethogram_table()

    def load_subjects_in_twSubjects(self, subjects_to_show):
        """
        fill subjects table widget with subjects from subjects_to_show

        Args:
            subjects_to_show (list): list of subject to be shown
        """

        self.subject_name_index = {}

        # no focal subject
        self.twSubjects.setRowCount(1)
        for idx, s in enumerate(["", cfg.NO_FOCAL_SUBJECT, "", ""]):
            self.twSubjects.setItem(0, idx, QTableWidgetItem(s))

        if self.pj[cfg.SUBJECTS]:
            for idx in util.sorted_keys(self.pj[cfg.SUBJECTS]):
                self.subject_name_index[self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_NAME]] = idx

                if self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_NAME] in subjects_to_show:
                    self.twSubjects.setRowCount(self.twSubjects.rowCount() + 1)

                    for idx2, field in enumerate(cfg.subjectsFields):
                        self.twSubjects.setItem(
                            self.twSubjects.rowCount() - 1,
                            idx2,
                            QTableWidgetItem(self.pj[cfg.SUBJECTS][idx][field]),
                        )

                    # add cell for current state(s) after last subject field
                    self.twSubjects.setItem(
                        self.twSubjects.rowCount() - 1,
                        len(cfg.subjectsFields),
                        QTableWidgetItem(""),
                    )
        if (ci := getattr(self, "coding_inspector", None)) is not None:
            ci.refresh_subjects()

    def checkSameEvent(self, obs_id: str, time: dec, subject: str, code: str) -> bool:
        """
        check if a same event is already in events list (time, subject, code)
        """

        observation = self.pj[cfg.OBSERVATIONS][obs_id]
        observation_type = observation[cfg.TYPE]
        if observation_type in (cfg.MEDIA, cfg.LIVE, cfg.IMAGES):
            return event_store_mod.for_window(self, obs_id).has_duplicate(time, subject, code)

    def choose_behavior(self, idx_list: list) -> None | str:
        """
        fill listwidget with all behaviors

        Returns:
            index of selected behaviour
        """

        # check if key duplicated
        items: list = []
        code_idx: dict = {}
        shortcut: str = ""
        for idx in idx_list:
            code_descr = self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE]
            shortcut = self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY]
            if self.pj[cfg.ETHOGRAM][idx][cfg.DESCRIPTION]:
                code_descr += " - " + self.pj[cfg.ETHOGRAM][idx][cfg.DESCRIPTION]
            items.append(code_descr)
            code_idx[code_descr] = idx

        items.sort()

        dbc = dialog.Duplicate_items(
            f"The <b>{shortcut}</b> key codes many behaviors.<br>Choose one:",
            items,
        )
        if dbc.exec_():
            code = dbc.getCode()
            if code:
                return code_idx[code]
            else:
                return None

    def choose_subject(self, idx_list: list) -> None | str:
        """
        fill listwidget with all subjects

        Returns:
            index of selected subject
        """

        # check if key duplicated
        items: list = []
        subject_idx: dict = {}
        shortcut: str = ""
        for idx in idx_list:
            subject_descr = self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_NAME]
            shortcut = self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY]
            if self.pj[cfg.SUBJECTS][idx][cfg.DESCRIPTION]:
                subject_descr += " - " + self.pj[cfg.SUBJECTS][idx][cfg.DESCRIPTION]
            items.append(subject_descr)
            subject_idx[subject_descr] = idx

        # for idx in self.pj[cfg.SUBJECTS]:
        #    if self.pj[cfg.SUBJECTS][idx]["key"] == subject_key:
        #        subject_descr = self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_NAME]
        #        if self.pj[cfg.SUBJECTS][idx][cfg.DESCRIPTION]:
        #            subject_descr += " - " + self.pj[cfg.SUBJECTS][idx][cfg.DESCRIPTION]
        #        items.append(subject_descr)
        #        subject_idx[subject_descr] = idx

        items.sort()

        dbc = dialog.Duplicate_items(
            f"The <b>{shortcut}</b> key codes many subjects.<br>Choose one:",
            items,
        )
        if dbc.exec_():
            subject = dbc.getCode()
            if subject:
                return subject_idx[subject]
            else:
                return None

    def getLaps(self, n_player: int = 0) -> dec:
        """
        Cumulative laps time from begining of observation
        do not add time offset

        Args:
            n_player (int): player
        Returns:
            decimal: cumulative time in seconds

        """

        if not self.observationId:
            return dec("0")

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.LIVE:
            if "Live observation finished" in self.pb_live_obs.text():
                return dec("NaN")
            if self.liveObservationStarted:
                memLaps = dec(str(round(self.liveStartTime.elapsed() / 1000, 3)))
                return memLaps
            else:
                return dec("0")

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
            if self.playerType == cfg.VIEWER_IMAGES:
                return dec("NaN")

            if self.playerType == cfg.IMAGES:
                time_ = dec("NaN")
                if (
                    self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.USE_EXIF_DATE, False)
                    and util.extract_exif_DateTimeOriginal(self.images_list[self.image_idx]) != -1
                ):
                    time_ = util.extract_exif_DateTimeOriginal(self.images_list[self.image_idx])
                    # check if first value must be substracted
                    if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.SUBSTRACT_FIRST_EXIF_DATE, True):
                        time_ -= self.image_time_ref

                elif self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.TIME_LAPSE, 0):
                    time_ = (self.image_idx + 1) * self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.TIME_LAPSE, 0)

                return dec(time_).quantize(dec("0.001"), rounding=ROUND_DOWN)

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
            if self.playerType in (cfg.VIEWER_LIVE, cfg.VIEWER_MEDIA):
                return dec(0)

            if self.playerType == cfg.MEDIA:
                # cumulative time
                if self.dw_player[n_player].player.time_pos is None:
                    return dec("NaN")
                raw_laps = playback_sync.obs_time_from_playlist(
                    self.dw_player[n_player].player.playlist_pos,
                    self.dw_player[n_player].player.time_pos,
                    self.dw_player[n_player].media_durations,
                )
                return dec("NaN") if raw_laps.is_nan() else raw_laps.quantize(dec("0.001"))

    def get_obs_time(self, n_player: int = 0) -> tuple[dec, dec | None]:
        """
        returns time in current media and cumulative time from begining of observation
        do not add time offset

        Args:
            n_player (int): player
        Returns:
            decimal: cumulative time in seconds

        """

        if not self.observationId:
            return dec("0"), dec("0")

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.LIVE:
            if "finished" in self.pb_live_obs.text():
                return dec("NaN"), dec("NaN")
            if self.liveObservationStarted:
                t = dec(str(round(self.liveStartTime.elapsed() / 1000, 3)))
                return t, t
            else:
                return dec("0"), dec("0")

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.IMAGES:
            if self.playerType == cfg.VIEWER_IMAGES:
                return dec("NaN"), None

            if self.playerType == cfg.IMAGES:
                time_ = dec("NaN")
                if (
                    self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.USE_EXIF_DATE, False)
                    and util.extract_exif_DateTimeOriginal(self.images_list[self.image_idx]) != -1
                ):
                    time_ = util.extract_exif_DateTimeOriginal(self.images_list[self.image_idx])
                    # check if first value must be substracte
                    if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.SUBSTRACT_FIRST_EXIF_DATE, True):
                        time_ -= self.image_time_ref

                elif self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.TIME_LAPSE, 0):
                    time_ = (self.image_idx + 1) * self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.TIME_LAPSE, 0)

                return dec(time_).quantize(dec("0.001"), rounding=ROUND_DOWN), None

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
            if self.playerType in (cfg.VIEWER_LIVE, cfg.VIEWER_MEDIA):
                return dec(0), dec(0)

            if self.playerType == cfg.MEDIA:
                # cumulative time
                tp = self.dw_player[n_player].player.time_pos
                local_t = dec(0) if tp is None else playback_sync.to_decimal(tp).quantize(dec("0.001"))
                cum_t = playback_sync.obs_time_from_playlist(
                    self.dw_player[n_player].player.playlist_pos,
                    0 if tp is None else tp,
                    self.dw_player[n_player].media_durations,
                ).quantize(dec("0.001"))
                return local_t, cum_t

    def full_event(self, behavior_idx: str) -> dict:
        """
        get event as dict
        ask modifiers from coding map if configured and add them under 'from map' key

        Args:
            behavior_idx (str): behavior index in ethogram
        Returns:
            dict: event

        """

        event = dict(self.pj[cfg.ETHOGRAM][behavior_idx])
        # check if coding map for modifiers

        if util.has_coding_map(self.pj[cfg.ETHOGRAM], behavior_idx):
            # pause if media and media playing
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
                if self.playerType == cfg.MEDIA:
                    if self.is_playing():
                        flag_player_playing = True
                        self.pause_video()
                    else:
                        flag_player_playing = False

            self.codingMapWindow = modifiers_coding_map.ModifiersCodingMapWindow(
                self.pj[cfg.CODING_MAP][self.pj[cfg.ETHOGRAM][behavior_idx]["coding map"]]
            )

            self.codingMapWindow.resize(cfg.CODING_MAP_RESIZE_W, cfg.CODING_MAP_RESIZE_H)

            gui_utilities.restore_geometry(self.codingMapWindow, "coding map window", (600, 400))

            if self.codingMapWindow.exec_():
                event["from map"] = self.codingMapWindow.getCodes()
            else:
                event["from map"] = ""

            gui_utilities.save_geometry(self.codingMapWindow, "coding map window")

            # restart media
            if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in [cfg.MEDIA]:
                if self.playerType == cfg.MEDIA:
                    if flag_player_playing:
                        self.play_video()

        return event

    def beep(self, sound_type: str) -> None:
        """
        emit beep on various platform

        Args:
            sound_type (str): type of sound
        """

        logger.debug(f"sound: {sound_type}")

        from PySide6.QtMultimedia import QSoundEffect

        self.sound = QSoundEffect()
        self.sound.setSource(f"qrc:{sound_type}")
        self.sound.play()

    def is_playing(self) -> bool:
        """
        check if first media player is playing for cfg.MEDIA

        Returns:
            bool: True if playing else False
        """

        if self.playerType != cfg.MEDIA or not self.dw_player:
            return False
        if self.dw_player[0].player.pause:
            return False
        elif self.dw_player[0].player.time_pos is not None:
            return True
        else:
            return False

    def update_project_zoom_pan_values(self):
        """
        update values of video zoom and video pan in project
        """
        if not self.dw_player:
            return
        self.current_player = min(max(0, int(getattr(self, "current_player", 0))), len(self.dw_player) - 1)
        for k in (cfg.ZOOM_LEVEL, cfg.PAN_X, cfg.PAN_Y):
            if k not in self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO]:
                self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][k] = {}

        self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.ZOOM_LEVEL][str(self.current_player + 1)] = (
            2 ** self.dw_player[self.current_player].player.video_zoom
        )
        self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.PAN_X][str(self.current_player + 1)] = self.dw_player[
            self.current_player
        ].player.video_pan_x
        self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.PAN_Y][str(self.current_player + 1)] = self.dw_player[
            self.current_player
        ].player.video_pan_y

        self.project_changed()
        video_operations.display_zoom_level(self)

    def keyPressEvent(self, event):
        """
        manage keypress
        """

        if not self.observationId:
            return

        ek = event.key()
        ek_text = event.text()
        event_text = event.text()
        key = Qt.Key(ek)

        # print(
        #    f"{key=}   {ek=}   {ek_text=}   {event.modifiers()=}    {event.modifiers() ==Qt.KeyboardModifier.NoModifier =}"
        # )

        # ignore pure modifier presses
        if key in (
            Qt.Key.Key_Control,
            Qt.Key.Key_Shift,
            Qt.Key.Key_Alt,
            Qt.Key.Key_Meta,
            Qt.Key.Key_Tab,
            Qt.Key.Key_AltGr,
        ):
            return False

        # macOS: the arrow keys are reported with the keypad modifier (Num+Left)
        modifiers = keyboard_utils.normalize_modifiers(key, event.modifiers())
        seq = keyboard_utils.key_sequence_from_key(key, modifiers)
        has_non_shift_modifier = bool(
            modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)
        )
        text_shortcut = event_text if event_text and len(event_text) == 1 and not has_non_shift_modifier else ""

        # manage Undo / Redo
        if seq == QKeySequence("Ctrl+Z"):
            event_operations.undo_event_operation(self)
            return
        if seq in (QKeySequence("Ctrl+Shift+Z"), QKeySequence("Ctrl+Y")):
            event_operations.redo_event_operation(self)
            return

        if text_shortcut == "/" and not has_non_shift_modifier and workspace_ux.should_open_inline_filter_on_slash(self) and (ief := getattr(self, "inline_event_filter", None)) is not None:
            ief.open_and_focus()
            return

        logger.debug(f"key: {key}    event text: #{ek_text=}#    event key: {ek}   Modifier: {event.modifiers()}")

        if self.playerType in cfg.VIEWERS:
            if ek == Qt.Key.Key_CapsLock:
                return
            QMessageBox.critical(
                self,
                cfg.programName,
                ("The current observation is opened in VIEW mode.\nIt is not allowed to log events in this mode."),
            )
            return

        # beep
        if self.config_param["confirm_sound"]:
            self.beep("key_sound")

        flagPlayerPlaying = self.is_playing()

        # play / pause with space bar
        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.LIVE:
            if ek == Qt.Key.Key_Space:
                if self.liveObservationStarted:
                    if (
                        dialog.MessageDialog(cfg.programName, "Are you sure to stop the current live observation?", (cfg.YES, cfg.NO))
                        == cfg.YES
                    ):
                        self.start_live_observation()
                else:
                    self.start_live_observation()
                return

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
            # speed down
            if ek == Qt.Key.Key_End:
                video_operations.video_slower_activated(self)
                return

            # speed up
            if ek == Qt.Key.Key_Home:
                video_operations.video_faster_activated(self)
                return

            # speed normal
            if ek == Qt.Key.Key_Backspace:
                video_operations.video_normalspeed_activated(self)
                return

            # play / pause with space bar
            if ek == Qt.Key.Key_Space:
                if flagPlayerPlaying:
                    self.pause_video()
                else:
                    self.play_video()
                return

            #  jump backward
            if seq == QKeySequence("Down"):
                self.jumpBackward_activated()
                return

            # jump forward
            if seq == QKeySequence("Up"):
                self.jumpForward_activated()
                return

            # ±1s fine jump (Shift+Left / Shift+Right) unless assigned in ethogram/subjects
            if (
                seq in (QKeySequence("Shift+Left"), QKeySequence("Shift+Right"))
                and (stage := getattr(self, "studio_stage", None)) is not None
                and not stage.has_assigned_coding_shortcut(seq=seq, text=text_shortcut)
            ):
                stage.seek_relative(-1.0 if seq == QKeySequence("Shift+Left") else 1.0)
                return

            # Q slow-motion 0.5x / 1x toggle (only when Q/Shift+Q is not assigned in ethogram/subjects)
            if (
                text_shortcut in ("q", "Q")
                and not has_non_shift_modifier
                and (stage := getattr(self, "studio_stage", None)) is not None
                and stage.can_use_slowmo_key(text_shortcut, seq)
            ):
                stage.toggle_slowmo()
                return

            # check if Ctrl or (Ctrl and KeypadModifier)
            if self.dw_player and event.modifiers() in (
                Qt.KeyboardModifier.ControlModifier,
                Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.KeypadModifier,
            ):
                self.current_player = min(max(0, int(getattr(self, "current_player", 0))), len(self.dw_player) - 1)
                # video zoom
                if ek == Qt.Key.Key_0:  # no zoom Ctrl + 0
                    self.dw_player[self.current_player].player.video_zoom = 0
                    self.dw_player[self.current_player].player.video_pan_x = 0
                    self.dw_player[self.current_player].player.video_pan_y = 0
                zoom_step = 0.1
                if ek == Qt.Key.Key_Plus or ek == Qt.Key.Key_PageUp:  # zoom in with minus key or PageUp key for Windows
                    self.dw_player[self.current_player].player.video_zoom += zoom_step
                if ek == Qt.Key.Key_Minus or ek == Qt.Key.Key_PageDown:  # zoom out with plus key or PageDown key for Windows
                    self.dw_player[self.current_player].player.video_zoom -= zoom_step

                # video pan
                pan_step = 0.05
                if ek == Qt.Key.Key_Left:
                    self.dw_player[self.current_player].player.video_pan_x -= pan_step
                if ek == Qt.Key.Key_Right:
                    self.dw_player[self.current_player].player.video_pan_x += pan_step
                if ek == Qt.Key.Key_Up:
                    self.dw_player[self.current_player].player.video_pan_y -= pan_step
                if ek == Qt.Key.Key_Down:
                    self.dw_player[self.current_player].player.video_pan_y += pan_step

                if ek in (
                    Qt.Key.Key_0,
                    Qt.Key.Key_Plus,
                    Qt.Key.Key_Minus,
                    Qt.Key.Key_Left,
                    Qt.Key.Key_Right,
                    Qt.Key.Key_Up,
                    Qt.Key.Key_Down,
                ):
                    self.update_project_zoom_pan_values()

        if self.playerType in (cfg.MEDIA, cfg.IMAGES):
            # frame-by-frame mode
            # previous frame
            if seq == QKeySequence("Left"):
                self.previous_frame()
                return

            # next frame
            if seq == QKeySequence("Right"):
                self.next_frame()
                return

            # next media file (page up)
            if seq == QKeySequence(Qt.Key.Key_PageUp):
                self.next_media_file()
                return

            # previous media file (page down)
            if seq == QKeySequence(Qt.Key.Key_PageDown):
                self.previous_media_file()
                return

        if not self.pj[cfg.ETHOGRAM]:
            # QMessageBox.warning(self, cfg.programName, "The ethogram is not configured")
            self.statusbar.showMessage("The ethogram is not configured", 5000)
            return

        # get time
        memLaps = None
        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.LIVE:
            if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.SCAN_SAMPLING_TIME, 0):
                if self.config_param["time_format"] == cfg.HHMMSS:
                    memLaps = dec(int(util.time2seconds(self.lb_current_media_time.text())))
                if self.config_param["time_format"] == cfg.S:
                    memLaps = dec(int(dec(self.lb_current_media_time.text())))

            else:  # no scan sampling
                if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.START_FROM_CURRENT_TIME, False):
                    memLaps = util.seconds_of_day(datetime.datetime.now())
                elif self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.START_FROM_CURRENT_EPOCH_TIME, False):
                    memLaps = dec(time.time())
                else:
                    memLaps = self.getLaps()

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] in (
            cfg.MEDIA,
            cfg.IMAGES,
        ):
            memLaps = self.getLaps()

        if memLaps is None:
            return

        # click from coding pad or subjects pad
        if ek == Qt.Key.Key_unknown:
            # check if sent from subject pad
            if event.modifiers() == Qt.KeyboardModifier.ShiftModifier:
                for idx in self.pj[cfg.SUBJECTS]:
                    if self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_NAME] == event.text():
                        self.update_subject(self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_NAME])
                        return

            # sent from coding pad
            elif event.modifiers() == Qt.KeyboardModifier.NoModifier:
                for idx in self.pj[cfg.ETHOGRAM]:
                    if self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_CODE] == event.text():
                        event = self.full_event(idx)

                        if self.playerType == cfg.IMAGES:
                            event[cfg.IMAGE_PATH] = self.images_list[self.image_idx]
                            event[cfg.IMAGE_INDEX] = self.image_idx + 1

                        if self.playerType == cfg.MEDIA:
                            event[cfg.FRAME_INDEX] = self.get_frame_index()

                        if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.MEDIA_CREATION_DATE_AS_OFFSET, False):
                            time_, _ = self.get_obs_time()
                            write_event.write_event(self, event, time_)
                        else:
                            write_event.write_event(self, event, memLaps)
                        return

        # add single key shortcuts for behaviors
        ethogram_text_shortcuts = {
            self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY]: [
                x
                for x in self.pj[cfg.ETHOGRAM]
                if self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_KEY] == self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY]
            ]
            for idx in self.pj[cfg.ETHOGRAM]
            if len(self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY]) == 1
        }

        # add key with modifier(s) shortcuts for behaviors
        ethogram_sequence_shortcuts = {
            QKeySequence(self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY]): [
                x
                for x in self.pj[cfg.ETHOGRAM]
                if self.pj[cfg.ETHOGRAM][x][cfg.BEHAVIOR_KEY] == self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY]
            ]
            for idx in self.pj[cfg.ETHOGRAM]
            if len(self.pj[cfg.ETHOGRAM][idx][cfg.BEHAVIOR_KEY]) > 1
        }

        # add single key shortcuts for subjects
        subjects_text_shortcuts = {
            self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY]: [
                x for x in self.pj[cfg.SUBJECTS] if self.pj[cfg.SUBJECTS][x][cfg.SUBJECT_KEY] == self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY]
            ]
            for idx in self.pj[cfg.SUBJECTS]
            if len(self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY]) == 1
        }

        # add key with modifier(s) shortcuts for subjects
        subjects_sequence_shortcuts = {
            QKeySequence(self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY]): [
                x for x in self.pj[cfg.SUBJECTS] if self.pj[cfg.SUBJECTS][x][cfg.SUBJECT_KEY] == self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY]
            ]
            for idx in self.pj[cfg.SUBJECTS]
            if len(self.pj[cfg.SUBJECTS][idx][cfg.SUBJECT_KEY]) > 1
        }

        subject_idx = None
        behavior_idx = None

        # select between behavior and subject
        if seq in ethogram_sequence_shortcuts and seq in subjects_sequence_shortcuts:
            r = dialog.MessageDialog(
                cfg.programName,
                "This shortcut key defines a behavior and a subject. Choose one",
                ("&Behavior", "&Subject", cfg.CANCEL),
            )
            if r == cfg.CANCEL:
                return

            if r == "&Subject":
                ethogram_sequence_shortcuts = {}
                ethogram_text_shortcuts = {}

            if r == "&Behavior":
                subjects_sequence_shortcuts = {}
                subjects_text_shortcuts = {}

        if text_shortcut and text_shortcut in ethogram_text_shortcuts and text_shortcut in subjects_text_shortcuts:
            r = dialog.MessageDialog(
                cfg.programName,
                "This shortcut key defines a behavior and a subject. Choose one",
                ("&Behavior", "&Subject", cfg.CANCEL),
            )
            if r == cfg.CANCEL:
                return

            if r == "&Subject":
                ethogram_text_shortcuts = {}

            if r == "&Behavior":
                subjects_text_shortcuts = {}

        # check if behavior
        # key with modifier
        if seq in ethogram_sequence_shortcuts:
            # check how many codes with shortcut
            if len(ethogram_sequence_shortcuts[seq]) == 1:
                behavior_idx = ethogram_sequence_shortcuts[seq][0]
            else:
                if self.playerType == cfg.MEDIA:
                    if self.is_playing():
                        flagPlayerPlaying = True
                        self.pause_video()
                behavior_idx = self.choose_behavior(ethogram_sequence_shortcuts[seq])
                if behavior_idx is None:
                    return

        # single key shortcuts
        if text_shortcut in ethogram_text_shortcuts:
            # check how many codes with shortcut
            if len(ethogram_text_shortcuts[text_shortcut]) == 1:
                behavior_idx = ethogram_text_shortcuts[text_shortcut][0]
            else:
                if self.playerType == cfg.MEDIA:
                    if self.is_playing():
                        flagPlayerPlaying = True
                        self.pause_video()
                behavior_idx = self.choose_behavior(ethogram_text_shortcuts[text_shortcut])
                if behavior_idx is None:
                    return

        # check if subject
        if seq in subjects_sequence_shortcuts:
            if len(subjects_sequence_shortcuts[seq]) == 1:
                subject_idx = subjects_sequence_shortcuts[seq][0]
            else:
                if self.playerType == cfg.MEDIA:
                    if self.is_playing():
                        flagPlayerPlaying = True
                        self.pause_video()
                subject_idx = self.choose_subject(subjects_sequence_shortcuts[seq])
                if subject_idx is None:
                    return

        if text_shortcut in subjects_text_shortcuts:
            if len(subjects_text_shortcuts[text_shortcut]) == 1:
                subject_idx = subjects_text_shortcuts[text_shortcut][0]
            else:
                if self.playerType == cfg.MEDIA:
                    if self.is_playing():
                        flagPlayerPlaying = True
                        self.pause_video()
                subject_idx = self.choose_subject(subjects_text_shortcuts[text_shortcut])
                if subject_idx is None:
                    return

        if self.playerType == cfg.MEDIA and flagPlayerPlaying:
            self.play_video()

        if behavior_idx is not None:
            # check if focal subject is defined
            if not self.currentSubject and self.config_param["alert_if_no_focal_subject"]:
                if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA:
                    if self.playerType == cfg.MEDIA:
                        if self.is_playing():
                            flagPlayerPlaying = True
                            self.pause_video()

                response = dialog.MessageDialog(
                    cfg.programName,
                    ("The focal subject is not defined. Do you want to continue?\nUse Preferences menu option to modify this behaviour."),
                    (cfg.YES, cfg.NO),
                )

                if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] == cfg.MEDIA and flagPlayerPlaying:
                    self.play_video()

                if response == cfg.NO:
                    return

            event = self.full_event(behavior_idx)

            if self.playerType == cfg.IMAGES:
                event[cfg.IMAGE_PATH] = self.images_list[self.image_idx]
                event[cfg.IMAGE_INDEX] = self.image_idx + 1

            if self.playerType == cfg.MEDIA:
                event[cfg.FRAME_INDEX] = self.get_frame_index()

            if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.MEDIA_CREATION_DATE_AS_OFFSET, False):
                time_, _ = self.get_obs_time()
                write_event.write_event(self, event, time_)
            else:
                write_event.write_event(self, event, memLaps)

            # write_event.write_event(self, event, memLaps)

        elif subject_idx is not None:
            self.update_subject(self.pj[cfg.SUBJECTS][subject_idx][cfg.SUBJECT_NAME])

        else:
            logger.debug(f"Key not assigned ({seq.toString(QKeySequence.SequenceFormat.PortableText)})")
            self.statusbar.showMessage(f"Key not assigned ({seq.toString(QKeySequence.SequenceFormat.PortableText)})", 5000)

    def tv_events_doubleClicked(self):
        """
        manage a double click on the events table
        """
        if not self.tv_events.selectionModel().selectedIndexes():
            return

        if self.playerType == cfg.MEDIA:
            # get tv_events cell content
            index = self.tv_events.selectionModel().selectedIndexes()[0]
            time_str = index.sibling(index.row(), cfg.TW_OBS_FIELD[self.playerType]["time"]).data()

            time_ = util.time2seconds(time_str) if ":" in time_str else dec(time_str)

            # substract time offset
            time_ -= self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TIME_OFFSET]

            # substract media creation time
            if self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.MEDIA_CREATION_DATE_AS_OFFSET, False):
                if len(self.dw_player[0].player.playlist) > 1:
                    QMessageBox.information(
                        self,
                        cfg.programName,
                        (
                            "This function is not yet implemented for this type of observation "
                            "(media time creation as offset with many media files)"
                        ),
                    )
                    return
                media_file_name = Path(self.dw_player[0].player.playlist[self.dw_player[0].player.playlist_pos]["filename"]).as_posix()

                time_ -= self.pj[cfg.OBSERVATIONS][self.observationId][cfg.MEDIA_INFO][cfg.MEDIA_CREATION_TIME][media_file_name]

            if time_ + self.config_param["repositioning_time_offset"] >= 0:
                new_time = time_ + self.config_param["repositioning_time_offset"]
            else:
                new_time = 0

            self.seek_mediaplayer(new_time)
            self.update_visualizations()

        if self.playerType == cfg.IMAGES:
            index = self.tv_events.selectionModel().selectedIndexes()[0]
            index_str = index.sibling(index.row(), cfg.TW_OBS_FIELD[self.playerType][cfg.IMAGE_INDEX]).data()

            """index_str = self.twEvents.item(row, cfg.TW_OBS_FIELD[self.playerType][cfg.IMAGE_INDEX]).text()"""
            self.image_idx = int(index_str) - 1
            self.extract_frame(self.dw_player[0])

    def twSubjects_doubleClicked(self):
        """
        select subject by double-click on the subjects table
        """

        if self.observationId:
            if self.twSubjects.selectedIndexes():
                self.update_subject(self.twSubjects.item(self.twSubjects.selectedIndexes()[0].row(), 1).text())
        else:
            self.no_observation()

    def click_signal_find_in_events(self, msg: str):
        """
        find in events when "Find" button of find dialog box is pressed
        """

        if msg == "CLOSE":
            self.find_dialog.close()
            return

        self.find_dialog.lb_message.setText("")

        fields_list: list = []
        if self.find_dialog.cbSubject.isChecked():
            fields_list.append(cfg.PJ_OBS_FIELDS[self.playerType][cfg.SUBJECT])
        if self.find_dialog.cbBehavior.isChecked():
            fields_list.append(cfg.PJ_OBS_FIELDS[self.playerType][cfg.BEHAVIOR_CODE])
        if self.find_dialog.cbModifier.isChecked():
            fields_list.append(cfg.PJ_OBS_FIELDS[self.playerType][cfg.MODIFIER])
        if self.find_dialog.cbComment.isChecked():
            fields_list.append(cfg.PJ_OBS_FIELDS[self.playerType][cfg.COMMENT])
        if not fields_list:
            self.find_dialog.lb_message.setText('<font color="red">No fields selected!</font>')
            return
        if not self.find_dialog.findText.text():
            self.find_dialog.lb_message.setText('<font color="red">Nothing to search!</font>')
            return

        for event_idx, event in enumerate(self.pj[cfg.OBSERVATIONS][self.observationId][cfg.EVENTS]):
            if event_idx <= self.find_dialog.currentIdx:
                continue

            if (not self.find_dialog.cbFindInSelectedEvents.isChecked()) or (
                self.find_dialog.cbFindInSelectedEvents.isChecked() and event_idx in self.find_dialog.rowsToFind
            ):
                # search only on filtered events
                if event_idx not in self.tv_idx2events_idx:
                    continue

                for idx in fields_list:
                    if (self.find_dialog.cb_case_sensitive.isChecked() and self.find_dialog.findText.text() in event[idx]) or (
                        not self.find_dialog.cb_case_sensitive.isChecked()
                        and self.find_dialog.findText.text().upper() in event[idx].upper()
                    ):
                        self.find_dialog.currentIdx = event_idx

                        tv_row = self.map_event_idx_to_tv_row(event_idx)
                        if tv_row >= 0:
                            index = self.tv_events.model().index(tv_row, 0)
                            self.tv_events.scrollTo(index, QAbstractItemView.EnsureVisible)
                            self.tv_events.selectRow(tv_row)
                        return

        if msg != "FIND_FROM_BEGINING":
            if (
                dialog.MessageDialog(
                    cfg.programName,
                    f"<b>{self.find_dialog.findText.text()}</b> not found. Search from beginning?",
                    (cfg.YES, cfg.NO),
                )
                == cfg.YES
            ):
                self.find_dialog.currentIdx = -1
                self.click_signal_find_in_events("FIND_FROM_BEGINING")
            else:
                self.find_dialog.close()
        else:
            if self.find_dialog.currentIdx == -1:
                self.find_dialog.lb_message.setText(f"<b>{self.find_dialog.findText.text()}</b> not found")

    def click_signal_find_replace_in_events(self, msg: str):
        """
        find/replace in events when "Find" button of find dialog box is pressed
        """

        if msg == "CANCEL":
            self.find_replace_dialog.close()
            return
        if self.find_replace_dialog.combo_fields.currentIndex() == 0:  # choose a field
            dialog.MessageDialog(cfg.programName, "Choose a field.", (cfg.OK,))
            return

        if not self.find_replace_dialog.findText.text():
            dialog.MessageDialog(cfg.programName, "There is nothing to find.", (cfg.OK,))
            return

        if self.find_replace_dialog.cbFindInSelectedEvents.isChecked() and not len(self.find_replace_dialog.rowsToFind):
            dialog.MessageDialog(cfg.programName, "There are no selected events", (cfg.OK,))
            return

        fields_list: list = []
        if self.find_replace_dialog.combo_fields.currentText() == "Subject":
            # check if find and replace contain valid behavior codes
            for bh in (self.find_replace_dialog.findText.text(), self.find_replace_dialog.replaceText.text()):
                if bh not in util.all_subjects(self.pj[cfg.SUBJECTS]):
                    dialog.MessageDialog(cfg.programName, f"<b>{bh}</b> is not a valid subject name", (cfg.OK,))
                    return
            fields_list.append(cfg.PJ_OBS_FIELDS[self.playerType][cfg.SUBJECT])

        if self.find_replace_dialog.combo_fields.currentText() == "Behavior":
            # check if find and replace contain valid behavior codes
            for bh in (self.find_replace_dialog.findText.text(), self.find_replace_dialog.replaceText.text()):
                if bh not in util.all_behaviors(self.pj[cfg.ETHOGRAM]):
                    dialog.MessageDialog(cfg.programName, f"<b>{bh}</b> is not a valid behavior code", (cfg.OK,))
                    return
            fields_list.append(cfg.PJ_OBS_FIELDS[self.playerType][cfg.BEHAVIOR_CODE])

        if self.find_replace_dialog.combo_fields.currentText() == "Modifiers":
            fields_list.append(cfg.PJ_OBS_FIELDS[self.playerType][cfg.MODIFIER])
        if self.find_replace_dialog.combo_fields.currentText() == "Comment":
            fields_list.append(cfg.PJ_OBS_FIELDS[self.playerType][cfg.COMMENT])

        store = event_store_mod.for_window(self)
        number_replacement: int = 0
        insensitive_re = re.compile(re.escape(self.find_replace_dialog.findText.text()), re.IGNORECASE)
        with event_undo.capture_deltas(self, store, "Find/Replace operations"):
            for event_idx, event in enumerate(list(store.events)):
                # apply modif only to filtered subjects
                if self.filtered_subjects and event[cfg.EVENT_SUBJECT_FIELD_IDX] not in self.filtered_subjects:
                    continue
                # apply modif only to filtered behaviors
                if self.filtered_behaviors and event[cfg.EVENT_BEHAVIOR_FIELD_IDX] not in self.filtered_behaviors:
                    continue

                if event_idx < self.find_replace_dialog.currentIdx:
                    continue

                if (not self.find_replace_dialog.cbFindInSelectedEvents.isChecked()) or (
                    self.find_replace_dialog.cbFindInSelectedEvents.isChecked() and event_idx in self.find_replace_dialog.rowsToFind
                ):
                    # search only on selected events
                    if event_idx not in self.tv_idx2events_idx:
                        continue

                    for idx1 in fields_list:
                        if idx1 <= self.find_replace_dialog.currentIdx_idx:
                            continue

                        if (
                            self.find_replace_dialog.cb_case_sensitive.isChecked()
                            and self.find_replace_dialog.findText.text() in event[idx1]
                        ) or (
                            not self.find_replace_dialog.cb_case_sensitive.isChecked()
                            and self.find_replace_dialog.findText.text().upper() in event[idx1].upper()
                        ):
                            number_replacement += 1
                            self.find_replace_dialog.currentIdx = event_idx
                            self.find_replace_dialog.currentIdx_idx = idx1
                            updated_event = list(event)
                            if self.find_replace_dialog.cb_case_sensitive.isChecked():
                                updated_event[idx1] = updated_event[idx1].replace(
                                    self.find_replace_dialog.findText.text(),
                                    self.find_replace_dialog.replaceText.text(),
                                )
                            if not self.find_replace_dialog.cb_case_sensitive.isChecked():
                                updated_event[idx1] = insensitive_re.sub(
                                    self.find_replace_dialog.replaceText.text(), updated_event[idx1]
                                )

                            store.replace(event_idx, updated_event)
                            event = updated_event

                            self.load_tw_events(self.observationId)

                            tv_row = self.map_event_idx_to_tv_row(event_idx)
                            if tv_row >= 0:
                                index = self.tv_events.model().index(tv_row, 0)
                                self.tv_events.scrollTo(index, QAbstractItemView.EnsureVisible)
                                self.tv_events.selectRow(tv_row)

                            self.project_changed()

                            if msg == "FIND_REPLACE":
                                return

                    self.find_replace_dialog.currentIdx_idx = -1

        if msg == "FIND_REPLACE":
            if (
                dialog.MessageDialog(
                    cfg.programName,
                    f"{self.find_replace_dialog.findText.text()} not found.\nRestart find/replace from the beginning?",
                    (cfg.YES, cfg.NO),
                )
                == cfg.YES
            ):
                self.find_replace_dialog.currentIdx = -1
            else:
                self.find_replace_dialog.close()

        if msg == "FIND_REPLACE_ALL":
            dialog.MessageDialog(cfg.programName, f"{number_replacement} substitution(s).", (cfg.OK,))
            self.find_replace_dialog.close()

    def _ensure_async_task_widgets(self):
        if self._async_task_widgets is None:
            container = QWidget(self.statusbar)
            layout = QHBoxLayout(container)
            layout.setContentsMargins(4, 0, 4, 0)
            layout.setSpacing(6)
            label = QLabel(container)
            bar = QProgressBar(container)
            bar.setMaximumWidth(180)
            bar.setTextVisible(True)
            btn = QPushButton("Cancel", container)
            btn.clicked.connect(self._cancel_active_async_task)
            layout.addWidget(label)
            layout.addWidget(bar)
            layout.addWidget(btn)
            container.hide()
            self.statusbar.addPermanentWidget(container)
            self._async_task_widgets = (container, label, bar, btn)
        return self._async_task_widgets

    def _cancel_active_async_task(self) -> None:
        cb = self._async_task_cancel_cb
        self._async_task_cancel_cb = None
        if cb is not None:
            cb()

    def start_async_task(self, label: str, total: int = 0, on_cancel=None) -> int:
        self._async_task_id += 1
        self._async_task_cancel_cb = on_cancel
        container, lb, bar, btn = self._ensure_async_task_widgets()
        lb.setText(label)
        bar.setRange(0, max(0, int(total)))
        bar.setValue(0)
        btn.setVisible(on_cancel is not None)
        btn.setEnabled(on_cancel is not None)
        container.show()
        return self._async_task_id

    def update_async_task(self, done: int, total: int | None = None, label: str | None = None, task_id: int | None = None) -> None:
        if (task_id is not None and task_id != self._async_task_id) or self._async_task_widgets is None:
            return
        _container, lb, bar, _btn = self._async_task_widgets
        if total is not None and bar.maximum() != total:
            bar.setRange(0, max(0, int(total)))
        if total is None or total > 0:
            bar.setValue(max(0, int(done)))
        if label is not None:
            lb.setText(label)

    def finish_async_task(self, message: str = "", timeout_ms: int = 5000, task_id: int | None = None) -> None:
        if task_id is not None and task_id != self._async_task_id:
            return
        self._async_task_cancel_cb = None
        if self._async_task_widgets is not None:
            self._async_task_widgets[0].hide()
        if message:
            self.statusbar.showMessage(message, timeout_ms)

    def register_probe_queue(self, queue) -> None:
        if queue not in self._active_probe_queues:
            self._active_probe_queues.append(queue)

    def unregister_probe_queue(self, queue) -> None:
        if queue in self._active_probe_queues:
            self._active_probe_queues.remove(queue)

    def closeEvent(self, event):
        """
        check if current project is saved
        close coding pad window if it exists
        close spectrogram window if it exists
         and close program
        """
        logger.debug("function: closeEvent")

        # check if re-encoding
        if (
            self.processes
            and dialog.MessageDialog(
                cfg.programName,
                f"{cfg.programName} is doing some job. What do you want to do?",
                ("Wait", f"Quit {cfg.programName}"),
            )
            == "Wait"
        ):
            event.ignore()
            return

        if self.observationId and not observation_operations.check_unpaired_before_close_observation(self):
            event.ignore()
            return

        if not self._flush_or_confirm_unsaved():
            with contextlib.suppress(KeyError):
                del self.config_param["refresh_preferences"]
            event.ignore()
            return

        for ps in self.processes:
            ps[0].terminate()
            if not ps[0].waitForFinished(5000):
                ps[0].kill()

        for queue in list(self._active_probe_queues):
            queue.shutdown()
        self._active_probe_queues.clear()
        self._cancel_active_async_task()
        self.finish_async_task()

        if self.observationId:
            observation_operations.close_observation(self, check_unpaired=False)

        self.persistence.shutdown()

        if "refresh_preferences" not in self.config_param:
            config_file.save(self)

        if (cb := getattr(self, "_disconnect_theme_cb", None)) is not None:
            cb()
            self._disconnect_theme_cb = None
        event_undo.reset_undo_stack(self)
        self.detach_event_store()
        self.close_tool_windows()

    def actionQuit_activated(self):
        self.close()

    def play_video(self) -> bool | None:
        """
        play video
        check if first player ended
        """

        logger.debug("play_video")

        if self.geometric_measurements_mode:
            return

        if self.playerType != cfg.MEDIA:
            return

        # check if playlist is ended. If it is ended restart playlist from beginning
        if self.dw_player[0].player.eof_reached and self.dw_player[0].player.core_idle:
            if self.dw_player[0].player.playlist_pos is not None and self.dw_player[0].player.playlist_count is not None:
                if self.dw_player[0].player.playlist_pos == self.dw_player[0].player.playlist_count - 1:
                    self.seek_mediaplayer(dec(0))

        self._observer_coalescer.clear_eof()
        self._multicam_sync.on_user_speed_changed(self.play_rate)

        # check if player 1 is ended
        for i, dw in enumerate(self.dw_player):
            if (
                str(i + 1) in self.pj[cfg.OBSERVATIONS][self.observationId][cfg.FILE]
                and self.pj[cfg.OBSERVATIONS][self.observationId][cfg.FILE][str(i + 1)]
            ):
                dw.player.speed = self.play_rate
                dw.player.pause = False

        self.lb_player_status.clear()

        self.statusbar.showMessage("", 0)

        self.plot_timer.start()

        # start all timer for plotting data
        for data_timer in self.ext_data_timer_list:
            data_timer.start()

        self.actionPlay.setIcon(QIcon(f":/pause_{gui_utilities.theme_mode()}"))
        self.actionPlay.setText("Pause")
        if (stage := getattr(self, "studio_stage", None)) is not None:
            stage.sync_play_state()

        return True

    def pause_video(self, msg: str = "Player paused"):
        """
        pause media
        does not pause media if already paused (to prevent media played again)
        """

        if self.playerType != cfg.MEDIA:
            return

        for i, player in enumerate(self.dw_player):
            if (
                str(i + 1) in self.pj[cfg.OBSERVATIONS][self.observationId][cfg.FILE]
                and self.pj[cfg.OBSERVATIONS][self.observationId][cfg.FILE][str(i + 1)]
            ):
                if not player.player.pause:
                    self.plot_timer.stop()
                    # stop all timer for plotting data
                    for data_timer in self.ext_data_timer_list:
                        data_timer.stop()

                    player.player.pause = True

        self._multicam_sync.on_user_speed_changed(self.play_rate)
        if self.dw_player and getattr(self.dw_player[0].player, "speed", None) != self.play_rate:
            self.dw_player[0].player.speed = self.play_rate
        if self._in_mpv_timer_out:
            self._sync_secondary_players(force_hard_seek=True)
        else:
            self.mpv_timer_out(force=True)

        self.lb_player_status.setText(msg)

        # adjust positions of plots
        self.plot_timer_out()
        for idx in self.plot_data:
            self.timer_plot_data_out(self.plot_data[idx])

        self.actionPlay.setIcon(QIcon(f":/play_{gui_utilities.theme_mode()}"))
        self.actionPlay.setText("Play")
        if (stage := getattr(self, "studio_stage", None)) is not None:
            stage.sync_play_state()

    def play_activated(self):
        """
        button 'play' activated
        """
        if not self.observationId:
            return

        if self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] != cfg.MEDIA:
            return

        if not self.is_playing():
            self.play_video()
        else:
            self.pause_video()

    def _jump_by(self, direction: int) -> None:
        if self.playerType != cfg.MEDIA:
            return
        step = (
            self.config_param["fast_forward_speed"] * self.play_rate
            if self.config_param.get(cfg.ADAPT_FAST_JUMP, cfg.ADAPT_FAST_JUMP_DEFAULT)
            else self.config_param["fast_forward_speed"]
        )
        logger.debug("jump backward") if direction < 0 else logger.info(f"Jump forward for {step} seconds")
        try:
            new_time = (
                sum(self.dw_player[0].media_durations[0 : self.dw_player[0].player.playlist_pos]) / 1000
                + self.dw_player[0].player.playback_time
                + direction * step
            )
        except (TypeError, IndexError, ValueError, AttributeError):
            return
        if direction < 0 and new_time < step:
            new_time = 0
        self.seek_mediaplayer(dec(new_time))
        self.update_visualizations()

    def jumpBackward_activated(self):
        """rewind from current position"""
        self._jump_by(-1)

    def jumpForward_activated(self):
        """forward from current position"""
        self._jump_by(1)

    def update_visualizations(self, scroll_slider=False):
        """
        update visualization of video position, spectrogram, waveform, plot events and data
        """

        self.plot_timer_out()  # real-time, waveform, spectrogram
        if (stage := getattr(self, "studio_stage", None)) is not None and getattr(self, "playerType", "") == cfg.MEDIA:
            stage.sync_media_timeline(force=True)
        for idx in self.plot_data:
            self.timer_plot_data_out(self.plot_data[idx])

    def reset_activated(self):
        """
        reset video to beginning
        """
        logger.info("Video reset activated")

        if self.playerType == cfg.MEDIA:
            self.pause_video()

            self.seek_mediaplayer(int(self.pj[cfg.OBSERVATIONS][self.observationId].get(cfg.OBSERVATION_TIME_INTERVAL, [0, 0])[0]))

            self.update_visualizations()

        if self.playerType == cfg.IMAGES:
            self.image_idx = 0
            self.extract_frame(self.dw_player[0])

    def obs_param(self):
        """
        allow user to select observations and then subjects and behaviors
        """
        _, selected_observations = select_observations.select_observations2(self, mode=cfg.MULTIPLE, windows_title="")

        if not selected_observations:
            return [], {}

        # check if coded behaviors are defined in ethogram
        if project_functions.check_coded_behaviors_in_obs_list(self.pj, selected_observations):
            return [], {}

        # check if state events are paired
        not_ok, selected_observations = project_functions.check_state_events(self.pj, selected_observations)
        if not_ok or not selected_observations:
            return [], {}

        max_media_duration_all_obs, total_media_duration_all_obs = observation_operations.media_duration(
            self.pj[cfg.OBSERVATIONS], selected_observations
        )

        logger.debug(
            f"max_media_duration_all_obs: {max_media_duration_all_obs}, total_media_duration_all_obs={total_media_duration_all_obs}"
        )

        start_coding, end_coding, _ = observation_operations.coding_time(self.pj[cfg.OBSERVATIONS], selected_observations)

        start_interval, end_interval = observation_operations.time_intervals_range(self.pj[cfg.OBSERVATIONS], selected_observations)

        parameters: dict = select_subj_behav.choose_obs_subj_behav_category(
            self,
            selected_observations,
            start_coding=start_coding,
            end_coding=end_coding,
            start_interval=start_interval,
            end_interval=end_interval,
            maxTime=max_media_duration_all_obs,
            by_category=False,
            n_observations=len(selected_observations),
            show_exclude_non_coded_modifiers=True,
        )
        if parameters == {}:
            return [], {}

        if not parameters[cfg.SELECTED_SUBJECTS] or not parameters[cfg.SELECTED_BEHAVIORS]:
            QMessageBox.warning(None, cfg.programName, "Select subject(s) and behavior(s) to analyze")
            return [], {}

        logger.debug(f"{parameters=}")
        return selected_observations, parameters

    def remove_closed_results_objects(self):
        """
        eliminate closed objects from list
        remove them from memory
        """
        logger.debug("remove_closed_results_objects function")
        logger.debug(f"{self.results_objects}=")
        for w in self.results_objects[:]:
            if not w.isVisible():
                self.results_objects.remove(w)
                w.close()
                w.deleteLater()
        logger.debug(f"{self.results_objects}=")


def main(argv=None):
    options, args = bootstrap(argv)
    if options.ipc:
        logger.warning("The -i/--ipc flag is deprecated and ignored; BORIS uses native QtMultimedia.")

    qt_argv = sys.argv if argv is None else [sys.argv[0], *argv]
    app = QApplication(qt_argv)
    if "matplotlib" in sys.modules:
        import matplotlib

        if matplotlib.get_backend().lower() != "qtagg":
            matplotlib.use("QtAgg")
    else:
        os.environ["MPLBACKEND"] = "QtAgg"
    app.setStyle("Fusion")

    locale.setlocale(locale.LC_NUMERIC, "C")

    # check FFmpeg
    ret, msg = util.check_ffmpeg_path()
    if ret:
        ffmpeg_bin = msg
    else:
        logger.warning("FFmpeg is not available (%s); starting with built-in QtMultimedia fallbacks", msg)
        ffmpeg_bin = ""

    # splashscreen
    # no splashscreen for Mac because it can mask the first use dialog box
    if (not options.nosplashscreen) and (sys.platform != "darwin"):
        start = time.time()
        splash = QSplashScreen(QPixmap(":/splash"))
        splash.show()
        splash.raise_()
        app.processEvents()
        while time.time() - start < 1:
            time.sleep(0.001)

    app.setApplicationName(cfg.programName)

    window = MainWindow(ffmpeg_bin, no_first_launch_dialog=options.no_first_launch_dialog)

    # open project/start observation on command line

    project_to_open: str = ""
    observation_to_open: str = ""
    if options.project:
        project_to_open = options.project
        # hook for Mac bundle created with pyinstaller
        if sys.platform == "darwin" and "sn_0_" in project_to_open:
            project_to_open = ""

    logger.debug(f"command line arguments: {args}")

    if options.observation:
        if not project_to_open:
            print("No project file!")
            sys.exit()
        observation_to_open = options.observation

    if project_to_open:
        project_path, project_changed, pj, msg = project_functions.open_project_json(project_to_open)

        if "error" in pj:
            logger.debug(pj["error"])
            QMessageBox.critical(window, cfg.programName, pj["error"])
        else:
            if msg:
                QMessageBox.information(window, cfg.programName, msg)
            recovered, recovered_rev, loaded_rev = window._maybe_recover_project(project_path, pj)
            if recovered:
                project_changed = True
            window.load_project(
                project_path,
                project_changed,
                pj,
                recovered_revision=recovered_rev,
                loaded_revision=loaded_rev,
            )

        # check project integrity
        # read config
        config_param: dict = {}
        ini_file_path = Path.home() / Path(".boris")
        if ini_file_path.is_file():
            settings = QSettings(str(ini_file_path), QSettings.Format.IniFormat)
            try:
                config_param = settings.value("config")
            except Exception:
                config_param = {}
        if config_param == {}:
            config_param = cfg.INIT_PARAM

        if config_param.get(cfg.CHECK_PROJECT_INTEGRITY, True):
            msg = project_functions.check_project_integrity(
                pj,
                "S",
                project_path,
                media_file_available=True,
            )
            if msg:
                window.remove_closed_results_objects()
                window.results_objects.append(dialog.Results_widget())
                window.results_objects[-1].setWindowTitle("Project integrity results")
                window.results_objects[-1].ptText.clear()
                window.results_objects[-1].ptText.appendHtml(f"Some issues were found in the project<br><br>{msg}")
                window.results_objects[-1].show()

    window.show()
    window.raise_()  # for overlapping widget (?)

    if observation_to_open and "error" not in pj:
        r = observation_operations.load_observation(window, obs_id=observation_to_open, mode=cfg.OBS_START)
        if r:
            QMessageBox.warning(
                None,
                cfg.programName,
                (f"Error opening observation: <b>{observation_to_open}</b><br>{r.split(':')[1]}"),
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
                QMessageBox.StandardButton.NoButton,
            )

    if not options.nosplashscreen and (sys.platform != "darwin"):
        splash.finish(window)

    # quit just after launch (used in the deployment procedure)
    if options.quit:
        sys.exit()

    return_code = app.exec()

    del window

    sys.exit(return_code)
