# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""BORIS-next — Native PySide6 QtMultimedia (bundled FFmpeg) video canvas and player adapter."""

from __future__ import annotations

import contextlib
import itertools
import logging
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, QPointF, QRectF, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPolygonF
from PySide6.QtMultimedia import QAudioOutput, QMediaMetaData, QMediaPlayer, QVideoFrame, QVideoSink
from PySide6.QtWidgets import QWidget

from . import config as cfg
from . import media_backend

logger = logging.getLogger(__name__)

WHEEL_STEP = 120
GEOMETRIC_POINT_RADIUS = 6.0
DEFAULT_FPS = 25.0
RING_BUFFER_SIZE = 24
FAST_PLAYBACK_SPEED = 1.25
FAST_FRAME_INTERVAL_S = 1.0 / 30.0


def compute_video_viewport(
    widget_w: float,
    widget_h: float,
    dpr: float,
    video_w: float,
    video_h: float,
    osd_dimensions: dict | None = None,
    *,
    video_zoom: float = 0.0,
    video_pan_x: float = 0.0,
    video_pan_y: float = 0.0,
) -> QRectF:
    """Return the rendered video rectangle in logical widget coordinates."""
    scale_dpr = float(dpr) if dpr and dpr > 0 else 1.0
    if isinstance(osd_dimensions, dict):
        w, h = float(osd_dimensions.get("w") or 0), float(osd_dimensions.get("h") or 0)
        if w > 0 and h > 0:
            ml, mr = float(osd_dimensions.get("ml") or 0), float(osd_dimensions.get("mr") or 0)
            mt, mb = float(osd_dimensions.get("mt") or 0), float(osd_dimensions.get("mb") or 0)
            vw, vh = w - ml - mr, h - mt - mb
            if vw > 0 and vh > 0:
                return QRectF(ml / scale_dpr, mt / scale_dpr, vw / scale_dpr, vh / scale_dpr)

    if widget_w <= 0 or widget_h <= 0 or video_w <= 0 or video_h <= 0:
        return QRectF()

    video_aspect = float(video_w) / float(video_h)
    widget_aspect = float(widget_w) / float(widget_h)
    if widget_aspect >= video_aspect:
        fit_h = float(widget_h)
        fit_w = fit_h * video_aspect
    else:
        fit_w = float(widget_w)
        fit_h = fit_w / video_aspect

    zoom_scale = 2.0 ** float(video_zoom or 0.0)
    scaled_w, scaled_h = fit_w * zoom_scale, fit_h * zoom_scale
    x = (float(widget_w) - scaled_w) / 2.0 + float(video_pan_x or 0.0) * scaled_w
    y = (float(widget_h) - scaled_h) / 2.0 + float(video_pan_y or 0.0) * scaled_h
    return QRectF(x, y, scaled_w, scaled_h)


def widget_to_video_px(
    x_logical: float, y_logical: float, viewport: QRectF, video_w: float, video_h: float
) -> tuple[float, float] | None:
    """Map logical widget coordinates into native video pixel coordinates, or None if outside."""
    vw, vh = viewport.width(), viewport.height()
    if vw <= 0 or vh <= 0 or video_w <= 0 or video_h <= 0:
        return None
    u = (float(x_logical) - viewport.x()) / vw
    v = (float(y_logical) - viewport.y()) / vh
    if not (0.0 <= u <= 1.0 and 0.0 <= v <= 1.0):
        return None
    vx, vy = u * float(video_w), v * float(video_h)
    return (vx, vy) if (0.0 <= vx <= video_w and 0.0 <= vy <= video_h) else None


def video_to_widget_px(vx: float, vy: float, viewport: QRectF, video_w: float, video_h: float) -> QPointF:
    """Map native video pixel coordinates to logical widget coordinates."""
    if video_w <= 0 or video_h <= 0:
        return QPointF(viewport.x(), viewport.y())
    return QPointF(
        viewport.x() + (float(vx) / float(video_w)) * viewport.width(),
        viewport.y() + (float(vy) / float(video_h)) * viewport.height(),
    )


def _draw_crosshair_point(painter: QPainter, pt: QPointF, radius: float = GEOMETRIC_POINT_RADIUS) -> None:
    painter.drawEllipse(pt, radius, radius)
    painter.drawLine(QPointF(pt.x() - radius, pt.y()), QPointF(pt.x() + radius, pt.y()))
    painter.drawLine(QPointF(pt.x(), pt.y() - radius), QPointF(pt.x(), pt.y() + radius))


def paint_geometric_vectors(
    painter: QPainter,
    viewport: QRectF,
    video_w: float,
    video_h: float,
    elements: list[dict],
    *,
    preview_points: list[tuple[float, float]] = (),
    active_color: str = cfg.ACTIVE_MEASUREMENTS_COLOR,
    passive_color: str = cfg.PASSIVE_MEASUREMENTS_COLOR,
    active_frame: int | None = None,
    preview_type: str = "",
) -> None:
    """Paint geometric measurement annotations and in-progress preview vertices via QPainter."""
    if viewport.width() <= 0 or viewport.height() <= 0 or video_w <= 0 or video_h <= 0:
        return

    def to_pt(coord) -> QPointF:
        return video_to_widget_px(coord[0], coord[1], viewport, video_w, video_h)

    painter.save()
    try:
        for element in elements:
            coords = element.get("coordinates") or ()
            if not coords:
                continue
            if active_frame is not None and "frame" in element:
                color = element.get("color", active_color) if element["frame"] == active_frame else passive_color
            else:
                color = element.get("color", active_color)
            painter.setPen(QPen(QColor(color), 1.5))
            pts = [to_pt(c) for c in coords]
            obj_type = element.get("object_type")
            if obj_type == cfg.POINT_OBJECT:
                _draw_crosshair_point(painter, pts[0])
            elif obj_type in (cfg.SEGMENT_OBJECT, cfg.POLYLINE_OBJECT):
                for a, b in itertools.pairwise(pts):
                    painter.drawLine(a, b)
                for p in pts:
                    _draw_crosshair_point(painter, p)
            elif obj_type == cfg.POLYGON_OBJECT:
                if len(pts) >= 2:
                    painter.drawPolygon(QPolygonF(pts))
                for p in pts:
                    _draw_crosshair_point(painter, p)
            elif obj_type in (cfg.ANGLE_OBJECT, cfg.ORIENTED_ANGLE_OBJECT) and len(pts) >= 3:
                painter.drawLine(pts[0], pts[1])
                painter.drawLine(pts[0], pts[2])
                for p in pts[:3]:
                    _draw_crosshair_point(painter, p)

        if preview_points:
            painter.setPen(QPen(QColor(active_color), 1.5))
            pts = [to_pt(c) for c in preview_points]
            if preview_type in (cfg.ANGLE_OBJECT, cfg.ORIENTED_ANGLE_OBJECT):
                for p in pts[1:]:
                    painter.drawLine(pts[0], p)
            else:
                for a, b in itertools.pairwise(pts):
                    painter.drawLine(a, b)
            for p in pts:
                _draw_crosshair_point(painter, p)
    finally:
        painter.restore()


def _qimage_to_pil(image: QImage):
    """Convert a QImage into a standalone RGBA PIL.Image without temporary files."""
    from PIL import Image

    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    raw = bytes(rgba.constBits())
    return Image.frombuffer("RGBA", (rgba.width(), rgba.height()), raw, "raw", "RGBA", rgba.bytesPerLine(), 1).copy()


def _pil_to_qimage(image) -> QImage:
    rgba = image.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    return QImage(data, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888).copy()


class _CanvasImageOverlay:
    """Image overlay rendered directly inside QtVideoCanvas.paintEvent."""

    def __init__(self, canvas: QtVideoCanvas | None, overlay_id: int) -> None:
        self._canvas, self._id = canvas, overlay_id

    def update(self, img=None, pos: tuple[int, int] = (0, 0)) -> None:
        if self._canvas is None or img is None:
            return
        qimg = img if isinstance(img, QImage) else _pil_to_qimage(img)
        self._canvas._image_overlays[self._id] = (qimg, (int(pos[0]), int(pos[1])))
        self._canvas.update()

    def remove(self) -> None:
        if self._canvas is not None and self._canvas._image_overlays.pop(self._id, None) is not None:
            self._canvas.update()


class QtVideoCanvas(QWidget):
    """Native Qt6 video widget drawing cached QVideoFrame QImages with transforms and vector overlays."""

    _forwards_mouse_to_mpv = True
    left_clicked_signal = Signal(int)
    geometric_click_signal = Signal(int, object)
    mouse_pressed_signal = Signal(int, object)
    resize_signal = Signal(int)

    def __init__(self, parent: QWidget | None = None, id_: int = 0) -> None:
        super().__init__(parent)
        self.id_ = id_
        self.player: Any = None
        self._image: QImage | None = None
        self._video_zoom = self._video_pan_x = self._video_pan_y = 0.0
        self._video_rotate = self._wheel_angle = 0
        self._geometric_mode = False
        self._geometric_elements: list[dict] = []
        self._geometric_preview_points: list[tuple[float, float]] = []
        self._geometric_active_color = cfg.ACTIVE_MEASUREMENTS_COLOR
        self._geometric_passive_color = cfg.PASSIVE_MEASUREMENTS_COLOR
        self._geometric_active_frame: int | None = None
        self._geometric_preview_type = ""
        self._image_overlays: dict[int, tuple[QImage, tuple[int, int]]] = {}
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    @property
    def video_size(self) -> tuple[int, int]:
        if self._image is not None and not self._image.isNull():
            return (self._image.width(), self._image.height())
        return (int(self._player_prop("width", 0) or 0), int(self._player_prop("height", 0) or 0))

    def current_image(self) -> QImage | None:
        return self._image if (self._image is not None and not self._image.isNull()) else None

    def set_frame_image(self, image: QImage | None) -> None:
        self._image = image if (image is not None and not image.isNull()) else None
        self.update()

    def clear_frame(self) -> None:
        self._image = None
        self.update()

    def set_video_transform(
        self, *, zoom: float | None = None, pan_x: float | None = None, pan_y: float | None = None, rotate: int | None = None
    ) -> None:
        if zoom is not None:
            self._video_zoom = media_backend.clamp_video_zoom(zoom)
        if pan_x is not None:
            self._video_pan_x = media_backend.clamp_video_pan(pan_x)
        if pan_y is not None:
            self._video_pan_y = media_backend.clamp_video_pan(pan_y)
        if rotate is not None:
            self._video_rotate = int(rotate) % 360
        self.update()

    def set_geometric_mode(self, enabled: bool) -> None:
        self._geometric_mode = bool(enabled)
        self.update() if self._geometric_mode else self.clear_geometric_overlay()

    def set_geometric_overlay(
        self,
        elements: list[dict],
        *,
        preview_points: list[tuple[float, float]] = (),
        active_color: str = cfg.ACTIVE_MEASUREMENTS_COLOR,
        passive_color: str = cfg.PASSIVE_MEASUREMENTS_COLOR,
        active_frame: int | None = None,
        preview_type: str = "",
    ) -> None:
        self._geometric_elements = list(elements)
        self._geometric_preview_points = list(preview_points)
        self._geometric_active_color, self._geometric_passive_color = active_color, passive_color
        self._geometric_active_frame, self._geometric_preview_type = active_frame, preview_type
        self.update()

    def clear_geometric_overlay(self) -> None:
        self._geometric_elements, self._geometric_preview_points = [], []
        self._geometric_active_frame, self._geometric_preview_type = None, ""
        self.update()

    def wait_until_ready(self, timeout: int = 5000) -> bool:
        return True

    def release(self) -> None:
        self._image = None
        self._image_overlays.clear()
        self.player = None

    release_render_context = release

    def _player_prop(self, name: str, default=None):
        if self.player is None:
            return default
        try:
            val = getattr(self.player, name)
            return default if val is None else val
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return default

    def video_viewport(self) -> tuple[QRectF, float, float]:
        vw, vh = self.video_size
        rot = int(self._player_prop("video_rotate", self._video_rotate) or 0) % 360
        eff_w, eff_h = (float(vh), float(vw)) if rot in (90, 270) else (float(vw), float(vh))
        osd_dims = self._player_prop("osd_dimensions")
        viewport = compute_video_viewport(
            float(self.width()),
            float(self.height()),
            float(self.devicePixelRatioF() or 1.0),
            eff_w,
            eff_h,
            osd_dims if isinstance(osd_dims, dict) else None,
            video_zoom=float(self._player_prop("video_zoom", self._video_zoom) or 0.0),
            video_pan_x=float(self._player_prop("video_pan_x", self._video_pan_x) or 0.0),
            video_pan_y=float(self._player_prop("video_pan_y", self._video_pan_y) or 0.0),
        )
        return viewport, eff_w, eff_h

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), Qt.GlobalColor.black)
            if self._image is not None and not self._image.isNull():
                viewport, _, _ = self.video_viewport()
                if viewport.width() > 0 and viewport.height() > 0:
                    painter.save()
                    if bool(self._player_prop("pause", True)) or float(self._player_prop("speed", 1.0)) <= FAST_PLAYBACK_SPEED:
                        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                    rot = int(self._player_prop("video_rotate", self._video_rotate) or 0) % 360
                    if rot:
                        painter.translate(viewport.center())
                        painter.rotate(rot)
                        dw, dh = (viewport.height(), viewport.width()) if rot in (90, 270) else (viewport.width(), viewport.height())
                        painter.drawImage(QRectF(-dw / 2.0, -dh / 2.0, dw, dh), self._image)
                    else:
                        widget_rect = QRectF(self.rect())
                        if widget_rect.contains(viewport):
                            painter.drawImage(viewport, self._image)
                        elif not (clip := viewport.intersected(widget_rect)).isEmpty():
                            sx, sy = self._image.width() / viewport.width(), self._image.height() / viewport.height()
                            src = QRectF((clip.x() - viewport.x()) * sx, (clip.y() - viewport.y()) * sy, clip.width() * sx, clip.height() * sy)
                            painter.drawImage(clip, self._image, src)
                    painter.restore()

            if self._image_overlays:
                dpr = float(self.devicePixelRatioF() or 1.0)
                for qimg, (ox, oy) in self._image_overlays.values():
                    painter.drawImage(QRectF(ox / dpr, oy / dpr, qimg.width() / dpr, qimg.height() / dpr), qimg)

            if self._geometric_mode or self._geometric_elements or self._geometric_preview_points:
                viewport, video_w, video_h = self.video_viewport()
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                paint_geometric_vectors(
                    painter,
                    viewport,
                    video_w,
                    video_h,
                    self._geometric_elements,
                    preview_points=self._geometric_preview_points,
                    active_color=self._geometric_active_color,
                    passive_color=self._geometric_passive_color,
                    active_frame=self._geometric_active_frame,
                    preview_type=self._geometric_preview_type,
                )
        finally:
            painter.end()

    @staticmethod
    def _key_name(key: str, modifiers) -> str:
        prefix = (
            ("Shift+" if modifiers & Qt.KeyboardModifier.ShiftModifier else "")
            + ("Ctrl+" if modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier) else "")
            + ("Alt+" if modifiers & Qt.KeyboardModifier.AltModifier else "")
        )
        return prefix + key

    def _send_mouse_pos(self, pos) -> None:
        if self.player is not None and hasattr(self.player, "command"):
            self.player.command("mouse", int(pos.x()), int(pos.y()))

    def _send_mouse_button(self, event, suffix: str = "") -> None:
        btn = {
            Qt.MouseButton.LeftButton: "MBTN_LEFT",
            Qt.MouseButton.RightButton: "MBTN_RIGHT",
            Qt.MouseButton.MiddleButton: "MBTN_MID",
        }.get(event.button())
        if self.player is None or btn is None:
            event.ignore()
            return
        self._send_mouse_pos(event.position())
        if hasattr(self.player, "keypress"):
            self.player.keypress(self._key_name(btn + suffix, event.modifiers()))
        event.accept()

    def mousePressEvent(self, event) -> None:
        if self._geometric_mode:
            self.geometric_click_signal.emit(self.id_, event)
            event.accept()
            return
        self.mouse_pressed_signal.emit(self.id_, event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.left_clicked_signal.emit(self.id_)
        self._send_mouse_button(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if self._geometric_mode:
            self.geometric_click_signal.emit(self.id_, event)
            event.accept()
            return
        self._send_mouse_button(event, "_DBL")

    def mouseMoveEvent(self, event) -> None:
        self._send_mouse_pos(event.position())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:
        if self.player is None:
            event.ignore()
            return
        delta = event.angleDelta()
        angle = delta.y() or (delta.x() if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 0)
        if not angle:
            event.ignore()
            return
        event.accept()
        self._wheel_angle = angle if (angle > 0) != (self._wheel_angle > 0) else self._wheel_angle + angle
        steps = int(self._wheel_angle / WHEEL_STEP)
        if not steps:
            return
        self._wheel_angle -= steps * WHEEL_STEP
        self._send_mouse_pos(event.position())
        key_name = self._key_name("WHEEL_UP" if steps > 0 else "WHEEL_DOWN", event.modifiers())
        for _ in range(abs(steps)):
            self.player.keypress(key_name)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.resize_signal.emit(self.id_)


def _transform_prop(attr: str, kwarg: str, coerce: Callable[[Any], Any]) -> property:
    def _get(self):
        return getattr(self, attr)

    def _set(self, value) -> None:
        coerced = coerce(value)
        setattr(self, attr, coerced)
        if self._canvas is not None:
            self._canvas.set_video_transform(**{kwarg: coerced})

    return property(_get, _set)


class QtMediaPlayerAdapter(QObject):
    """QtMultimedia QMediaPlayer adapter implementing BORIS's complete playback contract."""

    video_zoom = _transform_prop("_video_zoom", "zoom", media_backend.clamp_video_zoom)
    video_pan_x = _transform_prop("_video_pan_x", "pan_x", media_backend.clamp_video_pan)
    video_pan_y = _transform_prop("_video_pan_y", "pan_y", media_backend.clamp_video_pan)
    video_rotate = _transform_prop("_video_rotate", "rotate", lambda v: int(v) % 360)

    def __init__(self, canvas: QtVideoCanvas | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._canvas = canvas
        if canvas is not None:
            canvas.player = self

        media_backend.configure_qt_multimedia_env()
        self._player = QMediaPlayer(self)
        self._video_sink = QVideoSink(self)
        self._player.setVideoSink(self._video_sink)
        self._audio_output: QAudioOutput | None = None
        try:
            audio = QAudioOutput(self)
            self._player.setAudioOutput(audio)
            self._audio_output = audio
        except Exception as exc:  # noqa: BLE001
            logger.debug("QAudioOutput unavailable in current environment: %s", exc)

        self._terminated = self._paused = self._eof_reached = self._mute = False
        self._media_loaded = self._has_current_frame = False
        self._core_idle = True
        self._time_pos: float | None = None
        self._last_seek_s: float | None = None
        self._pending_seek_ms: int | None = None
        self._displayed_pts_s: float | None = None
        self._back_step_ceiling: float | None = None
        self._back_step_target_s: float = 0.0
        self._duration: float | None = None
        self._speed, self._volume = 1.0, 100.0
        self._width = self._height = 0
        self._fps: float | None = None
        self._video_format: str | None = None
        self._audio_bitrate: int | None = None
        self._video_zoom = self._video_pan_x = self._video_pan_y = 0.0
        self._video_rotate = 0

        self.deinterlace = False
        self.screenshot_format = "png"
        self.sub_visibility = True
        self.sid: Any = "auto"
        self.keep_open, self.keep_open_pause = True, False
        self.image_display_duration = 1.0
        self.hwdec = "auto"
        self.brightness = self.contrast = self.saturation = self.gamma = self.hue = 0.0
        self.mouse_pos: dict[str, int] = {"x": 0, "y": 0}

        self._playlist: list[dict[str, str]] = []
        self._playlist_pos: int | None = None
        self._subtitles: list[str] = []
        self._next_overlay_id = 1
        self._observers: dict[str, list[Callable[[str, Any], None]]] = {}
        self._key_bindings: dict[str, list[Callable[[], None]]] = {}
        self._frame_ring: deque[tuple[float, QImage]] = deque(maxlen=RING_BUFFER_SIZE)
        self._ring_cursor: int | None = None
        self._ring_suppress_pts: float | None = None
        self._pending_frame: QVideoFrame | None = None
        self._last_frame_convert_ts: float = 0.0

        self._video_sink.videoFrameChanged.connect(self._on_video_frame)
        self._player.positionChanged.connect(self._on_position_changed)
        self._player.durationChanged.connect(self._on_duration_changed)
        self._player.playbackStateChanged.connect(self._on_playback_state_changed)
        self._player.mediaStatusChanged.connect(self._on_media_status_changed)
        self._player.playbackRateChanged.connect(self._on_playback_rate_changed)
        self._player.metaDataChanged.connect(self._refresh_metadata)
        self._player.errorOccurred.connect(self._on_error)

    def set_video_transform(
        self, *, zoom: float | None = None, pan_x: float | None = None, pan_y: float | None = None, rotate: int | None = None
    ) -> None:
        kwargs: dict[str, Any] = {}
        if zoom is not None:
            self._video_zoom = kwargs["zoom"] = media_backend.clamp_video_zoom(zoom)
        if pan_x is not None:
            self._video_pan_x = kwargs["pan_x"] = media_backend.clamp_video_pan(pan_x)
        if pan_y is not None:
            self._video_pan_y = kwargs["pan_y"] = media_backend.clamp_video_pan(pan_y)
        if rotate is not None:
            self._video_rotate = kwargs["rotate"] = int(rotate) % 360
        if self._canvas is not None and kwargs:
            self._canvas.set_video_transform(**kwargs)

    # --- Observer & key binding API ---

    def observe_property(self, name: str, callback: Callable[[str, Any], None]) -> None:
        listeners = self._observers.setdefault(name, [])
        if callback not in listeners:
            listeners.append(callback)

    def unobserve_property(self, name: str, callback: Callable[[str, Any], None]) -> None:
        listeners = self._observers.get(name)
        if listeners and callback in listeners:
            listeners.remove(callback)

    def property_observer(self, name: str):
        def _decorator(fn: Callable[[str, Any], None]):
            self.observe_property(name, fn)
            fn.unobserve_mpv_properties = lambda: self.unobserve_property(name, fn)  # type: ignore[attr-defined]
            return fn

        return _decorator

    def _notify(self, name: str, value: Any) -> None:
        if self._terminated:
            return
        for cb in list(self._observers.get(name, ())):
            try:
                cb(name, value)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Observer error for %s: %s", name, exc)

    def on_key_press(self, keydef: str, mode: str = "force"):
        def _decorator(fn: Callable[[], None]):
            self._key_bindings.setdefault(keydef, []).append(fn)
            return fn

        return _decorator

    def keypress(self, name: str) -> None:
        for fn in list(self._key_bindings.get(name, ())):
            fn()

    # --- Qt signal slots ---

    def _clear_media_state(self, *, clear_pending_seek: bool = True) -> None:
        self._media_loaded = self._has_current_frame = False
        self._frame_ring.clear()
        self._ring_cursor = self._ring_suppress_pts = self._pending_frame = None
        self._last_frame_convert_ts = 0.0
        self._displayed_pts_s = self._back_step_ceiling = None
        self._duration = self._fps = self._video_format = self._audio_bitrate = None
        self._width = self._height = 0
        self._time_pos = self._last_seek_s = None
        if clear_pending_seek:
            self._pending_seek_ms = None
        if self._canvas is not None:
            self._canvas.clear_frame()

    def _paused_seek_ms(self, target_s: float) -> int:
        target_ms = max(0, round(target_s * 1000))
        if self._paused and target_ms > 0:
            bias_ms = max(2, min(5, round(self._frame_duration_s() * 100)))
            dur_ms = round(self.duration * 1000) if (self.duration and self.duration > 0) else 0
            return min(target_ms + bias_ms, dur_ms) if dur_ms > 0 else (target_ms + bias_ms)
        return target_ms

    def _on_error(self, error, error_string: str) -> None:
        if error != QMediaPlayer.Error.NoError:
            logger.warning("QtMediaPlayer error (%s): %s", error.name, error_string)
            self._clear_media_state()

    def _refresh_metadata(self) -> None:
        if self._terminated:
            return
        md = self._player.metaData()
        with contextlib.suppress(TypeError, ValueError):
            if (fps := md.value(QMediaMetaData.Key.VideoFrameRate)) is not None and float(fps) > 0:
                self._fps = float(fps)
        if isinstance(res := md.value(QMediaMetaData.Key.Resolution), QSize) and res.width() > 0 and res.height() > 0:
            self._width, self._height = res.width(), res.height()
        if vcodec := md.stringValue(QMediaMetaData.Key.VideoCodec):
            self._video_format = vcodec
        elif self._player.hasVideo() and not self._video_format:
            self._video_format = "video"
        if (abitrate := md.value(QMediaMetaData.Key.AudioBitRate)) is not None:
            with contextlib.suppress(TypeError, ValueError):
                self._audio_bitrate = int(abitrate)
        elif self._player.hasAudio() and not self._audio_bitrate:
            self._audio_bitrate = 1
        if (dur_ms := self._player.duration()) > 0:
            self._duration = dur_ms / 1000.0

    def _on_video_frame(self, frame: QVideoFrame) -> None:
        if (
            self._terminated
            or not frame.isValid()
            or self._player.mediaStatus() == QMediaPlayer.MediaStatus.InvalidMedia
            or self._player.error() != QMediaPlayer.Error.NoError
        ):
            return
        now = time.monotonic()
        if (
            not self._paused
            and self._speed > FAST_PLAYBACK_SPEED
            and self._has_current_frame
            and self._back_step_ceiling is None
            and now - self._last_frame_convert_ts < FAST_FRAME_INTERVAL_S
        ):
            self._pending_frame = frame
            return
        self._pending_frame = None
        self._last_frame_convert_ts = now
        self._consume_video_frame(frame)

    def _flush_pending_frame(self) -> None:
        frame = self._pending_frame
        self._pending_frame = None
        if frame is None or self._terminated or not frame.isValid():
            return
        start_us = frame.startTime()
        if start_us >= 0 and self._displayed_pts_s is not None and (start_us / 1_000_000.0) <= self._displayed_pts_s + 1e-6:
            return
        self._last_frame_convert_ts = time.monotonic()
        self._consume_video_frame(frame)

    def _consume_video_frame(self, frame: QVideoFrame) -> None:
        img = frame.toImage()
        if img.isNull():
            return
        start_us = frame.startTime()
        pts_s = start_us / 1_000_000.0 if start_us >= 0 else self._player.position() / 1000.0

        if self._back_step_ceiling is not None and self._paused:
            if pts_s >= self._back_step_ceiling - 1e-4 and self._back_step_target_s > 0.0:
                self._back_step_target_s = max(0.0, self._back_step_target_s - self._frame_duration_s())
                self._last_seek_s = self._time_pos = self._back_step_target_s
                self._player.setPosition(self._paused_seek_ms(self._back_step_target_s))
                return
            self._back_step_ceiling = None

        if (
            self._ring_cursor is not None
            and self._paused
            and self._ring_suppress_pts is not None
            and abs(pts_s - self._ring_suppress_pts) < 0.5
        ):
            return

        self._width, self._height = img.width(), img.height()
        self._video_format = self._video_format or "video"
        if self._speed <= FAST_PLAYBACK_SPEED:
            max_gap = max(0.25, 3.0 * self._frame_duration_s())
            if self._frame_ring:
                last_pts = self._frame_ring[-1][0]
                if abs(pts_s - last_pts) <= 1e-4:
                    self._frame_ring[-1] = (pts_s, img)
                else:
                    if abs(pts_s - last_pts) > max_gap or pts_s < last_pts:
                        self._frame_ring.clear()
                    self._frame_ring.append((pts_s, img))
            else:
                self._frame_ring.append((pts_s, img))

        self._has_current_frame = True
        self._displayed_pts_s = pts_s
        self._ring_cursor = self._ring_suppress_pts = None
        if self._canvas is not None:
            self._canvas.set_frame_image(img)

    def _on_position_changed(self, pos_ms: int) -> None:
        if self._terminated or self._pending_seek_ms is not None or not self._media_loaded:
            return
        pos_s = pos_ms / 1000.0
        tol = max(0.008, self._frame_duration_s() * 0.25)
        if self._paused and self._last_seek_s is not None and abs(pos_s - self._last_seek_s) <= tol:
            pos_s = self._last_seek_s
        else:
            self._last_seek_s = None
        self._time_pos = pos_s
        self._notify("time-pos", pos_s)

    def _on_duration_changed(self, duration_ms: int) -> None:
        if self._terminated:
            return
        self._duration = duration_ms / 1000.0 if duration_ms > 0 else None
        self._refresh_metadata()
        self._notify("duration", self._duration)

    def _on_playback_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        if self._terminated:
            return
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._paused = self._core_idle = self._eof_reached = False
        elif state == QMediaPlayer.PlaybackState.PausedState:
            self._paused, self._core_idle = True, False
        self._notify("pause", self._paused)

    def _on_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if self._terminated:
            return
        if status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._clear_media_state()
            return
        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            self._refresh_metadata()
            self._media_loaded = True
            self._core_idle = self._eof_reached = False
            if self._pending_seek_ms is not None:
                pending_s = self._pending_seek_ms / 1000.0
                self._pending_seek_ms = None
                pending_s = max(0.0, min(pending_s, self.duration) if (self.duration and self.duration > 0) else pending_s)
                self._last_seek_s = self._time_pos = pending_s
                self._player.setPosition(self._paused_seek_ms(pending_s))
                if self._paused and self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                    self._player.pause()
                self._notify("time-pos", pending_s)
            elif self._time_pos is None:
                self._time_pos = self._player.position() / 1000.0
                self._notify("time-pos", self._time_pos)
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self._playlist_pos is not None and self._playlist_pos + 1 < len(self._playlist):
                self._load_playlist_index(self._playlist_pos + 1, auto_play=True)
                return
            self._eof_reached = self._core_idle = self._paused = True
            self._flush_pending_frame()
            self._notify("eof-reached", True)
            self._notify("core-idle", True)
            self._notify("pause", True)

    def _on_playback_rate_changed(self, rate: float) -> None:
        if not self._terminated:
            self._speed = float(rate)
            if self._speed > FAST_PLAYBACK_SPEED:
                self._frame_ring.clear()
                self._ring_cursor = self._ring_suppress_pts = None
            self._notify("speed", self._speed)

    # --- Properties ---

    @property
    def pause(self) -> bool:
        return self._paused

    @pause.setter
    def pause(self, value: bool) -> None:
        if bool(value):
            self._paused = True
            if self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self._player.pause()
            self._flush_pending_frame()
            if self._canvas is not None:
                self._canvas.update()
            self._notify("pause", True)
            return
        self._paused = self._eof_reached = self._core_idle = False
        self._ring_cursor = self._ring_suppress_pts = self._back_step_ceiling = None
        if self._player.source().isEmpty() and self._playlist and self._playlist_pos is not None:
            self._load_playlist_index(self._playlist_pos, auto_play=True)
            return
        self._player.play()
        self._notify("eof-reached", False)
        self._notify("core-idle", False)
        self._notify("pause", False)

    @property
    def time_pos(self) -> float | None:
        if self._pending_seek_ms is not None or not self._media_loaded:
            return None
        if self._last_seek_s is not None:
            return self._last_seek_s
        if self._time_pos is not None:
            return self._time_pos
        return self._player.position() / 1000.0 if not self._player.source().isEmpty() else None

    @property
    def playback_time(self) -> float | None:
        return self.time_pos

    @property
    def duration(self) -> float | None:
        if self._duration is not None:
            return self._duration
        return (dur / 1000.0) if (dur := self._player.duration()) > 0 else None

    @property
    def speed(self) -> float:
        return self._speed

    @speed.setter
    def speed(self, value: float) -> None:
        self._speed = max(0.05, float(value))
        if self._speed > FAST_PLAYBACK_SPEED:
            self._frame_ring.clear()
            self._ring_cursor = self._ring_suppress_pts = None
        self._player.setPlaybackRate(self._speed)
        self._notify("speed", self._speed)

    @property
    def volume(self) -> float:
        return self._volume

    @volume.setter
    def volume(self, value: float) -> None:
        self._volume = max(0.0, min(100.0, float(value)))
        if self._audio_output is not None:
            self._audio_output.setVolume(self._volume / 100.0)
        self._notify("volume", self._volume)

    @property
    def mute(self) -> bool:
        return self._mute

    @mute.setter
    def mute(self, value: bool) -> None:
        self._mute = bool(value)
        if self._audio_output is not None:
            self._audio_output.setMuted(self._mute)
        self._notify("mute", self._mute)

    @property
    def core_idle(self) -> bool:
        return self._core_idle

    @property
    def eof_reached(self) -> bool:
        return self._eof_reached

    @property
    def width(self) -> int:
        if self._width == 0:
            self._refresh_metadata()
        return self._width

    @property
    def height(self) -> int:
        if self._height == 0:
            self._refresh_metadata()
        return self._height

    @property
    def estimated_vf_fps(self) -> float | None:
        if self._fps is None:
            self._refresh_metadata()
        return self._fps

    @property
    def container_fps(self) -> float | None:
        return self.estimated_vf_fps

    @property
    def estimated_frame_number(self) -> int | None:
        return None if (tp := self.time_pos) is None else round(tp * (self.estimated_vf_fps or DEFAULT_FPS))

    @property
    def video_format(self) -> str | None:
        if self._video_format is None:
            self._refresh_metadata()
        return self._video_format

    @property
    def audio_bitrate(self) -> int | None:
        if self._audio_bitrate is None:
            self._refresh_metadata()
        return self._audio_bitrate

    # --- Playlist & loading ---

    @property
    def playlist(self) -> list[dict[str, str]]:
        return list(self._playlist)

    @property
    def playlist_count(self) -> int:
        return len(self._playlist)

    @property
    def playlist_pos(self) -> int | None:
        return self._playlist_pos

    @playlist_pos.setter
    def playlist_pos(self, index: int | None) -> None:
        if index is None:
            self.stop()
            self._playlist_pos = None
            self._notify("playlist-pos", None)
            return
        idx = int(index)
        if not (0 <= idx < len(self._playlist)):
            raise IndexError(f"playlist_pos {idx} out of range (count={len(self._playlist)})")
        self._load_playlist_index(idx, auto_play=not self._paused)

    def _load_playlist_index(self, idx: int, *, auto_play: bool) -> None:
        path = self._playlist[idx]["filename"]
        self._playlist_pos = idx
        self._clear_media_state()
        self._eof_reached = self._core_idle = False
        url = QUrl(path) if "://" in path else QUrl.fromLocalFile(str(Path(path).resolve()))
        self._paused = not auto_play
        self._player.setSource(url)
        self._player.setPlaybackRate(self._speed)
        self._player.play() if auto_play else self._player.pause()
        self._notify("playlist-pos", idx)

    def play(self, path: str) -> None:
        self.loadfile(path, mode="replace")

    def loadfile(self, path: str, mode: str = "replace") -> None:
        if mode in ("append", "append-play"):
            self.playlist_append(path)
            if mode == "append-play" and self._playlist_pos is None:
                self._load_playlist_index(0, auto_play=True)
            return
        self._playlist = [{"filename": str(path)}]
        self._load_playlist_index(0, auto_play=True)

    def playlist_append(self, path: str) -> None:
        self._playlist.append({"filename": str(path)})

    def playlist_clear(self) -> None:
        self.stop()
        self._playlist.clear()
        self._playlist_pos = None
        self._clear_media_state()
        self._notify("playlist-pos", None)

    def playlist_next(self) -> bool:
        if self._playlist_pos is not None and self._playlist_pos + 1 < len(self._playlist):
            self._load_playlist_index(self._playlist_pos + 1, auto_play=not self._paused)
            return True
        return False

    def playlist_prev(self) -> bool:
        if self._playlist_pos is not None and self._playlist_pos > 0:
            self._load_playlist_index(self._playlist_pos - 1, auto_play=not self._paused)
            return True
        return False

    # --- Seeking & frame stepping ---

    def _frame_duration_s(self) -> float:
        fps = self.estimated_vf_fps
        return (1.0 / fps) if (fps and fps > 0) else (1.0 / DEFAULT_FPS)

    def seek(self, seconds: float, reference: str = "absolute", precision: str = "exact") -> None:
        self._frame_ring.clear()
        self._ring_cursor = self._ring_suppress_pts = self._pending_frame = self._back_step_ceiling = self._displayed_pts_s = None
        self._last_frame_convert_ts = 0.0
        self._eof_reached = self._core_idle = False
        status = self._player.mediaStatus()
        is_loaded = self._media_loaded and status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.EndOfMedia,
        )
        if not is_loaded:
            base = (self._pending_seek_ms / 1000.0) if (self._pending_seek_ms is not None and str(reference).startswith("relative")) else 0.0
            self._pending_seek_ms = max(0, round((float(seconds) + base) * 1000))
            self._last_seek_s = None
            return
        target = float(seconds) + ((self.time_pos or 0.0) if str(reference).startswith("relative") else 0.0)
        target = max(0.0, min(target, self.duration) if (self.duration and self.duration > 0) else target)
        self._pending_seek_ms = None
        self._last_seek_s = self._time_pos = target
        self._player.setPosition(self._paused_seek_ms(target))
        self._notify("time-pos", target)

    def _show_ring_frame(self, pts_s: float, image: QImage) -> None:
        self._ring_suppress_pts = self._last_seek_s = self._time_pos = self._displayed_pts_s = pts_s
        self._has_current_frame = True
        if self._canvas is not None:
            self._canvas.set_frame_image(image)
        self._player.setPosition(self._paused_seek_ms(pts_s))
        self._notify("time-pos", pts_s)

    def frame_step(self) -> None:
        self.pause = True
        frame_dt = self._frame_duration_s()
        cur = self._displayed_pts_s if self._displayed_pts_s is not None else (self.time_pos or 0.0)
        if self._ring_cursor is not None and self._ring_cursor + 1 < len(self._frame_ring):
            nxt_pts = self._frame_ring[self._ring_cursor + 1][0]
            if nxt_pts > cur + 1e-4 and (nxt_pts - cur) <= max(0.15, 2.5 * frame_dt):
                self._ring_cursor += 1
                self._show_ring_frame(*self._frame_ring[self._ring_cursor])
                return
        self._ring_cursor = self._ring_suppress_pts = None
        self.seek(cur + frame_dt, reference="absolute", precision="exact")

    def frame_back_step(self) -> None:
        self.pause = True
        frame_dt = self._frame_duration_s()
        max_step = max(0.15, 2.5 * frame_dt)
        cur = self._displayed_pts_s if self._displayed_pts_s is not None else (self.time_pos or 0.0)
        if self._ring_cursor is not None:
            if self._ring_cursor > 0:
                cand_pts = self._frame_ring[self._ring_cursor - 1][0]
                if cand_pts < cur - 1e-4 and (cur - cand_pts) <= max_step:
                    self._ring_cursor -= 1
                    self._show_ring_frame(*self._frame_ring[self._ring_cursor])
                    return
        else:
            for idx in range(len(self._frame_ring) - 1, -1, -1):
                cand_pts = self._frame_ring[idx][0]
                if cand_pts < cur - 1e-4:
                    if (cur - cand_pts) <= max_step:
                        self._ring_cursor = idx
                        self._show_ring_frame(*self._frame_ring[idx])
                        return
                    break
        target = max(0.0, cur - frame_dt)
        self.seek(target, reference="absolute", precision="exact")
        if cur > 1e-4:
            self._back_step_ceiling = cur
            self._back_step_target_s = target

    # --- Screenshots, subtitles, overlays, commands ---

    def _latest_qimage(self) -> QImage | None:
        if (
            not self._has_current_frame
            or self._player.mediaStatus() == QMediaPlayer.MediaStatus.InvalidMedia
            or self._player.error() != QMediaPlayer.Error.NoError
        ):
            return None
        if self._canvas is not None and (img := self._canvas.current_image()) is not None:
            return img
        if self._frame_ring:
            return self._frame_ring[-1][1]
        if (frame := self._video_sink.videoFrame()).isValid() and not (img := frame.toImage()).isNull():
            return img
        return None

    def screenshot_raw(self, includes: str = "subtitles"):
        img = self._latest_qimage()
        return None if img is None else _qimage_to_pil(img)

    def screenshot_to_file(self, path: str, includes: str = "video") -> bool:
        target = str(path)
        if includes == "subtitles" and self._canvas is not None and self._canvas.width() > 0 and self._canvas.height() > 0:
            return bool(self._canvas.grab().toImage().save(target))
        img = self._latest_qimage()
        return False if img is None else bool(img.save(target))

    def sub_add(self, path: str) -> None:
        self._subtitles.append(str(path))
        logger.debug("Recorded subtitle track %s (external subtitle rendering not active)", path)

    def create_image_overlay(self) -> _CanvasImageOverlay:
        overlay_id = self._next_overlay_id
        self._next_overlay_id += 1
        return _CanvasImageOverlay(self._canvas, overlay_id)

    def command(self, name: str, *args) -> Any:
        match str(name).replace("_", "-"):
            case "mouse" if len(args) >= 2:
                self.mouse_pos = {"x": int(args[0]), "y": int(args[1])}
            case "seek" if args:
                self.seek(float(args[0]), reference=str(args[1]) if len(args) > 1 else "absolute", precision=str(args[2]) if len(args) > 2 else "exact")
            case "frame-step":
                self.frame_step()
            case "frame-back-step":
                self.frame_back_step()
            case "screenshot-to-file" if args:
                return self.screenshot_to_file(str(args[0]), includes=str(args[1]) if len(args) > 1 else "video")
            case "loadfile" if args:
                self.loadfile(str(args[0]), mode=str(args[1]) if len(args) > 1 else "replace")
            case "playlist-clear":
                self.playlist_clear()
            case "stop":
                self.stop()
            case "keypress" if args:
                self.keypress(str(args[0]))
            case _:
                logger.debug("Ignoring unsupported player command: %s %r", name, args)
        return None

    # --- Readiness & lifecycle ---

    def wait_until_playing(self, timeout: float = 5.0) -> bool:
        """Process Qt events briefly until media metadata and initial video frame are ready."""
        if self._terminated or self._player.source().isEmpty():
            return False
        deadline = time.monotonic() + float(timeout)
        loaded_at: float | None = None
        while not self._terminated and time.monotonic() < deadline:
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
            status = self._player.mediaStatus()
            if status == QMediaPlayer.MediaStatus.InvalidMedia or self._player.error() != QMediaPlayer.Error.NoError:
                return False
            if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia, QMediaPlayer.MediaStatus.EndOfMedia):
                self._refresh_metadata()
                if not self._player.hasVideo() or self._latest_qimage() is not None:
                    return True
                if loaded_at is None:
                    loaded_at = time.monotonic()
                elif time.monotonic() - loaded_at > 0.4:
                    return True
            time.sleep(0.005)
        return False

    def stop(self) -> None:
        if not self._terminated:
            self._player.stop()
            self._paused = self._core_idle = True
            self._eof_reached = False
            self._last_seek_s = self._pending_seek_ms = self._back_step_ceiling = self._pending_frame = None

    def terminate(self) -> None:
        if self._terminated:
            return
        self._terminated = True
        for sig, slot in (
            (self._video_sink.videoFrameChanged, self._on_video_frame),
            (self._player.positionChanged, self._on_position_changed),
            (self._player.durationChanged, self._on_duration_changed),
            (self._player.playbackStateChanged, self._on_playback_state_changed),
            (self._player.mediaStatusChanged, self._on_media_status_changed),
            (self._player.playbackRateChanged, self._on_playback_rate_changed),
            (self._player.metaDataChanged, self._refresh_metadata),
            (self._player.errorOccurred, self._on_error),
        ):
            with contextlib.suppress(RuntimeError, TypeError):
                sig.disconnect(slot)
        with contextlib.suppress(RuntimeError):
            self._player.stop()
            self._player.setSource(QUrl())
            self._player.setVideoSink(None)
            self._player.setAudioOutput(None)
        self._pending_frame = None
        self._frame_ring.clear()
        self._observers.clear()
        self._key_bindings.clear()
        if self._canvas is not None:
            self._canvas.release()
            self._canvas = None
