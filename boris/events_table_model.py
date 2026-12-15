# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Persistent incremental Qt table model and filter proxy backed by EventStore."""

from __future__ import annotations

import weakref
from collections.abc import Callable, Iterable, Iterator, Sequence
from decimal import Decimal as dec
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt
from PySide6.QtGui import QBrush, QColor

from . import config as cfg
from . import event_store as event_store_mod
from . import theme
from . import utilities as util

_DISPLAY_ROLE, _FONT_ROLE, _BG_ROLE, _FG_ROLE, _DECO_ROLE = (
    Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.FontRole, Qt.ItemDataRole.BackgroundRole, Qt.ItemDataRole.ForegroundRole, Qt.ItemDataRole.DecorationRole,
)
_DISPLAY_ROLES, _STATE_ROLES = [_DISPLAY_ROLE], [_DISPLAY_ROLE, _BG_ROLE, _FG_ROLE]
_HORIZONTAL = Qt.Orientation.Horizontal
_VERTICAL = Qt.Orientation.Vertical
_INVALID_INDEX = QModelIndex()
_ROW_FILTER_DIRECTION = QSortFilterProxyModel.Direction.Rows
_TIME_IDX = cfg.EVENT_TIME_FIELD_IDX
_SUBJ_IDX = cfg.EVENT_SUBJECT_FIELD_IDX
_CODE_IDX = cfg.EVENT_BEHAVIOR_FIELD_IDX
_MOD_IDX = cfg.EVENT_MODIFIER_FIELD_IDX
_COMM_IDX = cfg.EVENT_COMMENT_FIELD_IDX


class EventsTableModel(QAbstractTableModel):
    """Persistent authoritative table model subscribed to EventStore mutations."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._store: event_store_mod.EventStore | None = None
        self._events: list[list[Any]] = []
        self._before_listener: Callable[[str, tuple[int, ...]], None] | None = None
        self._after_listener: event_store_mod.EventListener | None = None
        self._header: list[str] = []
        self._col_count, self._time_format, self._observation_type = 0, cfg.HHMMSS, cfg.LIVE
        self._state_codes: frozenset[str] = frozenset()
        self._col_map: tuple[int | None, ...] = ()
        self._type_col = self._frame_col = self._image_path_col = self._code_col = self._mod_col = self._frame_idx = self._synced_revision = self._fallback_rev = -1
        self._is_media, self._mask_image_paths, self._paired_time_display, self._pending_op, self._fallback_states = False, False, False, "", []
        self._behavior_colors: dict[str, QColor] = {}
        self._proxy_ref: weakref.ReferenceType[EventsFilterProxyModel] | None = None

    def _proxy(self) -> EventsFilterProxyModel | None:
        return None if self._proxy_ref is None else self._proxy_ref()

    def _configure_schema(self, header: Sequence[str], observation_type: str) -> None:
        self._header = list(header)
        self._col_count = len(self._header)
        self._observation_type = observation_type
        fields = cfg.TW_EVENTS_FIELDS[observation_type]
        pj_fields = cfg.PJ_OBS_FIELDS[observation_type]
        self._col_map = tuple(None if f == "type" else pj_fields[f] for f in fields)
        self._type_col = fields.index("type") if "type" in fields else -1
        self._frame_col = fields.index(cfg.FRAME_INDEX) if cfg.FRAME_INDEX in fields else -1
        self._image_path_col = fields.index(cfg.IMAGE_PATH) if cfg.IMAGE_PATH in fields else -1
        self._code_col = fields.index(cfg.BEHAVIOR_CODE) if cfg.BEHAVIOR_CODE in fields else -1
        self._mod_col = fields.index(cfg.MODIFIER) if cfg.MODIFIER in fields else -1
        self._is_media = observation_type in (cfg.MEDIA, cfg.VIEWER_MEDIA)
        self._frame_idx = pj_fields.get(cfg.FRAME_INDEX, -1)

    def set_behavior_colors(self, colors: dict[str, str | QColor]) -> None:
        """Set display-only behavior color swatches for the Behavior column."""
        parsed = {code: (val if isinstance(val, QColor) else QColor(val)) for code, val in colors.items()}
        parsed = {code: col for code, col in parsed.items() if col.isValid()}
        if parsed == self._behavior_colors:
            return
        self._behavior_colors = parsed
        if self._store is not None and self._code_col >= 0 and self._store.events:
            self.dataChanged.emit(self.index(0, self._code_col), self.index(len(self._store.events) - 1, self._code_col), [_DECO_ROLE])

    def set_mask_image_paths(self, masked: bool) -> None:
        """Toggle display-only masking of IMAGE_PATH cells without mutating EventStore."""
        masked = bool(masked)
        if masked == self._mask_image_paths:
            return
        self._mask_image_paths = masked
        if self._store is not None and self._image_path_col >= 0 and self._store.events:
            self.dataChanged.emit(
                self.index(0, self._image_path_col),
                self.index(len(self._store.events) - 1, self._image_path_col),
                _DISPLAY_ROLES,
            )

    def _subscribe(self, store: event_store_mod.EventStore) -> None:
        self_ref = weakref.ref(self)

        def _before(op: str, indices: tuple[int, ...]) -> None:
            model = self_ref()
            if model is not None:
                model._on_before_store_change(op, indices)

        def _after(change: event_store_mod.EventChange) -> None:
            model = self_ref()
            if model is not None:
                model._on_store_change(change)

        self._before_listener = _before
        self._after_listener = _after
        store.add_before_listener(_before)
        store.add_listener(_after)

    def _unsubscribe(self) -> None:
        if self._store is not None:
            if self._before_listener is not None:
                self._store.remove_before_listener(self._before_listener)
            if self._after_listener is not None:
                self._store.remove_listener(self._after_listener)
        self._before_listener = None
        self._after_listener = None

    def bind(
        self,
        store: event_store_mod.EventStore | None,
        *,
        header: Sequence[str],
        time_format: str,
        observation_type: str,
        state_codes: Iterable[str],
    ) -> bool:
        """Bind or sync with store; returns True iff a schema change or full reset occurred."""
        header_list = list(header)
        new_state_codes = frozenset(state_codes)
        same_store = self._store is store and store is not None

        if same_store:
            schema_changed = header_list != self._header or observation_type != self._observation_type
            external_change = store.has_external_mutation() or self._synced_revision != store.revision
            if not schema_changed and not external_change:
                if new_state_codes != self._state_codes:
                    self._state_codes = new_state_codes
                    self._fallback_rev = -1
                    self._emit_state_range(0, len(store.events) - 1)
                if time_format != self._time_format:
                    self._time_format = time_format
                    if store.events:
                        self.dataChanged.emit(self.index(0, 0), self.index(len(store.events) - 1, 0), _DISPLAY_ROLES)
                return False

        self.beginResetModel()
        if not same_store:
            self._unsubscribe()
            self._store = store
            self._events = [] if store is None else store.events
        self._configure_schema(header_list, observation_type)
        self._time_format = time_format
        self._state_codes = new_state_codes
        self._fallback_rev = -1
        self._pending_op = ""
        if store is not None:
            if store.has_external_mutation() or same_store:
                store.rebuild_indices(bump_revision=False)
            if not same_store:
                self._subscribe(store)
            self._synced_revision = store.revision
        else:
            self._synced_revision = -1
        self.endResetModel()
        return True

    def detach(self) -> None:
        """Detach from the current EventStore and clear visible rows."""
        if self._store is None:
            return
        self.beginResetModel()
        self._unsubscribe()
        self._store, self._events, self._pending_op, self._fallback_states = None, [], "", []
        self._synced_revision = self._fallback_rev = -1
        self.endResetModel()

    @property
    def store(self) -> event_store_mod.EventStore | None:
        return self._store

    def rowCount(self, parent: QModelIndex = _INVALID_INDEX) -> int:
        return 0 if parent.isValid() else len(self._events)

    def columnCount(self, parent: QModelIndex = _INVALID_INDEX) -> int:
        return 0 if parent.isValid() else self._col_count

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = _DISPLAY_ROLE) -> Any:
        if role != _DISPLAY_ROLE:
            return None
        if orientation == _HORIZONTAL:
            return self._header[section] if 0 <= section < self._col_count else None
        return str(section + 1)

    def _compute_fallback_states(self) -> list[str]:
        if self._store is None:
            return []
        rev = self._store.revision
        if self._fallback_rev == rev and len(self._fallback_states) == len(self._store.events):
            return self._fallback_states
        events = self._store.events
        state_codes = self._state_codes
        mem: dict[tuple[Any, Any, Any], bool] = {}
        states = [""] * len(events)
        for idx, row in enumerate(events):
            code = row[_CODE_IDX]
            if code in state_codes:
                key = (row[_SUBJ_IDX], code, row[_MOD_IDX])
                active = mem.get(key, False)
                states[idx] = cfg.STOP if active else cfg.START
                mem[key] = not active
        self._fallback_states = states
        self._fallback_rev = rev
        return states

    def state_for_row(self, row_idx: int) -> str:
        """Return authoritative START/STOP/'' state label for source row_idx before filtering."""
        store = self._store
        if store is None or row_idx < 0 or row_idx >= len(store.events):
            return ""
        row = store.events[row_idx]
        if len(row) <= _CODE_IDX or row[_CODE_IDX] not in self._state_codes:
            return ""
        parity = store.state_occurrence_parity(row_idx)
        if parity is not None:
            return cfg.STOP if parity else cfg.START
        return self._compute_fallback_states()[row_idx]

    def set_paired_time_display(self, enabled: bool) -> None:
        """Toggle display-only 'start–end' / '↳ stop' formatting and muted STOP rows."""
        enabled = bool(enabled)
        if enabled == self._paired_time_display:
            return
        self._paired_time_display = enabled
        if self._store is not None and self._store.events and self._col_count > 0:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self._store.events) - 1, self._col_count - 1), [_DISPLAY_ROLE, _FG_ROLE])

    def paired_end_time(self, row_idx: int) -> Any | None:
        """Return matching STOP timestamp for a paired START row_idx, or None."""
        store = self._store
        if store is None or not self._state_codes or row_idx < 0 or row_idx >= len(store.events):
            return None
        row = store.events[row_idx]
        if len(row) <= _CODE_IDX or row[_CODE_IDX] not in self._state_codes:
            return None
        end_t = store.state_pair_end_time(row_idx)
        return None if (end_t is None or event_store_mod._is_nan(end_t)) else end_t

    def raw_row(self, row_idx: int) -> list[Any]:
        assert self._store is not None
        return self._store.events[row_idx]

    def raw_row_with_state(self, row_idx: int) -> list[Any]:
        """Return legacy-compatible event row snapshot with appended state label."""
        assert self._store is not None
        row = self._store.events[row_idx]
        state = self.state_for_row(row_idx)
        return (row[:] + [dec("NaN"), state]) if (self._is_media and len(row) == 5) else (row[:] + [state])

    def data(self, index: QModelIndex, role: int = _DISPLAY_ROLE) -> Any:
        if not index.isValid() or self._store is None:
            return None
        row_idx, col_idx = index.row(), index.column()
        events = self._store.events
        if row_idx < 0 or row_idx >= len(events) or col_idx < 0 or col_idx >= len(self._col_map):
            return None
        if role == _DISPLAY_ROLE:
            event_col = self._col_map[col_idx]
            if event_col is None:
                return self.state_for_row(row_idx)
            row = events[row_idx]
            if col_idx == 0:
                t_str = util.convertTime(self._time_format, row[event_col])
                if self._paired_time_display and not event_store_mod._is_nan(row[event_col]):
                    strip_h = lambda s: s[3:] if (self._time_format == cfg.HHMMSS and s.startswith("00:")) else s
                    if (end_t := self.paired_end_time(row_idx)) is not None:
                        return f"{strip_h(t_str)}–{strip_h(util.convertTime(self._time_format, end_t))}"
                    t_str = strip_h(t_str)
                    if self.state_for_row(row_idx) == cfg.STOP:
                        return f"↳ {t_str}"
                return t_str
            if self._mask_image_paths and col_idx == self._image_path_col:
                return "Masked"
            if event_col < len(row):
                val = row[event_col]
                if col_idx == self._mod_col and isinstance(val, str) and "|" in val:
                    return " · ".join(val.split("|"))
                return val
            return dec("NaN") if (self._is_media and event_col == self._frame_idx) else ""
        if role == _DECO_ROLE:
            return self._behavior_colors.get(str(events[row_idx][_CODE_IDX])) if (self._behavior_colors and col_idx == self._code_col) else None
        if role == _FONT_ROLE:
            return theme.cached_tabular_font() if (col_idx == 0 or col_idx == self._frame_col) else None
        if (role == _BG_ROLE or role == _FG_ROLE) and col_idx == self._type_col:
            state = self.state_for_row(row_idx)
            if state == cfg.START or state == cfg.STOP:
                return theme.state_cell_brush(state, is_bg=(role == _BG_ROLE))
        if role == _FG_ROLE and self._paired_time_display and self.state_for_row(row_idx) == cfg.STOP:
            return QBrush(theme.timeline_palette()["text_muted"])
        return None

    def _emit_col_range(self, lo: int, hi: int, col: int, roles: list[int], *, respect_state_filter: bool = False) -> None:
        proxy = self._proxy()
        suppress = proxy is not None and proxy.is_filtered and proxy.dynamicSortFilter() and (not respect_state_filter or not proxy.depends_on_state_type)
        if suppress:
            proxy.setDynamicSortFilter(False)
        try:
            self.dataChanged.emit(self.index(lo, col), self.index(hi, col), roles)
        finally:
            if suppress:
                proxy.setDynamicSortFilter(True)

    def _emit_state_range(self, first_row: int, last_row: int) -> bool:
        n = 0 if self._store is None else len(self._store.events)
        lo, hi = max(0, first_row), min(n - 1, last_row)
        if self._type_col < 0 or n == 0 or lo > hi:
            return False
        self._emit_col_range(lo, hi, self._type_col, _STATE_ROLES, respect_state_filter=True)
        return True

    def _state_key(self, row: Sequence[Any]) -> tuple[str, str, str] | None:
        if len(row) <= _MOD_IDX or row[_CODE_IDX] not in self._state_codes:
            return None
        return (row[_SUBJ_IDX], row[_CODE_IDX], row[_MOD_IDX])

    def _emit_state_keys_from(self, pairs: Iterable[tuple[int, tuple[str, str, str] | None]]) -> bool:
        store = self._store
        if store is None:
            return False
        lo, hi = len(store.events), -1
        for start_row, key in pairs:
            if key is not None:
                last = store.last_state_row_index(*key)
                if start_row <= last:
                    lo = min(lo, start_row)
                    hi = max(hi, last)
        return self._emit_state_range(lo, hi)

    def _on_before_store_change(self, op: str, indices: tuple[int, ...]) -> None:
        root = QModelIndex()
        if op == "begin_insert":
            self._pending_op = "insert"
            self.beginInsertRows(root, indices[0], indices[1])
        elif op == "begin_remove":
            self._pending_op = "remove"
            self.beginRemoveRows(root, indices[0], indices[1])
        elif op == "end_remove":
            self._pending_op = ""
            self.endRemoveRows()
        elif op == "begin_reset":
            self._pending_op = "reset"
            self.beginResetModel()

    def _on_store_change(self, change: event_store_mod.EventChange) -> None:
        store = self._store
        if store is None:
            return
        self._synced_revision = store.revision
        self._fallback_rev = -1
        pending = self._pending_op
        self._pending_op = ""

        if pending == "reset":
            self.endResetModel()
            return
        if pending == "insert":
            self.endInsertRows()
        elif pending == "remove":
            self.endRemoveRows()

        kind = change.kind
        if kind == "insert":
            self._emit_state_keys_from((idx + 1, self._state_key(row)) for idx, row in zip(change.indices, change.new_rows))
        elif kind == "delete":
            pairs = ((orig_idx - pos, self._state_key(row)) for pos, (orig_idx, row) in enumerate(zip(change.indices, change.old_rows)))
            self._emit_state_keys_from(pairs)
        elif kind == "replace":
            last_col = len(self._header) - 1
            state_pairs: list[tuple[int, tuple[str, str, str] | None]] = []
            for i, idx in enumerate(change.indices):
                if last_col >= 0:
                    self.dataChanged.emit(self.index(idx, 0), self.index(idx, last_col), _DISPLAY_ROLES)
                old_key = self._state_key(change.old_rows[i]) if i < len(change.old_rows) else None
                new_key = self._state_key(change.new_rows[i]) if i < len(change.new_rows) else None
                if old_key != new_key:
                    state_pairs.append((idx + 1, old_key))
                    state_pairs.append((idx + 1, new_key))
            if state_pairs:
                self._emit_state_keys_from(state_pairs)
        elif kind == "move":
            old_idx, new_idx = change.indices[0], change.indices[1]
            old_key = self._state_key(change.old_rows[0]) if change.old_rows else None
            new_key = self._state_key(change.new_rows[0]) if change.new_rows else None
            if old_key is not None and old_key == new_key:
                self._emit_state_range(min(old_idx, new_idx), max(old_idx, new_idx))
            else:
                self._emit_state_keys_from(((old_idx, old_key), (new_idx, new_key)))
        if self._paired_time_display and store.events:
            self._emit_col_range(0, len(store.events) - 1, 0, [_DISPLAY_ROLE, _FG_ROLE])


class EventsFilterProxyModel(QSortFilterProxyModel):
    """Persistent filter proxy preserving pre-filter START/STOP pairing and explicit row mapping."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self.setDynamicSortFilter(False)
        self.setFilterKeyColumn(-1)
        self._subjects = self._behaviors = self._state_types = frozenset()
        self._modifier_text = self._comment_text = self._text_query = ""
        self._time_range: tuple[Any, Any] | None = None
        self._predicate: Callable[[list[Any], str], bool] | None = None
        self._active = False

    @property
    def is_filtered(self) -> bool:
        return self._active

    @property
    def depends_on_state_type(self) -> bool:
        return bool(self._state_types or self._predicate is not None)

    def setSourceModel(self, source_model: Any) -> None:
        prev = self.sourceModel()
        if isinstance(prev, EventsTableModel) and prev._proxy() is self:
            prev._proxy_ref = None
        super().setSourceModel(source_model)
        if isinstance(source_model, EventsTableModel):
            source_model._proxy_ref = weakref.ref(self)

    def set_filters(
        self,
        *,
        subjects: Iterable[str] = (),
        behaviors: Iterable[str] = (),
        state_types: Iterable[str] = (),
        modifier_text: str = "",
        comment_text: str = "",
        text_query: str = "",
        time_range: tuple[Any, Any] | None = None,
        predicate: Callable[[list[Any], str], bool] | None = None,
    ) -> bool:
        """Update filter criteria; returns True iff filter criteria changed."""
        new_spec = (
            frozenset(subjects), frozenset(behaviors), frozenset(state_types),
            modifier_text.casefold(), comment_text.casefold(), text_query.casefold(), time_range, predicate,
        )
        cur_spec = (
            self._subjects, self._behaviors, self._state_types,
            self._modifier_text, self._comment_text, self._text_query, self._time_range, self._predicate,
        )
        if new_spec[:-1] == cur_spec[:-1] and predicate is self._predicate:
            return False
        self.beginFilterChange()
        (
            self._subjects, self._behaviors, self._state_types,
            self._modifier_text, self._comment_text, self._text_query, self._time_range, self._predicate,
        ) = new_spec
        self._active = any(x is not None and x != "" and x != frozenset() for x in new_spec)
        self.setDynamicSortFilter(self._active)
        self.endFilterChange(_ROW_FILTER_DIRECTION)
        return True

    def clear_filters(self) -> bool:
        return self.set_filters()

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = _DISPLAY_ROLE) -> Any:
        if role != _DISPLAY_ROLE:
            return None
        if orientation == _VERTICAL:
            return str(section + 1)
        return super().headerData(section, orientation, role)

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:
        if not self._active:
            return True
        src = self.sourceModel()
        if not isinstance(src, EventsTableModel) or src.store is None:
            return True
        if source_row < 0 or source_row >= len(src.store.events):
            return False
        row = src.raw_row(source_row)
        if self._subjects and row[_SUBJ_IDX] not in self._subjects:
            return False
        if self._behaviors and row[_CODE_IDX] not in self._behaviors:
            return False
        if self._modifier_text and self._modifier_text not in str(row[_MOD_IDX]).casefold():
            return False
        if self._comment_text and self._comment_text not in str(row[_COMM_IDX]).casefold():
            return False
        if self._text_query and not any(
            self._text_query in str(row[c]).casefold() for c in (_SUBJ_IDX, _CODE_IDX, _MOD_IDX, _COMM_IDX)
        ):
            return False
        if self._time_range is not None:
            t_min, t_max = self._time_range
            t_val = row[_TIME_IDX]
            if event_store_mod._is_nan(t_val):
                return False
            if (t_min is not None and t_val < t_min) or (t_max is not None and t_val > t_max):
                return False
        if self._state_types or self._predicate is not None:
            state = src.state_for_row(source_row)
            if self._state_types and state not in self._state_types:
                return False
            if self._predicate is not None and not self._predicate(row, state):
                return False
        return True

    def map_proxy_to_source(self, proxy_row: int) -> int:
        if proxy_row < 0 or proxy_row >= self.rowCount():
            return -1
        if not self._active:
            return proxy_row
        idx = self.index(proxy_row, 0)
        return self.mapToSource(idx).row() if idx.isValid() else -1

    def map_source_to_proxy(self, source_row: int) -> int:
        src = self.sourceModel()
        if src is None or source_row < 0 or source_row >= src.rowCount():
            return -1
        if not self._active:
            return source_row
        p_idx = self.mapFromSource(src.index(source_row, 0))
        return p_idx.row() if p_idx.isValid() else -1

    def nearest_proxy_row_for_source(self, source_row: int) -> int:
        if not self._active:
            return source_row
        if source_row < 0 or self.rowCount() == 0:
            return -1
        lo, hi = 0, self.rowCount()
        while lo < hi:
            mid = (lo + hi) >> 1
            if self.map_proxy_to_source(mid) < source_row:
                lo = mid + 1
            else:
                hi = mid
        return lo


class ProxyIndexMap(Sequence[int]):
    """O(1) lazy proxy-row -> source-row view compatible with legacy list expectations."""

    __slots__ = ("_proxy_ref",)

    def __init__(self, proxy: EventsFilterProxyModel) -> None:
        self._proxy_ref = weakref.ref(proxy)

    def _proxy(self) -> EventsFilterProxyModel | None:
        return self._proxy_ref()

    def __len__(self) -> int:
        proxy = self._proxy()
        return 0 if proxy is None else proxy.rowCount()

    def __getitem__(self, item: int | slice) -> Any:
        proxy = self._proxy()
        n = 0 if proxy is None else proxy.rowCount()
        if isinstance(item, slice):
            return [self[i] for i in range(*item.indices(n))]
        idx = item + n if item < 0 else item
        if idx < 0 or idx >= n or proxy is None:
            raise IndexError(item)
        return proxy.map_proxy_to_source(idx)

    def __iter__(self) -> Iterator[int]:
        proxy = self._proxy()
        if proxy is None:
            return
        n = proxy.rowCount()
        if not proxy.is_filtered:
            yield from range(n)
        else:
            for row in range(n):
                yield proxy.map_proxy_to_source(row)

    def __contains__(self, value: object) -> bool:
        proxy = self._proxy()
        if proxy is None or not isinstance(value, int) or isinstance(value, bool):
            return False
        return proxy.map_source_to_proxy(value) >= 0

    def __eq__(self, other: object) -> bool:
        if isinstance(other, (list, ProxyIndexMap)):
            return len(self) == len(other) and all(a == b for a, b in zip(self, other))
        return NotImplemented


class EventStateView(Sequence[list[Any]]):
    """Zero-copy lazy view of visible rows with pre-filter START/STOP labels."""

    __slots__ = ("_model_ref", "_proxy_ref")

    def __init__(self, model: EventsTableModel, proxy: EventsFilterProxyModel) -> None:
        self._model_ref = weakref.ref(model)
        self._proxy_ref = weakref.ref(proxy)

    def __len__(self) -> int:
        proxy = self._proxy_ref()
        return 0 if proxy is None else proxy.rowCount()

    def __getitem__(self, item: int | slice) -> Any:
        model, proxy = self._model_ref(), self._proxy_ref()
        n = 0 if proxy is None else proxy.rowCount()
        if isinstance(item, slice):
            return [self[i] for i in range(*item.indices(n))]
        idx = item + n if item < 0 else item
        if idx < 0 or idx >= n or model is None or proxy is None:
            raise IndexError(item)
        return model.raw_row_with_state(proxy.map_proxy_to_source(idx))

    def __iter__(self) -> Iterator[list[Any]]:
        model, proxy = self._model_ref(), self._proxy_ref()
        if model is None or proxy is None:
            return
        for row in range(proxy.rowCount()):
            yield model.raw_row_with_state(proxy.map_proxy_to_source(row))
