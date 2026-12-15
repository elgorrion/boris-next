# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Compact delta-based QUndoStack undo/redo and macro support for EventStore."""

from __future__ import annotations

import weakref
from array import array
from collections import deque
from collections.abc import Sequence
from contextlib import contextmanager, suppress
from typing import Any

from PySide6.QtGui import QAction, QKeySequence, QUndoCommand, QUndoStack

from . import config as cfg
from . import event_store as event_store_mod
from . import menu_options

DEFAULT_UNDO_LIMIT = 1000
DeltaRow = tuple[int, list[Any]]


def has_undo_stack(window: Any) -> bool:
    return isinstance(getattr(window, "undo_stack", None), QUndoStack)


def _apply_delta(store: event_store_mod.EventStore, to_remove: tuple[DeltaRow, ...], to_insert: tuple[DeltaRow, ...]) -> None:
    if not to_remove and not to_insert:
        return
    if len(to_remove) == len(store.events) and to_remove and to_remove[0][0] == 0 and to_remove[-1][0] == len(store.events) - 1:
        store.replace_all([row[:] for _, row in to_insert])
        return
    if 1 <= len(to_remove) <= 64 and len(to_remove) == len(to_insert) and all(r[0] == i[0] for r, i in zip(to_remove, to_insert)):
        for idx, row in to_insert:
            store.replace(idx, row[:])
        return
    if len(to_remove) <= 64 and len(to_insert) <= 64:
        if to_remove:
            store.delete_indices([idx for idx, _ in to_remove])
        for idx, row in to_insert:
            store.insert(row[:], index=idx)
        return
    if not to_insert:
        store.delete_indices([idx for idx, _ in to_remove])
        return
    remove_set = {idx for idx, _ in to_remove}
    remaining = [row for i, row in enumerate(store.events) if i not in remove_set] if remove_set else store.events
    if not remaining:
        store.replace_all([row[:] for _, row in to_insert])
        return
    rem_it, ins_pos, ins_len, merged = iter(remaining), 0, len(to_insert), []
    for out_i in range(len(remaining) + ins_len):
        if ins_pos < ins_len and to_insert[ins_pos][0] == out_i:
            merged.append(to_insert[ins_pos][1][:])
            ins_pos += 1
        else:
            merged.append(next(rem_it))
    store.replace_all(merged)


def _resolve_store(window_ref: weakref.ReferenceType[Any], obs_id: str) -> event_store_mod.EventStore | None:
    win = window_ref()
    if win is None or getattr(win, "observationId", "") != obs_id or obs_id not in getattr(win, "pj", {}).get(cfg.OBSERVATIONS, {}):
        return None
    return event_store_mod.for_window(win, obs_id)


class EventDeltaCommand(QUndoCommand):
    """Compact delta command storing removed/inserted (index, row) tuples or a 32-bit permutation."""

    __slots__ = ("_applied", "_inserted", "_obs_id", "_order", "_removed", "_window_ref")

    def __init__(
        self,
        window: Any,
        obs_id: str,
        removed: Sequence[DeltaRow],
        inserted: Sequence[DeltaRow],
        description: str,
        *,
        applied: bool = True,
        order: Sequence[int] | None = None,
    ) -> None:
        super().__init__(description)
        self._window_ref, self._obs_id, self._applied = weakref.ref(window), obs_id, applied
        self._order = None if order is None else (order if isinstance(order, array) else array("I", order))
        self._removed = () if self._order is not None else tuple((idx, row[:]) for idx, row in removed)
        self._inserted = () if self._order is not None else tuple((idx, row[:]) for idx, row in inserted)

    def undo(self) -> None:
        if (store := _resolve_store(self._window_ref, self._obs_id)) is not None:
            if self._order is not None:
                store.apply_permutation(self._order, inverse=True)
            else:
                _apply_delta(store, self._inserted, self._removed)

    def redo(self) -> None:
        if self._applied:
            self._applied = False
            return
        if (store := _resolve_store(self._window_ref, self._obs_id)) is not None:
            if self._order is not None:
                store.apply_permutation(self._order, inverse=False)
            else:
                _apply_delta(store, self._removed, self._inserted)


def init_undo_stack(window: Any) -> QUndoStack:
    """Attach a per-window QUndoStack and wire actionUndo / actionRedo + clean state."""
    stack = QUndoStack(window)
    stack.setUndoLimit(max(DEFAULT_UNDO_LIMIT, cfg.MAX_UNDO_QUEUE))
    window.undo_stack = stack
    window._undo_external_dirty = False
    window._undo_recording_depth = 0
    if hasattr(window, "actionUndo"):
        window.actionUndo.setShortcut(QKeySequence("Ctrl+Z"))
        window.actionUndo.setEnabled(False)
    if not hasattr(window, "actionRedo"):
        action_redo = QAction("Redo", window)
        action_redo.setObjectName("actionRedo")
        action_redo.setEnabled(False)
        action_redo.setShortcuts([QKeySequence("Ctrl+Shift+Z"), QKeySequence("Ctrl+Y")])
        window.actionRedo = action_redo
        target_menu = getattr(window, "menuEdit", None) or getattr(window, "menuObservations", None)
        if target_menu is not None:
            actions = target_menu.actions()
            try:
                idx = actions.index(window.actionUndo)
                target_menu.insertAction(actions[idx + 1] if idx + 1 < len(actions) else None, action_redo)
            except (AttributeError, ValueError):
                target_menu.addAction(action_redo)
    win_ref = weakref.ref(window)

    def _sync_action(attr: str, label: str, *, enabled: bool | None = None, text: str | None = None) -> None:
        if (win := win_ref()) is None or not hasattr(win, attr):
            return
        with suppress(RuntimeError):
            act = getattr(win, attr)
            if enabled is not None:
                act.setEnabled(enabled)
                if not enabled:
                    act.setText(label)
            if text is not None:
                act.setText(f"{label} {text}" if text else label)

    def _sync_clean(is_clean: bool) -> None:
        if (win := win_ref()) is None:
            return
        with suppress(RuntimeError):
            pers = getattr(win, "persistence", None)
            rev_dirty = pers is not None and (pers.has_in_flight_save or pers.saved_revision != pers.current_revision)
            win.projectChanged = bool(getattr(win, "_undo_external_dirty", False) or not is_clean or rev_dirty)
            if pers is not None and hasattr(pers, "sync_undo_clean"):
                pers.sync_undo_clean(is_clean)
            if getattr(win, "project", False) and getattr(win, "pj", None):
                menu_options.update_windows_title(win)

    stack.canUndoChanged.connect(lambda flag: _sync_action("actionUndo", "Undo", enabled=flag))
    stack.canRedoChanged.connect(lambda flag: _sync_action("actionRedo", "Redo", enabled=flag))
    stack.undoTextChanged.connect(lambda txt: _sync_action("actionUndo", "Undo", text=txt))
    stack.redoTextChanged.connect(lambda txt: _sync_action("actionRedo", "Redo", text=txt))
    stack.cleanChanged.connect(_sync_clean)
    return stack


def reset_undo_stack(window: Any) -> None:
    window._undo_external_dirty = bool(getattr(window, "projectChanged", False))
    if isinstance(stack := getattr(window, "undo_stack", None), QUndoStack):
        stack.clear()
        stack.setClean()
    for attr in ("undo_queue", "undo_description"):
        if isinstance(q := getattr(window, attr, None), deque):
            q.clear()


def _rewrite_row_identities(row: list[Any], bmap: dict[str, str], smap: dict[str, str]) -> None:
    if smap and len(row) > cfg.EVENT_SUBJECT_FIELD_IDX and row[cfg.EVENT_SUBJECT_FIELD_IDX] in smap:
        row[cfg.EVENT_SUBJECT_FIELD_IDX] = smap[row[cfg.EVENT_SUBJECT_FIELD_IDX]]
    if bmap and len(row) > cfg.EVENT_BEHAVIOR_FIELD_IDX and row[cfg.EVENT_BEHAVIOR_FIELD_IDX] in bmap:
        row[cfg.EVENT_BEHAVIOR_FIELD_IDX] = bmap[row[cfg.EVENT_BEHAVIOR_FIELD_IDX]]


def _rewrite_command_identities(cmd: QUndoCommand, bmap: dict[str, str], smap: dict[str, str]) -> int:
    rewritten = 0
    if isinstance(cmd, EventDeltaCommand):
        for _, row in cmd._removed:
            _rewrite_row_identities(row, bmap, smap)
        for _, row in cmd._inserted:
            _rewrite_row_identities(row, bmap, smap)
        rewritten += 1
    for i in range(cmd.childCount()):
        if (child := cmd.child(i)) is not None:
            rewritten += _rewrite_command_identities(child, bmap, smap)
    return rewritten


def rewrite_identities(
    window: Any,
    behavior_renames: dict[str, str] | None = None,
    subject_renames: dict[str, str] | None = None,
) -> int:
    """Rewrite stored behavior and subject names inside existing undo commands after project renames."""
    bmap = {old: new for old, new in (behavior_renames or {}).items() if old and new and old != new}
    smap = {old: new for old, new in (subject_renames or {}).items() if old and new and old != new}
    if not bmap and not smap:
        return 0
    rewritten = 0
    if isinstance(stack := getattr(window, "undo_stack", None), QUndoStack):
        for i in range(stack.count()):
            if (cmd := stack.command(i)) is not None:
                rewritten += _rewrite_command_identities(cmd, bmap, smap)
    if isinstance(legacy_q := getattr(window, "undo_queue", None), deque):
        for snapshot in legacy_q:
            for row in snapshot:
                _rewrite_row_identities(row, bmap, smap)
    return rewritten


def mark_undo_clean(window: Any) -> None:
    window._undo_external_dirty = False
    if isinstance(stack := getattr(window, "undo_stack", None), QUndoStack):
        stack.setClean()


def mark_external_dirty(window: Any) -> None:
    window._undo_external_dirty = True
    window.projectChanged = True


def mark_undoable_change(window: Any) -> None:
    depth = getattr(window, "_undo_recording_depth", 0)
    window._undo_recording_depth = depth + 1
    try:
        window.project_changed()
    finally:
        window._undo_recording_depth = depth


def push_delta(window: Any, description: str, *, removed: Sequence[DeltaRow] = (), inserted: Sequence[DeltaRow] = ()) -> bool:
    if not isinstance(stack := getattr(window, "undo_stack", None), QUndoStack) or (not removed and not inserted):
        return False
    stack.push(EventDeltaCommand(window, window.observationId, removed, inserted, description, applied=True))
    return True


def _delta_from_change(change: event_store_mod.EventChange) -> tuple[tuple[DeltaRow, ...], tuple[DeltaRow, ...]] | None:
    if change.kind == "insert":
        return (), tuple(sorted((idx, row[:]) for idx, row in zip(change.indices, change.new_rows)))
    if change.kind == "replace":
        return (
            tuple((idx, row[:]) for idx, row in zip(change.indices, change.old_rows)),
            tuple((idx, row[:]) for idx, row in zip(change.indices, change.new_rows)),
        )
    if change.kind == "move":
        return ((change.indices[0], change.old_rows[0][:]),), ((change.indices[1], change.new_rows[0][:]),)
    if change.kind == "delete":
        return tuple((idx, row[:]) for idx, row in zip(change.indices, change.old_rows)), ()
    if change.kind == "reset" and (change.old_rows or change.new_rows):
        return tuple((i, r[:]) for i, r in enumerate(change.old_rows)), tuple((i, r[:]) for i, r in enumerate(change.new_rows))
    return None


@contextmanager
def capture_deltas(window: Any, store: event_store_mod.EventStore, description: str):
    aborted = [False]

    def _abort() -> None:
        aborted[0] = True

    if not isinstance(stack := getattr(window, "undo_stack", None), QUndoStack):
        yield _abort
        return
    orig_obs_id, orig_pj = getattr(window, "observationId", ""), getattr(window, "pj", None)
    ops: list[tuple[str, Any]] = []
    had_reset = False

    def _on_change(change: event_store_mod.EventChange) -> None:
        nonlocal had_reset
        if change.kind == "sort" and change.order:
            ops.append(("reorder", change.order))
        elif (delta := _delta_from_change(change)) is not None:
            ops.append(("delta", delta))
        else:
            had_reset = True

    store.add_listener(_on_change)
    depth = getattr(window, "_undo_recording_depth", 0)
    window._undo_recording_depth = depth + 1
    try:
        yield _abort
    finally:
        window._undo_recording_depth = depth
        store.remove_listener(_on_change)
        switched = getattr(window, "observationId", "") != orig_obs_id or getattr(window, "pj", None) is not orig_pj
        if aborted[0] or switched:
            for kind, payload in reversed(ops):
                if kind == "reorder":
                    store.apply_permutation(payload, inverse=True)
                else:
                    _apply_delta(store, tuple(payload[1]), tuple(payload[0]))
        elif ops and not had_reset:
            obs_id = orig_obs_id

            def _make_cmd(kind: str, payload: Any) -> EventDeltaCommand:
                return (
                    EventDeltaCommand(window, obs_id, (), (), description, applied=True, order=payload)
                    if kind == "reorder"
                    else EventDeltaCommand(window, obs_id, *payload, description, applied=True)
                )

            if len(ops) == 1:
                stack.push(_make_cmd(*ops[0]))
            elif all(k == "delta" and len(p[0]) == 1 and len(p[1]) == 1 and p[0][0][0] == p[1][0][0] for k, p in ops):
                by_idx: dict[int, tuple[list[Any], list[Any]]] = {}
                for _, (r, i) in ops:
                    idx = r[0][0]
                    by_idx[idx] = (by_idx[idx][0], i[0][1]) if idx in by_idx else (r[0][1], i[0][1])
                items = sorted(by_idx.items())
                stack.push(EventDeltaCommand(window, obs_id, [(k, p[0]) for k, p in items], [(k, p[1]) for k, p in items], description))
            else:
                stack.beginMacro(description)
                for op in ops:
                    stack.push(_make_cmd(*op))
                stack.endMacro()
