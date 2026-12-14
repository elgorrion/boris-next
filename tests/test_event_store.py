"""Tests for EventStore mutation boundary, O(log N) indices, parity, and latency gates."""

from __future__ import annotations

import gc
import math
import random
import re
import time
from collections import deque
from decimal import Decimal as dec
from pathlib import Path

import pytest

from boris import config as cfg
from boris import core, event_operations, event_store, observation_operations, project_functions, write_event
from boris import utilities as util

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _legacy_active_states_ref(
    state_codes: list[str],
    events: list[list],
    subjects: dict[str, dict],
    time_: dec,
    include_modifiers: bool = False,
    obs_type: str = cfg.LIVE,
) -> dict[str, list[str]]:
    """Exact reference linear implementation aligned with master:boris/utilities.py:717-759."""
    if (isinstance(time_, dec) and time_.is_nan()) or (isinstance(time_, float) and math.isnan(time_)):
        return {idx: [] for idx in subjects}

    if obs_type in (cfg.IMAGES, cfg.VIEWER_IMAGES) and any(
        len(x) > cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_INDEX]
        and ((isinstance(x[0], float) and math.isnan(x[0])) or (isinstance(x[0], dec) and x[0].is_nan()))
        for x in events
    ):
        check_index = cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_INDEX]
    else:
        check_index = cfg.EVENT_TIME_FIELD_IDX

    if include_modifiers:
        current: dict[str, dict[tuple[str, str], bool]] = {subjects[idx]["name"]: {} for idx in subjects}
        for row in events:
            k = row[check_index]
            if (isinstance(k, dec) and k.is_nan()) or (isinstance(k, float) and math.isnan(k)):
                continue
            if k > time_:
                break
            if row[2] in state_codes:
                bm = (row[2], row[3])
                current[row[1]][bm] = not current[row[1]].get(bm, False)
        return {
            idx: [f"{bm[0]} ({bm[1]})" for bm, active in current[subjects[idx]["name"]].items() if active]
            for idx in subjects
        }

    current_plain: dict[str, dict[str, bool]] = {subjects[idx]["name"]: {b: False for b in state_codes} for idx in subjects}
    for row in events:
        k = row[check_index]
        if (isinstance(k, dec) and k.is_nan()) or (isinstance(k, float) and math.isnan(k)):
            continue
        if k > time_:
            break
        if row[2] in state_codes:
            current_plain[row[1]][row[2]] = not current_plain[row[1]][row[2]]
    return {idx: [b for b in state_codes if current_plain[subjects[idx]["name"]][b]] for idx in subjects}


def _legacy_cursor_row_ref(
    events: list[list],
    obs_type: str,
    ct: dec,
    tracking_cursor_above_event: bool,
) -> int | None:
    """Exact reference linear implementation of MainWindow.get_events_current_row."""
    if not events:
        return None
    if ct.is_nan():
        return -1
    if obs_type == cfg.IMAGES and any(isinstance(ev[0], dec) and ev[0].is_nan() for ev in events):
        return None
    if ct >= events[-1][0]:
        return len(events)
    for idx in range(len(events) - 1):
        if events[idx][0] <= ct and events[idx + 1][0] > ct:
            return idx if tracking_cursor_above_event else idx + 1
    return -1


def _legacy_has_duplicate_ref(
    events: list[list],
    obs_type: str,
    position: dec | int,
    subject: str,
    code: str,
) -> bool:
    """Exact reference linear implementation of MainWindow.checkSameEvent."""
    pos_idx = cfg.PJ_OBS_FIELDS[obs_type][cfg.IMAGE_INDEX if obs_type == cfg.IMAGES else cfg.TIME]
    return (position, subject, code) in ((row[pos_idx], row[1], row[2]) for row in events)


def _p95(samples_ms: list[float]) -> float:
    ordered = sorted(samples_ms)
    idx = (len(ordered) - 1) * 0.95
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


def test_event_store_crud_identity_and_listeners():
    events = [
        [dec("1.000"), "Alice", "Walk", "fast", "c1"],
        [dec("3.000"), "Bob", "Call", "", "c2"],
    ]
    store = event_store.EventStore(events, cfg.LIVE)
    changes: list[event_store.EventChange] = []
    store.add_listener(changes.append)

    assert store.events is events
    assert type(store.events) is list
    assert event_store.lookup_store(events) is store

    # Sorted insert in middle
    row_mid = [dec("2.000"), "Alice", "Walk", "fast", "stop"]
    idx = store.insert(row_mid, keep_sorted=True)
    assert idx == 1
    assert store.events[1] is row_mid
    assert changes[-1] == event_store.EventChange("insert", (1,), (), (row_mid,))

    # Unsorted insert_many with keep_sorted=True returns exact final index per input item
    r_late = [dec("5.000"), "Bob", "Walk", "slow", ""]
    r_early = [dec("0.500"), "Alice", "Call", "", ""]
    indices = store.insert_many([r_late, r_early], keep_sorted=True)
    assert store.events[indices[0]] is r_late
    assert store.events[indices[1]] is r_early
    assert [r[0] for r in store.events] == [dec("0.500"), dec("1.000"), dec("2.000"), dec("3.000"), dec("5.000")]

    # Replace in place (comment only -> stays at index 2, kind="replace")
    edited_same = [dec("2.000"), "Alice", "Walk", "fast", "updated"]
    new_idx = store.replace(2, edited_same, keep_sorted=True)
    assert new_idx == 2
    assert changes[-1].kind == "replace"
    assert changes[-1].indices == (2,)

    # Replace moving row when timestamp changes -> kind="move"
    moved = [dec("4.000"), "Alice", "Walk", "fast", "moved"]
    new_idx = store.replace(2, moved, keep_sorted=True)
    assert new_idx == 3
    assert store.events[3] is moved
    assert changes[-1].kind == "move"
    assert changes[-1].indices == (2, 3)

    # delete_indices returns ascending (index, row) tuples and preserves list identity
    removed = store.delete_indices([3, 0, 3])
    assert [i for i, _ in removed] == [0, 3]
    assert removed[0][1] is r_early
    assert removed[1][1] is moved
    assert store.events is events
    assert changes[-1].kind == "delete"
    assert changes[-1].indices == (0, 3)

    # replace_all preserves list identity
    replacement = [[dec("9.000"), "Bob", "Call", "", ""], [dec("1.000"), "Alice", "Call", "", ""]]
    store.replace_all(replacement, sort=True)
    assert store.events is events
    assert [r[0] for r in store.events] == [dec("1.000"), dec("9.000")]
    assert changes[-1].kind == "reset"

    # Listener removal and detach
    store.remove_listener(changes.append)
    prev_len = len(changes)
    store.sort()
    assert len(changes) == prev_len

    store.detach()
    assert event_store.lookup_store(events) is None


def test_event_store_large_insert_many_and_bulk_delete():
    events: list[list] = []
    store = event_store.EventStore(events, cfg.MEDIA)
    rows = [[dec(f"{(100 - i):.3f}"), "Alice", "Call", "", "", i] for i in range(100)]
    indices = store.insert_many(rows, keep_sorted=True)
    assert len(store.events) == 100
    for row, idx in zip(rows, indices):
        assert store.events[idx] is row
    assert [r[0] for r in store.events] == sorted(r[0] for r in rows)

    removed = store.delete_indices(range(0, 100, 2))
    assert len(removed) == 50
    assert [i for i, _ in removed] == list(range(0, 100, 2))
    assert len(store.events) == 50
    assert store.events is events

    with pytest.raises(IndexError):
        store.replace(999, [dec(1), "Alice", "Call", "", "", 0])
    with pytest.raises(IndexError):
        store.delete_indices([999])
    store.detach()


def test_event_store_images_sort_and_nan_queries():
    events = [
        [dec("NaN"), "Alice", "StateA", "m1", "", 20, "img20.jpg"],
        [dec("NaN"), "Alice", "StateA", "m1", "", 10, "img10.jpg"],
    ]
    store = event_store.EventStore(events, cfg.IMAGES)

    # Default sort() leaves IMAGES order untouched (upstream project_functions.py contract)
    store.sort()
    assert [r[5] for r in store.events] == [20, 10]

    # sort(by_image_index=True) sorts by image index
    store.sort(by_image_index=True)
    assert [r[5] for r in store.events] == [10, 20]

    # keep_sorted insert for IMAGES orders by IMAGE_INDEX
    store.insert([dec("NaN"), "Alice", "StateA", "m1", "", 15, "img15.jpg"], keep_sorted=True)
    assert [r[5] for r in store.events] == [10, 15, 20]

    subjects = {"0": {"name": "Alice"}}
    # Active state parity by image index (10 START, 15 STOP, 20 START)
    assert store.active_states_at(dec(10), state_codes=["StateA"], subjects=subjects) == {"0": ["StateA"]}
    assert store.active_states_at(dec(15), state_codes=["StateA"], subjects=subjects) == {"0": []}
    assert store.active_states_at(dec(20), state_codes=["StateA"], subjects=subjects, include_modifiers=True) == {
        "0": ["StateA (m1)"]
    }
    assert util.get_current_states_modifiers_by_subject(["StateA"], events, subjects, dec(20), include_modifiers=True) == {
        "0": ["StateA (m1)"]
    }

    # cursor_row returns None for IMAGES with NaN timestamps
    assert store.cursor_row(dec(15)) is None
    assert store.cursor_row(dec("NaN")) == -1
    assert store.has_duplicate(15, "Alice", "StateA") is True
    assert store.has_duplicate(16, "Alice", "StateA") is False
    assert store.has_duplicate(dec("NaN"), "Alice", "StateA") is False
    store.detach()


def test_event_store_equal_timestamp_modifier_order_and_images_finite_time():
    # Two state behaviors starting at the EXACT same timestamp must preserve first-appearance order
    events = [
        [dec("1.000"), "Alice", "Walk", "m2", ""],
        [dec("1.000"), "Alice", "Rest", "m1", ""],
        [dec("1.000"), "Alice", "Walk", "m1", ""],
        [dec("2.000"), "Alice", "Rest", "m1", ""],
        [dec("3.000"), "Alice", "Rest", "m1", ""],
    ]
    store = event_store.EventStore(events, cfg.LIVE)
    subjects = {"0": {"name": "Alice"}}
    expected = _legacy_active_states_ref(["Walk", "Rest"], events, subjects, dec("3.500"), include_modifiers=True)
    got = store.active_states_at(dec("3.500"), state_codes=["Walk", "Rest"], subjects=subjects, include_modifiers=True)
    assert got == expected == {"0": ["Walk (m2)", "Rest (m1)", "Walk (m1)"]}
    store.detach()

    # IMAGES with finite (non-monotonic EXIF) timestamps sorted by image index
    img_events = [
        [dec("10.000"), "Alice", "Walk", "", "", 1, "a.jpg"],
        [dec("5.000"), "Alice", "Rest", "", "", 2, "b.jpg"],
        [dec("20.000"), "Alice", "Walk", "", "", 3, "c.jpg"],
    ]
    img_store = event_store.EventStore(img_events, cfg.IMAGES)
    for q in (dec(0), dec(5), dec(10), dec(15), dec(25)):
        assert img_store.cursor_row(q, tracking_cursor_above_event=True) == _legacy_cursor_row_ref(img_events, cfg.IMAGES, q, True)
        assert img_store.cursor_row(q, tracking_cursor_above_event=False) == _legacy_cursor_row_ref(img_events, cfg.IMAGES, q, False)
        for inc_mod in (False, True):
            assert img_store.active_states_at(
                q, state_codes=["Walk", "Rest"], subjects=subjects, include_modifiers=inc_mod
            ) == _legacy_active_states_ref(["Walk", "Rest"], img_events, subjects, q, include_modifiers=inc_mod, obs_type=cfg.IMAGES)
    img_store.detach()


def test_event_store_external_mutation_guard_and_malformed_rows():
    events = [
        [dec("1.000"), "Alice", "Walk", "", ""],
        [dec("3.000"), "Alice", "Walk", "", ""],
    ]
    store = event_store.EventStore(events, cfg.LIVE)
    subjects = {"0": {"name": "Alice"}}
    assert store.active_states_at(dec("2.000"), state_codes=["Walk"], subjects=subjects) == {"0": ["Walk"]}
    assert store.has_duplicate(dec("3.000"), "Alice", "Walk") is True

    # Direct external mutation bypassing EventStore is detected automatically
    events.pop()
    assert store.has_duplicate(dec("3.000"), "Alice", "Walk") is False
    assert store.active_states_at(dec("4.000"), state_codes=["Walk"], subjects=subjects) == {"0": ["Walk"]}

    # External reverse + malformed trailing row still yields exact duplicate semantics
    events.append([dec("0.500"), "Bob", "Call", "", ""])
    events.append([])
    assert store.has_duplicate(dec("1.000"), "Alice", "Walk") is True
    store.detach()


def test_event_store_randomized_fuzz_parity():
    rng = random.Random(20261214)
    state_codes = ["Walk", "Rest", "Groom", "Forage"]
    point_codes = ["Call", "Jump"]
    all_codes = state_codes + point_codes
    modifiers = ["", "m1", "m2", "m1|a"]
    subjects_list = ["", "Alice", "Bob", "Carol"]
    subjects = {str(i): {"name": name} for i, name in enumerate(subjects_list)}

    for obs_type in (cfg.LIVE, cfg.MEDIA, cfg.IMAGES):
        events: list[list] = []
        store = event_store.EventStore(events, obs_type)
        use_nan_time = obs_type == cfg.IMAGES

        def make_row(step: int, _obs_type: str = obs_type, _use_nan: bool = use_nan_time) -> list:
            t_val = dec("NaN") if _use_nan else dec(rng.randint(-50, 300)) / dec(10)
            subj = rng.choice(subjects_list)
            code = rng.choice(all_codes)
            mod = rng.choice(modifiers)
            row = [t_val, subj, code, mod, f"c{step}"]
            if _obs_type == cfg.MEDIA:
                row.append(rng.choice([cfg.NA, step]))
            elif _obs_type == cfg.IMAGES:
                row.extend([rng.randint(1, 40), f"img{step}.jpg"])
            return row

        # Run 250 randomized mutations (inserts, replaces, deletes, unsorted appends, sorts)
        for step in range(250):
            op = rng.random()
            if op < 0.45 or not store.events:
                store.insert(make_row(step), keep_sorted=(rng.random() < 0.85))
            elif op < 0.65:
                batch = [make_row(step * 10 + j) for j in range(rng.randint(1, 5))]
                store.insert_many(batch, keep_sorted=(rng.random() < 0.85))
            elif op < 0.82:
                idx = rng.randrange(len(store.events))
                store.replace(idx, make_row(step), keep_sorted=(rng.random() < 0.85))
            elif op < 0.94:
                k = min(len(store.events), rng.randint(1, 4))
                victims = rng.sample(range(len(store.events)), k)
                store.delete_indices(victims)
            else:
                store.sort(by_image_index=(obs_type == cfg.IMAGES))

            if step % 10 != 0:
                continue

            # Query points: before first, exact event keys, midpoints, after last, NaN
            query_positions: list[dec] = [dec("-100.000"), dec("0.000"), dec("500.000"), dec("NaN")]
            if store.events:
                sample_rows = rng.sample(store.events, min(6, len(store.events)))
                for r in sample_rows:
                    pos = dec(r[5]) if obs_type == cfg.IMAGES else r[0]
                    query_positions.extend([pos - dec("0.050"), pos, pos + dec("0.050")])

            for q in query_positions:
                for inc_mod in (False, True):
                    expected = _legacy_active_states_ref(state_codes, events, subjects, q, include_modifiers=inc_mod, obs_type=obs_type)
                    got_store = store.active_states_at(q, state_codes=state_codes, subjects=subjects, include_modifiers=inc_mod)
                    got_util = util.get_current_states_modifiers_by_subject(state_codes, events, subjects, q, include_modifiers=inc_mod)
                    assert got_store == expected, f"obs={obs_type} step={step} q={q} inc_mod={inc_mod}"
                    assert got_util == expected, f"util fast-path mismatch obs={obs_type} step={step} q={q} inc_mod={inc_mod}"

                for above in (True, False):
                    exp_cur = _legacy_cursor_row_ref(events, obs_type, q, above)
                    got_cur = store.cursor_row(q, tracking_cursor_above_event=above)
                    assert got_cur == exp_cur, f"cursor mismatch obs={obs_type} step={step} q={q} above={above}"

                # Duplicate check parity
                q_dup: dec | int = int(q) if (obs_type == cfg.IMAGES and not q.is_nan()) else q
                for subj in ("Alice", ""):
                    for code in ("Walk", "Call"):
                        exp_dup = _legacy_has_duplicate_ref(events, obs_type, q_dup, subj, code)
                        got_dup = store.has_duplicate(q_dup, subj, code)
                        assert got_dup == exp_dup, f"dup mismatch obs={obs_type} step={step} q={q_dup}"

        store.detach()


def test_event_store_50k_latency_gate(qapp):
    """50,000-event p95 latency gate: active_states_at, cursor_row, and checkSameEvent each < 0.5 ms."""
    n = 50_000
    state_codes = ["Walk", "Rest", "Groom", "Forage"]
    subjects = {
        "": {"name": ""},
        "0": {"name": "Alice"},
        "1": {"name": "Bob"},
    }
    events: list[list] = []
    for i in range(n):
        t = dec(i) / dec(10)
        subj = "Alice" if (i & 1) == 0 else "Bob"
        code = state_codes[i % 4] if (i % 5) != 0 else "Call"
        mod = "m1" if (i % 3) == 0 else ""
        events.append([t, subj, code, mod, ""])

    store = event_store.EventStore(events, cfg.LIVE)
    query_times = [dec(i * 1000 + 5) / dec(100) for i in range(40)]

    # Warm up
    for qt in query_times[:5]:
        store.active_states_at(qt, state_codes=state_codes, subjects=subjects, include_modifiers=False)
        store.active_states_at(qt, state_codes=state_codes, subjects=subjects, include_modifiers=True)
        util.get_current_states_modifiers_by_subject(state_codes, events, subjects, qt, include_modifiers=False)
        store.cursor_row(qt)
        store.has_duplicate(qt, "Alice", "Call")

    state_plain_ms: list[float] = []
    state_mod_ms: list[float] = []
    util_fast_ms: list[float] = []
    cursor_ms: list[float] = []
    dup_ms: list[float] = []

    for qt in query_times:
        t0 = time.perf_counter()
        store.active_states_at(qt, state_codes=state_codes, subjects=subjects, include_modifiers=False)
        state_plain_ms.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        store.active_states_at(qt, state_codes=state_codes, subjects=subjects, include_modifiers=True)
        state_mod_ms.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        util.get_current_states_modifiers_by_subject(state_codes, events, subjects, qt, include_modifiers=False)
        util_fast_ms.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        store.cursor_row(qt)
        cursor_ms.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        store.has_duplicate(qt, "Alice", "Call")
        dup_ms.append((time.perf_counter() - t0) * 1000.0)

    assert _p95(state_plain_ms) < 0.5, f"active_states_at(plain) p95={_p95(state_plain_ms):.3f} ms"
    assert _p95(state_mod_ms) < 0.5, f"active_states_at(modifiers) p95={_p95(state_mod_ms):.3f} ms"
    assert _p95(util_fast_ms) < 0.5, f"util fast-path p95={_p95(util_fast_ms):.3f} ms"
    assert _p95(cursor_ms) < 0.5, f"cursor_row p95={_p95(cursor_ms):.3f} ms"
    assert _p95(dup_ms) < 0.5, f"has_duplicate p95={_p95(dup_ms):.3f} ms"

    # Also verify MainWindow.get_events_current_row and MainWindow.checkSameEvent at 50k events
    win = core.MainWindow("", no_first_launch_dialog=True)
    try:
        pj = {
            cfg.PROJECT_VERSION: cfg.project_format_version,
            cfg.PROJECT_NAME: "latency_test",
            cfg.PROJECT_DATE: "2026-12-14T00:00:00",
            cfg.PROJECT_DESCRIPTION: "",
            cfg.TIME_FORMAT: cfg.S,
            cfg.SUBJECTS: {"0": {"key": "a", "name": "Alice", "description": ""}, "1": {"key": "b", "name": "Bob", "description": ""}},
            cfg.ETHOGRAM: {
                str(i): {
                    cfg.TYPE: cfg.STATE_EVENT,
                    cfg.BEHAVIOR_KEY: str(i),
                    cfg.BEHAVIOR_CODE: code,
                    cfg.DESCRIPTION: "",
                    cfg.BEHAVIOR_CATEGORY: "",
                    cfg.MODIFIERS: {},
                    cfg.EXCLUDED: "",
                    cfg.CODING_MAP: "",
                    cfg.COLOR: "",
                }
                for i, code in enumerate(state_codes)
            },
            cfg.OBSERVATIONS: {
                "obs50k": {
                    cfg.TYPE: cfg.LIVE,
                    "date": "2026-12-14T00:00:00",
                    cfg.DESCRIPTION: "",
                    cfg.TIME_OFFSET: dec("0.000"),
                    cfg.EVENTS: events,
                    cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
                    cfg.INDEPENDENT_VARIABLES: {},
                }
            },
            cfg.BEHAVIORAL_CATEGORIES: [],
            cfg.BEHAVIORAL_CATEGORIES_CONF: {},
            cfg.INDEPENDENT_VARIABLES: {},
            cfg.CODING_MAP: {},
            cfg.BEHAVIORS_CODING_MAP: [],
            cfg.CONVERTERS: {},
        }
        store.detach()
        win.load_project("latency_test.boris", False, pj)
        assert observation_operations.load_observation(win, "obs50k", mode=cfg.OBS_START) == ""
        assert win.event_store is not None
        assert win.event_store.events is events

        win_cursor_ms: list[float] = []
        win_dup_ms: list[float] = []
        for qt in query_times[:25]:
            win.getLaps = lambda _n=0, _t=qt: _t
            t0 = time.perf_counter()
            win.get_events_current_row()
            win_cursor_ms.append((time.perf_counter() - t0) * 1000.0)

            t0 = time.perf_counter()
            win.checkSameEvent("obs50k", qt, "Alice", "Call")
            win_dup_ms.append((time.perf_counter() - t0) * 1000.0)

        assert _p95(win_cursor_ms) < 0.5, f"MainWindow.get_events_current_row p95={_p95(win_cursor_ms):.3f} ms"
        assert _p95(win_dup_ms) < 0.5, f"MainWindow.checkSameEvent p95={_p95(win_dup_ms):.3f} ms"
    finally:
        win.detach_event_store()
        win.hide()
        win.deleteLater()
        qapp.processEvents()


def test_mainwindow_event_store_lifecycle_and_zero_leaks(qapp):
    gc.collect()
    baseline_stores = event_store.active_store_count()

    win = core.MainWindow("", no_first_launch_dialog=True)
    win.undo_queue = deque()
    win.undo_description = deque()
    pj = {
        cfg.PROJECT_VERSION: cfg.project_format_version,
        cfg.PROJECT_NAME: "lifecycle",
        cfg.PROJECT_DATE: "2026-12-14T00:00:00",
        cfg.PROJECT_DESCRIPTION: "",
        cfg.TIME_FORMAT: cfg.S,
        cfg.SUBJECTS: {"0": {"key": "a", "name": "Alice", "description": ""}},
        cfg.ETHOGRAM: {
            "0": {
                cfg.TYPE: cfg.STATE_EVENT,
                cfg.BEHAVIOR_KEY: "w",
                cfg.BEHAVIOR_CODE: "Walk",
                cfg.DESCRIPTION: "",
                cfg.BEHAVIOR_CATEGORY: "",
                cfg.MODIFIERS: {},
                cfg.EXCLUDED: "",
                cfg.CODING_MAP: "",
                cfg.COLOR: "",
            }
        },
        cfg.OBSERVATIONS: {
            "obs1": {
                cfg.TYPE: cfg.LIVE,
                "date": "2026-12-14T00:00:00",
                cfg.DESCRIPTION: "",
                cfg.TIME_OFFSET: dec("0.000"),
                cfg.EVENTS: [[dec("1.000"), "Alice", "Walk", "", ""]],
                cfg.OBSERVATION_TIME_INTERVAL: [0, 0],
                cfg.INDEPENDENT_VARIABLES: {},
            }
        },
        cfg.BEHAVIORAL_CATEGORIES: [],
        cfg.BEHAVIORAL_CATEGORIES_CONF: {},
        cfg.INDEPENDENT_VARIABLES: {},
        cfg.CODING_MAP: {},
        cfg.BEHAVIORS_CODING_MAP: [],
        cfg.CONVERTERS: {},
    }
    win.load_project("lifecycle.boris", False, pj)
    assert win.event_store is None

    assert observation_operations.load_observation(win, "obs1", mode=cfg.OBS_START) == ""
    assert win.event_store is not None
    assert win.event_store.events is win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS]

    # Route write_event and undo through EventStore while keeping list identity intact
    win.liveObservationStarted = True
    win.currentSubject = "Alice"
    win.getLaps = lambda _n=0: dec("2.000")
    ev = {
        cfg.TYPE: cfg.STATE_EVENT,
        cfg.BEHAVIOR_CODE: "Walk",
        cfg.SUBJECT: "Alice",
        cfg.MODIFIERS: {},
        cfg.EXCLUDED: "",
        cfg.COMMENT: "",
    }
    orig_events = win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS]
    assert write_event.write_event(win, ev, dec("2.000")) == 0
    assert len(orig_events) == 2
    assert win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] is orig_events

    event_operations.undo_event_operation(win)
    assert len(orig_events) == 1
    assert win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] is orig_events

    # External list replacement + load_tw_events rebinds cleanly
    replacement = [[dec("5.000"), "Alice", "Walk", "", ""]]
    win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS] = replacement
    win.load_tw_events("obs1")
    assert win.event_store.events is replacement
    assert win.checkSameEvent("obs1", dec("5.000"), "Alice", "Walk") is True

    # close_observation detaches cleanly
    win.pj[cfg.OBSERVATIONS]["obs1"][cfg.EVENTS].clear()
    observation_operations.close_observation(win)
    assert win.event_store is None

    win.hide()
    win.deleteLater()
    del win
    qapp.processEvents()
    gc.collect()
    assert event_store.active_store_count() == baseline_stores


def test_no_bypassed_runtime_event_mutations_outside_event_store():
    """Verify no runtime module in boris/ mutates pj[...][EVENTS] directly outside EventStore."""
    # Only initial project/import loaders that construct dicts before MainWindow opens an observation are allowed.
    allowed_loaders = {
        "boris/event_store.py",
        "boris/project_functions.py",
        "boris/otx_parser.py",
        "boris/utilities.py",
    }
    pattern = re.compile(
        r"""(?:cfg\.EVENTS|EVENTS|"events")\](\[[^\]]+\])*\s*(?:=(?!=)|\+=|-=|\.(?:append|extend|insert|pop|remove|clear|sort|reverse)\b)"""
    )
    insort_pattern = re.compile(r"\bbisect\.insort\b")

    violations: list[str] = []
    for py_file in sorted((PROJECT_ROOT / "boris").rglob("*.py")):
        rel = py_file.relative_to(PROJECT_ROOT).as_posix()
        if rel in allowed_loaders or py_file.name.endswith(("_ui.py", "_qrc.py")):
            continue
        for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            if pattern.search(line) or insort_pattern.search(line):
                violations.append(f"{rel}:{lineno}: {line.strip()}")

    assert not violations, "Bypassed EVENTS mutations found:\n" + "\n".join(violations)


def test_f3_images_empty_first_insert_and_nan_tie_edit_stability():
    # Empty IMAGES store must not alias _times and _positions
    store = event_store.EventStore([], cfg.IMAGES)
    store.insert([dec("10.000"), "Alice", "Walk", "", "", 1, "img1.jpg"], keep_sorted=True)
    assert store.cursor_row(dec("5.000")) == -1
    assert store.cursor_row(dec("10.000")) == 1
    assert store.has_duplicate(10, "Alice", "Walk") is False
    assert store.has_duplicate(1, "Alice", "Walk") is True

    # Editing comment on first of two NaN-time rows on image 1 must preserve [Walk, Rest] order
    tie_events = [
        [dec("NaN"), "Alice", "Walk", "", "c1", 1, "img1.jpg"],
        [dec("NaN"), "Alice", "Rest", "", "c2", 1, "img1.jpg"],
    ]
    tie_store = event_store.EventStore(tie_events, cfg.IMAGES)
    new_idx = tie_store.replace(0, [dec("NaN"), "Alice", "Walk", "", "edited", 1, "img1.jpg"], keep_sorted=True)
    assert new_idx == 0
    assert [r[2] for r in tie_store.events] == ["Walk", "Rest"]
    assert tie_store.events[0][4] == "edited"


def test_f4_canonical_media_nan_single_queries_no_exceptions():
    fixture = PROJECT_ROOT / "tests" / "files" / "interchange" / "canonical_media_live.boris"
    _, _, pj, msg = project_functions.open_project_json(str(fixture))
    assert msg == ""
    store = event_store.EventStore.for_observation(pj, "media_nan_single")
    subjects = pj[cfg.SUBJECTS]
    state_codes = [v[cfg.BEHAVIOR_CODE] for v in pj[cfg.ETHOGRAM].values() if v[cfg.TYPE] in cfg.STATE_EVENT_TYPES]

    assert store.cursor_row(dec("1.000")) == -1
    assert store.active_states_at(dec("1.000"), state_codes=state_codes, subjects=subjects, include_modifiers=False) == {
        idx: [] for idx in subjects
    }
    assert store.active_states_at(dec("1.000"), state_codes=state_codes, subjects=subjects, include_modifiers=True) == {
        idx: [] for idx in subjects
    }
    assert store.has_duplicate(dec("1.000"), "alpha", "jump") is False
    store.detach()


def test_f5_external_middle_row_edit_detected_and_reindexed():
    events = [[dec(i), "Alice", "Walk", "", ""] for i in range(5)]
    store = event_store.EventStore(events, cfg.LIVE)
    subjects = {"0": {"name": "Alice"}}
    assert store.active_states_at(dec("1.000"), state_codes=["Walk", "Rest"], subjects=subjects) == {"0": []}

    events[1][2] = "Rest"
    assert store.has_external_mutation() is True
    assert store.active_states_at(dec("1.000"), state_codes=["Walk", "Rest"], subjects=subjects) == {"0": ["Walk", "Rest"]}
    store.detach()


def test_f6_50k_tied_timestamps_and_inverted_tail_latency():
    subjects = {"0": {"name": "Alice"}}

    # (a) 50,000 tied timestamps: O(1) duplicate miss and O(K log N) modifier state resolution
    tied_events = [[dec("1.000"), "Alice", "Walk" if i < 49_999 else "Rest", "m1", ""] for i in range(50_000)]
    tied_store = event_store.EventStore(tied_events, cfg.LIVE)
    tied_store.has_duplicate(dec("1.000"), "Bob", "Jump")
    tied_store.active_states_at(dec("1.000"), state_codes=["Walk", "Rest"], subjects=subjects, include_modifiers=True)

    dup_ms, mod_ms = [], []
    for _ in range(20):
        t0 = time.perf_counter()
        assert tied_store.has_duplicate(dec("1.000"), "Bob", "Jump") is False
        dup_ms.append((time.perf_counter() - t0) * 1000.0)

        t0 = time.perf_counter()
        res = tied_store.active_states_at(dec("1.000"), state_codes=["Walk", "Rest"], subjects=subjects, include_modifiers=True)
        mod_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res == {"0": ["Walk (m1)", "Rest (m1)"]}

    assert _p95(dup_ms) < 0.5, f"50k tied has_duplicate p95={_p95(dup_ms):.3f}ms"
    assert _p95(mod_ms) < 0.5, f"50k tied active_states_at(mod) p95={_p95(mod_ms):.3f}ms"
    tied_store.detach()

    # (b) 50,000 rows with last 2 timestamps inverted: O(log N) state and cursor queries
    inv_events = [[dec(i), "Alice", "Walk", "m1", ""] for i in range(50_000)]
    inv_events[-2][0], inv_events[-1][0] = dec(49_999), dec(49_998)
    inv_store = event_store.EventStore(inv_events, cfg.LIVE)
    inv_store.active_states_at(dec("49997.5"), state_codes=["Walk"], subjects=subjects)
    inv_store.cursor_row(dec("49997.5"))

    inv_state_ms, inv_cursor_ms = [], []
    for _ in range(20):
        t0 = time.perf_counter()
        st = inv_store.active_states_at(dec("49997.5"), state_codes=["Walk"], subjects=subjects)
        inv_state_ms.append((time.perf_counter() - t0) * 1000.0)
        assert st == {"0": []}

        t0 = time.perf_counter()
        cur = inv_store.cursor_row(dec("49997.5"))
        inv_cursor_ms.append((time.perf_counter() - t0) * 1000.0)
        assert cur == 49_997

    assert _p95(inv_state_ms) < 0.5, f"50k inverted active_states_at p95={_p95(inv_state_ms):.3f}ms"
    assert _p95(inv_cursor_ms) < 0.5, f"50k inverted cursor_row p95={_p95(inv_cursor_ms):.3f}ms"
    inv_store.detach()


def test_f10_add_frame_indexes_supports_five_field_media_rows():
    class _StubMediaWindow:
        def __init__(self) -> None:
            self.observationId = "obs_m"
            self.playerType = cfg.MEDIA
            self.pj = {
                cfg.OBSERVATIONS: {
                    "obs_m": {
                        cfg.TYPE: cfg.MEDIA,
                        cfg.EVENTS: [[dec("1.000"), "Alice", "Walk", "", "five fields"]],
                    }
                }
            }
            self.reloaded = False

        def getLaps(self) -> dec:
            return dec("0.000")

        def seek_mediaplayer(self, _t: dec) -> int:
            return 0

        def get_frame_index(self) -> int:
            return 42

        def load_tw_events(self, _obs_id: str) -> None:
            self.reloaded = True

    win = _StubMediaWindow()
    store = event_store.EventStore.for_observation(win.pj, "obs_m")
    event_operations.add_frame_indexes(win)
    assert win.reloaded is True
    assert store.events == [[dec("1.000"), "Alice", "Walk", "", "five fields", 42]]
    store.detach()


def test_r23_unpaired_states_in_range_preserves_unmatched_start_order():
    # Four MEDIA Rest events with modifiers a, a, b, a at 1-4 s -> unmatched starts in order (b, a)
    events = [
        [dec("1.000"), "Alice", "Rest", "a", "", cfg.NA],
        [dec("2.000"), "Alice", "Rest", "a", "", cfg.NA],
        [dec("3.000"), "Alice", "Rest", "b", "", cfg.NA],
        [dec("4.000"), "Alice", "Rest", "a", "", cfg.NA],
    ]
    ethogram = {"0": {cfg.BEHAVIOR_CODE: "Rest", cfg.TYPE: cfg.STATE_EVENT}}
    expected = [(r[1], r[2], r[3]) for r in project_functions.fix_unpaired_state_events2(ethogram, events, dec("10.000"))]
    assert expected == [("Alice", "Rest", "b"), ("Alice", "Rest", "a")]

    store = event_store.EventStore([r[:] for r in events], cfg.MEDIA)
    assert store.unpaired_states_in_range(["Rest"], dec("0.000"), dec("10.000")) == expected
    store.detach()

    # Same-timestamp tie between unmatched starts: b at row 2, a reopened at row 3 -> (b, a)
    tied = [
        [dec("1.000"), "Alice", "Rest", "a", "", cfg.NA],
        [dec("2.000"), "Alice", "Rest", "a", "", cfg.NA],
        [dec("3.000"), "Alice", "Rest", "b", "", cfg.NA],
        [dec("3.000"), "Alice", "Rest", "a", "", cfg.NA],
    ]
    exp_tied = [(r[1], r[2], r[3]) for r in project_functions.fix_unpaired_state_events2(ethogram, tied, dec("10.000"))]
    t_store = event_store.EventStore([r[:] for r in tied], cfg.MEDIA)
    assert t_store.unpaired_states_in_range(["Rest"], dec("0.000"), dec("10.000")) == exp_tied == [
        ("Alice", "Rest", "b"),
        ("Alice", "Rest", "a"),
    ]
    t_store.detach()

    # Unsorted events: a(t=4), a(t=2), b(t=3), a(t=1) -> b opened at idx 2, a reopened at idx 3 -> (b, a)
    unsorted = [
        [dec("4.000"), "Alice", "Rest", "a", "", cfg.NA],
        [dec("2.000"), "Alice", "Rest", "a", "", cfg.NA],
        [dec("3.000"), "Alice", "Rest", "b", "", cfg.NA],
        [dec("1.000"), "Alice", "Rest", "a", "", cfg.NA],
    ]
    exp_u = [(r[1], r[2], r[3]) for r in project_functions.fix_unpaired_state_events2(ethogram, unsorted, dec("10.000"))]
    u_store = event_store.EventStore([r[:] for r in unsorted], cfg.MEDIA)
    assert u_store.unpaired_states_in_range(["Rest"], dec("0.000"), dec("10.000")) == exp_u == [
        ("Alice", "Rest", "b"),
        ("Alice", "Rest", "a"),
    ]
    u_store.detach()


def test_r24_mixed_time_images_insert_many_preserves_image_order_and_state():
    store = event_store.EventStore([[dec("10.000"), "Alice", "Walk", "", "", 10, "img10.jpg"]], cfg.IMAGES)
    positions = store.insert_many(
        [
            [dec("NaN"), "Alice", "Walk", "", "", 1, "img1.jpg"],
            [dec("NaN"), "Alice", "Walk", "", "", 2, "img2.jpg"],
        ],
        keep_sorted=True,
    )
    assert positions == [0, 1]
    assert [r[5] for r in store.events] == [1, 2, 10]
    assert store.active_states_at(2, state_codes=["Walk"], subjects={"0": {"name": "Alice"}}) == {"0": []}
    assert store.active_states_at(1, state_codes=["Walk"], subjects={"0": {"name": "Alice"}}) == {"0": ["Walk"]}
    store.detach()


def test_r25_unregistered_media_nan_single_matches_registered_store():
    fixture = PROJECT_ROOT / "tests" / "files" / "interchange" / "canonical_media_live.boris"
    _, _, pj, msg = project_functions.open_project_json(str(fixture))
    assert msg == ""
    plain_events = [r[:] for r in pj[cfg.OBSERVATIONS]["media_nan_single"][cfg.EVENTS]]
    assert event_store.lookup_store(plain_events) is None
    subjects = pj[cfg.SUBJECTS]
    state_codes = [v[cfg.BEHAVIOR_CODE] for v in pj[cfg.ETHOGRAM].values() if v[cfg.TYPE] in cfg.STATE_EVENT_TYPES]

    for inc_mod in (False, True):
        unreg = util.get_current_states_modifiers_by_subject(state_codes, plain_events, subjects, dec("1.000"), include_modifiers=inc_mod)
        reg_store = event_store.EventStore([r[:] for r in plain_events], cfg.MEDIA)
        reg = reg_store.active_states_at(dec("1.000"), state_codes=state_codes, subjects=subjects, include_modifiers=inc_mod)
        assert unreg == reg == {idx: [] for idx in subjects}
        reg_store.detach()


def test_r27_50k_reversed_pairs_cursor_range_and_trailing_nan_state_under_half_ms():
    subjects = {"0": {"name": "Alice"}}

    # Exact parity of cursor envelope on random unsorted timestamps with overlapping intervals
    rng = random.Random(20261214)
    for _ in range(10):
        rand_ts = [dec(rng.randint(0, 15)) for _ in range(40)]
        rand_ev = [[t, "Alice", "Rest", "", ""] for t in rand_ts]
        r_store = event_store.EventStore(rand_ev, cfg.LIVE)
        for q in (dec(-1), dec(0), dec("3.5"), dec(7), dec("12.5"), dec(20)):
            for above in (True, False):
                assert r_store.cursor_row(q, tracking_cursor_above_event=above) == _legacy_cursor_row_ref(rand_ev, cfg.LIVE, q, above)
        r_store.detach()

    # (a) 50,000 reversed pairs [1, 0, 3, 2, ...]: cursor_row and unpaired_states_in_range < 0.5 ms p95
    pair_events = [[dec(i ^ 1), "Alice", "Rest", "m1", ""] for i in range(50_000)]
    pair_store = event_store.EventStore(pair_events, cfg.LIVE)
    pair_store.cursor_row(dec("49997.5"))
    pair_store.unpaired_states_in_range(["Rest"], dec(0), dec(49_999))
    cursor_ms, range_ms = [], []
    for _ in range(20):
        t0 = time.perf_counter()
        cur = pair_store.cursor_row(dec("49997.5"))
        cursor_ms.append((time.perf_counter() - t0) * 1000.0)
        assert cur == 49_997

        t0 = time.perf_counter()
        unpaired = pair_store.unpaired_states_in_range(["Rest"], dec(0), dec(49_999))
        range_ms.append((time.perf_counter() - t0) * 1000.0)
        assert unpaired == [("Alice", "Rest", "m1")]
    assert _p95(cursor_ms) < 0.5, f"50k reversed-pairs cursor_row p95={_p95(cursor_ms):.3f}ms"
    assert _p95(range_ms) < 0.5, f"50k reversed-pairs unpaired_states_in_range p95={_p95(range_ms):.3f}ms"
    pair_store.detach()

    # (b) 49,999 finite MEDIA rows + 1 trailing NaN: active_states_at(include_modifiers=True) < 0.5 ms p95
    nan_tail = [[dec(i), "Alice", "Rest", "m1", "", cfg.NA] for i in range(49_999)] + [
        [dec("NaN"), "Alice", "Rest", "m1", "", cfg.NA]
    ]
    nan_store = event_store.EventStore(nan_tail, cfg.MEDIA)
    nan_store.active_states_at(dec("49997.5"), state_codes=["Rest"], subjects=subjects, include_modifiers=True)
    mod_ms = []
    for _ in range(20):
        t0 = time.perf_counter()
        res = nan_store.active_states_at(dec("49997.5"), state_codes=["Rest"], subjects=subjects, include_modifiers=True)
        mod_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res == {"0": []}
    assert _p95(mod_ms) < 0.5, f"50k finite+NaN active_states_at(mod) p95={_p95(mod_ms):.3f}ms"
    nan_store.detach()


def test_r34_unmanaged_media_nan_with_numeric_frame_matches_registered_store():
    subjects = {"0": {"name": "Alice"}}
    plain_media = [[dec("NaN"), "Alice", "Rest", "a", "", 1]]
    assert event_store.lookup_store(plain_media) is None
    reg_store = event_store.EventStore([r[:] for r in plain_media], cfg.MEDIA)
    try:
        for inc_mod in (False, True):
            unreg = util.get_current_states_modifiers_by_subject(["Rest"], plain_media, subjects, dec("2.000"), include_modifiers=inc_mod)
            reg = reg_store.active_states_at(dec("2.000"), state_codes=["Rest"], subjects=subjects, include_modifiers=inc_mod)
            assert unreg == reg == {"0": []}
    finally:
        reg_store.detach()

    plain_images = [[dec("NaN"), "Alice", "Rest", "a", "", 1, "img1.jpg"]]
    unreg_img = util.get_current_states_modifiers_by_subject(["Rest"], plain_images, subjects, dec("2.000"), include_modifiers=True)
    assert unreg_img == {"0": ["Rest (a)"]}
