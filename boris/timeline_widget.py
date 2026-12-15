# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Interactive 60 FPS QPainter event timeline widget backed by EventStore."""

from __future__ import annotations

import math
import time
import weakref
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal as dec
from typing import Any

from PySide6.QtCore import QEvent, QLineF, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFontMetrics, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QScrollBar, QVBoxLayout, QWidget

from . import config as cfg
from . import event_store as event_store_mod
from . import theme

_RULER_H, _AUDIO_H, _BAR_H, _RIGHT_PAD, _HIT_TOL_PX, _MIN_TRACK_H, _SCROLL_W = 24, 32, 30, 8, 6.0, 18.0, 12
MIN_TRACK_H = _MIN_TRACK_H
_MIN_INTERVAL, _MAX_INTERVAL = 0.5, 86400.0 * 365.0
_NICE_STEPS = (0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0)
_ALIGN_L = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
_LaneKey = tuple[str, str, str]


@dataclass(slots=True)
class _DragState:
    orig_store: event_store_mod.EventStore
    orig_row: list[Any]
    lane: _LaneKey
    kind: str  # "point" | "state_start" | "state_stop"
    orig_time: dec
    preview_time: dec
    other_time: float | None = None


def _fmt_tick(seconds: float, step: float) -> str:
    sign, s = ("-" if seconds < 0 else ""), abs(seconds)
    if step < 1.0:
        return f"{sign}{s:.2f}s" if step < 0.1 else f"{sign}{s:.1f}s"
    h, rem = divmod(round(s), 3600)
    return f"{sign}{h}:{rem // 60:02d}:{rem % 60:02d}" if h else f"{sign}{rem // 60:02d}:{rem % 60:02d}"


def _nice_step(span: float, width_px: float) -> float:
    t = 0.0 if (span <= 0.0 or width_px <= 0.0) else span / max(1.0, width_px / 96.0)
    return 1.0 if t <= 0.0 else next((s for s in _NICE_STEPS if s >= t), math.ceil(t / 3600.0) * 3600.0)


def _rgba(col: QColor, alpha: int) -> QColor:
    return QColor(col.red(), col.green(), col.blue(), alpha)


def _diamond(cx: float, cy: float, r: float) -> QPolygonF:
    return QPolygonF([QPointF(cx, cy - r), QPointF(cx + r, cy), QPointF(cx, cy + r), QPointF(cx - r, cy)])


class TimelineWidget(QWidget):
    """Single-widget QPainter timeline with O(log N) visible-range queries and pixel binning."""

    sendEvent = Signal(QEvent)
    audioToggled = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Events plot")
        self.setMinimumSize(320, 140)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.interval, self.time_mem, self.cursor_color, self.observation_type, self.groupby = 60.0, -1.0, cfg.REALTIME_PLOT_CURSOR_COLOR, cfg.MEDIA, "behaviors"
        self.point_event_plot_duration, self.point_event_plot_color, self.behav_color = cfg.POINT_EVENT_PLOT_DURATION, cfg.POINT_EVENT_PLOT_COLOR, {}
        self._state_events_list, self._state_codes_set, self._events_list = [], frozenset(), []
        self._store = self._owned_store = self._store_listener = self._seek_cb = self._commit_edit_cb = None
        self._time_offset, self._current_time, self._view_start, self._view_end, self._follow_cursor = dec(0), 0.0, -30.0, 30.0, True
        self._audio_min = self._audio_max = self._audio_pyramid = self._audio_start_s = self._cache_key = self._drag_mode = self._drag_state = None
        self._audio_duration_s, self._audio_media_path, self._media_duration_s, self._last_drag_seek_ts = 0.0, "", 0.0, 0.0
        self._cached_lanes, self._cached_state_spans, self._cached_points, self._color_cache = [], {}, {}, {}
        self._pan_start_x = self._pan_orig_start = self._pan_orig_end = self._scroll_y = 0.0
        self._vscroll = QScrollBar(Qt.Orientation.Vertical, self)
        self._vscroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._vscroll.setVisible(False)
        self._vscroll.valueChanged.connect(self._on_vscroll)
        layout, bar, nf = QVBoxLayout(self), QHBoxLayout(), Qt.FocusPolicy.NoFocus
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(2)
        layout.addStretch(1)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(4)
        self.pb_mode = QPushButton("Include modifiers", self, clicked=self.change_mode, focusPolicy=nf)
        self.btn_zoom_full = QPushButton("Full", self, clicked=lambda: self.set_zoom_preset("full"), focusPolicy=nf, toolTip="Fit full timeline range")
        self.btn_zoom_15s = QPushButton("±15s", self, clicked=lambda: self.set_zoom_preset("15s"), focusPolicy=nf, toolTip="30 s window centered on playhead")
        self.btn_zoom_5s = QPushButton("±5s", self, clicked=lambda: self.set_zoom_preset("5s"), focusPolicy=nf, toolTip="10 s window centered on playhead")
        self.btn_audio = QPushButton("Audio", self, checkable=True, focusPolicy=nf, toolTip="Show or hide audio waveform strip")
        self.btn_audio.toggled.connect(self.audioToggled.emit)
        for w in (QLabel("Time interval", self), QPushButton("+", self, clicked=lambda: self.time_interval_changed(1), focusPolicy=nf), QPushButton("-", self, clicked=lambda: self.time_interval_changed(-1), focusPolicy=nf), self.btn_zoom_full, self.btn_zoom_15s, self.btn_zoom_5s, self.btn_audio, self.pb_mode):
            bar.addWidget(w)
        bar.addStretch(1)
        layout.addLayout(bar)
        self.installEventFilter(self)

    def _set_state_events(self, value: Sequence[str]) -> None:
        self._state_events_list = list(value)
        self._state_codes_set, self._cache_key = frozenset(self._state_events_list), None

    def _set_events_list(self, value: list[list[Any]]) -> None:
        if value is None:
            self._events_list = []
            return
        if self._store is not None and self._store.events is value:
            return
        if (existing := event_store_mod.lookup_store(value)) is not None:
            return self.set_event_store(existing, time_offset=self._time_offset, seek_cb=self._seek_cb, commit_edit_cb=self._commit_edit_cb)
        self._detach_store()
        self._events_list, self._cache_key = value, None

    state_events_list = property(lambda self: self._state_events_list, _set_state_events)
    events_list = property(lambda self: self._store.events if self._store is not None else self._events_list, _set_events_list)
    event_store = property(lambda self: self._store)
    time_offset = property(lambda self: self._time_offset)
    view_start = property(lambda self: self._view_start)
    view_end = property(lambda self: self._view_end)
    current_time = property(lambda self: self._current_time)

    def _cancel_drag(self) -> None:
        if self._drag_mode is not None:
            self._drag_mode = self._drag_state = None
            self._last_drag_seek_ts = 0.0
            self.unsetCursor()

    def _detach_store(self) -> None:
        self._cancel_drag()
        if self._store is not None and self._store_listener is not None:
            self._store.remove_listener(self._store_listener)
        self._store = self._store_listener = None
        if self._owned_store is not None:
            self._owned_store.detach()
            self._owned_store = None

    def set_event_store(
        self, store: event_store_mod.EventStore | None, *, time_offset: dec | float = dec(0),
        seek_cb: Callable[[dec], None] | None = None, commit_edit_cb: Callable[[int, dec], None] | None = None,
    ) -> None:
        """Bind widget to an EventStore with scrubbing and edit-commit callbacks."""
        self._detach_store()
        self._store, self._seek_cb, self._commit_edit_cb = store, seek_cb, commit_edit_cb
        self._time_offset = time_offset if isinstance(time_offset, dec) else dec(str(time_offset))
        self._events_list = [] if store is None else store.events
        if store is not None:
            self_ref = weakref.ref(self)

            def _on_store_change(_change: event_store_mod.EventChange) -> None:
                if (w := self_ref()) is not None:
                    w._cache_key = None
                    if w._drag_mode == "event" and (ds := w._drag_state) is not None and (w._store is not ds.orig_store or not any(r is ds.orig_row for r in ds.orig_store.events)):
                        w._cancel_drag()
                    w.update()

            self._store_listener = _on_store_change
            store.add_listener(_on_store_change)
        self._cache_key = None
        self.update()

    def set_audio_peaks(
        self, peaks_min: Sequence[float] | None, peaks_max: Sequence[float] | None, duration_s: float, media_path: str = "", *, start_time_s: float | None = None
    ) -> None:
        """Supply optional min/max audio peak arrays for the compact waveform strip."""
        valid = peaks_min is not None and peaks_max is not None and len(peaks_min) > 0 and len(peaks_max) > 0 and duration_s > 0.0
        self._audio_pyramid = None
        self._audio_min, self._audio_max = (peaks_min, peaks_max) if valid else (None, None)
        self._audio_duration_s, self._audio_media_path = (float(duration_s), media_path) if valid else (0.0, "")
        self._audio_start_s = float(start_time_s) if (valid and start_time_s is not None) else None
        self.update()

    def set_audio_pyramid(self, pyramid: Any | None, media_path: str = "", *, start_time_s: float | None = None) -> None:
        """Bind a multi-resolution AudioPeakPyramid for pixel-locked windowed waveform rendering."""
        self._audio_min, self._audio_max, self._audio_pyramid = None, None, pyramid
        self._audio_duration_s, self._audio_media_path = (float(getattr(pyramid, "duration_s", 0.0)), media_path) if pyramid is not None else (0.0, "")
        self._audio_start_s = float(start_time_s) if (pyramid is not None and start_time_s is not None) else None
        self.update()
    def set_media_duration(self, duration_s: float) -> None:
        self._media_duration_s = max(0.0, float(duration_s or 0.0))
    def set_zoom_preset(self, preset: str) -> None:
        """Apply a timeline zoom preset ('full', '15s', or '5s')."""
        if preset == "full":
            off, end = float(self._time_offset), float(self._time_offset) + self._media_duration_s
            if end <= off and (store := self._resolve_store()) is not None and (valid := [float(r[0]) for r in store.events if r and not dec(str(r[0])).is_nan()]):
                off, end = min(off, min(valid)), max(valid) + 1.0
            self.set_view_range(off, max(off + 1.0, end if end > off else off + max(60.0, self._current_time - off + 5.0)))
        elif preset in ("15s", "5s"):
            half = 15.0 if preset == "15s" else 5.0
            self.interval, self._follow_cursor, self._cache_key = half * 2.0, True, None
            self._view_start, self._view_end = self._current_time - half, self._current_time + half
            self.update()
    def _has_audio(self) -> bool:
        return self._audio_pyramid is not None or self._audio_min is not None

    def set_view_range(self, start: float, end: float) -> None:
        """Set explicit visible [start, end] display-time bounds (disables cursor auto-center)."""
        if end > start:
            self._view_start, self._view_end = float(start), float(end)
            self.interval, self._follow_cursor, self._cache_key = self._view_end - self._view_start, False, None
            self.update()

    def eventFilter(self, receiver: Any, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress:
            self.sendEvent.emit(event)
            return True
        return False

    def closeEvent(self, event: Any) -> None:
        self._detach_store()
        super().closeEvent(event)

    def change_mode(self) -> None:
        to_mods = self.groupby == "behaviors"
        self.groupby = "modifiers" if to_mods else "behaviors"
        self.pb_mode.setText("Show behaviors w/o modifiers" if to_mods else "Include modifiers")
        self._cache_key = None
        self.update()

    def time_interval_changed(self, action: int) -> None:
        if action == -1 and self.interval <= 5:
            return
        self.interval = max(_MIN_INTERVAL, min(_MAX_INTERVAL, self.interval + 5.0 * action))
        center = self._current_time if self._follow_cursor else 0.5 * (self._view_start + self._view_end)
        self._view_start, self._view_end, self._cache_key = center - 0.5 * self.interval, center + 0.5 * self.interval, None
        self.update()

    def plot_events(self, current_time: float, force_plot: bool = False) -> None:
        if math.isnan(current_time) or (not force_plot and current_time == self.time_mem):
            return
        self.time_mem = self._current_time = float(current_time)
        if self._follow_cursor:
            half = 0.5 * self.interval
            self._view_start, self._view_end = self._current_time - half, self._current_time + half
        self.update()

    def _on_vscroll(self, val: int) -> None:
        self._scroll_y = float(val)
        self.update()

    def _track_layout(self, th: float, n_lanes: int) -> tuple[float, float]:
        lane_h = max(_MIN_TRACK_H, th / n_lanes) if n_lanes else th
        max_scroll = max(0.0, n_lanes * lane_h - th)
        self._scroll_y = max(0.0, min(self._scroll_y, max_scroll))
        return lane_h, max_scroll

    def _sync_vscroll(self, ty0: float, th: float, max_scroll: float) -> None:
        overflow = max_scroll > 0.5
        if overflow:
            self._vscroll.blockSignals(True)
            self._vscroll.setRange(0, math.ceil(max_scroll))
            self._vscroll.setPageStep(max(1, int(th)))
            self._vscroll.setSingleStep(int(_MIN_TRACK_H))
            self._vscroll.setValue(round(self._scroll_y))
            self._vscroll.blockSignals(False)
            self._vscroll.setGeometry(max(0, self.width() - _SCROLL_W - 2), int(ty0), _SCROLL_W, max(1, int(th)))
        if self._vscroll.isVisible() != overflow:
            self._vscroll.setVisible(overflow)

    def _geometry_metrics(self) -> tuple[float, float, float, float, float, float]:
        w, plot_h = float(max(1, self.width())), float(max(_RULER_H + 16, self.height() - _BAR_H))
        lw, ty0 = min(180.0, max(96.0, w * 0.24)), float(_RULER_H + (_AUDIO_H if self._has_audio() else 0))
        th = max(1.0, plot_h - ty0)
        rpad = _RIGHT_PAD + (_SCROLL_W + 2.0 if (self._cached_lanes and len(self._cached_lanes) * _MIN_TRACK_H > th + 0.5) else 0.0)
        return lw, lw, max(1.0, w - rpad - lw), ty0, th, plot_h

    def time_to_x(self, t: float) -> float:
        _, x0, tw, _, _, _ = self._geometry_metrics()
        return x0 if (span := self._view_end - self._view_start) <= 0.0 else x0 + (t - self._view_start) * (tw / span)

    def x_to_time(self, x: float) -> float:
        _, x0, tw, _, _, _ = self._geometry_metrics()
        return self._view_start + (x - x0) * ((self._view_end - self._view_start) / tw)

    def _resolve_store(self) -> event_store_mod.EventStore | None:
        if self._store is not None:
            return self._store
        if not self._events_list:
            return None
        if (existing := event_store_mod.lookup_store(self._events_list)) is not None:
            return existing
        if self._owned_store is None or self._owned_store.events is not self._events_list:
            if self._owned_store is not None:
                self._owned_store.detach()
            self._owned_store = event_store_mod.EventStore(self._events_list, self.observation_type)
        return self._owned_store

    def _color_for_code(self, code: str, lane_idx: int = 0) -> QColor:
        raw = self.behav_color.get(code) or cfg.BEHAVIORS_PLOT_COLORS[zlib.crc32(code.encode("utf-8")) % len(cfg.BEHAVIORS_PLOT_COLORS)]
        if (color := self._color_cache.get(raw)) is None:
            color = self._color_cache[raw] = c if (c := theme.resolve_qt_color(raw)).isValid() else QColor("#3b82f6")
        return color

    def _ensure_visible_data(self, tracks_w: float) -> None:
        if (store := self._resolve_store()) is None or not store.events:
            self._cache_key, self._cached_lanes, self._cached_state_spans, self._cached_points = None, [], {}, {}
            return
        inc, open_end, mb = self.groupby == "modifiers", (self._current_time if self.observation_type == cfg.LIVE else self._view_end), min(200, max(1, int(tracks_w // 8)))
        key = (id(store), store.revision, self._view_start, self._view_end, inc, self._state_codes_set, open_end, mb)
        if key == self._cache_key:
            return
        spans = store.visible_state_spans(self._state_codes_set, self._view_start, self._view_end, include_modifiers=inc, open_end_time=open_end, max_bins=mb)
        points = store.visible_point_events(self._state_codes_set, self._view_start, self._view_end, include_modifiers=inc, max_bins=mb)
        self._cached_state_spans, self._cached_points, self._cached_lanes, self._cache_key = spans, points, sorted(spans.keys() | points.keys()), key

    def _quantize_drag_time(self, t_float: float) -> dec:
        return max(dec(f"{t_float:.3f}").quantize(dec("0.001")), min(dec("0.000"), self._time_offset))

    def _scrub_to_x(self, x: float) -> None:
        self._current_time = self.time_mem = self.x_to_time(x)
        self.update()
        if self._seek_cb is not None:
            self._seek_cb(max((dec(f"{self._current_time:.3f}") - self._time_offset).quantize(dec("0.001")), dec("0.000")))

    def _hit_test(self, x: float, y: float) -> _DragState | None:
        if self._commit_edit_cb is None or (store := self._resolve_store()) is None or not store.events:
            return None
        _, x0, tw, ty0, th, _ = self._geometry_metrics()
        if x < x0 or y < ty0 or y >= ty0 + th or (span := self._view_end - self._view_start) <= 0.0:
            return None
        self._ensure_visible_data(tw)
        lane_h, _ = self._track_layout(th, len(self._cached_lanes))
        if not self._cached_lanes or not (0 <= (lane_idx := int((y - ty0 + self._scroll_y) / lane_h)) < len(self._cached_lanes)):
            return None
        lane = self._cached_lanes[lane_idx]
        subj, code, mod = lane
        scale, best_dist, best_hit = tw / span, _HIT_TOL_PX + 0.001, None
        if lane in self._cached_state_spans:
            for s, e, is_unpaired in self._cached_state_spans[lane]:
                if (ds := abs(x - (x0 + (float(s) - self._view_start) * scale))) < best_dist:
                    best_dist, best_hit = ds, (s, "state_start", float(e))
                if not is_unpaired and (de := abs(x - (x0 + (float(e) - self._view_start) * scale))) < best_dist:
                    best_dist, best_hit = de, (e, "state_stop", float(s))
        elif lane in self._cached_points:
            for t in self._cached_points[lane]:
                if (dp := abs(x - (x0 + (float(t) - self._view_start) * scale))) < best_dist:
                    best_dist, best_hit = dp, (t, "point", None)
        if best_hit is None or (row_idx := store.find_row_index(best_hit[0], subj, code, mod if self.groupby == "modifiers" else None)) is None:
            return None
        orig_row = store.events[row_idx]
        orig = orig_row[cfg.EVENT_TIME_FIELD_IDX]
        orig_dec = orig if isinstance(orig, dec) else dec(str(orig)).quantize(dec("0.001"))
        return _DragState(store, orig_row, lane, best_hit[1], orig_dec, orig_dec, best_hit[2])

    def mousePressEvent(self, event: Any) -> None:
        x, y = float(event.position().x()), float(event.position().y())
        _, x0, _, _, _, plot_h = self._geometry_metrics()
        if y > plot_h:
            return super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.MiddleButton:
            self._drag_mode, self._pan_start_x, self._pan_orig_start, self._pan_orig_end, self._follow_cursor = "pan", x, self._view_start, self._view_end, False
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
        elif event.button() == Qt.MouseButton.LeftButton and x >= x0:
            if y >= _RULER_H and (hit := self._hit_test(x, y)) is not None:
                self._drag_mode, self._drag_state, self._last_drag_seek_ts = "event", hit, 0.0
                self.setCursor(Qt.CursorShape.SizeHorCursor)
                self.update()
            else:
                self._drag_mode = "scrub"
                self._scrub_to_x(x)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._drag_mode is None:
            return super().mouseMoveEvent(event)
        x = float(event.position().x())
        if self._drag_mode == "pan":
            dt = -(x - self._pan_start_x) * ((self._pan_orig_end - self._pan_orig_start) / self._geometry_metrics()[2])
            self._view_start, self._view_end = self._pan_orig_start + dt, self._pan_orig_end + dt
            self.update()
        elif self._drag_mode == "scrub":
            self._scrub_to_x(x)
        elif self._drag_mode == "event" and self._drag_state is not None:
            self._drag_state.preview_time = self._quantize_drag_time(self.x_to_time(x))
            now = time.monotonic()
            if self._seek_cb is not None and (now - self._last_drag_seek_ts) >= 0.04:
                self._last_drag_seek_ts = now
                self._seek_cb(max((self._drag_state.preview_time - self._time_offset).quantize(dec("0.001")), dec("0.000")))
            self.update()
        event.accept()

    def mouseReleaseEvent(self, event: Any) -> None:
        if self._drag_mode is None:
            return super().mouseReleaseEvent(event)
        mode, state = self._drag_mode, self._drag_state
        self._cancel_drag()
        if mode == "event" and state is not None and state.preview_time != state.orig_time and self._commit_edit_cb is not None and (store := self._resolve_store()) is state.orig_store and (live_idx := next((i for i, r in enumerate(store.events) if r is state.orig_row), None)) is not None:
            self._commit_edit_cb(live_idx, state.preview_time)
        self.update()
        event.accept()

    def wheelEvent(self, event: Any) -> None:
        dy, dx = event.angleDelta().y(), event.angleDelta().x()
        if (delta := dy if dy != 0 else dx) == 0:
            event.ignore()
            return
        steps, mods = delta / 120.0, event.modifiers()
        if bool(mods & Qt.KeyboardModifier.ShiftModifier) or (dy == 0 and dx != 0):
            shift = -0.15 * self.interval * steps
            self._view_start, self._view_end = self._view_start + shift, self._view_end + shift
            self._follow_cursor = False
        else:
            _, x0, tw, ty0, th, _ = self._geometry_metrics()
            self._ensure_visible_data(tw)
            _, max_scroll = self._track_layout(th, len(self._cached_lanes))
            if max_scroll > 0.5 and not bool(mods & Qt.KeyboardModifier.ControlModifier):
                self._scroll_y = max(0.0, min(max_scroll, self._scroll_y - steps * _MIN_TRACK_H * 2.0))
                self._sync_vscroll(ty0, th, max_scroll)
            else:
                ax = float(event.position().x())
                frac = 0.5 if ax < x0 else max(0.0, min(1.0, (ax - x0) / tw))
                anchor_t = self._view_start + frac * (self._view_end - self._view_start)
                self.interval = max(_MIN_INTERVAL, min(_MAX_INTERVAL, self.interval * (0.8**steps)))
                self._view_start, self._view_end = anchor_t - frac * self.interval, anchor_t + (1.0 - frac) * self.interval
                self._follow_cursor = False
        self.update()
        event.accept()

    def _paint_audio_strip(self, painter: QPainter, x0: float, tw: float) -> None:
        off = float(self._time_offset) if self._audio_start_s is None else self._audio_start_s
        y1, cy, half_h = float(_RULER_H + _AUDIO_H), float(_RULER_H) + 0.5 * _AUDIO_H, 0.44 * _AUDIO_H
        span, w_int, lines = self._view_end - self._view_start, max(1, int(tw)), []
        if self._audio_pyramid is not None and span > 0.0:
            times, mins, maxs = self._audio_pyramid.slice_window(self._view_start - off, self._view_end - off, width_px=w_int)
            n_pts = len(times)
            if n_pts > 0:
                scale, inv, step = tw / span, 1.0 / 32768.0, max(1, n_pts // (w_int * 2))
                for i in range(0, n_pts, step):
                    px = x0 + (float(times[i]) + off - self._view_start) * scale
                    if x0 <= px <= x0 + tw:
                        lines.append(QLineF(px, cy - max(-1.0, min(1.0, float(maxs[i]) * inv)) * half_h, px, cy - max(-1.0, min(1.0, float(mins[i]) * inv)) * half_h))
        else:
            p_min, p_max, dur = self._audio_min, self._audio_max, self._audio_duration_s
            if p_min is None or p_max is None or dur <= 0.0 or (n_peaks := min(len(p_min), len(p_max))) == 0:
                return
            for col in range(w_int):
                if 0.0 <= (t_local := self._view_start + (col + 0.5) * (span / w_int) - off) <= dur:
                    idx, px = min(n_peaks - 1, int(t_local / dur * n_peaks)), x0 + col
                    lines.append(QLineF(px, cy - max(-1.0, min(1.0, float(p_max[idx]))) * half_h, px, cy - max(-1.0, min(1.0, float(p_min[idx]))) * half_h))
        if lines:
            painter.setPen(QPen(theme.timeline_palette()["accent"], 1.0))
            painter.drawLines(lines)
        painter.setPen(QPen(theme.timeline_palette()["border"], 1.0))
        painter.drawLine(QLineF(0.0, y1, float(self.width()), y1))

    @staticmethod
    def _format_track_label(subj: str, code: str, mod: str, include_mods: bool) -> str:
        base = f"{subj} · {code}" if subj else code
        return f"{base} ({mod})" if (include_mods and mod) else base

    def paintEvent(self, _event: Any) -> None:
        painter, tp = QPainter(self), theme.timeline_palette()
        label_w, x0, tw, ty0, th, plot_h = self._geometry_metrics()
        self._ensure_visible_data(tw)
        lane_h, max_scroll = self._track_layout(th, len(self._cached_lanes))
        self._sync_vscroll(ty0, th, max_scroll)
        label_w, x0, tw, ty0, th, plot_h = self._geometry_metrics()
        width_f, v0, v1 = float(self.width()), self._view_start, self._view_end
        scale, x_right = (tw / span if (span := v1 - v0) > 0.0 else 1.0), x0 + tw
        mid_col, text_col, muted_col = tp["border"], tp["text"], tp["text_muted"]
        grid_pen = QPen(_rgba(mid_col, 90), 1.0)
        painter.fillRect(QRectF(0.0, 0.0, width_f, plot_h), tp["surface"])
        painter.fillRect(QRectF(0.0, 0.0, width_f, float(_RULER_H)), tp["bg"])
        step = _nice_step(span, tw)
        tick, guard, grid_lines, tick_lines = math.ceil(v0 / step) * step, 0, [], []
        painter.setPen(QPen(text_col, 1.0))
        while tick <= v1 + step * 0.001 and guard < 64:
            if x0 - 1.0 <= (tx := x0 + (tick - v0) * scale) <= x_right + 1.0:
                grid_lines.append(QLineF(tx, float(_RULER_H), tx, plot_h))
                tick_lines.append(QLineF(tx, float(_RULER_H - 5), tx, float(_RULER_H)))
                painter.drawText(QRectF(tx + 3.0, 2.0, 76.0, float(_RULER_H - 4)), _ALIGN_L, _fmt_tick(tick, step))
            tick, guard = tick + step, guard + 1
        if tick_lines:
            painter.drawLines(tick_lines)
        if grid_lines:
            painter.setPen(grid_pen)
            painter.drawLines(grid_lines)
        painter.setPen(QPen(mid_col, 1.0))
        painter.drawLine(QLineF(0.0, float(_RULER_H), width_f, float(_RULER_H)))
        if self._has_audio():
            self._paint_audio_strip(painter, x0, tw)
        if lanes := self._cached_lanes:
            fm, store, include_mods = QFontMetrics(painter.font()), self._resolve_store(), self.groupby == "modifiers"
            bar_h, alt_col, lane_lines, avail_lbl_w = max(4.0, min(26.0, lane_h * 0.65)), tp["surface_alt"], [], max(8.0, label_w - 20.0)
            painter.save()
            painter.setClipRect(QRectF(0.0, ty0, x_right, th))
            for idx, (subj, code, mod) in enumerate(lanes):
                ly = ty0 + idx * lane_h - self._scroll_y
                if ly + lane_h < ty0 or ly > ty0 + th:
                    continue
                if idx & 1:
                    painter.fillRect(QRectF(0.0, ly, x_right, lane_h), alt_col)
                lane_lines.append(QLineF(0.0, ly + lane_h, x_right, ly + lane_h))
                painter.fillRect(QRectF(4.0, ly + 0.5 * (lane_h - 8.0), 8.0, 8.0), self._color_for_code(code, idx))
                raw_label = self._format_track_label(subj, code, mod, include_mods)
                painter.setPen(text_col)
                painter.drawText(QRectF(16.0, ly, avail_lbl_w, lane_h), _ALIGN_L, fm.elidedText(raw_label, Qt.TextElideMode.ElideRight, int(avail_lbl_w)))
            painter.setPen(grid_pen)
            painter.drawLines(lane_lines)
            painter.restore()
            painter.save()
            painter.setClipRect(QRectF(x0, ty0, tw, th))
            for idx, lane in enumerate(lanes):
                ly = ty0 + idx * lane_h - self._scroll_y
                if ly + lane_h < ty0 or ly > ty0 + th:
                    continue
                cy, by, col = ly + 0.5 * lane_h, ly + 0.5 * (lane_h - bar_h), self._color_for_code(lane[1], idx)
                if (spans := self._cached_state_spans.get(lane)) is not None:
                    fill_col, dense, closed_rects, unpaired = _rgba(col, 215), len(spans) > 60, [], []
                    for s, e, is_unpaired in spans:
                        sx, ex = x0 + (float(s) - v0) * scale, x0 + (float(e) - v0) * scale
                        cx0, cx1 = max(x0, sx), min(x_right, ex)
                        if is_unpaired:
                            unpaired.append((sx, max(cx0 + 2.0, cx1)))
                        elif cx1 >= x0 and cx0 <= x_right:
                            rect = QRectF(cx0, by, (rw := max(1.5, cx1 - cx0)), bar_h)
                            if dense:
                                closed_rects.append(rect)
                            else:
                                painter.fillRect(rect, fill_col)
                                if rw >= 4.0:
                                    painter.setBrush(Qt.BrushStyle.NoBrush)
                                    painter.setPen(QPen(col.darker(130), 1.0))
                                    painter.drawRect(rect)
                                if rw >= 42.0 and bar_h >= 12.0:
                                    mod_txt = lane[2]
                                    if not mod_txt and store is not None and isinstance(s, dec) and len(spans) <= 40 and (r_idx := store.find_row_index(s, lane[0], lane[1])) is not None:
                                        mod_txt = str(store.events[r_idx][cfg.EVENT_MODIFIER_FIELD_IDX])
                                    if mod_txt:
                                        painter.setPen(QColor("#111111") if (0.299 * fill_col.red() + 0.587 * fill_col.green() + 0.114 * fill_col.blue()) > 155 else QColor("#ffffff"))
                                        painter.drawText(rect.adjusted(3.0, 0.0, -3.0, 0.0), _ALIGN_L, fm.elidedText(mod_txt, Qt.TextElideMode.ElideRight, int(rw - 6.0)))
                    if closed_rects:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(fill_col)
                        painter.drawRects(closed_rects)
                    for sx, ux1 in unpaired:
                        urect = QRectF((ux0 := max(x0, sx)), by, max(4.0, ux1 - ux0), bar_h)
                        painter.fillRect(urect, _rgba(col, 60))
                        painter.fillRect(urect, QBrush(col, Qt.BrushStyle.BDiagPattern))
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        painter.setPen(QPen(col.darker(140), 1.0, Qt.PenStyle.DashLine))
                        painter.drawRect(urect)
                        if x0 - 4.0 <= sx <= x_right + 4.0:
                            painter.setPen(Qt.PenStyle.NoPen)
                            painter.setBrush(QColor("#f59e0b"))
                            painter.drawPolygon(_diamond(sx, cy, 5.0))
                if pts := self._cached_points.get(lane):
                    if len(pts) > 60:
                        rects, rx0, rx1 = [], -1.0, -1.0
                        for t in pts:
                            if x0 <= (px := x0 + (float(t) - v0) * scale) <= x_right:
                                if rx0 >= 0.0 and px <= rx1 + 9.0:
                                    rx1 = px + 1.5
                                else:
                                    if rx0 >= 0.0:
                                        rects.append(QRectF(rx0, by, rx1 - rx0, bar_h))
                                    rx0, rx1 = px, px + 1.5
                        if rx0 >= 0.0:
                            rects.append(QRectF(rx0, by, rx1 - rx0, bar_h))
                        if rects:
                            painter.setPen(Qt.PenStyle.NoPen)
                            painter.setBrush(col)
                            painter.drawRects(rects)
                    else:
                        pt_outline = text_col if self.point_event_plot_color == cfg.POINT_EVENT_PLOT_COLOR else QColor(self.point_event_plot_color)
                        stem_pen, outline_pen, r = QPen(col, 1.0), QPen(pt_outline, 1.0), min(4.5, 0.35 * bar_h)
                        for t in pts:
                            if x0 - r <= (px := x0 + (float(t) - v0) * scale) <= x_right + r:
                                painter.setPen(stem_pen)
                                painter.drawLine(QLineF(px, by, px, by + bar_h))
                                painter.setPen(outline_pen)
                                painter.setBrush(col)
                                painter.drawPolygon(_diamond(px, cy, r))
            painter.restore()
        else:
            painter.setPen(muted_col)
            painter.drawText(QRectF(x0, ty0, tw, th), Qt.AlignmentFlag.AlignCenter, "No events")
        painter.setPen(QPen(mid_col, 1.0))
        painter.drawLine(QLineF(label_w, 0.0, label_w, plot_h))
        if self._drag_mode == "event" and (ds := self._drag_state) is not None:
            px, accent = x0 + (float(ds.preview_time) - v0) * scale, tp["accent"]
            if ds.lane in lanes and ds.other_time is not None:
                bar_h = max(4.0, min(26.0, lane_h * 0.65))
                by, ox = ty0 + lanes.index(ds.lane) * lane_h - self._scroll_y + 0.5 * (lane_h - bar_h), x0 + (ds.other_time - v0) * scale
                painter.save()
                painter.setClipRect(QRectF(x0, ty0, tw, th))
                painter.fillRect(QRectF(max(x0, min(px, ox)), by, max(2.0, min(x_right, max(px, ox)) - max(x0, min(px, ox))), bar_h), _rgba(accent, 90))
                painter.restore()
            painter.setPen(QPen(accent, 2.0, Qt.PenStyle.DashLine))
            painter.drawLine(QLineF(px, float(_RULER_H), px, plot_h))
            bx = max(x0, min(width_f - 76.0, px - 36.0))
            painter.fillRect(QRectF(bx, 2.0, 72.0, float(_RULER_H - 4)), accent)
            painter.setPen(tp["accent_fg"])
            painter.drawText(QRectF(bx, 2.0, 72.0, float(_RULER_H - 4)), Qt.AlignmentFlag.AlignCenter, f"{ds.preview_time:.3f}s")
        if x0 <= (cx := x0 + (self._current_time - v0) * scale) <= x_right:
            cur_col = c if (c := QColor(self.cursor_color)).isValid() else QColor("red")
            painter.setPen(QPen(cur_col, 2.0))
            painter.drawLine(QLineF(cx, 0.0, cx, plot_h))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(cur_col)
            painter.drawPolygon(QPolygonF([QPointF(cx - 5.0, 0.0), QPointF(cx + 5.0, 0.0), QPointF(cx, 8.0)]))
        painter.end()
