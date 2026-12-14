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
_NAN_SENTINEL = object()
_SIG_FULL_LIMIT = 1024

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
    return not isinstance(value, bool) and (
        (isinstance(value, dec) and not value.is_nan()) or isinstance(value, int) or (isinstance(value, float) and not math.isnan(value))
    )


def _media_sort_key(row: list[Any]) -> tuple[Any, Any, Any]:
    return (row[_TIME_COL], row[_SUBJECT_COL], row[_CODE_COL])


def _fits_sorted(seq: list[Any], idx: int, value: Any) -> bool:
    return _is_orderable_number(value) and (idx == 0 or seq[idx - 1] <= value) and (idx == len(seq) or value <= seq[idx])


def _row_sig(row: Any) -> tuple[Any, ...]:
    if not isinstance(row, list):
        return (id(row),)
    n = len(row)
    if n == 0:
        return (id(row), 0)
    t = _NAN_SENTINEL if _is_nan(row[0]) else row[0]
    if n > _IMAGE_IDX_COL:
        p = _NAN_SENTINEL if _is_nan(row[_IMAGE_IDX_COL]) else row[_IMAGE_IDX_COL]
        return (id(row), n, t, row[1], row[2], row[3], p)
    return (id(row), n, t, *row[1:4])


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
    is_images: bool,
) -> dict[str, list[str]]:
    if _is_nan(time_):
        return {idx: [] for idx in subjects}
    check_index = (
        _IMAGE_IDX_COL if is_images and any(len(x) > _IMAGE_IDX_COL and _is_nan(x[_TIME_COL]) for x in events) else _TIME_COL
    )
    state_set = set(state_codes)
    current: dict[str, dict[Any, bool]] = {
        subjects[idx][cfg.SUBJECT_NAME]: ({} if include_modifiers else dict.fromkeys(state_codes, False)) for idx in subjects
    }
    for row in events:
        k = row[check_index]
        if not _is_orderable_number(k):
            continue
        if k > time_:
            break
        code = row[_CODE_COL]
        if code in state_set and (subj_map := current.get(row[_SUBJECT_COL])) is not None:
            key = (code, row[_MODIFIER_COL]) if include_modifiers else code
            subj_map[key] = not subj_map.get(key, False)
    if include_modifiers:
        return {
            idx: [f"{bm[0]} ({bm[1]})" for bm, active in current[subjects[idx][cfg.SUBJECT_NAME]].items() if active]
            for idx in subjects
        }
    return {idx: [b for b in state_codes if current[subjects[idx][cfg.SUBJECT_NAME]][b]] for idx in subjects}


def _legacy_cursor_row(events: Sequence[list[Any]], ct: Any, tracking_cursor_above_event: bool) -> int:
    last_t = events[-1][_TIME_COL]
    if _is_orderable_number(last_t) and ct >= last_t:
        return len(events)
    for idx in range(len(events) - 1):
        t0, t1 = events[idx][_TIME_COL], events[idx + 1][_TIME_COL]
        if _is_orderable_number(t0) and _is_orderable_number(t1) and t0 <= ct < t1:
            return idx if tracking_cursor_above_event else idx + 1
    return -1


class EventStore:
    """Single authoritative mutation boundary and O(log N) query index for one observation's events."""

    __slots__ = (
        "__weakref__", "_before_listeners", "_dirty", "_event_key_counts", "_events", "_first_row",
        "_has_image_index", "_has_nan_time", "_index_valid", "_is_images", "_listeners", "_nan_time_count",
        "_obs_type", "_pos_col", "_pos_sorted", "_positions", "_registered_id", "_revision", "_sig",
        "_state_key_col", "_state_keys", "_state_prefix_max", "_state_sorted", "_subj_code_mod_times",
        "_subj_code_times", "_time_runs", "_time_sorted", "_times", "_unsorted_ready", "_unsorted_scmt",
        "_unsorted_sct", "_weak_self",
    )

    def __init__(self, events: list[list[Any]], obs_type: str = cfg.LIVE) -> None:
        self._events, self._obs_type = events, obs_type
        self._is_images = obs_type in _IMAGES_TYPES
        self._pos_col = _IMAGE_IDX_COL if self._is_images else _TIME_COL
        self._listeners: list[EventListener] = []
        self._before_listeners: list[Callable[[str, tuple[int, ...]], None]] = []
        self._revision, self._nan_time_count = 0, 0
        self._dirty, self._sig = True, None
        self._index_valid = self._has_nan_time = self._time_sorted = self._pos_sorted = self._state_sorted = False
        self._has_image_index, self._state_key_col, self._unsorted_ready = self._is_images, _TIME_COL, False
        self._times, self._positions, self._state_keys, self._state_prefix_max = [], [], [], []
        self._time_runs: list[tuple[int, int]] = []
        self._subj_code_times: dict[str, dict[str, list[Any]]] = {}
        self._subj_code_mod_times: dict[str, dict[str, dict[str, list[Any]]]] = {}
        self._unsorted_sct: dict[str, dict[str, list[int]]] = {}
        self._unsorted_scmt: dict[str, dict[str, dict[str, list[int]]]] = {}
        self._first_row: dict[tuple[str, str, str], int] = {}
        self._event_key_counts: dict[tuple[Any, Any, Any], int] = {}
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
        self._registered_id, self._weak_self = list_id, ref
        _STORE_BY_LIST_ID[list_id] = ref

    def detach(self) -> None:
        """Unregister this store from the list-identity registry and clear listeners."""
        if self._registered_id is not None and _STORE_BY_LIST_ID.get(self._registered_id) is self._weak_self:
            _STORE_BY_LIST_ID.pop(self._registered_id, None)
        self._registered_id = self._weak_self = None
        self._listeners.clear()
        self._before_listeners.clear()

    @classmethod
    def for_observation(cls, pj: dict[str, Any], obs_id: str) -> EventStore:
        """Return the EventStore bound to pj[OBSERVATIONS][obs_id][EVENTS], creating one if needed."""
        obs = pj[cfg.OBSERVATIONS][obs_id]
        events, obs_type = obs[cfg.EVENTS], obs.get(cfg.TYPE, cfg.LIVE)
        existing = lookup_store(events)
        return existing if existing is not None and existing._obs_type == obs_type else cls(events, obs_type)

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
        events, n = self._events, len(self._events)
        if n == 0:
            return None
        if n <= _SIG_FULL_LIMIT:
            return tuple(_row_sig(r) for r in events)
        return (n, _row_sig(events[0]), _row_sig(events[n >> 2]), _row_sig(events[n >> 1]), _row_sig(events[(n * 3) >> 2]), _row_sig(events[-1]))

    def _ensure_fresh(self) -> None:
        external = self._snapshot_sig() != self._sig
        if self._dirty or external:
            self.rebuild_indices(bump_revision=external)

    def has_external_mutation(self) -> bool:
        """Return True when the underlying events list changed outside EventStore."""
        return self._snapshot_sig() != self._sig

    def _update_dup_key(self, row: list[Any], delta: int) -> None:
        p = row[self._pos_col]
        if _is_nan(p):
            return
        key = (p, row[_SUBJECT_COL], row[_CODE_COL])
        nxt = self._event_key_counts.get(key, 0) + delta
        if nxt <= 0:
            self._event_key_counts.pop(key, None)
        else:
            self._event_key_counts[key] = nxt

    def state_occurrence_parity(self, row_idx: int) -> int | None:
        """Return 0 (START) or 1 (STOP) parity for row_idx in O(log K), or None if unindexed."""
        self._ensure_fresh()
        if not self._index_valid or row_idx < 0 or row_idx >= len(self._events):
            return None
        row = self._events[row_idx]
        subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
        if self._state_sorted:
            ts = self._subj_code_mod_times.get(subj, {}).get(code, {}).get(mod)
            if not ts:
                return None
            key_val = self._state_keys[row_idx]
            before = bisect_left(ts, key_val)
            if bisect_right(ts, key_val) - before > 1:
                events = self._events
                for i in range(bisect_left(self._state_keys, key_val), row_idx):
                    r = events[i]
                    if r[_SUBJECT_COL] == subj and r[_CODE_COL] == code and r[_MODIFIER_COL] == mod:
                        before += 1
            return before & 1
        if self._unsorted_ready:
            rows = self._unsorted_scmt.get(subj, {}).get(code, {}).get(mod)
            return None if not rows else (bisect_left(rows, row_idx) & 1)
        return None

    def last_state_row_index(self, subject: str, code: str, modifier: str) -> int:
        """Return an upper-bound row index for the last occurrence of (subject, code, modifier), or -1 if none."""
        self._ensure_fresh()
        if not self._events:
            return -1
        if self._index_valid and self._state_sorted:
            ts = self._subj_code_mod_times.get(subject, {}).get(code, {}).get(modifier)
            return -1 if not ts else bisect_right(self._state_keys, ts[-1]) - 1
        if self._index_valid and self._unsorted_ready:
            rows = self._unsorted_scmt.get(subject, {}).get(code, {}).get(modifier)
            return -1 if not rows else rows[-1]
        return len(self._events) - 1

    def rebuild_indices(self, *, bump_revision: bool = False) -> None:
        """Rebuild all compact search and state-transition indices from self._events."""
        if bump_revision:
            self._revision += 1
        events, is_images, pos_col = self._events, self._is_images, self._pos_col
        self._dirty, self._sig, self._unsorted_ready = False, self._snapshot_sig(), False
        self._subj_code_times, self._subj_code_mod_times = {}, {}
        self._unsorted_sct, self._unsorted_scmt, self._first_row, self._event_key_counts = {}, {}, {}, {}
        self._state_prefix_max, self._time_runs = [], []

        if not events:
            self._index_valid = self._time_sorted = self._pos_sorted = self._state_sorted = True
            self._nan_time_count, self._has_nan_time, self._has_image_index, self._state_key_col = 0, False, is_images, _TIME_COL
            self._times = []
            self._positions = [] if is_images else self._times
            self._state_keys = self._times
            return

        min_len = (_IMAGE_IDX_COL + 1) if is_images else 4
        times: list[Any] = []
        positions: list[Any] = [] if is_images else times
        nan_time_count, time_sorted, pos_sorted = 0, True, True
        prev_t = prev_p = prev_mk = run_prev = None
        runs: list[tuple[int, int]] = []
        run_start: int | None = None
        key_counts = self._event_key_counts

        for idx, row in enumerate(events):
            if not isinstance(row, list) or len(row) < min_len:
                self._index_valid = self._time_sorted = self._pos_sorted = self._state_sorted = False
                self._nan_time_count = sum(1 for r in events if isinstance(r, list) and r and _is_nan(r[0]))
                self._has_nan_time, self._has_image_index = self._nan_time_count > 0, is_images
                self._times, self._positions, self._state_keys = [], [], []
                return

            t = row[_TIME_COL]
            if _is_orderable_number(t):
                if time_sorted and prev_t is not None and t < prev_t:
                    time_sorted = False
                elif time_sorted:
                    prev_t = t
                if run_start is None:
                    run_start, run_prev = idx, t
                elif t < run_prev:
                    if idx - 1 > run_start:
                        runs.append((run_start, idx - 1))
                    run_start, run_prev = idx, t
                else:
                    run_prev = t
            else:
                if _is_nan(t):
                    nan_time_count += 1
                time_sorted = False
                if run_start is not None:
                    if idx - 1 > run_start:
                        runs.append((run_start, idx - 1))
                    run_start = None
            times.append(t)

            if is_images:
                p = row[_IMAGE_IDX_COL]
                if not _is_orderable_number(p) or (pos_sorted and prev_p is not None and p < prev_p):
                    pos_sorted = False
                elif pos_sorted:
                    prev_p = p
                positions.append(p)
            elif not _is_orderable_number(t):
                pos_sorted = False
            elif pos_sorted:
                mk = (t, row[_SUBJECT_COL], row[_CODE_COL])
                if prev_mk is not None and mk < prev_mk:
                    pos_sorted = False
                else:
                    prev_mk = mk

            pv = row[pos_col]
            if not _is_nan(pv):
                dk = (pv, row[_SUBJECT_COL], row[_CODE_COL])
                key_counts[dk] = key_counts.get(dk, 0) + 1

        if run_start is not None and len(events) - 1 > run_start:
            runs.append((run_start, len(events) - 1))

        self._index_valid, self._nan_time_count, self._has_nan_time = True, nan_time_count, nan_time_count > 0
        self._has_image_index, self._time_sorted, self._pos_sorted = is_images, time_sorted, pos_sorted
        self._times, self._positions, self._time_runs = times, positions, ([] if time_sorted else runs)

        if is_images and self._has_nan_time:
            self._state_key_col, state_keys, state_sorted = _IMAGE_IDX_COL, positions, pos_sorted
        else:
            self._state_key_col, state_keys, state_sorted = _TIME_COL, times, time_sorted
        self._state_keys, self._state_sorted = state_keys, state_sorted

        if state_sorted:
            sct, scmt, first_row = self._subj_code_times, self._subj_code_mod_times, self._first_row
            for i, (row, key_val) in enumerate(zip(events, state_keys)):
                subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
                sct.setdefault(subj, {}).setdefault(code, []).append(key_val)
                scmt.setdefault(subj, {}).setdefault(code, {}).setdefault(mod, []).append(key_val)
                first_row.setdefault((subj, code, mod), i)
        elif all(_is_orderable_number(k) for k in state_keys):
            pmax, cur_max = [], state_keys[0]
            usct, uscmt = self._unsorted_sct, self._unsorted_scmt
            for i, (row, key_val) in enumerate(zip(events, state_keys)):
                cur_max = max(cur_max, key_val)
                pmax.append(cur_max)
                subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
                usct.setdefault(subj, {}).setdefault(code, []).append(i)
                uscmt.setdefault(subj, {}).setdefault(code, {}).setdefault(mod, []).append(i)
            self._state_prefix_max, self._unsorted_ready = pmax, True

    def _index_add_state(self, idx: int, row: list[Any], key_val: Any, *, shift: bool = True) -> None:
        subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
        for bucket in (
            self._subj_code_times.setdefault(subj, {}).setdefault(code, []),
            self._subj_code_mod_times.setdefault(subj, {}).setdefault(code, {}).setdefault(mod, []),
        ):
            if not bucket or bucket[-1] <= key_val:
                bucket.append(key_val)
            else:
                insort(bucket, key_val)
        first_row = self._first_row
        if shift:
            for k, v in first_row.items():
                if v >= idx:
                    first_row[k] = v + 1
        triple = (subj, code, mod)
        if triple not in first_row or idx < first_row[triple]:
            first_row[triple] = idx

    def _find_first_row_at(self, key_val: Any, subj: str, code: str, mod: str, skip_idx: int = -1) -> int:
        lo, hi, events = bisect_left(self._state_keys, key_val), bisect_right(self._state_keys, key_val), self._events
        for i in range(lo, hi):
            if i != skip_idx and events[i][_SUBJECT_COL] == subj and events[i][_CODE_COL] == code and events[i][_MODIFIER_COL] == mod:
                return i
        return hi

    def _index_remove_state(self, idx: int, row: list[Any], key_val: Any, *, shift: bool = True) -> bool:
        subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
        code_map, mod_code_map = self._subj_code_times.get(subj), self._subj_code_mod_times.get(subj)
        if code_map is None or mod_code_map is None:
            return False
        ts_list, mod_map = code_map.get(code), mod_code_map.get(code)
        mts = None if mod_map is None else mod_map.get(mod)
        if ts_list is None or mts is None or not _pop_sorted(ts_list, key_val) or not _pop_sorted(mts, key_val):
            return False
        if not ts_list:
            del code_map[code]
        if not mts:
            del mod_map[mod]
            if not mod_map:
                del mod_code_map[code]
        first_row, triple = self._first_row, (subj, code, mod)
        was_first = first_row.get(triple) == idx
        if shift:
            for k, v in first_row.items():
                if v > idx:
                    first_row[k] = v - 1
        if not mts:
            first_row.pop(triple, None)
        elif was_first:
            first_row[triple] = self._find_first_row_at(mts[0], subj, code, mod, skip_idx=-1 if shift else idx)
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
        return bisect_right(
            self._events, _media_sort_key(row), bisect_left(self._times, t), bisect_right(self._times, t), key=_media_sort_key
        )

    def _find_sorted_replace_idx(self, index: int, old_row: list[Any], row: list[Any]) -> int | None:
        if self._dirty or not (self._index_valid and self._pos_sorted):
            return None
        if self._is_images:
            if len(row) <= _IMAGE_IDX_COL or not _is_orderable_number(row[_IMAGE_IDX_COL]):
                return None
            old_k, new_k = old_row[_IMAGE_IDX_COL], row[_IMAGE_IDX_COL]
            if new_k == old_k:
                return index
            return (bisect_left(self._positions, new_k) - 1) if new_k > old_k else bisect_right(self._positions, new_k)
        if len(row) < 3 or not _is_orderable_number(row[_TIME_COL]):
            return None
        old_k, new_k = _media_sort_key(old_row), _media_sort_key(row)
        if new_k == old_k:
            return index
        t = row[_TIME_COL]
        lo, hi = bisect_left(self._times, t), bisect_right(self._times, t)
        if new_k > old_k:
            return bisect_left(self._events, new_k, lo, hi, key=_media_sort_key) - 1
        return bisect_right(self._events, new_k, lo, hi, key=_media_sort_key)

    def _incremental_insert(self, idx: int, row: list[Any], *, shift: bool = True) -> None:
        min_len = (_IMAGE_IDX_COL + 1) if self._is_images else 4
        if (
            self._dirty
            or not self._index_valid
            or not isinstance(row, list)
            or len(row) < min_len
            or (_is_nan(row[_TIME_COL]) and not self._has_nan_time)
        ):
            self._dirty = True
            return

        t = row[_TIME_COL]
        if _is_nan(t):
            self._nan_time_count += 1
            self._has_nan_time, self._time_sorted = True, False
        elif self._time_sorted and not _fits_sorted(self._times, idx, t):
            self._time_sorted = False
        self._times.insert(idx, t)

        if self._is_images:
            p = row[_IMAGE_IDX_COL]
            if self._pos_sorted and not _fits_sorted(self._positions, idx, p):
                self._pos_sorted = False
            self._positions.insert(idx, p)
        elif self._pos_sorted:
            mk, ev = (_media_sort_key(row) if _is_orderable_number(t) else None), self._events
            if mk is None or (idx > 0 and _media_sort_key(ev[idx - 1]) > mk) or (idx + 1 < len(ev) and mk > _media_sort_key(ev[idx + 1])):
                self._pos_sorted = False

        self._update_dup_key(row, 1)
        if not self._time_sorted:
            self._time_runs = []

        self._state_sorted, key_val = (
            (self._time_sorted, t) if self._state_key_col == _TIME_COL else (self._pos_sorted, row[_IMAGE_IDX_COL])
        )
        if self._state_sorted:
            self._index_add_state(idx, row, key_val, shift=shift)
        else:
            self._dirty = True

    def _incremental_remove(self, idx: int, old_row: list[Any], *, shift: bool = True) -> None:
        if self._dirty or not self._index_valid:
            self._dirty = True
            return
        old_t = self._times.pop(idx)
        old_p = self._positions.pop(idx) if self._is_images else old_t
        old_key = old_p if self._state_key_col == _IMAGE_IDX_COL else old_t
        self._update_dup_key(old_row, -1)
        if _is_nan(old_t):
            self._nan_time_count = max(0, self._nan_time_count - 1)
            self._has_nan_time = self._nan_time_count > 0
            if not self._has_nan_time:
                self._dirty = True
                return
        if not self._state_sorted or not self._index_remove_state(idx, old_row, old_key, shift=shift):
            self._dirty = True

    def _sort_in_place(self, *, by_image_index: bool) -> None:
        if not self._events:
            return
        if self._is_images:
            if by_image_index and all(isinstance(r, list) and len(r) > _IMAGE_IDX_COL and _is_orderable_number(r[_IMAGE_IDX_COL]) for r in self._events):
                self._events.sort(key=lambda x: x[_IMAGE_IDX_COL])
        elif all(isinstance(r, list) and len(r) >= 3 and _is_orderable_number(r[_TIME_COL]) for r in self._events):
            self._events.sort(key=_media_sort_key)

    def insert(self, row: list[Any], *, index: int | None = None, keep_sorted: bool = False) -> int:
        """Insert one event row and return its inserted index."""
        self._ensure_fresh()
        if keep_sorted:
            idx = self._find_sorted_insert_idx(row)
            if idx is None:
                old_rows = tuple(r[:] for r in self._events)
                self._notify_before("begin_reset")
                self._events.append(row)
                self._sort_in_place(by_image_index=self._is_images)
                self.rebuild_indices()
                idx = next((i for i in range(len(self._events) - 1, -1, -1) if self._events[i] is row), len(self._events) - 1)
                self._finish_mutation(EventChange("reset", (), old_rows, tuple(r[:] for r in self._events)))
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
            self._notify_before("begin_insert", (start, start + len(rows_list) - 1))
            self._events.extend(rows_list)
            if not self._dirty and self._index_valid and len(rows_list) <= 32:
                for offset, row in enumerate(rows_list):
                    self._incremental_insert(start + offset, row)
            else:
                self.rebuild_indices()
            indices = list(range(start, start + len(rows_list)))
            self._finish_mutation(EventChange("insert", tuple(indices), (), tuple(rows_list)))
            return indices

        orderable_rows = (
            all(isinstance(r, list) and len(r) > _IMAGE_IDX_COL and _is_orderable_number(r[_IMAGE_IDX_COL]) for r in rows_list)
            if self._is_images
            else all(isinstance(r, list) and len(r) >= 3 and _is_orderable_number(r[_TIME_COL]) for r in rows_list)
        )
        if self._index_valid and self._pos_sorted and orderable_rows and len(rows_list) <= 64:
            self._notify_before("begin_reset")
            key_fn = (lambda item: item[1][_IMAGE_IDX_COL]) if self._is_images else (lambda item: _media_sort_key(item[1]))
            out_indices = [0] * len(rows_list)
            inserted_positions, inserted_rows = [], []
            for orig_pos, row in sorted(enumerate(rows_list), key=key_fn):
                idx = self._find_sorted_insert_idx(row)
                idx = len(self._events) if idx is None else idx
                self._events.insert(idx, row)
                self._incremental_insert(idx, row)
                out_indices[orig_pos] = idx
                inserted_positions.append(idx)
                inserted_rows.append(row)
            self._finish_mutation(EventChange("insert", tuple(inserted_positions), (), tuple(inserted_rows)))
            return out_indices

        old_rows = tuple(r[:] for r in self._events)
        self._notify_before("begin_reset")
        marker = object()
        combined = [(r, marker) for r in self._events] + [(r, i) for i, r in enumerate(rows_list)]
        if self._is_images:
            if all(isinstance(r, list) and len(r) > _IMAGE_IDX_COL and _is_orderable_number(r[_IMAGE_IDX_COL]) for r, _ in combined):
                combined.sort(key=lambda item: item[0][_IMAGE_IDX_COL])
        elif all(isinstance(r, list) and len(r) >= 3 and _is_orderable_number(r[_TIME_COL]) for r, _ in combined):
            combined.sort(key=lambda item: _media_sort_key(item[0]))
        self._events[:] = [r for r, _ in combined]
        out_indices = [0] * len(rows_list)
        for final_idx, (_, tag) in enumerate(combined):
            if tag is not marker:
                out_indices[tag] = final_idx
        self.rebuild_indices()
        self._finish_mutation(EventChange("reset", (), old_rows, tuple(r[:] for r in self._events)))
        return out_indices

    def _same_indexed(self, old_row: list[Any], row: list[Any]) -> bool:
        if not (isinstance(old_row, list) and isinstance(row, list) and len(old_row) >= 4 and len(row) >= 4):
            return False
        if _is_nan(old_row[0]) != _is_nan(row[0]) or (not _is_nan(old_row[0]) and old_row[0] != row[0]) or old_row[1:4] != row[1:4]:
            return False
        return not self._is_images or (
            len(old_row) > _IMAGE_IDX_COL and len(row) > _IMAGE_IDX_COL and old_row[_IMAGE_IDX_COL] == row[_IMAGE_IDX_COL]
        )

    def replace(self, index: int, row: list[Any], *, keep_sorted: bool = False) -> int:
        """Replace the event at index, repositioning if keep_sorted=True and the sort key changed."""
        n = len(self._events)
        index = index + n if index < 0 else index
        if index < 0 or index >= n:
            raise IndexError(f"event index {index} out of range for length {n}")

        self._ensure_fresh()
        old_row = self._events[index]

        if keep_sorted:
            new_idx = self._find_sorted_replace_idx(index, old_row, row)
            if new_idx is None:
                old_rows = tuple(r[:] for r in self._events)
                self._notify_before("begin_reset")
                self._events[index] = row
                self._sort_in_place(by_image_index=self._is_images)
                self.rebuild_indices()
                new_idx = next((i for i, r in enumerate(self._events) if r is row), index)
                self._finish_mutation(EventChange("reset", (), old_rows, tuple(r[:] for r in self._events)))
                return new_idx
            if new_idx != index:
                self._notify_before("begin_remove", (index, index))
                self._events.pop(index)
                self._incremental_remove(index, old_row)
                self._notify_before("end_remove")
                self._notify_before("begin_insert", (new_idx, new_idx))
                self._events.insert(new_idx, row)
                self._incremental_insert(new_idx, row)
                self._finish_mutation(EventChange("move", (index, new_idx), (old_row,), (row,)))
                return new_idx

        self._events[index] = row
        if not self._dirty and self._index_valid and not self._same_indexed(old_row, row):
            self._incremental_remove(index, old_row, shift=False)
            self._incremental_insert(index, row, shift=False)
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
        if len(idx_list) <= 64 and len(idx_list) < n and (idx_list[-1] - idx_list[0] + 1 == len(idx_list)):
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

    def unpaired_states_in_range(
        self, state_codes: Iterable[str], min_time: Any, max_time: Any | None = None
    ) -> list[tuple[str, str, str]]:
        """Return (subject, code, modifier) triples with odd occurrence count in [min_time, max_time)."""
        self._ensure_fresh()
        state_set = set(state_codes)
        if (
            self._index_valid
            and self._state_sorted
            and self._state_key_col == _TIME_COL
            and _is_orderable_number(min_time)
            and (max_time is None or _is_orderable_number(max_time))
        ):
            return [
                (subj, code, mod)
                for subj in sorted(self._subj_code_mod_times)
                for code in sorted(c for c in self._subj_code_mod_times[subj] if c in state_set)
                for mod, ts in self._subj_code_mod_times[subj][code].items()
                if ((len(ts) if max_time is None else bisect_left(ts, max_time)) - bisect_left(ts, min_time)) & 1
            ]

        counts: dict[tuple[str, str, str], int] = {}
        for row in self._events:
            t = row[_TIME_COL]
            if _is_orderable_number(t) and t >= min_time and (max_time is None or t < max_time) and row[_CODE_COL] in state_set:
                key = (row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL])
                counts[key] = counts.get(key, 0) + 1
        active = [k for k, cnt in counts.items() if cnt & 1]
        active.sort(key=lambda k: (k[0], k[1]))
        return active

    def active_states_at(
        self,
        time_: Any,
        *,
        state_codes: Sequence[str],
        subjects: dict[str, dict[str, Any]],
        include_modifiers: bool = False,
    ) -> dict[str, list[str]]:
        """Resolve active state behaviors at time_ in O(S * B * log K) via transition parity."""
        if _is_nan(time_):
            return {idx: [] for idx in subjects}
        self._ensure_fresh()
        if not self._events:
            return {idx: [] for idx in subjects}

        if self._index_valid and _is_orderable_number(time_) and (self._state_sorted or self._unsorted_ready):
            if self._state_sorted:
                sct, scmt, bound, bisect_fn = self._subj_code_times, self._subj_code_mod_times, time_, bisect_right
            else:
                sct, scmt, bound, bisect_fn = self._unsorted_sct, self._unsorted_scmt, bisect_right(self._state_prefix_max, time_), bisect_left

            if not include_modifiers:
                return {
                    idx: [code for code in state_codes if (seq := code_map.get(code)) is not None and (bisect_fn(seq, bound) & 1)]
                    if (code_map := sct.get(subj_info[cfg.SUBJECT_NAME]))
                    else []
                    for idx, subj_info in subjects.items()
                }

            unique_codes, first_row, is_sorted = dict.fromkeys(state_codes), self._first_row, self._state_sorted
            result: dict[str, list[str]] = {}
            for idx, subj_info in subjects.items():
                subj_name = subj_info[cfg.SUBJECT_NAME]
                mod_code_map = scmt.get(subj_name)
                if not mod_code_map:
                    result[idx] = []
                    continue
                active = [
                    (first_row[(subj_name, code, mod)] if is_sorted else seq[0], code, mod)
                    for code in unique_codes
                    if (mod_map := mod_code_map.get(code))
                    for mod, seq in mod_map.items()
                    if bisect_fn(seq, bound) & 1
                ]
                if len(active) > 1:
                    active.sort()
                result[idx] = [f"{code} ({mod})" for _, code, mod in active]
            return result

        return _legacy_active_states(state_codes, self._events, subjects, time_, include_modifiers, self._is_images)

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

        if self._index_valid and _is_orderable_number(time_pos):
            times = self._times
            if self._time_sorted:
                if time_pos >= times[-1]:
                    return n
                pos = bisect_right(times, time_pos)
                return -1 if pos == 0 else (pos - 1 if tracking_cursor_above_event else pos)
            if _is_orderable_number(times[-1]) and time_pos >= times[-1]:
                return n
            for s, e in self._time_runs:
                if times[s] <= time_pos < times[e]:
                    pos = bisect_right(times, time_pos, s, e + 1)
                    if s < pos <= e:
                        return pos - 1 if tracking_cursor_above_event else pos
            return -1

        return _legacy_cursor_row(self._events, time_pos, tracking_cursor_above_event)

    def has_duplicate(self, position: Any, subject: str, code: str) -> bool:
        """Return True iff an event with (position, subject, code) exists in O(1)."""
        if not self._events or _is_nan(position):
            return False
        self._ensure_fresh()
        if self._index_valid:
            return (position, subject, code) in self._event_key_counts
        pos_col = self._pos_col
        return (position, subject, code) in ((row[pos_col], row[_SUBJECT_COL], row[_CODE_COL]) for row in self._events)


def lookup_store(events: list[list[Any]]) -> EventStore | None:
    """Return the active EventStore registered for events, or None if unmanaged."""
    ref = _STORE_BY_LIST_ID.get(id(events))
    store = None if ref is None else ref()
    return store if store is not None and store._events is events else None


def for_window(window: Any, obs_id: str | None = None) -> EventStore:
    """Resolve the EventStore for a MainWindow or lightweight test stub."""
    target_obs_id = window.observationId if obs_id is None else obs_id
    getter = getattr(window, "get_event_store", None)
    return getter(target_obs_id) if callable(getter) else EventStore.for_observation(window.pj, target_obs_id)


def active_store_count() -> int:
    """Return the number of currently registered live EventStore instances."""
    return len(_STORE_BY_LIST_ID)
