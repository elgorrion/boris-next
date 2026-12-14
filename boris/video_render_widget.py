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


Cross-platform OpenGL video widget using the libmpv render API.

On macOS mpv cannot draw into the window of another process and the --wid option of libmpv
does not work with Qt widgets. On Linux (Wayland/X11) and Windows, the same QOpenGLWidget +
mpv render API path provides an opt-in unified GPU renderer via BORIS_VIDEO_BACKEND=opengl.

The player is an EmbeddedMPV (see player_dock_widget.py).
The render context must be released (release_render_context) before the mpv player is terminated.
"""

import ctypes
import itertools
import logging
import sys
import time
import weakref

from PySide6.QtCore import QCoreApplication, QElapsedTimer, QEventLoop, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QOpenGLContext, QPainter, QPen, QPolygonF, QSurfaceFormat
from PySide6.QtOpenGLWidgets import QOpenGLWidget

from . import config as cfg
from . import media_backend

logger = logging.getLogger(__name__)

GL_COLOR_BUFFER_BIT = 0x00004000

# number of wheel angle units for one wheel step (see QWheelEvent.angleDelta)
WHEEL_STEP = 120
GEOMETRIC_POINT_RADIUS = 6.0

# The screenshots (used for the geometric measurements and the frame extraction) are made by software
# and mpv can not use hardware-decoded frames without copy-back.
HWDEC_COPY_BACK = {"auto": "auto-copy", "auto-safe": "auto-copy-safe"}

_UNSET = object()
_embedded_mpv_cls_cache: dict[type, type] = {}

# all video widgets, for releasing them before BORIS quits
_widgets = weakref.WeakSet()


def _mpv_module():
    """Return the lazily loaded boris.mpv2 module without interactive recovery."""
    return media_backend.load_mpv(allow_interactive_recovery=False)


def _get_proc_address(_ctx, name: bytes) -> int:
    """Return the address of an OpenGL function (called by libmpv)."""
    ctx = QOpenGLContext.currentContext()
    if ctx is None or not name:
        return 0
    return int(ctx.getProcAddress(bytes(name)) or 0)


def _native_display_render_params() -> dict[str, ctypes.c_void_p]:
    """Return Linux Wayland/X11 native display params for mpv_render_context_create, if available."""
    if not sys.platform.startswith("linux"):
        return {}
    app = QGuiApplication.instance()
    if app is None:
        return {}
    native_interface = getattr(app, "nativeInterface", None)
    if native_interface is None:
        return {}
    iface = native_interface()
    if iface is None or not hasattr(iface, "display"):
        return {}
    platform_name = (app.platformName() or "").lower()
    ptr = int(iface.display() or 0)
    if not ptr:
        return {}
    if platform_name.startswith("wayland"):
        return {"wl_display": ctypes.c_void_p(ptr)}
    if platform_name in ("xcb", "x11"):
        return {"x11_display": ctypes.c_void_p(ptr)}
    return {}


def set_opengl_defaults() -> None:
    """
    Set the OpenGL defaults required by the video widgets.
    Must be called before the QApplication is created.
    """
    surface_format = QSurfaceFormat()
    surface_format.setVersion(3, 2)
    surface_format.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    QSurfaceFormat.setDefaultFormat(surface_format)

    # keep the OpenGL context of the video widget when its dock widget is floated or docked again
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)


def release_all() -> None:
    """
    release the render contexts and terminate the mpv players of all video widgets
    """
    for widget in list(_widgets):
        widget.release_render_context()
        player, widget.player = widget.player, None
        if player is not None and player.handle:
            logger.info("Terminate mpv player")
            player.terminate()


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
        w = float(osd_dimensions.get("w") or 0)
        h = float(osd_dimensions.get("h") or 0)
        if w > 0 and h > 0:
            ml = float(osd_dimensions.get("ml") or 0)
            mr = float(osd_dimensions.get("mr") or 0)
            mt = float(osd_dimensions.get("mt") or 0)
            mb = float(osd_dimensions.get("mb") or 0)
            vw = w - ml - mr
            vh = h - mt - mb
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
    scaled_w = fit_w * zoom_scale
    scaled_h = fit_h * zoom_scale
    x = (float(widget_w) - scaled_w) / 2.0 + float(video_pan_x or 0.0) * scaled_w
    y = (float(widget_h) - scaled_h) / 2.0 + float(video_pan_y or 0.0) * scaled_h
    return QRectF(x, y, scaled_w, scaled_h)


def widget_to_video_px(
    x_logical: float,
    y_logical: float,
    viewport: QRectF,
    video_w: float,
    video_h: float,
) -> tuple[float, float] | None:
    """Map logical widget coordinates into native video pixel coordinates, or None if outside."""
    vw, vh = viewport.width(), viewport.height()
    if vw <= 0 or vh <= 0 or video_w <= 0 or video_h <= 0:
        return None
    u = (float(x_logical) - viewport.x()) / vw
    v = (float(y_logical) - viewport.y()) / vh
    if not (0.0 <= u <= 1.0 and 0.0 <= v <= 1.0):
        return None
    vx = u * float(video_w)
    vy = v * float(video_h)
    if not (0.0 <= vx <= video_w and 0.0 <= vy <= video_h):
        return None
    return (vx, vy)


def video_to_widget_px(
    vx: float,
    vy: float,
    viewport: QRectF,
    video_w: float,
    video_h: float,
) -> QPointF:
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


class EmbeddedMPV:
    """
    libmpv player displayed in a VideoRenderWidget
    """

    def __new__(cls, video_widget, **kwargs):
        if cls is EmbeddedMPV:
            base_mpv = _mpv_module().MPV
            sub_cls = _embedded_mpv_cls_cache.get(base_mpv)
            if sub_cls is None:
                sub_cls = type("EmbeddedMPV", (EmbeddedMPV, base_mpv), {})
                _embedded_mpv_cls_cache[base_mpv] = sub_cls
            return object.__new__(sub_cls)
        return super().__new__(cls)

    def __init__(self, video_widget, **kwargs):
        # video-timing-offset=0: mpv sends the frames at their display time (see VideoRenderWidget.paintGL)
        super().__init__(vo="libmpv", video_timing_offset=0, **kwargs)
        self._video_widget = video_widget
        video_widget.set_player(self)

    def __setattr__(self, name, value):
        if name == "hwdec" and isinstance(value, str):
            value = HWDEC_COPY_BACK.get(value, value)
        super().__setattr__(name, value)

    def __getattr__(self, name):
        value = super().__getattr__(name)
        if name == "hwdec":
            # recent mpv versions return a list of hwdec APIs
            if isinstance(value, list):
                value = ",".join(value)
            # return the value of the BORIS preferences
            return next((k for k, v in HWDEC_COPY_BACK.items() if v == value), value)
        return value

    def command(self, name, *args, decoder=_UNSET, **kwargs):
        if decoder is _UNSET:
            decoder = _mpv_module().strict_decoder
        if name.replace("_", "-").startswith("screenshot"):
            # The render context can be required for the screenshot and works only in the GUI thread:
            # a synchronous command would block the GUI thread and mpv forever
            future = self.command_async(name, *args, decoder=decoder, **kwargs)
            return self._video_widget.process_render_work_until_done(future)
        return super().command(name, *args, decoder=decoder, **kwargs)


class VideoRenderWidget(QOpenGLWidget):
    """
    Widget displaying the video of a libmpv player with the mpv render API.

    The mouse clicks and the wheel events are sent to mpv, so that the mpv key bindings
    (player.on_key_press) work like with a native mpv window.
    """

    _forwards_mouse_to_mpv = True
    _mpv_update_signal = Signal()
    left_clicked_signal = Signal(int)
    geometric_click_signal = Signal(int, object)

    def __init__(self, parent=None, id_: int = 0):
        super().__init__(parent)
        self.id_ = id_
        self.player = None
        self._render_ctx = None
        self._proc_address_cb = None
        self._vid_to_restore = None
        self._wheel_angle = 0
        self._geometric_mode = False
        self._geometric_elements: list[dict] = []
        self._geometric_preview_points: list[tuple[float, float]] = []
        self._geometric_active_color = cfg.ACTIVE_MEASUREMENTS_COLOR
        self._geometric_passive_color = cfg.PASSIVE_MEASUREMENTS_COLOR
        self._geometric_active_frame: int | None = None
        self._geometric_preview_type = ""
        self._mpv_update_signal.connect(self._mpv_update, Qt.ConnectionType.QueuedConnection)
        _widgets.add(self)

    def set_geometric_mode(self, enabled: bool) -> None:
        self._geometric_mode = bool(enabled)
        if not self._geometric_mode:
            self.clear_geometric_overlay()
        else:
            self.update()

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
        self._geometric_active_color = active_color
        self._geometric_passive_color = passive_color
        self._geometric_active_frame = active_frame
        self._geometric_preview_type = preview_type
        self.update()

    def clear_geometric_overlay(self) -> None:
        self._geometric_elements = []
        self._geometric_preview_points = []
        self._geometric_active_frame = None
        self._geometric_preview_type = ""
        self.update()

    def _player_prop(self, name: str, default=None):
        if self.player is None:
            return default
        try:
            val = getattr(self.player, name)
            return default if val is None else val
        except (AttributeError, RuntimeError, SystemError, TypeError, ValueError):
            return default

    def video_viewport(self) -> tuple[QRectF, float, float]:
        video_w = float(self._player_prop("width", 0) or 0)
        video_h = float(self._player_prop("height", 0) or 0)
        osd_dims = self._player_prop("osd_dimensions")
        viewport = compute_video_viewport(
            float(self.width()),
            float(self.height()),
            float(self.devicePixelRatioF() or 1.0),
            video_w,
            video_h,
            osd_dims if isinstance(osd_dims, dict) else None,
            video_zoom=float(self._player_prop("video_zoom", 0.0) or 0.0),
            video_pan_x=float(self._player_prop("video_pan_x", 0.0) or 0.0),
            video_pan_y=float(self._player_prop("video_pan_y", 0.0) or 0.0),
        )
        return viewport, video_w, video_h

    def set_player(self, player) -> None:
        """
        set the mpv player (created with vo="libmpv") to display
        """
        self.player = player
        if self.isValid():
            self.makeCurrent()
            self._create_render_context()
            self.doneCurrent()

    def wait_until_ready(self, timeout: int = 5000) -> bool:
        """
        Wait until the widget has created its OpenGL context.
        mpv can not open the video of a media file before.

        Args:
            timeout (int): maximum waiting time in ms

        Returns:
            bool: True if the widget is ready to display the video
        """
        timer = QElapsedTimer()
        timer.start()
        while self._render_ctx is None and timer.elapsed() < timeout:
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents, 50)
        if self._render_ctx is None:
            logger.warning("The OpenGL context of the video widget is not available")
        return self._render_ctx is not None

    def release_render_context(self) -> None:
        """
        free the mpv render context. Must be done before terminating the mpv player
        """
        if self._render_ctx is None:
            return
        self.makeCurrent()
        self._free_render_context()
        self.doneCurrent()

    def _create_render_context(self) -> None:
        """
        create the mpv render context. The OpenGL context of the widget must be current
        """
        if self.player is None or self._render_ctx is not None:
            return
        logger.debug("Create mpv render context")
        mpv = _mpv_module()
        self._proc_address_cb = mpv.MpvGlGetProcAddressFn(_get_proc_address)
        display_params = _native_display_render_params()
        self._render_ctx = mpv.MpvRenderContext(
            self.player,
            "opengl",
            opengl_init_params={"get_proc_address": self._proc_address_cb},
            **display_params,
        )
        # called by a mpv thread
        self._render_ctx.update_cb = self._mpv_update_signal.emit

        self._restore_video_track()

    def _restore_video_track(self) -> None:
        """
        mpv disables the video track if it was loaded without render context
        or if the previous render context was freed
        """
        vid, self._vid_to_restore = self._vid_to_restore, None
        try:
            if vid is None:
                tracks = [t for t in (self.player.track_list or []) if t.get("type") == "video"]
                if tracks and not any(t.get("selected") for t in tracks):
                    vid = next((t["id"] for t in tracks if not t.get("albumart")), None)
            if vid is not None:
                logger.debug(f"Restore video track {vid}")
                self.player.vid = vid
        except Exception as e:
            logger.warning(f"Error restoring the video track: {e}")

    def _free_render_context(self) -> None:
        """
        free the mpv render context. The OpenGL context of the widget must be current
        """
        logger.debug("Free mpv render context")
        render_ctx, self._render_ctx = self._render_ctx, None
        try:
            render_ctx.free()
        finally:
            self._proc_address_cb = None

    def _context_about_to_be_destroyed(self) -> None:
        """
        the OpenGL context of the widget will be destroyed (e.g. the widget changed of window).
        A new one will be created and initializeGL called again.
        """
        if self._render_ctx is None:
            return
        try:
            vid = self.player.vid
            if vid not in (None, False, "no"):
                self._vid_to_restore = vid
        except Exception as e:
            logger.debug(f"Video track not available: {e}")
        self.release_render_context()

    def _can_paint(self) -> bool:
        """
        Qt does not repaint a widget that is not visible
        """
        window = self.window()
        handle = window.windowHandle()
        return self.isVisible() and not window.isMinimized() and handle is not None and handle.isExposed()

    def process_render_work_until_done(self, future, timeout: float = 10.0):
        """
        Do the work of the render context in the GUI thread until the mpv command is done

        Args:
            future (Future): future of an asynchronous mpv command
            timeout (float): maximum waiting time in seconds

        Returns:
            the result of the mpv command
        """
        deadline = time.monotonic() + timeout
        while not future.done():
            if time.monotonic() > deadline:
                future.cancel()
                raise TimeoutError("The mpv command was not completed")
            # the new frames are rendered at once because mpv can wait for them (e.g. screenshot after frame step)
            self._mpv_update(render_now=True)
            time.sleep(0.002)
        return future.result()

    def _mpv_update(self, render_now: bool = False) -> None:
        """
        mpv has a new frame to display or work to do on the render thread

        Args:
            render_now (bool): render the new frame at once instead of waiting for the next paint event
        """
        if self._render_ctx is None:
            return
        self.makeCurrent()
        try:
            new_frame = self._render_ctx.update()
            if new_frame and not self._can_paint():
                # consume the frame without drawing it: mpv waits for each frame to be rendered
                self._render_ctx.render(skip_rendering=True, block_for_target_time=False)
                new_frame = False
            elif new_frame and render_now:
                self._render()
        finally:
            self.doneCurrent()
        if new_frame:
            self.update()

    def initializeGL(self) -> None:
        self.context().aboutToBeDestroyed.connect(self._context_about_to_be_destroyed, Qt.ConnectionType.DirectConnection)
        self._create_render_context()

    def paintGL(self) -> None:
        if self._render_ctx is None:
            functions = self.context().functions()
            functions.glClearColor(0, 0, 0, 1)
            functions.glClear(GL_COLOR_BUFFER_BIT)
        else:
            self._render()
        if self._geometric_mode or self._geometric_elements or self._geometric_preview_points:
            viewport, video_w, video_h = self.video_viewport()
            painter = QPainter(self)
            try:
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

    def _render(self) -> None:
        """
        render the current frame in the framebuffer of the widget. The OpenGL context of the widget must be current
        """
        ratio = self.devicePixelRatioF()
        self._render_ctx.render(
            flip_y=True,
            # do not block the GUI thread until the display time of the frame (video-timing-offset is 0)
            block_for_target_time=False,
            opengl_fbo={
                "w": round(self.width() * ratio),
                "h": round(self.height() * ratio),
                "fbo": self.defaultFramebufferObject(),
            },
        )

    def _mpv_key_name(self, key: str, modifiers) -> str:
        """
        returns the mpv name of key with modifiers (e.g. Shift+MBTN_LEFT)
        """
        prefix = ""
        if modifiers & Qt.KeyboardModifier.ShiftModifier:
            prefix += "Shift+"
        # Qt reports the Command key as ControlModifier and the Control key as MetaModifier
        if modifiers & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier):
            prefix += "Ctrl+"
        if modifiers & Qt.KeyboardModifier.AltModifier:
            prefix += "Alt+"
        return prefix + key

    def _send_mouse_position(self, position) -> None:
        """
        update the mpv mouse-pos property (in widget coordinates)
        """
        self.player.command("mouse", int(position.x()), int(position.y()))

    def _send_mouse_button(self, event, suffix: str = "") -> None:
        button = {
            Qt.MouseButton.LeftButton: "MBTN_LEFT",
            Qt.MouseButton.RightButton: "MBTN_RIGHT",
            Qt.MouseButton.MiddleButton: "MBTN_MID",
        }.get(event.button())
        if self.player is None or button is None:
            event.ignore()
            return
        self._send_mouse_position(event.position())
        self.player.keypress(self._mpv_key_name(button + suffix, event.modifiers()))
        event.accept()

    def mousePressEvent(self, event) -> None:
        if self._geometric_mode:
            self.geometric_click_signal.emit(self.id_, event)
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self.left_clicked_signal.emit(self.id_)
        self._send_mouse_button(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if self._geometric_mode:
            self.geometric_click_signal.emit(self.id_, event)
            event.accept()
            return
        self._send_mouse_button(event, "_DBL")

    def wheelEvent(self, event) -> None:
        if self.player is None:
            event.ignore()
            return
        delta = event.angleDelta()
        angle = delta.y()
        if not angle and event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            # macOS changes the vertical scrolling in horizontal scrolling when Shift is pressed
            angle = delta.x()
        if not angle:
            event.ignore()
            return
        event.accept()

        # accumulate the small angles sent by trackpads and send one mpv wheel event by step
        if (angle > 0) != (self._wheel_angle > 0):
            self._wheel_angle = 0
        self._wheel_angle += angle
        steps = int(self._wheel_angle / WHEEL_STEP)
        if not steps:
            return
        self._wheel_angle -= steps * WHEEL_STEP

        self._send_mouse_position(event.position())
        key_name = self._mpv_key_name("WHEEL_UP" if steps > 0 else "WHEEL_DOWN", event.modifiers())
        for _ in range(abs(steps)):
            self.player.keypress(key_name)
