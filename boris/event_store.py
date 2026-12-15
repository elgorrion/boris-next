# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Authoritative observation event mutation boundary and O(log N) indices."""

from __future__ import annotations

import math
import weakref
from array import array
from bisect import bisect_left, bisect_right, insort
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal as dec
from heapq import heappop, heappush
from typing import Any, Literal

from . import config as cfg

_TIME_COL = cfg.EVENT_TIME_FIELD_IDX
_SUBJECT_COL = cfg.EVENT_SUBJECT_FIELD_IDX
_CODE_COL = cfg.EVENT_BEHAVIOR_FIELD_IDX
_MODIFIER_COL = cfg.EVENT_MODIFIER_FIELD_IDX
_IMAGE_IDX_COL = cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_INDEX]
_IMAGES_TYPES = (cfg.IMAGES, cfg.VIEWER_IMAGES)
_NAN_SENTINEL = object()
_NEG_INF = dec("-Infinity")
_SIG_FULL_LIMIT = 1024

ChangeKind = Literal["insert", "replace", "move", "delete", "reset", "sort"]


@dataclass(frozen=True, slots=True)
class EventChange:
    """Typed mutation notification emitted by EventStore."""

    kind: ChangeKind
    indices: tuple[int, ...]
    old_rows: tuple[list[Any], ...] = ()
    new_rows: tuple[list[Any], ...] = ()
    order: Sequence[int] = ()


EventListener = Callable[[EventChange], None]
_STORE_BY_LIST_ID: dict[int, weakref.ReferenceType[EventStore]] = {}


def _is_nan(value: Any) -> bool:
    return (isinstance(value, dec) and value.is_nan()) or (isinstance(value, float) and math.isnan(value))


def _is_orderable_number(value: Any) -> bool:
    return not isinstance(value, bool) and (
        (isinstance(value, dec) and not value.is_nan()) or isinstance(value, int) or (isinstance(value, float) and not math.isnan(value))
    )


def _match_key(value: Any, sample: Any) -> Any:
    if isinstance(sample, dec) and isinstance(value, float):
        if math.isnan(value):
            return value
        return (dec("Infinity") if value > 0 else _NEG_INF) if math.isinf(value) else dec(str(value))
    return value


def _bin_closed_spans(ts_f: list[float], lo_c: int, hi_c: int, v0: float, v1: float, max_bins: int) -> list[tuple[Any, Any, bool]]:
    if (span := v1 - v0) <= 0.0:
        return []
    n_bins = max(1, int(max_bins))
    bin_w, inv_bin_w, last_b = span / n_bins, n_bins / span, n_bins - 1
    spans: list[tuple[Any, Any, bool]] = []
    b, cur, run_start, run_end, _bisect = 0, lo_c, None, 0.0, bisect_left
    while b < n_bins:
        b_start, b_end = v0 + b * bin_w, v1 if b == last_b else v0 + (b + 1) * bin_w
        idx = cur = _bisect(ts_f, b_start, cur, hi_c)
        if idx & 1 or (idx < hi_c and (next_t := ts_f[idx]) <= b_end):
            end_t = ts_f[idx if (idx & 1) else idx + 1]
            eb = last_b if end_t >= v1 else int((end_t - v0) * inv_bin_w)
            end_b = b if eb < b else min(eb, last_b)
            if run_start is None:
                run_start = b_start
            run_end, b = v1 if end_b == last_b else v0 + (end_b + 1) * bin_w, end_b + 1
        elif idx >= hi_c:
            break
        else:
            if run_start is not None:
                spans.append((run_start, run_end, False))
                run_start = None
            nb = int((next_t - v0) * inv_bin_w)
            b = nb if nb > b else b + 1
    if run_start is not None:
        spans.append((run_start, run_end, False))
    return spans


def _bin_point_timestamps(ts_f: list[float], ts_orig: list[Any], lo: int, hi: int, v0: float, v1: float, max_bins: int) -> list[Any]:
    if (span := v1 - v0) <= 0.0:
        return [ts_orig[lo]] if lo < hi else []
    n_bins = max(1, int(max_bins))
    bin_w, inv_bin_w, last_b = span / n_bins, n_bins / span, n_bins - 1
    out, cur, _bisect = [], lo, bisect_left
    while cur < hi:
        out.append(ts_orig[cur])
        b = max(int((ts_f[cur] - v0) * inv_bin_w), 0)
        if b >= last_b:
            break
        cur = _bisect(ts_f, v0 + (b + 1) * bin_w, cur + 1, hi)
    return out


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


def _build_cursor_envelope(times: list[Any]) -> tuple[list[Any], list[int]]:
    """Build exact O(log N) piecewise-constant lookup for min {i : times[i] <= ct < times[i+1]}."""
    intervals = [
        (t0, t1, i)
        for i in range(len(times) - 1)
        if _is_orderable_number(t0 := times[i]) and _is_orderable_number(t1 := times[i + 1]) and t0 < t1
    ]
    if not intervals:
        return [], []
    intervals.sort(key=lambda item: item[0])
    heap: list[tuple[int, Any]] = []
    xs, vals, ptr, m, cur = [], [], 0, len(intervals), -1
    while ptr < m or heap:
        x = heap[0][1] if heap and (ptr == m or heap[0][1] <= intervals[ptr][0]) else intervals[ptr][0]
        while heap and heap[0][1] <= x:
            heappop(heap)
        while ptr < m and intervals[ptr][0] == x:
            heappush(heap, (intervals[ptr][2], intervals[ptr][1]))
            ptr += 1
        if (nxt := heap[0][0] if heap else -1) != cur:
            xs.append(x)
            vals.append(nxt)
            cur = nxt
    return xs, vals


class EventStore:
    """Single authoritative mutation boundary and O(log N) query index for one observation's events.

    ``store.events`` aliases the plain Python ``list`` inside ``pj[OBSERVATIONS][obs_id][EVENTS]``
    for ``.boris`` interchange compatibility. Mutate events exclusively through ``EventStore``
    methods; any external in-place edit on lists above ``_SIG_FULL_LIMIT`` (1,024 rows) must call
    ``store.rebuild_indices()``, because O(1) full-list external-mutation detection on a built-in
    Python ``list`` is impossible without violating the ``< 0.5 ms`` O(log N) playback budget.
    """

    __slots__ = (
        "__weakref__", "_before_listeners", "_cursor_vals", "_cursor_xs", "_dirty", "_event_key_counts",
        "_events", "_first_row", "_float_cache_rev", "_has_image_index", "_has_nan_time", "_index_valid",
        "_is_images", "_lane_float_cache", "_listeners", "_nan_time_count", "_obs_type", "_pos_col",
        "_pos_sorted", "_positions", "_registered_id", "_revision", "_sig", "_state_key_col",
        "_state_keys", "_state_prefix_max", "_state_sorted", "_subj_code_mod_times", "_subj_code_times",
        "_time_sorted", "_times", "_unsorted_has_skipped", "_unsorted_ready", "_unsorted_scmt",
        "_unsorted_sct", "_unsorted_time_scmt", "_weak_self",
    )

    def __init__(self, events: list[list[Any]], obs_type: str = cfg.LIVE) -> None:
        self._events, self._obs_type, self._is_images = events, obs_type, obs_type in _IMAGES_TYPES
        self._pos_col = _IMAGE_IDX_COL if self._is_images else _TIME_COL
        self._listeners: list[EventListener] = []
        self._before_listeners: list[Callable[[str, tuple[int, ...]], None]] = []
        self._revision = self._nan_time_count = 0
        self._dirty, self._sig = True, None
        self._index_valid = self._has_nan_time = self._time_sorted = self._pos_sorted = self._state_sorted = False
        self._has_image_index, self._state_key_col = self._is_images, _TIME_COL
        self._unsorted_ready = self._unsorted_has_skipped = False
        self._times, self._positions, self._state_keys, self._state_prefix_max = [], [], [], []
        self._cursor_xs, self._cursor_vals = [], []
        self._subj_code_times, self._subj_code_mod_times = {}, {}
        self._unsorted_sct, self._unsorted_scmt, self._unsorted_time_scmt = {}, {}, None
        self._first_row, self._event_key_counts = {}, {}
        self._float_cache_rev, self._lane_float_cache = -1, {}
        self._registered_id = self._weak_self = None
        self._register()
        self.rebuild_indices(bump_revision=False)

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

    def _state_occ_pos(self, row_idx: int) -> tuple[int, list[Any], bool] | None:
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
            return before, ts, True
        if self._unsorted_ready and not self._unsorted_has_skipped:
            rows = self._unsorted_scmt.get(subj, {}).get(code, {}).get(mod)
            return None if not rows else (bisect_left(rows, row_idx), rows, False)
        return None

    def state_occurrence_parity(self, row_idx: int) -> int | None:
        """Return 0 (START) or 1 (STOP) parity for row_idx in O(log K), or None if unindexed."""
        info = self._state_occ_pos(row_idx)
        return None if info is None else (info[0] & 1)

    def state_pair_end_time(self, row_idx: int) -> Any | None:
        """Return the matching STOP time for a paired START row_idx in O(log K), or None."""
        info = self._state_occ_pos(row_idx)
        if info is None or (info[0] & 1) != 0 or info[0] + 1 >= len(info[1]):
            return None
        if info[2]:
            return info[1][info[0] + 1] if self._state_key_col == _TIME_COL else None
        return self._events[info[1][info[0] + 1]][_TIME_COL] if info[1][info[0]] == row_idx else None

    def last_state_row_index(self, subject: str, code: str, modifier: str) -> int:
        """Return an upper-bound row index for the last occurrence of (subject, code, modifier), or -1 if none."""
        self._ensure_fresh()
        if not self._events:
            return -1
        if self._index_valid and self._state_sorted:
            ts = self._subj_code_mod_times.get(subject, {}).get(code, {}).get(modifier)
            return -1 if not ts else bisect_right(self._state_keys, ts[-1]) - 1
        if self._index_valid and self._unsorted_ready and not self._unsorted_has_skipped:
            rows = self._unsorted_scmt.get(subject, {}).get(code, {}).get(modifier)
            return -1 if not rows else rows[-1]
        return len(self._events) - 1

    def rebuild_indices(self, *, bump_revision: bool = True) -> None:
        """Rebuild all compact search and state-transition indices from self._events."""
        if bump_revision:
            self._revision += 1
        events, is_images, pos_col = self._events, self._is_images, self._pos_col
        self._dirty, self._sig = False, self._snapshot_sig()
        self._unsorted_ready = self._unsorted_has_skipped = False
        self._subj_code_times, self._subj_code_mod_times = {}, {}
        self._unsorted_sct, self._unsorted_scmt, self._unsorted_time_scmt = {}, {}, None
        self._first_row, self._event_key_counts = {}, {}
        self._lane_float_cache.clear()
        self._state_prefix_max, self._cursor_xs, self._cursor_vals = [], [], []

        if not events:
            self._index_valid = self._time_sorted = self._pos_sorted = self._state_sorted = True
            self._nan_time_count, self._has_nan_time, self._has_image_index, self._state_key_col = 0, False, is_images, _TIME_COL
            self._times = self._state_keys = []
            self._positions = [] if is_images else self._times
            return

        min_len, times = (_IMAGE_IDX_COL + 1) if is_images else 4, []
        positions = [] if is_images else times
        nan_time_count, time_sorted, pos_sorted, prev_t, prev_p, prev_mk, key_counts = 0, True, True, None, None, None, self._event_key_counts

        for row in events:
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
            else:
                if _is_nan(t):
                    nan_time_count += 1
                time_sorted = False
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

        self._index_valid, self._nan_time_count, self._has_nan_time = True, nan_time_count, nan_time_count > 0
        self._has_image_index, self._time_sorted, self._pos_sorted = is_images, time_sorted, pos_sorted
        self._times, self._positions = times, positions
        if not time_sorted and not (is_images and self._has_nan_time):
            self._cursor_xs, self._cursor_vals = _build_cursor_envelope(times)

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
        else:
            pmax, cur_max, skipped, usct, uscmt = [], _NEG_INF, False, self._unsorted_sct, self._unsorted_scmt
            for i, (row, key_val) in enumerate(zip(events, state_keys)):
                if _is_orderable_number(key_val):
                    cur_max = max(cur_max, key_val)
                    subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
                    usct.setdefault(subj, {}).setdefault(code, []).append(i)
                    uscmt.setdefault(subj, {}).setdefault(code, {}).setdefault(mod, []).append(i)
                else:
                    skipped = True
                pmax.append(cur_max)
            self._state_prefix_max, self._unsorted_ready, self._unsorted_has_skipped = pmax, True, skipped

    def _index_add_state(self, idx: int, row: list[Any], key_val: Any, *, shift: bool = True) -> None:
        subj, code, mod = row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL]
        for bucket in (
            self._subj_code_times.setdefault(subj, {}).setdefault(code, []),
            self._subj_code_mod_times.setdefault(subj, {}).setdefault(code, {}).setdefault(mod, []),
        ):
            bucket.append(key_val) if (not bucket or bucket[-1] <= key_val) else insort(bucket, key_val)
        if self._lane_float_cache and self._state_key_col == _TIME_COL:
            kf = float(key_val)
            for ck in ((False, (subj, code, "")), (True, (subj, code, mod))):
                if (fc := self._lane_float_cache.get(ck)) is not None:
                    fc.append(kf) if (not fc or fc[-1] <= kf) else insort(fc, kf)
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
        if self._lane_float_cache and self._state_key_col == _TIME_COL:
            kf = float(key_val)
            for ck, backing in (((False, (subj, code, "")), ts_list), ((True, (subj, code, mod)), mts)):
                if (fc := self._lane_float_cache.get(ck)) is not None and (not backing or not _pop_sorted(fc, kf)):
                    del self._lane_float_cache[ck]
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
            self._cursor_xs, self._cursor_vals = [], []
            if not (self._is_images and self._has_nan_time):
                self._dirty = True
                return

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

    def _row_orderable(self, row: Any, *, by_image_index: bool | None = None) -> bool:
        use_img = self._is_images if by_image_index is None else (self._is_images and by_image_index)
        return isinstance(row, list) and (
            (len(row) > _IMAGE_IDX_COL and _is_orderable_number(row[_IMAGE_IDX_COL]))
            if use_img
            else (len(row) >= 3 and _is_orderable_number(row[_TIME_COL]))
        )

    def _sort_key_fn(self, *, by_image_index: bool) -> Callable[[list[Any]], Any] | None:
        return ((lambda r: r[_IMAGE_IDX_COL]) if by_image_index else None) if self._is_images else _media_sort_key

    def _sort_existing_minimal(self, *, by_image_index: bool) -> bool:
        """Sort self._events in place using minimal replace (<=64 moved) or index-permutation delta."""
        events = self._events
        if not events:
            return True
        if (key_fn := self._sort_key_fn(by_image_index=by_image_index)) is None or not all(
            self._row_orderable(r, by_image_index=by_image_index) for r in events
        ):
            return False
        order = sorted(range(len(events)), key=lambda i: key_fn(events[i]))
        moved = [i for i, orig in enumerate(order) if i != orig]
        if not moved:
            if self._dirty or not self._pos_sorted:
                self.rebuild_indices(bump_revision=False)
            return True
        if len(moved) <= 64:
            old_rows, new_rows = tuple(events[i] for i in moved), tuple(events[order[i]] for i in moved)
            for i, row in zip(moved, new_rows):
                events[i] = row
            self.rebuild_indices(bump_revision=False)
            self._finish_mutation(EventChange("replace", tuple(moved), old_rows, new_rows))
        else:
            order_arr = array("I", order)
            self._notify_before("begin_reset")
            events[:] = [events[i] for i in order]
            self.rebuild_indices(bump_revision=False)
            self._finish_mutation(EventChange("sort", (), (), (), order_arr))
        return True

    def apply_permutation(self, order: Sequence[int], *, inverse: bool = False) -> None:
        """Reorder self._events by permutation order (or its inverse) without copying rows."""
        events, n = self._events, len(self._events)
        if len(order) != n or n == 0:
            return
        if inverse:
            perm = [0] * n
            for new_i, old_i in enumerate(order):
                perm[old_i] = new_i
        else:
            perm = list(order)
        self._notify_before("begin_reset")
        events[:] = [events[i] for i in perm]
        self.rebuild_indices(bump_revision=False)
        self._finish_mutation(EventChange("sort", (), (), (), array("I", perm)))

    def insert(self, row: list[Any], *, index: int | None = None, keep_sorted: bool = False) -> int:
        """Insert one event row and return its inserted index."""
        self._ensure_fresh()
        if keep_sorted:
            idx = self._find_sorted_insert_idx(row)
            if idx is None:
                if self._row_orderable(row) and self._sort_existing_minimal(by_image_index=self._is_images):
                    idx = self._find_sorted_insert_idx(row)
                if idx is None:
                    idx = len(self._events)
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
        orderable_rows = keep_sorted and all(self._row_orderable(r) for r in rows_list)
        if orderable_rows and not (self._index_valid and self._pos_sorted):
            self._sort_existing_minimal(by_image_index=self._is_images)

        if not (keep_sorted and self._index_valid and self._pos_sorted and orderable_rows):
            start = len(self._events)
            self._notify_before("begin_insert", (start, start + len(rows_list) - 1))
            self._events.extend(rows_list)
            if not self._dirty and self._index_valid and len(rows_list) <= 32:
                for offset, row in enumerate(rows_list):
                    self._incremental_insert(start + offset, row)
            else:
                self.rebuild_indices(bump_revision=False)
            indices = list(range(start, start + len(rows_list)))
            self._finish_mutation(EventChange("insert", tuple(indices), (), tuple(rows_list)))
            return indices

        self._notify_before("begin_reset")
        out_indices = [0] * len(rows_list)
        inserted_positions, inserted_rows = [], []
        if len(rows_list) <= 64:
            key_fn = (lambda item: item[1][_IMAGE_IDX_COL]) if self._is_images else (lambda item: _media_sort_key(item[1]))
            for orig_pos, row in sorted(enumerate(rows_list), key=key_fn):
                if self._dirty:
                    self.rebuild_indices(bump_revision=False)
                idx = len(self._events) if (pos := self._find_sorted_insert_idx(row)) is None else pos
                self._events.insert(idx, row)
                self._incremental_insert(idx, row)
                out_indices[orig_pos] = idx
                inserted_positions.append(idx)
                inserted_rows.append(row)
            if self._dirty:
                self.rebuild_indices(bump_revision=False)
        else:
            marker = object()
            combined = [(r, marker) for r in self._events] + [(r, i) for i, r in enumerate(rows_list)]
            combined.sort(key=(lambda item: item[0][_IMAGE_IDX_COL]) if self._is_images else (lambda item: _media_sort_key(item[0])))
            self._events[:] = [r for r, _ in combined]
            for final_idx, (r, tag) in enumerate(combined):
                if tag is not marker:
                    out_indices[tag] = final_idx
                    inserted_positions.append(final_idx)
                    inserted_rows.append(r)
            self.rebuild_indices(bump_revision=False)
        self._finish_mutation(EventChange("insert", tuple(inserted_positions), (), tuple(inserted_rows)))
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
                self._events[index] = row
                self._dirty = True
                self._finish_mutation(EventChange("replace", (index,), (old_row,), (row,)))
                self._sort_existing_minimal(by_image_index=self._is_images)
                return next((i for i, r in enumerate(self._events) if r is row), index)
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
        if sort and (key_fn := self._sort_key_fn(by_image_index=False)) is not None and all(
            self._row_orderable(r, by_image_index=False) for r in self._events
        ):
            self._events.sort(key=key_fn)
        self.rebuild_indices(bump_revision=False)
        self._finish_mutation(EventChange("reset", (), (), ()))

    def sort(self, *, by_image_index: bool = False) -> None:
        """Sort events in-place (x[:3] for MEDIA/LIVE; untouched for IMAGES unless by_image_index=True)."""
        self._ensure_fresh()
        self._sort_existing_minimal(by_image_index=by_image_index)

    def _last_row_at(self, key_val: Any, subj: str, code: str, mod: str) -> int:
        lo, hi, events = bisect_left(self._state_keys, key_val), bisect_right(self._state_keys, key_val), self._events
        for i in range(hi - 1, lo - 1, -1):
            r = events[i]
            if r[_SUBJECT_COL] == subj and r[_CODE_COL] == code and r[_MODIFIER_COL] == mod:
                return i
        return lo

    def _ensure_unsorted_time_scmt(self) -> dict[str, dict[str, dict[str, tuple[list[Any], list[int]]]]]:
        if self._unsorted_time_scmt is None:
            times = self._times

            def _split(idxs: list[int]) -> tuple[list[Any], list[int]]:
                pairs = sorted((times[i], i) for i in idxs)
                return [t for t, _ in pairs], [i for _, i in pairs]

            self._unsorted_time_scmt = {
                s: {c: {m: _split(idxs) for m, idxs in mm.items()} for c, mm in cm.items()}
                for s, cm in self._unsorted_scmt.items()
            }
        return self._unsorted_time_scmt

    def unpaired_states_in_range(
        self, state_codes: Iterable[str], min_time: Any, max_time: Any | None = None
    ) -> list[tuple[str, str, str]]:
        """Return (subject, code, modifier) triples with odd occurrence count in [min_time, max_time)."""
        self._ensure_fresh()
        state_set = set(state_codes)
        valid_bounds = _is_orderable_number(min_time) and (max_time is None or _is_orderable_number(max_time))
        if self._index_valid and self._state_key_col == _TIME_COL and valid_bounds and (self._state_sorted or self._unsorted_ready):
            is_sorted = self._state_sorted
            source: dict[str, dict[str, dict[str, Any]]] = self._subj_code_mod_times if is_sorted else self._ensure_unsorted_time_scmt()
            out: list[tuple[str, str, str]] = []
            for subj in sorted(source):
                code_map = source[subj]
                for code in sorted(c for c in code_map if c in state_set):
                    hits: list[tuple[Any, ...]] = []
                    for mod, entry in code_map[code].items():
                        ts = entry if is_sorted else entry[0]
                        lo, hi = bisect_left(ts, min_time), len(ts) if max_time is None else bisect_left(ts, max_time)
                        if (hi - lo) & 1:
                            hits.append((ts[hi - 1], mod) if is_sorted else (lo, hi, entry[1], mod))
                    if len(hits) > 1:
                        if is_sorted:
                            if len({h[0] for h in hits}) < len(hits):
                                hits.sort(key=lambda h: (h[0], self._last_row_at(h[0], subj, code, h[1])))
                            else:
                                hits.sort(key=lambda h: h[0])
                        else:
                            hits.sort(key=lambda h: max(h[2][h[0] : h[1]]))
                    out.extend((subj, code, h[-1]) for h in hits)
            return out

        counts: dict[tuple[str, str, str], int] = {}
        last_idx: dict[tuple[str, str, str], int] = {}
        for i, row in enumerate(self._events):
            t = row[_TIME_COL]
            if _is_orderable_number(t) and t >= min_time and (max_time is None or t < max_time) and row[_CODE_COL] in state_set:
                key = (row[_SUBJECT_COL], row[_CODE_COL], row[_MODIFIER_COL])
                counts[key], last_idx[key] = counts.get(key, 0) + 1, i
        return sorted((k for k, cnt in counts.items() if cnt & 1), key=lambda k: (k[0], k[1], last_idx[k]))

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
            if _is_orderable_number(times[-1]) and time_pos >= times[-1]:
                return n
            if self._time_sorted:
                pos = bisect_right(times, time_pos)
                return -1 if pos == 0 else (pos - 1 if tracking_cursor_above_event else pos)
            pos = bisect_right(self._cursor_xs, time_pos)
            if pos == 0:
                return -1
            idx = self._cursor_vals[pos - 1]
            return -1 if idx < 0 else (idx if tracking_cursor_above_event else idx + 1)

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

    def time_range_indices(self, start_time: Any, end_time: Any) -> tuple[int, int]:
        """Return [lo, hi) index bounds for events in [start_time, end_time] in O(log N) when sorted."""
        self._ensure_fresh()
        n = len(self._events)
        if n == 0 or not _is_orderable_number(start_time) or not _is_orderable_number(end_time) or end_time < start_time:
            return (0, 0)
        if self._index_valid and self._time_sorted:
            times = self._times
            lo = bisect_left(times, _match_key(start_time, times[0]))
            return (lo, bisect_right(times, _match_key(end_time, times[0]), lo))
        return (0, n)

    def find_row_index(self, time_: Any, subject: str, code: str, modifier: str | None = None) -> int | None:
        """Return the row index matching (time_, subject, code[, modifier]) in O(log N) when sorted."""
        self._ensure_fresh()
        events = self._events
        if not events or not _is_orderable_number(time_):
            return None
        if self._index_valid and self._time_sorted:
            times = self._times
            key = _match_key(time_, times[0])
            lo, hi = bisect_left(times, key), bisect_right(times, key)
            for i in range(lo, hi):
                r = events[i]
                if r[_SUBJECT_COL] == subject and r[_CODE_COL] == code and (modifier is None or r[_MODIFIER_COL] == modifier):
                    return i
            if isinstance(time_, float):
                for i in range(max(0, lo - 1), min(len(events), hi + 1)):
                    r = events[i]
                    if r[_SUBJECT_COL] == subject and r[_CODE_COL] == code and (modifier is None or r[_MODIFIER_COL] == modifier) and abs(float(r[_TIME_COL]) - time_) <= 1e-9:
                        return i
            return None

        t_float, near = (float(time_) if isinstance(time_, float) else None), None
        for i, r in enumerate(events):
            if not (isinstance(r, list) and len(r) >= 4 and _is_orderable_number(rt := r[_TIME_COL])):
                continue
            if r[_SUBJECT_COL] == subject and r[_CODE_COL] == code and (modifier is None or r[_MODIFIER_COL] == modifier):
                if rt == time_ or _match_key(time_, rt) == rt:
                    return i
                if t_float is not None and near is None and abs(float(rt) - t_float) <= 1e-9:
                    near = i
        return near

    def _iter_lane_series(self, *, include_modifiers: bool) -> list[tuple[tuple[str, str, str], list[Any]]]:
        """Yield ((subject, code, mod_or_empty), sorted_times) using existing indices with safe fallback."""
        if self._index_valid and self._state_key_col == _TIME_COL:
            if self._state_sorted:
                if include_modifiers:
                    return [((s, c, m), ts) for s, cm in self._subj_code_mod_times.items() for c, mm in cm.items() for m, ts in mm.items()]
                return [((s, c, ""), ts) for s, cm in self._subj_code_times.items() for c, ts in cm.items()]
            if self._unsorted_ready:
                uscmt = self._ensure_unsorted_time_scmt()
                if include_modifiers:
                    return [((s, c, m), pair[0]) for s, cm in uscmt.items() for c, mm in cm.items() for m, pair in mm.items()]
                return [((s, c, ""), sorted(t for pair in mm.values() for t in pair[0])) for s, cm in uscmt.items() for c, mm in cm.items()]
        grouped: dict[tuple[str, str, str], list[Any]] = {}
        for r in self._events:
            if isinstance(r, list) and len(r) >= 4 and _is_orderable_number(r[_TIME_COL]):
                grouped.setdefault((r[_SUBJECT_COL], r[_CODE_COL], r[_MODIFIER_COL] if include_modifiers else ""), []).append(r[_TIME_COL])
        for ts in grouped.values():
            ts.sort()
        return list(grouped.items())

    def _lane_floats(self, include_modifiers: bool, lane: tuple[str, str, str], ts: list[Any]) -> list[float]:
        if not (self._index_valid and self._state_sorted and self._state_key_col == _TIME_COL) and self._float_cache_rev != self._revision:
            self._lane_float_cache.clear()
            self._float_cache_rev = self._revision
        ckey = (include_modifiers, lane)
        if (ts_f := self._lane_float_cache.get(ckey)) is None or len(ts_f) != len(ts):
            ts_f = self._lane_float_cache[ckey] = [float(x) for x in ts]
        return ts_f

    def visible_state_spans(
        self, state_codes: Iterable[str], view_start: Any, view_end: Any, *, include_modifiers: bool = False, open_end_time: Any = None, max_bins: int = 0
    ) -> dict[tuple[str, str, str], list[tuple[Any, Any, bool]]]:
        """Return visible (start, end, is_unpaired) spans per state lane in O(lanes * max_bins * log K)."""
        self._ensure_fresh()
        state_set = state_codes if isinstance(state_codes, (set, frozenset)) else set(state_codes)
        if not self._events or not state_set or not _is_orderable_number(view_start) or not _is_orderable_number(view_end) or view_end < view_start:
            return {}
        v0, v1, out = float(view_start), float(view_end), {}
        for lane, ts in self._iter_lane_series(include_modifiers=include_modifiers):
            if lane[1] not in state_set or not ts:
                continue
            k, sample = len(ts), ts[0]
            s_key, e_key, k_closed = _match_key(view_start, sample), _match_key(view_end, sample), k - (k & 1)
            lo_c = bisect_left(ts, s_key, 0, k_closed)
            hi_c = bisect_right(ts, e_key, lo_c, k_closed)
            if max_bins > 0 and (hi_c - lo_c) > 2 * max_bins:
                spans = _bin_closed_spans(self._lane_floats(include_modifiers, lane, ts), lo_c, hi_c, v0, v1, max_bins)
            else:
                spans = [(ts[i], ts[i + 1], False) for i in range(lo_c - 1 if (lo_c & 1) else lo_c, hi_c, 2)]
            if k & 1:
                u_start = ts[k - 1]
                eff_end = e_key if (open_end_time is None or not _is_orderable_number(open_end_time)) else _match_key(open_end_time, sample)
                if u_start <= e_key and (eff_end >= s_key or u_start >= s_key):
                    spans.append((u_start, max(eff_end, u_start), True))
            out[lane] = spans
        return out

    def visible_point_events(
        self, state_codes: Iterable[str], view_start: Any, view_end: Any, *, include_modifiers: bool = False, max_bins: int = 0
    ) -> dict[tuple[str, str, str], list[Any]]:
        """Return visible point-event timestamps per non-state lane in O(lanes * max_bins * log K)."""
        self._ensure_fresh()
        state_set = state_codes if isinstance(state_codes, (set, frozenset)) else set(state_codes)
        if not self._events or not _is_orderable_number(view_start) or not _is_orderable_number(view_end) or view_end < view_start:
            return {}
        v0, v1, out = float(view_start), float(view_end), {}
        for lane, ts in self._iter_lane_series(include_modifiers=include_modifiers):
            if lane[1] in state_set or not ts:
                continue
            sample = ts[0]
            lo = bisect_left(ts, _match_key(view_start, sample))
            hi = bisect_right(ts, _match_key(view_end, sample), lo)
            out[lane] = (
                _bin_point_timestamps(self._lane_floats(include_modifiers, lane, ts), ts, lo, hi, v0, v1, max_bins)
                if (max_bins > 0 and (hi - lo) > 2 * max_bins)
                else ts[lo:hi]
            )
        return out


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
