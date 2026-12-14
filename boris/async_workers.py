# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Non-blocking media probing (QProcess) and pure-compute workers (QThreadPool).

Functions dispatched via ``ComputeTask`` / ``run_in_thread_pool`` must be strictly pure Python:
never touch Qt widgets, ``MainWindow`` attributes, or GUI-thread ``sqlite3`` connections.
"""

from __future__ import annotations

import copy
import logging
import shutil
import threading
from collections import deque
from collections.abc import Callable, Iterable
from decimal import Decimal as dec
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QProcess, QRunnable, Qt, QThreadPool, QTimer, Signal

from . import config as cfg
from . import utilities as util

logger = logging.getLogger(__name__)
_IMMUTABLE_SCALARS = frozenset((str, int, float, bool, dec, type(None)))
_ACTIVE_TASKS: set[ComputeTask] = set()


def _clone_events(events: list) -> list:
    return [
        list(row) if type(row) is list and all(type(v) in _IMMUTABLE_SCALARS for v in row) else copy.deepcopy(row)
        for row in events
    ]


def snapshot_project(pj: dict, selected_observations: Iterable[str] | None = None) -> dict:
    """Return an isolated plain-Python snapshot of ``pj`` for off-thread computation."""
    obs_keys = None if selected_observations is None else set(selected_observations)
    snap: dict[str, Any] = {k: copy.deepcopy(v) for k, v in pj.items() if k != cfg.OBSERVATIONS}
    if cfg.OBSERVATIONS in pj:
        snap[cfg.OBSERVATIONS] = {
            obs_id: {
                ok: (_clone_events(ov) if ok == cfg.EVENTS and isinstance(ov, list) else copy.deepcopy(ov))
                for ok, ov in obs.items()
            }
            for obs_id, obs in pj[cfg.OBSERVATIONS].items()
            if obs_keys is None or obs_id in obs_keys
        }
    return snap


def _resolve_ffmpeg_bin(ffmpeg_bin: str) -> str | None:
    return ffmpeg_bin if ffmpeg_bin and (Path(ffmpeg_bin).is_file() or shutil.which(ffmpeg_bin) is not None) else None


def _resolve_ffprobe_bin(ffmpeg_bin: str, ffprobe_bin: str | None = None) -> str | None:
    if ffprobe_bin is not None:
        cand = ffprobe_bin
    elif ffmpeg_bin and "ffmpeg" in ffmpeg_bin.lower():
        cand = ffmpeg_bin.replace("ffmpeg", "ffprobe")
    else:
        cand = ""
    return cand if cand and (Path(cand).is_file() or shutil.which(cand) is not None) else None


class MediaProbeQueue(QObject):
    """Asynchronously probes media files via ``QProcess`` (``ffprobe`` -> ``ffmpeg`` -> ``QtMultimedia`` fallback)."""

    file_probed = Signal(str, dict)
    progress = Signal(int, int, str)
    finished = Signal(dict)
    canceled = Signal()

    def __init__(
        self,
        ffmpeg_bin: str,
        files: Iterable[str] | None = None,
        max_concurrent: int = 4,
        parent: QObject | None = None,
        ffprobe_bin: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._ffmpeg_bin = _resolve_ffmpeg_bin(ffmpeg_bin) or ""
        self._ffprobe_bin = _resolve_ffprobe_bin(ffmpeg_bin, ffprobe_bin)
        self._max_concurrent = max(1, int(max_concurrent))
        self._paths: list[str] = [str(p) for p in files] if files is not None else []
        self._pending: deque[str] = deque()
        self._active: dict[QObject, dict[str, Any]] = {}
        self._results: dict[str, dict] = {}
        self._completed, self._running, self._canceled = 0, False, False

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self, files: Iterable[str] | None = None) -> None:
        if self._running:
            self.shutdown()
        if files is not None:
            self._paths = [str(p) for p in files]
        self._canceled, self._running, self._completed = False, True, 0
        self._results, self._pending = {}, deque(self._paths)
        if not self._paths:
            self._running = False
            QTimer.singleShot(0, lambda: None if self._canceled else self.finished.emit({}))
            return
        self._pump()

    def _pump(self) -> None:
        phase = "ffprobe" if self._ffprobe_bin else ("ffmpeg" if self._ffmpeg_bin else "qt")
        while not self._canceled and self._pending and len(self._active) < self._max_concurrent:
            self._launch(self._pending.popleft(), phase)

    def _launch(self, path: str, phase: str) -> None:
        if phase == "qt":
            self._launch_qt(path)
            return
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        self._active[proc] = {"path": path, "phase": phase, "stdout": bytearray(), "stderr": bytearray()}
        proc.readyReadStandardOutput.connect(lambda p=proc: self._drain(p, True))
        proc.readyReadStandardError.connect(lambda p=proc: self._drain(p, False))
        proc.finished.connect(lambda _code, _status, p=proc: self._on_finished(p))
        proc.errorOccurred.connect(lambda err, p=proc: self._on_error(p, err))
        if phase == "ffprobe" and self._ffprobe_bin:
            proc.start(self._ffprobe_bin, ["-hide_banner", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path])
        else:
            proc.start(self._ffmpeg_bin, ["-hide_banner", "-i", path])

    def _schedule_qt_error(self, path: str, err_msg: str) -> None:
        timer = QTimer(self)
        timer.setSingleShot(True)
        self._active[timer] = {"path": path, "phase": "qt_err"}

        def _done(t: QTimer = timer, p: str = path, msg: str = err_msg) -> None:
            if self._active.pop(t, None) is None:
                return
            t.deleteLater()
            if not self._canceled:
                self._complete_file(p, {"error": msg})

        timer.timeout.connect(_done)
        timer.start(0)

    def _launch_qt(self, path: str) -> None:
        if not Path(path).is_file():
            self._schedule_qt_error(path, "No such file or directory")
            return
        try:
            from PySide6.QtCore import QUrl
            from PySide6.QtMultimedia import QMediaPlayer
        except Exception as exc:  # noqa: BLE001
            self._schedule_qt_error(path, str(exc))
            return
        player = QMediaPlayer(self)
        timer = QTimer(self)
        timer.setSingleShot(True)
        on_status = lambda status, pl=player: self._on_qt_status(pl, status)
        on_err = lambda _err, msg, pl=player: self._finish_qt(pl, err_msg=msg or "QtMultimedia probe error")
        on_timeout = lambda pl=player: self._finish_qt(pl, err_msg="QtMultimedia probe timed out")
        self._active[player] = {"path": path, "phase": "qt", "timer": timer, "slots": (on_status, on_err, on_timeout)}
        player.mediaStatusChanged.connect(on_status)
        player.errorOccurred.connect(on_err)
        timer.timeout.connect(on_timeout)
        timer.start(5000)
        player.setSource(QUrl.fromLocalFile(path))

    def _on_qt_status(self, player: QObject, status) -> None:
        from PySide6.QtMultimedia import QMediaPlayer

        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            self._finish_qt(player)
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._finish_qt(player, err_msg="This file does not seem to be a media file")

    def _release_qt_player(self, player: QObject, job: dict[str, Any]) -> None:
        import contextlib

        from PySide6.QtCore import QUrl

        timer, slots = job.get("timer"), job.get("slots")
        if timer is not None:
            timer.stop()
            if slots is not None:
                with contextlib.suppress(RuntimeError, TypeError):
                    timer.timeout.disconnect(slots[2])
            timer.setParent(None)
            timer.deleteLater()
        if slots is not None:
            for sig, slot in ((player.mediaStatusChanged, slots[0]), (player.errorOccurred, slots[1])):
                with contextlib.suppress(RuntimeError, TypeError):
                    sig.disconnect(slot)
        player.blockSignals(True)
        player.stop()
        player.setSource(QUrl())
        player.setParent(None)
        player.deleteLater()

    def _finish_qt(self, player: QObject, err_msg: str | None = None) -> None:
        if (job := self._active.pop(player, None)) is None:
            return
        if err_msg is not None:
            result: dict[str, Any] = {"error": err_msg}
        else:
            from PySide6.QtMultimedia import QMediaMetaData

            duration = dec(max(0, int(player.duration()))) / dec(1000)
            md = player.metaData()
            fps_val = md.value(QMediaMetaData.Key.VideoFrameRate)
            fps = dec(str(fps_val)) if fps_val else dec(0)
            res_sz = md.value(QMediaMetaData.Key.Resolution)
            resolution = f"{res_sz.width()}x{res_sz.height()}" if (res_sz is not None and res_sz.isValid()) else None
            vbr, abr = md.value(QMediaMetaData.Key.VideoBitRate), md.value(QMediaMetaData.Key.AudioBitRate)
            bitrate = int(vbr) if vbr else (int(abr) if abr else None)
            has_video, has_audio = bool(player.hasVideo()), bool(player.hasAudio())
            result = (
                {"error": "This file does not seem to be a media file"}
                if not has_video and not has_audio
                else {
                    "analysis_program": "qtmultimedia",
                    "frames_number": int(fps * duration),
                    "duration_ms": duration * 1000,
                    "duration": duration,
                    "audio_duration": cfg.NA,
                    "fps": fps,
                    "has_video": has_video,
                    "has_audio": has_audio,
                    "bitrate": bitrate,
                    "resolution": resolution,
                    "format_long_name": "",
                }
            )
        self._release_qt_player(player, job)
        if not self._canceled:
            self._complete_file(job["path"], result)

    def _drain(self, proc: QProcess, is_stdout: bool) -> None:
        if (job := self._active.get(proc)) is not None:
            data = proc.readAllStandardOutput() if is_stdout else proc.readAllStandardError()
            if data:
                job["stdout" if is_stdout else "stderr"].extend(bytes(data))

    def _on_error(self, proc: QProcess, err: QProcess.ProcessError) -> None:
        if err != QProcess.ProcessError.FailedToStart or (job := self._active.pop(proc, None)) is None:
            return
        proc.blockSignals(True)
        proc.deleteLater()
        if not self._canceled:
            if job["phase"] == "ffprobe" and self._ffmpeg_bin:
                self._launch(job["path"], "ffmpeg")
            else:
                self._launch(job["path"], "qt")

    def _on_finished(self, proc: QProcess) -> None:
        if (job := self._active.pop(proc, None)) is None:
            return
        job["stdout"].extend(bytes(proc.readAllStandardOutput()))
        job["stderr"].extend(bytes(proc.readAllStandardError()))
        proc.blockSignals(True)
        proc.deleteLater()
        if self._canceled:
            return
        if job["phase"] == "ffprobe":
            res = util.parse_ffprobe_output(bytes(job["stdout"]), job["path"], bytes(job["stderr"]))
            if ("error" not in res) and (res.get("bitrate") is not None):
                self._complete_file(job["path"], res)
            else:
                self._launch(job["path"], "ffmpeg" if self._ffmpeg_bin else "qt")
        else:
            self._complete_file(job["path"], util.parse_ffmpeg_output(bytes(job["stderr"]), job["path"]))

    def _complete_file(self, path: str, result: dict) -> None:
        if self._canceled:
            return
        self._results[path] = result
        self._completed += 1
        self.file_probed.emit(path, result)
        if self._canceled:
            return
        self.progress.emit(self._completed, len(self._paths), path)
        if self._canceled:
            return
        self._pump()
        if not self._canceled and not self._pending and not self._active:
            self._running = False
            self.finished.emit({p: self._results[p] for p in self._paths if p in self._results})

    def _stop_active(self) -> None:
        self._pending.clear()
        items, self._active = list(self._active.items()), {}
        for handle, job in items:
            if isinstance(handle, QProcess):
                handle.blockSignals(True)
                if handle.state() != QProcess.ProcessState.NotRunning:
                    handle.kill()
                    handle.waitForFinished(1000)
                handle.deleteLater()
            elif isinstance(handle, QTimer):
                handle.blockSignals(True)
                handle.stop()
                handle.deleteLater()
            else:
                self._release_qt_player(handle, job)

    def cancel(self) -> None:
        was_running = self._running
        self._canceled, self._running = True, False
        self._stop_active()
        if was_running:
            self.canceled.emit()

    def shutdown(self) -> None:
        self._canceled, self._running = True, False
        self._stop_active()


class _ComputeBridge(QObject):
    finished, failed, done = Signal(object), Signal(str), Signal()


class ComputeTask(QRunnable):
    """Runs a pure Python callable on ``QThreadPool`` with queued GUI-thread signal delivery."""

    def __init__(
        self,
        fn: Callable[..., Any],
        *args: Any,
        cancel_event: threading.Event | None = None,
        parent: QObject | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self._fn, self._args, self._kwargs = fn, args, kwargs
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.signals = _ComputeBridge(parent)

    def cancel(self) -> None:
        self.cancel_event.set()

    def _safe_emit(self, sig, *args: Any) -> None:
        try:
            sig.emit(*args)
        except RuntimeError:
            pass

    def run(self) -> None:
        try:
            if self.cancel_event.is_set():
                return
            result = self._fn(*self._args, **self._kwargs)
            if not self.cancel_event.is_set():
                self._safe_emit(self.signals.finished, result)
        except Exception as exc:
            logger.exception("ComputeTask failed")
            if not self.cancel_event.is_set():
                self._safe_emit(self.signals.failed, str(exc))
        finally:
            self._safe_emit(self.signals.done)


def run_in_thread_pool(
    fn: Callable[..., Any],
    *args: Any,
    on_finished: Callable[[Any], Any] | None = None,
    on_error: Callable[[str], Any] | None = None,
    cancel_event: threading.Event | None = None,
    parent: QObject | None = None,
    pool: QThreadPool | None = None,
    **kwargs: Any,
) -> ComputeTask:
    """Dispatch a pure callable to ``QThreadPool`` with queued GUI-thread delivery."""
    task = ComputeTask(fn, *args, cancel_event=cancel_event, parent=parent, **kwargs)
    _ACTIVE_TASKS.add(task)
    if on_finished is not None:
        task.signals.finished.connect(on_finished, Qt.ConnectionType.QueuedConnection)
    if on_error is not None:
        task.signals.failed.connect(on_error, Qt.ConnectionType.QueuedConnection)

    def _release() -> None:
        _ACTIVE_TASKS.discard(task)
        task.signals.deleteLater()

    task.signals.done.connect(_release, Qt.ConnectionType.QueuedConnection)
    (pool or QThreadPool.globalInstance()).start(task)
    return task
