"""Tests for Wave 4 Step 14: playlist clock, zero sync seek stalls, coalescing, and multi-cam sync."""

from __future__ import annotations

import math
import random
import time
from decimal import Decimal as dec

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QSlider

from boris import config as cfg
from boris import core, playback_sync, video_operations


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class FakeStack:
    def __init__(self) -> None:
        self.current_index = 0

    def setCurrentIndex(self, index: int) -> None:
        self.current_index = index


class FakeMpvPlayer:
    """Simulated libmpv player supporting playlists, hr-seek, frame stepping, and rate skew."""

    def __init__(
        self,
        durations_s: list[float],
        *,
        fps: float = 30.0,
        rate_skew: float = 0.0,
        async_playlist_switch: bool = False,
        support_precision: bool = True,
    ) -> None:
        self.durations_s = list(durations_s)
        self.fps = fps
        self.rate_skew = rate_skew
        self.async_playlist_switch = async_playlist_switch
        self._support_precision = support_precision

        self.playlist = [{"filename": f"/tmp/clip_{i}.mp4"} for i in range(len(durations_s))]
        self.playlist_count = len(durations_s)
        self._playlist_pos = 0
        self.time_pos: float | None = 0.0
        self.pause: bool = True
        self.speed: float = 1.0
        self.mute: bool = False
        self.video_format: str | None = "h264"
        self.audio_bitrate: int | None = 128000
        self.eof_reached: bool = False
        self.core_idle: bool = False

        self.seek_calls: list[tuple[float, str, str | None]] = []
        self.playlist_pos_writes: list[int] = []
        self.speed_writes: list[float] = []
        self.frame_step_calls = 0
        self.frame_back_step_calls = 0
        self._pending_async_pos: int | None = None

    @property
    def duration(self) -> float | None:
        if 0 <= self._playlist_pos < len(self.durations_s):
            return self.durations_s[self._playlist_pos]
        return None

    @property
    def estimated_frame_number(self) -> int | None:
        if self.time_pos is None:
            return None
        return round(self.time_pos * self.fps)

    def stop(self) -> None:
        self.pause = True

    @property
    def playlist_pos(self) -> int:
        return self._playlist_pos

    @playlist_pos.setter
    def playlist_pos(self, idx: int) -> None:
        self.playlist_pos_writes.append(idx)
        if self.async_playlist_switch:
            self._pending_async_pos = idx
            self.time_pos = None
        else:
            self._playlist_pos = idx
            self.time_pos = 0.0

    def finish_async_playlist_switch(self) -> None:
        if self._pending_async_pos is not None:
            self._playlist_pos = self._pending_async_pos
            self._pending_async_pos = None
            self.time_pos = 0.0

    def __setattr__(self, name: str, value) -> None:
        if name == "speed" and hasattr(self, "speed_writes"):
            self.speed_writes.append(float(value))
        super().__setattr__(name, value)

    def seek(self, amount, reference="relative", precision="keyframes"):
        if not self._support_precision and precision != "keyframes":
            raise TypeError("seek() got an unexpected keyword argument 'precision'")
        self.seek_calls.append((float(amount), str(reference), None if not self._support_precision else str(precision)))
        dur = self.duration if self.duration is not None else float("inf")
        self.time_pos = max(0.0, min(float(amount), dur))
        self.eof_reached = False
        self.core_idle = False

    def frame_step(self) -> None:
        self.frame_step_calls += 1
        self.pause = True
        if self.time_pos is not None and self.duration is not None:
            self.time_pos = min(self.duration, self.time_pos + 1.0 / self.fps)

    def frame_back_step(self) -> None:
        self.frame_back_step_calls += 1
        self.pause = True
        if self.time_pos is not None:
            self.time_pos = max(0.0, self.time_pos - 1.0 / self.fps)

    def advance(self, dt_wall_s: float, rng: random.Random | None = None, jitter_std_s: float = 0.0) -> None:
        """Advance playback by ``dt_wall_s`` real seconds with rate skew and optional jitter."""
        if self.pause or self.time_pos is None:
            return
        noise = rng.gauss(0.0, jitter_std_s) if (rng is not None and jitter_std_s > 0.0) else 0.0
        step = dt_wall_s * self.speed * (1.0 + self.rate_skew) + noise
        t = max(0.0, self.time_pos + step)
        while self._playlist_pos < len(self.durations_s) - 1 and t >= self.durations_s[self._playlist_pos]:
            t -= self.durations_s[self._playlist_pos]
            self._playlist_pos += 1
        if t >= self.durations_s[self._playlist_pos]:
            t = self.durations_s[self._playlist_pos]
            self.eof_reached = True
            self.core_idle = True
        self.time_pos = t


class FakeDock:
    def __init__(self, player: FakeMpvPlayer) -> None:
        self.player = player
        self.stack = FakeStack()
        self.media_durations = [round(d * 1000) for d in player.durations_s]
        cum = [0]
        for ms in self.media_durations:
            cum.append(cum[-1] + ms)
        self.cumul_media_durations = cum
        self.cumul_media_durations_sec = [dec(str(round(x / 1000, 3))) for x in cum]
        self.fps = {item["filename"]: player.fps for item in player.playlist}
        self.window_titles: list[str] = []

    def setWindowTitle(self, title: str) -> None:
        self.window_titles.append(title)


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += dt
        return self.t


def _build_media_window(
    qapp,
    docks: list[FakeDock],
    offsets: dict[str, float] | None = None,
    *,
    clock: FakeClock | None = None,
) -> core.MainWindow:
    win = core.MainWindow("", no_first_launch_dialog=True)
    win.results_objects = []
    win.processes = []
    win.overlays = {}
    win.MPV_IPC_MODE = False
    win.ipc_mpv_timer = None
    win.playerType = cfg.MEDIA
    win.observationId = "obs_sync"
    win.dw_player = docks
    win.play_rate = 1.0
    win.config_param = {
        "time_format": cfg.S,
        "beep_every": 0,
        "play_rate_step": 0.1,
        "fast_forward_speed": 10,
    }
    win.video_slider = QSlider()
    win.video_slider.setMaximum(cfg.SLIDER_MAXIMUM)
    win.user_move_slider = False
    win.currentSubject = ""
    win.subject_name_index = {"": ""}
    win.state_behaviors_codes = ()
    win.media_scan_sampling_mem = []
    win.plot_data = {}
    win.ext_data_timer_list = []

    obs_files = {str(i + 1): [item["filename"] for item in dw.player.playlist] for i, dw in enumerate(docks)}
    obs_offsets = {str(i + 1): 0.0 for i in range(len(docks))}
    if offsets:
        obs_offsets.update(offsets)

    win.pj = {
        cfg.ETHOGRAM: {},
        cfg.SUBJECTS: {},
        cfg.OBSERVATIONS: {
            "obs_sync": {
                cfg.TYPE: cfg.MEDIA,
                cfg.FILE: obs_files,
                cfg.TIME_OFFSET: dec("0.000"),
                cfg.EVENTS: [],
                cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
                cfg.MEDIA_INFO: {
                    cfg.OFFSET: obs_offsets,
                    cfg.LENGTH: {},
                    cfg.FPS: {},
                },
                cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS: False,
            }
        },
    }
    if clock is not None:
        win._observer_coalescer = playback_sync.ObserverCoalescer(clock=clock)
    else:
        win._observer_coalescer.reset()
    win._multicam_sync.reset(user_speed=1.0)
    win._pending_playlist_seek.clear()
    return win


def _teardown_window(win: core.MainWindow) -> None:
    if getattr(win, "automaticBackupTimer", None) is not None:
        win.automaticBackupTimer.stop()
    if getattr(win, "plot_timer", None) is not None:
        win.plot_timer.stop()
    win.observationId = ""
    win.dw_player = []
    win.detach_event_store()
    win.hide()
    win.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app = QApplication.instance()
    if app is not None:
        app.processEvents()


# ---------------------------------------------------------------------------
# 1. Playlist clock unit tests & BORIS offset convention
# ---------------------------------------------------------------------------


def test_playlist_clock_single_and_multi_clip_roundtrip():
    single = [12500]
    assert playback_sync.total_duration_s(single) == dec("12.5")
    assert playback_sync.resolve_playlist_position(dec(0), single) == (0, dec(0))
    assert playback_sync.resolve_playlist_position(dec("7.125"), single) == (0, dec("7.125"))
    assert playback_sync.resolve_playlist_position(dec("-2.0"), single) == (0, dec(0))
    assert playback_sync.resolve_playlist_position(dec("99.0"), single) == (0, dec("12.5"))

    clips_ms = [10000, 15500, 20250]  # 10.0s, 15.5s, 20.25s -> total 45.75s
    clock = playback_sync.PlaylistClock(clips_ms)
    assert clock.total_duration_s() == dec("45.75")

    expected = [
        (dec("0.000"), (0, dec("0.000"))),
        (dec("9.999"), (0, dec("9.999"))),
        (dec("10.000"), (1, dec("0.000"))),
        (dec("25.499"), (1, dec("15.499"))),
        (dec("25.500"), (2, dec("0.000"))),
        (dec("40.125"), (2, dec("14.625"))),
        (dec("45.750"), (2, dec("20.250"))),
    ]
    for t_s, exp in expected:
        idx, local_s = playback_sync.resolve_playlist_position(t_s, clips_ms)
        assert (idx, local_s) == exp
        assert clock.resolve(t_s) == exp
        assert playback_sync.obs_time_from_playlist(idx, local_s, clips_ms) == t_s
        assert clock.obs_time(idx, local_s) == t_s

    assert playback_sync.obs_time_from_playlist(0, None, clips_ms).is_nan()
    assert playback_sync.obs_time_from_playlist(0, float("nan"), clips_ms).is_nan()


def test_boris_offset_and_drift_sign_convention():
    # secondary_time = master_time - secondary_offset
    assert playback_sync.secondary_target_time(dec("10.0"), dec("2.5")) == dec("7.5")
    assert playback_sync.secondary_target_time(dec("10.0"), dec("-2.5")) == dec("12.5")
    assert playback_sync.secondary_target_time(dec("10.0"), dec(0)) == dec("10.0")

    # drift = master_time - (secondary_time + secondary_offset)
    # Positive drift -> secondary is BEHIND master (needs speed up)
    assert playback_sync.compute_drift_s(dec("10.0"), dec("7.4"), dec("2.5")) == pytest.approx(0.1)
    # Negative drift -> secondary is AHEAD of master (needs slow down)
    assert playback_sync.compute_drift_s(dec("10.0"), dec("7.6"), dec("2.5")) == pytest.approx(-0.1)
    # Negative offset: master=10, offset=-2.5 -> ideal sec=12.5; sec=12.4 is 0.1 behind
    assert playback_sync.compute_drift_s(dec("10.0"), dec("12.4"), dec("-2.5")) == pytest.approx(0.1)


def test_sync_time_multi_media_fixes_units_offset_list_subtraction_and_playlist_pos(qapp):
    p0 = FakeMpvPlayer([10.0, 15.0, 20.0])
    p1 = FakeMpvPlayer([10.0, 15.0, 20.0])
    d0, d1 = FakeDock(p0), FakeDock(p1)
    win = _build_media_window(qapp, [d0, d1], offsets={"2": 2.5})
    try:
        # Before offset: master=1.0, offset=+2.5 -> target=-1.5 -> disabled
        action = win.sync_time(1, 1.0)
        assert action.mode == "disable"
        assert d1.stack.current_index == 1
        assert p1.mute is True

        # Switch across playlist items: master=30.0, offset=+2.5 -> target=27.5 -> clip 2 at 2.5s
        action = win.sync_time(1, 30.0)
        assert action.mode == "hard_seek"
        assert p1.playlist_pos == 2
        assert p1.playlist_pos_writes[-1] == 2
        assert not hasattr(p1, "playing_pos")
        assert p1.time_pos == pytest.approx(2.5)
        assert d1.stack.current_index == 0
        assert p1.mute is False

        # Past end: master=50.0, offset=+2.5 -> target=47.5 > 45.0 -> disabled
        action = win.sync_time(1, 50.0)
        assert action.mode == "disable"
        assert d1.stack.current_index == 1
        assert p1.mute is True
    finally:
        _teardown_window(win)


def test_exact_seek_fallbacks():
    calls = []

    class PrecisionPlayer:
        def seek(self, amount, reference="relative", precision="keyframes"):
            calls.append(("precision", amount, reference, precision))

    class ReferenceOnlyPlayer:
        def seek(self, amount, reference="relative"):
            calls.append(("ref_only", amount, reference))

    class IpcStylePlayer:
        def seek(self, value, mode: str):
            calls.append(("ipc", value, mode))

    playback_sync.exact_seek(PrecisionPlayer(), 4.25)
    playback_sync.exact_seek(ReferenceOnlyPlayer(), 4.25)
    playback_sync.exact_seek(IpcStylePlayer(), 4.25)

    assert calls == [
        ("precision", 4.25, "absolute", "exact"),
        ("ref_only", 4.25, "absolute"),
        ("ipc", 4.25, "absolute+exact"),
    ]


# ---------------------------------------------------------------------------
# 2. Zero synchronous sleep tests
# ---------------------------------------------------------------------------


def test_zero_synchronous_sleep_on_seek_frame_step_and_sync(qapp, monkeypatch):
    def _forbid_sleep(seconds):
        raise AssertionError(f"Synchronous time.sleep({seconds}) is forbidden")

    monkeypatch.setattr(time, "sleep", _forbid_sleep)
    monkeypatch.setattr(core.time, "sleep", _forbid_sleep)

    # Single media
    p0 = FakeMpvPlayer([60.0])
    p1 = FakeMpvPlayer([60.0])
    win = _build_media_window(qapp, [FakeDock(p0), FakeDock(p1)], offsets={"2": 1.5})
    try:
        assert win.seek_mediaplayer(dec("12.345"), player=0) == 0
        assert p0.time_pos == pytest.approx(12.345)
        assert p1.time_pos == pytest.approx(10.845)

        win.next_frame()
        assert p0.frame_step_calls == 1
        assert abs(p0.time_pos - (p1.time_pos + 1.5)) < 1.0 / 30.0

        win.previous_frame()
        assert p0.frame_back_step_calls == 1
        assert abs(p0.time_pos - (p1.time_pos + 1.5)) < 1.0 / 30.0
    finally:
        _teardown_window(win)

    # Multi-media with BOTH sync and async playlist switching
    mp0 = FakeMpvPlayer([10.0, 15.0, 20.0], async_playlist_switch=True)
    mp1 = FakeMpvPlayer([10.0, 15.0, 20.0])
    win2 = _build_media_window(qapp, [FakeDock(mp0), FakeDock(mp1)], offsets={"2": -2.0})
    try:
        assert win2.seek_mediaplayer(dec("27.5"), player=0) == 0
        assert 0 in win2._pending_playlist_seek
        # Secondary already synced to 27.5 - (-2.0) = 29.5 -> clip 2 at 4.5s
        assert mp1.playlist_pos == 2
        assert mp1.time_pos == pytest.approx(4.5)

        # Simulate mpv finishing async playlist item load
        mp0.finish_async_playlist_switch()
        win2.mpv_timer_out(value=0.0, force=True)
        assert 0 not in win2._pending_playlist_seek
        assert mp0.playlist_pos == 2
        assert mp0.time_pos == pytest.approx(2.5)
    finally:
        _teardown_window(win2)


# ---------------------------------------------------------------------------
# 3. Observer coalescing tests (<= 60 Hz cursor, <= 5 Hz status, EOF edges)
# ---------------------------------------------------------------------------


def test_observer_coalescer_rates_and_eof_dedup():
    clock = FakeClock(100.0)
    coal = playback_sync.ObserverCoalescer(clock=clock)

    cursor_fires = 0
    status_fires = 0
    # 1000 bursts over 1.0 s at 1000 Hz (every 1 ms)
    for i in range(1000):
        t = 100.0 + i * 0.001
        if coal.should_update_cursor(t, value=float(i) * 0.001):
            cursor_fires += 1
            if coal.should_update_status(t):
                status_fires += 1

    assert cursor_fires <= 60
    assert cursor_fires >= 55
    assert status_fires <= 5
    assert status_fires >= 4
    assert coal.latest_time_pos == pytest.approx(0.999)

    # force=True flushes immediately even 0.1 ms later
    assert coal.should_update_cursor(100.9991, force=True) is True
    assert coal.should_update_status(100.9991, force=True) is True

    # Duplicate EOF edges coalesce until position changes or playback resumes
    assert coal.should_handle_eof(0, True) is True
    assert coal.should_handle_eof(0, True) is False
    assert coal.should_handle_eof(0, True) is False
    assert coal.should_handle_eof(1, True) is True
    assert coal.should_handle_eof(1, True) is False
    assert coal.should_handle_eof(1, False) is False
    assert coal.should_handle_eof(1, True) is True
    coal.clear_eof()
    assert coal.should_handle_eof(1, True) is True


def test_mpv_timer_out_and_eof_coalescing_in_mainwindow(qapp):
    clock = FakeClock(0.0)
    p0 = FakeMpvPlayer([60.0])
    p0.pause = False
    d0 = FakeDock(p0)
    win = _build_media_window(qapp, [d0], clock=clock)
    try:
        status_updates: list[str] = []
        orig_set_text = win.lb_current_media_time.setText
        win.lb_current_media_time.setText = lambda txt: (status_updates.append(txt), orig_set_text(txt))

        slider_updates: list[int] = []
        orig_set_val = win.video_slider.setValue
        win.video_slider.setValue = lambda v: (slider_updates.append(v), orig_set_val(v))

        # 500 bursts at 1000 Hz (0.5 s span)
        for i in range(500):
            clock.t = i * 0.001
            p0.time_pos = i * 0.001
            win.mpv_timer_out(value=p0.time_pos)

        # In 0.5 s: <= 30 cursor updates (60 Hz) and <= 3 status updates (5 Hz -> 0.0, 0.2, 0.4)
        assert len(slider_updates) <= 30
        assert len(slider_updates) >= 28
        assert len(status_updates) <= 3
        assert len(d0.window_titles) <= 3

        # force=True flushes immediately regardless of elapsed time
        before_status = len(status_updates)
        before_slider = len(slider_updates)
        clock.t += 0.0005
        p0.time_pos = 0.5005
        win.mpv_timer_out(value=p0.time_pos, force=True)
        assert len(status_updates) == before_status + 1
        assert len(slider_updates) == before_slider + 1

        # Duplicate mpv_eof_reached calls coalesce
        win.pj[cfg.OBSERVATIONS]["obs_sync"][cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS] = True
        p0.eof_reached = True
        p0.core_idle = True
        p0.playlist_pos = 0
        pause_calls = 0
        orig_pause = win.pause_video

        def _count_pause(*args, **kwargs):
            nonlocal pause_calls
            pause_calls += 1
            return orig_pause(*args, **kwargs)

        win.pause_video = _count_pause
        win.mpv_eof_reached(True)
        win.mpv_eof_reached(True)
        win.mpv_eof_reached(True)
        assert pause_calls == 1

        # Resuming resets EOF edge so next EOF fires once more
        win.mpv_eof_reached(False)
        win.mpv_eof_reached(True)
        assert pause_calls == 2
    finally:
        _teardown_window(win)


# ---------------------------------------------------------------------------
# 4. 2-player and 4-player simulated multi-cam sync harness (0.5x / 1x / 2x)
# ---------------------------------------------------------------------------


def _run_multicam_simulation(
    qapp,
    *,
    num_players: int,
    user_speed: float,
    offsets: list[float],
    skews: list[float],
    duration_wall_s: float = 20.0,
    dt_wall_s: float = 1.0 / 60.0,
) -> dict[str, object]:
    """Run closed-loop multi-cam playback through MainWindow and return drift & accuracy metrics."""
    rng = random.Random(42 + num_players * 100 + int(user_speed * 10))
    clock = FakeClock(0.0)

    # All players have multi-clip playlists (total 120s) to exercise clip boundaries as well
    clip_durs = [40.0, 40.0, 40.0]
    players = [FakeMpvPlayer(clip_durs, fps=30.0, rate_skew=0.0)]
    for i in range(1, num_players):
        players.append(FakeMpvPlayer(clip_durs, fps=30.0, rate_skew=skews[i - 1]))

    docks = [FakeDock(p) for p in players]
    offset_map = {str(i + 2): offsets[i] for i in range(num_players - 1)}
    win = _build_media_window(qapp, docks, offsets=offset_map, clock=clock)

    try:
        # Set requested user playback speed through video_operations / play_rate
        win.play_rate = user_speed
        win._multicam_sync.on_user_speed_changed(user_speed)
        for p in players:
            p.speed = user_speed

        # Seek master to 10.0s (well past all positive offsets so all cameras start in-range)
        assert win.seek_mediaplayer(dec("10.0"), player=0) == 0
        win.play_video()

        per_player_abs_drifts_ms: dict[int, list[float]] = {i: [] for i in range(1, num_players)}
        steps = int(duration_wall_s / dt_wall_s)

        for step in range(steps):
            clock.advance(dt_wall_s)
            for idx, p in enumerate(players):
                jitter = 0.0 if idx == 0 else 0.0005  # 0.5 ms per-frame jitter
                p.advance(dt_wall_s, rng=rng, jitter_std_s=jitter)

            win.mpv_timer_out(value=players[0].time_pos)

            # Collect steady-state drift after initial 1.0s settle
            if step * dt_wall_s >= 1.0:
                master_t = playback_sync.obs_time_from_playlist(
                    players[0].playlist_pos, players[0].time_pos, docks[0].media_durations
                )
                for n_p in range(1, num_players):
                    sec_t = playback_sync.obs_time_from_playlist(
                        players[n_p].playlist_pos, players[n_p].time_pos, docks[n_p].media_durations
                    )
                    drift_s = playback_sync.compute_drift_s(master_t, sec_t, dec(str(offsets[n_p - 1])))
                    per_player_abs_drifts_ms[n_p].append(abs(drift_s) * 1000.0)

        p95_ms: dict[int, float] = {}
        for n_p, samples in per_player_abs_drifts_ms.items():
            ordered = sorted(samples)
            p95_idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
            p95_ms[n_p] = ordered[p95_idx]

        # Test pause accuracy (< 1 frame) and exact user_speed restoration
        win.pause_video()
        pause_errors_s: dict[int, float] = {}
        pause_speeds: dict[int, float] = {}
        master_paused = playback_sync.obs_time_from_playlist(
            players[0].playlist_pos, players[0].time_pos, docks[0].media_durations
        )
        for n_p in range(1, num_players):
            sec_paused = playback_sync.obs_time_from_playlist(
                players[n_p].playlist_pos, players[n_p].time_pos, docks[n_p].media_durations
            )
            pause_errors_s[n_p] = abs(playback_sync.compute_drift_s(master_paused, sec_paused, dec(str(offsets[n_p - 1]))))
            pause_speeds[n_p] = players[n_p].speed

        # Test next_frame and previous_frame accuracy (< 1 frame)
        win.next_frame()
        master_nf = playback_sync.obs_time_from_playlist(
            players[0].playlist_pos, players[0].time_pos, docks[0].media_durations
        )
        next_frame_errors_s = {
            n_p: abs(
                playback_sync.compute_drift_s(
                    master_nf,
                    playback_sync.obs_time_from_playlist(players[n_p].playlist_pos, players[n_p].time_pos, docks[n_p].media_durations),
                    dec(str(offsets[n_p - 1])),
                )
            )
            for n_p in range(1, num_players)
        }

        win.previous_frame()
        master_pf = playback_sync.obs_time_from_playlist(
            players[0].playlist_pos, players[0].time_pos, docks[0].media_durations
        )
        prev_frame_errors_s = {
            n_p: abs(
                playback_sync.compute_drift_s(
                    master_pf,
                    playback_sync.obs_time_from_playlist(players[n_p].playlist_pos, players[n_p].time_pos, docks[n_p].media_durations),
                    dec(str(offsets[n_p - 1])),
                )
            )
            for n_p in range(1, num_players)
        }

        # Test explicit seek accuracy (< 1 frame)
        assert win.seek_mediaplayer(dec("55.25"), player=0) == 0
        master_seek = playback_sync.obs_time_from_playlist(
            players[0].playlist_pos, players[0].time_pos, docks[0].media_durations
        )
        seek_errors_s = {
            n_p: abs(
                playback_sync.compute_drift_s(
                    master_seek,
                    playback_sync.obs_time_from_playlist(players[n_p].playlist_pos, players[n_p].time_pos, docks[n_p].media_durations),
                    dec(str(offsets[n_p - 1])),
                )
            )
            for n_p in range(1, num_players)
        }

        return {
            "p95_ms": p95_ms,
            "pause_errors_s": pause_errors_s,
            "pause_speeds": pause_speeds,
            "next_frame_errors_s": next_frame_errors_s,
            "prev_frame_errors_s": prev_frame_errors_s,
            "seek_errors_s": seek_errors_s,
        }
    finally:
        _teardown_window(win)


@pytest.mark.parametrize("user_speed", [0.5, 1.0, 2.0])
def test_two_player_multicam_sync_harness(qapp, user_speed):
    res = _run_multicam_simulation(
        qapp,
        num_players=2,
        user_speed=user_speed,
        offsets=[1.75],
        skews=[-0.008],
    )
    assert res["p95_ms"][1] < 40.0
    assert res["pause_speeds"][1] == user_speed
    assert res["pause_errors_s"][1] < 1.0 / 30.0
    assert res["next_frame_errors_s"][1] < 1.0 / 30.0
    assert res["prev_frame_errors_s"][1] < 1.0 / 30.0
    assert res["seek_errors_s"][1] < 1.0 / 30.0


@pytest.mark.parametrize("user_speed", [0.5, 1.0, 2.0])
def test_four_player_multicam_sync_harness(qapp, user_speed):
    res = _run_multicam_simulation(
        qapp,
        num_players=4,
        user_speed=user_speed,
        offsets=[-2.5, 1.75, 5.0],
        skews=[-0.008, +0.006, -0.004],
    )
    for n_p in (1, 2, 3):
        assert res["p95_ms"][n_p] < 40.0
        assert res["pause_speeds"][n_p] == user_speed
        assert res["pause_errors_s"][n_p] < 1.0 / 30.0
        assert res["next_frame_errors_s"][n_p] < 1.0 / 30.0
        assert res["prev_frame_errors_s"][n_p] < 1.0 / 30.0
        assert res["seek_errors_s"][n_p] < 1.0 / 30.0


def test_exact_user_speed_restored_after_slew_convergence_and_speed_changes(qapp, capsys):
    clock = FakeClock(0.0)
    p0 = FakeMpvPlayer([60.0])
    p1 = FakeMpvPlayer([60.0])  # zero skew -> converges cleanly below 20 ms
    d0, d1 = FakeDock(p0), FakeDock(p1)
    win = _build_media_window(qapp, [d0, d1], offsets={"2": 1.0}, clock=clock)
    try:
        win.seek_mediaplayer(dec("10.0"), player=0)
        win.play_video()
        # Inject a 60 ms drift perturbation on secondary (behind master)
        p1.time_pos = 8.940

        # Step until slewing pulls drift < 20 ms and restores exact user_speed
        saw_slew = False
        restored = False
        for _ in range(300):
            clock.advance(1.0 / 60.0)
            p0.advance(1.0 / 60.0)
            p1.advance(1.0 / 60.0)
            win.mpv_timer_out(value=p0.time_pos)
            if win._multicam_sync.is_slewing(1):
                saw_slew = True
                assert 0.95 <= p1.speed <= 1.05
            elif saw_slew and p1.speed == 1.0:
                restored = True
                break

        assert saw_slew is True
        assert restored is True
        assert p1.speed == 1.0

        # Changing speed via video_operations resets slewing, applies exact speed, and prints nothing
        video_operations.video_faster_activated(win)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert win.play_rate == 1.1
        assert win._multicam_sync.user_speed == 1.1
        assert p0.speed == 1.1
        assert p1.speed == 1.1

        video_operations.video_slower_activated(win)
        assert win.play_rate == 1.0
        assert win._multicam_sync.user_speed == 1.0

        video_operations.video_faster_activated(win)
        video_operations.video_normalspeed_activated(win)
        assert win.play_rate == 1.0
        assert win._multicam_sync.user_speed == 1.0
        assert p1.speed == 1.0
    finally:
        _teardown_window(win)


def test_out_of_range_secondary_disables_and_resyncs_on_reentry(qapp):
    clock = FakeClock(0.0)
    p0 = FakeMpvPlayer([30.0])
    p1 = FakeMpvPlayer([10.0])
    d0, d1 = FakeDock(p0), FakeDock(p1)
    win = _build_media_window(qapp, [d0, d1], offsets={"2": 5.0}, clock=clock)
    try:
        # Master at 2.0s < offset 5.0s -> secondary disabled
        win.seek_mediaplayer(dec("2.0"), player=0)
        assert win._multicam_sync.is_disabled(1) is True
        assert d1.stack.current_index == 1
        assert p1.mute is True

        # Master enters range at 7.25s -> secondary re-enables & hard-seeks to 2.25s
        win.play_video()
        clock.advance(0.1)
        p0.time_pos = 7.25
        win.mpv_timer_out(value=7.25)
        assert win._multicam_sync.is_disabled(1) is False
        assert d1.stack.current_index == 0
        assert p1.mute is False
        assert p1.time_pos == pytest.approx(2.25)

        # Master moves past secondary end (5.0 + 10.0 = 15.0s) -> secondary disables again
        clock.advance(0.1)
        p0.time_pos = 16.0
        win.mpv_timer_out(value=16.0)
        assert win._multicam_sync.is_disabled(1) is True
        assert d1.stack.current_index == 1
        assert p1.mute is True
    finally:
        _teardown_window(win)


def test_multicam_controller_hysteresis_clamp_and_hard_seek_boundaries():
    ctrl = playback_sync.MultiCamSyncController(user_speed=2.0)
    durs = [10000, 10000]  # 20s total

    # Deadband when not slewing: 22 ms -> noop
    a = ctrl.compute_action(1, dec("5.022"), dec("5.000"), dec(0), durs, cur_playlist_pos=0, is_playing=True)
    assert a.mode == "noop"

    # Enter slewing at 30 ms -> factor = 1 + 0.5*0.030 = 1.015, speed = 2.03
    a = ctrl.compute_action(1, dec("5.030"), dec("5.000"), dec(0), durs, cur_playlist_pos=0, is_playing=True)
    assert a.mode == "slew"
    assert a.target_speed == pytest.approx(2.0 * 1.015)

    # Stay slewing inside hysteresis band [20, 25] ms
    a = ctrl.compute_action(1, dec("5.022"), dec("5.000"), dec(0), durs, cur_playlist_pos=0, is_playing=True)
    assert a.mode == "slew"

    # Clamp slew to +/- 5% at 200 ms drift (<= 250 ms)
    a = ctrl.compute_action(1, dec("5.200"), dec("5.000"), dec(0), durs, cur_playlist_pos=0, is_playing=True)
    assert a.mode == "slew"
    assert a.target_speed == pytest.approx(2.0 * 1.05)

    a = ctrl.compute_action(1, dec("4.800"), dec("5.000"), dec(0), durs, cur_playlist_pos=0, is_playing=True)
    assert a.mode == "slew"
    assert a.target_speed == pytest.approx(2.0 * 0.95)

    # Exit slewing below 20 ms -> restore exact user_speed, then noop on subsequent tick
    a = ctrl.compute_action(1, dec("5.015"), dec("5.000"), dec(0), durs, cur_playlist_pos=0, is_playing=True)
    assert a.mode == "restore_speed"
    assert a.target_speed == 2.0
    a = ctrl.compute_action(1, dec("5.015"), dec("5.000"), dec(0), durs, cur_playlist_pos=0, is_playing=True)
    assert a.mode == "noop"

    # Drift > 250 ms -> hard_seek with exact user_speed
    a = ctrl.compute_action(1, dec("5.300"), dec("5.000"), dec(0), durs, cur_playlist_pos=0, is_playing=True)
    assert a.mode == "hard_seek"
    assert a.playlist_idx == 0
    assert a.item_time_s == dec("5.300")
    assert a.target_speed == 2.0

    # Playlist mismatch -> hard_seek even when drift is tiny
    a = ctrl.compute_action(1, dec("10.010"), dec("10.005"), dec(0), durs, cur_playlist_pos=0, is_playing=True)
    assert a.mode == "hard_seek"
    assert a.playlist_idx == 1
    assert a.item_time_s == dec("0.010")

    # F4: Missing secondary_time_s with matching playlist_pos and no force -> noop
    a = ctrl.compute_action(1, dec("5.000"), None, dec(0), durs, cur_playlist_pos=0, is_playing=True, force_hard_seek=False)
    assert a.mode == "noop"

    # F5: Paused drift > 5 ms triggers hard_seek even without force_hard_seek
    a = ctrl.compute_action(1, dec("5.040"), dec("5.000"), dec(0), durs, cur_playlist_pos=0, is_playing=False, force_hard_seek=False)
    assert a.mode == "hard_seek"
    assert a.item_time_s == dec("5.040")


def test_delayed_master_seek_preserves_secondary_position(qapp):
    """F3: Delayed master playlist seek must not overwrite secondary with stale outer value=0.0."""
    mp0 = FakeMpvPlayer([10.0, 15.0, 20.0], async_playlist_switch=True)
    mp1 = FakeMpvPlayer([10.0, 15.0, 20.0])
    win = _build_media_window(qapp, [FakeDock(mp0), FakeDock(mp1)], offsets={"2": -2.0})
    try:
        assert win.seek_mediaplayer(dec("27.5"), player=0) == 0
        assert mp1.playlist_pos == 2 and mp1.time_pos == pytest.approx(4.5)
        mp0.finish_async_playlist_switch()
        win.mpv_timer_out(value=0.0, force=True)
        assert mp0.playlist_pos == 2 and mp0.time_pos == pytest.approx(2.5)
        assert mp1.playlist_pos == 2 and mp1.time_pos == pytest.approx(4.5)
    finally:
        _teardown_window(win)


def test_delayed_secondary_playlist_seek_completes_while_master_paused(qapp):
    """F4: Delayed secondary clip load applies its pending seek even while master stays paused."""
    mp0 = FakeMpvPlayer([10.0, 15.0, 20.0])
    mp1 = FakeMpvPlayer([10.0, 15.0, 20.0], async_playlist_switch=True)
    win = _build_media_window(qapp, [FakeDock(mp0), FakeDock(mp1)], offsets={"2": 1.5})
    try:
        assert win.seek_mediaplayer(dec("27.5"), player=0) == 0
        assert 1 in win._pending_playlist_seek
        # Fire zero-delay singleShot before secondary finishes switching
        qapp.processEvents()
        assert 1 in win._pending_playlist_seek
        # Secondary finishes loading; bounded retry applies pending seek 1.0 s within clip 2
        mp1.finish_async_playlist_switch()
        deadline = time.monotonic() + 0.5
        while 1 in win._pending_playlist_seek and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.005)
        assert 1 not in win._pending_playlist_seek
        assert mp1.playlist_pos == 2
        assert mp1.time_pos == pytest.approx(1.0)
    finally:
        _teardown_window(win)


def test_delayed_frame_step_paused_slider_and_overlay_frame_update(qapp):
    """F5: Delayed frame steps and paused slider moves snap secondaries and update OpenGL overlay frame."""
    clock = FakeClock(10.0)
    p0 = FakeMpvPlayer([60.0], fps=25.0)
    p1 = FakeMpvPlayer([60.0], fps=30.0)
    d0, d1 = FakeDock(p0), FakeDock(p1)
    win = _build_media_window(qapp, [d0, d1], offsets={"2": 0.0}, clock=clock)
    try:
        win.seek_mediaplayer(dec("5.0"), player=0)
        qapp.processEvents()

        # Simulate delayed 25 fps master frame step arriving 5 ms after both forced refreshes
        clock.t += 0.005
        p0.time_pos = 5.040
        win.mpv_timer_out(value=5.040)
        assert abs(p0.time_pos - p1.time_pos) < 1e-6

        # Simulate paused slider move from 5.0 to 5.095095 s + release + delayed observer callback
        win.video_slider.setValue(round(5.095095 / 60.0 * (cfg.SLIDER_MAXIMUM - 1)))
        win.video_slider_sliderMoved()
        win.video_slider_sliderReleased()
        clock.t += 0.003
        p0.time_pos = 5.095095
        win.mpv_timer_out(value=5.095095)
        assert abs(p0.time_pos - p1.time_pos) < 1e-6

        # Simulate OpenGL overlay refresh when delayed frame step advances 90 -> 91
        from unittest.mock import Mock

        from boris import geometric_measurement

        p0.fps = 30.0
        p0.time_pos = 3.0  # frame 90
        d0.videoframe = type("VF", (), {"set_geometric_overlay": Mock()})()
        d0.stack.currentIndex = lambda: cfg.VIDEO_VIEWER
        win.geometric_measurements_mode = True
        win._last_geom_frame = (90, p1.estimated_frame_number)
        redraws = []
        orig_redraw = geometric_measurement.redraw_measurements
        geometric_measurement.redraw_measurements = lambda _s: redraws.append(p0.estimated_frame_number)
        try:
            clock.t += 0.004
            p0.time_pos = 91.0 / 30.0  # frame 91
            win.mpv_timer_out(value=p0.time_pos)
            assert redraws == [91]
        finally:
            geometric_measurement.redraw_measurements = orig_redraw
            win.geometric_measurements_mode = False
    finally:
        _teardown_window(win)


def test_async_master_switch_with_time_interval_handles_nan_getlaps(qapp):
    """F6: NaN getLaps() during async master playlist switch must not raise InvalidOperation with time_interval."""
    mp0 = FakeMpvPlayer([10.0, 15.0, 20.0], async_playlist_switch=True)
    mp1 = FakeMpvPlayer([10.0, 15.0, 20.0])
    win = _build_media_window(qapp, [FakeDock(mp0), FakeDock(mp1)], offsets={"2": 0.0})
    try:
        win.pj[cfg.OBSERVATIONS]["obs_sync"][cfg.OBSERVATION_TIME_INTERVAL] = [2, 40]
        assert win.seek_mediaplayer(dec("27.5"), player=0) == 0
        assert win.getLaps().is_nan()
        assert mp1.playlist_pos == 2 and mp1.time_pos == pytest.approx(2.5)
    finally:
        _teardown_window(win)


def test_forced_sync_and_offset_transitions_preserve_user_mute(qapp):
    """F7: Forced sync (pause_video) and disable/enable transitions preserve user mute state."""
    p0, p1 = FakeMpvPlayer([30.0]), FakeMpvPlayer([30.0])
    d0, d1 = FakeDock(p0), FakeDock(p1)
    win = _build_media_window(qapp, [d0, d1], offsets={"2": 2.0})
    try:
        win.seek_mediaplayer(dec("5.0"), player=0)
        assert p1.mute is False
        win.set_mute(1)
        assert p1.mute is True
        win.pause_video()
        assert p1.mute is True

        # Seek out of range -> disabled (muted), seek back -> user mute remains True
        win.seek_mediaplayer(dec("1.0"), player=0)
        assert d1.stack.current_index == cfg.PICTURE_VIEWER and p1.mute is True
        win.seek_mediaplayer(dec("5.0"), player=0)
        assert d1.stack.current_index == cfg.VIDEO_VIEWER and p1.mute is True

        # User unmutes -> disable/enable restores unmuted (False)
        win.set_mute(1)
        assert p1.mute is False
        win.seek_mediaplayer(dec("1.0"), player=0)
        assert p1.mute is True
        win.seek_mediaplayer(dec("5.0"), player=0)
        assert p1.mute is False
    finally:
        _teardown_window(win)


def test_eof_not_consumed_before_core_idle_qualifies(qapp):
    """F8: Early eof_reached=True with core_idle=False must not suppress the later eligible EOF."""
    p0 = FakeMpvPlayer([10.0])
    p0.pause = False
    win = _build_media_window(qapp, [FakeDock(p0)])
    try:
        win.pj[cfg.OBSERVATIONS]["obs_sync"][cfg.CLOSE_BEHAVIORS_BETWEEN_VIDEOS] = True
        pause_calls = 0
        orig_pause = win.pause_video

        def _count_pause(*args, **kwargs):
            nonlocal pause_calls
            pause_calls += 1
            return orig_pause(*args, **kwargs)

        win.pause_video = _count_pause
        p0.eof_reached = True
        p0.core_idle = False
        win.mpv_eof_reached(True)
        assert pause_calls == 0

        p0.core_idle = True
        win.mpv_eof_reached(True)
        assert pause_calls == 1
    finally:
        _teardown_window(win)


def test_r2_1_queued_stale_master_observer_after_retry_preserves_secondary(qapp):
    """R2-1 & R3-1: Queued stale value=0.0 after retry flushes master seek must not move secondary even at 0.1 s into clip."""
    from PySide6.QtCore import QTimer

    for target_str, expected_master_local, expected_sec_local in (
        ("25.100", 0.100, 2.100),
        ("25.250", 0.250, 2.250),
        ("27.500", 2.500, 4.500),
    ):
        mp0 = FakeMpvPlayer([10.0, 15.0, 20.0], async_playlist_switch=True)
        mp1 = FakeMpvPlayer([10.0, 15.0, 20.0])
        win = _build_media_window(qapp, [FakeDock(mp0), FakeDock(mp1)], offsets={"2": -2.0})
        try:
            win.time_observer_signal.connect(win.mpv_timer_out)
            assert win.seek_mediaplayer(dec(target_str), player=0) == 0
            mp0.finish_async_playlist_switch()
            QTimer.singleShot(0, lambda w=win: w.time_observer_signal.emit(0.0))
            deadline = time.monotonic() + 0.5
            while (0 in win._pending_playlist_seek) and time.monotonic() < deadline:
                qapp.processEvents()
                time.sleep(0.005)
            for _ in range(5):
                qapp.processEvents()
                time.sleep(0.005)
            assert mp0.playlist_pos == 2 and mp0.time_pos == pytest.approx(expected_master_local)
            assert mp1.playlist_pos == 2 and mp1.time_pos == pytest.approx(expected_sec_local)
        finally:
            _teardown_window(win)


def test_r2_2_early_clip_index_and_transient_error_preserve_pending_secondary_seek(qapp):
    """R2-2: Pause with early playlist_pos (time_pos=None) and transient RuntimeError keep pending seek."""
    mp0 = FakeMpvPlayer([10.0, 15.0, 20.0])
    mp1 = FakeMpvPlayer([10.0, 15.0, 20.0], async_playlist_switch=True)
    win = _build_media_window(qapp, [FakeDock(mp0), FakeDock(mp1)], offsets={"2": 1.5})
    try:
        assert win.seek_mediaplayer(dec("27.5"), player=0) == 0
        # Expose target index 2 while time_pos is still None, then pause (forced sync)
        mp1._playlist_pos = 2
        assert mp1.time_pos is None
        win.pause_video()
        assert 1 in win._pending_playlist_seek

        # Make the first deferred seek fail transiently with RuntimeError("busy")
        orig_seek = mp1.seek
        attempts = {"n": 0}

        def _flaky_seek(val, *args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("busy")
            return orig_seek(val, *args, **kwargs)

        mp1.seek = _flaky_seek
        mp1.finish_async_playlist_switch()
        deadline = time.monotonic() + 0.5
        while (1 in win._pending_playlist_seek) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.005)
        assert 1 not in win._pending_playlist_seek
        assert attempts["n"] >= 2
        assert mp1.playlist_pos == 2 and mp1.time_pos == pytest.approx(1.0)
    finally:
        _teardown_window(win)


def test_r2_3_secondary_completion_refreshes_gl_overlay(qapp):
    """R2-3: Secondary delayed seek and playlist switch refresh OpenGL overlay without master refresh."""
    from unittest.mock import Mock

    from boris import geometric_measurement

    p0 = FakeMpvPlayer([30.0], fps=30.0)
    p1 = FakeMpvPlayer([10.0, 20.0], fps=30.0)
    d0, d1 = FakeDock(p0), FakeDock(p1)
    for d in (d0, d1):
        d.videoframe = type("VF", (), {"set_geometric_overlay": Mock()})()
        d.stack.currentIndex = lambda dock=d: dock.stack.current_index
    win = _build_media_window(qapp, [d0, d1], offsets={"2": 1.5})
    try:
        win.secondary_playlist_seek_signal.connect(win._apply_pending_playlist_seek)
        win.seek_mediaplayer(dec("3.0"), player=0)
        win.geometric_measurements_mode = True
        win._last_geom_frame = geometric_measurement._geom_frame_state(win)

        seen_frames = []
        orig_redraw = geometric_measurement.redraw_measurements
        geometric_measurement.redraw_measurements = lambda _s: seen_frames.append(p1.estimated_frame_number)
        try:
            # Delayed secondary seek completion while master stays paused at 5.0 s
            p0.time_pos = 5.0
            p1.time_pos = 3.5  # frame 105
            win.secondary_playlist_seek_signal.emit(1)
            qapp.processEvents()
            assert seen_frames[-1] == 105

            # Pending playlist switch completion through secondary_playlist_seek_signal
            p1._playlist_pos = 1
            p1.time_pos = 0.0
            win._pending_playlist_seek[1] = (1, 1.0)  # frame 30
            win.secondary_playlist_seek_signal.emit(1)
            qapp.processEvents()
            assert p1.estimated_frame_number == 30
            assert seen_frames[-1] == 30
        finally:
            geometric_measurement.redraw_measurements = orig_redraw
            win.geometric_measurements_mode = False
    finally:
        _teardown_window(win)


def test_r2_5_late_audio_video_metadata_reconciles_mute_and_stack(qapp):
    """R2-5: Late audio_bitrate/video_format restores unmuted state and stack on re-entry and disable."""
    p0, p1 = FakeMpvPlayer([30.0]), FakeMpvPlayer([30.0])
    d0, d1 = FakeDock(p0), FakeDock(p1)
    win = _build_media_window(qapp, [d0, d1], offsets={"2": 2.0})
    try:
        win.seek_mediaplayer(dec("5.0"), player=0)
        assert p1.mute is False and d1.stack.current_index == cfg.VIDEO_VIEWER

        # Seek out of range -> disabled (muted, PICTURE_VIEWER)
        win.seek_mediaplayer(dec("1.0"), player=0)
        assert p1.mute is True and d1.stack.current_index == cfg.PICTURE_VIEWER

        # Re-enter with audio/video metadata temporarily unavailable
        p1.audio_bitrate = None
        p1.video_format = None
        win.seek_mediaplayer(dec("5.0"), player=0)
        assert d1._media_enabled is True
        # Restore metadata and force refresh -> must reconcile mute=False and VIDEO_VIEWER
        p1.audio_bitrate = 128000
        p1.video_format = "h264"
        win.mpv_timer_out(force=True)
        assert p1.mute is False and d1.stack.current_index == cfg.VIDEO_VIEWER

        # Reverse: disable with metadata missing, then restore metadata and refresh
        p1.audio_bitrate = None
        p1.video_format = None
        win.seek_mediaplayer(dec("1.0"), player=0)
        assert d1._media_enabled is False
        p1.audio_bitrate = 128000
        p1.video_format = "h264"
        win.mpv_timer_out(force=True)
        assert p1.mute is True and d1.stack.current_index == cfg.PICTURE_VIEWER

        # R3-2: Two offset crossings while metadata is absent must not save forced mute as user mute
        p1.audio_bitrate = None
        p1.video_format = None
        win.seek_mediaplayer(dec("5.0"), player=0)
        win.seek_mediaplayer(dec("1.0"), player=0)
        p1.audio_bitrate = 128000
        p1.video_format = "h264"
        win.seek_mediaplayer(dec("5.0"), player=0)
        win.mpv_timer_out(force=True)
        assert d1._user_muted is False and p1.mute is False and d1.stack.current_index == cfg.VIDEO_VIEWER
    finally:
        _teardown_window(win)



