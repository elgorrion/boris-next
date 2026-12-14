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

from __future__ import annotations

import logging

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import (
    QDockWidget,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import gui_utilities

logger = logging.getLogger(__name__)


class Clickable_label(QLabel):
    """QLabel subclass for visualizing frames for geometric measurements; emits a signal when clicked."""

    mouse_pressed_signal = Signal(int, QEvent)

    def __init__(self, id_, parent=None):
        super().__init__(parent)
        self.id_ = id_

    def mousePressEvent(self, event):
        logger.debug("mousepress event: label %s clicked %s", self.id_, event.pos())
        self.mouse_pressed_signal.emit(self.id_, event)


class Clickable_video_frame(QWidget):
    """Video frame that reports left mouse button presses."""

    left_clicked_signal = Signal(int)

    def __init__(self, id_, parent=None):
        super().__init__(parent)
        self.id_ = id_

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            logger.debug("mousepress event: video frame %s clicked %s", self.id_, event.position())
            self.left_clicked_signal.emit(self.id_)
        super().mousePressEvent(event)


class DW_player(QDockWidget):
    """Dockable media player backed by native PySide6 QtMultimedia."""

    key_pressed_signal = Signal(QEvent)
    volume_slider_moved_signal = Signal(int, int)
    mute_action_triggered_signal = Signal(int)
    view_signal = Signal(int, str, int)
    resize_signal = Signal(int)

    def __init__(self, id_, parent=None):
        super().__init__(parent)
        self.id_ = id_
        self._media_enabled: bool = True
        self._user_muted: bool = False
        self._mute_forced_by_disable: bool = False
        self.media_durations: list[int] = []
        self.fps: dict[str, float] = {}
        self.setWindowTitle(f"Player #{id_ + 1}")
        self.setObjectName(f"player{id_ + 1}")

        self.stack1 = QWidget()
        self.hlayout = QHBoxLayout()

        from .qt_media_player import QtMediaPlayerAdapter, QtVideoCanvas

        self.videoframe = QtVideoCanvas(self, id_=self.id_)
        self.player = QtMediaPlayerAdapter(self.videoframe, parent=self)
        self.player.screenshot_format = "png"
        self.hlayout.addWidget(self.videoframe)

        # layout volume slider and mute button
        self.vlayout = QVBoxLayout()

        # volume slider
        self.volume_slider = QSlider(Qt.Orientation.Vertical, self)
        self.volume_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.volume_slider.setMaximum(100)
        self.volume_slider.setValue(50)
        self.volume_slider.sliderMoved.connect(self.volume_slider_moved)
        self.vlayout.addWidget(self.volume_slider)

        # mute button
        self.mute_button = QToolButton()
        self.mute_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mute_button.setAutoRaise(True)
        self.mute_action = QAction()

        theme_mode = gui_utilities.theme_mode()
        self.mute_action.setIcon(QIcon(f":/volume_xmark_{theme_mode}"))
        self.mute_action.triggered.connect(self.mute_action_triggered)
        self.mute_button.setDefaultAction(self.mute_action)
        self.vlayout.addWidget(self.mute_button)

        self.hlayout.addLayout(self.vlayout)
        self.stack1.setLayout(self.hlayout)

        self.stack2 = QWidget()
        self.hlayout2 = QHBoxLayout()
        self.frame_viewer = Clickable_label(id_)
        self.frame_viewer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.frame_viewer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.frame_viewer.setStyleSheet("QLabel {background-color: black;}")
        self.hlayout2.addWidget(self.frame_viewer)
        self.stack2.setLayout(self.hlayout2)

        self.stack = QStackedWidget(self)
        self.stack.addWidget(self.stack1)
        self.stack.addWidget(self.stack2)
        self.setWidget(self.stack)
        self.stack.setCurrentIndex(0)

    def set_geometric_overlay(self, *args, **kwargs) -> None:
        self.videoframe.set_geometric_overlay(*args, **kwargs)

    def clear_geometric_overlay(self) -> None:
        self.videoframe.clear_geometric_overlay()

    def set_video_transform(self, *args, **kwargs) -> None:
        self.videoframe.set_video_transform(*args, **kwargs)

    def wait_for_video_output(self) -> bool:
        """Return True when the video canvas is ready to display media."""
        if hasattr(self.videoframe, "wait_until_ready"):
            return bool(self.videoframe.wait_until_ready())
        return True

    def release(self) -> None:
        """Release video canvas resources and detach the player cleanly."""
        if hasattr(self.videoframe, "release"):
            self.videoframe.release()
        elif hasattr(self.videoframe, "release_render_context"):
            self.videoframe.release_render_context()
            self.videoframe.player = None

    release_video_output = release

    def closeEvent(self, event) -> None:
        if self.parent() is None:
            if hasattr(self.player, "terminate"):
                self.player.terminate()
            self.release()
        super().closeEvent(event)

    def volume_slider_moved(self):
        self.volume_slider_moved_signal.emit(self.id_, self.volume_slider.value())

    def mute_action_triggered(self):
        theme_mode = gui_utilities.theme_mode()
        if self.player.mute:
            self.mute_action.setIcon(QIcon(f":/volume_xmark_{theme_mode}"))
        else:
            self.mute_action.setIcon(QIcon(f":/volume_off_{theme_mode}"))
        self.mute_action_triggered_signal.emit(self.id_)

    def keyPressEvent(self, event):
        self.key_pressed_signal.emit(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.resize_signal.emit(self.id_)
