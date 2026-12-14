"""Tests for player dock widget mouse events."""
# ruff: noqa: E402

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "boris")))

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication

from boris.core import MainWindow
from boris.player_dock_widget import Clickable_video_frame


def application():
    """Return the application instance required by QWidget tests."""
    return QApplication.instance() or QApplication([])


def test_video_frame_emits_player_id_on_left_click():
    app = application()
    frame = Clickable_video_frame(3)
    frame.resize(100, 100)
    frame.show()
    spy = QSignalSpy(frame.left_clicked_signal)

    QTest.mouseClick(frame, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    app.processEvents()

    assert spy.count() == 1
    assert spy.at(0) == [3]


def test_video_frame_ignores_right_click():
    app = application()
    frame = Clickable_video_frame(2)
    frame.resize(100, 100)
    frame.show()
    spy = QSignalSpy(frame.left_clicked_signal)

    QTest.mouseClick(frame, Qt.MouseButton.RightButton, pos=QPoint(10, 10))
    app.processEvents()

    assert spy.count() == 0


def test_left_click_command_selects_player():
    window = SimpleNamespace(current_player=0)

    MainWindow.player_clicked(window, 3, "MBTN_LEFT")

    assert window.current_player == 3


def test_video_render_widget_single_click_emits_mbtn_left_once(monkeypatch):
    """VideoRenderWidget exposes left_clicked_signal and emits MBTN_LEFT exactly once per click."""
    from boris import observation_operations, video_render_widget

    app = application()
    widget = video_render_widget.VideoRenderWidget(id_=2)
    monkeypatch.setattr(widget, "_create_render_context", lambda: None)
    widget.resize(100, 100)
    widget.show()

    key_handlers: dict[str, object] = {}
    mouse_positions: list[tuple[int, int]] = []
    click_events: list[tuple[int, str]] = []

    class FakePlayer:
        def on_key_press(self, key):
            def _decorator(fn):
                key_handlers[key] = fn
                return fn

            return _decorator

        def command(self, name, *args):
            if name == "mouse":
                mouse_positions.append((args[0], args[1]))

        def keypress(self, key_name):
            if key_name in key_handlers:
                key_handlers[key_name]()

    fake_player = FakePlayer()
    widget.player = fake_player

    for key in observation_operations._PLAYER_KEY_BINDINGS:

        @fake_player.on_key_press(key)
        def _on_key(idx=2, cmd=key):
            click_events.append((idx, cmd))

    # Mirror observation_operations.py Windows connection guard: VideoRenderWidget must NOT double-wire left_clicked_signal
    if not getattr(widget, "_forwards_mouse_to_mpv", False):
        widget.left_clicked_signal.connect(lambda player_id: click_events.append((player_id, "MBTN_LEFT")))

    left_spy = QSignalSpy(widget.left_clicked_signal)

    QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=QPoint(15, 25))
    app.processEvents()

    assert left_spy.count() == 1
    assert left_spy.at(0) == [2]
    assert click_events == [(2, "MBTN_LEFT")]
    assert mouse_positions == [(15, 25)]

    QTest.mouseClick(widget, Qt.MouseButton.RightButton, pos=QPoint(20, 30))
    app.processEvents()

    assert left_spy.count() == 1
    assert click_events == [(2, "MBTN_LEFT"), (2, "MBTN_RIGHT")]

    widget.deleteLater()
    app.processEvents()
