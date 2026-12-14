"""Test the cross-platform OpenGL render widget and backend selection without requiring native OpenGL or libmpv."""

import ctypes
import logging
import sys
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from boris import media_backend, player_dock_widget, video_render_widget


@pytest.fixture
def fake_mpv(monkeypatch):
    """Provide a stand-in libmpv module through media_backend without touching system libraries."""

    class FakeBaseMPV:
        def __init__(self, **kwargs):
            object.__setattr__(self, "init_kwargs", kwargs)
            object.__setattr__(self, "_props", {})
            object.__setattr__(self, "handle", True)

        def __setattr__(self, name, value):
            if name != "handle" and not name.startswith("_"):
                self._props[name] = value
            else:
                object.__setattr__(self, name, value)

        def __getattr__(self, name):
            props = object.__getattribute__(self, "_props")
            if name in props:
                return props[name]
            raise AttributeError(name)

        def command(self, name, *args, decoder=None, **kwargs):
            return ("sync", name, args, decoder, kwargs)

    mod = SimpleNamespace(
        MPV=FakeBaseMPV,
        MpvGlGetProcAddressFn=lambda fn: ("proc_cb", fn),
        MpvRenderContext=Mock(),
        strict_decoder=object(),
    )
    monkeypatch.setattr(media_backend, "load_mpv", lambda allow_interactive_recovery=False: mod)
    monkeypatch.setattr(video_render_widget, "_embedded_mpv_cls_cache", {})
    return mod


def test_import_video_render_widget_has_no_macos_cdll_or_libmpv_requirement(monkeypatch):
    """Importing boris.video_render_widget must succeed on headless Linux without CDLL or libmpv."""
    cdll_mock = Mock(side_effect=AssertionError("ctypes.CDLL must not be called"))
    monkeypatch.setattr(ctypes, "CDLL", cdll_mock)
    monkeypatch.setattr(media_backend, "load_mpv", Mock(side_effect=AssertionError("libmpv must be lazy")))

    assert video_render_widget.VideoRenderWidget is not None
    assert video_render_widget.EmbeddedMPV is not None
    cdll_mock.assert_not_called()


def test_application_shutdown_releases_context_before_terminating_player(monkeypatch):
    """Release each context before its player, and allow repeated cleanup."""
    events = Mock()
    player = SimpleNamespace(handle=True, terminate=events.terminate)
    context = SimpleNamespace(free=events.free)
    widget = SimpleNamespace(
        player=player,
        _render_ctx=context,
        makeCurrent=events.makeCurrent,
        doneCurrent=events.doneCurrent,
    )
    widget._free_render_context = partial(video_render_widget.VideoRenderWidget._free_render_context, widget)
    widget.release_render_context = partial(video_render_widget.VideoRenderWidget.release_render_context, widget)
    monkeypatch.setattr(video_render_widget, "_widgets", [widget])

    video_render_widget.release_all()
    video_render_widget.release_all()

    assert events.mock_calls == [call.makeCurrent(), call.free(), call.doneCurrent(), call.terminate()]
    assert widget.player is None
    assert widget._render_ctx is None


def test_dock_release_detaches_the_player_from_the_render_widget():
    """Do not terminate an observation's player again at application shutdown."""
    video = SimpleNamespace(player=object(), release_render_context=Mock())
    dock = SimpleNamespace(videoframe=video)

    player_dock_widget.DW_player.release_video_output(dock)

    video.release_render_context.assert_called_once_with()
    assert video.player is None


def test_wait_for_video_output_returns_real_bool():
    """DW_player.wait_for_video_output propagates bool readiness from VideoRenderWidget and returns True otherwise."""
    dock_ready = SimpleNamespace(videoframe=SimpleNamespace(wait_until_ready=Mock(return_value=True)))
    dock_not_ready = SimpleNamespace(videoframe=SimpleNamespace(wait_until_ready=Mock(return_value=False)))
    dock_wid = SimpleNamespace(videoframe=SimpleNamespace())

    assert player_dock_widget.DW_player.wait_for_video_output(dock_ready) is True
    assert player_dock_widget.DW_player.wait_for_video_output(dock_not_ready) is False
    assert player_dock_widget.DW_player.wait_for_video_output(dock_wid) is True


def test_screenshot_waits_for_render_work_instead_of_blocking_the_gui(fake_mpv):
    """Screenshots must process the render work needed by asynchronous mpv commands."""
    future = object()
    video = SimpleNamespace(process_render_work_until_done=Mock(return_value="screenshot"))
    player = SimpleNamespace(_video_widget=video, command_async=Mock(return_value=future))

    result = video_render_widget.EmbeddedMPV.command(player, "screenshot-to-file", "frame.png")

    assert result == "screenshot"
    player.command_async.assert_called_once_with("screenshot-to-file", "frame.png", decoder=fake_mpv.strict_decoder)
    video.process_render_work_until_done.assert_called_once_with(future)


def test_embedded_mpv_hwdec_copy_back_and_no_preserved(fake_mpv):
    """EmbeddedMPV maps auto/auto-safe to copy-back while preserving 'no' verbatim."""
    video = SimpleNamespace(set_player=Mock())
    player = video_render_widget.EmbeddedMPV(video, loglevel="debug")

    assert isinstance(player, video_render_widget.EmbeddedMPV)
    assert isinstance(player, fake_mpv.MPV)
    assert player.init_kwargs == {"vo": "libmpv", "video_timing_offset": 0, "loglevel": "debug"}
    video.set_player.assert_called_once_with(player)

    player.hwdec = "auto"
    assert player._props["hwdec"] == "auto-copy"
    assert player.hwdec == "auto"

    player.hwdec = "auto-safe"
    assert player._props["hwdec"] == "auto-copy-safe"
    assert player.hwdec == "auto-safe"

    player._props["hwdec"] = ["auto-copy"]
    assert player.hwdec == "auto"

    player.hwdec = "no"
    assert player._props["hwdec"] == "no"
    assert player.hwdec == "no"


def test_get_proc_address_delegates_to_current_qopengl_context(monkeypatch):
    """_get_proc_address resolves OpenGL symbols via QOpenGLContext.currentContext().getProcAddress(bytes)."""
    fake_ctx = SimpleNamespace(getProcAddress=Mock(return_value=0x1234ABCD))
    monkeypatch.setattr(video_render_widget.QOpenGLContext, "currentContext", staticmethod(lambda: fake_ctx))

    assert video_render_widget._get_proc_address(None, b"glGetString") == 0x1234ABCD
    fake_ctx.getProcAddress.assert_called_once_with(b"glGetString")

    assert video_render_widget._get_proc_address(None, b"") == 0

    monkeypatch.setattr(video_render_widget.QOpenGLContext, "currentContext", staticmethod(lambda: None))
    assert video_render_widget._get_proc_address(None, b"glGetString") == 0


@pytest.mark.parametrize(
    ("plat", "qpa", "display_ptr", "expected_key"),
    [
        ("linux", "wayland", 0x1111, "wl_display"),
        ("linux", "wayland-egl", 0x2222, "wl_display"),
        ("linux", "xcb", 0x3333, "x11_display"),
        ("linux", "x11", 0x4444, "x11_display"),
        ("linux", "offscreen", 0x5555, None),
        ("linux", "wayland", 0, None),
        ("win32", "windows", 0x6666, None),
        ("darwin", "cocoa", 0x7777, None),
    ],
)
def test_native_display_render_params(monkeypatch, plat, qpa, display_ptr, expected_key):
    """_native_display_render_params returns wl_display/x11_display only on Linux Wayland/X11."""
    monkeypatch.setattr(sys, "platform", plat)
    fake_iface = SimpleNamespace(display=lambda: display_ptr)
    fake_app = SimpleNamespace(platformName=lambda: qpa, nativeInterface=lambda: fake_iface)
    monkeypatch.setattr(video_render_widget.QGuiApplication, "instance", staticmethod(lambda: fake_app))

    params = video_render_widget._native_display_render_params()

    if expected_key is None:
        assert params == {}
    else:
        assert list(params.keys()) == [expected_key]
        assert isinstance(params[expected_key], ctypes.c_void_p)
        assert params[expected_key].value == display_ptr


def test_create_render_context_passes_proc_address_and_display_params(monkeypatch, fake_mpv):
    """_create_render_context forwards cross-platform proc address callback and Linux display handle."""
    display_handle = ctypes.c_void_p(0xCAFEBABE)
    monkeypatch.setattr(video_render_widget, "_native_display_render_params", lambda: {"wl_display": display_handle})
    render_ctx = SimpleNamespace(update_cb=None)
    fake_mpv.MpvRenderContext.return_value = render_ctx

    widget = SimpleNamespace(
        player=object(),
        _render_ctx=None,
        _proc_address_cb=None,
        _mpv_update_signal=SimpleNamespace(emit=Mock()),
        _restore_video_track=Mock(),
    )

    video_render_widget.VideoRenderWidget._create_render_context(widget)

    fake_mpv.MpvRenderContext.assert_called_once_with(
        widget.player,
        "opengl",
        opengl_init_params={"get_proc_address": ("proc_cb", video_render_widget._get_proc_address)},
        wl_display=display_handle,
    )
    assert widget._render_ctx is render_ctx
    assert render_ctx.update_cb is widget._mpv_update_signal.emit
    widget._restore_video_track.assert_called_once_with()


@pytest.mark.parametrize(
    ("plat", "env_val", "ipc_mode", "expected"),
    [
        ("darwin", None, False, "opengl"),
        ("darwin", "opengl", False, "opengl"),
        ("darwin", "wid", False, "opengl"),
        ("darwin", None, True, "ipc"),
        ("darwin", "opengl", True, "ipc"),
        ("linux", None, False, "wid"),
        ("linux", "opengl", False, "opengl"),
        ("linux", "wid", False, "wid"),
        ("linux", "opengl", True, "ipc"),
        ("win32", None, False, "wid"),
        ("win32", "opengl", False, "opengl"),
        ("win32", "wid", False, "wid"),
        ("win32", "opengl", True, "ipc"),
    ],
)
def test_resolve_video_backend_and_uses_opengl_renderer(monkeypatch, caplog, plat, env_val, ipc_mode, expected):
    """resolve_video_backend enforces macOS opengl-only policy and opt-in opengl on Linux/Windows."""
    if env_val is None:
        monkeypatch.delenv("BORIS_VIDEO_BACKEND", raising=False)
    else:
        monkeypatch.setenv("BORIS_VIDEO_BACKEND", env_val)

    with caplog.at_level(logging.WARNING, logger="boris.media_backend"):
        backend = media_backend.resolve_video_backend(platform=plat, ipc_mode=ipc_mode)
        uses_gl = media_backend.uses_opengl_renderer(platform=plat, ipc_mode=ipc_mode)

    assert backend == expected
    assert uses_gl is (expected == "opengl")
    if plat == "darwin" and env_val == "wid" and not ipc_mode:
        assert any("unsupported on macOS" in record.message for record in caplog.records)


def test_core_main_initializes_opengl_defaults_when_opengl_backend_active(monkeypatch):
    """core.main() calls video_render_widget.set_opengl_defaults() on Linux when BORIS_VIDEO_BACKEND=opengl."""
    from boris import core

    class _StopAfterDefaults(RuntimeError):
        pass

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("BORIS_VIDEO_BACKEND", "opengl")

    opts = SimpleNamespace(ipc=False, nosplashscreen=True, project=None, observation=None, quit=True, no_first_launch_dialog=True)
    monkeypatch.setattr(core, "bootstrap", lambda _argv: (opts, []))
    monkeypatch.setattr(core.util, "mpv_ipc_mode_required", lambda _argv: False)
    monkeypatch.setattr(media_backend, "probe_mpv", Mock(return_value=object()))
    set_defaults_mock = Mock()
    monkeypatch.setattr(video_render_widget, "set_opengl_defaults", set_defaults_mock)
    monkeypatch.setattr(core, "QApplication", Mock(side_effect=_StopAfterDefaults()))

    with pytest.raises(_StopAfterDefaults):
        core.main([])

    set_defaults_mock.assert_called_once_with()


def test_dw_player_uses_opengl_widget_when_backend_is_opengl(monkeypatch, fake_mpv):
    """DW_player constructs VideoRenderWidget(id_=id_) and EmbeddedMPV when resolve_video_backend returns 'opengl'."""
    from PySide6.QtWidgets import QApplication, QWidget

    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    parent.MPV_IPC_MODE = False
    monkeypatch.setattr(media_backend, "resolve_video_backend", lambda **_kw: "opengl")

    dock = player_dock_widget.DW_player(3, parent)
    try:
        assert isinstance(dock.videoframe, video_render_widget.VideoRenderWidget)
        assert dock.videoframe.id_ == 3
        assert isinstance(dock.player, video_render_widget.EmbeddedMPV)
        assert dock.player.screenshot_format == "png"
    finally:
        dock.release_video_output()
        dock.deleteLater()
        parent.deleteLater()
        app.processEvents()
