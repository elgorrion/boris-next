"""Comprehensive headless tests for native PySide6 QtMultimedia playback, canvas, and multi-cam sync."""

from __future__ import annotations

import hashlib
import math
import shutil
import subprocess
import time
from decimal import Decimal as dec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import imageio_ffmpeg
import pytest
from PIL import Image
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from boris import config as cfg
from boris import media_backend, playback_sync, player_dock_widget, qt_media_player
from boris.qt_media_player import (
    QtMediaPlayerAdapter,
    QtVideoCanvas,
    compute_video_viewport,
    paint_geometric_vectors,
    widget_to_video_px,
)

GEESE_MP4 = Path(__file__).resolve().parent / "files" / "geese1.mp4"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _spin_until(app: QApplication, predicate, timeout: float = 3.0, step_s: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(step_s)
    app.processEvents()
    return bool(predicate())


def _make_test_mp4(path: Path, *, duration_s: float = 1.2, fps: int = 25, color: str = "red", size: str = "320x240") -> Path:
    """Generate a compact H.264/AAC test clip with FFmpeg (system or bundled imageio-ffmpeg)."""
    ffmpeg = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
    if not ffmpeg:
        pytest.skip("ffmpeg CLI unavailable for synthetic clip generation")
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={size}:r={fps}:d={duration_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration_s}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "10",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


@pytest.fixture(scope="module")
def short_clips(tmp_path_factory) -> tuple[Path, Path]:
    td = tmp_path_factory.mktemp("qt_media_clips")
    clip_a = _make_test_mp4(td / "clip_a.mp4", duration_s=1.0, fps=25, color="red", size="320x240")
    clip_b = _make_test_mp4(td / "clip_b.mp4", duration_s=0.8, fps=25, color="blue", size="320x240")
    return clip_a, clip_b


# ---------------------------------------------------------------------------
# 1. Real H.264/AAC playback, metadata, speed, volume/mute, and seek
# ---------------------------------------------------------------------------


def test_real_mp4_metadata_play_pause_speed_and_exact_seek(qapp):
    """QtMediaPlayerAdapter decodes real H.264/AAC MP4 with accurate metadata, speed, volume/mute, and exact seek."""
    canvas = QtVideoCanvas(id_=0)
    canvas.resize(640, 480)
    player = QtMediaPlayerAdapter(canvas)
    observed: list[tuple[str, object]] = []

    def _rec(name, val):
        observed.append((name, val))

    for prop in ("time-pos", "pause", "duration", "volume", "mute", "speed"):
        player.observe_property(prop, _rec)

    try:
        player.play(str(GEESE_MP4))
        assert player.wait_until_playing(timeout=5.0)
        assert _spin_until(qapp, lambda: player.duration is not None and player.width == 640 and player.height == 480)

        assert player.duration == pytest.approx(61.92, abs=0.5)
        assert player.estimated_vf_fps == pytest.approx(25.0, abs=0.5)
        assert player.container_fps == pytest.approx(25.0, abs=0.5)
        assert (player.width, player.height) == (640, 480)
        assert canvas.video_size == (640, 480)
        assert player.video_format
        assert player.audio_bitrate

        # Speed 0.5x and 2.0x
        player.speed = 0.5
        assert player.speed == pytest.approx(0.5)
        player.speed = 2.0
        assert player.speed == pytest.approx(2.0)
        player.speed = 1.0

        # Volume & mute
        player.volume = 40
        assert player.volume == pytest.approx(40.0)
        player.mute = True
        assert player.mute is True
        player.mute = False
        assert player.mute is False

        # Pause & exact seek
        player.pause = True
        assert player.pause is True
        player.seek(10.0, reference="absolute", precision="exact")
        assert player.time_pos == pytest.approx(10.0, abs=0.05)
        assert _spin_until(qapp, lambda: abs(player._player.position() - 10000) < 100)

        # Relative seek & clamping
        player.seek(2.5, reference="relative")
        assert player.time_pos == pytest.approx(12.5, abs=0.05)
        player.seek(-50.0, reference="absolute")
        assert player.time_pos == pytest.approx(0.0, abs=1e-6)
        player.seek(9999.0, reference="absolute")
        assert player.time_pos == pytest.approx(player.duration, abs=1e-3)

        # Unobserve stops delivery
        player.unobserve_property("volume", _rec)
        before_vol = sum(1 for n, _ in observed if n == "volume")
        player.volume = 75
        assert sum(1 for n, _ in observed if n == "volume") == before_vol
        assert any(n == "duration" for n, _ in observed)
        assert any(n == "speed" for n, _ in observed)
        assert any(n == "mute" for n, _ in observed)
        assert any(n == "pause" for n, _ in observed)
        assert any(n == "time-pos" for n, _ in observed)
    finally:
        player.terminate()
        player.terminate()  # idempotent
        canvas.deleteLater()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 2. Frame stepping & ring-buffer frame_back_step + long-seek fallback
# ---------------------------------------------------------------------------


def test_frame_step_and_ring_buffer_back_step_with_fallback(qapp, short_clips):
    """frame_back_step uses cached ring-buffer frames immediately (zero overshoot) and falls back cleanly when exhausted."""
    clip_a, _ = short_clips
    canvas = QtVideoCanvas(id_=0)
    player = QtMediaPlayerAdapter(canvas)
    try:
        player.play(str(clip_a))
        assert player.wait_until_playing(timeout=5.0)
        # Let playback populate at least 5 frames in the ring buffer
        assert _spin_until(qapp, lambda: len(player._frame_ring) >= 5, timeout=3.0)
        player.pause = True
        qapp.processEvents()

        cached_pts = [pts for pts, _ in player._frame_ring]
        assert len(cached_pts) >= 5
        assert cached_pts == sorted(cached_pts)

        # Step backward through the cached ring buffer — instant exact match with cached QImage
        cur_before = player.time_pos
        player.frame_back_step()
        pts_1 = player.time_pos
        assert pts_1 < cur_before
        assert player._ring_cursor is not None
        assert canvas.current_image() is player._frame_ring[player._ring_cursor][1]

        player.frame_back_step()
        pts_2 = player.time_pos
        assert pts_2 < pts_1
        assert canvas.current_image() is player._frame_ring[player._ring_cursor][1]

        # frame_step walks forward through cached frames before seeking past the head
        player.frame_step()
        assert player.time_pos == pytest.approx(pts_1, abs=1e-6)

        # Exhaust ring buffer via large jump (> 2 s or clear) -> fallback seeks back by 1/fps
        player.seek(0.5, reference="absolute", precision="exact")
        player._frame_ring.clear()
        player._ring_cursor = None
        player.frame_back_step()
        expected_back = 0.5 - (1.0 / (player.estimated_vf_fps or 25.0))
        assert player.time_pos == pytest.approx(expected_back, abs=0.01)

        # frame_step past ring head advances by 1/fps
        pos_before_fwd = player.time_pos
        player.frame_step()
        assert player.time_pos == pytest.approx(pos_before_fwd + (1.0 / (player.estimated_vf_fps or 25.0)), abs=0.01)
    finally:
        player.terminate()
        canvas.deleteLater()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 3. Multi-clip playlist advancement, EOF observers, and commands
# ---------------------------------------------------------------------------


def test_multiclip_playlist_advance_and_eof_observers(qapp, short_clips):
    """Multi-clip playlists advance automatically on EndOfMedia and fire eof-reached + core-idle on the last clip."""
    clip_a, clip_b = short_clips
    canvas = QtVideoCanvas(id_=0)
    player = QtMediaPlayerAdapter(canvas)
    playlist_events: list[int | None] = []
    eof_events: list[bool] = []
    idle_events: list[bool] = []

    player.observe_property("playlist-pos", lambda _n, v: playlist_events.append(v))
    player.observe_property("eof-reached", lambda _n, v: eof_events.append(bool(v)))
    player.observe_property("core-idle", lambda _n, v: idle_events.append(bool(v)))

    try:
        player.playlist_append(str(clip_a))
        player.playlist_append(str(clip_b))
        assert player.playlist_count == 2

        player.speed = 2.0
        player.playlist_pos = 0
        assert player.wait_until_playing(timeout=5.0)
        # Seek near end of clip_a so transition to clip_b happens quickly
        player.seek(0.75)

        assert _spin_until(qapp, lambda: player.playlist_pos == 1, timeout=4.0)
        assert 1 in playlist_events
        assert player.eof_reached is False

        # Seek near end of final clip_b -> triggers eof-reached & core-idle
        assert _spin_until(qapp, lambda: player.duration is not None and player.duration > 0.4, timeout=3.0)
        player.seek(max(0.0, player.duration - 0.15))
        assert _spin_until(qapp, lambda: player.eof_reached and player.core_idle, timeout=4.0)
        assert player.pause is True
        assert True in eof_events
        assert True in idle_events

        # Manual playlist_prev / playlist_next / playlist_clear + command dispatch
        assert player.playlist_prev() is True
        assert player.playlist_pos == 0
        assert player.playlist_next() is True
        assert player.playlist_pos == 1
        assert player.playlist_next() is False

        player.sub_add("/tmp/nonexistent.srt")
        player.command("stop")
        assert player.core_idle is True
        player.command("playlist-clear")
        assert player.playlist_count == 0
        assert player.playlist_pos is None
    finally:
        player.terminate()
        canvas.deleteLater()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 4. Screenshots (PIL parity, zero temp files) & transforms/rotation/overlays
# ---------------------------------------------------------------------------


def test_screenshots_pil_parity_and_canvas_transforms_and_vectors(qapp, short_clips, tmp_path):
    """screenshot_raw returns PIL Image matching frame pixels; canvas renders zoom/pan/rotate + geometric vectors."""
    clip_a, _ = short_clips  # solid red 320x240 clip
    canvas = QtVideoCanvas(id_=1)
    canvas.resize(400, 300)
    player = QtMediaPlayerAdapter(canvas)
    try:
        player.play(str(clip_a))
        assert player.wait_until_playing(timeout=5.0)
        player.pause = True
        qapp.processEvents()

        # screenshot_raw returns PIL RGBA Image matching the red 320x240 video frame
        pil_img = player.screenshot_raw()
        assert isinstance(pil_img, Image.Image)
        assert pil_img.size == (320, 240)
        r, g, b = pil_img.convert("RGB").getpixel((160, 120))
        assert r > 180 and g < 60 and b < 60

        # screenshot_to_file (video and subtitles/canvas modes)
        vid_out = tmp_path / "shot_video.png"
        sub_out = tmp_path / "shot_canvas.png"
        assert player.screenshot_to_file(str(vid_out), includes="video") is True
        assert player.command("screenshot-to-file", str(sub_out), "subtitles") is True
        assert Image.open(vid_out).size == (320, 240)
        assert Image.open(sub_out).size == (400, 300)

        # Transforms: zoom, pan, rotate 0/90/180/270
        player.video_zoom = 1.0
        player.video_pan_x = 0.1
        player.video_pan_y = -0.1
        for angle in (0, 90, 180, 270):
            player.video_rotate = angle
            vp, vw, vh = canvas.video_viewport()
            assert vp.width() > 0 and vp.height() > 0
            if angle in (90, 270):
                assert (vw, vh) == (240.0, 320.0)
            else:
                assert (vw, vh) == (320.0, 240.0)
            grabbed = canvas.grab().toImage()
            assert grabbed.size().width() == 400 and grabbed.size().height() == 300

        # Reset transform & paint geometric vector overlay + image overlay
        player.video_zoom = 0.0
        player.video_pan_x = 0.0
        player.video_pan_y = 0.0
        player.video_rotate = 0
        canvas.set_geometric_overlay(
            [{"frame": 1, "object_type": cfg.POINT_OBJECT, "color": "#00ff00", "coordinates": [(160, 120)]}],
            active_frame=1,
        )
        grabbed = canvas.grab().toImage()
        center = QColor(grabbed.pixel(200, 150))
        assert center.green() > 150

        # Coordinate round-trip via widget_to_video_px
        vp, vw, vh = canvas.video_viewport()
        mapped = widget_to_video_px(200.0, 150.0, vp, vw, vh)
        assert mapped == pytest.approx((160.0, 120.0), abs=0.5)

        # Canvas image overlay update/remove works without error
        ov = player.create_image_overlay()
        ov.update(Image.new("RGBA", (20, 20), (0, 0, 255, 255)), pos=(10, 10))
        assert len(canvas._image_overlays) == 1
        ov.remove()
        assert len(canvas._image_overlays) == 0

        # Direct paint_geometric_vectors sanity
        surface = QImage(320, 240, QImage.Format.Format_ARGB32)
        surface.fill(Qt.GlobalColor.black)
        p = QPainter(surface)
        try:
            paint_geometric_vectors(
                p,
                compute_video_viewport(320, 240, 1.0, 320, 240),
                320,
                240,
                [{"object_type": cfg.SEGMENT_OBJECT, "color": "#00ff00", "coordinates": [(50, 120), (250, 120)]}],
            )
        finally:
            p.end()
        assert QColor(surface.pixel(150, 120)).green() > 150
    finally:
        player.terminate()
        canvas.deleteLater()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 5. Multi-cam sync (2-player & 4-player) drift < 40 ms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("num_players", [2, 4])
def test_multicam_sync_controller_keeps_drift_under_40ms(qapp, num_players):
    """2-player and 4-player QtMediaPlayerAdapter instances stay within < 40 ms drift under MultiCamSyncController."""
    canvases = [QtVideoCanvas(id_=i) for i in range(num_players)]
    players = [QtMediaPlayerAdapter(c) for c in canvases]
    sync = playback_sync.MultiCamSyncController(user_speed=1.0)
    durations_ms = [61920]

    try:
        for p in players:
            p.mute = True
            p.play(str(GEESE_MP4))
            assert p.wait_until_playing(timeout=5.0)
            p.pause = True
            p.seek(5.0, reference="absolute", precision="exact")

        assert _spin_until(qapp, lambda: all(abs((p.time_pos or 0.0) - 5.0) < 0.05 for p in players), timeout=2.0)

        # Start all players together and drive sync ticks for ~0.8 s
        for p in players:
            p.pause = False

        t0 = time.monotonic()
        while time.monotonic() - t0 < 0.8:
            qapp.processEvents()
            master_t = players[0].time_pos or 0.0
            for idx in range(1, num_players):
                sec = players[idx]
                action = sync.compute_action(
                    idx,
                    dec(str(master_t)),
                    dec(str(sec.time_pos)) if sec.time_pos is not None else None,
                    dec(0),
                    durations_ms,
                    cur_playlist_pos=0,
                    is_playing=True,
                )
                if action.mode == "hard_seek" and action.item_time_s is not None:
                    sec.speed = action.target_speed or 1.0
                    playback_sync.exact_seek(sec, float(action.item_time_s))
                elif action.mode in ("slew", "restore_speed") and action.target_speed is not None:
                    sec.speed = action.target_speed
            time.sleep(0.02)

        # Pause & run final sync tick -> verify every secondary is within 40 ms of master
        for p in players:
            p.pause = True
        qapp.processEvents()

        master_final = players[0].time_pos or 0.0
        for idx in range(1, num_players):
            sec = players[idx]
            action = sync.compute_action(
                idx,
                dec(str(master_final)),
                dec(str(sec.time_pos)) if sec.time_pos is not None else None,
                dec(0),
                durations_ms,
                cur_playlist_pos=0,
                is_playing=False,
            )
            if action.mode == "hard_seek" and action.item_time_s is not None:
                playback_sync.exact_seek(sec, float(action.item_time_s))
        qapp.processEvents()

        for idx in range(1, num_players):
            drift_ms = abs((players[idx].time_pos or 0.0) - master_final) * 1000.0
            assert drift_ms < 40.0, f"player {idx} drift {drift_ms:.1f} ms exceeded 40 ms"
    finally:
        for p in players:
            p.terminate()
        for c in canvases:
            c.deleteLater()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 6. Headless QAudioOutput safety & DW_player wiring/teardown
# ---------------------------------------------------------------------------


def test_headless_audio_output_failure_is_safe(qapp, monkeypatch):
    """Adapter initializes and controls volume/mute safely even if QAudioOutput raises in headless CI."""
    monkeypatch.setattr(qt_media_player, "QAudioOutput", Mock(side_effect=RuntimeError("no audio device")))
    canvas = QtVideoCanvas(id_=0)
    player = QtMediaPlayerAdapter(canvas)
    try:
        assert player._audio_output is None
        player.volume = 33
        player.mute = True
        assert player.volume == pytest.approx(33.0)
        assert player.mute is True
    finally:
        player.terminate()
        canvas.deleteLater()
        qapp.processEvents()


def test_dw_player_uses_native_qt_multimedia_and_releases_cleanly(qapp):
    """DW_player builds QtVideoCanvas + QtMediaPlayerAdapter directly and tears down without leaks."""
    parent = QWidget()
    dock = player_dock_widget.DW_player(2, parent)
    try:
        assert isinstance(dock.videoframe, QtVideoCanvas)
        assert isinstance(dock.player, QtMediaPlayerAdapter)
        assert dock.videoframe.id_ == 2
        assert dock.player.screenshot_format == "png"
        assert dock.wait_for_video_output() is True

        dock.set_video_transform(zoom=0.5, pan_x=0.1, pan_y=-0.1, rotate=90)
        assert dock.videoframe._video_zoom == pytest.approx(0.5)
        assert dock.videoframe._video_rotate == 90

        dock.set_geometric_overlay([{"object_type": cfg.POINT_OBJECT, "coordinates": [(10, 10)]}])
        assert len(dock.videoframe._geometric_elements) == 1
        dock.clear_geometric_overlay()
        assert dock.videoframe._geometric_elements == []
    finally:
        dock.player.terminate()
        dock.release()
        assert dock.videoframe.player is None
        dock.deleteLater()
        parent.deleteLater()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 7. Wave 7 T2 verification regressions (F1, F2, F3)
# ---------------------------------------------------------------------------


def _pil_rgba_sha256(img: Image.Image) -> str:
    return hashlib.sha256(img.convert("RGBA").tobytes()).hexdigest()


def test_f1_paused_playlist_seek_reaches_target_in_both_orders(qapp, short_clips):
    """F1: MainWindow._seek_player_playlist_item reaches target position and decoded frame when switching paused playlist items."""
    from boris.core import MainWindow

    clip_a, _ = short_clips

    def _run_case(clips: list[Path], start_idx: int, target_idx: int, target_s: dec) -> None:
        canvas = QtVideoCanvas(id_=0)
        adapter = QtMediaPlayerAdapter(canvas)
        host = SimpleNamespace(
            dw_player=[SimpleNamespace(player=adapter)],
            _pending_playlist_seek={},
            _pending_seek_retry_scheduled=set(),
            _applied_master_seek=None,
            observationId="",
            _in_mpv_timer_out=False,
            geometric_measurements_mode=False,
        )
        host._apply_pending_playlist_seek = lambda p, from_retry=False: MainWindow._apply_pending_playlist_seek(host, p, from_retry=from_retry)
        host._schedule_pending_seek_retry = lambda p, delay_ms=0, attempt=0: MainWindow._schedule_pending_seek_retry(host, p, delay_ms=delay_ms, attempt=attempt)
        try:
            for clip in clips:
                adapter.playlist_append(str(clip))
            adapter.playlist_pos = start_idx
            assert adapter.wait_until_playing(timeout=5.0)
            adapter.pause = True
            qapp.processEvents()

            MainWindow._seek_player_playlist_item(host, 0, target_idx, target_s)
            target_f = float(target_s)
            assert _spin_until(
                qapp,
                lambda: (
                    not host._pending_playlist_seek
                    and adapter.playlist_pos == target_idx
                    and adapter.time_pos is not None
                    and abs(adapter.time_pos - target_f) <= 0.05
                    and abs(adapter._player.position() - round(target_f * 1000)) < 100
                    and adapter._displayed_pts_s is not None
                    and abs(adapter._displayed_pts_s - target_f) <= 0.08
                ),
                timeout=3.0,
            ), (
                f"pos={adapter._player.position()} time_pos={adapter.time_pos} "
                f"displayed={adapter._displayed_pts_s} pending={host._pending_playlist_seek}"
            )
            assert adapter.pause is True
        finally:
            adapter.terminate()
            canvas.deleteLater()
            qapp.processEvents()

    _run_case([clip_a, GEESE_MP4], start_idx=0, target_idx=1, target_s=dec("10.0"))
    _run_case([GEESE_MP4, clip_a], start_idx=1, target_idx=0, target_s=dec("3.0"))


def test_f2_frame_back_step_and_forward_step_match_sequential_pixels(qapp, tmp_path):
    """F2: short seek + frame_back_step + frame_step match exact sequential RGBA pixel hashes without repeats or 600ms jumps."""
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    clip = tmp_path / "testsrc2_mpeg4.mp4"
    subprocess.run(
        [ff, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=6", "-c:v", "mpeg4", str(clip)],
        check=True,
        capture_output=True,
    )

    # Capture sequential ground-truth frame hashes via normal playback
    ref_hashes: dict[int, str] = {}
    ref_canvas = QtVideoCanvas(id_=0)
    ref_player = QtMediaPlayerAdapter(ref_canvas)

    def _capture_ref(frame) -> None:
        if not frame.isValid():
            return
        pts_ms = round(frame.startTime() / 1000.0)
        if 800 <= pts_ms <= 1200 and pts_ms not in ref_hashes:
            img = frame.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            if not img.isNull():
                ref_hashes[pts_ms] = hashlib.sha256(bytes(img.constBits())).hexdigest()

    ref_player._video_sink.videoFrameChanged.connect(_capture_ref)
    try:
        ref_player.play(str(clip))
        assert _spin_until(qapp, lambda: all(ms in ref_hashes for ms in (920, 960, 1000)), timeout=5.0)
    finally:
        ref_player.terminate()
        ref_canvas.deleteLater()
        qapp.processEvents()

    canvas = QtVideoCanvas(id_=0)
    player = QtMediaPlayerAdapter(canvas)
    try:
        player.play(str(clip))
        assert player.wait_until_playing(timeout=5.0)
        player.pause = True
        qapp.processEvents()

        def _wait_frame(expected_s: float) -> tuple[float, str]:
            assert _spin_until(
                qapp,
                lambda: player._displayed_pts_s is not None and abs(player._displayed_pts_s - expected_s) <= 0.02,
                timeout=2.0,
            ), f"expected {expected_s}s, got displayed={player._displayed_pts_s} time_pos={player.time_pos}"
            shot = player.screenshot_raw()
            assert shot is not None
            return float(player._displayed_pts_s), _pil_rgba_sha256(shot)

        player.seek(0.40)
        _wait_frame(0.40)

        player.seek(1.00)
        pts_seek, hash_seek = _wait_frame(1.00)
        assert pts_seek == pytest.approx(1.00, abs=0.02)
        assert hash_seek == ref_hashes[1000]

        player.frame_back_step()
        pts_back1, hash_back1 = _wait_frame(0.96)
        assert pts_back1 == pytest.approx(0.96, abs=0.02)
        assert hash_back1 == ref_hashes[960]
        assert hash_back1 != hash_seek

        player.frame_back_step()
        pts_back2, hash_back2 = _wait_frame(0.92)
        assert pts_back2 == pytest.approx(0.92, abs=0.02)
        assert hash_back2 == ref_hashes[920]
        assert hash_back2 != hash_back1

        player.frame_step()
        pts_fwd, hash_fwd = _wait_frame(0.96)
        assert pts_fwd == pytest.approx(0.96, abs=0.02)
        assert hash_fwd == ref_hashes[960]
    finally:
        player.terminate()
        canvas.deleteLater()
        qapp.processEvents()


def test_f3_invalid_playlist_item_clears_previous_screenshot(qapp, tmp_path):
    """F3: switching to a missing/invalid playlist item clears the canvas so screenshot_raw returns None."""
    canvas = QtVideoCanvas(id_=0)
    player = QtMediaPlayerAdapter(canvas)
    missing = tmp_path / "does_not_exist.mp4"
    try:
        player.playlist_append(str(GEESE_MP4))
        player.playlist_append(str(missing))
        player.playlist_pos = 0
        assert player.wait_until_playing(timeout=5.0)
        assert player.screenshot_raw() is not None

        player.playlist_pos = 1
        assert player.wait_until_playing(timeout=2.0) is False
        assert canvas.current_image() is None
        assert player.screenshot_raw() is None
    finally:
        player.terminate()
        canvas.deleteLater()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 8. Fast playback (2x/4x), Windows D3D11va env, zoom clamping & debouncing,
#    and no-focal-subject prompt suppression
# ---------------------------------------------------------------------------


def test_configure_qt_multimedia_env_windows_default_and_preserve(monkeypatch):
    """configure_qt_multimedia_env disables D3D11va on win32 with ',' unless explicitly set and leaves Linux untouched."""
    monkeypatch.delenv("QT_FFMPEG_DECODING_HW_DEVICE_TYPES", raising=False)
    monkeypatch.setattr(media_backend.sys, "platform", "linux")
    media_backend.configure_qt_multimedia_env()
    assert "QT_FFMPEG_DECODING_HW_DEVICE_TYPES" not in media_backend.os.environ

    monkeypatch.setattr(media_backend.sys, "platform", "win32")
    media_backend.configure_qt_multimedia_env()
    assert media_backend.os.environ["QT_FFMPEG_DECODING_HW_DEVICE_TYPES"] == ","

    monkeypatch.setenv("QT_FFMPEG_DECODING_HW_DEVICE_TYPES", "d3d11va")
    media_backend.configure_qt_multimedia_env()
    assert media_backend.os.environ["QT_FFMPEG_DECODING_HW_DEVICE_TYPES"] == "d3d11va"


@pytest.mark.parametrize("speed", [1.0, 1.25])
def test_normal_speed_60fps_jittery_frames_never_dropped_from_ring(qapp, monkeypatch, speed):
    """F1: At speed <= 1.25x, all 24 jittery 60 fps frames convert into _frame_ring with 0 dropped."""
    canvas = QtVideoCanvas(id_=0)
    player = QtMediaPlayerAdapter(canvas)
    try:
        clock = [50.0]
        monkeypatch.setattr(qt_media_player.time, "monotonic", lambda: clock[0])

        class _Fake60FpsFrame:
            def __init__(self, pts_us: int) -> None:
                self._pts_us = pts_us

            def isValid(self) -> bool:
                return True

            def startTime(self) -> int:
                return self._pts_us

            def toImage(self) -> QImage:
                img = QImage(16, 12, QImage.Format.Format_RGBA8888)
                img.fill(Qt.GlobalColor.blue)
                return img

        player._paused = False
        player._speed = speed
        player._fps = 60.0
        player._frame_ring.clear()

        # 24 frames at 60 fps (16.67 ms nominal) with alternating -2 ms / +2 ms jitter
        t = 50.0
        for i in range(24):
            jitter = -0.002 if (i % 2 == 1) else 0.002
            t += (1.0 / 60.0) / speed + jitter
            clock[0] = t
            player._on_video_frame(_Fake60FpsFrame(round(i * (1_000_000 / 60.0))))

        assert len(player._frame_ring) == 24
        assert player._pending_frame is None
    finally:
        player.terminate()
        canvas.deleteLater()
        qapp.processEvents()


def test_fast_playback_2x_4x_throttles_toimage_skips_ring_and_flushes_on_pause(qapp, monkeypatch):
    """2x/4x real MP4 playback + rapid zoom stays stable, skips _frame_ring, throttles toImage(), and flushes on pause."""
    canvas = QtVideoCanvas(id_=0)
    canvas.resize(480, 360)
    player = QtMediaPlayerAdapter(canvas)
    try:
        player.play(str(GEESE_MP4))
        assert player.wait_until_playing(timeout=5.0)

        for speed in (2.0, 4.0):
            player.speed = speed
            assert len(player._frame_ring) == 0
            t0 = time.monotonic()
            step = 0
            while time.monotonic() - t0 < 0.35:
                qapp.processEvents()
                step += 1
                player.set_video_transform(zoom=0.5 + (step % 4) * 0.4, pan_x=0.05 * ((step % 3) - 1), pan_y=0.0)
                if step % 3 == 0:
                    assert canvas.grab().width() == 480
                time.sleep(0.015)
            assert len(player._frame_ring) == 0

        player.pause = True
        qapp.processEvents()
        assert player._pending_frame is None
        assert player.screenshot_raw() is not None

        # Deterministic cadence check: 10 frames 5 ms apart at 4x speed -> throttled toImage(), latest pending flushed on pause
        clock = [100.0]
        monkeypatch.setattr(qt_media_player.time, "monotonic", lambda: clock[0])
        to_image_calls: list[int] = []

        class _FakeFrame:
            def __init__(self, idx: int, pts_us: int, color: QColor) -> None:
                self.idx = idx
                self._pts_us = pts_us
                self._color = color

            def isValid(self) -> bool:
                return True

            def startTime(self) -> int:
                return self._pts_us

            def toImage(self) -> QImage:
                to_image_calls.append(self.idx)
                img = QImage(32, 24, QImage.Format.Format_RGBA8888)
                img.fill(self._color)
                return img

        player._paused = False
        player._has_current_frame = True
        player._displayed_pts_s = 1.0
        player._last_frame_convert_ts = 100.0
        player._speed = 4.0
        player._frame_ring.clear()

        for i in range(1, 11):
            clock[0] = 100.0 + i * 0.005  # 5 ms spacing (< 33.3 ms fast cadence)
            player._on_video_frame(_FakeFrame(i, 1_000_000 + i * 40_000, QColor(10 * i, 50, 200)))

        # Only frames crossing the 1/30 s threshold (~33.3 ms -> idx 7 at 35 ms) convert during playback
        assert len(to_image_calls) < 4
        assert to_image_calls == [7]
        assert player._pending_frame is not None and player._pending_frame.idx == 10
        assert len(player._frame_ring) == 0

        # Pausing flushes the single latest pending frame (idx 10) and clears _pending_frame
        player.pause = True
        assert player._pending_frame is None
        assert to_image_calls[-1] == 10
        assert player._displayed_pts_s == pytest.approx(1.40, abs=1e-4)
        assert QColor(canvas.current_image().pixel(5, 5)).red() == 100
    finally:
        player.terminate()
        canvas.deleteLater()
        qapp.processEvents()


def test_zoom_clamping_cropped_paint_atomic_transform_and_zero_size_guard(qapp):
    """Zoom/pan clamp to 0.1x..12x and [-4,4], zoomed paintEvent crops accurately, set_video_transform repaints once, zero-size is safe."""
    from boris.core import MainWindow

    canvas = QtVideoCanvas(id_=0)
    canvas.resize(200, 200)
    player = QtMediaPlayerAdapter(canvas)
    try:
        # Clamping bounds
        player.video_zoom = 20.0
        assert player.video_zoom == pytest.approx(math.log2(12.0))
        player.video_zoom = -20.0
        assert player.video_zoom == pytest.approx(math.log2(0.1))
        player.video_pan_x = 9.0
        player.video_pan_y = -9.0
        assert (player.video_pan_x, player.video_pan_y) == (pytest.approx(4.0), pytest.approx(-4.0))

        # Atomic set_video_transform invokes canvas.set_video_transform once
        orig_set = canvas.set_video_transform
        calls: list[dict] = []

        def _spy(**kw):
            calls.append(kw)
            orig_set(**kw)

        canvas.set_video_transform = _spy
        player.set_video_transform(zoom=1.0, pan_x=0.25, pan_y=-0.25)
        assert len(calls) == 1
        assert (player.video_zoom, player.video_pan_x, player.video_pan_y) == (pytest.approx(1.0), pytest.approx(0.25), pytest.approx(-0.25))
        canvas.set_video_transform = orig_set

        # Cropped zoomed paintEvent renders exact quadrant pixels (400x400 image with 4 solid quadrants)
        img = QImage(400, 400, QImage.Format.Format_RGBA8888)
        p = QPainter(img)
        p.fillRect(0, 0, 200, 200, QColor(255, 0, 0))      # top-left: red
        p.fillRect(200, 0, 200, 200, QColor(0, 255, 0))    # top-right: green
        p.fillRect(0, 200, 200, 200, QColor(0, 0, 255))    # bottom-left: blue
        p.fillRect(200, 200, 200, 200, QColor(255, 255, 0))  # bottom-right: yellow
        p.end()
        canvas.set_frame_image(img)

        # At 2x zoom (viewport 400x400 on 200x200 widget), pan=(+0.25, +0.25) shifts viewport to (0,0,400,400) -> top-left red fills widget
        player.set_video_transform(zoom=1.0, pan_x=0.25, pan_y=0.25)
        grab_tl = canvas.grab().toImage()
        c_tl = QColor(grab_tl.pixel(100, 100))
        assert c_tl.red() > 200 and c_tl.green() < 20 and c_tl.blue() < 20

        # Pan=(-0.25, -0.25) shifts viewport to (-200,-200,400,400) -> bottom-right yellow fills widget
        player.set_video_transform(zoom=1.0, pan_x=-0.25, pan_y=-0.25)
        grab_br = canvas.grab().toImage()
        c_br = QColor(grab_br.pixel(100, 100))
        assert c_br.red() > 200 and c_br.green() > 200 and c_br.blue() < 20

        # Completely off-screen pan renders black safely
        player.set_video_transform(zoom=1.0, pan_x=3.5, pan_y=3.5)
        assert QColor(canvas.grab().toImage().pixel(100, 100)).black() == 255

        # Zero-size video guard & zoom-limit non-drift in MainWindow.player_clicked
        fake_player = SimpleNamespace(width=0, height=0, mouse_pos={"x": 100, "y": 50}, video_zoom=0.0, video_pan_x=0.1, video_pan_y=-0.2)
        fake_vf = SimpleNamespace(size=lambda: QSize(400, 300))
        updates: list[bool] = []
        host = SimpleNamespace(
            dw_player=[SimpleNamespace(player=fake_player, videoframe=fake_vf)],
            current_player=0,
            update_project_zoom_pan_values=lambda *, immediate=True: updates.append(immediate),
        )
        MainWindow.player_clicked(host, 0, "Ctrl+WHEEL_UP")
        assert (fake_player.video_pan_x, fake_player.video_pan_y) == (pytest.approx(0.1), pytest.approx(-0.2))
        assert fake_player.video_zoom == pytest.approx(1.0 / 3.0)
        assert updates == [False]

        # At max zoom, further Ctrl+WHEEL_UP does not drift pan
        fake_player.width, fake_player.height = 640, 480
        fake_player.video_zoom = media_backend.MAX_VIDEO_ZOOM
        fake_player.video_pan_x, fake_player.video_pan_y = 0.2, -0.1
        MainWindow.player_clicked(host, 0, "Ctrl+WHEEL_UP")
        assert fake_player.video_zoom == pytest.approx(media_backend.MAX_VIDEO_ZOOM)
        assert (fake_player.video_pan_x, fake_player.video_pan_y) == (pytest.approx(0.2), pytest.approx(-0.1))
    finally:
        player.terminate()
        canvas.deleteLater()
        qapp.processEvents()


def test_debounced_zoom_pan_persistence_coalesces_wheel_storm_and_flushes(qapp, monkeypatch):
    """7+ rapid debounced zoom updates coalesce into one project_changed() call and flush cleanly on demand."""
    from boris import video_operations
    from boris.core import MainWindow

    monkeypatch.setattr(video_operations, "display_zoom_level", lambda _w: None)
    changed_calls: list[int] = []
    fake_player = SimpleNamespace(video_zoom=0.0, video_pan_x=0.0, video_pan_y=0.0)
    host = SimpleNamespace(
        dw_player=[SimpleNamespace(player=fake_player)],
        current_player=0,
        observationId="obs1",
        pj={cfg.OBSERVATIONS: {"obs1": {cfg.MEDIA_INFO: {}}}},
        _zoom_persist_timer=None,
        _pending_zoom_pan_change=False,
        project_changed=lambda: changed_calls.append(1),
    )
    host.flush_pending_zoom_pan_change = lambda: MainWindow.flush_pending_zoom_pan_change(host)

    # 8 rapid wheel ticks -> in-memory metadata updated immediately, 0 project_changed calls yet
    for step in range(1, 9):
        fake_player.video_zoom = step * 0.25
        fake_player.video_pan_x = step * 0.01
        MainWindow.update_project_zoom_pan_values(host, immediate=False)

    assert host.pj[cfg.OBSERVATIONS]["obs1"][cfg.MEDIA_INFO][cfg.ZOOM_LEVEL]["1"] == pytest.approx(2**2.0)
    assert host.pj[cfg.OBSERVATIONS]["obs1"][cfg.MEDIA_INFO][cfg.PAN_X]["1"] == pytest.approx(0.08)
    assert len(changed_calls) == 0

    # Wait for 450 ms single-shot debounce timer -> exactly 1 project_changed call
    assert _spin_until(qapp, lambda: len(changed_calls) == 1, timeout=1.5)
    assert host._pending_zoom_pan_change is False

    # Explicit flush fires immediately and prevents duplicate timer firing
    fake_player.video_zoom = 0.5
    MainWindow.update_project_zoom_pan_values(host, immediate=False)
    assert len(changed_calls) == 1
    MainWindow.flush_pending_zoom_pan_change(host)
    assert len(changed_calls) == 2
    assert host._zoom_persist_timer.isActive() is False

    # immediate=True (default) persists immediately and cancels pending timer
    MainWindow.update_project_zoom_pan_values(host, immediate=False)
    MainWindow.update_project_zoom_pan_values(host)
    assert len(changed_calls) == 3
    assert host._zoom_persist_timer.isActive() is False


def test_close_observation_flushes_pending_zoom_pan_change_on_real_mainwindow(qapp, tmp_path, monkeypatch):
    """F2: close_observation flushes debounced zoom/pan changes before close_observation_tools resets playback sync."""
    import copy

    from PySide6.QtCore import QCoreApplication, QEvent

    from boris import core, observation_operations

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr(observation_operations.time, "sleep", lambda _s: None)
    pj = copy.deepcopy(cfg.EMPTY_PROJECT)
    pj["project_format_version"] = cfg.project_format_version
    pj[cfg.OBSERVATIONS]["obs1"] = {
        cfg.FILE: {str(i): ([str(GEESE_MP4)] if i == 1 else []) for i in range(1, 9)},
        cfg.TYPE: cfg.MEDIA,
        "date": "2026-01-01T00:00:00",
        cfg.DESCRIPTION: "",
        cfg.TIME_OFFSET: dec("0.000"),
        cfg.EVENTS: [],
        cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
        cfg.INDEPENDENT_VARIABLES: {},
        cfg.MEDIA_INFO: {
            cfg.LENGTH: {str(GEESE_MP4): 61.92},
            cfg.FPS: {str(GEESE_MP4): 25.0},
            cfg.HAS_VIDEO: {str(GEESE_MP4): True},
            cfg.HAS_AUDIO: {str(GEESE_MP4): True},
            cfg.MEDIA_INFO_OFFSET: {"1": 0.0},
            cfg.PLAYER_PLOT_DISPLAY: {str(GEESE_MP4): cfg.NOTHING},
        },
    }

    win = core.MainWindow("")
    try:
        win.load_project(str(tmp_path / "zoom_flush.boris"), False, pj)
        assert observation_operations.load_observation(win, "obs1", cfg.OBS_START) == ""
        win.projectChanged = False
        win.dw_player[0].player.set_video_transform(zoom=1.0, pan_x=0.1, pan_y=-0.1)
        win.update_project_zoom_pan_values(immediate=False)
        assert win.projectChanged is False
        assert win._pending_zoom_pan_change is True

        assert observation_operations.close_observation(win, check_unpaired=False) is True
        assert win.projectChanged is True
        assert win._pending_zoom_pan_change is False
        assert win._zoom_persist_timer is not None and win._zoom_persist_timer.isActive() is False
    finally:
        for timer_name in ("automaticBackupTimer", "live_timer", "plot_timer", "_zoom_persist_timer"):
            if (t := getattr(win, timer_name, None)) is not None:
                t.stop()
        if (stage := getattr(win, "studio_stage", None)) is not None:
            stage._save_age_timer.stop()
            stage.cancel_audio_loader()
            stage.release_players()
        if (cb := getattr(win, "_disconnect_theme_cb", None)) is not None:
            cb()
            win._disconnect_theme_cb = None
        win.detach_event_store()
        if getattr(win, "persistence", None) is not None:
            win.persistence.shutdown()
        win.hide()
        win.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_confirm_no_focal_subject_suppresses_repeats_and_respects_dont_ask(monkeypatch):
    """NO blocks and repeats; YES suppresses for current observation only; 'Yes, don't ask again' disables config."""
    from boris import dialog
    from boris.core import MainWindow

    answers: list[str] = []
    prompts: list[tuple] = []

    def _fake_dialog(_title, text, buttons):
        prompts.append((text, buttons))
        return answers.pop(0)

    monkeypatch.setattr(dialog, "MessageDialog", _fake_dialog)

    paused = [False]
    host = SimpleNamespace(
        currentSubject="",
        observationId="obs1",
        playerType=cfg.MEDIA,
        pj={cfg.OBSERVATIONS: {"obs1": {cfg.TYPE: cfg.MEDIA}, "obs2": {cfg.TYPE: cfg.MEDIA}}},
        config_param={"alert_if_no_focal_subject": True},
        _no_focal_confirmed_obs="",
        is_playing=lambda: not paused[0],
        pause_video=lambda: paused.__setitem__(0, True),
        play_video=lambda: paused.__setitem__(0, False),
    )

    # NO, None, and "" return False and keep prompting on next call
    answers.extend([cfg.NO, None, "", cfg.YES])
    assert MainWindow._confirm_no_focal_subject(host) is False
    assert paused[0] is False  # playback resumed
    assert MainWindow._confirm_no_focal_subject(host) is False
    assert MainWindow._confirm_no_focal_subject(host) is False
    assert host._no_focal_confirmed_obs == ""
    assert len(prompts) == 3

    # YES returns True and suppresses further prompts in obs1
    assert MainWindow._confirm_no_focal_subject(host) is True
    assert MainWindow._confirm_no_focal_subject(host) is True
    assert len(prompts) == 4

    # Switching to obs2 prompts again; "Yes, don't ask again" disables preference globally
    host.observationId = "obs2"
    answers.append("Yes, don't ask again")
    assert MainWindow._confirm_no_focal_subject(host) is True
    assert host.config_param["alert_if_no_focal_subject"] is False
    assert len(prompts) == 5

    host.observationId = "obs1"
    host._no_focal_confirmed_obs = ""
    assert MainWindow._confirm_no_focal_subject(host) is True
    assert len(prompts) == 5
