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
        _pending_playlist_seek={},
        time_observer_signal=FakeSignal(),
        mpv_eof_reached_signal=FakeSignal(),
        video_click_signal=FakeSignal(),
        secondary_playlist_seek_signal=FakeSignal(),
    )

    docks = [observation_operations._create_and_register_player(window, idx) for idx in range(cfg.N_PLAYER)]

    assert len(docks) == cfg.N_PLAYER == 8
    assert set(docks[0].player.observers.keys()) == {"time-pos", "eof-reached", "core-idle"}
    for idx in range(1, cfg.N_PLAYER):
        assert set(docks[idx].player.observers.keys()) == {"playlist-pos", "time-pos"}
        # Idle secondary observers emit nothing when no seek is pending
        docks[idx].player.observers["time-pos"]("time-pos", 1.0)
        docks[idx].player.observers["playlist-pos"]("playlist-pos", 1)
    assert window.secondary_playlist_seek_signal.emitted == []
    # Pending secondary seek triggers secondary_playlist_seek_signal with exact player index
    window._pending_playlist_seek[3] = (1, 2.5)
    docks[3].player.observers["time-pos"]("time-pos", 0.0)
    assert window.secondary_playlist_seek_signal.emitted == [(3,)]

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


def test_is_windows_vm_falls_back_to_powershell_when_wmic_missing(monkeypatch):
    """F2: On Windows 11 24H2 without wmic, PowerShell CIM fallback detects VM serial '0' and virtual GPUs."""
    from types import SimpleNamespace

    monkeypatch.setattr(sys, "platform", "win32")

    def _run_sequence(ps_stdout: bytes):
        calls = []

        def _fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if cmd[0] == "wmic":
                raise FileNotFoundError("wmic not found")
            return SimpleNamespace(stdout=ps_stdout, returncode=0)

        return calls, _fake_run

    # Serial number 0 -> VM detected
    observation_operations._is_windows_vm.cache_clear()
    calls, fake_run = _run_sequence(b"0\r\nMicrosoft Basic Display Adapter\r\n")
    monkeypatch.setattr(observation_operations.subprocess, "run", fake_run)
    assert observation_operations._is_windows_vm() is True
    assert len(calls) == 2
    assert calls[1][0][0] == "powershell.exe"
    assert calls[1][1]["shell"] is False

    # Non-zero serial with VirtIO / QEMU / VMware GPU -> VM detected
    for gpu in (b"Red Hat VirtIO GPU DOD controller", b"VMware SVGA 3D", b"VirtualBox Graphics Adapter"):
        observation_operations._is_windows_vm.cache_clear()
        _, fake_run = _run_sequence(b"PF3ABC12\r\n" + gpu + b"\r\n")
        monkeypatch.setattr(observation_operations.subprocess, "run", fake_run)
        assert observation_operations._is_windows_vm() is True

    # Physical host serial + physical GPU -> not a VM
    observation_operations._is_windows_vm.cache_clear()
    _, fake_run = _run_sequence(b"PF3ABC12\r\nIntel(R) Iris(R) Xe Graphics\r\n")
    monkeypatch.setattr(observation_operations.subprocess, "run", fake_run)
    assert observation_operations._is_windows_vm() is False
    observation_operations._is_windows_vm.cache_clear()


def test_readiness_failure_aborts_loading_and_cleans_up_docks(monkeypatch, tmp_path):
    """F1: wait_for_video_output() returning False aborts media init and tears down created docks."""
    from types import SimpleNamespace

    media1 = tmp_path / "cam1.mp4"
    media2 = tmp_path / "cam2.mp4"
    media1.write_bytes(b"")
    media2.write_bytes(b"")

    created = []

    class ReadinessDock:
        def __init__(self, idx, ready):
            self.id_ = idx
            self._ready = ready
            self.object_name = f"player{idx + 1}"
            self.delete_later_calls = 0
            self.release_calls = 0
            self.frame_viewer = SimpleNamespace(mouse_pressed_signal=SimpleNamespace(connect=Mock()))
            self.videoframe = SimpleNamespace(_forwards_mouse_to_mpv=True)
            self.key_pressed_signal = SimpleNamespace(connect=Mock())
            self.volume_slider_moved_signal = SimpleNamespace(connect=Mock())
            self.mute_action_triggered_signal = SimpleNamespace(connect=Mock())
            self.resize_signal = SimpleNamespace(connect=Mock())
            self.player = SimpleNamespace(
                playlist=[{"filename": str(media1 if idx == 0 else media2)}],
                playlist_append=Mock(),
                wait_until_playing=Mock(),
                seek=Mock(),
                stop=Mock(),
                terminate=Mock(),
                hwdec="auto",
            )

        def setFloating(self, _v):
            pass

        def setVisible(self, _v):
            pass

        def setFeatures(self, _f):
            pass

        def setWindowTitle(self, _t):
            pass

        def setObjectName(self, name):
            self.object_name = name

        def wait_for_video_output(self):
            return self._ready

        def release_video_output(self):
            self.release_calls += 1

        def deleteLater(self):
            self.delete_later_calls += 1

    monkeypatch.setattr(
        observation_operations,
        "_create_and_register_player",
        lambda _self, idx: created.append(ReadinessDock(idx, ready=(idx == 0))) or created[-1],
    )
    monkeypatch.setattr(observation_operations.project_functions, "full_path", lambda p, _pf: p)
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(observation_operations, "QSlider", lambda *a, **kw: SimpleNamespace(
        setFocusPolicy=Mock(), setMaximum=Mock(), sliderMoved=SimpleNamespace(connect=Mock()), sliderReleased=SimpleNamespace(connect=Mock())
    ))

    win = SimpleNamespace(
        MPV_IPC_MODE=False,
        observationId="obs1",
        projectFileName=str(tmp_path / "proj.boris"),
        config_param={cfg.MPV_HWDEC: cfg.MPV_HWDEC_AUTO},
        dwEthogram=FakeWidget(),
        dwSubjects=FakeWidget(),
        dwEvents=FakeWidget(),
        dw_info=FakeWidget(),
        pj={
            cfg.OBSERVATIONS: {
                "obs1": {
                    cfg.TYPE: cfg.MEDIA,
                    cfg.FILE: {"1": [str(media1)], "2": [str(media2)]},
                    cfg.MEDIA_INFO: {
                        cfg.LENGTH: {str(media1): 10.0, str(media2): 10.0},
                        cfg.FPS: {str(media1): 30.0, str(media2): 30.0},
                    },
                }
            }
        },
        pb_live_obs=SimpleNamespace(setEnabled=Mock()),
        w_live=SimpleNamespace(setVisible=Mock()),
        w_obs_info=SimpleNamespace(setVisible=Mock()),
        lb_current_media_time=SimpleNamespace(setFont=Mock()),
        lb_video_info=SimpleNamespace(setFont=Mock()),
        lb_zoom_level=SimpleNamespace(setFont=Mock()),
        verticalLayout_9=SimpleNamespace(addWidget=Mock()),
        setDockOptions=Mock(),
        addDockWidget=Mock(),
        dockWidgetArea=Mock(return_value=1),
        resizeDocks=Mock(),
        width=Mock(return_value=800),
        seek_mediaplayer=Mock(),
        frame_image_clicked=Mock(),
        signal_from_widget=Mock(),
        set_volume=Mock(),
        set_mute=Mock(),
        resize_dw=Mock(),
        video_slider_sliderMoved=Mock(),
        video_slider_sliderReleased=Mock(),
        removed_docks=[],
        _reset_playback_sync=Mock(),
    )
    win.removeDockWidget = lambda d: win.removed_docks.append(d)

    assert observation_operations.initialize_new_media_observation(win) is False
    assert len(created) == 2
    assert created[1].player.playlist_append.call_count == 0
    assert created[1].player.wait_until_playing.call_count == 0
    assert all(d.player.stop.call_count == 1 and d.player.terminate.call_count == 1 for d in created)
    assert all(d.release_calls == 1 and d.delete_later_calls == 1 and d.object_name == "" for d in created)
    assert win.removed_docks == created
    assert win.dw_player == []


def test_initialize_new_media_observation_preserves_interval_start(monkeypatch, tmp_path):
    """F6: Opening interval [6, 9] s with offset +1.5 s leaves master at 6 s, status at 6 s, secondary enabled at 4.5 s."""
    from types import SimpleNamespace

    from boris import core, playback_sync

    media1 = tmp_path / "cam1.mp4"
    media2 = tmp_path / "cam2.mp4"
    media1.write_bytes(b"")
    media2.write_bytes(b"")

    class FakeInitPlayer:
        def __init__(self, path):
            self.playlist = [{"filename": str(path)}]
            self.playlist_count = 1
            self.playlist_pos = 0
            self.duration = 20.0
            self.time_pos = 0.0
            self.pause = True
            self.speed = 1.0
            self.mute = False
            self.video_format = "h264"
            self.audio_bitrate = 128000
            self.hwdec = "auto"

        def playlist_append(self, _p):
            pass

        def wait_until_playing(self):
            pass

        def seek(self, amount, reference="absolute", precision="exact"):
            self.time_pos = float(amount)

    class FakeInitDock:
        def __init__(self, idx, path):
            self.id_ = idx
            self._media_enabled = True
            self._user_muted = False
            self.player = FakeInitPlayer(path)
            self.stack = SimpleNamespace(current_index=0, setCurrentIndex=lambda i: setattr(self.stack, "current_index", i))
            self.frame_viewer = SimpleNamespace(mouse_pressed_signal=SimpleNamespace(connect=Mock()))
            self.videoframe = SimpleNamespace(_forwards_mouse_to_mpv=True)
            self.key_pressed_signal = SimpleNamespace(connect=Mock())
            self.volume_slider_moved_signal = SimpleNamespace(connect=Mock())
            self.mute_action_triggered_signal = SimpleNamespace(connect=Mock())
            self.resize_signal = SimpleNamespace(connect=Mock())

        def setFloating(self, _v):
            pass

        def setVisible(self, _v):
            pass

        def setFeatures(self, _f):
            pass

        def setWindowTitle(self, _t):
            pass

        def wait_for_video_output(self):
            return True

    monkeypatch.setattr(
        observation_operations,
        "_create_and_register_player",
        lambda _self, idx: FakeInitDock(idx, media1 if idx == 0 else media2),
    )
    monkeypatch.setattr(observation_operations.project_functions, "full_path", lambda p, _pf: p)
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(observation_operations.menu_options, "update_menu", lambda _s: None)
    monkeypatch.setattr(observation_operations, "QSlider", lambda *a, **kw: SimpleNamespace(
        setFocusPolicy=Mock(), setMaximum=Mock(), setValue=Mock(),
        sliderMoved=SimpleNamespace(connect=Mock()), sliderReleased=SimpleNamespace(connect=Mock()),
    ))
    monkeypatch.setattr(observation_operations.QTimer, "singleShot", lambda _ms, _cb: None)

    sync_calls = []
    timer_calls = []
    win = SimpleNamespace(
        MPV_IPC_MODE=False,
        observationId="obs1",
        projectFileName=str(tmp_path / "proj.boris"),
        config_param={cfg.MPV_HWDEC: cfg.MPV_HWDEC_AUTO},
        dwEthogram=FakeWidget(),
        dwSubjects=FakeWidget(),
        dwEvents=FakeWidget(),
        dw_info=FakeWidget(),
        saved_state=b"state",
        play_rate=1.0,
        _observer_coalescer=playback_sync.ObserverCoalescer(),
        _multicam_sync=playback_sync.MultiCamSyncController(),
        _pending_playlist_seek={},
        _pending_seek_retry_scheduled=set(),
        _in_mpv_timer_out=False,
        _last_geom_frame=None,
        user_move_slider=False,
        geometric_measurements_mode=False,
        pj={
            cfg.ETHOGRAM: {},
            cfg.OBSERVATIONS: {
                "obs1": {
                    cfg.TYPE: cfg.MEDIA,
                    cfg.OBSERVATION_TIME_INTERVAL: [6, 9],
                    cfg.FILE: {"1": [str(media1)], "2": [str(media2)]},
                    cfg.MEDIA_INFO: {
                        cfg.LENGTH: {str(media1): 20.0, str(media2): 20.0},
                        cfg.FPS: {str(media1): 30.0, str(media2): 30.0},
                        cfg.OFFSET: {"2": 1.5},
                    },
                }
            },
        },
        pb_live_obs=SimpleNamespace(setEnabled=Mock()),
        w_live=SimpleNamespace(setVisible=Mock()),
        w_obs_info=SimpleNamespace(setVisible=Mock()),
        lb_current_media_time=SimpleNamespace(setFont=Mock()),
        lb_video_info=SimpleNamespace(setFont=Mock()),
        lb_zoom_level=SimpleNamespace(setFont=Mock()),
        actionPlay=SimpleNamespace(setIcon=Mock()),
        verticalLayout_9=SimpleNamespace(addWidget=Mock()),
        time_observer_signal=SimpleNamespace(connect=Mock(), disconnect=Mock()),
        mpv_eof_reached_signal=SimpleNamespace(connect=Mock(), disconnect=Mock()),
        video_click_signal=SimpleNamespace(connect=Mock(), disconnect=Mock()),
        secondary_playlist_seek_signal=SimpleNamespace(connect=Mock(), disconnect=Mock()),
        setDockOptions=Mock(),
        addDockWidget=Mock(),
        dockWidgetArea=Mock(return_value=1),
        resizeDocks=Mock(),
        width=Mock(return_value=800),
        frame_image_clicked=Mock(),
        signal_from_widget=Mock(),
        set_volume=Mock(),
        set_mute=Mock(),
        resize_dw=Mock(),
        video_slider_sliderMoved=Mock(),
        video_slider_sliderReleased=Mock(),
        display_statusbar_info=Mock(),
        show_plot_widget=Mock(),
        load_tw_events=Mock(),
        restoreState=Mock(),
        saveState=Mock(return_value=b"state"),
        mpv_eof_reached=Mock(),
        player_clicked=Mock(),
        is_playing=lambda: False,
    )
    win._reset_playback_sync = lambda: core.MainWindow._reset_playback_sync(win)
    win.media_player_enabled = lambda n, enable: core.MainWindow.media_player_enabled(win, n, enable)
    win._apply_sync_action = lambda n, action: core.MainWindow._apply_sync_action(win, n, action)
    win._seek_player_playlist_item = lambda p, i, t: core.MainWindow._seek_player_playlist_item(win, p, i, t)
    win._apply_pending_playlist_seek = lambda p: core.MainWindow._apply_pending_playlist_seek(win, p)

    def _sync(n, t, **kw):
        sync_calls.append((n, t))
        return core.MainWindow.sync_time(win, n, t, **kw)

    win.sync_time = _sync
    win.seek_mediaplayer = lambda t, player=0: core.MainWindow.seek_mediaplayer(win, t, player=player)
    win.mpv_timer_out = lambda value=None, **kw: timer_calls.append((value, kw))

    monkeypatch.setattr("boris.video_operations.display_play_rate", lambda _s: None)
    monkeypatch.setattr("boris.video_operations.display_zoom_level", lambda _s: None)

    assert observation_operations.initialize_new_media_observation(win) is True
    assert win.dw_player[0].player.time_pos == 6.0
    assert win.dw_player[1].player.time_pos == 4.5
    assert win.dw_player[1].stack.current_index == cfg.VIDEO_VIEWER
    assert win.dw_player[1]._media_enabled is True
    assert sync_calls[-1] == (1, 6)
    assert timer_calls[-1] == (None, {"force": True})


def test_r2_4_fractional_interval_start_is_not_truncated(tmp_path, monkeypatch):
    """R2-4: Fractional OBSERVATION_TIME_INTERVAL [6.750, 9] seeks master to 6.750 and secondary to 5.250."""
    from decimal import Decimal as dec
    from types import SimpleNamespace
    from unittest.mock import Mock

    from boris import core, playback_sync

    media1, media2 = tmp_path / "a.mp4", tmp_path / "b.mp4"
    media1.write_bytes(b"0")
    media2.write_bytes(b"0")

    class _Stack:
        def __init__(self):
            self.current_index = cfg.VIDEO_VIEWER

        def setCurrentIndex(self, idx):
            self.current_index = idx

        def currentIndex(self):
            return self.current_index

    class _Player:
        def __init__(self):
            self.playlist = []
            self.playlist_pos = 0
            self.playlist_count = 0
            self.duration = 20.0
            self.time_pos = 0.0
            self.pause = True
            self.speed = 1.0
            self.keep_open = False
            self.keep_open_pause = True
            self.image_display_duration = 1
            self.audio_bitrate = 128000
            self.video_format = "h264"
            self.mute = False
            self.eof_reached = False
            self.core_idle = False

        def playlist_append(self, path):
            self.playlist.append({"filename": path})
            self.playlist_count = len(self.playlist)

        def wait_until_playing(self):
            pass

        def seek(self, val, mode="absolute", precision="exact"):
            self.time_pos = float(val)

    def _make_dw(_self, idx):
        sig = SimpleNamespace(connect=Mock(), disconnect=Mock())
        return SimpleNamespace(
            id_=idx,
            player=_Player(),
            stack=_Stack(),
            videoframe=SimpleNamespace(left_clicked_signal=sig, _forwards_mouse_to_mpv=True),
            frame_viewer=SimpleNamespace(mouse_pressed_signal=sig, clear=Mock()),
            key_pressed_signal=sig,
            volume_slider_moved_signal=sig,
            mute_action_triggered_signal=sig,
            resize_signal=sig,
            setFloating=Mock(),
            setFeatures=Mock(),
            setVisible=Mock(),
            setWindowTitle=Mock(),
            wait_for_video_output=Mock(return_value=True),
            _media_enabled=True,
            _user_muted=False,
            _mute_forced_by_disable=False,
        )

    monkeypatch.setattr(observation_operations, "_create_and_register_player", _make_dw)
    monkeypatch.setattr(observation_operations.project_functions, "full_path", lambda p, _pf: p)
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    monkeypatch.setattr(observation_operations.menu_options, "update_menu", lambda _s: None)
    monkeypatch.setattr(
        observation_operations,
        "QSlider",
        lambda *a, **kw: SimpleNamespace(
            setFocusPolicy=Mock(),
            setMaximum=Mock(),
            setValue=Mock(),
            sliderMoved=SimpleNamespace(connect=Mock()),
            sliderReleased=SimpleNamespace(connect=Mock()),
        ),
    )
    monkeypatch.setattr(observation_operations.QTimer, "singleShot", lambda _ms, _cb: None)
    monkeypatch.setattr("boris.video_operations.display_play_rate", lambda _s: None)
    monkeypatch.setattr("boris.video_operations.display_zoom_level", lambda _s: None)

    obs = {
        cfg.TYPE: cfg.MEDIA,
        cfg.OBSERVATION_TIME_INTERVAL: [dec("6.750"), dec("9.000")],
        cfg.TIME_OFFSET: 0,
        cfg.EVENTS: [],
        cfg.FILE: {"1": [str(media1)], "2": [str(media2)]},
        cfg.MEDIA_INFO: {
            cfg.LENGTH: {str(media1): 20.0, str(media2): 20.0},
            cfg.FPS: {str(media1): 30.0, str(media2): 30.0},
            cfg.OFFSET: {"1": 0.0, "2": 1.5},
        },
    }
    status_texts: list[str] = []
    win = SimpleNamespace(
        MPV_IPC_MODE=False,
        observationId="obs_frac",
        projectFileName=str(tmp_path / "proj.boris"),
        config_param={cfg.MPV_HWDEC: cfg.MPV_HWDEC_AUTO, "time_format": cfg.S, "beep_every": 0},
        dwEthogram=SimpleNamespace(setVisible=Mock()),
        dwSubjects=SimpleNamespace(setVisible=Mock()),
        dwEvents=SimpleNamespace(setVisible=Mock()),
        dw_info=SimpleNamespace(setVisible=Mock()),
        saved_state=b"state",
        play_rate=1.0,
        _observer_coalescer=playback_sync.ObserverCoalescer(),
        _multicam_sync=playback_sync.MultiCamSyncController(),
        _pending_playlist_seek={},
        _pending_seek_retry_scheduled=set(),
        _applied_master_seek=None,
        _in_mpv_timer_out=False,
        _last_geom_frame=None,
        user_move_slider=False,
        geometric_measurements_mode=False,
        currentSubject="",
        subject_name_index={},
        state_behaviors_codes=[],
        media_scan_sampling_mem=[],
        mem_media_name="",
        mem_playlist_index=None,
        pj={cfg.ETHOGRAM: {}, cfg.SUBJECTS: {}, cfg.OBSERVATIONS: {"obs_frac": obs}},
        pb_live_obs=SimpleNamespace(setEnabled=Mock()),
        w_live=SimpleNamespace(setVisible=Mock()),
        w_obs_info=SimpleNamespace(setVisible=Mock()),
        lb_current_media_time=SimpleNamespace(setFont=Mock(), setText=lambda txt: status_texts.append(txt)),
        lbCurrentStates=SimpleNamespace(setText=Mock()),
        lb_video_info=SimpleNamespace(setFont=Mock()),
        lb_zoom_level=SimpleNamespace(setFont=Mock()),
        actionPlay=SimpleNamespace(setIcon=Mock()),
        verticalLayout_9=SimpleNamespace(addWidget=Mock()),
        time_observer_signal=SimpleNamespace(connect=Mock(), disconnect=Mock()),
        mpv_eof_reached_signal=SimpleNamespace(connect=Mock(), disconnect=Mock()),
        video_click_signal=SimpleNamespace(connect=Mock(), disconnect=Mock()),
        secondary_playlist_seek_signal=SimpleNamespace(connect=Mock(), disconnect=Mock()),
        setDockOptions=Mock(),
        addDockWidget=Mock(),
        dockWidgetArea=Mock(return_value=1),
        resizeDocks=Mock(),
        width=Mock(return_value=800),
        frame_image_clicked=Mock(),
        signal_from_widget=Mock(),
        set_volume=Mock(),
        set_mute=Mock(),
        resize_dw=Mock(),
        video_slider_sliderMoved=Mock(),
        video_slider_sliderReleased=Mock(),
        display_statusbar_info=Mock(),
        show_plot_widget=Mock(),
        load_tw_events=Mock(),
        restoreState=Mock(),
        saveState=Mock(return_value=b"state"),
        mpv_eof_reached=Mock(),
        player_clicked=Mock(),
        get_events_current_row=Mock(),
        show_current_states_in_subjects_table=Mock(),
        get_frame_index=Mock(return_value=202),
        is_playing=lambda: False,
    )
    for name in (
        "_reset_playback_sync",
        "media_player_enabled",
        "_apply_sync_action",
        "_seek_player_playlist_item",
        "_apply_pending_playlist_seek",
        "_flush_pending_playlist_seeks",
        "sync_time",
        "_sync_secondary_players",
        "seek_mediaplayer",
        "getLaps",
        "current_media_path",
        "mpv_timer_out",
    ):
        setattr(win, name, lambda *a, _n=name, **kw: getattr(core.MainWindow, _n)(win, *a, **kw))

    assert observation_operations.initialize_new_media_observation(win) is True
    assert abs(win.dw_player[0].player.time_pos - 6.750) < 1e-9
    assert abs(win.dw_player[1].player.time_pos - 5.250) < 1e-9
    assert any("6.750" in s for s in status_texts)

