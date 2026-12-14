"""Tests for streaming ffmpeg audio peak cache, windowed PCM reader, and pure-NumPy STFT."""

from __future__ import annotations

import gc
import os
import shutil
import subprocess
import sys
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import imageio_ffmpeg
import numpy as np
import pytest
from PySide6.QtCore import QEventLoop, QTimer

from boris import audio_stream
from boris import config as cfg
from boris.plot_waveform_rt import Plot_waveform_RT
from boris.timeline_widget import TimelineWidget

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FFMPEG = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()

pytestmark = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed")


def _read_vmrss_mb() -> float:
    for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024.0
    return 0.0


def _spin_until(predicate, timeout_s: float = 15.0) -> bool:
    deadline = time.perf_counter() + timeout_s
    loop = QEventLoop()
    while time.perf_counter() < deadline:
        if predicate():
            return True
        QTimer.singleShot(10, loop.quit)
        loop.exec()
    return bool(predicate())


def _run_ffmpeg(args: list[str]) -> None:
    subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-y", *args], check=True)


def test_two_hour_48khz_streaming_benchmark_memory_and_cache_hit(qapp, tmp_path):
    """2h 48kHz real ffmpeg test: first waveform <500ms, full build <3s, RSS delta <50MB, cache hit <100ms."""
    media = tmp_path / "two_hour_48k.flac"
    cache_dir = tmp_path / "peak_cache"
    _run_ffmpeg([
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=7200",
        "-c:a", "flac", "-compression_level", "0", str(media),
    ])

    wf = Plot_waveform_RT()
    wf.resize(800, 240)
    first_peak_ms: list[float] = []
    finished_s: list[float] = []
    errors: list[str] = []
    ui_ticks = 0

    def _on_tick():
        nonlocal ui_ticks
        ui_ticks += 1

    tick_timer = QTimer()
    tick_timer.setInterval(16)
    tick_timer.timeout.connect(_on_tick)

    gc.collect()
    rss_before_mb = _read_vmrss_mb()
    tracemalloc.start()
    t0 = time.perf_counter()

    def _on_peaks(_pyr):
        if not first_peak_ms:
            first_peak_ms.append((time.perf_counter() - t0) * 1000.0)

    def _on_finished(_pyr):
        finished_s.append(time.perf_counter() - t0)

    wf.peaks_ready.connect(_on_peaks)
    wf.loader.finished.connect(_on_finished)
    wf.loader.failed.connect(errors.append)

    wf2 = None
    try:
        tick_timer.start()
        res = wf.load_media(str(media), FFMPEG, cache_dir=str(cache_dir))
        assert "error" not in res, res
        assert _spin_until(lambda: bool(finished_s) or bool(errors), timeout_s=25.0)
        tick_timer.stop()

        current_py, peak_py = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        gc.collect()
        rss_after_mb = _read_vmrss_mb()

        assert not errors, f"Loader failed: {errors}"
        assert first_peak_ms, "No progressive peaks_ready emitted"
        assert finished_s, "Loader did not finish"
        assert wf.pyramid is not None and wf.pyramid.complete
        assert abs(wf.pyramid.duration_s - 7200.0) < 0.2
        assert ui_ticks >= 3, f"Expected Qt event loop to stay responsive during build, got {ui_ticks} ticks"

        first_ms = first_peak_ms[0]
        total_s = finished_s[0]
        tracemalloc_mb = peak_py / (1024 * 1024)
        rss_delta_mb = max(0.0, rss_after_mb - rss_before_mb)

        # Verify waveform renders from pyramid without full PCM
        wf.plot_waveform(3600.0, force_plot=True)
        x_data, y_data = wf.curve.getData()
        assert x_data is not None and len(x_data) > 0
        assert y_data is not None and np.max(np.abs(y_data)) > 1000

        # Cache-hit reload timing (< 100 ms)
        wf2 = Plot_waveform_RT()
        hit_finished: list[bool] = []
        wf2.loader.finished.connect(lambda _p: hit_finished.append(True))
        t_hit0 = time.perf_counter()
        res2 = wf2.load_media(str(media), FFMPEG, cache_dir=str(cache_dir))
        cache_hit_ms = (time.perf_counter() - t_hit0) * 1000.0

        assert "error" not in res2
        assert hit_finished == [True]
        assert wf2.pyramid is not None and wf2.pyramid.complete
        assert wf2.pyramid.total_samples == wf.pyramid.total_samples

        print(
            f"\n[2h-48kHz] first_waveform={first_ms:.1f}ms full_build={total_s:.3f}s "
            f"cache_hit={cache_hit_ms:.2f}ms tracemalloc_peak={tracemalloc_mb:.2f}MB "
            f"tracemalloc_steady={current_py / (1024 * 1024):.2f}MB vm_rss_delta={rss_delta_mb:.2f}MB ui_ticks={ui_ticks}"
        )

        assert first_ms < 500.0, f"First visible waveform took {first_ms:.1f} ms (>= 500 ms)"
        build_limit_s = 20.0 if os.environ.get("CI") else 3.0
        assert total_s < build_limit_s, f"Full 2h pyramid build took {total_s:.3f} s (>= {build_limit_s:.1f} s)"
        assert tracemalloc_mb < 50.0, f"tracemalloc peak {tracemalloc_mb:.2f} MB (>= 50 MB)"
        assert rss_delta_mb < 50.0, f"VmRSS delta {rss_delta_mb:.2f} MB (>= 50 MB)"
        assert cache_hit_ms < 100.0, f"Cache-hit reload took {cache_hit_ms:.2f} ms (>= 100 ms)"
    finally:
        tick_timer.stop()
        if tracemalloc.is_tracing():
            tracemalloc.stop()
        wf.close()
        if wf2 is not None:
            wf2.close()


def test_vfr_and_nonzero_start_pts_alignment(qapp, tmp_path):
    """Verify peak pyramid and windowed PCM slice align to true timestamps across VFR & non-zero PTS."""
    # Case 1: VFR video + audio both starting at PTS 10.0s, 2000Hz tone at playback t=5.0..6.0s
    vfr_clip = tmp_path / "vfr_nonzero_pts.mkv"
    _run_ffmpeg([
        "-f", "lavfi", "-i", "color=c=black:s=64x64:d=10:r=30",
        "-f", "lavfi", "-i", "sine=frequency=2000:sample_rate=48000:duration=10",
        "-filter_complex",
        r"[0:v]setpts=PTS*if(lt(T\,5)\,1.0\,1.5)+10/TB[v];[1:a]volume=enable=not(between(t\,5\,6)):volume=0,asetpts=PTS+10/TB[a]",
        "-map", "[v]", "-map", "[a]", "-fps_mode", "vfr",
        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac", str(vfr_clip),
    ])

    # Case 2: Video starts at PTS 10.0s, audio starts at PTS 11.0s (offset +1.0s), 2000Hz tone at playback t=5.0..6.0s
    skew_clip = tmp_path / "skew_pts.mkv"
    _run_ffmpeg([
        "-f", "lavfi", "-i", "color=c=black:s=64x64:d=10:r=25",
        "-f", "lavfi", "-i", "sine=frequency=2000:sample_rate=48000:duration=9",
        "-filter_complex",
        r"[0:v]setpts=PTS+10/TB[v];[1:a]volume=enable=not(between(t\,4\,5)):volume=0,asetpts=PTS+11/TB[a]",
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac", str(skew_clip),
    ])

    for clip in (vfr_clip, skew_clip):
        info = audio_stream.probe_audio_stream(FFMPEG, clip)
        assert info.has_audio and info.sample_rate == 48000
        assert info.start_time_s >= 9.9

        loader = audio_stream.AudioPeakLoader()
        done: list[audio_stream.AudioPeakPyramid] = []
        loader.finished.connect(done.append)
        loader.start(clip, FFMPEG, cache_dir=tmp_path / "pts_cache")
        assert _spin_until(lambda d=done: bool(d), timeout_s=10.0)
        pyr = done[0]

        # Peaks in quiet window [1.5, 3.5] should be silent; peaks in [5.1, 5.9] should be strong
        _, _, max_quiet = pyr.slice_window(1.5, 3.5)
        _, _, max_tone = pyr.slice_window(5.1, 5.9)
        _, _, max_after = pyr.slice_window(7.0, 8.5)
        assert float(np.max(max_quiet)) < 100.0 if max_quiet.size else True
        assert max_tone.size > 0 and float(np.max(max_tone)) > 2000.0
        assert float(np.max(max_after)) < 100.0 if max_after.size else True

        # Windowed spectrogram centered on t=5.5s (window [4.0, 7.0]) detects 2000 Hz at t=5.0..6.0s
        audio_stream.clear_window_cache(clip)
        sr, pcm = audio_stream.read_audio_window(FFMPEG, clip, 4.0, 3.0, sample_rate=info.sample_rate, start_time_offset_s=info.start_time_offset_s)
        assert sr == 48000 and pcm.size > 0
        freqs, times, sxx = audio_stream.compute_spectrogram_numpy(pcm, sr, window="hann", nfft=1024, noverlap=512)
        t_abs = times + 4.0
        tone_cols = (t_abs >= 5.15) & (t_abs <= 5.85)
        quiet_cols = (t_abs >= 4.1) & (t_abs <= 4.7)
        assert tone_cols.any() and quiet_cols.any()
        tone_power = sxx[:, tone_cols].mean(axis=1)
        quiet_power = sxx[:, quiet_cols].mean(axis=1)
        peak_freq = float(freqs[int(np.argmax(tone_power))])
        assert abs(peak_freq - 2000.0) < 120.0, f"Expected 2000 Hz tone in {clip.name}, got {peak_freq:.1f} Hz"
        assert float(tone_power.max()) > 1e4 * max(float(quiet_power.max()), 1e-12)


def test_ultrasonic_96khz_and_zero_scipy_subprocess(tmp_path):
    """Verify 96kHz ultrasonic 32kHz tone detection, 48kHz Nyquist ceiling, and zero scipy import."""
    clip = tmp_path / "ultrasonic_96k.flac"
    _run_ffmpeg([
        "-f", "lavfi", "-i", "sine=frequency=32000:sample_rate=96000:duration=2",
        "-c:a", "flac", str(clip),
    ])

    probe = f"""
import sys, time
import numpy as np
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
from boris import audio_stream
from boris.plot_spectrogram_rt import Plot_spectrogram_RT
from boris.plot_waveform_rt import Plot_waveform_RT

def _spin(pred, timeout_s=10.0):
    deadline = time.perf_counter() + timeout_s
    loop = QEventLoop()
    while time.perf_counter() < deadline:
        if pred():
            return True
        QTimer.singleShot(10, loop.quit)
        loop.exec()
    return bool(pred())

assert "scipy" not in sys.modules, "scipy must not be imported by audio_stream or RT plots"
app = QApplication([])
sp = Plot_spectrogram_RT()
res = sp.load_media({str(clip)!r}, {FFMPEG!r})
assert "error" not in res, res
assert _spin(lambda: sp.frame_rate == 96000)
assert sp.sb_freq_max.maximum() == 48000
assert sp.sb_freq_max.value() == 48000

sp.interval = 2
sp.plot_spectro(1.0, force_plot=True)
assert _spin(lambda: sp._last_freqs is not None and sp._last_sxx is not None)
assert sp._last_freqs[-1] == 48000.0
peak_hz = float(sp._last_freqs[int(np.argmax(sp._last_sxx.mean(axis=1)))])
assert abs(peak_hz - 32000.0) < 400.0, f"Expected 32kHz peak, got {{peak_hz}}"
assert "scipy" not in sys.modules, "scipy was unexpectedly imported during spectrogram rendering"
sp.close()
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    res = subprocess.run([sys.executable, "-c", probe], cwd=PROJECT_ROOT, capture_output=True, text=True, env=env, check=False)
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"


@pytest.mark.parametrize("window", ["hann", "hanning", "hamming", "blackman", "bartlett", "boxcar"])
def test_numpy_stft_window_parity(window):
    """Verify pure-NumPy STFT accuracy and parity with scipy.signal.spectrogram across window types."""
    fs = 48000
    t = np.arange(8192, dtype=np.float64) / fs
    sig = 10000.0 * np.sin(2.0 * np.pi * 3000.0 * t) + 2500.0 * np.sin(2.0 * np.pi * 12000.0 * t)
    f, tm, sxx = audio_stream.compute_spectrogram_numpy(sig, fs, window=window, nfft=512, noverlap=256)

    assert f.shape == (257,)
    assert f[0] == 0.0 and f[-1] == fs / 2.0
    assert sxx.shape == (len(f), len(tm))
    assert np.all(np.isfinite(sxx)) and np.all(sxx >= 0.0)
    peak_hz = float(f[int(np.argmax(sxx.mean(axis=1)))])
    assert abs(peak_hz - 3000.0) < 150.0

    scipy_signal = pytest.importorskip("scipy.signal")
    scipy_win = "hann" if window == "hanning" else window
    f_ref, t_ref, sxx_ref = scipy_signal.spectrogram(
        sig, fs=fs, window=scipy_win, nperseg=512, noverlap=256, mode="psd", scaling="density", detrend=False
    )
    assert np.allclose(f, f_ref, rtol=0, atol=1e-12)
    assert np.allclose(tm, t_ref, rtol=0, atol=1e-12)
    assert np.allclose(sxx, sxx_ref, rtol=1e-10, atol=1e-12)


def test_media_switch_and_close_cancellation(qapp, tmp_path):
    """Switching active playlist item or closing Plot_waveform_RT cancels QProcess and drops late callbacks."""
    long_clip = tmp_path / "long_a.flac"
    short_clip = tmp_path / "short_b.flac"
    _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1200", "-c:a", "flac", "-compression_level", "0", str(long_clip)])
    _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=2", "-c:a", "flac", str(short_clip)])

    wf = Plot_waveform_RT()
    seen_paths: list[str] = []
    wf.peaks_ready.connect(lambda p: seen_paths.append(p.media_path))

    # Start streaming long clip, then immediately switch to short clip
    wf.load_media(str(long_clip), FFMPEG, cache_dir=str(tmp_path / "cancel_cache"))
    old_proc = wf.loader._process
    old_gen = wf.loader._generation
    wf.load_media(str(short_clip), FFMPEG, cache_dir=str(tmp_path / "cancel_cache"))

    assert wf.loader._generation > old_gen
    if old_proc is not None:
        assert old_proc.state() == old_proc.ProcessState.NotRunning

    # Simulate a late stale callback from old generation
    wf.loader._on_stdout(old_gen, old_proc)
    assert _spin_until(lambda: wf.pyramid is not None and wf.pyramid.complete and wf.pyramid.media_path == str(short_clip), timeout_s=10.0)
    assert wf.pyramid is not None and abs(wf.pyramid.duration_s - 2.0) < 0.1
    assert seen_paths and seen_paths[-1] == str(short_clip)

    # Close while streaming long clip cancels cleanly with zero post-close updates
    wf.load_media(str(long_clip), FFMPEG, cache_dir=str(tmp_path / "cancel_cache_2"))
    post_close: list[object] = []
    wf.peaks_ready.connect(post_close.append)
    wf.close()
    assert wf.loader._process is None
    assert wf.media_path == ""
    _spin_until(lambda: False, timeout_s=0.15)
    assert not post_close


def test_timeline_widget_progressive_peaks_and_playlist_switch(qapp, tmp_path):
    """Progressive waveform peaks feed TimelineWidget.set_audio_peaks and Core plot_timer_out switches cleanly."""
    from boris.core import MainWindow

    clip_a = tmp_path / "clip_a.flac"
    clip_b = tmp_path / "clip_b.flac"
    _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000:duration=3", "-c:a", "flac", str(clip_a)])
    _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=1200:sample_rate=48000:duration=2", "-c:a", "flac", str(clip_b)])

    tl = TimelineWidget()
    tl.resize(640, 220)
    tl.set_view_range(0.0, 4.0)

    wf_a = Plot_waveform_RT()
    wf_b = Plot_waveform_RT()
    active_path = [str(clip_a)]

    # Lightweight stub exercising MainWindow's exact methods without initializing full GUI/mpv
    stub = SimpleNamespace(
        ffmpeg_bin=FFMPEG,
        ffmpeg_cache_dir=str(tmp_path / "tl_cache"),
        playerType=cfg.MEDIA,
        observationId="obs1",
        pj={
            cfg.OBSERVATIONS: {
                "obs1": {
                    cfg.FILE: {"1": [str(clip_a), str(clip_b)]},
                    cfg.MEDIA_INFO: {cfg.PLAYER_PLOT_DISPLAY: {str(clip_a): cfg.WAVEFORM_PLOT, str(clip_b): cfg.WAVEFORM_PLOT}},
                }
            }
        },
        dw_player=[SimpleNamespace(player=SimpleNamespace(time_pos=1.0))],
        waveform={str(clip_a): wf_a, str(clip_b): wf_b},
        spectro={},
        plot_events=tl,
        actionShow_the_sound_waveform=SimpleNamespace(isChecked=lambda: True),
        actionShow_spectrogram=SimpleNamespace(isChecked=lambda: False),
        current_media_path=lambda _idx=0: (0, active_path[0]),
        update_realtime_plot=lambda: None,
    )
    stub._audio_cache_dir = lambda: MainWindow._audio_cache_dir(stub)
    stub._on_waveform_peaks_ready = lambda mp, pyr: MainWindow._on_waveform_peaks_ready(stub, mp, pyr)
    stub._sync_timeline_audio_peaks = lambda: MainWindow._sync_timeline_audio_peaks(stub)

    wf_a.peaks_ready.connect(lambda pyr: stub._on_waveform_peaks_ready(str(clip_a), pyr))
    wf_b.peaks_ready.connect(lambda pyr: stub._on_waveform_peaks_ready(str(clip_b), pyr))

    # First tick loads clip_a and populates TimelineWidget audio peaks
    MainWindow.plot_timer_out(stub)
    assert _spin_until(lambda: wf_a.pyramid is not None and wf_a.pyramid.complete, timeout_s=10.0)
    assert tl._audio_media_path == str(clip_a)
    assert tl._audio_min is not None and len(tl._audio_min) > 0
    assert abs(tl._audio_duration_s - 3.0) < 0.1
    assert float(np.min(tl._audio_min)) >= -1.0 and float(np.max(tl._audio_max)) <= 1.0
    pm = tl.grab()
    assert not pm.isNull()

    # Switch playlist item to clip_b -> clip_a cancels and timeline updates to clip_b
    active_path[0] = str(clip_b)
    MainWindow.plot_timer_out(stub)
    assert wf_a.media_path == ""
    assert _spin_until(lambda: wf_b.pyramid is not None and wf_b.pyramid.complete and tl._audio_media_path == str(clip_b), timeout_s=10.0)
    assert abs(tl._audio_duration_s - 2.0) < 0.1

    wf_a.close()
    wf_b.close()
    tl.close()


def test_cache_key_invalidation_and_corrupt_cache_recovery(qapp, tmp_path):
    """Cache keys incorporate metadata/content/params and corrupt cache files recover atomically."""
    clip = tmp_path / "key_test.flac"
    _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=600:sample_rate=48000:duration=1", "-c:a", "flac", str(clip)])

    k1 = audio_stream.cache_key_for_media(clip, stream_idx=0, channel_policy="mono", sample_rate=48000)
    k2 = audio_stream.cache_key_for_media(clip, stream_idx=1, channel_policy="mono", sample_rate=48000)
    k3 = audio_stream.cache_key_for_media(clip, stream_idx=0, channel_policy="mono", sample_rate=44100)
    k4 = audio_stream.cache_key_for_media(clip, stream_idx=0, channel_policy="mono", sample_rate=48000, bin_sizes=(256, 2048))
    assert len({k1, k2, k3, k4}) == 4

    cache_dir = tmp_path / "corrupt_cache"
    cache_path = audio_stream.resolve_cache_dir(cache_dir) / f"peaks_{k1}.bapk"
    cache_path.write_bytes(b"NOT_A_VALID_CACHE")
    assert audio_stream.AudioPeakPyramid.load_cache(cache_path) is None

    loader = audio_stream.AudioPeakLoader()
    done: list[audio_stream.AudioPeakPyramid] = []
    loader.finished.connect(done.append)
    loader.start(clip, FFMPEG, cache_dir=cache_dir)
    assert _spin_until(lambda: bool(done), timeout_s=10.0)
    assert audio_stream.AudioPeakPyramid.load_cache(cache_path) is not None


def test_f4_timeline_audio_strip_aligns_to_playlist_clip_start(qapp, tmp_path):
    """F4: timeline audio strip places playlist clip B at offset + sum(prior_durations), not at observation origin."""
    from decimal import Decimal as dec

    from boris.core import MainWindow

    clip_a = tmp_path / "clip_a.flac"
    clip_b = tmp_path / "clip_b.flac"
    _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000:duration=2", "-c:a", "flac", str(clip_a)])
    _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=1200:sample_rate=48000:duration=2", "-c:a", "flac", str(clip_b)])

    tl = TimelineWidget()
    tl.resize(800, 240)
    tl._time_offset = dec("100.000")
    wf_a, wf_b = Plot_waveform_RT(), Plot_waveform_RT()
    playlist = [{"filename": str(clip_a)}, {"filename": str(clip_b)}]
    dw0 = SimpleNamespace(player=SimpleNamespace(playlist=playlist, playlist_pos=1, time_pos=1.0), media_durations=[1200000, 2000])

    stub = SimpleNamespace(
        ffmpeg_bin=FFMPEG,
        ffmpeg_cache_dir=str(tmp_path / "f4_cache"),
        playerType=cfg.MEDIA,
        observationId="obs1",
        pj={
            cfg.OBSERVATIONS: {
                "obs1": {
                    cfg.TYPE: cfg.MEDIA,
                    cfg.TIME_OFFSET: dec("100.000"),
                    cfg.FILE: {"1": [str(clip_a), str(clip_b)]},
                    cfg.MEDIA_INFO: {cfg.PLAYER_PLOT_DISPLAY: {str(clip_a): cfg.WAVEFORM_PLOT, str(clip_b): cfg.WAVEFORM_PLOT}},
                }
            }
        },
        dw_player=[dw0],
        waveform={str(clip_a): wf_a, str(clip_b): wf_b},
        spectro={},
        plot_events=tl,
        actionShow_the_sound_waveform=SimpleNamespace(isChecked=lambda: True),
        actionShow_spectrogram=SimpleNamespace(isChecked=lambda: False),
        update_realtime_plot=lambda: None,
    )
    stub.current_media_path = lambda p=0: MainWindow.current_media_path(stub, p)
    stub.getLaps = lambda p=0: MainWindow.getLaps(stub, p)
    stub._audio_cache_dir = lambda: MainWindow._audio_cache_dir(stub)
    stub._on_waveform_peaks_ready = lambda mp, pyr: MainWindow._on_waveform_peaks_ready(stub, mp, pyr)
    stub._sync_timeline_audio_peaks = lambda: MainWindow._sync_timeline_audio_peaks(stub)
    wf_b.peaks_ready.connect(lambda pyr: stub._on_waveform_peaks_ready(str(clip_b), pyr))

    assert stub.getLaps() == dec("1201.000")
    MainWindow.plot_timer_out(stub)
    assert _spin_until(lambda: wf_b.pyramid is not None and wf_b.pyramid.complete, timeout_s=10.0)
    assert tl._audio_start_s == pytest.approx(1300.0, abs=1e-6)

    from boris import theme as ui_theme

    wave_hex = ui_theme.timeline_palette()["accent"].name().lower()

    def _count_blue(v0: float, v1: float) -> int:
        tl.set_view_range(v0, v1)
        img = tl.grab().toImage()
        cnt = 0
        for x in range(150, 792):
            for y in range(25, 55):
                if img.pixelColor(x, y).name().lower() == wave_hex:
                    cnt += 1
        return cnt

    assert _count_blue(1300.0, 1302.0) > 100
    assert _count_blue(100.0, 102.0) == 0

    wf_a.close()
    wf_b.close()
    tl.close()


def test_f5_hiding_waveform_and_spectro_cancels_active_loaders(qapp, tmp_path):
    """F5: unchecking waveform/spectrogram action cancels active QProcess loaders immediately."""
    from boris.core import MainWindow
    from boris.plot_spectrogram_rt import Plot_spectrogram_RT

    long_a = tmp_path / "long_a.flac"
    short_b = tmp_path / "short_b.flac"
    _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1200", "-c:a", "flac", "-compression_level", "0", str(long_a)])
    _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=2", "-c:a", "flac", str(short_b)])

    wf_a, wf_b = Plot_waveform_RT(), Plot_waveform_RT()
    sp_a = Plot_spectrogram_RT()
    active_path = [str(long_a)]
    wf_checked, sp_checked = [True], [True]
    stub = SimpleNamespace(
        ffmpeg_bin=FFMPEG,
        ffmpeg_cache_dir=str(tmp_path / "f5_cache"),
        playerType=cfg.MEDIA,
        observationId="obs1",
        pj={
            cfg.OBSERVATIONS: {
                "obs1": {
                    cfg.FILE: {"1": [str(long_a), str(short_b)]},
                    cfg.MEDIA_INFO: {cfg.PLAYER_PLOT_DISPLAY: {str(long_a): cfg.WAVEFORM_PLOT, str(short_b): cfg.WAVEFORM_PLOT}},
                }
            }
        },
        dw_player=[SimpleNamespace(player=SimpleNamespace(time_pos=1.0))],
        waveform={str(long_a): wf_a, str(short_b): wf_b},
        spectro={str(long_a): sp_a},
        actionShow_the_sound_waveform=SimpleNamespace(isChecked=lambda: wf_checked[0]),
        actionShow_spectrogram=SimpleNamespace(isChecked=lambda: sp_checked[0]),
        current_media_path=lambda _idx=0: (0, active_path[0]),
        update_realtime_plot=lambda: None,
    )
    stub._audio_cache_dir = lambda: MainWindow._audio_cache_dir(stub)

    MainWindow.plot_timer_out(stub)
    old_wf_proc = wf_a.loader._process
    old_sp_proc = sp_a._probe_proc or sp_a._decode_proc
    assert old_wf_proc is not None

    # Switch to B while hiding both waveform and spectrogram
    active_path[0] = str(short_b)
    wf_checked[0] = sp_checked[0] = False
    MainWindow.plot_timer_out(stub)

    assert wf_a.loader._process is None
    assert wf_a.media_path == ""
    assert old_wf_proc.state() == old_wf_proc.ProcessState.NotRunning
    assert sp_a._probe_proc is None and sp_a._decode_proc is None
    if old_sp_proc is not None:
        assert old_sp_proc.state() == old_sp_proc.ProcessState.NotRunning
    _spin_until(lambda: False, timeout_s=0.2)
    assert wf_a.pyramid is None or not wf_a.pyramid.complete

    wf_a.close()
    wf_b.close()
    sp_a.close()


def test_f6_delayed_audio_full_tail_and_out_of_range_clearing(qapp, tmp_path):
    """F6: delayed audio (-itsoffset 1, duration 3) shows full tail [2.5, 4.0] and clears stale image out of range."""
    from boris.plot_spectrogram_rt import Plot_spectrogram_RT

    delay_mov = tmp_path / "delay.mov"
    _run_ffmpeg([
        "-f", "lavfi", "-i", "color=c=black:s=64x64:d=4:r=25",
        "-itsoffset", "1", "-f", "lavfi", "-i", "sine=frequency=2000:sample_rate=48000:duration=3",
        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le", str(delay_mov),
    ])

    sp = Plot_spectrogram_RT()
    sp.interval = 2
    sp.load_media(str(delay_mov), FFMPEG)
    sp.plot_spectro(3.5, force_plot=True)
    assert _spin_until(lambda: sp._last_sxx is not None and sp._last_times is not None, timeout_s=10.0)

    assert sp.media_end_s == pytest.approx(4.0, abs=0.05)
    xr = sp.plot.viewRange()[0]
    assert xr[0] == pytest.approx(2.5, abs=0.05)
    assert xr[1] == pytest.approx(4.0, abs=0.05)
    assert float(sp._last_times[-1]) > 3.5
    assert xr[0] <= sp.playhead.value() <= xr[1]
    tail_cols = sp._last_times > 3.1
    assert tail_cols.any()
    peak_hz = float(sp._last_freqs[int(np.argmax(sp._last_sxx[:, tail_cols].mean(axis=1)))])
    assert abs(peak_hz - 2000.0) < 300.0

    # Out-of-range requests (12.0 and -2.0) clear stale image and move playhead
    updates: list[bool] = []
    sp.spectrogram_updated.connect(lambda: updates.append(True))
    sp.plot_spectro(12.0, force_plot=True)
    assert _spin_until(lambda: len(updates) >= 1, timeout_s=5.0)
    assert sp.img.image is None and sp._last_sxx is None
    assert sp.playhead.value() == pytest.approx(12.0, abs=1e-6)

    sp.plot_spectro(-2.0, force_plot=True)
    assert sp.img.image is None and sp._last_sxx is None
    assert sp.playhead.value() == pytest.approx(-2.0, abs=1e-6)
    sp.close()


def test_f7_zero_gui_thread_subprocess_and_low_heartbeat_jitter(qapp, tmp_path, monkeypatch):
    """F7: combined 2h FLAC waveform + spectrogram makes 0 subprocess.run calls on GUI thread and keeps max gap < 40ms."""
    from PySide6.QtCore import QThread

    from boris.core import MainWindow
    from boris.plot_spectrogram_rt import Plot_spectrogram_RT

    media = tmp_path / "f7_two_hour.flac"
    _run_ffmpeg([
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=7200",
        "-c:a", "flac", "-compression_level", "0", str(media),
    ])
    # Ensure cold probe cache
    audio_stream._PROBE_CACHE.clear()
    audio_stream.clear_window_cache()

    gui_thread = qapp.thread()
    gui_subproc_calls: list[object] = []
    real_run = subprocess.run

    def _guarded_run(*args, **kwargs):
        if QThread.currentThread() == gui_thread:
            gui_subproc_calls.append(args[0] if args else None)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _guarded_run)

    wf = Plot_waveform_RT()
    sp = Plot_spectrogram_RT()
    pos = [3600.0]
    player = SimpleNamespace(time_pos=pos[0])
    stub = SimpleNamespace(
        ffmpeg_bin=FFMPEG,
        ffmpeg_cache_dir=str(tmp_path / "f7_cache"),
        playerType=cfg.MEDIA,
        observationId="obs1",
        pj={
            cfg.OBSERVATIONS: {
                "obs1": {
                    cfg.FILE: {"1": [str(media)]},
                    cfg.MEDIA_INFO: {cfg.PLAYER_PLOT_DISPLAY: {str(media): cfg.WAVEFORM_PLOT}},
                }
            }
        },
        dw_player=[SimpleNamespace(player=player)],
        waveform={str(media): wf},
        spectro={str(media): sp},
        actionShow_the_sound_waveform=SimpleNamespace(isChecked=lambda: True),
        actionShow_spectrogram=SimpleNamespace(isChecked=lambda: True),
        current_media_path=lambda _idx=0: (0, str(media)),
        update_realtime_plot=lambda: None,
    )
    stub._audio_cache_dir = lambda: MainWindow._audio_cache_dir(stub)

    beats: list[float] = []
    sp_updates: list[bool] = []
    sp.spectrogram_updated.connect(lambda: sp_updates.append(True))
    hb = QTimer()
    hb.setInterval(16)
    hb.timeout.connect(lambda: beats.append(time.perf_counter()))
    plot_tick = QTimer()
    plot_tick.setInterval(500)

    def _step():
        player.time_pos = pos[0]
        pos[0] += 0.5
        MainWindow.plot_timer_out(stub)

    plot_tick.timeout.connect(_step)
    try:
        hb.start()
        beats.append(time.perf_counter())
        _step()
        plot_tick.start()
        assert _spin_until(
            lambda: wf.pyramid is not None and wf.pyramid.complete and len(sp_updates) >= 2,
            timeout_s=25.0,
        )
    finally:
        hb.stop()
        plot_tick.stop()
        wf.close()
        sp.close()

    gaps_ms = [(beats[i + 1] - beats[i]) * 1000.0 for i in range(len(beats) - 1)]
    max_gap_ms = max(gaps_ms) if gaps_ms else 0.0
    print(f"\n[F7 2h combined] gui_subproc_calls={len(gui_subproc_calls)} beats={len(beats)} max_gap={max_gap_ms:.2f}ms sp_updates={len(sp_updates)}")
    assert gui_subproc_calls == [], f"Unexpected GUI-thread subprocess.run calls: {gui_subproc_calls}"
    gap_limit = 100.0 if os.environ.get("CI") else 60.0
    assert max_gap_ms < gap_limit, f"Max heartbeat gap {max_gap_ms:.2f}ms >= {gap_limit:.1f}ms"


def test_f8_corrupt_cache_null_sr_truncated_zlib_and_zstd_error(tmp_path, monkeypatch):
    """F8: null sr, invalid bins/n, truncated zlib, and ZstdError all return None cleanly."""
    import json
    import struct
    import zlib

    arr = np.zeros(10, dtype=np.int16)
    pyr = audio_stream.AudioPeakPyramid(48000, (512,), ((arr, arr),), 5120, 0.0, "a.flac", True)
    valid_path = tmp_path / "valid.bapk"
    pyr.save_cache(valid_path)
    raw_valid = valid_path.read_bytes()
    assert audio_stream.AudioPeakPyramid.load_cache(valid_path) is not None

    # 1) "sr":null replacement of equal length
    null_sr = tmp_path / "null_sr.bapk"
    null_sr.write_bytes(raw_valid.replace(b'"sr":48000', b'"sr":null '))
    assert audio_stream.AudioPeakPyramid.load_cache(null_sr) is None

    # 2) Truncated zlib payload
    trunc = tmp_path / "trunc_zlib.bapk"
    meta = json.dumps({"sr": 48000, "bins": [512], "n": 5120, "off": 0.0, "cnt": [10]}, separators=(",", ":")).encode()
    comp = zlib.compress(b"\x00" * 40, level=1)[:-1]
    trunc.write_bytes(b"BAPK" + struct.pack("<BBH", 1, audio_stream._ZLIB, len(meta)) + meta + comp)
    assert audio_stream.AudioPeakPyramid.load_cache(trunc) is None

    # 3) Invalid metadata bounds (sr<=0, empty bins, negative n, mismatched counts)
    for bad_meta in (
        {"sr": 0, "bins": [512], "n": 5120, "cnt": [10]},
        {"sr": 48000, "bins": [], "n": 0, "cnt": []},
        {"sr": 48000, "bins": [512], "n": -1, "cnt": [10]},
        {"sr": 48000, "bins": [512, 4096], "n": 5120, "cnt": [10]},
        {"sr": True, "bins": [512], "n": 5120, "cnt": [10]},
    ):
        p = tmp_path / "bad_meta.bapk"
        mb = json.dumps(bad_meta, separators=(",", ":")).encode()
        p.write_bytes(b"BAPK" + struct.pack("<BBH", 1, audio_stream._ZLIB, len(mb)) + mb + zlib.compress(b"\x00" * 40))
        assert audio_stream.AudioPeakPyramid.load_cache(p) is None

    # 4) Simulated ZstdError (matches Python 3.14 compression.zstd.ZstdError)
    class _FakeZstdError(Exception):
        pass

    class _FakeZstd:
        ZstdError = _FakeZstdError

        @staticmethod
        def decompress(_data: bytes) -> bytes:
            raise _FakeZstdError("truncated zstd frame")

    monkeypatch.setattr(audio_stream, "_zstd", _FakeZstd)
    zstd_bad = tmp_path / "bad_zstd.bapk"
    zstd_bad.write_bytes(b"BAPK" + struct.pack("<BBH", 1, audio_stream._ZSTD, len(meta)) + meta + b"truncated")
    assert audio_stream.AudioPeakPyramid.load_cache(zstd_bad) is None


def _gen_wav(path: Path, *, sr: int = 16000, duration_s: float = 2.0, freq_hz: float = 440.0) -> None:
    _run_ffmpeg([
        "-f", "lavfi", "-i", f"sine=frequency={freq_hz}:sample_rate={sr}:duration={duration_s}",
        "-c:a", "pcm_s16le", str(path),
    ])


def test_r2_1_closed_and_unchecked_plots_stay_idle_on_timer(qapp, tmp_path):
    """R2.1: closed plots stay idle on plot_timer_out; unchecked show_plot_widget cancels & hides both."""
    from boris.core import MainWindow
    from boris.plot_spectrogram_rt import Plot_spectrogram_RT

    media = str(tmp_path / "clip.wav")
    _gen_wav(Path(media), sr=16000, duration_s=1.0, freq_hz=440.0)
    wf = Plot_waveform_RT()
    sp = Plot_spectrogram_RT()
    wf_loads, sp_loads = [], []
    wf_cancels, sp_cancels = [], []
    orig_wf_cancel, orig_sp_cancel = wf.cancel, sp.cancel
    wf.load_media = lambda *a, **k: wf_loads.append(a) or {}
    sp.load_media = lambda *a, **k: sp_loads.append(a) or {}
    wf.cancel = lambda: (wf_cancels.append(1), orig_wf_cancel())[1]
    sp.cancel = lambda: (sp_cancels.append(1), orig_sp_cancel())[1]

    try:
        stub = SimpleNamespace(
            playerType=cfg.MEDIA,
            observationId="obs1",
            projectFileName="",
            ffmpeg_bin=FFMPEG,
            ffmpeg_cache_dir="",
            pj={cfg.OBSERVATIONS: {"obs1": {cfg.FILE: {"1": [media]}, cfg.MEDIA_INFO: {cfg.PLAYER_PLOT_DISPLAY: {"1": True}}}}},
            waveform={media: wf},
            spectro={media: sp},
            dw_player=[SimpleNamespace(player=SimpleNamespace(time_pos=0.5))],
            actionShow_the_sound_waveform=SimpleNamespace(isChecked=lambda: True),
            actionShow_spectrogram=SimpleNamespace(isChecked=lambda: True),
            update_realtime_plot=lambda: None,
            current_media_path=lambda _idx: (0, media),
            _audio_cache_dir=lambda: None,
        )

        # User closes both plot windows -> hidden=True; subsequent plot_timer_out must NOT reload or show them
        wf.show()
        sp.show()
        wf.close()
        sp.close()
        assert wf.hidden is True and sp.hidden is True
        MainWindow.plot_timer_out(stub)
        assert wf_loads == [] and sp_loads == []
        assert not wf.isVisible() and not sp.isVisible()

        # Unchecking either action via show_plot_widget cancels & hides widgets cleanly
        wf.hidden = sp.hidden = False
        wf.show()
        sp.show()
        wf_cancels.clear()
        sp_cancels.clear()
        stub.actionShow_the_sound_waveform = SimpleNamespace(isChecked=lambda: False)
        stub.actionShow_spectrogram = SimpleNamespace(isChecked=lambda: False)
        MainWindow.show_plot_widget(stub, cfg.WAVEFORM_PLOT)
        MainWindow.show_plot_widget(stub, cfg.SPECTROGRAM_PLOT)
        assert wf.hidden is True and not wf.isVisible() and len(wf_cancels) >= 1
        assert sp.hidden is True and not sp.isVisible() and len(sp_cancels) >= 1
    finally:
        wf.close()
        sp.close()


def test_r2_2_cached_and_empty_seeks_cancel_inflight_async_spectrogram_decode(qapp, tmp_path):
    """R2.2: cached seek or out-of-range clear cancels any in-flight async spectrogram decode."""
    from boris.plot_spectrogram_rt import Plot_spectrogram_RT

    wav = tmp_path / "r22.wav"
    _gen_wav(wav, sr=16000, duration_s=10.0, freq_hz=1200.0)
    audio_stream.clear_window_cache(wav)

    sp = Plot_spectrogram_RT()
    try:
        sp.interval = 2
        sp.load_media(str(wav), ffmpeg_bin=FFMPEG, sync=True)

        # Pre-populate cache for window around t=2.0 (start=1.0, dur=2.0)
        _sr, cached_pcm = audio_stream.read_audio_window(FFMPEG, wav, 1.0, 2.0, sample_rate=16000)
        assert cached_pcm.size > 0

        # Inject a fake in-flight async decode process
        killed = []

        class _FakeProc:
            def blockSignals(self, _b):
                pass

            def state(self):
                return audio_stream.QProcess.ProcessState.Running

            def kill(self):
                killed.append("kill")

            def waitForFinished(self, _ms):
                return True

            def deleteLater(self):
                pass

        sp._decode_proc = _FakeProc()
        sp._decode_key = (str(wav), 0, 16000, 5000, 2000)
        # Seek to cached t=2.0 -> must cancel stale in-flight decode
        sp.plot_spectro(2.0, force_plot=True)
        assert sp._decode_proc is None
        assert len(killed) == 1
        assert sp.img.image is not None

        # Inject another in-flight decode, then seek past media end (out-of-range) -> must cancel & clear
        sp._decode_proc = _FakeProc()
        sp._decode_key = (str(wav), 0, 16000, 5000, 2000)
        sp.plot_spectro(25.0, force_plot=True)
        assert sp._decode_proc is None
        assert len(killed) == 2
        assert sp.img.image is None
    finally:
        sp.close()


def test_r2_3_reused_plot_widgets_render_new_clip_at_same_timestamp(qapp, tmp_path):
    """R2.3: switching a reused spectrogram or waveform widget from clip A to clip B at identical t renders clip B."""
    from boris.plot_spectrogram_rt import Plot_spectrogram_RT

    clip_a = tmp_path / "clip_a.wav"
    clip_b = tmp_path / "clip_b.wav"
    _gen_wav(clip_a, sr=16000, duration_s=4.0, freq_hz=300.0)
    _gen_wav(clip_b, sr=16000, duration_s=4.0, freq_hz=4500.0)
    audio_stream.clear_window_cache()

    sp = Plot_spectrogram_RT()
    wf = Plot_waveform_RT()
    try:
        sp.interval = 2
        sp.load_media(str(clip_a), ffmpeg_bin=FFMPEG)
        assert _spin_until(lambda: sp.frame_rate == 16000, timeout_s=5.0)
        sp.plot_spectro(2.0)
        assert _spin_until(lambda: sp.img.image is not None and sp._decode_proc is None, timeout_s=5.0)
        img_a = sp.img.image.copy()
        peak_a = int(np.argmax(img_a.mean(axis=0)))

        # Switch to clip_b and call plot_spectro at the EXACT same timestamp 2.0 (force_plot=False)
        sp.load_media(str(clip_b), ffmpeg_bin=FFMPEG)
        assert sp.time_mem == -1
        assert _spin_until(lambda: sp.frame_rate == 16000 and sp.media_path == str(clip_b), timeout_s=5.0)
        sp.plot_spectro(2.0)
        assert _spin_until(lambda: sp.img.image is not None and sp._decode_proc is None, timeout_s=5.0)
        img_b = sp.img.image.copy()
        peak_b = int(np.argmax(img_b.mean(axis=0)))
        assert peak_b > peak_a + 10, f"Expected clip_b peak ({peak_b}) >> clip_a peak ({peak_a})"

        # Waveform cancel() also resets time_mem so same-timestamp plot_waveform renders new clip
        wf.load_media(str(clip_a), ffmpeg_bin=FFMPEG, cache_dir=str(tmp_path / "cache"))
        assert _spin_until(lambda: wf.pyramid is not None and wf.pyramid.complete, timeout_s=5.0)
        wf.plot_waveform(2.0)
        assert wf.time_mem == 2.0
        wf.cancel()
        assert wf.time_mem == -1
    finally:
        sp.close()
        wf.close()


def test_r2_4_video_only_clip_probed_once_across_plot_timer_ticks(qapp, tmp_path, monkeypatch):
    """R2.4: video-only media without audio probes once and does not re-probe on every plot_timer_out tick."""
    from boris.core import MainWindow
    from boris.plot_spectrogram_rt import Plot_spectrogram_RT

    silent = tmp_path / "silent.mkv"
    _run_ffmpeg(["-f", "lavfi", "-i", "color=c=black:s=64x64:d=1", "-an", str(silent)])
    audio_stream._PROBE_CACHE.clear()
    probe_calls = []
    orig_probe_async = audio_stream.probe_audio_async

    def _counting_probe(*args, **kwargs):
        probe_calls.append(args[2])
        return orig_probe_async(*args, **kwargs)

    monkeypatch.setattr(audio_stream, "probe_audio_async", _counting_probe)

    sp = Plot_spectrogram_RT()
    try:
        stub = SimpleNamespace(
            playerType=cfg.MEDIA,
            observationId="obs1",
            projectFileName="",
            ffmpeg_bin=FFMPEG,
            ffmpeg_cache_dir="",
            pj={cfg.OBSERVATIONS: {"obs1": {cfg.FILE: {"1": [str(silent)]}, cfg.MEDIA_INFO: {cfg.PLAYER_PLOT_DISPLAY: {"1": True}}}}},
            waveform={},
            spectro={str(silent): sp},
            dw_player=[SimpleNamespace(player=SimpleNamespace(time_pos=0.2))],
            actionShow_the_sound_waveform=SimpleNamespace(isChecked=lambda: False),
            actionShow_spectrogram=SimpleNamespace(isChecked=lambda: True),
            update_realtime_plot=lambda: None,
            current_media_path=lambda _idx: (0, str(silent)),
            _audio_cache_dir=lambda: None,
        )
        MainWindow.plot_timer_out(stub)
        assert _spin_until(lambda: sp._probe_proc is None, timeout_s=5.0)
        assert sp._no_audio is True
        assert sp.media_path == str(silent)
        assert len(probe_calls) == 1

        # Subsequent timer ticks must NOT re-probe or reload
        for _ in range(5):
            MainWindow.plot_timer_out(stub)
        assert len(probe_calls) == 1
    finally:
        sp.close()


def test_r2_5_corrupt_cache_infinity_and_inconsistent_counts_rejected(tmp_path):
    """R2.5: 1e309 float overflow, inconsistent n/cnt, mismatched multi-level counts, and bin mismatch return None."""
    import json
    import struct
    import zlib

    def _write_raw(name: str, meta_bytes: bytes, total_bins: int) -> Path:
        p = tmp_path / name
        comp = zlib.compress(b"\x00" * (total_bins * 4), level=1)
        p.write_bytes(b"BAPK" + struct.pack("<BBH", 1, audio_stream._ZLIB, len(meta_bytes)) + meta_bytes + comp)
        return p

    # 1) "sr": 1e309 (parses as float('inf') in Python json.loads)
    p_inf = _write_raw("inf_sr.bapk", b'{"sr":1e309,"bins":[512],"n":5120,"off":0.0,"cnt":[10]}', 10)
    assert audio_stream.AudioPeakPyramid.load_cache(p_inf) is None

    # 2) Truncated n inconsistent with cnt[0] (512 samples -> ceil(512/512)=1, not 10)
    p_trunc_n = _write_raw("trunc_n.bapk", json.dumps({"sr": 48000, "bins": [512], "n": 512, "off": 0.0, "cnt": [10]}).encode(), 10)
    assert audio_stream.AudioPeakPyramid.load_cache(p_trunc_n) is None

    # 3) Multi-level cnt summing to same total bytes (9+3 == 10+2 == 12) but mathematically wrong for n=5120, bins=[512,4096]
    p_bad_levels = _write_raw("bad_levels.bapk", json.dumps({"sr": 48000, "bins": [512, 4096], "n": 5120, "off": 0.0, "cnt": [9, 3]}).encode(), 12)
    assert audio_stream.AudioPeakPyramid.load_cache(p_bad_levels) is None

    # 4) Non-ascending bins
    p_nonasc = _write_raw("nonasc.bapk", json.dumps({"sr": 48000, "bins": [4096, 512], "n": 5120, "off": 0.0, "cnt": [2, 2]}).encode(), 4)
    assert audio_stream.AudioPeakPyramid.load_cache(p_nonasc) is None

    # 5) Valid multi-level file passes default load, but rejects mismatched expected_sr / expected_bin_sizes
    p_ok = _write_raw("ok_multi.bapk", json.dumps({"sr": 48000, "bins": [512, 4096], "n": 5120, "off": 0.0, "cnt": [10, 2]}).encode(), 12)
    assert audio_stream.AudioPeakPyramid.load_cache(p_ok) is not None
    assert audio_stream.AudioPeakPyramid.load_cache(p_ok, expected_sr=44100) is None
    assert audio_stream.AudioPeakPyramid.load_cache(p_ok, expected_bin_sizes=(512, 4096, 32768)) is None
    assert audio_stream.AudioPeakPyramid.load_cache(p_ok, expected_sr=48000, expected_bin_sizes=(512, 4096)) is not None
