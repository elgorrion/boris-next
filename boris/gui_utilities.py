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

from PySide6.QtCore import QRect, QSettings
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import QDockWidget, QWidget

from . import theme

logger = logging.getLogger(__name__)


def theme_mode(self=None) -> str:
    """Return icon theme mode ('dark' or 'light') honoring active theme or OS scheme."""
    active = getattr(self, "_active_theme", None) if self is not None else None
    return theme.icon_theme_mode(active)


def save_geometry(widget: QWidget, widget_name: str):
    """
    save window geometry in ini file
    """

    ini_file_path = pl.Path.home() / pl.Path(".boris")
    if ini_file_path.is_file():
        try:
            settings = QSettings(str(ini_file_path), QSettings.Format.IniFormat)
            settings.setValue(f"{widget_name} geometry", widget.saveGeometry())
        except Exception:  # noqa: BLE001
            logger.warning(f"error during saving {widget_name} geometry")


def restore_geometry(widget: QWidget, widget_name: str, default_width_height):
    """
    restore window geometry in ini file
    """

    def default_resize(widget, default_width_height):
        if default_width_height != (0, 0):
            try:
                widget.resize(default_width_height[0], default_width_height[1])
            except Exception:  # noqa: BLE001
                logger.warning("Error during restoring default")

    logger.debug(f"restore geometry function for {widget_name}")
    try:
        ini_file_path = pl.Path.home() / pl.Path(".boris")
        if ini_file_path.is_file():
            settings = QSettings(str(ini_file_path), QSettings.Format.IniFormat)
            widget.restoreGeometry(settings.value(f"{widget_name} geometry"))
            logger.debug(f"geometry restored for {widget_name}  {settings.value(f'{widget_name} geometry')}")
        else:
            default_resize(widget, default_width_height)
    except Exception:  # noqa: BLE001
        logger.warning(f"error during restoring {widget_name} geometry")
        default_resize(widget, default_width_height)


_ACTION_ICONS: tuple[tuple[str, str], ...] = (
    # Toolbar & playback
    ("action_obs_list", "observations_list"), ("actionPlay", "play"), ("actionReset", "reset"),
    ("actionJumpBackward", "jump_backward"), ("actionJumpForward", "jump_forward"), ("actionFaster", "faster"),
    ("actionSlower", "slower"), ("actionNormalSpeed", "normal_speed"), ("actionPrevious", "previous"),
    ("actionNext", "next"), ("actionSnapshot", "snapshot"), ("actionFrame_backward", "frame_backward"),
    ("actionFrame_forward", "frame_forward"), ("actionCloseObs", "close_observation"),
    # Analysis & views
    ("actionResults", "time_budget"),
    ("actionTime_budget", "time_budget"), ("actionCurrent_Time_Budget", "time_budget"),
    ("actionPlot_events2", "plot_events"), ("actionPlot_current_observation", "plot_events"),
    ("actionPlot_events_in_real_time", "plot_real_time"), ("actionBehavior_bar_plot", "plot_time_budget"),
    ("actionPlot_current_time_budget", "plot_time_budget"), ("action_advanced_event_filtering", "filter"),
    ("action_geometric_measurements", "measurement"), ("actionFind_in_current_obs", "find"),
    ("actionExplore_project", "explore"), ("actionEdit_current_observation", "edit_observation"),
    # File menu
    ("actionNew_project", "new_project"), ("actionOpen_project", "open_project"),
    ("actionSave_project", "save_project"), ("actionSave_project_as", "save_project"),
    ("actionEdit_project", "edit_project"), ("actionExport_project", "export"),
    ("actionPreferences", "preferences"), ("actionQuit", "quit"),
    # Observations & events
    ("actionNew_observation", "new_observation"), ("actionOpen_observation", "open_observation"),
    ("actionObservationsList", "observations_list"), ("actionEdit_observation_2", "edit_observation"),
    ("actionClose_observation", "close_observation"), ("actionAdd_event", "add_event"),
    ("actionDelete_selected_events", "delete_event"), ("actionUndo", "undo"), ("actionRedo", "redo"),
    ("actionFind_events", "find"), ("menuExport_events", "export"),
    # Audio, tools, workspace UX & help
    ("actionShow_the_sound_waveform", "waveform"), ("actionShow_spectrogram", "spectrogram"),
    ("menuWorkspace", "workspace"), ("actionRelinkMissingMedia", "relink"),
    ("actionCommandPalette", "command_palette"), ("btn_unpaired_states", "unpaired"),
    ("actionUser_guide", "help"), ("actionAbout", "info"),
)


def set_icons(self, theme_mode: str) -> None:
    """Apply themed Lucide icons to actions, menus, and buttons present on `self`."""
    for attr, alias in _ACTION_ICONS:
        if (target := getattr(self, attr, None)) is not None and hasattr(target, "setIcon"):
            target.setIcon(QIcon(f":/{alias}_{theme_mode}"))


def resize_center(app, window, width: int, height: int) -> None:
    """
    resize and center window
    """
    window.resize(width, height)
    screen_geometry = app.primaryScreen().geometry()
    if window.height() > screen_geometry.height():
        window.resize(window.width(), int(screen_geometry.height() * 0.8))
    if window.width() > screen_geometry.width():
        window.resize(screen_geometry.width(), window.height())
    # center
    center_x = (screen_geometry.width() - window.width()) // 2
    center_y = (screen_geometry.height() - window.height()) // 2

    window.move(center_x, center_y)


def fit_floating_dock_widgets(self) -> None:
    """
    move and resize the floating dock widgets whose title bar and content are not entirely visible on a screen.
    A position saved with a monitor that is no longer connected is restored by Qt with the title bar above the top of the screen.
    """
    import shiboken6

    if not shiboken6.isValid(self):
        return

    for dw in self.findChildren(QDockWidget):
        if not dw.isFloating() or not dw.isVisible():
            continue

        frame = dw.frameGeometry()
        geometry = dw.geometry()
        # visible part of the window: title bar and content.
        # The left, right and bottom borders of the frame can be invisible resize borders (Windows 10/11)
        # that Windows itself places outside the screen (e.g. snapped window)
        visible = QRect(geometry.left(), frame.top(), geometry.width(), geometry.bottom() + 1 - frame.top())
        screen = QGuiApplication.screenAt(visible.center()) or QGuiApplication.screenAt(geometry.center()) or dw.screen()
        available = screen.availableGeometry()
        if available.contains(visible):
            continue

        logger.warning(f"{dw.objectName()} not entirely visible: title bar and content {visible.getRect()} available {available.getRect()}")

        title_bar_height = geometry.top() - frame.top()
        width = min(geometry.width(), available.width())
        height = min(geometry.height(), available.height() - title_bar_height)
        dw.resize(width, height)

        left = min(max(geometry.left(), available.left()), available.right() + 1 - width)
        top = min(max(frame.top(), available.top()), available.bottom() + 1 - (title_bar_height + height))
        # move() positions the window frame (borders included)
        dw.move(left - (geometry.left() - frame.left()), top)

        logger.info(f"{dw.objectName()} moved to frame {dw.frameGeometry().getRect()}")
