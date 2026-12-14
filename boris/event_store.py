"""Authoritative observation event mutation boundary and O(log N) indices."""

from __future__ import annotations

import math
import weakref
from bisect import bisect_left, bisect_right, insort
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal as dec
from typing import Any, Literal

from . import config as cfg

_TIME_COL = cfg.EVENT_TIME_FIELD_IDX
_SUBJECT_COL = cfg.EVENT_SUBJECT_FIELD_IDX
_CODE_COL = cfg.EVENT_BEHAVIOR_FIELD_IDX
_MODIFIER_COL = cfg.EVENT_MODIFIER_FIELD_IDX
_IMAGE_IDX_COL = cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_INDEX]
_IMAGES_TYPES = (cfg.IMAGES, cfg.VIEWER_IMAGES)

ChangeKind = Literal["insert", "replace", "move", "delete", "reset", "sort"]


@dataclass(frozen=True, slots=True)
class EventChange:
    """Typed mutation notification emitted by EventStore."""

    kind: ChangeKind
    indices: tuple[int, ...]
    old_rows: tuple[list[Any], ...] = ()
    new_rows: tuple[list[Any], ...] = ()


EventListener = Callable[[EventChange], None]
_STORE_BY_LIST_ID: dict[int, weakref.ReferenceType[EventStore]] = {}


def _is_nan(value: Any) -> bool:
    return (isinstance(value, dec) and value.is_nan()) or (isinstance(value, float) and math.isnan(value))


def _is_orderable_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return (isinstance(value, dec) and not value.is_nan()) or isinstance(value, int) or (
        isinstance(value, float) and not math.isnan(value)
    )


def _fits_sorted(seq: list[Any], idx: int, value: Any) -> bool:
    return (
        _is_orderable_number(value)
        and (idx == 0 or seq[idx - 1] <= value)
        and (idx == len(seq) or value <= seq[idx])
    )


def _row_sig(row: Any) -> tuple[Any, ...]:
    if not isinstance(row, list):
        return (id(row),)
    n = len(row)
    if n > _IMAGE_IDX_COL:
        return (id(row), n, row[0], row[1], row[2], row[3], row[_IMAGE_IDX_COL])
    return (id(row), n, *row[:4])


def _pop_sorted(seq: list[Any], value: Any) -> bool:
    pos = bisect_left(seq, value)
    if pos >= len(seq) or seq[pos] != value:
        return False
    seq.pop(pos)
    return True


def _legacy_active_states(
    state_codes: Sequence[str],
    events: Sequence[list[Any]],
    subjects: dict[str, dict[str, Any]],
    time_: Any,
    include_modifiers: bool,
    has_image_index: bool,
) -> dict[str, list[str]]:
    if _is_nan(time_):
        return {idx: [] for idx in subjects}

    check_index = (
        _IMAGE_IDX_COL
        if has_image_index and any(len(x) > _IMAGE_IDX_COL and _is_nan(x[_TIME_COL]) for x in events)
        else _TIME_COL
    )
    state_set = set(state_codes)
    if include_modifiers:
        current: dict[str, dict[tuple[str, str], bool]] = {subjects[idx][cfg.SUBJECT_NAME]: {} for idx in subjects}
        for row in events:
            if row[check_index] > time_:
                break
            code = row[_CODE_COL]
            if code in state_set and (subj_map := current.get(row[_SUBJECT_COL])) is not None:
                bm = (code, row[_MODIFIER_COL])
                subj_map[bm] = not subj_map.get(bm, False)
        return {
            idx: [f"{bm[0]} ({bm[1]})" for bm, active in current[subjects[idx][cfg.SUBJECT_NAME]].items() if active]
            for idx in subjects
        }

    current_plain: dict[str, dict[str, bool]] = {
        subjects[idx][cfg.SUBJECT_NAME]: dict.fromkeys(state_codes, False) for idx in subjects
    }
    for row in events:
        if row[check_index] > time_:
            break
        code = row[_CODE_COL]
        if code in state_set and (subj_map := current_plain.get(row[_SUBJECT_COL])) is not None:
            subj_map[code] = not subj_map[code]
    return {idx: [b for b in state_codes if current_plain[subjects[idx][cfg.SUBJECT_NAME]][b]] for idx in subjects}


def _legacy_cursor_row(events: Sequence[list[Any]], ct: Any, tracking_cursor_above_event: bool) -> int:
    if ct >= events[-1][_TIME_COL]:
        return len(events)
    for idx in range(len(events) - 1):
        if events[idx][_TIME_COL] <= ct and events[idx + 1][_TIME_COL] > ct:
            return idx if tracking_cursor_above_event else idx + 1
    return -1


class EventStore:
    """Single authoritative mutation boundary and O(log N) query index for one observation's events."""

    __slots__ = (
        "__weakref__",
        "_before_listeners",
        "_dirty",
        "_events",
        "_has_image_index",
        "_has_nan_time",
        "_index_valid",
        "_is_images",
        "_listeners",
        "_obs_type",
        "_pos_col",
        "_pos_sorted",
        "_positions",
        "_registered_id",
        "_revision",
        "_sig",
        "_state_key_col",
        "_state_keys",
        "_state_sorted",
        "_subj_code_mod_times",
        "_subj_code_times",
        "_time_sorted",
        "_times",
        "_weak_self",
    )

    def __init__(self, events: list[list[Any]], obs_type: str = cfg.LIVE) -> None:
        self._events = events
        self._obs_type = obs_type
        self._is_images = obs_type in _IMAGES_TYPES
        self._pos_col = _IMAGE_IDX_COL if self._is_images else _TIME_COL
        self._listeners: list[EventListener] = []
        self._before_listeners: list[Callable[[str, tuple[int, ...]], None]] = []
        self._revision = 0
        self._dirty = True
        self._sig: tuple[Any, ...] | None = None
        self._index_valid = False
        self._has_nan_time = False
        self._has_image_index = self._is_images
        self._time_sorted = False
        self._pos_sorted = False
        self._state_key_col = _TIME_COL
        self._state_sorted = False
        self._times: list[Any] = []
        self._positions: list[Any] = []
        self._state_keys: list[Any] = []
        self._subj_code_times: dict[str, dict[str, list[Any]]] = {}
        self._subj_code_mod_times: dict[str, dict[str, dict[str, list[Any]]]] = {}
        self._registered_id: int | None = None
        self._weak_self: weakref.ReferenceType[EventStore] | None = None
        self._register()
        self.rebuild_indices()

    def _register(self) -> None:
        list_id = id(self._events)

        def _cleanup(ref: weakref.ReferenceType[EventStore], _id: int = list_id) -> None:
            if _STORE_BY_LIST_ID.get(_id) is ref:
                _STORE_BY_LIST_ID.pop(_id, None)

        ref = weakref.ref(self, _cleanup)
        self._registered_id = list_id
        self._weak_self = ref
        _STORE_BY_LIST_ID[list_id] = ref

    def detach(self) -> None:
        """Unregister this store from the list-identity registry and clear listeners."""
        if (
            self._registered_id is not None
            and self._weak_self is not None
            and _STORE_BY_LIST_ID.get(self._registered_id) is self._weak_self
        ):
            _STORE_BY_LIST_ID.pop(self._registered_id, None)
        self._registered_id = None
        self._weak_self = None
        self._listeners.clear()
        self._before_listeners.clear()

    @classmethod
    def for_observation(cls, pj: dict[str, Any], obs_id: str) -> EventStore:
        """Return the EventStore bound to pj[OBSERVATIONS][obs_id][EVENTS], creating one if needed."""
        obs = pj[cfg.OBSERVATIONS][obs_id]
        events = obs[cfg.EVENTS]
        obs_type = obs.get(cfg.TYPE, cfg.LIVE)
        existing = lookup_store(events)
        if existing is not None and existing._obs_type == obs_type:
            return existing
        return cls(events, obs_type)

    @property
    def events(self) -> list[list[Any]]:
        return self._events

    @property
    def obs_type(self) -> str:
        return self._obs_type

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def has_nan_time(self) -> bool:
        self._ensure_fresh()
        return self._has_nan_time

    def __len__(self) -> int:
        return len(self._events)

    def add_listener(self, listener: EventListener) -> None:
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: EventListener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def add_before_listener(self, listener: Callable[[str, tuple[int, ...]], None]) -> None:
        if listener not in self._before_listeners:
            self._before_listeners.append(listener)

    def remove_before_listener(self, listener: Callable[[str, tuple[int, ...]], None]) -> None:
        if listener in self._before_listeners:
            self._before_listeners.remove(listener)

    def _notify_before(self, op: str, indices: tuple[int, ...] = ()) -> None:
        for listener in tuple(self._before_listeners):
            listener(op, indices)

    def _finish_mutation(self, change: EventChange) -> None:
        self._revision += 1
        self._sig = self._snapshot_sig()
        for listener in tuple(self._listeners):
            listener(change)

    def _snapshot_sig(self) -> tuple[Any, ...] | None:
        events = self._events
        n = len(events)
        return None if n == 0 else (n, _row_sig(events[0]), _row_sig(events[n >> 1]), _row_sig(events[-1]))

    def _ensure_fresh(self) -> None:
        if self._dirty or self._snapshot_sig() != self._sig:
            self.rebuild_indices()

    def has_external_mutation(self) -> bool:
        """Return True when the underlying events list changed outside EventStore."""
        return self._dirty or self._snapshot_sig() != self._sig

    def state_occurrence_parity(self, row_idx: int) -> int | None:
        """Return 0 (START) or 1 (STOP) parity for row_idx in O(log K), or None if unindexed/unsorted."""
        self._ensure_fresh()
        if not (self._index_valid and self._state_sorted) or row_idx < 0 or row_idx >= len(self._events):
            return None
        row = self._events[row_idx]
        subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
        ts = self._subj_code_mod_times.get(subj, {}).get(code, {}).get(mod)
        if not ts:
            return None
        key_val = self._state_keys[row_idx]
        before = bisect_left(ts, key_val)
        lo = bisect_left(self._state_keys, key_val)
        if lo < row_idx:
            events = self._events
            for i in range(lo, row_idx):
                r = events[i]
                if r[_SUBJECT_COL] == subj and r[_CODE_COL] == code and r[_MODIFIER_COL] == mod:
                    before += 1
        return before & 1

    def last_state_row_index(self, subject: str, code: str, modifier: str) -> int:
        """Return an upper-bound row index for the last occurrence of (subject, code, modifier), or -1 if none."""
        self._ensure_fresh()
        if not self._events:
            return -1
        if not (self._index_valid and self._state_sorted):
            return len(self._events) - 1
        ts = self._subj_code_mod_times.get(subject, {}).get(code, {}).get(modifier)
        if not ts:
            return -1
        return bisect_right(self._state_keys, ts[-1]) - 1

    def rebuild_indices(self) -> None:
        """Rebuild all compact search and state-transition indices from self._events."""
        events = self._events
        self._dirty = False
        self._sig = self._snapshot_sig()
        self._subj_code_times = {}
        self._subj_code_mod_times = {}

        if not events:
            self._index_valid = self._time_sorted = self._pos_sorted = self._state_sorted = True
            self._has_nan_time = False
            self._has_image_index = self._is_images
            self._state_key_col = _TIME_COL
            self._times = self._positions = self._state_keys = []
            return

        min_len = (_IMAGE_IDX_COL + 1) if self._is_images else 4
        times: list[Any] = []
        positions: list[Any] = [] if self._is_images else times
        has_nan_time = False
        has_image_index = True
        time_sorted = pos_sorted = True
        prev_t = prev_p = None

        for row in events:
            if not isinstance(row, list) or len(row) < min_len:
                self._index_valid = self._time_sorted = self._pos_sorted = self._state_sorted = False
                self._has_nan_time = any(isinstance(r, list) and r and _is_nan(r[0]) for r in events)
                self._has_image_index = self._is_images or all(isinstance(r, list) and len(r) > _IMAGE_IDX_COL for r in events)
                self._times = self._positions = self._state_keys = []
                return

            t = row[_TIME_COL]
            if _is_nan(t):
                has_nan_time = True
                time_sorted = False
            elif _is_orderable_number(t):
                if time_sorted and prev_t is not None and t < prev_t:
                    time_sorted = False
                elif time_sorted:
                    prev_t = t
            else:
                time_sorted = False
            times.append(t)

            if self._is_images:
                p = row[_IMAGE_IDX_COL]
                if _is_orderable_number(p):
                    if pos_sorted and prev_p is not None and p < prev_p:
                        pos_sorted = False
                    elif pos_sorted:
                        prev_p = p
                else:
                    pos_sorted = False
                positions.append(p)
            elif len(row) <= _IMAGE_IDX_COL:
                has_image_index = False

        if not self._is_images:
            pos_sorted = time_sorted
        else:
            has_image_index = True

        self._index_valid = True
        self._has_nan_time = has_nan_time
        self._has_image_index = has_image_index
        self._time_sorted = time_sorted
        self._pos_sorted = pos_sorted
        self._times = times
        self._positions = positions

        if has_nan_time and has_image_index:
            self._state_key_col = _IMAGE_IDX_COL
            if self._is_images:
                state_keys, state_sorted = positions, pos_sorted
            else:
                state_keys = [row[_IMAGE_IDX_COL] for row in events]
                state_sorted = all(_is_orderable_number(k) for k in state_keys) and all(
                    state_keys[i] <= state_keys[i + 1] for i in range(len(state_keys) - 1)
                )
        else:
            self._state_key_col = _TIME_COL
            state_keys, state_sorted = times, time_sorted

        self._state_keys = state_keys
        self._state_sorted = state_sorted

        if state_sorted:
            sct = self._subj_code_times
            scmt = self._subj_code_mod_times
            for row, key_val in zip(events, state_keys):
                subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
                sct.setdefault(subj, {}).setdefault(code, []).append(key_val)
                scmt.setdefault(subj, {}).setdefault(code, {}).setdefault(mod, []).append(key_val)

    def _index_add_state(self, row: list[Any], key_val: Any) -> None:
        subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
        for bucket in (
            self._subj_code_times.setdefault(subj, {}).setdefault(code, []),
            self._subj_code_mod_times.setdefault(subj, {}).setdefault(code, {}).setdefault(mod, []),
        ):
            if not bucket or bucket[-1] <= key_val:
                bucket.append(key_val)
            else:
                insort(bucket, key_val)

    def _index_remove_state(self, row: list[Any], key_val: Any) -> bool:
        subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
        code_map = self._subj_code_times.get(subj)
        mod_code_map = self._subj_code_mod_times.get(subj)
        if code_map is None or mod_code_map is None:
            return False
        ts_list = code_map.get(code)
        mod_map = mod_code_map.get(code)
        if ts_list is None or mod_map is None:
            return False
        mts = mod_map.get(mod)
        if mts is None or not _pop_sorted(ts_list, key_val) or not _pop_sorted(mts, key_val):
            return False
        if not ts_list:
            del code_map[code]
        if not mts:
            del mod_map[mod]
            if not mod_map:
                del mod_code_map[code]
        return True

    def _find_sorted_insert_idx(self, row: list[Any]) -> int | None:
        if self._dirty or not (self._index_valid and self._pos_sorted):
            return None
        if self._is_images:
            if len(row) <= _IMAGE_IDX_COL or not _is_orderable_number(row[_IMAGE_IDX_COL]):
                return None
            return bisect_right(self._positions, row[_IMAGE_IDX_COL])
        if len(row) < 3 or not _is_orderable_number(row[_TIME_COL]):
            return None
        t = row[_TIME_COL]
        lo = bisect_left(self._positions, t)
        hi = bisect_right(self._positions, t)
        subj_code = (row[_SUBJECT_COL], row[_CODE_COL])
        events = self._events
        while lo < hi and (events[lo][_SUBJECT_COL], events[lo][_CODE_COL]) <= subj_code:
            lo += 1
        return lo

    def _incremental_insert(self, idx: int, row: list[Any]) -> None:
        min_len = (_IMAGE_IDX_COL + 1) if self._is_images else 4
        if (
            self._dirty
            or not self._index_valid
            or not isinstance(row, list)
            or len(row) < min_len
            or (_is_nan(row[_TIME_COL]) and not self._has_nan_time)
            or (not self._is_images and self._has_image_index and len(row) <= _IMAGE_IDX_COL)
        ):
            self._dirty = True
            return

        t = row[_TIME_COL]
        if _is_nan(t):
            self._has_nan_time = True
            self._time_sorted = False
        elif self._time_sorted and not _fits_sorted(self._times, idx, t):
            self._time_sorted = False
        self._times.insert(idx, t)

        if self._is_images:
            p = row[_IMAGE_IDX_COL]
            if self._pos_sorted and not _fits_sorted(self._positions, idx, p):
                self._pos_sorted = False
            self._positions.insert(idx, p)
        else:
            self._pos_sorted = self._time_sorted

        if self._state_key_col == _TIME_COL:
            self._state_sorted, key_val = self._time_sorted, t
        elif self._is_images:
            self._state_sorted, key_val = self._pos_sorted, row[_IMAGE_IDX_COL]
        else:
            k = row[_IMAGE_IDX_COL]
            if self._state_sorted and not _fits_sorted(self._state_keys, idx, k):
                self._state_sorted = False
            self._state_keys.insert(idx, k)
            key_val = k

        if self._state_sorted:
            self._index_add_state(row, key_val)
        else:
            self._subj_code_times.clear()
            self._subj_code_mod_times.clear()

    def _incremental_remove(self, idx: int, old_row: list[Any]) -> None:
        if self._dirty or not self._index_valid:
            self._dirty = True
            return
        old_t = self._times.pop(idx)
        if self._is_images:
            old_p = self._positions.pop(idx)
            old_key = old_p if self._state_key_col == _IMAGE_IDX_COL else old_t
        else:
            old_key = self._state_keys.pop(idx) if self._state_key_col == _IMAGE_IDX_COL else old_t

        if _is_nan(old_t) or (self._state_sorted and not self._index_remove_state(old_row, old_key)):
            self._dirty = True

    def _sort_in_place(self, *, by_image_index: bool) -> None:
        if not self._events:
            return
        if self._is_images:
            if by_image_index:
                self._events.sort(key=lambda x: x[_IMAGE_IDX_COL])
        elif all(isinstance(r, list) and len(r) >= 3 and _is_orderable_number(r[_TIME_COL]) for r in self._events):
            self._events.sort(key=lambda x: x[:3])

    def insert(self, row: list[Any], *, index: int | None = None, keep_sorted: bool = False) -> int:
        """Insert one event row and return its inserted index."""
        self._ensure_fresh()
        if keep_sorted:
            idx = self._find_sorted_insert_idx(row)
            if idx is None:
                self._notify_before("begin_reset")
                self._events.append(row)
                self._sort_in_place(by_image_index=self._is_images)
                self.rebuild_indices()
                idx = next((i for i in range(len(self._events) - 1, -1, -1) if self._events[i] is row), len(self._events) - 1)
                self._finish_mutation(EventChange("insert", (idx,), (), (row,)))
                return idx
        elif index is None:
            idx = len(self._events)
        else:
            n = len(self._events)
            idx = max(0, n + index) if index < 0 else min(index, n)

        self._notify_before("begin_insert", (idx, idx))
        self._events.insert(idx, row)
        self._incremental_insert(idx, row)
        self._finish_mutation(EventChange("insert", (idx,), (), (row,)))
        return idx

    def insert_many(self, rows: Sequence[list[Any]], *, keep_sorted: bool = False) -> list[int]:
        """Insert multiple event rows and return their final indices in input order."""
        rows_list = list(rows)
        if not rows_list:
            return []
        if len(rows_list) == 1:
            return [self.insert(rows_list[0], keep_sorted=keep_sorted)]

        self._ensure_fresh()
        if not keep_sorted:
            start = len(self._events)
            end = start + len(rows_list) - 1
            self._notify_before("begin_insert", (start, end))
            self._events.extend(rows_list)
            indices = list(range(start, start + len(rows_list)))
            if not self._dirty and self._index_valid and len(rows_list) <= 32:
                for offset, row in enumerate(rows_list):
                    self._incremental_insert(start + offset, row)
            else:
                self.rebuild_indices()
            self._finish_mutation(EventChange("insert", tuple(indices), (), tuple(rows_list)))
            return indices

        self._notify_before("begin_reset")
        orderable_rows = (
            all(isinstance(r, list) and len(r) > _IMAGE_IDX_COL and _is_orderable_number(r[_IMAGE_IDX_COL]) for r in rows_list)
            if self._is_images
            else all(isinstance(r, list) and len(r) >= 3 and _is_orderable_number(r[_TIME_COL]) for r in rows_list)
        )
        if self._index_valid and self._pos_sorted and orderable_rows and len(rows_list) <= 64:
            key_fn = (lambda item: item[1][_IMAGE_IDX_COL]) if self._is_images else (lambda item: item[1][:3])
            out_indices = [0] * len(rows_list)
            inserted_positions: list[int] = []
            inserted_rows: list[list[Any]] = []
            for orig_pos, row in sorted(enumerate(rows_list), key=key_fn):
                idx = self._find_sorted_insert_idx(row)
                if idx is None:
                    idx = len(self._events)
                self._events.insert(idx, row)
                self._incremental_insert(idx, row)
                out_indices[orig_pos] = idx
                inserted_positions.append(idx)
                inserted_rows.append(row)
            self._finish_mutation(EventChange("insert", tuple(inserted_positions), (), tuple(inserted_rows)))
            return out_indices

        marker = object()
        combined = [(r, marker) for r in self._events] + [(r, i) for i, r in enumerate(rows_list)]
        if self._is_images:
            if all(isinstance(r, list) and len(r) > _IMAGE_IDX_COL and _is_orderable_number(r[_IMAGE_IDX_COL]) for r, _ in combined):
                combined.sort(key=lambda item: item[0][_IMAGE_IDX_COL])
        elif all(isinstance(r, list) and len(r) >= 3 and _is_orderable_number(r[_TIME_COL]) for r, _ in combined):
            combined.sort(key=lambda item: item[0][:3])

        self._events[:] = [r for r, _ in combined]
        out_indices = [0] * len(rows_list)
        for final_idx, (_, tag) in enumerate(combined):
            if tag is not marker:
                out_indices[tag] = final_idx
        self.rebuild_indices()
        self._finish_mutation(EventChange("reset", (), (), ()))
        return out_indices

    def replace(self, index: int, row: list[Any], *, keep_sorted: bool = False) -> int:
        """Replace the event at index, repositioning if keep_sorted=True and the sort key changed."""
        n = len(self._events)
        if index < 0:
            index += n
        if index < 0 or index >= n:
            raise IndexError(f"event index {index} out of range for length {n}")

        self._ensure_fresh()
        old_row = self._events[index]

        if keep_sorted:
            if self._index_valid and self._pos_sorted:
                target = self._find_sorted_insert_idx(row)
                if target is None:
                    self._notify_before("begin_reset")
                    self._events[index] = row
                    self._sort_in_place(by_image_index=self._is_images)
                    self.rebuild_indices()
                    new_idx = next((i for i, r in enumerate(self._events) if r is row), index)
                else:
                    new_idx = target - 1 if target > index else target
                    if new_idx == index:
                        self._events[index] = row
                        same_indexed = (
                            isinstance(old_row, list)
                            and isinstance(row, list)
                            and len(old_row) >= 4
                            and len(row) >= 4
                            and old_row[:4] == row[:4]
                            and (
                                not self._is_images
                                or (
                                    len(old_row) > _IMAGE_IDX_COL
                                    and len(row) > _IMAGE_IDX_COL
                                    and old_row[_IMAGE_IDX_COL] == row[_IMAGE_IDX_COL]
                                )
                            )
                        )
                        if not same_indexed:
                            self._incremental_remove(index, old_row)
                            self._incremental_insert(index, row)
                    else:
                        self._notify_before("begin_remove", (index, index))
                        self._events.pop(index)
                        self._incremental_remove(index, old_row)
                        self._notify_before("end_remove")
                        self._notify_before("begin_insert", (new_idx, new_idx))
                        self._events.insert(new_idx, row)
                        self._incremental_insert(new_idx, row)
            else:
                self._notify_before("begin_reset")
                self._events[index] = row
                self._sort_in_place(by_image_index=self._is_images)
                self.rebuild_indices()
                new_idx = next((i for i, r in enumerate(self._events) if r is row), index)

            change = (
                EventChange("replace", (index,), (old_row,), (row,))
                if new_idx == index
                else EventChange("move", (index, new_idx), (old_row,), (row,))
            )
            self._finish_mutation(change)
            return new_idx

        self._events[index] = row
        if not self._dirty and self._index_valid:
            same_indexed = (
                isinstance(old_row, list)
                and isinstance(row, list)
                and len(old_row) >= 4
                and len(row) >= 4
                and old_row[:4] == row[:4]
                and (
                    not self._is_images
                    or (len(old_row) > _IMAGE_IDX_COL and len(row) > _IMAGE_IDX_COL and old_row[_IMAGE_IDX_COL] == row[_IMAGE_IDX_COL])
                )
            )
            if not same_indexed:
                self._incremental_remove(index, old_row)
                self._incremental_insert(index, row)

        self._finish_mutation(EventChange("replace", (index,), (old_row,), (row,)))
        return index

    def delete_indices(self, indices: Iterable[int]) -> list[tuple[int, list[Any]]]:
        """Remove events at indices and return removed (index, row) tuples in ascending index order."""
        n = len(self._events)
        normalized: set[int] = set()
        for raw_idx in indices:
            idx = raw_idx + n if raw_idx < 0 else raw_idx
            if idx < 0 or idx >= n:
                raise IndexError(f"event index {raw_idx} out of range for length {n}")
            normalized.add(idx)

        if not normalized:
            return []

        self._ensure_fresh()
        idx_list = sorted(normalized)
        removed = [(idx, self._events[idx]) for idx in idx_list]
        is_small_contiguous = (
            len(idx_list) <= 64
            and len(idx_list) < n
            and (idx_list[-1] - idx_list[0] + 1 == len(idx_list))
        )
        if is_small_contiguous:
            self._notify_before("begin_remove", (idx_list[0], idx_list[-1]))
        else:
            self._notify_before("begin_reset")

        if not self._dirty and self._index_valid and len(idx_list) <= 8:
            for idx in reversed(idx_list):
                self._incremental_remove(idx, self._events.pop(idx))
        else:
            self._events[:] = [row for i, row in enumerate(self._events) if i not in normalized]
            self._dirty = True

        self._finish_mutation(EventChange("delete", tuple(idx_list), tuple(r for _, r in removed), ()))
        return removed

    def replace_all(self, rows: Sequence[list[Any]], *, sort: bool = False) -> None:
        """Replace all events in-place while preserving list identity in pj[OBSERVATIONS][obs_id][EVENTS]."""
        self._notify_before("begin_reset")
        self._events[:] = list(rows)
        if sort:
            self._sort_in_place(by_image_index=False)
        self.rebuild_indices()
        self._finish_mutation(EventChange("reset", (), (), ()))

    def sort(self, *, by_image_index: bool = False) -> None:
        """Sort events in-place (x[:3] for MEDIA/LIVE; untouched for IMAGES unless by_image_index=True)."""
        self._notify_before("begin_reset")
        self._sort_in_place(by_image_index=by_image_index)
        self.rebuild_indices()
        self._finish_mutation(EventChange("sort", (), (), ()))

    def _first_row_index_at_key(self, key_val: Any, subject: str, code: str, mod: str) -> int:
        lo = bisect_left(self._state_keys, key_val)
        hi = bisect_right(self._state_keys, key_val)
        events = self._events
        for i in range(lo, hi):
            r = events[i]
            if r[_SUBJECT_COL] == subject and r[_CODE_COL] == code and r[_MODIFIER_COL] == mod:
                return i
        return hi

    def active_states_at(
        self,
        time_: Any,
        *,
        state_codes: Sequence[str],
        subjects: dict[str, dict[str, Any]],
        include_modifiers: bool = False,
    ) -> dict[str, list[str]]:
        """Resolve active state behaviors at time_ in O(S * B * log K) via sorted transition parity."""
        if _is_nan(time_):
            return {idx: [] for idx in subjects}

        self._ensure_fresh()
        if not self._events:
            return {idx: [] for idx in subjects}

        if not (self._index_valid and self._state_sorted and _is_orderable_number(time_)):
            return _legacy_active_states(state_codes, self._events, subjects, time_, include_modifiers, self._has_image_index)

        if not include_modifiers:
            sct = self._subj_code_times
            return {
                idx: [
                    code
                    for code in state_codes
                    if (ts := code_map.get(code)) is not None and (bisect_right(ts, time_) & 1)
                ]
                if (code_map := sct.get(subj_info[cfg.SUBJECT_NAME]))
                else []
                for idx, subj_info in subjects.items()
            }

        unique_codes = dict.fromkeys(state_codes)
        scmt = self._subj_code_mod_times
        result: dict[str, list[str]] = {}
        for idx, subj_info in subjects.items():
            subj_name = subj_info[cfg.SUBJECT_NAME]
            mod_code_map = scmt.get(subj_name)
            if not mod_code_map:
                result[idx] = []
                continue
            active = [
                (ts[0], code, mod)
                for code in unique_codes
                if (mod_map := mod_code_map.get(code))
                for mod, ts in mod_map.items()
                if bisect_right(ts, time_) & 1
            ]
            if len(active) > 1:
                active.sort(key=lambda item: item[0])
                if any(active[i][0] == active[i + 1][0] for i in range(len(active) - 1)):
                    active.sort(key=lambda item: (item[0], self._first_row_index_at_key(item[0], subj_name, item[1], item[2])))
            result[idx] = [f"{code} ({mod})" for _, code, mod in active]
        return result

    def cursor_row(self, time_pos: Any, *, tracking_cursor_above_event: bool = True) -> int | None:
        """Return the tracking cursor row for time_pos in O(log N), or None when events are empty/NaN."""
        self._ensure_fresh()
        n = len(self._events)
        if n == 0:
            return None
        if _is_nan(time_pos):
            return -1
        if self._is_images and self._has_nan_time:
            return None

        if self._index_valid and self._time_sorted and _is_orderable_number(time_pos):
            times = self._times
            if time_pos >= times[-1]:
                return n
            pos = bisect_right(times, time_pos)
            return -1 if pos == 0 else (pos - 1 if tracking_cursor_above_event else pos)

        return _legacy_cursor_row(self._events, time_pos, tracking_cursor_above_event)

    def has_duplicate(self, position: Any, subject: str, code: str) -> bool:
        """Return True iff an event with (position, subject, code) exists in O(log N)."""
        if not self._events or _is_nan(position):
            return False

        self._ensure_fresh()
        if self._index_valid and self._pos_sorted and _is_orderable_number(position):
            lo = bisect_left(self._positions, position)
            hi = bisect_right(self._positions, position)
            events = self._events
            return any(events[i][_SUBJECT_COL] == subject and events[i][_CODE_COL] == code for i in range(lo, hi))

        pos_col = self._pos_col
        return (position, subject, code) in ((row[pos_col], row[_SUBJECT_COL], row[_CODE_COL]) for row in self._events)


def lookup_store(events: list[list[Any]]) -> EventStore | None:
    """Return the active EventStore registered for events, or None if unmanaged."""
    ref = _STORE_BY_LIST_ID.get(id(events))
    if ref is None:
        return None
    store = ref()
    return store if store is not None and store._events is events else None


def for_window(window: Any, obs_id: str | None = None) -> EventStore:
    """Resolve the EventStore for a MainWindow or lightweight test stub."""
    target_obs_id = window.observationId if obs_id is None else obs_id
    getter = getattr(window, "get_event_store", None)
    return getter(target_obs_id) if callable(getter) else EventStore.for_observation(window.pj, target_obs_id)


def active_store_count() -> int:
    """Return the number of currently registered live EventStore instances."""
    return len(_STORE_BY_LIST_ID)
