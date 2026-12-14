# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Seconds-based playlist clock, observer coalescing, and multi-camera sync controller."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal as dec
from typing import Literal

_ZERO = dec(0)
_MS_PER_SEC = dec(1000)
_NAN = dec("NaN")

SyncMode = Literal["noop", "disable", "hard_seek", "slew", "restore_speed"]


def to_decimal(value: float | str | dec) -> dec:
    """Convert numeric or string seconds value to Decimal without binary-float artifacts."""
    if isinstance(value, dec):
        return value
    if isinstance(value, float) and math.isnan(value):
        return _NAN
    return dec(str(value))


def total_duration_s(media_durations_ms: Sequence[int | float]) -> dec:
    """Return total playlist duration in exact Decimal seconds."""
    return sum((to_decimal(d) / _MS_PER_SEC for d in media_durations_ms), _ZERO)


def resolve_playlist_position(target_time_s: dec | float, media_durations_ms: Sequence[int | float]) -> tuple[int, dec]:
    """Map an observation-local seconds position (clamped to [0, total]) to (playlist_idx, item_local_time_s)."""
    target = to_decimal(target_time_s)
    if not media_durations_ms:
        return 0, _ZERO if target.is_nan() or target < _ZERO else target
    if target.is_nan() or target <= _ZERO:
        return 0, _ZERO

    durations_s = [to_decimal(d) / _MS_PER_SEC for d in media_durations_ms]
    total_s = sum(durations_s, _ZERO)
    if target >= total_s:
        return len(durations_s) - 1, durations_s[-1]

    cum = _ZERO
    last_idx = len(durations_s) - 1
    for idx, dur_s in enumerate(durations_s):
        if target < cum + dur_s or idx == last_idx:
            return idx, target - cum
        cum += dur_s
    return last_idx, durations_s[-1]


def obs_time_from_playlist(playlist_pos: int | None, item_time_s: float | dec | None, media_durations_ms: Sequence[int | float]) -> dec:
    """Convert (playlist_pos, item_time_s) back into cumulative observation seconds."""
    if item_time_s is None:
        return _NAN
    local_s = to_decimal(item_time_s)
    if local_s.is_nan():
        return _NAN
    idx = 0 if playlist_pos is None else max(0, min(int(playlist_pos), len(media_durations_ms)))
    return sum((to_decimal(d) / _MS_PER_SEC for d in media_durations_ms[:idx]), _ZERO) + local_s


def secondary_target_time(master_time_s: dec | float, secondary_offset_s: dec | float) -> dec:
    """BORIS offset convention: secondary_time = master_time - secondary_offset."""
    return to_decimal(master_time_s) - to_decimal(secondary_offset_s)


def compute_drift_s(master_time_s: dec | float, secondary_time_s: dec | float, secondary_offset_s: dec | float) -> float:
    """BORIS offset convention: drift = master_time - (secondary_time + secondary_offset).

    Positive drift means secondary is behind master (speed up); negative means ahead (slow down).
    """
    return float(to_decimal(master_time_s) - (to_decimal(secondary_time_s) + to_decimal(secondary_offset_s)))


def exact_seek(player, position_s: float) -> None:
    """Perform an exact absolute hr-seek across python-mpv, IPC mpv, and test doubles."""
    pos = float(position_s)
    try:
        player.seek(pos, reference="absolute", precision="exact")
    except TypeError:
        try:
            player.seek(pos, reference="absolute")
        except TypeError:
            player.seek(pos, "absolute+exact")


class PlaylistClock:
    """Seconds-based view over a player's millisecond media_durations list."""

    def __init__(self, media_durations_ms: Sequence[int | float]) -> None:
        self.media_durations_ms: tuple[int | float, ...] = tuple(media_durations_ms)

    def total_duration_s(self) -> dec:
        return total_duration_s(self.media_durations_ms)

    def resolve(self, target_time_s: dec | float) -> tuple[int, dec]:
        return resolve_playlist_position(target_time_s, self.media_durations_ms)

    def obs_time(self, playlist_pos: int | None, item_time_s: float | dec | None) -> dec:
        return obs_time_from_playlist(playlist_pos, item_time_s, self.media_durations_ms)


class ObserverCoalescer:
    """Rate-limits mpv observer bursts to display cadence without losing the latest value."""

    def __init__(
        self, cursor_interval_s: float = 1.0 / 60.0, status_interval_s: float = 0.200, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.cursor_interval_s = float(cursor_interval_s)
        self.status_interval_s = float(status_interval_s)
        self._clock = clock
        self._last_cursor_ts: float | None = None
        self._last_status_ts: float | None = None
        self._last_eof_edge: tuple[int | None, bool] | None = None
        self.latest_time_pos: float | None = None

    def now(self) -> float:
        return self._clock()

    def reset(self) -> None:
        self._last_cursor_ts = self._last_status_ts = self._last_eof_edge = self.latest_time_pos = None

    def clear_eof(self) -> None:
        self._last_eof_edge = None

    def should_update_cursor(self, now: float | None = None, *, force: bool = False, value: float | None = None) -> bool:
        ts = self._clock() if now is None else now
        if value is not None:
            self.latest_time_pos = value
        if force or self._last_cursor_ts is None or (ts - self._last_cursor_ts) >= self.cursor_interval_s:
            self._last_cursor_ts = ts
            return True
        return False

    def should_update_status(self, now: float | None = None, *, force: bool = False) -> bool:
        ts = self._clock() if now is None else now
        if force or self._last_status_ts is None or (ts - self._last_status_ts) >= self.status_interval_s:
            self._last_status_ts = ts
            return True
        return False

    def should_handle_eof(self, playlist_pos: int | None, eof_reached: bool) -> bool:
        edge = (playlist_pos, bool(eof_reached))
        if not edge[1]:
            self._last_eof_edge = edge
            return False
        if self._last_eof_edge == edge:
            return False
        self._last_eof_edge = edge
        return True


@dataclass(frozen=True)
class SyncAction:
    mode: SyncMode
    enable: bool = True
    playlist_idx: int | None = None
    item_time_s: dec | None = None
    target_speed: float | None = None
    drift_s: float = 0.0


class MultiCamSyncController:
    """Bounded micro-slewing and hard-seek sync controller for secondary players."""

    def __init__(
        self,
        user_speed: float = 1.0,
        *,
        hard_seek_threshold_s: float = 0.250,
        slew_enter_threshold_s: float = 0.025,
        slew_exit_threshold_s: float = 0.020,
        max_slew_fraction: float = 0.05,
        slew_gain: float = 0.5,
    ) -> None:
        self.user_speed = float(user_speed)
        self.hard_seek_threshold_s = float(hard_seek_threshold_s)
        self.slew_enter_threshold_s = float(slew_enter_threshold_s)
        self.slew_exit_threshold_s = float(slew_exit_threshold_s)
        self.max_slew_fraction = float(max_slew_fraction)
        self.slew_gain = float(slew_gain)
        self._slewing: set[int] = set()
        self._disabled: set[int] = set()

    def reset(self, user_speed: float = 1.0) -> None:
        self.user_speed = float(user_speed)
        self._slewing.clear()
        self._disabled.clear()

    def on_user_speed_changed(self, new_speed: float) -> None:
        self.user_speed = float(new_speed)
        self._slewing.clear()

    def is_slewing(self, n_player: int) -> bool:
        return n_player in self._slewing

    def is_disabled(self, n_player: int) -> bool:
        return n_player in self._disabled

    def compute_action(
        self,
        n_player: int,
        master_time_s: dec | float,
        secondary_time_s: dec | float | None,
        secondary_offset_s: dec | float,
        media_durations_ms: Sequence[int | float],
        cur_playlist_pos: int | None = 0,
        *,
        is_playing: bool = True,
        force_hard_seek: bool = False,
    ) -> SyncAction:
        master_s, offset_s = to_decimal(master_time_s), to_decimal(secondary_offset_s)
        if master_s.is_nan() or not media_durations_ms:
            return SyncAction(mode="noop", enable=n_player not in self._disabled)

        target_s = secondary_target_time(master_s, offset_s)
        if target_s < _ZERO or target_s > total_duration_s(media_durations_ms):
            self._disabled.add(n_player)
            self._slewing.discard(n_player)
            return SyncAction(mode="disable", enable=False, target_speed=self.user_speed)

        was_disabled = n_player in self._disabled
        self._disabled.discard(n_player)
        target_idx, item_time_s = resolve_playlist_position(target_s, media_durations_ms)

        sec_missing = secondary_time_s is None or to_decimal(secondary_time_s).is_nan()
        if sec_missing and not force_hard_seek and not was_disabled and cur_playlist_pos == target_idx:
            return SyncAction(mode="noop", enable=True)

        drift_s = float("inf") if sec_missing else compute_drift_s(master_s, to_decimal(secondary_time_s), offset_s)

        if (
            force_hard_seek
            or was_disabled
            or cur_playlist_pos != target_idx
            or not math.isfinite(drift_s)
            or abs(drift_s) > self.hard_seek_threshold_s
            or (not is_playing and abs(drift_s) > 0.005)
        ):
            self._slewing.discard(n_player)
            return SyncAction(
                mode="hard_seek",
                enable=True,
                playlist_idx=target_idx,
                item_time_s=item_time_s,
                target_speed=self.user_speed,
                drift_s=0.0 if not math.isfinite(drift_s) else drift_s,
            )

        if not is_playing:
            if n_player in self._slewing:
                self._slewing.discard(n_player)
                return SyncAction(mode="restore_speed", enable=True, target_speed=self.user_speed, drift_s=drift_s)
            return SyncAction(mode="noop", enable=True, drift_s=drift_s)

        abs_drift, was_slewing = abs(drift_s), n_player in self._slewing
        if abs_drift > self.slew_enter_threshold_s or (was_slewing and abs_drift >= self.slew_exit_threshold_s):
            delta = max(-self.max_slew_fraction, min(self.max_slew_fraction, self.slew_gain * drift_s))
            self._slewing.add(n_player)
            return SyncAction(mode="slew", enable=True, target_speed=self.user_speed * (1.0 + delta), drift_s=drift_s)

        if was_slewing:
            self._slewing.discard(n_player)
            return SyncAction(mode="restore_speed", enable=True, target_speed=self.user_speed, drift_s=drift_s)

        return SyncAction(mode="noop", enable=True, drift_s=drift_s)
