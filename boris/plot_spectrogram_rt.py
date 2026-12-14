"""Real-time audio spectrogram widget backed by windowed ffmpeg PCM slices and pure-NumPy STFT."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, QProcess, Qt, Signal
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget

from . import audio_stream
from . import config as cfg


class Plot_spectrogram_RT(QWidget):
    sendEvent, spectrogram_updated = Signal(QEvent), Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Spectrogram")
        pg.setConfigOptions(useOpenGL=False)
        self.hidden, self.interval, self.time_mem, self.cursor_color, self.config_param = False, 10, -1, cfg.REALTIME_PLOT_CURSOR_COLOR, {}
        self.plot, self.img = pg.PlotWidget(), pg.ImageItem()
        self.plot.setLabel("bottom", "Time", units="s")
        self.plot.setLabel("left", "Frequency", units="Hz")
        self.plot.showGrid(x=True, y=True, alpha=0.2)
        self.plot.setMouseEnabled(x=False, y=False)
        self.playhead = pg.InfiniteLine(pos=0, angle=90, movable=False, pen=pg.mkPen(self._qcolor(self.cursor_color)))
        for item in (self.img, self.playhead):
            self.plot.addItem(item)
        self.set_colormap(cfg.SPECTROGRAM_DEFAULT_COLOR_MAP)
        layout, bar1, bar2, nf = QVBoxLayout(self), QHBoxLayout(), QHBoxLayout(), Qt.FocusPolicy.NoFocus
        layout.addWidget(self.plot)
        for w in (QLabel("Time interval"), QPushButton("+", self, clicked=lambda: self.time_interval_changed(1), focusPolicy=nf), QPushButton("-", self, clicked=lambda: self.time_interval_changed(-1), focusPolicy=nf)):
            bar1.addWidget(w)
        bar1.addStretch()
        bar2.addWidget(QLabel("Frequency interval"))
        self.sb_freq_min = QSpinBox(valueChanged=self.frequency_interval_changed, focusPolicy=nf)
        self.sb_freq_max = QSpinBox(valueChanged=self.frequency_interval_changed, focusPolicy=nf)
        for sb in (self.sb_freq_min, self.sb_freq_max):
            sb.setRange(0, 500000)
            sb.setSingleStep(100)
            bar2.addWidget(sb)
        bar2.addStretch()
        for bar in (bar1, bar2):
            layout.addLayout(bar)
        self.installEventFilter(self)
        self.frame_rate, self.media_length, self.media_end_s, self.stream_idx, self.start_time_offset_s = 0, 0.0, 0.0, 0, 0.0
        self.media_path, self.wav_file_path, self.ffmpeg_bin = "", "", "ffmpeg"
        self._fixed_levels = self._last_freqs = self._last_times = self._last_sxx = self._pending_plot = self._decode_meta = None
        self._generation, self._probe_proc, self._decode_proc = 0, None, None

    def set_colormap(self, name: str) -> None:
        try:
            cmap = pg.colormap.get(name) or pg.colormap.get("viridis")
        except (KeyError, ValueError, TypeError, FileNotFoundError):
            cmap = pg.colormap.get("viridis")
        if cmap is not None:
            self.img.setLookupTable(cmap.getLookupTable(0.0, 1.0, 256))

    def _cancel_decode(self) -> None:
        self._generation += 1
        audio_stream.release_qprocess(self._decode_proc, kill=True)
        self._decode_proc = self._decode_meta = None

    def cancel(self) -> None:
        self._cancel_decode()
        self._pending_plot = None
        audio_stream.release_qprocess(self._probe_proc, kill=True)
        self._probe_proc = None
        if self.media_path:
            audio_stream.clear_window_cache(self.media_path)
        if hasattr(self, "img"):
            self.img.clear()
        self._last_freqs = self._last_times = self._last_sxx = self._fixed_levels = None
        self.time_mem, self.frame_rate, self.media_length, self.media_end_s, self._no_audio = -1, 0, 0.0, 0.0, False
        self.media_path = self.wav_file_path = ""

    def closeEvent(self, event: QCloseEvent) -> None:
        self.cancel()
        self.hidden = True
        event.accept()

    @staticmethod
    def _qcolor(color) -> QColor:
        try:
            return color if isinstance(color, QColor) else (QColor(*color) if isinstance(color, (tuple, list)) and len(color) in (3, 4) else QColor(color))
        except (TypeError, ValueError):
            return QColor("red")

    def eventFilter(self, receiver, event) -> bool:
        if event.type() == QEvent.Type.KeyPress:
            self.sendEvent.emit(event)
            return True
        return False

    def time_interval_changed(self, action: int) -> None:
        if action != -1 or self.interval > 5:
            self.interval += 5 * action
            self.plot_spectro(current_time=self.time_mem, force_plot=True)

    def frequency_interval_changed(self) -> None:
        self.plot_spectro(current_time=self.time_mem, force_plot=True)

    def _apply_stream_info(self, info: audio_stream.AudioStreamInfo) -> None:
        self.frame_rate, self.media_length, self.start_time_offset_s, self.media_end_s = info.sample_rate, info.duration_s, info.start_time_offset_s, info.timeline_end_s
        nyquist = max(1, int(info.sample_rate // 2))
        for sb, lo, hi, val in ((self.sb_freq_min, 0, max(0, nyquist - 1), min(self.sb_freq_min.value(), max(0, nyquist - 1))), (self.sb_freq_max, 1, nyquist, nyquist)):
            sb.blockSignals(True)
            sb.setRange(lo, hi)
            sb.setValue(val)
            sb.blockSignals(False)

    def load_media(self, media_path: str, ffmpeg_bin: str = "ffmpeg", *, stream_idx: int = 0, sync: bool = False) -> dict:
        """Probe audio metadata asynchronously (or sync=True) and bind windowed PCM reading."""
        self.cancel()
        if not media_path or not Path(media_path).is_file():
            return {"error": f"File not found: {media_path}"}
        self.ffmpeg_bin, self.stream_idx, self.media_path, self.wav_file_path, gen = "" if ffmpeg_bin == "" else (ffmpeg_bin or "ffmpeg"), stream_idx, str(media_path), str(media_path), self._generation
        info, proc = (audio_stream.probe_audio_stream(self.ffmpeg_bin, media_path, stream_idx=stream_idx), None) if sync else audio_stream.probe_audio_async(self, self.ffmpeg_bin, media_path, stream_idx, lambda p, si, g=gen: self._finish_probe(g, p, si))
        if info is None:
            self._probe_proc = proc
            return {"media_length": 0.0, "frame_rate": 0, "pending": True}
        if not info.has_audio or info.sample_rate <= 0:
            self._no_audio = True
            return {"error": f"unknown format for file {media_path}"}
        self._apply_stream_info(info)
        return {"media_length": self.media_length, "frame_rate": self.frame_rate}

    def _finish_probe(self, gen: int, proc: QProcess, info: audio_stream.AudioStreamInfo) -> None:
        if gen != self._generation or proc is not self._probe_proc:
            return
        self._probe_proc = None
        audio_stream.release_qprocess(proc)
        if not info.has_audio or info.sample_rate <= 0:
            self._no_audio = True
            return
        self._apply_stream_info(info)
        if (t_req := self._pending_plot) is not None:
            self._pending_plot = None
            self.plot_spectro(t_req, force_plot=True)

    def load_wav(self, wav_file_path: str, ffmpeg_bin: str = "ffmpeg") -> dict:
        return self.load_media(wav_file_path, ffmpeg_bin=ffmpeg_bin)

    def _clear_view(self, ct: float, s0: float, s1: float) -> None:
        self.img.clear()
        self._last_freqs = self._last_times = self._last_sxx = None
        if s1 > s0:
            self.plot.setXRange(s0, s1, padding=0.0)
        self.playhead.setPos(float(ct))
        self.spectrogram_updated.emit()

    def _render_chunk(self, chunk: np.ndarray, ct: float, s0: float, s1: float) -> None:
        if chunk.size == 0:
            return self._clear_view(ct, s0, s1)
        cp = self.config_param
        f, t_rel, sxx = audio_stream.compute_spectrogram_numpy(
            chunk, self.frame_rate, window=cp.get(cfg.SPECTROGRAM_WINDOW_TYPE, cfg.SPECTROGRAM_DEFAULT_WINDOW_TYPE),
            nfft=int(cp.get(cfg.SPECTROGRAM_NFFT, cfg.SPECTROGRAM_DEFAULT_NFFT)), noverlap=int(cp.get(cfg.SPECTROGRAM_NOVERLAP, cfg.SPECTROGRAM_DEFAULT_NOVERLAP)),
        )
        fmin, fmax = max(0, self.sb_freq_min.value()), min(int(self.frame_rate // 2), self.sb_freq_max.value())
        if t_rel.size == 0 or f.size == 0 or fmax <= fmin or not (mask := (f >= fmin) & (f <= fmax)).any():
            return self._clear_view(ct, s0, s1)
        t_abs, f_show = t_rel + s0, f[mask]
        self._last_freqs, self._last_times, self._last_sxx = f, t_abs, sxx
        sxx_db = np.asarray(10.0 * np.log10(sxx[mask, :] + 1e-20), dtype=np.float32)
        if cp.get(cfg.SPECTROGRAM_USE_VMIN_VMAX, cfg.SPECTROGRAM_USE_VMIN_VMAX_DEFAULT) and (vmin := cp.get(cfg.SPECTROGRAM_VMIN, cfg.SPECTROGRAM_DEFAULT_VMIN)) is not None and (vmax := cp.get(cfg.SPECTROGRAM_VMAX, cfg.SPECTROGRAM_DEFAULT_VMAX)) is not None:
            self._fixed_levels = (float(vmin), float(vmax))
        elif self._fixed_levels is None:
            lo, hi = np.percentile(sxx_db, [5, 99.5])
            if not (np.isfinite(lo) and np.isfinite(hi) and hi > lo):
                lo, hi = float(np.nanmin(sxx_db)), float(np.nanmax(sxx_db))
                hi = lo + 1.0 if hi <= lo else hi
            self._fixed_levels = (float(lo), float(hi))
        self.img.setImage(sxx_db.T, levels=self._fixed_levels, autoLevels=False)
        self.img.setRect(pg.QtCore.QRectF(float(t_abs[0]), float(f_show[0]), max(1e-9, float(t_abs[-1] - t_abs[0])), max(1e-9, float(f_show[-1] - f_show[0]))))
        self.plot.setXRange(s0, s1, padding=0.0)
        self.plot.setYRange(fmin, fmax, padding=0.0)
        self.playhead.setPos(float(ct))
        self.plot.getAxis("bottom").setTickSpacing(major=0.5, minor=0.1)
        self.spectrogram_updated.emit()

    def _on_decode_done(self, gen: int, proc: QProcess, raw: bytes) -> None:
        if gen != self._generation or proc is not self._decode_proc or self._decode_meta is None:
            return
        _, wkey, ct, s0, s1, lead_s = self._decode_meta
        self._decode_proc = self._decode_meta = None
        audio_stream.release_qprocess(proc)
        self._render_chunk(audio_stream.decode_and_cache_window(wkey, raw, self.frame_rate, lead_s), ct, s0, s1)

    def plot_spectro(self, current_time: float | None, force_plot: bool = False, window_title: str = "", *, sync: bool = False) -> None:
        if not force_plot and current_time == self.time_mem:
            return
        if window_title:
            self.setWindowTitle(window_title)
        self.time_mem = current_time
        if current_time is None or not self.media_path or getattr(self, "_no_audio", False):
            return
        ct = float(current_time)
        if self.frame_rate <= 0:
            self._pending_plot = ct
            return self.playhead.setPos(ct)
        half = self.interval / 2.0
        s0 = max(0.0, ct - half)
        s1 = min(self.media_end_s, ct + half) if self.media_end_s > 0.0 else ct + half
        if s1 <= s0:
            self._cancel_decode()
            return self._clear_view(ct, ct - half, ct + half)
        wkey, cached, args, lead_s = audio_stream.prepare_audio_window(self.media_path, s0, s1 - s0, self.frame_rate, self.stream_idx, self.start_time_offset_s)
        if cached is not None or args is None:
            self._cancel_decode()
            return self._render_chunk(cached if cached is not None else np.empty(0, dtype=np.int16), ct, s0, s1)
        if sync:
            self._cancel_decode()
            return self._render_chunk(audio_stream.read_audio_window(self.ffmpeg_bin, self.media_path, s0, s1 - s0, sample_rate=self.frame_rate, stream_idx=self.stream_idx, start_time_offset_s=self.start_time_offset_s)[1], ct, s0, s1)
        self.playhead.setPos(ct)
        if self._decode_meta is not None and self._decode_meta[1] == wkey and self._decode_proc is not None:
            self._decode_meta = (self._decode_meta[0], wkey, ct, s0, s1, lead_s)
            return
        self._cancel_decode()
        gen = self._generation
        self._decode_meta = (gen, wkey, ct, s0, s1, lead_s)
        self._decode_proc = audio_stream.start_qprocess(self, self.ffmpeg_bin, args, lambda p, raw, g=gen: self._on_decode_done(g, p, raw))
