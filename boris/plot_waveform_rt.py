"""Real-time audio waveform widget backed by progressive streaming AudioPeakLoader."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from . import audio_stream
from . import config as cfg


class Plot_waveform_RT(QWidget):
    sendEvent, peaks_ready = Signal(QEvent), Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Waveform")
        self.hidden, self.interval, self.time_mem, self.cursor_color = False, 60, -1, cfg.REALTIME_PLOT_CURSOR_COLOR
        pg.setConfigOptions(antialias=False)
        self.plot_widget = pw = pg.PlotWidget()
        pw.setBackground(None)
        pw.showGrid(x=True, y=False, alpha=0.25)
        pw.setLabel("bottom", "Time", units="s")
        pw.setClipToView(True)
        pw.setAutoVisible(y=True)
        self.curve = pw.plot([], [], pen=pg.mkPen(width=1))
        self.cursor_line = pg.InfiniteLine(angle=90, movable=False, pen=pg.mkPen(self.cursor_color, width=1))
        pw.addItem(self.cursor_line)
        self.cursor_line.hide()
        layout, bar, nf = QVBoxLayout(self), QHBoxLayout(), Qt.FocusPolicy.NoFocus
        layout.addWidget(pw)
        for w in (QLabel("Time interval"), QPushButton("+", self, clicked=lambda: self.time_interval_changed(1), focusPolicy=nf), QPushButton("-", self, clicked=lambda: self.time_interval_changed(-1), focusPolicy=nf)):
            bar.addWidget(w)
        bar.addStretch()
        layout.addLayout(bar)
        self.installEventFilter(self)
        self._x_axis, self.frame_rate, self.media_length, self.waveform_max = pw.getAxis("bottom"), 0, 0.0, 1.0
        self.media_path, self.wav_file_path, self.pyramid = "", "", None
        self.loader = audio_stream.AudioPeakLoader(self)
        self.loader.metadata_ready.connect(self._on_metadata_ready)
        self.loader.peaks_updated.connect(self._on_peaks_updated)

    def cancel(self) -> None:
        self.loader.cancel()
        self.media_path, self.wav_file_path, self.time_mem = "", "", -1

    def closeEvent(self, event: QCloseEvent) -> None:
        self.cancel()
        self.hidden = True
        event.accept()

    def eventFilter(self, receiver, event) -> bool:
        if event.type() == QEvent.Type.KeyPress:
            self.sendEvent.emit(event)
            return True
        return False

    def _on_metadata_ready(self, info: audio_stream.AudioStreamInfo) -> None:
        self.frame_rate = info.sample_rate
        self.media_length = max(self.media_length, info.timeline_end_s)

    def load_media(self, media_path: str, ffmpeg_bin: str = "ffmpeg", *, cache_dir: str | None = None, stream_idx: int = 0) -> dict:
        self.cancel()
        self.pyramid, self.frame_rate, self.media_length = None, 0, 0.0
        if not media_path or not Path(media_path).is_file():
            return {"error": f"File not found: {media_path}"}
        info = self.loader.start(media_path, "" if ffmpeg_bin == "" else (ffmpeg_bin or "ffmpeg"), cache_dir=cache_dir, stream_idx=stream_idx)
        self.media_path = self.wav_file_path = str(media_path)
        if not info.has_audio:
            return {"error": f"unknown format for file {media_path}"}
        if info.sample_rate > 0:
            self._on_metadata_ready(info)
            if self.pyramid and self.pyramid.complete:
                self.media_length = self.pyramid.duration_s
            return {"media_length": self.media_length, "frame_rate": self.frame_rate}
        return {"media_length": 0.0, "frame_rate": 0, "pending": True}

    def load_wav(self, wav_file_path: str, ffmpeg_bin: str = "ffmpeg", cache_dir: str | None = None) -> dict:
        return self.load_media(wav_file_path, ffmpeg_bin=ffmpeg_bin, cache_dir=cache_dir)

    def _on_peaks_updated(self, pyramid: audio_stream.AudioPeakPyramid) -> None:
        self.pyramid, self.frame_rate = pyramid, pyramid.sample_rate
        self.media_length = pyramid.duration_s if pyramid.complete else max(self.media_length, pyramid.duration_s)
        self.waveform_max = max(1.0, pyramid.max_abs)
        self.peaks_ready.emit(pyramid)
        self.plot_waveform(current_time=self.time_mem if (self.time_mem is not None and self.time_mem >= 0) else 0.0, force_plot=True)

    def time_interval_changed(self, action: int) -> None:
        if action == -1 and self.interval <= 5:
            return
        self.interval += 5 * action
        self.plot_waveform(current_time=self.time_mem, force_plot=True)

    def _set_x_ticks_auto(self, start_time: float, end_time: float) -> None:
        if (span := float(end_time - start_time)) <= 0:
            return
        axis_w, decimals = int(self._x_axis.width()) or 600, 2 if span <= 2 else (1 if span <= 20 else 0)
        raw_step = ((6 + (1 if decimals else 0) + decimals) * 7 + 12) / max(axis_w / span, 1e-9)
        exp = np.floor(np.log10(max(raw_step, 1e-9)))
        base = raw_step / (10**exp)
        step = float((1 if base <= 1 else (2 if base <= 2 else (5 if base <= 5 else 10))) * (10**exp))
        fmt = f"{{:.{decimals}f}}"
        self._x_axis.setTicks([[(float(t), fmt.format(t)) for t in np.arange(np.ceil(start_time / step) * step, end_time + 1e-9, step)]])

    def plot_waveform(self, current_time: float | None, force_plot: bool = False, window_title: str = "") -> None:
        if not force_plot and current_time == self.time_mem:
            return
        if window_title:
            self.setWindowTitle(window_title)
        self.time_mem = current_time
        if current_time is None or self.pyramid is None or self.frame_rate <= 0:
            self.curve.setData([], [])
            return self.cursor_line.hide()
        half = self.interval / 2.0
        start_time = max(0.0, float(current_time) - half)
        max_end = self.media_length if self.media_length > start_time else start_time + self.interval
        end_time = min(max_end, float(current_time) + half)
        end_time = end_time if end_time > start_time else start_time + max(1.0, float(self.interval))
        times, mins, maxs = self.pyramid.slice_window(start_time, end_time, width_px=max(200, int(self.plot_widget.width())))
        if times.size == 0:
            self.curve.setData([], [])
            return self.cursor_line.hide()
        y = np.empty(times.size * 2, dtype=np.float32)
        y[0::2], y[1::2] = mins, maxs
        self.curve.setData(np.repeat(times, 2), y)
        self.plot_widget.setXRange(start_time, end_time, padding=0.0)
        self.plot_widget.setYRange(-self.waveform_max, self.waveform_max, padding=0.05)
        if start_time <= current_time <= end_time:
            self.cursor_line.setValue(float(current_time))
            self.cursor_line.show()
        else:
            self.cursor_line.hide()
        self._set_x_ticks_auto(start_time, end_time)
