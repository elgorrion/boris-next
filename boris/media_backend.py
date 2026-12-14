"""
BORIS — Lazy libmpv backend probing, recovery, and IPC mode selection.
Copyright 2012-2026 Olivier Friard (GPL-3.0-or-later)
"""

from __future__ import annotations

import importlib
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_MPV_DLL_URL = "https://github.com/boris-behav-obs/boris-behav-obs.github.io/releases/download/files/libmpv-2.dll"
_LINUX_MISSING_MPV_TEXT = (
    "The MPV library was not found!\nInstall it\n\n"
    "With Debian/Ubuntu/Mint:\nsudo apt install libmpv2\n\n"
    "With Fedora:\nsudo dnf install mpv-libs\n\n"
    "With OpenSUSE:\nsudo zypper install mpv\n\n"
    "Arch Linux / Manjaro:\nsudo pacman -S mpv\n\n"
)

_UNSET = object()
_cached_mpv: Any = _UNSET


def reset_cache() -> None:
    """Clear the cached libmpv probe result."""
    global _cached_mpv
    _cached_mpv = _UNSET


def is_ipc_requested(argv: Sequence[str] | None = None) -> bool:
    """Return True if the user requested MPV IPC mode via -i/--ipc."""
    args = sys.argv[1:] if argv is None else argv
    return ("-i" in args) or ("--ipc" in args)


def ensure_misc_on_path() -> Path:
    """Prepend boris/misc to PATH idempotently for bundled libmpv and ffmpeg discovery."""
    misc_dir = Path(__file__).parent / "misc"
    misc_str = str(misc_dir)
    current = os.environ.get("PATH", "")
    if misc_str not in current.split(os.pathsep):
        os.environ["PATH"] = f"{misc_str}{os.pathsep}{current}" if current else misc_str
    return misc_dir


def _import_mpv2() -> Any:
    ensure_misc_on_path()
    return importlib.import_module(".mpv2", __package__)


def __getattr__(name: str) -> Any:
    if name == "urllib":
        import urllib.request

        globals()["urllib"] = urllib
        return urllib
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _recover_windows_mpv() -> Any:
    import ctypes

    urllib_mod = globals().get("urllib") or __getattr__("urllib")
    logger.info("The MPV library was not found!\nIt will be downloaded from the BORIS GitHub repository")
    msg_box_timeout = ctypes.windll.user32.MessageBoxTimeoutW
    msg_box_timeout.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint]
    msg_box_timeout(None, "The MPV library was not found.\nIt will be downloaded from the BORIS GitHub repository.", "MPV library", 0, 0, 10000)
    external_files_dir = ensure_misc_on_path()
    external_files_dir.mkdir(parents=True, exist_ok=True)
    local_filename = external_files_dir / "libmpv-2.dll"
    logger.info("Downloading libmpv-2.dll into %s...", external_files_dir)
    try:
        urllib_mod.request.urlretrieve(_MPV_DLL_URL, local_filename)
        logger.info("File downloaded as %s", local_filename)
    except Exception:  # noqa: BLE001
        logger.critical("The MPV library can not be downloaded! Check your connection.")
        ctypes.windll.user32.MessageBoxW(0, "The MPV library can not be downloaded!\nCheck your connection.", "BORIS", 0)
        sys.exit(5)
    sys.modules.pop(f"{__package__}.mpv2", None)
    try:
        return _import_mpv2()
    except Exception:  # noqa: BLE001
        logger.critical("MPV library not found after downloading")
        sys.exit(5)


def _notify_linux_missing_mpv() -> None:
    for binary, cmd in (
        ("zenity", ["zenity", "--error", f"--text={_LINUX_MISSING_MPV_TEXT}"]),
        ("kdialog", ["kdialog", "--msgbox", _LINUX_MISSING_MPV_TEXT]),
        ("gxmessage", ["gxmessage", _LINUX_MISSING_MPV_TEXT]),
        ("xmessage", ["xmessage", _LINUX_MISSING_MPV_TEXT]),
    ):
        if shutil.which(binary) is not None:
            subprocess.run(cmd, check=False)
            break
    sys.exit(5)


def probe_mpv(allow_interactive_recovery: bool = False) -> Any:
    """Lazily import boris.mpv2 and cache the result without import-time side effects."""
    global _cached_mpv
    if _cached_mpv is not _UNSET and (_cached_mpv is not None or not allow_interactive_recovery):
        return _cached_mpv

    ensure_misc_on_path()
    try:
        _cached_mpv = _import_mpv2()
        return _cached_mpv
    except Exception:  # noqa: BLE001
        _cached_mpv = None

    if sys.platform.startswith("darwin"):
        logger.warning("MPV library not found. BORIS will use the mpv IPC mode")
        return None

    logger.warning("MPV library not found")
    if not allow_interactive_recovery:
        return None

    if sys.platform.startswith("win"):
        _cached_mpv = _recover_windows_mpv()
        return _cached_mpv
    if sys.platform.startswith("linux"):
        _notify_linux_missing_mpv()
    sys.exit(5)


def load_mpv(allow_interactive_recovery: bool = True) -> Any:
    """Return the loaded boris.mpv2 module or raise RuntimeError if unavailable."""
    mpv_mod = probe_mpv(allow_interactive_recovery=allow_interactive_recovery)
    if mpv_mod is None:
        raise RuntimeError("MPV library not found")
    return mpv_mod


def mpv_ipc_mode_required(argv: Sequence[str] | None = None) -> bool:
    """Return True if MPV IPC mode is requested (-i/--ipc) or required on macOS without libmpv."""
    if is_ipc_requested(argv):
        return True
    return sys.platform.startswith("darwin") and probe_mpv(allow_interactive_recovery=False) is None


def resolve_video_backend(platform: str | None = None, *, ipc_mode: bool = False) -> str:
    """Return the active video backend: 'ipc', 'opengl', or 'wid'.

    macOS never supports the legacy '--wid' backend and always uses 'opengl' when not in IPC mode.
    Linux and Windows default to 'wid' unless BORIS_VIDEO_BACKEND=opengl is set explicitly.
    """
    if ipc_mode:
        return "ipc"

    plat = (sys.platform if platform is None else platform).lower()
    override = os.environ.get("BORIS_VIDEO_BACKEND", "").strip().lower()
    if override == "opengl":
        return "opengl"
    if override == "wid":
        if plat.startswith("darwin"):
            logger.warning("BORIS_VIDEO_BACKEND=wid is unsupported on macOS; using opengl backend")
            return "opengl"
        return "wid"
    if override:
        logger.warning("Ignoring unsupported BORIS_VIDEO_BACKEND=%r; using platform default", override)

    if plat.startswith("darwin"):
        return "opengl"
    return "wid"


def uses_opengl_renderer(platform: str | None = None, *, ipc_mode: bool = False) -> bool:
    """Return True when the active video backend uses the Qt OpenGL libmpv renderer."""
    return resolve_video_backend(platform=platform, ipc_mode=ipc_mode) == "opengl"
