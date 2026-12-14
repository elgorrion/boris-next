# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Revision-tracked background atomic save (QSaveFile) and single-writer JSONL crash-recovery journal."""

from __future__ import annotations

import contextlib
import copy
import gzip
import hashlib
import json
import logging
import os
import statistics
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal as dec
from decimal import InvalidOperation
from pathlib import Path
from typing import Any

from PySide6.QtCore import QFileDevice, QIODevice, QObject, QSaveFile, Qt, QTimer, Signal
from PySide6.QtWidgets import QMessageBox

from . import config as cfg
from . import event_store as event_store_mod
from . import event_undo, menu_options
from . import utilities as util

logger = logging.getLogger(__name__)
DEFAULT_AUTOSAVE_IDLE_MS, DEFAULT_AUTOSAVE_MAX_MS, MAX_META_HASHES, _DEC_TAG, _ESC_TAG = 30_000, 120_000, 8, "__dec__", "__dec_esc__"
_PASSTHROUGH_TYPES = (str, int, float, bool, type(None))


def sync_save_enabled() -> bool:
    return os.environ.get("BORIS_SYNC_SAVE") == "1"


def journal_dir() -> Path:
    return Path(env) if (env := os.environ.get("BORIS_JOURNAL_DIR")) else (Path.home() / ".boris_journals")


def project_id_for_path(project_path: str) -> str:
    return hashlib.sha256(str(Path(project_path).resolve()).encode("utf-8")).hexdigest()[:24]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str | None:
    return sha256_bytes(p.read_bytes()) if (p := Path(path)).is_file() else None


def _encode_journal(obj: Any) -> Any:
    if type(obj) in _PASSTHROUGH_TYPES:
        return obj
    if isinstance(obj, dec):
        return {_DEC_TAG: str(obj)}
    if isinstance(obj, (list, tuple)):
        return [_encode_journal(v) for v in obj]
    if isinstance(obj, dict):
        if len(obj) == 1 and (k := next(iter(obj))) in (_DEC_TAG, _ESC_TAG):
            return {_ESC_TAG: [k, _encode_journal(obj[k])]}
        return {k: _encode_journal(v) for k, v in obj.items()}
    return obj


def _decode_journal_obj(o: dict[str, Any]) -> Any:
    if len(o) == 1:
        if _ESC_TAG in o and isinstance(pair := o[_ESC_TAG], list) and len(pair) == 2 and isinstance(pair[0], str):
            return {pair[0]: pair[1]}
        if _DEC_TAG in o and isinstance(raw := o[_DEC_TAG], str):
            try:
                return dec(raw)
            except InvalidOperation:
                return o
    return o


def dumps_journal(record: Any) -> str:
    return json.dumps(_encode_journal(record), separators=(",", ":"), allow_nan=True)


def loads_journal(line: str) -> Any:
    return json.loads(line, object_hook=_decode_journal_obj)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def serialize_project_bytes(pj: dict[str, Any], indentation: int | None) -> bytes:
    """Stamp canonical project version and return immutable UTF-8 JSON bytes on the GUI thread."""
    has_images = any(obs.get(cfg.TYPE) == cfg.IMAGES for obs in pj.get(cfg.OBSERVATIONS, {}).values())
    pj[cfg.PROJECT_VERSION] = ".".join(str(x) for x in cfg.IMAGES_OBS_PROJECT_MIN_VERSION) if has_images else cfg.project_format_version
    return json.dumps(pj, default=util.decimal_default, indent=indentation).encode("utf-8")


def atomic_write_qsavefile(target_path: str, file_bytes: bytes, *, save_file_cls: type[QSaveFile] = QSaveFile) -> None:
    """Durably write file_bytes to target_path via QSaveFile with flush + fsync before commit."""
    output = save_file_cls(target_path)
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        raise (PermissionError if output.error() == QFileDevice.FileError.PermissionsError else OSError)(output.errorString())
    if output.write(file_bytes) != len(file_bytes):
        output.cancelWriting()
        raise OSError(output.errorString())
    output.flush()
    if (fd := output.handle()) >= 0:
        os.fsync(fd)
    if not output.commit():
        raise OSError(output.errorString())


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    project_id: str
    project_path: str
    loaded_revision: int
    records: tuple[dict[str, Any], ...]
    external_modification: bool = False
    corrupted_tail_lines: int = 0
    summary: str = ""

    @property
    def has_pending(self) -> bool:
        return bool(self.records) and not self.external_modification

    @property
    def highest_revision(self) -> int:
        return int(self.records[-1]["revision"]) if self.records else self.loaded_revision


def _read_meta(path: Path) -> dict[str, Any] | None:
    try:
        return data if path.is_file() and isinstance(data := json.loads(path.read_text(encoding="utf-8")), dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _write_meta(path: Path, pid: str, proj_path: str, saved_rev: int, by_sha: dict[str, int], keep: tuple[str | None, ...] = ()) -> None:
    if len(by_sha) > MAX_META_HASHES:
        pinned = {k for k in keep if k and k in by_sha}
        ranked = sorted((kv for kv in by_sha.items() if kv[0] not in pinned), key=lambda kv: kv[1], reverse=True)
        by_sha = {**dict(ranked[: max(0, MAX_META_HASHES - len(pinned))]), **{k: by_sha[k] for k in pinned}}
    _atomic_write_text(path, json.dumps({"project_id": pid, "project_path": proj_path, "saved_revision": saved_rev, "by_sha256": by_sha}, indent=2))


def _parse_journal_lines(path: Path) -> tuple[list[tuple[str, dict[str, Any]]], int]:
    rows, bad = [], 0
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            if not (stripped := raw.strip()):
                continue
            try:
                rec = loads_journal(stripped)
                rows.append((stripped, rec)) if isinstance(rec, dict) else (bad := bad + 1)
            except (json.JSONDecodeError, ValueError, TypeError, InvalidOperation):
                bad += 1
    return rows, bad


class ProjectJournalWriter:
    """Single serialized background JSONL journal writer with per-record fsync acknowledgment."""

    def __init__(self) -> None:
        self._lock, self._io_lock = threading.Lock(), threading.Lock()
        self._q_cond = threading.Condition(self._lock)
        self._project_id, self._project_path, self._base_revision = "", "", 0
        self._base_sha256: str | None = None
        self._fp: Any = None
        self._fp_pid, self._meta_initialized_pid = "", ""
        self._pending: deque[tuple[str, str, int, str | None, int, str]] = deque()
        self._in_flight, self._stopping = False, False
        self._queued_revision = self._acked_revision = 0
        self._last_io_error: str | None = None
        self._broken_at_revision: int | None = None
        self._writer_thread: threading.Thread | None = None
        self._fsync_ms: deque[float] = deque(maxlen=256)
        self._known_obs_list_ids: dict[str, int] = {}

    @property
    def last_fsync_ms(self) -> float | None:
        with self._lock:
            return self._fsync_ms[-1] if self._fsync_ms else None

    @property
    def acknowledged_revision(self) -> int:
        with self._lock:
            return self._acked_revision

    @property
    def last_io_error(self) -> str | None:
        with self._lock:
            return self._last_io_error

    def fsync_stats(self) -> dict[str, float | int]:
        with self._lock:
            samples, last = sorted(self._fsync_ms), (self._fsync_ms[-1] if self._fsync_ms else 0.0)
        if not samples:
            return {"count": 0, "median_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0, "last_ms": 0.0}
        p95 = samples[min(len(samples) - 1, int((len(samples) - 1) * 0.95))]
        return {"count": len(samples), "median_ms": round(statistics.median(samples), 3), "p95_ms": round(p95, 3), "max_ms": round(samples[-1], 3), "last_ms": round(last, 3)}

    def journal_path(self, project_id: str | None = None) -> Path:
        return journal_dir() / f"{project_id or self._project_id}.jsonl"

    def meta_path(self, project_id: str | None = None) -> Path:
        return journal_dir() / f"{project_id or self._project_id}.meta.json"

    def _close_io_locked(self) -> None:
        if self._fp is not None:
            with contextlib.suppress(OSError):
                self._fp.close()
            self._fp, self._fp_pid = None, ""

    def wait_acknowledged(self, revision: int | None = None, timeout_s: float = 30.0) -> bool:
        """Wait until queued journal records up to revision (or all queued) are durably fsynced."""
        deadline = time.monotonic() + timeout_s
        with self._lock:
            while (self._pending or self._in_flight) if revision is None else (
                self._acked_revision < revision and (self._pending or self._in_flight)
            ):
                if (rem := deadline - time.monotonic()) <= 0:
                    return False
                self._q_cond.wait(timeout=rem)
            if self._last_io_error is not None:
                return False
            return (self._acked_revision >= self._queued_revision) if revision is None else (self._acked_revision >= revision)

    def close(self) -> None:
        self.wait_acknowledged()
        with self._lock:
            self._stopping = True
            self._q_cond.notify_all()
            thread = self._writer_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        with self._io_lock:
            self._close_io_locked()

    def configure(
        self, project_id: str, project_path: str, *, base_revision: int = 0, base_sha256: str | None = None, pj: dict[str, Any] | None = None
    ) -> None:
        self.wait_acknowledged()
        with self._io_lock:
            self._close_io_locked()
            self._meta_initialized_pid = ""
        with self._lock:
            self._project_id, self._project_path, self._base_revision = project_id, project_path, base_revision
            self._base_sha256 = base_sha256
            self._queued_revision = self._acked_revision = base_revision
            self._last_io_error, self._broken_at_revision = None, None
            obs_map = pj.get(cfg.OBSERVATIONS, {}) if isinstance(pj, dict) else {}
            self._known_obs_list_ids = {oid: id(obs.get(cfg.EVENTS, [])) for oid, obs in obs_map.items()}

    def _update_meta_locked(
        self, pid: str, path: str, *, add_hashes: dict[str, int] | None = None, saved_rev: int | None = None, reset: bool = False, default_rev: int = 0
    ) -> None:
        mpath = self.meta_path(pid)
        meta = None if reset else _read_meta(mpath)
        by_sha = dict(meta.get("by_sha256", {})) if meta else {}
        cur_saved = int(meta.get("saved_revision", default_rev)) if meta else default_rev
        if add_hashes:
            by_sha.update(add_hashes)
        if saved_rev is not None:
            cur_saved = saved_rev if reset else max(cur_saved, saved_rev)
        _write_meta(mpath, pid, path, cur_saved, by_sha, tuple(add_hashes or ()))
        self._meta_initialized_pid = pid

    def _writer_loop(self) -> None:
        while True:
            with self._lock:
                while not self._pending and not self._stopping:
                    self._q_cond.wait()
                if not self._pending and self._stopping:
                    return
                item = self._pending.popleft()
                self._in_flight = True
            ms, io_err = self._write_record(item)
            with self._lock:
                if ms is not None:
                    self._fsync_ms.append(ms)
                    if item[0] == self._project_id and self._broken_at_revision is None:
                        self._last_io_error = None
                        self._acked_revision = max(self._acked_revision, item[4])
                elif item[0] == self._project_id:
                    self._last_io_error = io_err or "Journal write failed"
                    self._broken_at_revision = item[4] if self._broken_at_revision is None else max(self._broken_at_revision, item[4])
                self._in_flight = False
                self._q_cond.notify_all()

    def _write_record(self, item: tuple[str, str, int, str | None, int, str]) -> tuple[float | None, str | None]:
        pid, path, base_rev, base_sha, _revision, line = item
        with self._io_lock:
            try:
                if self._meta_initialized_pid != pid:
                    meta = _read_meta(self.meta_path(pid))
                    reset = bool(meta and base_sha and base_sha not in meta.get("by_sha256", {}) and base_rev == 0)
                    add = {base_sha: base_rev} if base_sha else None
                    self._update_meta_locked(pid, path, add_hashes=add, saved_rev=base_rev if reset else None, reset=reset, default_rev=base_rev)
                prefix = ""
                if self._fp is None or self._fp_pid != pid:
                    self._close_io_locked()
                    jpath = self.journal_path(pid)
                    jpath.parent.mkdir(parents=True, exist_ok=True)
                    if jpath.is_file() and jpath.stat().st_size > 0:
                        with open(jpath, "rb") as rfh:
                            rfh.seek(-1, os.SEEK_END)
                            prefix = "\n" if rfh.read(1) != b"\n" else ""
                    self._fp, self._fp_pid = open(jpath, "a", encoding="utf-8"), pid  # noqa: SIM115
                t0 = time.perf_counter()
                self._fp.write(prefix + line if prefix else line)
                self._fp.flush()
                os.fsync(self._fp.fileno())
                return (time.perf_counter() - t0) * 1000.0, None
            except OSError as exc:
                logger.warning("Crash-recovery journal write failed (%s): %s", pid, exc)
                self._close_io_locked()
                return None, str(exc)

    def append(self, revision: int, kind: str, delta: dict[str, Any], obs_id: str = "") -> None:
        """Enqueue one immutable JSONL delta record onto the single serialized writer thread (non-blocking)."""
        if not self._project_path or not self._project_id or sync_save_enabled():
            return
        pid, path, base_rev, base_sha = self._project_id, self._project_path, self._base_revision, self._base_sha256
        rec = {"project_id": pid, "project_path": path, "base_revision": base_rev, "revision": revision, "kind": kind, "obs_id": obs_id, "delta": delta}
        line = dumps_journal(rec) + "\n"
        with self._lock:
            self._pending.append((pid, path, base_rev, base_sha, revision, line))
            self._queued_revision = max(self._queued_revision, revision)
            if self._writer_thread is None or not self._writer_thread.is_alive():
                self._stopping = False
                self._writer_thread = threading.Thread(target=self._writer_loop, name="boris-journal-writer", daemon=True)
                self._writer_thread.start()
            self._q_cond.notify()

    def build_metadata_delta(self, pj: dict[str, Any]) -> dict[str, Any]:
        """Build compact metadata delta omitting unchanged observation event lists."""
        obs_map = pj.get(cfg.OBSERVATIONS, {})
        prev_ids, prev_by_lid = self._known_obs_list_ids, {lid: oid for oid, lid in self._known_obs_list_ids.items()}
        obs_meta, new_ev, renamed = {}, {}, {}
        for oid, obs in obs_map.items():
            obs_meta[oid] = {k: v for k, v in obs.items() if k != cfg.EVENTS}
            ev = obs.get(cfg.EVENTS, [])
            if oid in prev_ids:
                if id(ev) != prev_ids[oid]:
                    new_ev[oid] = ev
            elif id(ev) in prev_by_lid:
                renamed[oid] = prev_by_lid[id(ev)]
            elif ev:
                new_ev[oid] = ev
        self._known_obs_list_ids = {oid: id(obs.get(cfg.EVENTS, [])) for oid, obs in obs_map.items()}
        delta: dict[str, Any] = {"top_level": {k: v for k, v in pj.items() if k != cfg.OBSERVATIONS}, "obs_order": list(obs_map), "observations_meta": obs_meta}
        return {**delta, **({"new_obs_events": new_ev} if new_ev else {}), **({"renamed_obs": renamed} if renamed else {})}

    def record_precommit_hash(
        self, pid: str, path: str, digest: str, snap_rev: int, base_rev: int, base_sha: str | None, *, rekey_from_id: str | None = None
    ) -> tuple[Path | None, str | None] | None:
        """Atomically record digest -> snap_rev in meta.json BEFORE QSaveFile.commit()."""
        with self._io_lock:
            is_new_dest = rekey_from_id is not None and pid != rekey_from_id
            if is_new_dest:
                if pid == self._fp_pid:
                    self._close_io_locked()
                mpath = self.meta_path(pid)
                prev_meta = mpath.read_text(encoding="utf-8") if mpath.is_file() else None
                archived = self._archive_path_locked(pid, "replaced")
                try:
                    self._update_meta_locked(pid, path, add_hashes={digest: snap_rev}, saved_rev=snap_rev, reset=True, default_rev=snap_rev)
                except Exception:
                    if archived is not None and archived.is_file():
                        with contextlib.suppress(OSError):
                            os.replace(archived, self.journal_path(pid))
                    raise
                return (archived, prev_meta)
            add = {digest: snap_rev}
            if base_sha:
                meta = _read_meta(self.meta_path(pid))
                if not meta or base_sha not in meta.get("by_sha256", {}):
                    add[base_sha] = base_rev
            self._update_meta_locked(pid, path, add_hashes=add, default_rev=base_rev)
            return None

    def rollback_precommit_dest(self, pid: str, rollback: tuple[Path | None, str | None] | None) -> None:
        """Restore destination journal/meta if Save As failed before QSaveFile.commit()."""
        if rollback is None:
            return
        archived, prev_meta = rollback
        with self._io_lock:
            if pid == self._fp_pid:
                self._close_io_locked()
            if archived is not None and archived.is_file():
                os.replace(archived, self.journal_path(pid))
            mpath = self.meta_path(pid)
            _atomic_write_text(mpath, prev_meta) if prev_meta is not None else mpath.unlink(missing_ok=True)
            if self._meta_initialized_pid == pid:
                self._meta_initialized_pid = ""

    def _archive_path_locked(self, pid: str, label: str) -> Path | None:
        if not (jpath := self.journal_path(pid)).is_file():
            return None
        dest = jpath.with_name(f"{pid}.{label}-{time.time_ns()}.jsonl")
        os.replace(jpath, dest)
        return dest

    def _retire_records_locked(self, pid: str, snap_rev: int) -> None:
        if pid == self._fp_pid:
            self._close_io_locked()
        if (jpath := self.journal_path(pid)).is_file():
            rows, _ = _parse_journal_lines(jpath)
            remaining = [line + "\n" for line, rec in rows if int(rec.get("revision", 0)) > snap_rev]
            _atomic_write_text(jpath, "".join(remaining)) if remaining else jpath.unlink(missing_ok=True)

    def retire_source_after_rekey(self, source_pid: str, snap_rev: int) -> None:
        """Retire source journal records <= snap_rev only after Save As rebind succeeds."""
        self.wait_acknowledged()
        with self._io_lock:
            self._retire_records_locked(source_pid, snap_rev)

    def finalize_commit(self, pid: str, path: str, digest: str, snap_rev: int, *, rekey_from_id: str | None = None) -> None:
        """Update saved_revision and retire ONLY journal records with revision <= snap_rev."""
        self.wait_acknowledged()
        with self._io_lock:
            is_rekey = rekey_from_id is not None
            self._update_meta_locked(pid, path, add_hashes={digest: snap_rev}, saved_rev=snap_rev, reset=is_rekey)
            if is_rekey:
                if pid == self._fp_pid:
                    self._close_io_locked()
                if pid != rekey_from_id:
                    self._archive_path_locked(pid, "replaced")
            else:
                self._retire_records_locked(pid, snap_rev)
        with self._lock:
            if pid == self._project_id:
                self._base_sha256 = digest
                if self._broken_at_revision is None or snap_rev >= self._broken_at_revision:
                    self._last_io_error, self._broken_at_revision = None, None
                    self._acked_revision = max(self._acked_revision, snap_rev)

    def _reset_journal_state(self, pid: str, path: str, file_sha: str | None, revision: int, *, archive_label: str | None) -> Path | None:
        self.wait_acknowledged()
        with self._io_lock:
            if pid == self._fp_pid:
                self._close_io_locked()
            archived = self._archive_path_locked(pid, archive_label) if archive_label else None
            if not archive_label:
                self.journal_path(pid).unlink(missing_ok=True)
            if file_sha:
                self._update_meta_locked(pid, path, add_hashes={file_sha: revision}, saved_rev=revision, reset=True)
            self._meta_initialized_pid = ""
        with self._lock:
            if pid == self._project_id:
                self._last_io_error, self._broken_at_revision = None, None
                self._queued_revision = self._acked_revision = revision
        return archived

    def archive_journal(self, pid: str, path: str, file_sha: str | None, *, label: str = "kept", revision: int = 0) -> Path | None:
        return self._reset_journal_state(pid, path, file_sha, revision, archive_label=label)

    def discard_journal(self, pid: str, path: str, file_sha: str | None, revision: int = 0) -> None:
        self._reset_journal_state(pid, path, file_sha, revision, archive_label=None)


def inspect_recovery(project_path: str, loaded_pj: dict[str, Any] | None = None) -> RecoveryPlan | None:
    """Inspect local crash-recovery journal for project_path and build an idempotent RecoveryPlan."""
    del loaded_pj
    if not project_path or not Path(project_path).is_file():
        return None
    pid = project_id_for_path(project_path)
    if not (jpath := journal_dir() / f"{pid}.jsonl").is_file():
        return None
    rows, corrupted = _parse_journal_lines(jpath)
    valid = [rec for _, rec in rows if rec.get("project_id") == pid and "revision" in rec and "kind" in rec]
    corrupted += len(rows) - len(valid)
    if not valid:
        return None
    file_sha, meta, external_mod = sha256_file(project_path), _read_meta(journal_dir() / f"{pid}.meta.json"), False
    if meta is not None:
        if file_sha in (by_sha := meta.get("by_sha256", {})):
            loaded_rev = int(by_sha[file_sha])
        else:
            loaded_rev, external_mod = int(meta.get("saved_revision", 0)), True
    else:
        loaded_rev = min(int(r.get("base_revision", 0)) for r in valid)
    by_rev = {}
    for rec in valid:
        if (rev := int(rec["revision"])) > loaded_rev and rev not in by_rev:
            by_rev[rev] = rec
    pending = tuple(by_rev[r] for r in sorted(by_rev))
    if (
        not external_mod
        and pending
        and any(int(rec.get("base_revision", 0)) > loaded_rev or int(rec["revision"]) != loaded_rev + i + 1 for i, rec in enumerate(pending))
    ):
        external_mod = True
    if not pending and not external_mod:
        return None
    shown = pending if not external_mod else tuple(valid)
    counts: dict[str, int] = {}
    for rec in shown:
        counts[rec["kind"]] = counts.get(rec["kind"], 0) + 1
    obs_ids = sorted({rec["obs_id"] for rec in shown if rec.get("obs_id")})
    parts = [
        f"{len(shown)} unmerged change(s) (rev {shown[0]['revision']}..{shown[-1]['revision']}, base rev {loaded_rev})",
        "Operations: " + ", ".join(f"{k.replace('event_', '')}: {n}" for k, n in sorted(counts.items())),
        *(f"Observations: {', '.join(obs_ids)}" for _ in (() if not obs_ids else (1,))),
        *(f"Ignored {corrupted} incomplete trailing journal line(s)" for _ in (() if not corrupted else (1,))),
        *("WARNING: project file on disk was modified outside BORIS" for _ in (() if not external_mod else (1,))),
    ]
    return RecoveryPlan(pid, project_path, loaded_rev, pending, external_mod, corrupted, "; ".join(parts))


def apply_recovery(pj: dict[str, Any], plan: RecoveryPlan) -> int:
    """Idempotently replay pending journal records onto pj in ascending revision order."""
    if plan.external_modification or not plan.records:
        return plan.loaded_revision
    applied = plan.loaded_revision
    for rec in plan.records:
        if (rev := int(rec["revision"])) <= applied:
            continue
        kind, obs_id, delta = rec["kind"], rec.get("obs_id", ""), rec.get("delta", {})
        if kind == "metadata":
            top_level = delta.get("top_level", {})
            for key in [k for k in pj if k != cfg.OBSERVATIONS and k not in top_level]:
                del pj[key]
            pj.update({k: copy.deepcopy(v) for k, v in top_level.items()})
            old_obs, obs_meta = pj.get(cfg.OBSERVATIONS, {}), delta.get("observations_meta", {})
            new_ev, renamed = delta.get("new_obs_events", {}), delta.get("renamed_obs", {})
            pj[cfg.OBSERVATIONS] = {
                oid: {
                    **copy.deepcopy(obs_meta[oid]),
                    cfg.EVENTS: (
                        copy.deepcopy(new_ev[oid]) if oid in new_ev
                        else old_obs[renamed[oid]].get(cfg.EVENTS, []) if oid in renamed and renamed[oid] in old_obs
                        else old_obs.get(oid, {}).get(cfg.EVENTS, [])
                    ),
                }
                for oid in delta.get("obs_order", list(obs_meta))
            }
        elif obs_id in pj.get(cfg.OBSERVATIONS, {}):
            events = pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]
            if kind == "event_insert":
                for idx, row in zip(delta["indices"], delta["rows"]):
                    events.insert(idx, copy.deepcopy(row))
            elif kind == "event_delete":
                for idx in reversed(delta["indices"]):
                    if 0 <= idx < len(events):
                        events.pop(idx)
            elif kind == "event_replace":
                for idx, row in zip(delta["indices"], delta["rows"]):
                    events[idx] = copy.deepcopy(row)
            elif kind == "event_move":
                events.pop(delta["old_index"])
                events.insert(delta["new_index"], copy.deepcopy(delta["row"]))
            elif kind == "event_sort":
                events[:] = [events[i] for i in delta["order"]]
            elif kind == "event_reset":
                events[:] = [copy.deepcopy(row) for row in delta["events"]]
        applied = rev
    return applied


def _change_to_journal_record(store: event_store_mod.EventStore, change: event_store_mod.EventChange) -> tuple[str, dict[str, Any]]:
    k = change.kind
    if k in ("insert", "replace"):
        return f"event_{k}", {"indices": list(change.indices), "rows": [list(r) for r in change.new_rows]}
    if k == "delete":
        return "event_delete", {"indices": list(change.indices)}
    if k == "move":
        return "event_move", {"old_index": change.indices[0], "new_index": change.indices[1], "row": list(change.new_rows[0])}
    if k == "sort":
        return "event_sort", {"order": list(change.order)}
    return "event_reset", {"events": [list(r) for r in store.events]}


class ProjectSaveCoordinator(QObject):
    """Per-window revision tracker, debounced autosave scheduler, and serialized background QSaveFile worker."""

    save_completed = Signal(str, int, bool)
    save_failed = Signal(str, int, str, bool, int)
    save_state_changed = Signal(str, float)

    def __init__(self, window: Any, *, idle_ms: int = DEFAULT_AUTOSAVE_IDLE_MS, max_delay_ms: int = DEFAULT_AUTOSAVE_MAX_MS) -> None:
        super().__init__(window if isinstance(window, QObject) else None)
        self._window_ref, self.journal = weakref.ref(window), ProjectJournalWriter()
        self.current_revision = self.saved_revision = self.base_revision = self.bind_generation = 0
        self.save_state: str = "idle"
        self.last_saved_ts: float = 0.0
        self.clean_undo_revision: int | None = None
        self.project_id, self.project_path, self.base_file_sha256 = f"unsaved_{uuid.uuid4().hex[:16]}", "", None
        self.idle_ms, self.max_delay_ms = idle_ms, max_delay_ms
        self.save_file_cls: type[QSaveFile] = QSaveFile
        self.after_commit_hook: Callable[[int], None] | None = None
        self._cond, self._pending_jobs, self._completed = threading.Condition(), deque(), deque()
        self._in_flight, self._stopping, self._worker_thread, self._last_error = 0, False, None, None
        self._attached_store: event_store_mod.EventStore | None = None
        self._attached_listener: event_store_mod.EventListener | None = None
        self._tracked_stores: weakref.WeakKeyDictionary[event_store_mod.EventStore, event_store_mod.EventListener] = weakref.WeakKeyDictionary()
        self._idle_timer, self._max_timer = QTimer(self), QTimer(self)
        for timer in (self._idle_timer, self._max_timer):
            timer.setSingleShot(True)
            timer.timeout.connect(self._on_autosave_timeout)
        self.save_completed.connect(self._apply_completed_results, Qt.ConnectionType.QueuedConnection)
        self.save_failed.connect(self._on_save_failed, Qt.ConnectionType.QueuedConnection)
        if isinstance(window, QObject):
            window.destroyed.connect(self.shutdown)

    @property
    def has_in_flight_save(self) -> bool:
        with self._cond:
            return self._in_flight > 0

    def _emit_save_state(self, state: str, ts: float | None = None) -> None:
        self.save_state = state
        if ts is not None:
            self.last_saved_ts = ts
        with contextlib.suppress(RuntimeError):
            self.save_state_changed.emit(state, self.last_saved_ts)

    def is_display_clean(self, win: Any = None) -> bool:
        w = self._window_ref() if win is None else win
        if w is None or not getattr(w, "project", False):
            return True
        if not getattr(w, "projectChanged", False):
            return True
        stack = getattr(w, "undo_stack", None)
        return bool(
            not getattr(w, "_undo_external_dirty", False)
            and not self.has_in_flight_save
            and self.clean_undo_revision is not None
            and self.clean_undo_revision == self.current_revision
            and stack is not None
            and stack.isClean()
        )

    def sync_undo_clean(self, is_clean: bool) -> None:
        win = self._window_ref()
        if win is None or not getattr(win, "project", False):
            return
        if is_clean and not getattr(win, "_undo_external_dirty", False) and not self.has_in_flight_save:
            self.clean_undo_revision = self.current_revision
            self._emit_save_state("saved")
        else:
            self.clean_undo_revision = None
            if not self.has_in_flight_save and getattr(win, "projectChanged", False):
                self._emit_save_state("unsaved")

    def bind_project(
        self,
        project_path: str,
        pj: dict[str, Any] | None,
        *,
        recovered_revision: int | None = None,
        loaded_revision: int | None = None,
        project_changed: bool | None = None,
    ) -> None:
        self._stop_autosave_timers()
        self.detach_all_stores()
        self.bind_generation += 1
        self.project_path = project_path or ""
        self.project_id = project_id_for_path(project_path) if project_path else f"unsaved_{uuid.uuid4().hex[:16]}"
        self.base_file_sha256 = sha256_file(project_path) if project_path else None
        if loaded_revision is not None:
            base_rev = loaded_revision
        elif project_path and self.base_file_sha256:
            meta = _read_meta(self.journal.meta_path(self.project_id))
            base_rev = int(meta["by_sha256"][self.base_file_sha256]) if meta and self.base_file_sha256 in meta.get("by_sha256", {}) else 0
        else:
            base_rev = 0
        self.base_revision = self.saved_revision = base_rev
        self.current_revision = recovered_revision if recovered_revision is not None else base_rev
        self._last_error = None
        is_recovered = recovered_revision is not None and recovered_revision > base_rev
        self.clean_undo_revision = None if is_recovered else self.current_revision
        self.journal.configure(self.project_id, self.project_path, base_revision=base_rev, base_sha256=self.base_file_sha256, pj=pj)
        win = self._window_ref()
        is_dirty = bool(project_changed) if project_changed is not None else bool(win and getattr(win, "projectChanged", False))
        if win is not None and not getattr(win, "project", False) and not self.project_path:
            self._emit_save_state("idle", 0.0)
        elif is_recovered or is_dirty:
            self._emit_save_state("unsaved", 0.0)
            if is_recovered:
                self.schedule_autosave()
        elif self.project_path:
            self._emit_save_state("saved", 0.0)
        else:
            self._emit_save_state("idle", 0.0)

    def _make_listener(self, store: event_store_mod.EventStore, obs_id: str) -> event_store_mod.EventListener:
        store_ref = weakref.ref(store)

        def _listener(change: event_store_mod.EventChange) -> None:
            if (cur := store_ref()) is None:
                return
            self.current_revision += 1
            self.clean_undo_revision = None
            kind, delta = _change_to_journal_record(cur, change)
            self.journal.append(self.current_revision, kind, delta, obs_id=obs_id)
            if (win := self._window_ref()) is not None and getattr(win, "project", False):
                win.projectChanged = True
                if not self.has_in_flight_save:
                    self._emit_save_state("unsaved")
            self.schedule_autosave()

        return _listener

    def attach_event_store(self, store: event_store_mod.EventStore, obs_id: str) -> None:
        if self._attached_store is store:
            return
        self.detach_event_store()
        listener = self._make_listener(store, obs_id)
        store.add_listener(listener)
        self._attached_store, self._attached_listener = store, listener

    def track_store(self, store: event_store_mod.EventStore, obs_id: str) -> None:
        if store is self._attached_store or store in self._tracked_stores:
            return
        listener = self._make_listener(store, obs_id)
        store.add_listener(listener)
        self._tracked_stores[store] = listener

    def detach_event_store(self) -> None:
        if self._attached_store is not None and self._attached_listener is not None:
            self._attached_store.remove_listener(self._attached_listener)
        self._attached_store = self._attached_listener = None

    def detach_all_stores(self) -> None:
        self.detach_event_store()
        for store, listener in list(self._tracked_stores.items()):
            store.remove_listener(listener)
        self._tracked_stores.clear()

    def discard_unsaved(self) -> None:
        self._stop_autosave_timers()
        self.clean_undo_revision = None
        if self.project_path:
            self.journal.discard_journal(self.project_id, self.project_path, sha256_file(self.project_path))
        with self._cond:
            if self._in_flight == 0:
                self._last_error = None
        self._emit_save_state("saved" if self.project_path else "idle")

    def record_metadata_change(self, pj: dict[str, Any]) -> int:
        self.current_revision += 1
        self.clean_undo_revision = None
        self.journal.append(self.current_revision, "metadata", self.journal.build_metadata_delta(pj))
        self._emit_save_state("unsaved")
        self.schedule_autosave()
        return self.current_revision

    def _autosave_eligible(self, win: Any, *, require_dirty: bool = False) -> bool:
        return (
            win is not None and bool(self.project_path) and not sync_save_enabled()
            and bool(getattr(win, "project", False)) and bool(getattr(win, "config_param", {}).get("autosave_enabled", True))
            and (not require_dirty or (bool(getattr(win, "projectFileName", "")) and bool(getattr(win, "projectChanged", False))))
        )

    def schedule_autosave(self) -> None:
        if not self._autosave_eligible(self._window_ref()):
            return
        self._idle_timer.start(self.idle_ms)
        if not self._max_timer.isActive():
            self._max_timer.start(self.max_delay_ms)

    def _stop_autosave_timers(self) -> None:
        for timer in (self._idle_timer, self._max_timer):
            with contextlib.suppress(RuntimeError):
                timer.stop()

    def _on_autosave_timeout(self) -> None:
        self._stop_autosave_timers()
        if self._autosave_eligible(win := self._window_ref(), require_dirty=True):
            win.save_project_json(win.projectFileName, is_autosave=True)

    def save_project(
        self, target_path: str, pj: dict[str, Any], indentation: int | None, *, is_autosave: bool = False, wait: bool = False
    ) -> int:
        """Serialize immutable payload on GUI thread and commit via sync or background atomic QSaveFile."""
        payload_bytes, compress_gz = serialize_project_bytes(pj, indentation), target_path.endswith(".boris.gz")
        if sync_save_enabled():
            file_bytes = gzip.compress(payload_bytes, compresslevel=9) if compress_gz else payload_bytes
            atomic_write_qsavefile(target_path, file_bytes, save_file_cls=self.save_file_cls)
            self.project_path, self.project_id = target_path, project_id_for_path(target_path)
            self.base_file_sha256, self.saved_revision = sha256_bytes(file_bytes), self.current_revision
            self.clean_undo_revision = self.current_revision
            self._stop_autosave_timers()
            if (win := self._window_ref()) is not None:
                win.projectChanged = False
                event_undo.mark_undo_clean(win)
                menu_options.update_windows_title(win)
            self._emit_save_state("saved", time.time())
            return 0
        new_pid = project_id_for_path(target_path)
        is_rekey = bool(self.project_path and target_path != self.project_path) or not self.project_path
        if is_rekey:
            ok, err = self.flush_and_wait()
            if not ok:
                raise OSError(err)
        snap_rev = self.current_revision
        job = (
            target_path, payload_bytes, compress_gz, snap_rev, is_autosave, new_pid,
            snap_rev if is_rekey else self.base_revision, None if is_rekey else self.base_file_sha256,
            self.project_id if (is_rekey and self.project_id != new_pid) else None, self.bind_generation,
        )
        with self._cond:
            if is_autosave:
                kept = deque(j for j in self._pending_jobs if not (j[4] and j[0] == target_path))
                self._in_flight -= len(self._pending_jobs) - len(kept)
                self._pending_jobs = kept
            self._pending_jobs.append(job)
            self._in_flight += 1
            self._last_error = None
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._stopping = False
                self._worker_thread = threading.Thread(target=self._worker_loop, name="boris-project-save", daemon=True)
                self._worker_thread.start()
            self._cond.notify()
        self._emit_save_state("saving")
        if wait or is_rekey:
            ok, err = self.flush_and_wait(rekey_target=target_path if is_rekey else None)
            if not ok:
                err_cls = self._last_error[3] if (self._last_error and self._last_error[4] == self.bind_generation) else OSError
                raise err_cls(err)
            if is_rekey:
                old_pid = self.project_id
                self.project_path, self.project_id, self.base_revision = target_path, new_pid, snap_rev
                self._apply_completed_results(expected_target=target_path)
                if old_pid and old_pid != new_pid:
                    self.journal.retire_source_after_rekey(old_pid, snap_rev)
                self.journal.configure(new_pid, target_path, base_revision=snap_rev, base_sha256=self.base_file_sha256, pj=pj)
        return 0

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending_jobs and not self._stopping:
                    self._cond.wait()
                if not self._pending_jobs and self._stopping:
                    return
                job = self._pending_jobs.popleft()
            self._execute_job(job)

    def _finish_job(
        self, *, completed: tuple[str, int, str, bool, int] | None = None, error: tuple[str, int, str, type[BaseException], int] | None = None
    ) -> None:
        with self._cond:
            if completed is not None:
                self._completed.append(completed)
            if error is not None and error[4] == self.bind_generation:
                self._last_error = error
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify_all()

    def _execute_job(self, job: tuple[Any, ...]) -> None:
        target_path, payload_bytes, compress_gz, snap_rev, is_autosave, pid, base_rev, base_sha, rekey_from_id, job_gen = job
        precommit_rollback: tuple[Path | None, str | None] | None = None
        committed = False
        try:
            file_bytes = gzip.compress(payload_bytes, compresslevel=9) if compress_gz else payload_bytes
            digest = sha256_bytes(file_bytes)
            precommit_rollback = self.journal.record_precommit_hash(pid, target_path, digest, snap_rev, base_rev, base_sha, rekey_from_id=rekey_from_id)
            atomic_write_qsavefile(target_path, file_bytes, save_file_cls=self.save_file_cls)
            committed = True
            if self.after_commit_hook is not None:
                self.after_commit_hook(snap_rev)
            self.journal.finalize_commit(pid, target_path, digest, snap_rev, rekey_from_id=rekey_from_id)
            self._finish_job(completed=(target_path, snap_rev, digest, is_autosave, job_gen))
            self.save_completed.emit(target_path, snap_rev, is_autosave)
        except Exception as exc:  # noqa: BLE001
            if not committed and precommit_rollback is not None:
                try:
                    self.journal.rollback_precommit_dest(pid, precommit_rollback)
                except OSError as rb_exc:
                    logger.warning("Pre-commit rollback failed for %s: %s", target_path, rb_exc)
            logger.error("Background project save failed for %s: %s", target_path, exc)
            self._finish_job(error=(target_path, snap_rev, str(exc), type(exc), job_gen))
            self.save_failed.emit(target_path, snap_rev, str(exc), is_autosave, job_gen)

    def _apply_completed_results(self, *_args: Any, expected_target: str | None = None) -> None:
        want_target = self.project_path if expected_target is None else expected_target
        with self._cond:
            drained = list(self._completed)
            self._completed.clear()
        matched = [item for item in drained if item[4] == self.bind_generation and item[0] == want_target]
        if not matched:
            return
        for _target_path, snap_rev, digest, _is_autosave, _job_gen in matched:
            self.saved_revision = max(self.saved_revision, snap_rev)
            self.base_file_sha256 = digest
        if (win := self._window_ref()) is None:
            return
        if self.saved_revision == self.current_revision and not self.has_in_flight_save:
            self._stop_autosave_timers()
            self.clean_undo_revision = self.current_revision
            win.projectChanged = False
            event_undo.mark_undo_clean(win)
            self._emit_save_state("saved", time.time())
        else:
            win.projectChanged = True
            self._emit_save_state("unsaved")
            self.schedule_autosave()
        if getattr(win, "project", False) and getattr(win, "pj", None):
            menu_options.update_windows_title(win)

    def _on_save_failed(self, target_path: str, _snapshot_revision: int, error_msg: str, is_autosave: bool, job_gen: int) -> None:
        if job_gen != self.bind_generation or (win := self._window_ref()) is None:
            return
        self._emit_save_state("failed")
        if is_autosave and hasattr(win, "statusbar"):
            win.statusbar.showMessage(f"Autosave failed: {error_msg}", 5000)
        elif not is_autosave:
            QMessageBox.critical(None, cfg.programName, f"Error saving the project file: {error_msg}", QMessageBox.StandardButton.Ok)
        logger.warning("Project save failed (%s): %s", target_path, error_msg)

    def flush_and_wait(self, timeout_s: float = 30.0, *, rekey_target: str | None = None) -> tuple[bool, str]:
        """Synchronously wait for all queued/in-flight saves and journal appends to commit."""
        deadline = time.monotonic() + timeout_s
        with self._cond:
            while self._in_flight > 0:
                if (remaining := deadline - time.monotonic()) <= 0:
                    return False, "Timed out waiting for background project save"
                self._cond.wait(timeout=remaining)
            err = self._last_error if (self._last_error and self._last_error[4] == self.bind_generation) else None
        if rekey_target is None:
            self._apply_completed_results()
        if not self.journal.wait_acknowledged(timeout_s=max(0.1, deadline - time.monotonic())):
            return False, self.journal.last_io_error or "Timed out waiting for journal acknowledgment"
        return (False, err[2]) if err is not None else (True, "")

    def shutdown(self) -> None:
        """Flush in-flight saves, stop timers, detach stores, and exit background worker cleanly."""
        self._stop_autosave_timers()
        self.detach_all_stores()
        self.flush_and_wait()
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            thread = self._worker_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self.journal.close()
