"""Verify zero import-time side effects, native QtMultimedia backend metadata, and explicit bootstrap."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from boris import core, media_backend
from boris import utilities as util

PROJECT_ROOT = Path(__file__).resolve().parents[1]

IMPORT_HYGIENE_PROBE = r"""
import ctypes.util
import os
import subprocess
import sys
import urllib.request

sys.argv = ["prog", "--unknown-flag-from-pytest", "--not-a-boris-option"]

original_excepthook = sys.excepthook
original_path = os.environ.get("PATH")
original_sys_path = list(sys.path)


def fail_call(label):
    def _fail(*args, **kwargs):
        raise AssertionError(f"Unexpected {label} call during import: {args!r} {kwargs!r}")

    return _fail


ctypes.util.find_library = lambda _name: None
subprocess.run = fail_call("subprocess.run")
subprocess.Popen = fail_call("subprocess.Popen")
urllib.request.urlretrieve = fail_call("urllib.request.urlretrieve")
urllib.request.urlopen = fail_call("urllib.request.urlopen")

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


def test_fresh_subprocess_imports_have_zero_side_effects():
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


def test_ensure_misc_on_path_idempotent(monkeypatch):
    misc_str = str(Path(media_backend.__file__).parent / "misc")
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}/bin")

    media_backend.ensure_misc_on_path()
    path_after_first = os.environ["PATH"]
    assert path_after_first.split(os.pathsep)[0] == misc_str

    media_backend.ensure_misc_on_path()
    assert os.environ["PATH"] == path_after_first
    assert os.environ["PATH"].split(os.pathsep).count(misc_str) == 1


def test_media_backend_reports_native_qt_without_subprocesses(monkeypatch):
    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "run", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no subprocess")))
        assert media_backend.resolve_video_backend() == "qt"
        info = media_backend.backend_info()
        assert info["backend"] == "qt"
        assert "QtMultimedia" in info["name"]
        assert info["qt_version"]
        assert info["pyside6_version"]

        name, driver, versions = util.mpv_lib_version([])
        assert "QtMultimedia" in name
        assert driver
        assert "PySide6" in versions

    sys_info = util.get_systeminfo([])
    assert "Media backend: QtMultimedia" in sys_info


def test_core_bootstrap_version_and_mainwindow_default(capsys):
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

    options, args = core.bootstrap(["--no-first-launch-dialog", "--ipc", "extra.boris"])

    assert options.no_first_launch_dialog is True
    assert options.ipc is True
    assert args == ["extra.boris"]
    assert sys.excepthook is core.excepthook
    assert os.environ["PATH"].split(os.pathsep)[0] == str(Path(media_backend.__file__).parent / "misc")
    assert str(Path(core.__file__).resolve().parent) in sys.path
