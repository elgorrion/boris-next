"""Comprehensive headless tests for native PySide6 QtMultimedia playback, canvas, and multi-cam sync."""

from __future__ import annotations

import hashlib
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
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from boris import config as cfg
from boris import playback_sync, player_dock_widget, qt_media_player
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
