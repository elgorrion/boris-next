"""Interactive 60 FPS QPainter event timeline widget backed by EventStore."""

from __future__ import annotations

import math
import weakref
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal as dec
from typing import Any

from PySide6.QtCore import QEvent, QLineF, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFontMetrics, QPainter, QPalette, QPen, QPolygonF
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from . import config as cfg
from . import event_store as event_store_mod

_RULER_H, _AUDIO_H, _BAR_H, _RIGHT_PAD, _HIT_TOL_PX = 24, 32, 30, 8, 6.0
_MIN_INTERVAL, _MAX_INTERVAL = 0.5, 86400.0 * 365.0
_NICE_STEPS = (0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0)
_ALIGN_L = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
_LaneKey = tuple[str, str, str]


@dataclass(slots=True)
class _DragState:
    row_idx: int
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
    m, sec = divmod(rem, 60)
    return f"{sign}{h}:{m:02d}:{sec:02d}" if h else f"{sign}{m:02d}:{sec:02d}"


def _nice_step(span: float, width_px: float) -> float:
    if span <= 0.0 or width_px <= 0.0:
        return 1.0
    target = span / max(1.0, width_px / 96.0)
    return next((s for s in _NICE_STEPS if s >= target), math.ceil(target / 3600.0) * 3600.0)


def _rgba(col: QColor, alpha: int) -> QColor:
    return QColor(col.red(), col.green(), col.blue(), alpha)


def _contrast_text(bg: QColor) -> QColor:
    return QColor("#111111") if (0.299 * bg.red() + 0.587 * bg.green() + 0.114 * bg.blue()) > 155 else QColor("#ffffff")


def _diamond(cx: float, cy: float, r: float) -> QPolygonF:
    return QPolygonF([QPointF(cx, cy - r), QPointF(cx + r, cy), QPointF(cx, cy + r), QPointF(cx - r, cy)])


class TimelineWidget(QWidget):
    """Single-widget QPainter timeline with O(log N) visible-range queries and pixel binning."""

    sendEvent = Signal(QEvent)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Events plot")
        self.setMinimumSize(320, 140)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.interval, self.time_mem = 60.0, -1.0
        self.cursor_color, self.observation_type, self.groupby = cfg.REALTIME_PLOT_CURSOR_COLOR, cfg.MEDIA, "behaviors"
        self.point_event_plot_duration, self.point_event_plot_color = cfg.POINT_EVENT_PLOT_DURATION, cfg.POINT_EVENT_PLOT_COLOR
        self.behav_color: dict[str, str] = {}

        self._state_events_list: list[str] = []
        self._state_codes_set: frozenset[str] = frozenset()
        self._events_list: list[list[Any]] = []
        self._store: event_store_mod.EventStore | None = None
        self._owned_store: event_store_mod.EventStore | None = None
        self._store_listener: event_store_mod.EventListener | None = None
        self._time_offset: dec = dec(0)
        self._seek_cb: Callable[[dec], None] | None = None
        self._commit_edit_cb: Callable[[int, dec], None] | None = None
        self._current_time, self._view_start, self._view_end, self._follow_cursor = 0.0, -30.0, 30.0, True
        self._audio_min: Sequence[float] | None = None
        self._audio_max: Sequence[float] | None = None
        self._audio_duration_s, self._audio_media_path = 0.0, ""
        self._cache_key: tuple[Any, ...] | None = None
        self._cached_lanes: list[_LaneKey] = []
        self._cached_state_spans: dict[_LaneKey, list[tuple[Any, Any, bool]]] = {}
        self._cached_points: dict[_LaneKey, list[Any]] = {}
        self._color_cache: dict[str, QColor] = {}
        self._drag_mode: str | None = None
        self._drag_state: _DragState | None = None
        self._pan_start_x = self._pan_orig_start = self._pan_orig_end = 0.0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(2)
        layout.addStretch(1)
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(4)
        nf = Qt.FocusPolicy.NoFocus
        bar.addWidget(QLabel("Time interval", self))
        bar.addWidget(QPushButton("+", self, clicked=lambda: self.time_interval_changed(1), focusPolicy=nf))
        bar.addWidget(QPushButton("-", self, clicked=lambda: self.time_interval_changed(-1), focusPolicy=nf))
        self.pb_mode = QPushButton("Include modifiers", self, clicked=self.change_mode, focusPolicy=nf)
        bar.addWidget(self.pb_mode)
        bar.addStretch(1)
        layout.addLayout(bar)
        self.installEventFilter(self)

    @property
    def state_events_list(self) -> list[str]:
        return self._state_events_list

    @state_events_list.setter
    def state_events_list(self, value: Sequence[str]) -> None:
        self._state_events_list = list(value)
        self._state_codes_set, self._cache_key = frozenset(self._state_events_list), None

    @property
    def events_list(self) -> list[list[Any]]:
        return self._store.events if self._store is not None else self._events_list

    @events_list.setter
    def events_list(self, value: list[list[Any]]) -> None:
        if value is None:
            self._events_list = []
            return
        if self._store is not None and self._store.events is value:
            return
        if (existing := event_store_mod.lookup_store(value)) is not None:
            self.set_event_store(existing, time_offset=self._time_offset, seek_cb=self._seek_cb, commit_edit_cb=self._commit_edit_cb)
            return
        self._detach_store()
        self._events_list, self._cache_key = value, None

    event_store = property(lambda self: self._store)
    time_offset = property(lambda self: self._time_offset)
    view_start = property(lambda self: self._view_start)
    view_end = property(lambda self: self._view_end)
    current_time = property(lambda self: self._current_time)

    def _detach_store(self) -> None:
        if self._store is not None and self._store_listener is not None:
            self._store.remove_listener(self._store_listener)
        self._store = self._store_listener = None
        if self._owned_store is not None:
            self._owned_store.detach()
            self._owned_store = None

    def set_event_store(
        self,
        store: event_store_mod.EventStore | None,
        *,
        time_offset: dec | float = dec(0),
        seek_cb: Callable[[dec], None] | None = None,
        commit_edit_cb: Callable[[int, dec], None] | None = None,
    ) -> None:
        """Bind widget to an EventStore with scrubbing and edit-commit callbacks."""
        self._detach_store()
        self._store = store
        self._time_offset = time_offset if isinstance(time_offset, dec) else dec(str(time_offset))
        self._seek_cb, self._commit_edit_cb = seek_cb, commit_edit_cb
        self._events_list = [] if store is None else store.events
        if store is not None:
            self_ref = weakref.ref(self)

            def _on_store_change(_change: event_store_mod.EventChange) -> None:
                if (widget := self_ref()) is not None:
                    widget._cache_key = None
                    widget.update()

            self._store_listener = _on_store_change
            store.add_listener(_on_store_change)
        self._cache_key = None
        self.update()

    def set_audio_peaks(
        self, peaks_min: Sequence[float] | None, peaks_max: Sequence[float] | None, duration_s: float, media_path: str = ""
    ) -> None:
        """Supply optional min/max audio peak arrays for the compact waveform strip."""
        valid = peaks_min is not None and peaks_max is not None and len(peaks_min) > 0 and len(peaks_max) > 0 and duration_s > 0.0
        self._audio_min, self._audio_max = (peaks_min, peaks_max) if valid else (None, None)
        self._audio_duration_s, self._audio_media_path = (float(duration_s), media_path) if valid else (0.0, "")
        self.update()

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

    def _geometry_metrics(self) -> tuple[float, float, float, float, float, float]:
        w, plot_h = float(max(1, self.width())), float(max(_RULER_H + 16, self.height() - _BAR_H))
        label_w = min(150.0, max(64.0, w * 0.2))
        ty0 = float(_RULER_H + (_AUDIO_H if self._audio_min is not None else 0))
        return label_w, label_w, max(1.0, w - _RIGHT_PAD - label_w), ty0, max(1.0, plot_h - ty0), plot_h

    def time_to_x(self, t: float) -> float:
        _, x0, tw, _, _, _ = self._geometry_metrics()
        span = self._view_end - self._view_start
        return x0 if span <= 0.0 else x0 + (t - self._view_start) * (tw / span)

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

    def _color_for_code(self, code: str, lane_idx: int) -> QColor:
        raw = self.behav_color.get(code) or cfg.BEHAVIORS_PLOT_COLORS[lane_idx % len(cfg.BEHAVIORS_PLOT_COLORS)]
        if (color := self._color_cache.get(raw)) is None:
            c = QColor(raw)
            color = self._color_cache[raw] = c if c.isValid() else QColor("#3b82f6")
        return color

    def _ensure_visible_data(self, tracks_w: float) -> None:
        store = self._resolve_store()
        if store is None or not store.events:
            self._cache_key, self._cached_lanes, self._cached_state_spans, self._cached_points = None, [], {}, {}
            return
        include_mods = self.groupby == "modifiers"
        open_end = self._current_time if self.observation_type == cfg.LIVE else self._view_end
        max_bins = min(200, max(1, int(tracks_w // 8)))
        key = (id(store), store.revision, self._view_start, self._view_end, include_mods, self._state_codes_set, open_end, max_bins)
        if key == self._cache_key:
            return
        spans = store.visible_state_spans(
            self._state_codes_set, self._view_start, self._view_end, include_modifiers=include_mods, open_end_time=open_end, max_bins=max_bins
        )
        points = store.visible_point_events(self._state_codes_set, self._view_start, self._view_end, include_modifiers=include_mods, max_bins=max_bins)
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
        if not self._cached_lanes or not (0 <= (lane_idx := int((y - ty0) / (th / len(self._cached_lanes)))) < len(self._cached_lanes)):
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
        orig = store.events[row_idx][cfg.EVENT_TIME_FIELD_IDX]
        orig_dec = orig if isinstance(orig, dec) else dec(str(orig)).quantize(dec("0.001"))
        return _DragState(row_idx, lane, best_hit[1], orig_dec, orig_dec, best_hit[2])

    def mousePressEvent(self, event: Any) -> None:
        x, y = float(event.position().x()), float(event.position().y())
        _, x0, _, _, _, plot_h = self._geometry_metrics()
        if y > plot_h:
            super().mousePressEvent(event)
            return
        if event.button() == Qt.MouseButton.MiddleButton:
            self._drag_mode, self._pan_start_x, self._pan_orig_start, self._pan_orig_end = "pan", x, self._view_start, self._view_end
            self._follow_cursor = False
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
        elif event.button() == Qt.MouseButton.LeftButton and x >= x0:
            if y >= _RULER_H and (hit := self._hit_test(x, y)) is not None:
                self._drag_mode, self._drag_state = "event", hit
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
            super().mouseMoveEvent(event)
            return
        x = float(event.position().x())
        if self._drag_mode == "pan":
            _, _, tw, _, _, _ = self._geometry_metrics()
            dt = -(x - self._pan_start_x) * ((self._pan_orig_end - self._pan_orig_start) / tw)
            self._view_start, self._view_end = self._pan_orig_start + dt, self._pan_orig_end + dt
            self.update()
        elif self._drag_mode == "scrub":
            self._scrub_to_x(x)
        elif self._drag_mode == "event" and self._drag_state is not None:
            self._drag_state.preview_time = self._quantize_drag_time(self.x_to_time(x))
            self.update()
        event.accept()

    def mouseReleaseEvent(self, event: Any) -> None:
        if self._drag_mode is None:
            super().mouseReleaseEvent(event)
            return
        mode, state = self._drag_mode, self._drag_state
        self._drag_mode = self._drag_state = None
        self.unsetCursor()
        if mode == "event" and state is not None and state.preview_time != state.orig_time and self._commit_edit_cb is not None:
            self._commit_edit_cb(state.row_idx, state.preview_time)
        self.update()
        event.accept()

    def wheelEvent(self, event: Any) -> None:
        dy, dx = event.angleDelta().y(), event.angleDelta().x()
        if (delta := dy if dy != 0 else dx) == 0:
            event.ignore()
            return
        steps = delta / 120.0
        if bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier) or (dy == 0 and dx != 0):
            shift = -0.15 * self.interval * steps
            self._view_start, self._view_end = self._view_start + shift, self._view_end + shift
        else:
            _, x0, tw, _, _, _ = self._geometry_metrics()
            ax = float(event.position().x())
            frac = 0.5 if ax < x0 else max(0.0, min(1.0, (ax - x0) / tw))
            anchor_t = self._view_start + frac * (self._view_end - self._view_start)
            self.interval = max(_MIN_INTERVAL, min(_MAX_INTERVAL, self.interval * (0.8**steps)))
            self._view_start, self._view_end = anchor_t - frac * self.interval, anchor_t + (1.0 - frac) * self.interval
        self._follow_cursor = False
        self.update()
        event.accept()

    def _paint_audio_strip(self, painter: QPainter, x0: float, tw: float) -> None:
        p_min, p_max, dur = self._audio_min, self._audio_max, self._audio_duration_s
        if p_min is None or p_max is None or dur <= 0.0 or (n_peaks := min(len(p_min), len(p_max))) == 0:
            return
        y1, cy, half_h, off = float(_RULER_H + _AUDIO_H), float(_RULER_H) + 0.5 * _AUDIO_H, 0.44 * _AUDIO_H, float(self._time_offset)
        span, w_int, lines = self._view_end - self._view_start, max(1, int(tw)), []
        for col in range(w_int):
            if 0.0 <= (t_local := self._view_start + (col + 0.5) * (span / w_int) - off) <= dur:
                idx, px = min(n_peaks - 1, int(t_local / dur * n_peaks)), x0 + col
                lines.append(QLineF(px, cy - max(-1.0, min(1.0, float(p_max[idx]))) * half_h, px, cy - max(-1.0, min(1.0, float(p_min[idx]))) * half_h))
        if lines:
            painter.setPen(QPen(QColor("#3b82f6"), 1.0))
            painter.drawLines(lines)
        painter.setPen(QPen(self.palette().color(QPalette.ColorRole.Mid), 1.0))
        painter.drawLine(QLineF(0.0, y1, float(self.width()), y1))

    def paintEvent(self, _event: Any) -> None:
        painter, pal = QPainter(self), self.palette()
        label_w, x0, tw, ty0, th, plot_h = self._geometry_metrics()
        width_f, v0, v1 = float(self.width()), self._view_start, self._view_end
        span = v1 - v0
        scale, x_right = (tw / span if span > 0.0 else 1.0), x0 + tw
        mid_col, text_col = pal.color(QPalette.ColorRole.Mid), pal.color(QPalette.ColorRole.Text)
        grid_pen, tick_pen = QPen(_rgba(mid_col, 60), 1.0), QPen(text_col, 1.0)

        painter.fillRect(QRectF(0.0, 0.0, width_f, plot_h), pal.color(QPalette.ColorRole.Base))
        painter.fillRect(QRectF(0.0, 0.0, width_f, float(_RULER_H)), pal.color(QPalette.ColorRole.Window))

        step = _nice_step(span, tw)
        tick, guard, grid_lines, tick_lines = math.ceil(v0 / step) * step, 0, [], []
        painter.setPen(tick_pen)
        while tick <= v1 + step * 0.001 and guard < 64:
            if x0 - 1.0 <= (tx := x0 + (tick - v0) * scale) <= x_right + 1.0:
                grid_lines.append(QLineF(tx, float(_RULER_H), tx, plot_h))
                tick_lines.append(QLineF(tx, float(_RULER_H - 5), tx, float(_RULER_H)))
                painter.drawText(QRectF(tx + 3.0, 2.0, 76.0, float(_RULER_H - 4)), _ALIGN_L, _fmt_tick(tick, step))
            tick += step
            guard += 1
        if tick_lines:
            painter.drawLines(tick_lines)
        if grid_lines:
            painter.setPen(grid_pen)
            painter.drawLines(grid_lines)
        painter.setPen(QPen(mid_col, 1.0))
        painter.drawLine(QLineF(0.0, float(_RULER_H), width_f, float(_RULER_H)))
        if self._audio_min is not None:
            self._paint_audio_strip(painter, x0, tw)

        self._ensure_visible_data(tw)
        lanes = self._cached_lanes
        if lanes:
            lane_h, fm, store, include_mods = th / len(lanes), QFontMetrics(painter.font()), self._resolve_store(), self.groupby == "modifiers"
            bar_h, alt_col = max(4.0, min(26.0, lane_h * 0.65)), pal.color(QPalette.ColorRole.AlternateBase)
            lane_lines = []
            for idx, (subj, code, mod) in enumerate(lanes):
                ly = ty0 + idx * lane_h
                if idx & 1:
                    painter.fillRect(QRectF(0.0, ly, width_f, lane_h), alt_col)
                lane_lines.append(QLineF(0.0, ly + lane_h, width_f, ly + lane_h))
                painter.fillRect(QRectF(4.0, ly + 0.5 * (lane_h - 8.0), 8.0, 8.0), self._color_for_code(code, idx))
                raw_label = f"{subj or 'No focal'} - {code} ({mod})" if include_mods else f"{subj or 'No focal'} - {code}"
                painter.setPen(text_col)
                painter.drawText(QRectF(16.0, ly, label_w - 18.0, lane_h), _ALIGN_L, fm.elidedText(raw_label, Qt.TextElideMode.ElideRight, int(label_w - 18.0)))
            if lane_lines:
                painter.setPen(grid_pen)
                painter.drawLines(lane_lines)

            painter.save()
            painter.setClipRect(QRectF(x0, ty0, tw, th))
            for idx, lane in enumerate(lanes):
                ly = ty0 + idx * lane_h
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
                                    painter.setPen(QPen(col.darker(130), 1.0))
                                    painter.drawRect(rect)
                                if rw >= 42.0 and bar_h >= 12.0:
                                    mod_txt = lane[2]
                                    if not mod_txt and store is not None and isinstance(s, dec) and len(spans) <= 40 and (r_idx := store.find_row_index(s, lane[0], lane[1])) is not None:
                                        mod_txt = str(store.events[r_idx][cfg.EVENT_MODIFIER_FIELD_IDX])
                                    if mod_txt:
                                        painter.setPen(_contrast_text(fill_col))
                                        painter.drawText(rect.adjusted(3.0, 0.0, -3.0, 0.0), _ALIGN_L, fm.elidedText(mod_txt, Qt.TextElideMode.ElideRight, int(rw - 6.0)))
                    if closed_rects:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(fill_col)
                        painter.drawRects(closed_rects)
                    for sx, ux1 in unpaired:
                        urect = QRectF((ux0 := max(x0, sx)), by, max(4.0, ux1 - ux0), bar_h)
                        painter.fillRect(urect, _rgba(col, 60))
                        painter.fillRect(urect, QBrush(col, Qt.BrushStyle.BDiagPattern))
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
                        stem_pen, outline_pen, r = QPen(col, 1.0), QPen(QColor(self.point_event_plot_color), 1.0), min(4.5, 0.35 * bar_h)
                        for t in pts:
                            if x0 - r <= (px := x0 + (float(t) - v0) * scale) <= x_right + r:
                                painter.setPen(stem_pen)
                                painter.drawLine(QLineF(px, by, px, by + bar_h))
                                painter.setPen(outline_pen)
                                painter.setBrush(col)
                                painter.drawPolygon(_diamond(px, cy, r))
            painter.restore()
        else:
            painter.setPen(mid_col)
            painter.drawText(QRectF(x0, ty0, tw, th), Qt.AlignmentFlag.AlignCenter, "No events")

        painter.setPen(QPen(mid_col, 1.0))
        painter.drawLine(QLineF(label_w, 0.0, label_w, plot_h))

        if self._drag_mode == "event" and (ds := self._drag_state) is not None:
            px, accent = x0 + (float(ds.preview_time) - v0) * scale, QColor("#f97316")
            if ds.lane in lanes and ds.other_time is not None:
                lane_h = th / len(lanes)
                bar_h = max(4.0, min(26.0, lane_h * 0.65))
                by, ox = ty0 + lanes.index(ds.lane) * lane_h + 0.5 * (lane_h - bar_h), x0 + (ds.other_time - v0) * scale
                painter.fillRect(QRectF(max(x0, min(px, ox)), by, max(2.0, min(x_right, max(px, ox)) - max(x0, min(px, ox))), bar_h), _rgba(accent, 90))
            painter.setPen(QPen(accent, 2.0, Qt.PenStyle.DashLine))
            painter.drawLine(QLineF(px, float(_RULER_H), px, plot_h))
            bx = max(x0, min(width_f - 76.0, px - 36.0))
            painter.fillRect(QRectF(bx, 2.0, 72.0, float(_RULER_H - 4)), accent)
            painter.setPen(QColor("#ffffff"))
            painter.drawText(QRectF(bx, 2.0, 72.0, float(_RULER_H - 4)), Qt.AlignmentFlag.AlignCenter, f"{ds.preview_time:.3f}s")

        if x0 <= (cx := x0 + (self._current_time - v0) * scale) <= x_right:
            cur_col = c if (c := QColor(self.cursor_color)).isValid() else QColor("red")
            painter.setPen(QPen(cur_col, 2.0))
            painter.drawLine(QLineF(cx, 0.0, cx, plot_h))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(cur_col)
            painter.drawPolygon(QPolygonF([QPointF(cx - 5.0, 0.0), QPointF(cx + 5.0, 0.0), QPointF(cx, 8.0)]))
        painter.end()
