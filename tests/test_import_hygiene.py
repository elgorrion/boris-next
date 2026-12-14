"""Verify zero import-time side effects, lazy libmpv isolation, and explicit bootstrap."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from boris import core, media_backend
from boris import utilities as util

PROJECT_ROOT = Path(__file__).resolve().parents[1]

IMPORT_HYGIENE_PROBE = r"""
import builtins
import ctypes
import ctypes.util
import os
import subprocess
import sys
import urllib.request

sys.argv = ["prog", "--unknown-flag-from-pytest", "--not-a-boris-option"]

original_excepthook = sys.excepthook
original_import = builtins.__import__
original_path = os.environ.get("PATH")
original_sys_path = list(sys.path)


def fail_call(label):
    def _fail(*args, **kwargs):
        raise AssertionError(f"Unexpected {label} call during import: {args!r} {kwargs!r}")

    return _fail


def blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name == "mpv2" or name.endswith(".mpv2") or "mpv2" in (fromlist or ()):
        raise OSError("No libmpv")
    return original_import(name, globals, locals, fromlist, level)


ctypes.util.find_library = lambda _name: None
subprocess.run = fail_call("subprocess.run")
subprocess.Popen = fail_call("subprocess.Popen")
urllib.request.urlretrieve = fail_call("urllib.request.urlretrieve")
urllib.request.urlopen = fail_call("urllib.request.urlopen")
builtins.__import__ = blocked_import

import boris.media_backend
import boris.utilities
import boris.player_dock_widget
import boris.core

assert "boris.mpv2" not in sys.modules
assert "boris.ipc_mpv" not in sys.modules
assert "boris.video_render_widget" not in sys.modules
assert sys.excepthook is original_excepthook
assert os.environ.get("PATH") == original_path
assert sys.path == original_sys_path
assert boris.core.MainWindow.no_first_launch_dialog is False
"""

AGG_IMPORT_PROBE = r"""
import importlib.util
import os
import sys

has_mpl = importlib.util.find_spec("matplotlib") is not None
if has_mpl:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt  # noqa: F401

orig_path = os.environ.get("PATH")
orig_sys_path = list(sys.path)

import boris.core  # noqa: F401
import boris.plot_events  # noqa: F401
import boris.timeline_widget  # noqa: F401

if has_mpl:
    assert matplotlib.get_backend().lower() == "agg", f"Unexpected backend: {matplotlib.get_backend()}"
assert os.environ.get("PATH") == orig_path
assert sys.path == orig_sys_path
"""


@pytest.fixture(autouse=True)
def clean_media_backend_cache():
    media_backend.reset_cache()
    yield
    media_backend.reset_cache()


def test_fresh_subprocess_imports_have_zero_side_effects_without_libmpv():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [sys.executable, "-c", IMPORT_HYGIENE_PROBE],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_fresh_subprocess_import_preserves_agg_backend_and_process_paths():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    result = subprocess.run(
        [sys.executable, "-c", AGG_IMPORT_PROBE],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_ensure_misc_on_path_idempotent_and_called_before_probe_mpv(monkeypatch):
    misc_str = str(Path(media_backend.__file__).parent / "misc")
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}/bin")

    seen_paths: list[str] = []

    def fake_import_mpv2():
        seen_paths.append(os.environ.get("PATH", ""))
        raise OSError("No libmpv")

    monkeypatch.setattr(media_backend, "_import_mpv2", fake_import_mpv2)

    assert media_backend.probe_mpv(allow_interactive_recovery=False) is None
    assert len(seen_paths) == 1
    assert seen_paths[0].split(os.pathsep)[0] == misc_str

    path_after_first = os.environ["PATH"]
    media_backend.ensure_misc_on_path()
    assert os.environ["PATH"] == path_after_first
    assert os.environ["PATH"].split(os.pathsep).count(misc_str) == 1


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], False),
        (["--debug"], False),
        (["-i"], True),
        (["--ipc"], True),
        (["--debug", "--ipc"], True),
    ],
)
def test_is_ipc_requested_with_explicit_argv(monkeypatch, argv, expected):
    monkeypatch.setattr(sys, "argv", ["boris", "-i"])
    assert media_backend.is_ipc_requested(argv) is expected


@pytest.mark.parametrize("platform", ["linux", "win32", "darwin"])
def test_mpv_ipc_mode_required_respects_flag_without_probing(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    probe = Mock(side_effect=AssertionError("probe_mpv must not be called when IPC flag is set"))
    monkeypatch.setattr(media_backend, "probe_mpv", probe)

    assert media_backend.mpv_ipc_mode_required(["-i"]) is True
    assert media_backend.mpv_ipc_mode_required(["--ipc"]) is True
    probe.assert_not_called()


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_mpv_ipc_mode_required_false_on_linux_windows_without_flag(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    probe = Mock(side_effect=AssertionError("probe_mpv must not be called on linux/win32"))
    monkeypatch.setattr(media_backend, "probe_mpv", probe)

    assert media_backend.mpv_ipc_mode_required([]) is False
    probe.assert_not_called()


def test_macos_falls_back_to_ipc_when_libmpv_missing(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    import_mock = Mock(side_effect=OSError("No libmpv"))
    monkeypatch.setattr(media_backend, "_import_mpv2", import_mock)

    assert media_backend.mpv_ipc_mode_required([]) is True
    assert media_backend.mpv_ipc_mode_required([]) is True
    assert import_mock.call_count == 1
    assert media_backend.probe_mpv(allow_interactive_recovery=True) is None


def test_macos_uses_embedded_mode_when_libmpv_present(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    fake_mpv = SimpleNamespace(__version__="1.0.7")
    monkeypatch.setattr(media_backend, "_import_mpv2", Mock(return_value=fake_mpv))

    assert media_backend.mpv_ipc_mode_required([]) is False
    assert media_backend.load_mpv(allow_interactive_recovery=False) is fake_mpv


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_probe_mpv_non_interactive_returns_none_without_dialogs(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(media_backend, "_import_mpv2", Mock(side_effect=OSError("No libmpv")))
    run_mock = Mock(side_effect=AssertionError("subprocess.run must not be called"))
    monkeypatch.setattr(media_backend.subprocess, "run", run_mock)

    assert media_backend.probe_mpv(allow_interactive_recovery=False) is None
    with pytest.raises(RuntimeError, match="MPV library not found"):
        media_backend.load_mpv(allow_interactive_recovery=False)
    assert util.mpv_lib_version([]) == ("Not found", "", "")
    assert util.python_mpv_script_version([]) == "Not found"
    assert "MPV library version: Not found" in util.get_systeminfo([])


def test_probe_mpv_interactive_linux_shows_dialog_and_exits(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(media_backend, "_import_mpv2", Mock(side_effect=OSError("No libmpv")))
    monkeypatch.setattr(media_backend.shutil, "which", lambda name: "/usr/bin/kdialog" if name == "kdialog" else None)
    run_mock = Mock()
    monkeypatch.setattr(media_backend.subprocess, "run", run_mock)

    with pytest.raises(SystemExit) as exc_info:
        media_backend.probe_mpv(allow_interactive_recovery=True)

    assert exc_info.value.code == 5
    run_mock.assert_called_once()
    assert run_mock.call_args.args[0][0] == "kdialog"


def test_probe_mpv_interactive_windows_downloads_and_reloads(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    fake_mpv = SimpleNamespace(__version__="1.0.7")
    import_mock = Mock(side_effect=[OSError("No libmpv"), fake_mpv])
    monkeypatch.setattr(media_backend, "_import_mpv2", import_mock)
    monkeypatch.setattr(media_backend, "__file__", str(tmp_path / "media_backend.py"))

    user32 = SimpleNamespace(MessageBoxTimeoutW=Mock(), MessageBoxW=Mock())
    monkeypatch.setattr("ctypes.windll", SimpleNamespace(user32=user32), raising=False)
    download_mock = Mock()
    monkeypatch.setattr(media_backend.urllib.request, "urlretrieve", download_mock)

    loaded = media_backend.probe_mpv(allow_interactive_recovery=True)

    assert loaded is fake_mpv
    user32.MessageBoxTimeoutW.assert_called_once()
    download_mock.assert_called_once_with(media_backend._MPV_DLL_URL, tmp_path / "misc" / "libmpv-2.dll")
    assert import_mock.call_count == 2


def test_core_bootstrap_version_and_mainwindow_default(monkeypatch, capsys):
    original_excepthook = sys.excepthook
    original_path = os.environ.get("PATH")
    original_sys_path = list(sys.path)
    assert core.MainWindow.no_first_launch_dialog is False

    with pytest.raises(SystemExit) as exc_info:
        core.bootstrap(["--version"])

    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert f"version {core.__version__} release date: {core.__version_date__}" in captured.out
    assert sys.excepthook is original_excepthook
    assert os.environ.get("PATH") == original_path
    assert sys.path == original_sys_path


def test_core_bootstrap_parses_explicit_argv_and_installs_excepthook(monkeypatch):
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(sys, "argv", ["pytest", "--unrelated-flag"])
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}/bin")
    monkeypatch.setattr(media_backend, "_import_mpv2", Mock(side_effect=OSError("No libmpv")))

    options, args = core.bootstrap(["--no-first-launch-dialog", "--ipc", "extra.boris"])

    assert options.no_first_launch_dialog is True
    assert options.ipc is True
    assert args == ["extra.boris"]
    assert sys.excepthook is core.excepthook
    assert os.environ["PATH"].split(os.pathsep)[0] == str(Path(media_backend.__file__).parent / "misc")
    assert str(Path(core.__file__).resolve().parent) in sys.path
