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


def _resolve_ffprobe_bin(ffmpeg_bin: str, ffprobe_bin: str | None = None) -> str | None:
    cand = ffmpeg_bin.replace("ffmpeg", "ffprobe") if ffprobe_bin is None else ffprobe_bin
    return cand if cand and (Path(cand).is_file() or shutil.which(cand) is not None) else None


class MediaProbeQueue(QObject):
    """Asynchronously probes media files via ``QProcess`` (``ffprobe`` with ``ffmpeg`` fallback)."""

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
        self._ffmpeg_bin = ffmpeg_bin
        self._ffprobe_bin = _resolve_ffprobe_bin(ffmpeg_bin, ffprobe_bin)
        self._max_concurrent = max(1, int(max_concurrent))
        self._paths: list[str] = [str(p) for p in files] if files is not None else []
        self._pending: deque[str] = deque()
        self._active: dict[QProcess, dict[str, Any]] = {}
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
        while not self._canceled and self._pending and len(self._active) < self._max_concurrent:
            self._launch(self._pending.popleft(), "ffprobe" if self._ffprobe_bin else "ffmpeg")

    def _launch(self, path: str, phase: str) -> None:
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

    def _drain(self, proc: QProcess, is_stdout: bool) -> None:
        if (job := self._active.get(proc)) is not None:
            data = proc.readAllStandardOutput() if is_stdout else proc.readAllStandardError()
            if data:
                job["stdout" if is_stdout else "stderr"].extend(bytes(data))

    def _on_error(self, proc: QProcess, err: QProcess.ProcessError) -> None:
        if err != QProcess.ProcessError.FailedToStart or (job := self._active.pop(proc, None)) is None:
            return
        err_msg = proc.errorString()
        proc.blockSignals(True)
        proc.deleteLater()
        if not self._canceled:
            self._launch(job["path"], "ffmpeg") if job["phase"] == "ffprobe" else self._complete_file(job["path"], {"error": err_msg})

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
                self._launch(job["path"], "ffmpeg")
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
        procs, self._active = list(self._active.keys()), {}
        for proc in procs:
            proc.blockSignals(True)
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()
                proc.waitForFinished(1000)
            proc.deleteLater()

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
