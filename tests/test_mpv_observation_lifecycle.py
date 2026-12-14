import os
import subprocess
import sys
from unittest.mock import Mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from boris import config as cfg
from boris import observation_operations


class FakeTimer:
    def __init__(self):
        self.stop_calls = 0

    def stop(self):
        self.stop_calls += 1


class FakeLayout:
    def __init__(self):
        self.removed_widgets = []

    def removeWidget(self, widget):
        self.removed_widgets.append(widget)


class FakeWidget:
    def __init__(self):
        self.clear_calls = 0
        self.delete_later_calls = 0
        self.visible_values = []
        self.text_values = []

    def clear(self):
        self.clear_calls += 1

    def deleteLater(self):
        self.delete_later_calls += 1

    def setText(self, value):
        self.text_values.append(value)

    def setVisible(self, value):
        self.visible_values.append(value)


class FakeStatusBar:
    def __init__(self):
        self.messages = []

    def showMessage(self, message, timeout):
        self.messages.append((message, timeout))


class FakeSubjectsTable:
    def rowCount(self):
        return 0


class FakeEmbeddedMpvPlayer:
    def __init__(self, events=None, stop_error=None, terminate_error=None):
        self._log_handler = object()
        self.events = events if events is not None else []
        self.stop_calls = 0
        self.stop_error = stop_error
        self.terminate_calls = 0
        self.terminate_error = terminate_error

    def stop(self):
        self.stop_calls += 1
        self.events.append("stop")

        if self.stop_error is not None:
            raise self.stop_error

    def terminate(self):
        self.terminate_calls += 1
        self.events.append("terminate")

        if self.terminate_error is not None:
            raise self.terminate_error


class FakeProcess:
    def __init__(self, wait_error=None):
        self.kill_calls = 0
        self.terminate_calls = 0
        self.wait_calls = []
        self.wait_error = wait_error

    def kill(self):
        self.kill_calls += 1

    def terminate(self):
        self.terminate_calls += 1

    def wait(self, timeout):
        self.wait_calls.append(timeout)

        if self.wait_error is not None:
            raise self.wait_error


class FakeIpcMpvPlayer:
    def __init__(self, process):
        self.process = process
        self.stop_calls = 0
        self.terminate_calls = 0

    def stop(self):
        self.stop_calls += 1

    def terminate(self):
        self.terminate_calls += 1


class FakeDockWidget:
    def __init__(self, player, events=None):
        self.delete_later_calls = 0
        self.events = events if events is not None else []
        self.player = player
        self.object_name = "player1"

    def setObjectName(self, name):
        """Record the dock name used by Qt state restoration.

        Function written by Codex - ChatGPT 6.
        """
        self.object_name = name

    def deleteLater(self):
        self.delete_later_calls += 1
        self.events.append("deleteLater")


class FakeObservationWindow:
    def __init__(self, player_docks, ipc_mode=False, events=None):
        self.MPV_IPC_MODE = ipc_mode
        self.close_observation_tools_calls = 0
        self.currentSubject = "subject"
        self.dwEvents = FakeWidget()
        self.dw_info = FakeWidget()
        self.dw_player = player_docks
        self.events = events if events is not None else []
        self.ext_data_timer_list = []
        self.lbFocalSubject = FakeWidget()
        self.lb_current_media_time = FakeWidget()
        self.lb_obs_time_interval = FakeWidget()
        self.lb_player_status = FakeWidget()
        self.lb_video_info = FakeWidget()
        self.lb_zoom_level = FakeWidget()
        self.lbTimeOffset = FakeWidget()
        self.main_window_activation_timer = FakeTimer()
        self.observationId = "observation-1"
        self.playerType = cfg.MEDIA
        self.plot_data = {}
        self.plot_timer = FakeTimer()
        self.removed_docks = []
        self.statusbar = FakeStatusBar()
        self.twSubjects = FakeSubjectsTable()
        self.verticalLayout_9 = FakeLayout()
        self.video_slider = FakeWidget()
        self.w_obs_info = FakeWidget()

        self.pj = {
            cfg.ETHOGRAM: {},
            cfg.OBSERVATIONS: {
                self.observationId: {
                    cfg.FILE: {"1": ["media.mp4"]},
                    cfg.PLOT_DATA: {},
                }
            },
        }

    def close_observation_tools(self):
        self.close_observation_tools_calls += 1

    def removeDockWidget(self, dock_widget):
        self.removed_docks.append(dock_widget)
        self.events.append("removeDockWidget")

    def saveState(self):
        return b"state"


def allow_observation_close(monkeypatch):
    monkeypatch.setattr(observation_operations.menu_options, "update_menu", lambda self: None)
    monkeypatch.setattr(observation_operations.project_functions, "check_state_events_obs", lambda *args, **kwargs: (True, ""))


def test_shutdown_embedded_mpv_stops_clears_callback_and_terminates():
    events = []
    player = FakeEmbeddedMpvPlayer(events=events)

    observation_operations._shutdown_mpv_player(player, player_number=1, ipc_mode=False)

    assert player.stop_calls == 1
    assert player._log_handler is None
    assert player.terminate_calls == 1
    assert events == ["stop", "terminate"]


def test_shutdown_embedded_mpv_continues_when_stop_fails():
    events = []
    player = FakeEmbeddedMpvPlayer(events=events, stop_error=RuntimeError("stop failed"))

    observation_operations._shutdown_mpv_player(player, player_number=1, ipc_mode=False)

    assert player.stop_calls == 1
    assert player._log_handler is None
    assert player.terminate_calls == 1
    assert events == ["stop", "terminate"]


def test_shutdown_ipc_mpv_kills_process_when_wait_times_out():
    process = FakeProcess(wait_error=subprocess.TimeoutExpired(cmd="mpv", timeout=3))
    player = FakeIpcMpvPlayer(process)

    observation_operations._shutdown_mpv_player(player, player_number=1, ipc_mode=True)

    assert player.stop_calls == 1
    assert player.terminate_calls == 0
    assert process.terminate_calls == 1
    assert process.wait_calls == [3]
    assert process.kill_calls == 1


def test_close_observation_shuts_down_embedded_mpv_before_removing_dock(monkeypatch):
    allow_observation_close(monkeypatch)
    events = []
    player = FakeEmbeddedMpvPlayer(events=events)
    player_dock = FakeDockWidget(player, events=events)
    window = FakeObservationWindow([player_dock], events=events)

    observation_operations.close_observation(window)

    assert player.stop_calls == 1
    assert player._log_handler is None
    assert player.terminate_calls == 1
    assert window.removed_docks == [player_dock]
    assert player_dock.delete_later_calls == 1
    assert player_dock.object_name == ""
    assert window.dw_player == []
    assert events == ["stop", "terminate", "removeDockWidget", "deleteLater"]


def test_close_observation_releases_render_context_before_terminating_player(monkeypatch):
    """Verify the macOS render context is freed before terminating libmpv.

    Function written by Codex - ChatGPT 6.
    """
    allow_observation_close(monkeypatch)
    events = []
    player = FakeEmbeddedMpvPlayer(events=events)
    dock = FakeDockWidget(player, events=events)
    dock.release_video_output = Mock(side_effect=lambda: events.append("release_render_context"))
    window = FakeObservationWindow([dock], events=events)

    observation_operations.close_observation(window)

    dock.release_video_output.assert_called_once_with()
    assert events == ["stop", "release_render_context", "terminate", "removeDockWidget", "deleteLater"]
    assert window.dw_player == []


def test_close_observation_still_removes_dock_when_embedded_terminate_fails(monkeypatch):
    allow_observation_close(monkeypatch)
    player = FakeEmbeddedMpvPlayer(terminate_error=RuntimeError("terminate failed"))
    player_dock = FakeDockWidget(player)
    window = FakeObservationWindow([player_dock])

    observation_operations.close_observation(window)

    assert player.stop_calls == 1
    assert player.terminate_calls == 1
    assert window.removed_docks == [player_dock]
    assert player_dock.delete_later_calls == 1
    assert window.dw_player == []


def test_create_and_register_player_binds_all_8_players_without_closure_aliasing(monkeypatch):
    """Consolidated registration binds all 11 keys for players 0..7 with distinct indices and player 0 observers."""
    from types import SimpleNamespace

    from boris import player_dock_widget

    class FakeSignal:
        def __init__(self):
            self.emitted = []

        def emit(self, *args):
            self.emitted.append(args)

    class RecordingPlayer:
        def __init__(self):
            self.observers = {}
            self.keys = {}

        def property_observer(self, prop_name):
            def _dec(fn):
                self.observers[prop_name] = fn
                return fn

            return _dec

        def on_key_press(self, key_name):
            def _dec(fn):
                self.keys[key_name] = fn
                return fn

            return _dec

    created_docks = []

    def fake_dw_player(idx, parent):
        dock = SimpleNamespace(id_=idx, parent=parent, player=RecordingPlayer())
        created_docks.append(dock)
        return dock

    monkeypatch.setattr(player_dock_widget, "DW_player", fake_dw_player)

    window = SimpleNamespace(
        MPV_IPC_MODE=False,
        time_observer_signal=FakeSignal(),
        mpv_eof_reached_signal=FakeSignal(),
        video_click_signal=FakeSignal(),
    )

    docks = [observation_operations._create_and_register_player(window, idx) for idx in range(cfg.N_PLAYER)]

    assert len(docks) == cfg.N_PLAYER == 8
    assert set(docks[0].player.observers.keys()) == {"time-pos", "eof-reached"}
    for idx in range(1, cfg.N_PLAYER):
        assert docks[idx].player.observers == {}

    # Player 0 observers forward non-None values and ignore None
    docks[0].player.observers["time-pos"]("time-pos", None)
    docks[0].player.observers["time-pos"]("time-pos", 12.5)
    docks[0].player.observers["eof-reached"]("eof-reached", None)
    docks[0].player.observers["eof-reached"]("eof-reached", True)
    assert window.time_observer_signal.emitted == [(12.5,)]
    assert window.mpv_eof_reached_signal.emitted == [(True,)]

    # Every player registers the exact 11 key bindings with distinct player indices
    expected_keys = set(observation_operations._PLAYER_KEY_BINDINGS)
    assert len(expected_keys) == 11
    expected_emissions = []
    for idx, dock in enumerate(docks):
        assert set(dock.player.keys.keys()) == expected_keys
        for key in observation_operations._PLAYER_KEY_BINDINGS:
            dock.player.keys[key]()
            expected_emissions.append((idx, key))

    assert window.video_click_signal.emitted == expected_emissions


def test_create_and_register_player_skips_mpv_callbacks_in_ipc_mode(monkeypatch):
    """IPC mode does not register libmpv property observers or key press callbacks."""
    from types import SimpleNamespace

    from boris import player_dock_widget

    player = SimpleNamespace(
        property_observer=Mock(side_effect=AssertionError("must not register property_observer in IPC mode")),
        on_key_press=Mock(side_effect=AssertionError("must not register on_key_press in IPC mode")),
    )
    monkeypatch.setattr(player_dock_widget, "DW_player", lambda idx, parent: SimpleNamespace(id_=idx, player=player))
    window = SimpleNamespace(MPV_IPC_MODE=True)

    dock = observation_operations._create_and_register_player(window, 0)
    assert dock.id_ == 0


def test_close_observation_disconnects_media_signals_preventing_stacking(monkeypatch):
    """Reopening media observations after close_observation must not stack signal connections."""
    from PySide6.QtCore import QObject, Signal

    allow_observation_close(monkeypatch)

    class SignalWindow(QObject):
        time_observer_signal = Signal(float)
        mpv_eof_reached_signal = Signal(float)
        video_click_signal = Signal(int, str)

        def __init__(self):
            super().__init__()
            self.timer_calls = []
            self.eof_calls = []
            self.click_calls = []
            self._reset_observation_state()

        def _reset_observation_state(self):
            self.MPV_IPC_MODE = False
            self.currentSubject = "subject"
            self.dwEvents = FakeWidget()
            self.dw_info = FakeWidget()
            self.dw_player = [FakeDockWidget(FakeEmbeddedMpvPlayer())]
            self.ext_data_timer_list = []
            self.lbFocalSubject = FakeWidget()
            self.lb_current_media_time = FakeWidget()
            self.lb_obs_time_interval = FakeWidget()
            self.lb_player_status = FakeWidget()
            self.lb_video_info = FakeWidget()
            self.lb_zoom_level = FakeWidget()
            self.lbTimeOffset = FakeWidget()
            self.observationId = "observation-1"
            self.playerType = cfg.MEDIA
            self.plot_data = {}
            self.plot_timer = FakeTimer()
            self.statusbar = FakeStatusBar()
            self.twSubjects = FakeSubjectsTable()
            self.verticalLayout_9 = FakeLayout()
            self.video_slider = FakeWidget()
            self.w_obs_info = FakeWidget()
            self.pj = {
                cfg.ETHOGRAM: {},
                cfg.OBSERVATIONS: {
                    self.observationId: {
                        cfg.FILE: {"1": ["media.mp4"]},
                        cfg.PLOT_DATA: {},
                    }
                },
            }

        def mpv_timer_out(self, val):
            self.timer_calls.append(val)

        def mpv_eof_reached(self, val):
            self.eof_calls.append(val)

        def player_clicked(self, idx, cmd):
            self.click_calls.append((idx, cmd))

        def close_observation_tools(self):
            pass

        def removeDockWidget(self, _dock):
            pass

        def saveState(self):
            return b"state"

    win = SignalWindow()

    def connect_media_signals():
        observation_operations._disconnect_media_signals(win)
        win.time_observer_signal.connect(win.mpv_timer_out)
        win.mpv_eof_reached_signal.connect(win.mpv_eof_reached)
        win.video_click_signal.connect(win.player_clicked)

    # First open -> close -> second open -> emit once
    connect_media_signals()
    observation_operations.close_observation(win)

    win._reset_observation_state()
    connect_media_signals()

    win.time_observer_signal.emit(1.5)
    win.mpv_eof_reached_signal.emit(1.0)
    win.video_click_signal.emit(0, "MBTN_LEFT")

    assert win.timer_calls == [1.5]
    assert win.eof_calls == [1.0]
    assert win.click_calls == [(0, "MBTN_LEFT")]

    # After closing again, signals are disconnected (zero additional deliveries)
    observation_operations.close_observation(win)
    win.time_observer_signal.emit(2.5)
    win.mpv_eof_reached_signal.emit(1.0)
    win.video_click_signal.emit(0, "MBTN_LEFT")

    assert win.timer_calls == [1.5]
    assert win.eof_calls == [1.0]
    assert win.click_calls == [(0, "MBTN_LEFT")]


def test_is_windows_vm_uses_shell_false_and_caches_result(monkeypatch):
    """_is_windows_vm invokes wmic with shell=False once per process and handles missing wmic safely."""
    from types import SimpleNamespace

    observation_operations._is_windows_vm.cache_clear()
    monkeypatch.setattr(sys, "platform", "linux")
    run_mock = Mock(side_effect=AssertionError("wmic must not run on Linux"))
    monkeypatch.setattr(observation_operations.subprocess, "run", run_mock)
    assert observation_operations._is_windows_vm() is False

    observation_operations._is_windows_vm.cache_clear()
    monkeypatch.setattr(sys, "platform", "win32")
    run_mock = Mock(return_value=SimpleNamespace(stdout=b"SerialNumber  \r\r\n0  \r\r\n"))
    monkeypatch.setattr(observation_operations.subprocess, "run", run_mock)

    assert observation_operations._is_windows_vm() is True
    assert observation_operations._is_windows_vm() is True
    run_mock.assert_called_once()
    assert run_mock.call_args.args[0] == ["wmic", "bios", "get", "serialnumber"]
    assert run_mock.call_args.kwargs["shell"] is False

    observation_operations._is_windows_vm.cache_clear()
    monkeypatch.setattr(observation_operations.subprocess, "run", Mock(side_effect=FileNotFoundError("no wmic")))
    assert observation_operations._is_windows_vm() is False
    observation_operations._is_windows_vm.cache_clear()


def test_apply_player_hwdec_reconciles_windows_vm_and_opengl_copy_back(monkeypatch):
    """_apply_player_hwdec forces 'no' on Windows VMs and keeps logical preferences with EmbeddedMPV."""
    from types import SimpleNamespace

    from boris import media_backend, video_render_widget

    class FakeBaseMPV:
        def __init__(self, **kwargs):
            object.__setattr__(self, "_props", {})

        def __setattr__(self, name, value):
            if not name.startswith("_"):
                self._props[name] = value
            else:
                object.__setattr__(self, name, value)

        def __getattr__(self, name):
            return object.__getattribute__(self, "_props")[name]

    monkeypatch.setattr(media_backend, "load_mpv", lambda allow_interactive_recovery=False: SimpleNamespace(MPV=FakeBaseMPV))
    monkeypatch.setattr(video_render_widget, "_embedded_mpv_cls_cache", {})

    # Non-VM OpenGL player: logical 'auto' maps to backend 'auto-copy' without clobbering config_param
    monkeypatch.setattr(observation_operations, "_is_windows_vm", lambda: False)
    window = SimpleNamespace(config_param={cfg.MPV_HWDEC: cfg.MPV_HWDEC_AUTO})
    player = video_render_widget.EmbeddedMPV(SimpleNamespace(set_player=lambda _p: None))

    effective = observation_operations._apply_player_hwdec(window, player, 0)
    assert player._props["hwdec"] == "auto-copy"
    assert effective == cfg.MPV_HWDEC_AUTO
    assert window.config_param[cfg.MPV_HWDEC] == cfg.MPV_HWDEC_AUTO

    # Windows VM OpenGL player: forces 'no' verbatim without copy-back translation
    monkeypatch.setattr(observation_operations, "_is_windows_vm", lambda: True)
    window_vm = SimpleNamespace(config_param={cfg.MPV_HWDEC: cfg.MPV_HWDEC_AUTO})
    player_vm = video_render_widget.EmbeddedMPV(SimpleNamespace(set_player=lambda _p: None))

    effective_vm = observation_operations._apply_player_hwdec(window_vm, player_vm, 0)
    assert player_vm._props["hwdec"] == cfg.MPV_HWDEC_NO
    assert effective_vm == cfg.MPV_HWDEC_NO
    assert window_vm.config_param[cfg.MPV_HWDEC] == cfg.MPV_HWDEC_NO
