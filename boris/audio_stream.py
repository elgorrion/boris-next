# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Streaming ffmpeg audio peak pyramid cache, windowed PCM reader, and pure-NumPy STFT."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PySide6.QtCore import QObject, QProcess, Signal

try:
    from compression import zstd as _zstd  # Python 3.14+ (PEP 784)
except ImportError:
    _zstd = None

DEFAULT_BIN_SIZES: tuple[int, ...] = (512, 4096, 32768)
_CACHE_MAGIC, _CACHE_VER, _ZSTD, _ZLIB = b"BAPK", 1, 1, 2
_MAX_WINDOW_CACHE, _MAX_PREALLOC_SAMPLES = 8, 24 * 3600 * 192_000
_WINDOW_CACHE: OrderedDict[tuple[object, ...], tuple[int, np.ndarray]] = OrderedDict()
_PROBE_CACHE: OrderedDict[tuple[object, ...], AudioStreamInfo] = OrderedDict()


@dataclass(slots=True)
class AudioStreamInfo:
    sample_rate: int
    duration_s: float
    start_time_s: float = 0.0
    start_time_offset_s: float = 0.0
    channels: int = 1
    has_audio: bool = True

    timeline_end_s = property(lambda self: max(self.duration_s, self.start_time_offset_s + self.duration_s))


def resolve_cache_dir(cache_dir: str | Path | None = None) -> Path:
    for cand in ((Path(cache_dir),) if cache_dir else ()) + (Path(tempfile.gettempdir()) / "boris_audio_peaks",):
        try:
            cand.mkdir(parents=True, exist_ok=True)
            return cand
        except OSError:
            continue
    raise OSError("Unable to create audio peak cache directory")


def _resolve_ffmpeg_bin(ffmpeg_bin: str) -> str | None:
    if not ffmpeg_bin:
        return None
    return ffmpeg_bin if Path(ffmpeg_bin).is_file() else shutil.which(ffmpeg_bin)


def ffprobe_for_ffmpeg(ffmpeg_bin: str) -> str | None:
    if not ffmpeg_bin:
        return None
    if "ffmpeg" in (name := Path(ffmpeg_bin).name).lower():
        cand = Path(ffmpeg_bin).with_name(name.replace("ffmpeg", "ffprobe").replace("FFMPEG", "FFPROBE"))
        if cand.is_file() or shutil.which(str(cand)):
            return str(cand)
    return shutil.which("ffprobe")


def cache_key_for_media(
    media_path: str | Path, *, stream_idx: int = 0, channel_policy: str = "mono", sample_rate: int = 0, bin_sizes: tuple[int, ...] = DEFAULT_BIN_SIZES
) -> str:
    p, st = Path(media_path), Path(media_path).stat()
    with p.open("rb") as fh:
        head = hashlib.sha256(fh.read(65536)).hexdigest()
    key = (st.st_size, st.st_mtime_ns, head, int(stream_idx), str(channel_policy), int(sample_rate), tuple(int(b) for b in bin_sizes))
    return hashlib.sha256(json.dumps(key, separators=(",", ":")).encode("utf-8")).hexdigest()[:32]


def _fnum(value: object, default: float = 0.0) -> float:
    try:
        return v if math.isfinite(v := float(value)) else default  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _lru(cache: OrderedDict, key: tuple[object, ...] | None, val=None, limit: int = 0):
    if key is None:
        return val
    if limit > 0:
        cache[key] = val
        while len(cache) > limit:
            cache.popitem(last=False)
        return val
    if key in cache:
        cache.move_to_end(key)
        return cache[key]
    return None


def media_file_key(media_path: str | Path, *extra: object) -> tuple[object, ...] | None:
    if not (p := Path(media_path)).is_file():
        return None
    st = p.stat()
    return (str(p), st.st_size, st.st_mtime_ns, *extra)


def _parse_probe(raw_json: bytes | str, stream_idx: int = 0, pkey: tuple[object, ...] | None = None) -> AudioStreamInfo:
    try:
        text = raw_json.decode("utf-8", errors="replace") if isinstance(raw_json, (bytes, bytearray, memoryview)) else raw_json
        data = json.loads(text) if text.strip() else None
    except (ValueError, json.JSONDecodeError):
        data = None
    if not data:
        return AudioStreamInfo(48000, 0.0, has_audio=True)
    streams = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    if not streams or stream_idx >= len(streams):
        return AudioStreamInfo(0, 0.0, has_audio=False)
    st, fmt = streams[stream_idx], data.get("format") or {}
    sr, fmt_start = int(_fnum(st.get("sample_rate"), 48000.0)) or 48000, _fnum(fmt.get("start_time"), 0.0)
    st_start = _fnum(st.get("start_time"), fmt_start)
    offset_s, st_dur, fmt_dur = st_start - fmt_start, _fnum(st.get("duration"), 0.0), _fnum(fmt.get("duration"), 0.0)
    is_mkv = any(k in str(fmt.get("format_name", "")).lower() for k in ("matroska", "webm"))
    base_dur = (fmt_dur - fmt_start) if (is_mkv and fmt_start > 0.0 and fmt_dur > fmt_start) else fmt_dur
    dur = st_dur if st_dur > 0.0 else max(0.0, base_dur - max(0.0, offset_s))
    info = AudioStreamInfo(sr, max(0.0, dur), st_start, offset_s, max(1, int(_fnum(st.get("channels"), 1.0))), True)
    return _lru(_PROBE_CACHE, pkey, info, 64) if info.sample_rate > 0 else info


_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_START_RE = re.compile(r"start:\s*([-+]?\d+(?:\.\d+)?)")
_AUDIO_LINE_RE = re.compile(r"Stream\s+#\d+:\d+[^\n]*?\bAudio:\s*(.+)")
_STREAM_START_RE = re.compile(r",\s*start\s+([-+]?\d+(?:\.\d+)?)")
_ASHOWINFO_PTS_RE = re.compile(r"\[Parsed_ashowinfo[^\n]*?\bpts_time:\s*([-+]?\d+(?:\.\d+)?)")
_HZ_RE = re.compile(r"(\d+)\s*Hz", re.IGNORECASE)
_CH_NUM_RE = re.compile(r"(\d+)\s+channels?", re.IGNORECASE)


def _ffmpeg_probe_args(media_path: str | Path, stream_idx: int = 0) -> list[str]:
    return [
        "-hide_banner",
        "-v",
        "info",
        "-i",
        str(media_path),
        "-map",
        f"0:a:{int(stream_idx)}",
        "-af",
        "ashowinfo",
        "-frames:a",
        "1",
        "-f",
        "null",
        "-",
    ]


def _parse_ffmpeg_audio_probe(raw_stderr: bytes | str, stream_idx: int = 0, pkey: tuple[object, ...] | None = None) -> AudioStreamInfo:
    text = raw_stderr.decode("utf-8", errors="replace") if isinstance(raw_stderr, (bytes, bytearray, memoryview)) else str(raw_stderr)
    if not text.strip():
        return AudioStreamInfo(48000, 0.0, has_audio=True)
    input_text = text.split("Output #0", 1)[0]
    if "Invalid data found" in input_text or "No such file or directory" in input_text:
        return AudioStreamInfo(0, 0.0, has_audio=False)
    streams = _AUDIO_LINE_RE.findall(input_text)
    if not streams or stream_idx >= len(streams):
        return (
            AudioStreamInfo(0, 0.0, has_audio=False)
            if ("Input #" in input_text or "Duration:" in input_text)
            else AudioStreamInfo(48000, 0.0, has_audio=True)
        )
    line = streams[stream_idx]
    sr = int(m.group(1)) if (m := _HZ_RE.search(line)) else 48000
    ch = max(1, int(mc.group(1))) if (mc := _CH_NUM_RE.search(line)) else (2 if re.search(r"\bstereo\b", line, re.IGNORECASE) else (6 if "5.1" in line else (8 if "7.1" in line else 1)))
    fmt_dur = (int(md.group(1)) * 3600 + int(md.group(2)) * 60 + float(md.group(3))) if (md := _DUR_RE.search(input_text)) else 0.0
    fmt_start = _fnum(ms.group(1), 0.0) if (ms := _START_RE.search(input_text)) else 0.0
    m_pts, m_st = _ASHOWINFO_PTS_RE.search(text), _STREAM_START_RE.search(line)
    if m_pts is not None:
        offset_s = _fnum(m_pts.group(1), 0.0)
        st_start = _fnum(m_st.group(1), fmt_start + offset_s) if m_st is not None else (fmt_start + offset_s)
    elif m_st is not None:
        st_start = _fnum(m_st.group(1), fmt_start)
        offset_s = st_start - fmt_start
    else:
        st_start, offset_s = fmt_start, 0.0
    is_mkv = "matroska" in input_text.lower() or "webm" in input_text.lower()
    base_dur = (fmt_dur - fmt_start) if (is_mkv and fmt_start > 0.0 and fmt_dur > fmt_start) else fmt_dur
    dur = max(0.0, base_dur - max(0.0, offset_s))
    info = AudioStreamInfo(sr or 48000, dur, st_start, offset_s, ch, True)
    return _lru(_PROBE_CACHE, pkey, info, 64) if info.sample_rate > 0 else info


def release_qprocess(proc: QProcess | None, *, kill: bool = False) -> None:
    if proc is None:
        return
    try:
        proc.blockSignals(True)
        if kill and proc.state() != QProcess.ProcessState.NotRunning:
            proc.kill()
            proc.waitForFinished(200)
        proc.deleteLater()
    except RuntimeError:
        pass


def start_qprocess(parent: QObject, program: str, args: list[str], on_done, *, capture_stderr: bool = False) -> QProcess:
    proc = QProcess(parent)
    if capture_stderr:
        proc.finished.connect(lambda _c, s, p=proc: on_done(p, bytes(p.readAllStandardError()) if s == QProcess.ExitStatus.NormalExit else b""))
    else:
        proc.finished.connect(lambda c, s, p=proc: on_done(p, bytes(p.readAllStandardOutput()) if (c == 0 and s == QProcess.ExitStatus.NormalExit) else b""))
    proc.errorOccurred.connect(lambda e, p=proc: on_done(p, b"") if e == QProcess.ProcessError.FailedToStart else None)
    proc.start(program, args)
    return proc


def probe_audio_async(parent: QObject, ffmpeg_bin: str, media_path: str | Path, stream_idx: int, on_info) -> tuple[AudioStreamInfo | None, QProcess | None]:
    if (pkey := media_file_key(media_path, int(stream_idx))) is None:
        return AudioStreamInfo(0, 0.0, has_audio=False), None
    if (hit := _lru(_PROBE_CACHE, pkey)) is not None:
        return hit, None
    if ffprobe_bin := ffprobe_for_ffmpeg(ffmpeg_bin):
        args = ["-hide_banner", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(media_path)]
        return None, start_qprocess(parent, ffprobe_bin, args, lambda p, raw, k=pkey, si=int(stream_idx): on_info(p, _parse_probe(raw, si, k if raw else None)))
    if ff_bin := _resolve_ffmpeg_bin(ffmpeg_bin):
        return None, start_qprocess(
            parent,
            ff_bin,
            _ffmpeg_probe_args(media_path, int(stream_idx)),
            lambda p, raw, k=pkey, si=int(stream_idx): on_info(p, _parse_ffmpeg_audio_probe(raw, si, k if raw else None)),
            capture_stderr=True,
        )
    return AudioStreamInfo(0, 0.0, has_audio=False), None


def probe_audio_stream(ffmpeg_bin: str, media_path: str | Path, *, stream_idx: int = 0, timeout_s: float = 5.0) -> AudioStreamInfo:
    """Probe audio stream metadata via ffprobe or ffmpeg ashowinfo fallback (shell=False) with safe defaults."""
    if (pkey := media_file_key(media_path, int(stream_idx))) is None:
        return AudioStreamInfo(0, 0.0, has_audio=False)
    if (hit := _lru(_PROBE_CACHE, pkey)) is not None:
        return hit
    if ffprobe_bin := ffprobe_for_ffmpeg(ffmpeg_bin):
        cmd = [ffprobe_bin, "-hide_banner", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(media_path)]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
            if res.returncode == 0 and res.stdout.strip():
                return _parse_probe(res.stdout, stream_idx, pkey)
        except (OSError, subprocess.SubprocessError):
            pass
    if ff_bin := _resolve_ffmpeg_bin(ffmpeg_bin):
        try:
            res = subprocess.run([ff_bin, *_ffmpeg_probe_args(media_path, stream_idx)], capture_output=True, text=True, timeout=timeout_s, check=False)
            if res.stderr.strip():
                return _parse_ffmpeg_audio_probe(res.stderr, stream_idx, pkey)
        except (OSError, subprocess.SubprocessError):
            pass
    return AudioStreamInfo(48000, 0.0, has_audio=True)


def _downsample_peaks(mins: np.ndarray, maxs: np.ndarray, factor: int) -> tuple[np.ndarray, np.ndarray]:
    if factor <= 1 or mins.size == 0:
        return mins, maxs
    if (nf := (mins.size // factor) * factor) == 0:
        return np.array([mins.min()], dtype=np.int16), np.array([maxs.max()], dtype=np.int16)
    o_min, o_max = mins[:nf].reshape(-1, factor).min(axis=1), maxs[:nf].reshape(-1, factor).max(axis=1)
    return (np.append(o_min, mins[nf:].min()), np.append(o_max, maxs[nf:].max())) if nf < mins.size else (o_min, o_max)


@dataclass(slots=True)
class AudioPeakPyramid:
    """Compact multi-resolution int16 min/max audio peak pyramid."""

    sample_rate: int
    bin_sizes: tuple[int, ...]
    levels: tuple[tuple[np.ndarray, np.ndarray], ...]
    total_samples: int
    start_time_offset_s: float = 0.0
    media_path: str = ""
    complete: bool = False

    duration_s = property(lambda self: max(0.0, self.start_time_offset_s + self.total_samples / self.sample_rate) if self.sample_rate > 0 else 0.0)
    max_abs = property(lambda self: next((float(max(1, abs(int(m.min())), abs(int(x.max())))) for m, x in reversed(self.levels) if m.size), 1.0))

    def select_level(self, window_s: float, width_px: int = 800) -> int:
        target = max(1.0, (max(1e-3, window_s) * self.sample_rate) / max(1, width_px))
        valid = [i for i, (b, (m, _)) in enumerate(zip(self.bin_sizes, self.levels)) if m.size and b <= target]
        return valid[-1] if valid else next((i for i, (m, _) in enumerate(self.levels) if m.size), 0)

    def slice_window(self, start_s: float, end_s: float, width_px: int = 800) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        e64, e32 = np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float32)
        if self.sample_rate <= 0 or end_s <= start_s:
            return e64, e32, e32
        idx = self.select_level(end_s - start_s, width_px)
        mins, maxs, bin_dt = *self.levels[idx], self.bin_sizes[idx] / self.sample_rate
        i0, i1 = max(0, math.floor((start_s - self.start_time_offset_s) / bin_dt)), min(int(mins.size), math.ceil((end_s - self.start_time_offset_s) / bin_dt))
        if i1 <= i0:
            return e64, e32, e32
        return (np.arange(i0, i1, dtype=np.float64) + 0.5) * bin_dt + self.start_time_offset_s, mins[i0:i1].astype(np.float32, copy=False), maxs[i0:i1].astype(np.float32, copy=False)

    def normalized_overview(self, max_bins: int = 4096) -> tuple[np.ndarray, np.ndarray, float]:
        if (idx := next((i for i in range(len(self.levels) - 1, -1, -1) if self.levels[i][0].size), -1)) < 0 or self.sample_rate <= 0:
            return (e := np.empty(0, dtype=np.float32)), e, 0.0
        mins, maxs = self.levels[idx]
        if self.start_time_offset_s > 0.0 and (pad := round(self.start_time_offset_s * self.sample_rate / self.bin_sizes[idx])) > 0:
            z = np.zeros(pad, dtype=np.int16)
            mins, maxs = np.concatenate((z, mins)), np.concatenate((z, maxs))
        if max_bins > 0 and mins.size > max_bins:
            mins, maxs = _downsample_peaks(mins, maxs, math.ceil(mins.size / max_bins))
        inv = np.float32(1.0 / 32768.0)
        return mins.astype(np.float32) * inv, maxs.astype(np.float32) * inv, self.duration_s

    def save_cache(self, path: Path) -> None:
        meta = json.dumps({"sr": self.sample_rate, "bins": list(self.bin_sizes), "n": self.total_samples, "off": self.start_time_offset_s, "cnt": [int(m.size) for m, _ in self.levels]}, separators=(",", ":")).encode("utf-8")
        raw = b"".join(np.ascontiguousarray(a, dtype="<i2").tobytes() for pair in self.levels for a in pair)
        codec, comp = (_ZSTD, _zstd.compress(raw)) if _zstd is not None else (_ZLIB, zlib.compress(raw, level=1))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
        try:
            tmp.write_bytes(_CACHE_MAGIC + struct.pack("<BBH", _CACHE_VER, codec, len(meta)) + meta + comp)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    @classmethod
    def load_cache(cls, path: Path, media_path: str = "", *, expected_sr: int | None = None, expected_bin_sizes: tuple[int, ...] | None = None) -> AudioPeakPyramid | None:
        if not path.is_file():
            return None
        ze = getattr(_zstd, "ZstdError", None) if _zstd is not None else None
        errs = (OSError, ValueError, TypeError, OverflowError, KeyError, struct.error, zlib.error) + ((ze,) if ze is not None else ())
        try:
            if len(blob := path.read_bytes()) < 8 or blob[:4] != _CACHE_MAGIC:
                return None
            ver, codec, mlen = struct.unpack("<BBH", blob[4:8])
            if ver != _CACHE_VER or len(blob) < 8 + mlen or not isinstance(meta := json.loads(blob[8 : 8 + mlen].decode("utf-8")), dict):
                return None
            sr, n, bins_r, cnt_r, off = meta["sr"], meta["n"], meta["bins"], meta["cnt"], float(meta.get("off", 0.0))
            if (not (isinstance(bins_r, list) and isinstance(cnt_r, list) and bins_r and len(cnt_r) == len(bins_r))
                or any(type(v) is not int for v in (sr, n, *bins_r, *cnt_r))
                or sr <= 0 or n < 0 or not math.isfinite(off) or any(b <= 0 for b in bins_r)
                or any(bins_r[i] >= bins_r[i + 1] for i in range(len(bins_r) - 1))
                or (expected_sr is not None and sr != expected_sr)
                or (expected_bin_sizes is not None and tuple(bins_r) != tuple(sorted({max(1, int(b)) for b in expected_bin_sizes})))):
                return None
            exp_c = math.ceil(n / bins_r[0]) if n > 0 else 0
            for i, c in enumerate(cnt_r):
                if i > 0:
                    exp_c = math.ceil(exp_c / max(1, bins_r[i] // bins_r[i - 1])) if exp_c > 0 else 0
                if c != exp_c:
                    return None
            raw = _zstd.decompress(blob[8 + mlen :]) if (codec == _ZSTD and _zstd is not None) else (zlib.decompress(blob[8 + mlen :]) if codec == _ZLIB else None)
            if raw is None or len(raw) != sum(cnt_r) * 4:
                return None
            levels, pos = [], 0
            for c in cnt_r:
                levels.append((np.frombuffer(raw, "<i2", c, pos).copy(), np.frombuffer(raw, "<i2", c, pos + c * 2).copy()))
                pos += c * 4
            return cls(sr, tuple(bins_r), tuple(levels), n, off, media_path, True)
        except errs:
            return None


class _PyramidBuilder:
    def __init__(self, sample_rate: int, bin_sizes: tuple[int, ...], expected_samples: int = 0, start_time_offset_s: float = 0.0, media_path: str = "") -> None:
        self.sample_rate, self.bin_sizes = int(sample_rate), tuple(sorted({max(1, int(b)) for b in bin_sizes}))
        self.start_time_offset_s, self.media_path, self.total_samples = float(start_time_offset_s), media_path, 0
        self._odd, self._tail, self._len0 = b"", np.empty(0, dtype=np.int16), 0
        cap0 = max(256, (min(max(0, expected_samples), _MAX_PREALLOC_SAMPLES) // self.bin_sizes[0]) + 8) if expected_samples > 0 else 4096
        self._min0, self._max0 = np.empty(cap0, dtype=np.int16), np.empty(cap0, dtype=np.int16)

    def _append0(self, new_min: np.ndarray, new_max: np.ndarray) -> None:
        if not (n := int(new_min.size)):
            return
        cur, need = self._len0, self._len0 + n
        if need > self._min0.size:
            cap = max(need, self._min0.size * 2)
            m0, x0 = np.empty(cap, dtype=np.int16), np.empty(cap, dtype=np.int16)
            m0[:cur], x0[:cur] = self._min0[:cur], self._max0[:cur]
            self._min0, self._max0 = m0, x0
        self._min0[cur:need], self._max0[cur:need], self._len0 = new_min, new_max, need

    def feed(self, raw_bytes: bytes | memoryview) -> None:
        buf_bytes = (self._odd + bytes(raw_bytes)) if self._odd else raw_bytes
        self._odd = bytes(buf_bytes[-1:]) if (len(buf_bytes) & 1) else b""
        if not len(buf_bytes := buf_bytes[:-1] if self._odd else buf_bytes):
            return
        samples = np.frombuffer(buf_bytes, dtype="<i2")
        self.total_samples += int(samples.size)
        b0, buf = self.bin_sizes[0], np.concatenate((self._tail, samples)) if self._tail.size else samples
        if (m := int(buf.size // b0)) > 0:
            blk = buf[: m * b0].reshape(m, b0)
            self._append0(blk.min(axis=1), blk.max(axis=1))
        self._tail = buf[m * b0 :].copy() if buf.size > m * b0 else np.empty(0, dtype=np.int16)

    def snapshot(self, *, complete: bool = False) -> AudioPeakPyramid:
        if complete and self._tail.size:
            self._append0(np.array([self._tail.min()], dtype=np.int16), np.array([self._tail.max()], dtype=np.int16))
            self._tail = np.empty(0, dtype=np.int16)
        m0, x0 = (self._min0[: self._len0].copy(), self._max0[: self._len0].copy()) if complete else (self._min0[: self._len0], self._max0[: self._len0])
        levels, prev_b, pm, px = [(m0, x0)], self.bin_sizes[0], m0, x0
        for b in self.bin_sizes[1:]:
            pm, px = _downsample_peaks(pm, px, max(1, b // prev_b))
            levels.append((pm, px))
            prev_b = b
        return AudioPeakPyramid(self.sample_rate, self.bin_sizes, tuple(levels), self.total_samples, self.start_time_offset_s, self.media_path, complete)


def _audio_buffer_to_mono_int16(buf) -> tuple[int, int, bytes]:
    from PySide6.QtMultimedia import QAudioFormat

    fmt = buf.format()
    sr, ch, sf = int(fmt.sampleRate()), max(1, int(fmt.channelCount())), fmt.sampleFormat()
    raw = bytes(buf.data())
    if not raw or sr <= 0:
        return sr, ch, b""
    if sf == QAudioFormat.SampleFormat.Int16:
        arr = np.frombuffer(raw[: len(raw) & ~1], dtype="<i2")
    elif sf == QAudioFormat.SampleFormat.Float:
        arr = np.rint(np.clip(np.frombuffer(raw[: len(raw) & ~3], dtype="<f4"), -1.0, 1.0) * 32767.0).astype("<i2")
    elif sf == QAudioFormat.SampleFormat.Int32:
        arr = (np.frombuffer(raw[: len(raw) & ~3], dtype="<i4") >> 16).astype("<i2")
    elif sf == QAudioFormat.SampleFormat.UInt8:
        arr = ((np.frombuffer(raw, dtype=np.uint8).astype(np.int16) - 128) << 8).astype("<i2")
    else:
        return sr, ch, b""
    if ch > 1 and arr.size >= ch:
        arr = arr[: (arr.size // ch) * ch].reshape(-1, ch).mean(axis=1).astype("<i2")
    return sr, ch, arr.tobytes()


def _iter_mp4_boxes(fh, end_pos: int):
    while fh.tell() + 8 <= end_pos:
        pos, hdr = fh.tell(), fh.read(8)
        if len(hdr) < 8:
            break
        size, btype = struct.unpack(">I4s", hdr)
        hdr_len = 8
        if size == 1:
            size, hdr_len = struct.unpack(">Q", fh.read(8))[0], 16
        elif size == 0:
            size = end_pos - pos
        if size < hdr_len or pos + size > end_pos:
            break
        yield btype, pos + hdr_len, pos + size
        fh.seek(pos + size)


def _probe_mp4_audio_timing(path: Path, stream_idx: int = 0) -> tuple[float, float]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        moov = next(((s, e) for bt, s, e in _iter_mp4_boxes(fh, size) if bt == b"moov"), None)
        if moov is None:
            return 0.0, 0.0
        fh.seek(moov[0])
        mvhd_ts, tracks = 1000, []
        for bt, ds, de in _iter_mp4_boxes(fh, moov[1]):
            if bt == b"mvhd":
                fh.seek(ds)
                ver = fh.read(1)[0]
                fh.seek(ds + (20 if ver == 1 else 12))
                mvhd_ts = struct.unpack(">I", fh.read(4))[0] or 1000
            elif bt == b"trak":
                hdlr, delay_s = b"", 0.0
                fh.seek(ds)
                for tb, ts, te in _iter_mp4_boxes(fh, de):
                    if tb == b"mdia":
                        fh.seek(ts)
                        for mb, ms, _ in _iter_mp4_boxes(fh, te):
                            if mb == b"hdlr":
                                fh.seek(ms + 8)
                                hdlr = fh.read(4)
                    elif tb == b"edts":
                        fh.seek(ts)
                        for eb, es, _ in _iter_mp4_boxes(fh, te):
                            if eb == b"elst":
                                fh.seek(es)
                                ver = fh.read(1)[0]
                                fh.read(3)
                                for _ in range(struct.unpack(">I", fh.read(4))[0]):
                                    seg_dur, media_time = struct.unpack(">Qq" if ver == 1 else ">Ii", fh.read(16 if ver == 1 else 8))
                                    fh.read(4)
                                    if media_time == -1:
                                        delay_s += seg_dur / mvhd_ts
                                    else:
                                        break
                if hdlr in (b"soun", b"vide"):
                    tracks.append((hdlr, delay_s))
    audio = [d for t, d in tracks if t == b"soun"]
    if not tracks or stream_idx >= len(audio):
        return 0.0, 0.0
    abs_s = audio[stream_idx]
    return abs_s, max(0.0, abs_s - min(d for _, d in tracks))


def _read_ebml_vint(buf: bytes, pos: int, *, mask: bool = True) -> tuple[int, int, bool]:
    if pos >= len(buf):
        return 0, len(buf), False
    b0, length = buf[pos], 1
    while length <= 8 and not (b0 & (0x80 >> (length - 1))):
        length += 1
    if length > 8 or pos + length > len(buf):
        return 0, len(buf), False
    val = (b0 & ((0x80 >> (length - 1)) - 1)) if mask else b0
    for i in range(1, length):
        val = (val << 8) | buf[pos + i]
    return val, pos + length, mask and val == (1 << (7 * length)) - 1


def _probe_mkv_audio_timing(path: Path, stream_idx: int = 0) -> tuple[float, float]:
    with path.open("rb") as fh:
        data = fh.read(2_000_000)
    if not data.startswith(b"\x1a\x45\xdf\xa3"):
        return 0.0, 0.0
    ts_scale, tracks, audio_order, first_pts, n = 1_000_000, {}, [], {}, len(data)

    def _record_block(bp: int, bend: int, ctc: int) -> None:
        tnum, off, _ = _read_ebml_vint(data, bp, mask=True)
        if off + 2 <= bend and tnum not in first_pts:
            first_pts[tnum] = (ctc + struct.unpack(">h", data[off : off + 2])[0]) * (ts_scale / 1e9)

    def _scan(start: int, end: int) -> None:
        nonlocal ts_scale
        p = start
        while p < end - 2:
            eid, p, _ = _read_ebml_vint(data, p, mask=False)
            elen, p, unknown = _read_ebml_vint(data, p, mask=True)
            eend = end if unknown else min(end, p + elen)
            if eid in (0x18538067, 0x1549A966, 0x1654AE6B):
                _scan(p, eend)
            elif eid == 0x2AD7B1:
                ts_scale = int.from_bytes(data[p:eend], "big") or 1_000_000
            elif eid == 0xAE:
                tnum = ttype = 0
                tp = p
                while tp < eend - 2:
                    tid, tp, _ = _read_ebml_vint(data, tp, mask=False)
                    tlen, tp, _ = _read_ebml_vint(data, tp, mask=True)
                    if tid == 0xD7:
                        tnum = int.from_bytes(data[tp : tp + tlen], "big")
                    elif tid == 0x83:
                        ttype = int.from_bytes(data[tp : tp + tlen], "big")
                    tp += tlen
                if tnum and ttype:
                    tracks[tnum] = ttype
                    if ttype == 2:
                        audio_order.append(tnum)
            elif eid == 0x1F43B675:
                cp, ctc = p, 0
                while cp < eend - 2:
                    cid, cp, _ = _read_ebml_vint(data, cp, mask=False)
                    clen, cp, c_unk = _read_ebml_vint(data, cp, mask=True)
                    cend = eend if c_unk else min(eend, cp + clen)
                    if cid == 0xE7:
                        ctc = int.from_bytes(data[cp:cend], "big")
                    elif cid in (0xA3, 0xA1):
                        _record_block(cp, cend, ctc)
                    elif cid == 0xA0:
                        gp = cp
                        while gp < cend - 2:
                            gid, gp, _ = _read_ebml_vint(data, gp, mask=False)
                            glen, gp, _ = _read_ebml_vint(data, gp, mask=True)
                            if gid == 0xA1:
                                _record_block(gp, min(cend, gp + glen), ctc)
                            gp += glen
                    cp = cend
                if tracks and len(first_pts) >= len(tracks):
                    return
            p = eend

    _scan(0, n)
    if not first_pts or stream_idx >= len(audio_order) or audio_order[stream_idx] not in first_pts:
        return 0.0, 0.0
    abs_s = first_pts[audio_order[stream_idx]]
    return abs_s, max(0.0, abs_s - min(first_pts.values()))


def _probe_container_audio_timing(media_path: str | Path, stream_idx: int = 0) -> tuple[float, float]:
    """Read (absolute_start_s, relative_offset_s) directly from MP4/MOV or Matroska/WebM container headers."""
    p = Path(media_path)
    with contextlib.suppress(OSError, struct.error, ValueError, IndexError):
        with p.open("rb") as fh:
            head = fh.read(12)
        if head.startswith(b"\x1a\x45\xdf\xa3"):
            return _probe_mkv_audio_timing(p, stream_idx)
        if len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"):
            return _probe_mp4_audio_timing(p, stream_idx)
    return 0.0, 0.0


class _QtAudioPeakDecoder(QObject):
    """Zero-ffmpeg fallback decoder using PySide6.QtMultimedia.QAudioDecoder."""

    chunk_ready, finished, failed = Signal(int, int, bytes), Signal(), Signal(str)

    def __init__(self, media_path: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        from PySide6.QtCore import QUrl
        from PySide6.QtMultimedia import QAudioDecoder, QAudioFormat

        self._stopped, self._decoder, self.first_start_s = False, QAudioDecoder(self), None
        fmt = QAudioFormat()
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        fmt.setChannelCount(1)
        self._decoder.setAudioFormat(fmt)
        self._decoder.bufferReady.connect(self._drain)
        self._decoder.finished.connect(self._on_finished)
        self._decoder.error.connect(self._on_error)
        self._decoder.setSource(QUrl.fromLocalFile(str(media_path)))

    def start(self) -> None:
        if not self._stopped:
            self._decoder.start()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        from PySide6.QtCore import QUrl

        for sig, slot in ((self._decoder.bufferReady, self._drain), (self._decoder.finished, self._on_finished), (self._decoder.error, self._on_error)):
            with contextlib.suppress(RuntimeError, TypeError):
                sig.disconnect(slot)
        with contextlib.suppress(RuntimeError):
            self._decoder.blockSignals(True)
            self._decoder.stop()
            self._decoder.setSource(QUrl())

    def _drain(self) -> None:
        while not self._stopped and self._decoder.bufferAvailable():
            if (buf := self._decoder.read()).isValid():
                if self.first_start_s is None and (st_us := buf.startTime()) >= 0:
                    self.first_start_s = st_us / 1_000_000.0
                sr, ch, pcm = _audio_buffer_to_mono_int16(buf)
                if sr > 0 and pcm:
                    self.chunk_ready.emit(sr, ch, pcm)

    def _on_finished(self) -> None:
        self._drain()
        if not self._stopped:
            self.finished.emit()

    def _on_error(self, _err) -> None:
        if not self._stopped:
            self.failed.emit(self._decoder.errorString() or "QAudioDecoder error")


class AudioPeakLoader(QObject):
    """Progressive async peak pyramid builder (QProcess ffmpeg with QAudioDecoder fallback)."""

    peaks_updated, finished, failed, metadata_ready = Signal(object), Signal(object), Signal(str), Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._generation, self._process, self._qt_decoder, self._qt_ctx, self._builder, self._cache_path = 0, None, None, None, None, None
        self._last_emit_ts, self._emitted_first, self.pyramid, self.media_path = 0.0, False, None, ""

    @staticmethod
    def _release_qt(dec: _QtAudioPeakDecoder | None) -> None:
        if dec is not None:
            dec.blockSignals(True)
            dec.stop()
            dec.deleteLater()

    def cancel(self) -> None:
        self._generation += 1
        proc, dec, self._process, self._qt_decoder, self._qt_ctx, self._builder = self._process, self._qt_decoder, None, None, None, None
        release_qprocess(proc, kill=True)
        self._release_qt(dec)

    def _emit_progress_if_due(self) -> None:
        if self._builder is not None and self._builder._len0 > 0 and (not self._emitted_first or (time.monotonic() - self._last_emit_ts) >= 0.25):
            self._emitted_first, self._last_emit_ts = True, time.monotonic()
            self.pyramid = self._builder.snapshot(complete=False)
            self.peaks_updated.emit(self.pyramid)

    def _finalize_builder(self, builder: _PyramidBuilder | None, err_msg: str) -> None:
        if builder is None or builder.total_samples == 0:
            return self.failed.emit(err_msg)
        self.pyramid = builder.snapshot(complete=True)
        if self._cache_path is not None:
            with contextlib.suppress(OSError):
                self.pyramid.save_cache(self._cache_path)
        self.peaks_updated.emit(self.pyramid)
        self.finished.emit(self.pyramid)

    def _start_qt_decoder(self, media_str: str, cache_dir: str | Path | None, stream_idx: int, bin_sizes: tuple[int, ...], info: AudioStreamInfo | None = None) -> AudioStreamInfo:
        if int(stream_idx) != 0:
            self.failed.emit("Selecting non-default audio stream requires FFmpeg")
            return AudioStreamInfo(0, 0.0, has_audio=False)
        self._qt_ctx = (media_str, cache_dir, int(stream_idx), bin_sizes, info, 1, info.start_time_s if info is not None else 0.0)
        if info is not None and info.sample_rate > 0:
            self._builder = _PyramidBuilder(info.sample_rate, bin_sizes, int(info.duration_s * info.sample_rate) if info.duration_s > 0 else 0, info.start_time_offset_s, media_str)
        dec = self._qt_decoder = _QtAudioPeakDecoder(media_str, self)
        dec.chunk_ready.connect(self._on_qt_chunk)
        dec.finished.connect(self._on_qt_finished)
        dec.failed.connect(self._on_qt_failed)
        dec.start()
        return info if info is not None else AudioStreamInfo(0, 0.0, has_audio=True)

    def _on_qt_chunk(self, sr: int, ch: int, pcm: bytes) -> None:
        if (dec := self._qt_decoder) is None or ((sender := self.sender()) is not None and sender is not dec) or self._qt_ctx is None:
            return
        media_str, cache_dir, stream_idx, bin_sizes, info, _prev_ch, abs_start_s = self._qt_ctx
        if self._builder is None:
            if info is not None:
                abs_start_s, offset_s = info.start_time_s, info.start_time_offset_s
            else:
                abs_start_s, offset_s = _probe_container_audio_timing(media_str, stream_idx)
                if offset_s == 0.0 and dec.first_start_s and dec.first_start_s > 0.0:
                    abs_start_s = offset_s = dec.first_start_s
            sinfo = AudioStreamInfo(sr, info.duration_s if info else 0.0, abs_start_s, offset_s, ch, True)
            self.metadata_ready.emit(sinfo)
            key = cache_key_for_media(media_str, stream_idx=stream_idx, channel_policy="mono", sample_rate=sr, bin_sizes=bin_sizes)
            self._cache_path = resolve_cache_dir(cache_dir) / f"peaks_{key}.bapk"
            self._builder = _PyramidBuilder(sr, bin_sizes, 0, sinfo.start_time_offset_s, media_str)
        self._qt_ctx = (media_str, cache_dir, stream_idx, bin_sizes, info, ch, abs_start_s)
        self._builder.feed(pcm)
        self._emit_progress_if_due()

    def _on_qt_finished(self) -> None:
        if (dec := self._qt_decoder) is None or ((sender := self.sender()) is not None and sender is not dec):
            return
        ctx, builder = self._qt_ctx, self._builder
        self._qt_decoder, self._qt_ctx, self._builder = None, None, None
        self._release_qt(dec)
        if builder is not None and builder.total_samples > 0 and ctx is not None:
            media_str, _cache_dir, stream_idx, _bin_sizes, _info, ch, abs_start_s = ctx
            if (pkey := media_file_key(media_str, stream_idx)) is not None:
                _lru(_PROBE_CACHE, pkey, AudioStreamInfo(builder.sample_rate, builder.total_samples / builder.sample_rate, abs_start_s, builder.start_time_offset_s, ch, True), 64)
        self._finalize_builder(builder, f"No audio decoded from {self.media_path}")

    def _on_qt_failed(self, msg: str) -> None:
        if (dec := self._qt_decoder) is None or ((sender := self.sender()) is not None and sender is not dec):
            return
        self._qt_decoder, self._qt_ctx, self._builder = None, None, None
        self._release_qt(dec)
        self.failed.emit(msg)

    def _start_with_info(self, sinfo: AudioStreamInfo, media_str: str, ffmpeg_bin: str, cache_dir: str | Path | None, stream_idx: int, bin_sizes: tuple[int, ...]) -> AudioStreamInfo:
        if not sinfo.has_audio or sinfo.sample_rate <= 0:
            self.failed.emit(f"No audio stream found in {media_str}")
            return sinfo
        self.metadata_ready.emit(sinfo)
        key = cache_key_for_media(media_str, stream_idx=stream_idx, channel_policy="mono", sample_rate=sinfo.sample_rate, bin_sizes=bin_sizes)
        self._cache_path = resolve_cache_dir(cache_dir) / f"peaks_{key}.bapk"
        if (cached := AudioPeakPyramid.load_cache(self._cache_path, media_path=media_str, expected_sr=sinfo.sample_rate, expected_bin_sizes=bin_sizes)) is not None:
            self.pyramid = cached
            self.peaks_updated.emit(cached)
            self.finished.emit(cached)
            return sinfo
        if (ff_resolved := _resolve_ffmpeg_bin(ffmpeg_bin)) is None:
            return self._start_qt_decoder(media_str, cache_dir, int(stream_idx), bin_sizes, info=sinfo)
        self._builder = _PyramidBuilder(sinfo.sample_rate, bin_sizes, int(sinfo.duration_s * sinfo.sample_rate) if sinfo.duration_s > 0 else 0, sinfo.start_time_offset_s, media_str)
        proc = self._process = QProcess(self)
        proc.readyReadStandardOutput.connect(self._on_stdout)
        proc.finished.connect(self._on_finished)
        proc.errorOccurred.connect(self._on_error)
        proc.start(ff_resolved, ["-hide_banner", "-v", "error", "-i", media_str, "-map", f"0:a:{int(stream_idx)}", "-vn", "-ac", "1", "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"])
        return sinfo

    def start(self, media_path: str | Path, ffmpeg_bin: str = "ffmpeg", *, cache_dir: str | Path | None = None, stream_idx: int = 0, bin_sizes: tuple[int, ...] = DEFAULT_BIN_SIZES, info: AudioStreamInfo | None = None) -> AudioStreamInfo:
        self.cancel()
        media_str = str(media_path)
        ff = "" if ffmpeg_bin == "" else (ffmpeg_bin or "ffmpeg")
        self.media_path, self.pyramid, self._emitted_first, self._last_emit_ts = media_str, None, False, 0.0
        if not Path(media_str).is_file():
            self.failed.emit(f"File not found: {media_str}")
            return AudioStreamInfo(0, 0.0, has_audio=False)
        if info is not None:
            return self._start_with_info(info, media_str, ff, cache_dir, int(stream_idx), bin_sizes)
        if _resolve_ffmpeg_bin(ff) is None:
            if int(stream_idx) != 0:
                return self._start_qt_decoder(media_str, cache_dir, int(stream_idx), bin_sizes)
            if (pkey := media_file_key(media_str, int(stream_idx))) is not None and (hit := _lru(_PROBE_CACHE, pkey)) is not None:
                return self._start_with_info(hit, media_str, "", cache_dir, int(stream_idx), bin_sizes)
            return self._start_qt_decoder(media_str, cache_dir, int(stream_idx), bin_sizes)
        sinfo, proc = probe_audio_async(self, ff, media_str, stream_idx, lambda p, si: self._on_probe_info(p, si, media_str, ff, cache_dir, int(stream_idx), bin_sizes))
        if sinfo is not None:
            return self._start_with_info(sinfo, media_str, ff, cache_dir, int(stream_idx), bin_sizes)
        self._process = proc
        return AudioStreamInfo(0, 0.0, has_audio=True)

    def _on_probe_info(self, proc: QProcess, sinfo: AudioStreamInfo, *args) -> None:
        if proc is self._process:
            self._process = None
            release_qprocess(proc)
            self._start_with_info(sinfo, *args)

    def _on_stdout(self, gen: int | None = None, proc: QProcess | None = None) -> None:
        if (gen is not None and gen != self._generation) or self._process is None or self._builder is None:
            return
        if (cur := proc if proc is not None else self.sender()) is not None and cur is not self._process:
            return
        if (qba := self._process.readAllStandardOutput()).size() > 0:
            self._builder.feed(memoryview(qba))
            self._emit_progress_if_due()

    def _on_finished(self, exit_code: int, exit_status: QProcess.ExitStatus) -> None:
        if (proc := self._process) is None or ((sender := self.sender()) is not None and sender is not proc):
            return
        if self._builder is not None and (qba := proc.readAllStandardOutput()).size() > 0:
            self._builder.feed(memoryview(qba))
        stderr = bytes(proc.readAllStandardError()).decode("utf-8", errors="replace").strip()
        self._process, builder, self._builder = None, self._builder, None
        release_qprocess(proc)
        if exit_code != 0 or exit_status != QProcess.ExitStatus.NormalExit:
            return self.failed.emit(stderr or f"ffmpeg exited with code {exit_code}")
        self._finalize_builder(builder, stderr or f"ffmpeg exited with code {exit_code}")

    def _on_error(self, err: QProcess.ProcessError) -> None:
        if (proc := self._process) is not None and ((sender := self.sender()) is None or sender is proc) and err == QProcess.ProcessError.FailedToStart:
            self._process, self._builder, msg = None, None, proc.errorString()
            release_qprocess(proc)
            self.failed.emit(f"Failed to start ffmpeg: {msg}")


def clear_window_cache(media_path: str | Path | None = None) -> None:
    if media_path is None:
        _WINDOW_CACHE.clear()
    else:
        for k in [key for key in _WINDOW_CACHE if key[0] == str(media_path)]:
            _WINDOW_CACHE.pop(k, None)


def prepare_audio_window(media_path: str | Path, start_s: float, duration_s: float, sample_rate: int, stream_idx: int = 0, offset_s: float = 0.0):
    req_start, req_dur = max(0.0, float(start_s)), float(duration_s)
    key = media_file_key(media_path, int(stream_idx), round(req_start, 3), round(req_dur, 3), int(sample_rate), round(offset_s, 4))
    if (hit := _lru(_WINDOW_CACHE, key)) is not None:
        return key, hit[1], None, 0.0
    lead_s = min(req_dur, max(0.0, offset_s - req_start))
    seek_s, read_dur = req_start + lead_s, req_dur - lead_s
    if read_dur <= 0.0:
        return key, _lru(_WINDOW_CACHE, key, (int(sample_rate), np.zeros(round(lead_s * sample_rate), dtype=np.int16)), _MAX_WINDOW_CACHE)[1], None, 0.0
    args = ["-hide_banner", "-v", "error", "-ss", f"{seek_s:.6f}", "-i", str(media_path), "-t", f"{read_dur:.6f}", "-map", f"0:a:{int(stream_idx)}", "-vn", "-ac", "1", "-ar", str(int(sample_rate)), "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"]
    return key, None, args, lead_s


def decode_and_cache_window(key: tuple[object, ...] | None, raw: bytes | memoryview, sample_rate: int, lead_s: float = 0.0) -> np.ndarray:
    samples = np.frombuffer(t, dtype="<i2").copy() if (t := raw[: len(raw) & ~1]) else np.empty(0, dtype=np.int16)
    if lead_s > 0.0:
        samples = np.concatenate((np.zeros(round(lead_s * sample_rate), dtype=np.int16), samples))
    return _lru(_WINDOW_CACHE, key, (int(sample_rate), samples), _MAX_WINDOW_CACHE)[1]


def read_audio_window(ffmpeg_bin: str, media_path: str | Path, start_s: float, duration_s: float, *, sample_rate: int | None = None, stream_idx: int = 0, start_time_offset_s: float = 0.0, timeout_s: float = 10.0) -> tuple[int, np.ndarray]:
    """Decode only [start_s, start_s + duration_s] as mono int16 PCM via ffmpeg (shell=False)."""
    if duration_s <= 0.0 or not (p := Path(media_path)).is_file():
        return int(sample_rate or 0), np.empty(0, dtype=np.int16)
    if sample_rate is None or sample_rate <= 0:
        info = probe_audio_stream(ffmpeg_bin, p, stream_idx=stream_idx, timeout_s=min(timeout_s, 5.0))
        if not info.has_audio or info.sample_rate <= 0:
            return 0, np.empty(0, dtype=np.int16)
        sample_rate, start_time_offset_s = info.sample_rate, (info.start_time_offset_s if start_time_offset_s == 0.0 else start_time_offset_s)
    key, cached, args, lead_s = prepare_audio_window(p, start_s, duration_s, sample_rate, stream_idx, start_time_offset_s)
    if cached is not None or args is None:
        return int(sample_rate), (cached if cached is not None else np.empty(0, dtype=np.int16))
    try:
        res = subprocess.run([ffmpeg_bin or "ffmpeg", *args], capture_output=True, timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError):
        return int(sample_rate), np.empty(0, dtype=np.int16)
    return int(sample_rate), decode_and_cache_window(key, res.stdout if res.returncode == 0 else b"", sample_rate, lead_s)


def compute_spectrogram_numpy(samples: np.ndarray, sample_rate: float, *, window: str = "hann", nfft: int = 256, noverlap: int | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Pure-NumPy vectorized one-sided PSD STFT (Nyquist ceiling = sample_rate / 2; zero scipy)."""
    fs, nfft, x = float(sample_rate), max(2, int(nfft)), np.asarray(samples, dtype=np.float64)
    if fs <= 0.0 or x.size < nfft:
        return (e := np.empty(0, dtype=np.float64)), e, np.empty((0, 0), dtype=np.float64)
    step, wname, k = nfft - (nfft // 2 if noverlap is None else max(0, min(int(noverlap), nfft - 1))), (window or "hann").strip().lower(), 2.0 * np.pi * np.arange(nfft, dtype=np.float64) / nfft
    win = np.ones(nfft, dtype=np.float64) if wname == "boxcar" else (0.54 - 0.46 * np.cos(k) if wname == "hamming" else (0.42 - 0.5 * np.cos(k) + 0.08 * np.cos(2.0 * k) if wname == "blackman" else (0.35875 - 0.48829 * np.cos(k) + 0.14128 * np.cos(2.0 * k) - 0.01168 * np.cos(3.0 * k) if wname == "blackmanharris" else (np.bartlett(nfft + 1)[:-1] if wname == "bartlett" else 0.5 - 0.5 * np.cos(k)))))
    frames = np.lib.stride_tricks.sliding_window_view(x, nfft)[::step]
    spec = np.fft.rfft(frames * win, n=nfft, axis=-1)
    sxx = (spec.real * spec.real + spec.imag * spec.imag) / (fs * float(np.dot(win, win)))
    sxx[:, 1 : (-1 if nfft % 2 == 0 else None)] *= 2.0
    return np.fft.rfftfreq(nfft, d=1.0 / fs), (np.arange(frames.shape[0], dtype=np.float64) * step + nfft / 2.0) / fs, sxx.T
