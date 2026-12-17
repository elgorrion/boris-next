# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""BORIS-next — Native PySide6 QtMultimedia backend helpers and runtime metadata."""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path
from typing import Any

MIN_VIDEO_ZOOM = math.log2(0.1)
MAX_VIDEO_ZOOM = math.log2(12.0)
MAX_VIDEO_PAN = 4.0


def clamp_video_zoom(value: float) -> float:
    return max(MIN_VIDEO_ZOOM, min(MAX_VIDEO_ZOOM, float(value)))


def clamp_video_pan(value: float) -> float:
    return max(-MAX_VIDEO_PAN, min(MAX_VIDEO_PAN, float(value)))


def configure_qt_multimedia_env() -> None:
    """Disable Windows D3D11va hwdec by default so QVideoSink.toImage() avoids GPU->CPU readback stalls."""
    if sys.platform.startswith("win"):
        # On Windows, setting an env var to "" unsets it; "," yields an empty HW decoder list without warnings.
        os.environ.setdefault("QT_FFMPEG_DECODING_HW_DEVICE_TYPES", ",")


def ensure_misc_on_path() -> Path:
    """Prepend boris/misc to PATH idempotently for bundled ffmpeg discovery."""
    misc_dir = Path(__file__).parent / "misc"
    misc_str = str(misc_dir)
    current = os.environ.get("PATH", "")
    if misc_str not in current.split(os.pathsep):
        os.environ["PATH"] = f"{misc_str}{os.pathsep}{current}" if current else misc_str
    return misc_dir


def resolve_video_backend(*_args: Any, **_kwargs: Any) -> str:
    """Return the active video backend identifier ('qt' — native PySide6 QtMultimedia)."""
    return "qt"


def backend_info() -> dict[str, str]:
    """Return QtMultimedia / PySide6 / bundled FFmpeg backend metadata without spawning subprocesses."""
    import PySide6
    from PySide6.QtCore import qVersion

    media_backend = os.environ.get("QT_MEDIA_BACKEND", "ffmpeg").strip() or "ffmpeg"
    return {
        "backend": "qt",
        "name": "QtMultimedia (PySide6 bundled FFmpeg)",
        "qt_version": str(qVersion()),
        "pyside6_version": str(PySide6.__version__),
        "qt_media_backend": media_backend,
    }
