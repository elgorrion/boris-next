"""Real-time audio spectrogram widget backed by windowed ffmpeg PCM slices and pure-NumPy STFT."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QCloseEvent, QColor
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget

from . import audio_stream
from . import config as cfg


class Plot_spectrogram_RT(QWidget):
    sendEvent = Signal(QEvent)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Spectrogram")
        pg.setConfigOptions(useOpenGL=False)
        self.hidden, self.interval, self.time_mem = False, 10, -1
        self.cursor_color, self.config_param = cfg.REALTIME_PLOT_CURSOR_COLOR, {}
        self.plot = pg.PlotWidget()
        self.plot.setLabel("bottom", "Time", units="s")
        self.plot.setLabel("left", "Frequency", units="Hz")
        self.plot.showGrid(x=True, y=True, alpha=0.2)
        self.plot.setMouseEnabled(x=False, y=False)
        self.img = pg.ImageItem()
        self.plot.addItem(self.img)
        self.playhead = pg.InfiniteLine(pos=0, angle=90, movable=False, pen=pg.mkPen(self._qcolor(self.cursor_color)))
        self.plot.addItem(self.playhead)
        self.set_colormap(cfg.SPECTROGRAM_DEFAULT_COLOR_MAP)
        layout, nf = QVBoxLayout(self), Qt.FocusPolicy.NoFocus
        layout.addWidget(self.plot)
        bar1, bar2 = QHBoxLayout(), QHBoxLayout()
        bar1.addWidget(QLabel("Time interval"))
        bar1.addWidget(QPushButton("+", self, clicked=lambda: self.time_interval_changed(1), focusPolicy=nf))
        bar1.addWidget(QPushButton("-", self, clicked=lambda: self.time_interval_changed(-1), focusPolicy=nf))
        bar1.addStretch()
        bar2.addWidget(QLabel("Frequency interval"))
        self.sb_freq_min = QSpinBox(valueChanged=self.frequency_interval_changed, focusPolicy=nf)
        self.sb_freq_max = QSpinBox(valueChanged=self.frequency_interval_changed, focusPolicy=nf)
        for sb in (self.sb_freq_min, self.sb_freq_max):
            sb.setRange(0, 500000)
            sb.setSingleStep(100)
            bar2.addWidget(sb)
        bar2.addStretch()
        layout.addLayout(bar1)
        layout.addLayout(bar2)
        self.installEventFilter(self)
        self.frame_rate, self.media_length, self.stream_idx, self.start_time_offset_s = 0, 0.0, 0, 0.0
        self.media_path, self.wav_file_path, self.ffmpeg_bin = "", "", "ffmpeg"
        self._fixed_levels: tuple[float, float] | None = None
        self._last_freqs = self._last_times = self._last_sxx = None

    def set_colormap(self, name: str) -> None:
        try:
            cmap = pg.colormap.get(name) or pg.colormap.get("viridis")
        except (KeyError, ValueError, TypeError, FileNotFoundError):
            cmap = pg.colormap.get("viridis")
        if cmap is not None:
            self.img.setLookupTable(cmap.getLookupTable(0.0, 1.0, 256))

    def cancel(self) -> None:
        if self.media_path:
            audio_stream.clear_window_cache(self.media_path)
        self._fixed_levels, self.media_path, self.wav_file_path = None, "", ""

    def closeEvent(self, event: QCloseEvent) -> None:
        self.cancel()
        self.hidden = True
        event.accept()

    @staticmethod
    def _qcolor(color) -> QColor:
        if isinstance(color, QColor):
            return color
        try:
            return QColor(*color) if isinstance(color, (tuple, list)) and len(color) in (3, 4) else QColor(color)
        except (TypeError, ValueError):
            return QColor("red")

    def eventFilter(self, receiver, event) -> bool:
        if event.type() == QEvent.Type.KeyPress:
            self.sendEvent.emit(event)
            return True
        return False

    def time_interval_changed(self, action: int) -> None:
        if action == -1 and self.interval <= 5:
            return
        self.interval += 5 * action
        self.plot_spectro(current_time=self.time_mem, force_plot=True)

    def frequency_interval_changed(self) -> None:
        self.plot_spectro(current_time=self.time_mem, force_plot=True)

    def load_media(self, media_path: str, ffmpeg_bin: str = "ffmpeg", *, stream_idx: int = 0) -> dict:
        """Probe audio metadata and bind windowed PCM reading (Nyquist ceiling = sample_rate / 2)."""
        self.cancel()
        if not media_path or not Path(media_path).is_file():
            return {"error": f"File not found: {media_path}"}
        info = audio_stream.probe_audio_stream(ffmpeg_bin or "ffmpeg", media_path, stream_idx=stream_idx)
        if not info.has_audio or info.sample_rate <= 0:
            return {"error": f"unknown format for file {media_path}"}
        self.ffmpeg_bin, self.frame_rate, self.media_length = ffmpeg_bin or "ffmpeg", info.sample_rate, info.duration_s
        self.stream_idx, self.start_time_offset_s = stream_idx, info.start_time_offset_s
        self.media_path = self.wav_file_path = str(media_path)
        nyquist = max(1, int(self.frame_rate // 2))  # Nyquist limit = sample_rate / 2 (supports >= 96 kHz)
        for sb in (self.sb_freq_min, self.sb_freq_max):
            sb.blockSignals(True)
        self.sb_freq_min.setRange(0, max(0, nyquist - 1))
        self.sb_freq_max.setRange(1, nyquist)
        self.sb_freq_min.setValue(min(self.sb_freq_min.value(), max(0, nyquist - 1)))
        self.sb_freq_max.setValue(nyquist)
        for sb in (self.sb_freq_min, self.sb_freq_max):
            sb.blockSignals(False)
        return {"media_length": self.media_length, "frame_rate": self.frame_rate}

    def load_wav(self, wav_file_path: str, ffmpeg_bin: str = "ffmpeg") -> dict:
        return self.load_media(wav_file_path, ffmpeg_bin=ffmpeg_bin)

    def _compute_spectrogram(self, x: np.ndarray, nfft: int, noverlap: int, window_type: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        return audio_stream.compute_spectrogram_numpy(x, self.frame_rate, window=window_type, nfft=nfft, noverlap=noverlap)

    def plot_spectro(self, current_time: float | None, force_plot: bool = False, window_title: str = "") -> None:
        if not force_plot and current_time == self.time_mem:
            return
        if window_title:
            self.setWindowTitle(window_title)
        self.time_mem = current_time
        if current_time is None or self.frame_rate <= 0 or not self.media_path:
            return
        cp = self.config_param
        wtype = cp.get(cfg.SPECTROGRAM_WINDOW_TYPE, cfg.SPECTROGRAM_DEFAULT_WINDOW_TYPE)
        nfft = int(cp.get(cfg.SPECTROGRAM_NFFT, cfg.SPECTROGRAM_DEFAULT_NFFT))
        noverlap = int(cp.get(cfg.SPECTROGRAM_NOVERLAP, cfg.SPECTROGRAM_DEFAULT_NOVERLAP))
        use_vr = cp.get(cfg.SPECTROGRAM_USE_VMIN_VMAX, cfg.SPECTROGRAM_USE_VMIN_VMAX_DEFAULT)
        vmin = cp.get(cfg.SPECTROGRAM_VMIN, cfg.SPECTROGRAM_DEFAULT_VMIN) if use_vr else None
        vmax = cp.get(cfg.SPECTROGRAM_VMAX, cfg.SPECTROGRAM_DEFAULT_VMAX) if use_vr else None
        half = self.interval / 2.0
        start_time = max(0.0, float(current_time) - half)
        end_time = min(self.media_length, float(current_time) + half) if self.media_length > start_time else float(current_time) + half
        if end_time <= start_time:
            return
        _, chunk = audio_stream.read_audio_window(
            self.ffmpeg_bin, self.media_path, start_time, end_time - start_time,
            sample_rate=self.frame_rate, stream_idx=self.stream_idx, start_time_offset_s=self.start_time_offset_s,
        )
        if chunk.size == 0:
            return
        f, t_rel, sxx = self._compute_spectrogram(chunk, nfft=nfft, noverlap=noverlap, window_type=wtype)
        if t_rel.size == 0 or f.size == 0:
            return
        t_abs = t_rel + start_time
        self._last_freqs, self._last_times, self._last_sxx = f, t_abs, sxx
        fmin, fmax = max(0, self.sb_freq_min.value()), min(int(self.frame_rate // 2), self.sb_freq_max.value())
        if fmax <= fmin or not (mask := (f >= fmin) & (f <= fmax)).any():
            return
        f_show, sxx_db = f[mask], np.asarray(10.0 * np.log10(sxx[mask, :] + 1e-20), dtype=np.float32)
        if use_vr and vmin is not None and vmax is not None:
            self._fixed_levels = (float(vmin), float(vmax))
        elif self._fixed_levels is None:
            lo, hi = np.percentile(sxx_db, [5, 99.5])
            if not np.isfinite(lo) or not np.isfinite(hi) or hi <= lo:
                lo, hi = float(np.nanmin(sxx_db)), float(np.nanmax(sxx_db))
                hi = lo + 1.0 if hi <= lo else hi
            self._fixed_levels = (float(lo), float(hi))
        self.img.setImage(sxx_db.T, levels=self._fixed_levels, autoLevels=False)
        self.img.setRect(pg.QtCore.QRectF(float(t_abs[0]), float(f_show[0]), max(1e-9, float(t_abs[-1] - t_abs[0])), max(1e-9, float(f_show[-1] - f_show[0]))))
        self.plot.setXRange(start_time, end_time, padding=0.0)
        self.plot.setYRange(fmin, fmax, padding=0.0)
        self.playhead.setPos(float(current_time))
        self.plot.getAxis("bottom").setTickSpacing(major=0.5, minor=0.1)
