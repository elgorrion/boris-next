"""Tests for Wave 7 Commit 2: 100% self-contained media stack (imageio-ffmpeg + QtMultimedia),
zero required system tools (empty-PATH tests), pure-Python memory probing, pure-Qt transition
diagrams, and source audit confirming all legacy OS shell hacks are gone.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import imageio_ffmpeg
import numpy as np
import pytest
from PIL import Image
from PySide6.QtCore import QCoreApplication

from boris import about, async_workers, audio_stream, plot_spectrogram_rt, transitions
from boris import utilities as util

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BORIS_DIR = PROJECT_ROOT / "boris"
BUNDLED_FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


def _pump_until(pred, timeout_s: float = 10.0) -> bool:
    app = QCoreApplication.instance()
    t0 = time.monotonic()
    while not pred() and (time.monotonic() - t0) < timeout_s:
        if app is not None:
            app.processEvents()
        time.sleep(0.01)
    return bool(pred())


def _make_media_clip(
    path: Path,
    *,
    with_video: bool = True,
    sample_rate: int = 16000,
    channels: int = 1,
    duration_s: float = 1.2,
    creation_time: str | None = None,
) -> Path:
    cmd = [BUNDLED_FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
    if with_video:
        cmd += ["-f", "lavfi", "-i", f"color=c=navy:s=160x120:r=25:d={duration_s}"]
    cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={sample_rate}:duration={duration_s}"]
    if with_video:
        cmd += ["-ac", str(channels), "-c:v", "mpeg4", "-c:a", "aac"]
    else:
        cmd += ["-ac", str(channels)]
    if creation_time is not None:
        cmd += ["-metadata", f"creation_time={creation_time}"]
    cmd.append(str(path))
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    return path


# ---------------------------------------------------------------------------
# 1. Empty-PATH bundled imageio-ffmpeg resolution & env override
# ---------------------------------------------------------------------------


def test_check_ffmpeg_path_empty_path_resolves_imageio_ffmpeg(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("BORIS_FFMPEG_BIN", raising=False)
    monkeypatch.setenv("PATH", "")

    ok, resolved = util.check_ffmpeg_path()
    assert ok is True
    assert resolved
    assert Path(resolved).is_file()
    assert Path(resolved).resolve() == Path(BUNDLED_FFMPEG).resolve()

    # BORIS_FFMPEG_BIN takes highest priority when valid
    monkeypatch.setenv("BORIS_FFMPEG_BIN", BUNDLED_FFMPEG)
    ok_env, resolved_env = util.check_ffmpeg_path()
    assert ok_env is True
    assert resolved_env == BUNDLED_FFMPEG


# ---------------------------------------------------------------------------
# 2. Audio probe, peak loader, and spectrogram under empty PATH (no ffprobe)
# ---------------------------------------------------------------------------


def test_audio_pipeline_empty_path_using_only_imageio_ffmpeg(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clip = _make_media_clip(tmp_path / "tone.mp4", with_video=True, sample_rate=44100, channels=2, duration_s=1.5)
    monkeypatch.setenv("PATH", "")
    audio_stream._PROBE_CACHE.clear()
    audio_stream.clear_window_cache(clip)

    ok, ff = util.check_ffmpeg_path()
    assert ok is True
    assert audio_stream.ffprobe_for_ffmpeg(ff) is None

    # Synchronous probe via ffmpeg -i fallback
    info = audio_stream.probe_audio_stream(ff, clip)
    assert info.has_audio is True
    assert info.sample_rate == 44100
    assert info.channels == 2
    assert info.duration_s == pytest.approx(1.5, abs=0.25)

    # Async probe via ffmpeg -i fallback (fresh cache)
    audio_stream._PROBE_CACHE.clear()
    async_infos: list[audio_stream.AudioStreamInfo] = []
    sync_info, proc = audio_stream.probe_audio_async(qapp, ff, clip, 0, lambda _p, si: async_infos.append(si))
    assert sync_info is None and proc is not None
    assert _pump_until(lambda: bool(async_infos))
    assert async_infos[0].has_audio is True
    assert async_infos[0].sample_rate == 44100
    audio_stream.release_qprocess(proc)

    # AudioPeakLoader with imageio-ffmpeg only (no ffprobe)
    audio_stream._PROBE_CACHE.clear()
    cache_dir = tmp_path / "peaks_cache"
    loader = audio_stream.AudioPeakLoader()
    finished: list[audio_stream.AudioPeakPyramid] = []
    errors: list[str] = []
    loader.finished.connect(finished.append)
    loader.failed.connect(errors.append)
    loader.start(clip, ffmpeg_bin=ff, cache_dir=cache_dir)
    assert _pump_until(lambda: bool(finished) or bool(errors)), f"loader timed out; errors={errors}"
    assert not errors
    pyr = finished[0]
    assert pyr.complete is True
    assert pyr.sample_rate == 44100
    assert pyr.total_samples > 40_000
    assert list(cache_dir.glob("peaks_*.bapk"))

    # Plot_spectrogram_RT with imageio-ffmpeg only (no ffprobe)
    audio_stream._PROBE_CACHE.clear()
    audio_stream.clear_window_cache(clip)
    sp = plot_spectrogram_rt.Plot_spectrogram_RT()
    updated: list[bool] = []
    sp.spectrogram_updated.connect(lambda: updated.append(True))
    res = sp.load_media(str(clip), ffmpeg_bin=ff)
    assert "error" not in res
    sp.plot_spectro(0.75, force_plot=True)
    assert _pump_until(lambda: bool(updated) and sp._last_sxx is not None)
    assert sp.frame_rate == 44100
    assert sp._last_sxx.size > 0
    sp.cancel()
    sp.deleteLater()


# ---------------------------------------------------------------------------
# 3. Zero-ffmpeg AudioPeakLoader QAudioDecoder fallback + BAPK cache
# ---------------------------------------------------------------------------


def test_audio_peak_loader_qaudio_decoder_fallback_builds_pyramid_and_cache(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    wav = _make_media_clip(tmp_path / "sine.wav", with_video=False, sample_rate=16000, channels=1, duration_s=1.0)
    mp4 = _make_media_clip(tmp_path / "stereo.mp4", with_video=True, sample_rate=44100, channels=2, duration_s=1.0)
    monkeypatch.setenv("PATH", "")

    for clip, expected_sr in ((wav, 16000), (mp4, 44100)):
        audio_stream._PROBE_CACHE.clear()
        cache_dir = tmp_path / f"qt_cache_{clip.stem}"
        loader = audio_stream.AudioPeakLoader()
        finished: list[audio_stream.AudioPeakPyramid] = []
        errors: list[str] = []
        loader.finished.connect(finished.append)
        loader.failed.connect(errors.append)

        loader.start(clip, ffmpeg_bin="", cache_dir=cache_dir)
        assert _pump_until(lambda fin=finished, errs=errors: bool(fin) or bool(errs)), f"QAudioDecoder timed out for {clip.name}; errors={errors}"
        assert not errors, f"QAudioDecoder failed for {clip.name}: {errors}"
        pyr = finished[0]
        assert pyr.complete is True
        assert pyr.sample_rate == expected_sr
        assert pyr.total_samples >= int(expected_sr * 0.8)
        assert pyr.max_abs > 100.0

        bapk_files = list(cache_dir.glob("peaks_*.bapk"))
        assert len(bapk_files) == 1
        loaded = audio_stream.AudioPeakPyramid.load_cache(bapk_files[0], expected_sr=expected_sr)
        assert loaded is not None
        assert loaded.total_samples == pyr.total_samples


# ---------------------------------------------------------------------------
# 4. Zero-CLI MediaProbeQueue QtMultimedia fallback
# ---------------------------------------------------------------------------


def test_media_probe_queue_qtmultimedia_fallback_without_ffmpeg(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mp4 = _make_media_clip(tmp_path / "qt_probe.mp4", with_video=True, sample_rate=44100, channels=2, duration_s=1.0)
    missing = tmp_path / "missing.mp4"
    monkeypatch.setenv("PATH", "")

    results: list[dict] = []
    queue = async_workers.MediaProbeQueue("", [str(mp4), str(missing)], max_concurrent=2, ffprobe_bin="")
    queue.finished.connect(results.append)
    queue.start()
    assert _pump_until(lambda: bool(results))

    got = results[0]
    meta = got[str(mp4)]
    assert "error" not in meta, meta
    assert meta["analysis_program"] == "qtmultimedia"
    assert meta["has_video"] is True
    assert meta["has_audio"] is True
    assert float(meta["duration"]) == pytest.approx(1.0, abs=0.25)
    assert meta["resolution"] == "160x120"
    assert "error" in got[str(missing)]


# ---------------------------------------------------------------------------
# 5. extract_video_creation_date via ffmpeg -i when ffprobe is absent
# ---------------------------------------------------------------------------


def test_extract_video_creation_date_ffmpeg_fallback_and_1904_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    good_mp4 = _make_media_clip(tmp_path / "dated.mp4", creation_time="2025-08-19T14:25:36Z", duration_s=0.2)
    epoch1904_mp4 = _make_media_clip(tmp_path / "epoch1904.mp4", creation_time="1904-01-01T00:00:00Z", duration_s=0.2)

    monkeypatch.setenv("PATH", "")
    assert util.which("ffprobe") is None

    ts = util.extract_video_creation_date(str(good_mp4), ffmpeg_bin=BUNDLED_FFMPEG)
    assert ts == pytest.approx(dt.datetime(2025, 8, 19, 14, 25, 36, tzinfo=dt.UTC).timestamp())

    # Also resolves bundled imageio-ffmpeg automatically when default ffmpeg_bin="ffmpeg" is used under empty PATH
    ts_auto = util.extract_video_creation_date(str(good_mp4))
    assert ts_auto == pytest.approx(dt.datetime(2025, 8, 19, 14, 25, 36, tzinfo=dt.UTC).timestamp())

    # QuickTime/MP4 1904-01-01 default epoch must still be rejected
    assert util.extract_video_creation_date(str(epoch1904_mp4), ffmpeg_bin=BUNDLED_FFMPEG) is None


# ---------------------------------------------------------------------------
# 6. Pure-Python memory probing (zero subprocesses)
# ---------------------------------------------------------------------------


def test_get_memory_zero_subprocesses(monkeypatch: pytest.MonkeyPatch):
    def _forbid(*_args, **_kwargs):
        raise AssertionError("Subprocess must not be called by get_memory / mem_info")

    monkeypatch.setattr(subprocess, "run", _forbid)
    monkeypatch.setattr(subprocess, "check_output", _forbid)
    monkeypatch.setattr(util.subprocess, "run", _forbid)
    monkeypatch.setattr(util.subprocess, "check_output", _forbid)

    err, info = util.get_memory()
    assert err is False, info
    assert info["total_memory"] > 0
    assert info["free_memory"] >= 0
    assert info["used_memory"] >= 0


# ---------------------------------------------------------------------------
# 7. Pure-Qt transition diagram renderer without Graphviz `dot`
# ---------------------------------------------------------------------------


def test_transition_flow_diagram_pure_qt_without_dot(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PATH", "")
    matrix = "\tEat\tSleep\tWalk\nEat\t0.100\t0.400\t0.500\nSleep\t0.600\t0.000\t0.400\nWalk\t0.300\t0.700\t0.000\n"
    err, gv = transitions.create_transitions_gv_from_matrix(matrix)
    assert err is False

    out_png = tmp_path / "flow.png"
    assert transitions.render_transition_diagram_qt(gv, out_png) is True
    assert out_png.is_file() and out_png.stat().st_size > 1000

    # Verify PNG is valid and non-blank (contains drawn edges/nodes, not solid white)
    with Image.open(out_png) as img:
        assert img.width >= 760 and img.height >= 760
        colors = img.convert("RGB").getcolors(maxcolors=256 * 256)
        assert colors is not None and len(colors) > 5

    # Also accepts raw TSV matrix directly and supports SVG output
    out_svg = tmp_path / "flow.svg"
    assert transitions.render_transition_diagram_qt(matrix, out_svg) is True
    assert "<svg" in out_svg.read_text(encoding="utf-8")

    # End-to-end transitions_flow_diagram() works cleanly with empty PATH (no dot error)
    matrix_file = tmp_path / "matrix.tsv"
    matrix_file.write_text(matrix, encoding="utf-8")
    shown_info: list[str] = []
    monkeypatch.setattr(transitions.QFileDialog, "getOpenFileNames", lambda *_a, **_k: ([str(matrix_file)], ""))
    monkeypatch.setattr(transitions.QMessageBox, "information", lambda _p, _t, text: shown_info.append(text))
    monkeypatch.setattr(transitions.QMessageBox, "critical", lambda *_a, **_k: pytest.fail("Should not show critical error"))

    transitions.transitions_flow_diagram()
    assert Path(f"{matrix_file}.png").is_file()
    assert shown_info and ".png" in shown_info[0]


# ---------------------------------------------------------------------------
# 8. About dialog safety under empty PATH / missing ffmpeg
# ---------------------------------------------------------------------------


def test_about_dialog_no_shell_getoutput_under_empty_path(qapp, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PATH", "")
    captured: dict[str, str] = {}

    class _FakeMsgBox:
        StandardButton = SimpleNamespace(Ok=1)

        def setIconPixmap(self, _pm): ...
        def setWindowTitle(self, _t): ...
        def setStandardButtons(self, _b): ...
        def setDefaultButton(self, _b): ...
        def setEscapeButton(self, _b): ...
        def setInformativeText(self, _t): ...

        def setDetailedText(self, text: str):
            captured["details"] = text

        def exec(self):
            return 0

    monkeypatch.setattr(about, "QMessageBox", _FakeMsgBox)
    about.actionAbout_activated(SimpleNamespace(ffmpeg_bin=""))
    assert "built-in Qt renderer" in captured["details"]


# ---------------------------------------------------------------------------
# 9. Source audit: zero legacy OS shell hacks remain in boris/
# ---------------------------------------------------------------------------


def test_zero_legacy_os_shell_hacks_in_boris():
    banned_patterns = (
        ("wmic", re.compile(r"\bwmic\b", re.IGNORECASE)),
        ("kdialog", re.compile(r"\bkdialog\b", re.IGNORECASE)),
        ("zenity", re.compile(r"\bzenity\b", re.IGNORECASE)),
        ("xdg-open", re.compile(r"xdg-open", re.IGNORECASE)),
        ("free -m", re.compile(r"free\s+-m", re.IGNORECASE)),
        ("subprocess.getoutput", re.compile(r"subprocess\.getoutput")),
        ("libmpv-2.dll", re.compile(r"libmpv-2\.dll", re.IGNORECASE)),
    )
    violations: list[str] = []
    for py_file in sorted(BORIS_DIR.rglob("*.py")):
        if py_file.name.endswith("_ui.py") or py_file.name.endswith("_qrc.py"):
            continue
        text = py_file.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            for label, pat in banned_patterns:
                if pat.search(line):
                    violations.append(f"{py_file.relative_to(PROJECT_ROOT)}:{lineno}: matched {label!r}: {line.strip()}")
    assert not violations, "Legacy OS shell hacks found in boris/:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# 10. Wave 7 T2 verification regressions (F4, F5, F6, F7)
# ---------------------------------------------------------------------------


def test_f4_delayed_audio_offset_both_fallbacks_empty_path(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """F4: both bundled-FFmpeg (no ffprobe) and QAudioDecoder fallbacks preserve start_time_offset_s on skew_pts.mkv and delay.mov."""
    skew = tmp_path / "skew_pts.mkv"
    subprocess.run(
        [
            BUNDLED_FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:d=10:r=25",
            "-f", "lavfi", "-i", "sine=frequency=2000:sample_rate=48000:duration=9",
            "-filter_complex", r"[0:v]setpts=PTS+10/TB[v];[1:a]volume=enable=not(between(t\,4\,5)):volume=0,asetpts=PTS+11/TB[a]",
            "-map", "[v]", "-map", "[a]", "-c:v", "mpeg4", "-c:a", "flac", str(skew),
        ],
        check=True,
    )
    delay = tmp_path / "delay.mov"
    subprocess.run(
        [
            BUNDLED_FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:d=4:r=25",
            "-itsoffset", "1", "-f", "lavfi", "-i", "sine=frequency=2000:sample_rate=48000:duration=3",
            "-c:v", "mpeg4", "-c:a", "pcm_s16le", str(delay),
        ],
        check=True,
    )

    monkeypatch.setenv("PATH", "")
    assert audio_stream.ffprobe_for_ffmpeg(BUNDLED_FFMPEG) is None

    # 1) Bundled FFmpeg fallback (no ffprobe)
    audio_stream._PROBE_CACHE.clear()
    audio_stream.clear_window_cache()
    skew_info = audio_stream.probe_audio_stream(BUNDLED_FFMPEG, skew)
    assert skew_info.has_audio and skew_info.sample_rate == 48000
    assert skew_info.start_time_s == pytest.approx(11.0, abs=0.05)
    assert skew_info.start_time_offset_s == pytest.approx(1.0, abs=0.05)
    assert skew_info.duration_s == pytest.approx(9.0, abs=0.05)
    assert skew_info.timeline_end_s == pytest.approx(10.0, abs=0.05)

    delay_info = audio_stream.probe_audio_stream(BUNDLED_FFMPEG, delay)
    assert delay_info.has_audio and delay_info.sample_rate == 48000
    assert delay_info.start_time_offset_s == pytest.approx(1.0, abs=0.05)
    assert delay_info.duration_s == pytest.approx(3.0, abs=0.05)
    assert delay_info.timeline_end_s == pytest.approx(4.0, abs=0.05)

    # Windowed PCM [0, 2] on delay.mov must pad leading 1s silence and deliver tone in [1, 2]
    sr, pcm = audio_stream.read_audio_window(BUNDLED_FFMPEG, delay, 0.0, 2.0)
    assert sr == 48000
    assert pcm.size >= 90_000
    assert int(np.max(np.abs(pcm[:24_000]))) < 10
    assert int(np.max(np.abs(pcm[52_000:90_000]))) > 2000

    # Peak loaders: both bundled FFmpeg and pure QAudioDecoder (ffmpeg_bin="")
    for label, ff_arg in (("bundled_ffmpeg", BUNDLED_FFMPEG), ("qt_decoder", "")):
        audio_stream._PROBE_CACHE.clear()
        for clip in (skew, delay):
            loader = audio_stream.AudioPeakLoader()
            done: list[audio_stream.AudioPeakPyramid] = []
            errs: list[str] = []
            loader.finished.connect(done.append)
            loader.failed.connect(errs.append)
            loader.start(clip, ffmpeg_bin=ff_arg, cache_dir=tmp_path / f"cache_{label}_{clip.stem}")
            assert _pump_until(lambda d=done, e=errs: bool(d) or bool(e)), f"{label} timed out on {clip.name}; errs={errs}"
            assert not errs, f"{label} failed on {clip.name}: {errs}"
            pyr = done[0]
            assert pyr.start_time_offset_s == pytest.approx(1.0, abs=0.05), f"{label} {clip.name}"
            if clip is skew:
                _, _, max_early = pyr.slice_window(4.1, 4.9)
                _, _, max_tone = pyr.slice_window(5.1, 5.9)
                assert (float(np.max(max_early)) < 100.0) if max_early.size else True
                assert max_tone.size > 0 and float(np.max(max_tone)) > 2000.0
                assert pyr.duration_s == pytest.approx(10.0, abs=0.1)
                cached_skew = audio_stream.probe_audio_stream(BUNDLED_FFMPEG, skew)
                assert cached_skew.start_time_s == pytest.approx(11.0, abs=0.05)
                assert cached_skew.start_time_offset_s == pytest.approx(1.0, abs=0.05)
                assert cached_skew.duration_s == pytest.approx(9.0, abs=0.05)
                assert cached_skew.timeline_end_s == pytest.approx(10.0, abs=0.05)
            else:
                assert pyr.duration_s == pytest.approx(4.0, abs=0.1)


def test_f5_qt_audio_decoder_rejects_nondefault_stream_without_cache_poisoning(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """F5: QAudioDecoder refuses stream_idx != 0 without writing track 0 into stream_idx's cache key."""
    mkv = tmp_path / "two_tracks.mkv"
    subprocess.run(
        [
            BUNDLED_FFMPEG, "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1",
            "-map", "0:a", "-map", "1:a", "-c:a", "flac", str(mkv),
        ],
        check=True,
    )
    monkeypatch.setenv("PATH", "")
    audio_stream._PROBE_CACHE.clear()
    cache_dir = tmp_path / "shared_cache"

    loader_qt = audio_stream.AudioPeakLoader()
    qt_done: list[audio_stream.AudioPeakPyramid] = []
    qt_errs: list[str] = []
    loader_qt.finished.connect(qt_done.append)
    loader_qt.failed.connect(qt_errs.append)
    ret = loader_qt.start(mkv, ffmpeg_bin="", cache_dir=cache_dir, stream_idx=1)
    assert ret.has_audio is False
    assert qt_errs == ["Selecting non-default audio stream requires FFmpeg"]
    assert not qt_done
    assert not list(cache_dir.glob("*.bapk")) if cache_dir.exists() else True

    # Subsequent bundled-FFmpeg load for stream_idx=1 decodes the 440 Hz tone cleanly
    audio_stream._PROBE_CACHE.clear()
    loader_ff = audio_stream.AudioPeakLoader()
    ff_done: list[audio_stream.AudioPeakPyramid] = []
    ff_errs: list[str] = []
    loader_ff.finished.connect(ff_done.append)
    loader_ff.failed.connect(ff_errs.append)
    loader_ff.start(mkv, ffmpeg_bin=BUNDLED_FFMPEG, cache_dir=cache_dir, stream_idx=1)
    assert _pump_until(lambda: bool(ff_done) or bool(ff_errs))
    assert not ff_errs
    assert ff_done[0].max_abs > 2000.0


def test_f6_check_ffmpeg_path_is_strictly_lazy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """F6: check_ffmpeg_path never calls imageio_ffmpeg.get_ffmpeg_exe when BORIS_FFMPEG_BIN or PATH ffmpeg is valid."""
    calls = 0
    real_get = imageio_ffmpeg.get_ffmpeg_exe

    def _spy() -> str:
        nonlocal calls
        calls += 1
        return real_get()

    monkeypatch.setattr(imageio_ffmpeg, "get_ffmpeg_exe", _spy)

    # 1. Valid BORIS_FFMPEG_BIN -> 0 calls to imageio_ffmpeg
    monkeypatch.setenv("BORIS_FFMPEG_BIN", BUNDLED_FFMPEG)
    monkeypatch.setenv("PATH", "")
    ok, resolved = util.check_ffmpeg_path()
    assert ok is True and resolved == BUNDLED_FFMPEG
    assert calls == 0

    # 2. Valid PATH ffmpeg -> 0 calls to imageio_ffmpeg
    fake_bin_dir = tmp_path / "bin"
    fake_bin_dir.mkdir()
    fake_ffmpeg = fake_bin_dir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    fake_ffmpeg.symlink_to(BUNDLED_FFMPEG)
    monkeypatch.delenv("BORIS_FFMPEG_BIN", raising=False)
    monkeypatch.setenv("PATH", str(fake_bin_dir))
    ok_sys, resolved_sys = util.check_ffmpeg_path()
    assert ok_sys is True and Path(resolved_sys) == fake_ffmpeg
    assert calls == 0

    # 3. Empty PATH and no override -> exactly 1 lazy call to imageio_ffmpeg
    monkeypatch.setenv("PATH", "")
    ok_lazy, resolved_lazy = util.check_ffmpeg_path()
    assert ok_lazy is True and Path(resolved_lazy).resolve() == Path(BUNDLED_FFMPEG).resolve()
    assert calls == 1


def test_f7_media_probe_queue_multiple_missing_files_emits_finished_once(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """F7: MediaProbeQueue('') emits finished exactly once with all results when multiple missing files are probed."""
    missing1 = tmp_path / "missing_one.mp4"
    missing2 = tmp_path / "missing_two.mp4"
    monkeypatch.setenv("PATH", "")

    emissions: list[dict] = []
    queue = async_workers.MediaProbeQueue("", [str(missing1), str(missing2)], max_concurrent=2, ffprobe_bin="")
    queue.finished.connect(emissions.append)
    queue.start()

    # Pump events for 150 ms to catch any duplicate or premature finished signals
    t0 = time.monotonic()
    while time.monotonic() - t0 < 0.15:
        qapp.processEvents()
        time.sleep(0.01)

    assert len(emissions) == 1
    assert set(emissions[0].keys()) == {str(missing1), str(missing2)}
    assert "error" in emissions[0][str(missing1)]
    assert "error" in emissions[0][str(missing2)]
