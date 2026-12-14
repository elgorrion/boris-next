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

import numpy as np
import pytest
from PySide6.QtCore import QEventLoop, QTimer

from boris import audio_stream
from boris import config as cfg
from boris.plot_waveform_rt import Plot_waveform_RT
from boris.timeline_widget import TimelineWidget

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FFMPEG = shutil.which("ffmpeg")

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
import sys
import numpy as np
from PySide6.QtWidgets import QApplication
from boris import audio_stream
from boris.plot_spectrogram_rt import Plot_spectrogram_RT
from boris.plot_waveform_rt import Plot_waveform_RT

assert "scipy" not in sys.modules, "scipy must not be imported by audio_stream or RT plots"
app = QApplication([])
sp = Plot_spectrogram_RT()
res = sp.load_media({str(clip)!r}, {FFMPEG!r})
assert "error" not in res, res
assert sp.frame_rate == 96000
assert sp.sb_freq_max.maximum() == 48000
assert sp.sb_freq_max.value() == 48000

sp.interval = 2
sp.plot_spectro(1.0, force_plot=True)
assert sp._last_freqs is not None and sp._last_sxx is not None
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
