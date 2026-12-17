# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 ElGorrion
"""Single-sheet 4-tab Results window: Check, Time budget, Reliability, and BORIS-standard Export."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from decimal import Decimal as dec
from decimal import InvalidOperation
from pathlib import Path
from typing import Any

import tablib
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from . import config as cfg
from . import (
    db_functions,
    event_undo,
    export_events,
    export_observation,
    irr,
    project_functions,
    time_budget_functions,
    version,
    workspace_ux,
)
from . import event_store as event_store_mod
from . import utilities as util

_TAB_INDEX = {"check": 0, "time_budget": 1, "reliability": 2, "export": 3}


def _to_positive_dec(val: Any) -> dec:
    """Convert numeric, Decimal, or numeric-string value to a positive Decimal, else 0."""
    if val is None or isinstance(val, bool):
        return dec(0)
    try:
        d = val if isinstance(val, dec) else dec(str(val).strip())
    except (InvalidOperation, ValueError, TypeError):
        return dec(0)
    return d if (not d.is_nan() and not d.is_infinite() and d > 0) else dec(0)


def _obs_media_end_time(obs: dict[str, Any]) -> dec | None:
    """Return known media end timestamp (duration + time_offset) for MEDIA observations, else None."""
    if obs.get(cfg.TYPE) != cfg.MEDIA:
        return None
    lengths = (obs.get(cfg.MEDIA_INFO) or {}).get(cfg.LENGTH) or {}
    files_p1 = (obs.get(cfg.FILE) or {}).get(cfg.PLAYER1) or []
    dur_s = sum((_to_positive_dec(lengths.get(p, 0)) for p in files_p1), dec(0))
    if dur_s <= 0:
        return None
    offset = obs.get(cfg.TIME_OFFSET, dec(0)) or dec(0)
    try:
        offset_dec = offset if isinstance(offset, dec) else dec(str(offset))
    except (InvalidOperation, ValueError, TypeError):
        offset_dec = dec(0)
    return (dur_s + offset_dec).quantize(dec("0.001"))


def _merge_interval_union_length(intervals: list[tuple[float, float]]) -> float:
    """Return total duration of the union of closed [start, end] intervals."""
    if not intervals:
        return 0.0
    ordered = sorted(intervals)
    cur_s, cur_e = ordered[0]
    total = 0.0
    for s, e in ordered[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    return total + (cur_e - cur_s)


def _excluded_union_durations_by_subject(
    pj: dict[str, Any],
    obs_ids: list[str],
    excl_set: set[str],
) -> dict[str, float]:
    """Compute merged excluded-behavior interval union duration per subject across obs_ids."""
    if not excl_set:
        return {}
    ethogram = pj.get(cfg.ETHOGRAM) or {}
    excl_states = excl_set & set(util.state_behavior_codes(ethogram))
    if not excl_states:
        return {}
    observations = pj.get(cfg.OBSERVATIONS) or {}
    totals: dict[str, float] = {}
    for oid in obs_ids:
        obs = observations.get(oid)
        if obs is None:
            continue
        open_starts: dict[tuple[str, str, str], float] = {}
        intervals_by_subj: dict[str, list[tuple[float, float]]] = {}
        for ev in obs.get(cfg.EVENTS) or ():
            code = ev[cfg.EVENT_BEHAVIOR_FIELD_IDX]
            if code not in excl_states:
                continue
            t_raw = ev[cfg.EVENT_TIME_FIELD_IDX]
            if t_raw is None:
                continue
            t = float(t_raw)
            if math.isnan(t):
                continue
            raw_subj = ev[cfg.EVENT_SUBJECT_FIELD_IDX]
            subj = cfg.NO_FOCAL_SUBJECT if raw_subj == "" else raw_subj
            mod = str(ev[cfg.EVENT_MODIFIER_FIELD_IDX] or "")
            key = (subj, code, mod)
            if key in open_starts:
                s = open_starts.pop(key)
                if t >= s:
                    intervals_by_subj.setdefault(subj, []).append((s, t))
            else:
                open_starts[key] = t
        for subj, ivals in intervals_by_subj.items():
            totals[subj] = totals.get(subj, 0.0) + _merge_interval_union_length(ivals)
    return totals


def _fmt_binary_kappa(val: float | None) -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return "NA"
    return f"{val:.3f}"


def _alloc_unique_header(raw: str, prefix: str, used: set[str]) -> str:
    if raw not in used:
        used.add(raw)
        return raw
    cand = f"{prefix}: {raw}"
    if cand not in used:
        used.add(cand)
        return cand
    n = 2
    while f"{cand} (#{n})" in used:
        n += 1
    final = f"{cand} (#{n})"
    used.add(final)
    return final


def _obs_duration_seconds(obs: dict[str, Any]) -> float:
    """Compute effective duration in seconds for an observation."""
    if obs.get(cfg.TYPE) == cfg.MEDIA:
        lengths = (obs.get(cfg.MEDIA_INFO) or {}).get(cfg.LENGTH) or {}
        files_p1 = (obs.get(cfg.FILE) or {}).get("1") or []
        total = sum(float(lengths.get(p, 0.0) or 0.0) for p in files_p1 if isinstance(lengths.get(p, 0.0), (int, float)))
        if total > 0:
            return total
    times = [
        float(ev[cfg.EVENT_TIME_FIELD_IDX])
        for ev in (obs.get(cfg.EVENTS) or ())
        if len(ev) > 0 and ev[cfg.EVENT_TIME_FIELD_IDX] is not None and not math.isnan(float(ev[cfg.EVENT_TIME_FIELD_IDX]))
    ]
    if len(times) >= 2:
        span = max(times) - min(times)
        return span if span > 0 else max(times)
    return max(times) if times else 0.0


def _obs_has_unpaired(ethogram: dict[str, Any], obs: dict[str, Any]) -> bool:
    ok, _ = project_functions.check_state_events_obs("", ethogram, obs, time_format=cfg.S)
    return not ok


def diagnose_observations(
    pj: dict[str, Any],
    obs_ids: list[str],
    *,
    project_file_name: str = "",
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Return (blocking_errors, advisories) across selected observations."""
    ethogram = pj.get(cfg.ETHOGRAM) or {}
    defined_codes = {b.get(cfg.BEHAVIOR_CODE, "") for b in ethogram.values() if b.get(cfg.BEHAVIOR_CODE)}
    observations = pj.get(cfg.OBSERVATIONS) or {}
    blocking: list[dict[str, str]] = []
    advisories: list[dict[str, str]] = []
    coded_codes: set[str] = set()

    for oid in obs_ids:
        obs = observations.get(oid)
        if obs is None:
            continue
        events = obs.get(cfg.EVENTS) or []
        if not events:
            advisories.append({"severity": "Advisory", "obs_id": oid, "issue": "Empty observation", "details": "No coded events recorded."})
        else:
            ok, msg = project_functions.check_state_events_obs(oid, ethogram, obs, time_format=cfg.HHMMSS)
            if not ok:
                clean_msg = msg.replace("<br>", "; ").replace("<b>", "").replace("</b>", "").strip("; ")
                blocking.append({"severity": "Blocking", "obs_id": oid, "issue": "Unpaired state event(s)", "details": clean_msg})
            undef = sorted({ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] for ev in events if ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] not in defined_codes})
            if undef:
                blocking.append({"severity": "Blocking", "obs_id": oid, "issue": "Undefined behavior code(s)", "details": f"Referenced in events but missing from ethogram: {', '.join(undef)}"})
            coded_codes.update(ev[cfg.EVENT_BEHAVIOR_FIELD_IDX] for ev in events)

        if obs.get(cfg.TYPE) == cfg.MEDIA:
            for flist in (obs.get(cfg.FILE) or {}).values():
                for mp in flist or ():
                    resolved = project_functions.full_path(mp, project_file_name) if project_file_name else mp
                    if not (resolved and Path(resolved).is_file()) and not Path(mp).is_file():
                        advisories.append({"severity": "Advisory", "obs_id": oid, "issue": "Missing media file", "details": str(mp)})

    if obs_ids and defined_codes:
        never_coded = sorted(defined_codes - coded_codes)
        if never_coded:
            advisories.append({"severity": "Advisory", "obs_id": "(All selected)", "issue": "Behaviors never coded", "details": ", ".join(never_coded)})
    return blocking, advisories


def _all_project_subjects(pj: dict[str, Any], obs_ids: list[str]) -> list[str]:
    subjs = [pj[cfg.SUBJECTS][k][cfg.SUBJECT_NAME] for k in util.sorted_keys(pj.get(cfg.SUBJECTS) or {})]
    observations = pj.get(cfg.OBSERVATIONS) or {}
    has_no_focal = False
    for oid in obs_ids:
        for ev in (observations.get(oid) or {}).get(cfg.EVENTS) or ():
            s = ev[cfg.EVENT_SUBJECT_FIELD_IDX]
            if not s:
                has_no_focal = True
            elif s not in subjs:
                subjs.append(s)
    if (has_no_focal or not subjs) and cfg.NO_FOCAL_SUBJECT not in subjs:
        subjs.insert(0, cfg.NO_FOCAL_SUBJECT)
    return subjs


def _all_project_behaviors(pj: dict[str, Any]) -> list[str]:
    return [pj[cfg.ETHOGRAM][k][cfg.BEHAVIOR_CODE] for k in util.sorted_keys(pj.get(cfg.ETHOGRAM) or {}) if pj[cfg.ETHOGRAM][k].get(cfg.BEHAVIOR_CODE)]


def compute_time_budget_table(
    pj: dict[str, Any],
    obs_ids: list[str],
    *,
    group_observations: bool = True,
    include_modifiers: bool = False,
    by_category: bool = False,
    excluded_behaviors: tuple[str, ...] | list[str] = (),
    selected_subjects: list[str] | None = None,
    selected_behaviors: list[str] | None = None,
    obs_label_fn: Callable[[str], str] | None = None,
) -> tuple[list[str], list[list[str]], float]:
    """Compute time budget rows with live % of total and excluded-behavior denominator subtraction."""
    if not obs_ids:
        return (["Subject", "Behavior", "Modifiers", "Occurrences", "Total duration (s)", "Mean duration (s)", "Std dev", "% of total"], [], 0.0)
    ethogram = pj.get(cfg.ETHOGRAM) or {}
    observations = pj.get(cfg.OBSERVATIONS) or {}
    subjects = list(selected_subjects) if selected_subjects else _all_project_subjects(pj, obs_ids)
    behaviors = list(selected_behaviors) if selected_behaviors else _all_project_behaviors(pj)
    excl_set = set(excluded_behaviors or ())
    label_fn = obs_label_fn or (lambda oid: oid)
    groups = [obs_ids] if group_observations else [[oid] for oid in obs_ids]
    total_all = sum(_obs_duration_seconds(observations[oid]) for oid in obs_ids if oid in observations)

    if by_category:
        headers = (["Observation"] if not group_observations else []) + ["Subject", "Category", "Occurrences", "Total duration (s)", "% of total"]
    else:
        headers = (["Observation"] if not group_observations else []) + [
            "Subject", "Behavior", "Modifiers", "Occurrences", "Total duration (s)", "Mean duration (s)", "Std dev", "% of total",
        ]

    rows: list[list[str]] = []
    for grp in groups:
        grp_total = sum(_obs_duration_seconds(observations[oid]) for oid in grp if oid in observations)
        params = {
            cfg.SELECTED_SUBJECTS: subjects,
            cfg.SELECTED_BEHAVIORS: behaviors,
            cfg.INCLUDE_MODIFIERS: include_modifiers,
            cfg.EXCLUDE_BEHAVIORS: False,
            cfg.EXCLUDE_NON_CODED_MODIFIERS: True,
            cfg.EXCLUDED_BEHAVIORS: list(excl_set),
            "start time": dec("0.000"),
            "end time": dec(str(round(grp_total, 3))) if grp_total > 0 else dec("0.000"),
        }
        cursor = db_functions.load_events_in_db(pj, subjects, grp, behaviors)
        try:
            out, categories = time_budget_functions.time_budget_analysis(ethogram, cursor, grp, params, by_category=by_category)
        finally:
            cursor.connection.close()

        excl_time_by_subj = _excluded_union_durations_by_subject(pj, grp, excl_set)

        prefix = [label_fn(grp[0])] if not group_observations else []
        if by_category:
            for subj, cat_map in categories.items():
                denom = max(0.0, grp_total - excl_time_by_subj.get(subj, 0.0))
                for cat_name, vals in cat_map.items():
                    dur = vals.get("duration", 0.0)
                    pct = f"{dur / denom * 100:.1f}" if isinstance(dur, (int, float)) and denom > 0 else cfg.NA
                    dur_s = f"{dur:.3f}" if isinstance(dur, (int, float)) else str(dur)
                    rows.append(prefix + [subj, cat_name or "(Uncategorized)", str(vals.get("number", 0)), dur_s, pct])
        else:
            for row in out:
                dur = row["duration"]
                if dur in (0, 0.0, cfg.NA):
                    pct = "0.0" if dur in (0, 0.0) else cfg.NA
                elif isinstance(dur, (int, float)):
                    denom = grp_total
                    if row["subject"] in excl_time_by_subj and row["behavior"] not in excl_set:
                        denom -= excl_time_by_subj[row["subject"]]
                    pct = f"{dur / denom * 100:.1f}" if denom > 0 else cfg.NA
                else:
                    pct = "-"
                fmt = lambda v: f"{v:.3f}" if isinstance(v, float) else str(v).replace(" ()", "")
                rows.append(prefix + [row["subject"], row["behavior"], fmt(row["modifiers"]), str(row["number"]), fmt(dur), fmt(row["duration_mean"]), fmt(row["duration_stdev"]), pct])
    return headers, rows, total_all


def compute_reliability_report(
    pj: dict[str, Any],
    obs_a: str,
    obs_b: str,
    *,
    interval: dec = dec("1.0"),
    include_modifiers: bool = False,
    selected_subjects: list[str] | None = None,
    selected_behaviors: list[str] | None = None,
    obs_label_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Compute time-unit Cohen's kappa, Needleman-Wunsch identity, per-behavior kappa, and methods text."""
    label_fn = obs_label_fn or (lambda oid: oid)
    disp_a, disp_b = label_fn(obs_a), label_fn(obs_b)
    repl = {k: v for k, v in ((obs_a, disp_a), (obs_b, disp_b)) if k and k != v}
    pat = re.compile("|".join(re.escape(k) for k in sorted(repl, key=len, reverse=True))) if repl else None

    def _mask(txt: str) -> str:
        return pat.sub(lambda m: repl[m.group(0)], txt) if pat is not None and txt else txt

    subjects = list(selected_subjects) if selected_subjects else _all_project_subjects(pj, [obs_a, obs_b])
    behaviors = list(selected_behaviors) if selected_behaviors else _all_project_behaviors(pj)
    ok, msg, db_conn = db_functions.load_aggregated_events_in_db(pj, subjects, [obs_a, obs_b], behaviors)
    if not ok or db_conn is None:
        return {"error": _mask(msg) if msg else "Could not load aggregated events for reliability analysis."}
    try:
        cur = db_conn.cursor()
        kappa, kappa_txt = irr.cohen_kappa(cur, obs_a, obs_b, interval, subjects, include_modifiers)
        nw_id, nw_txt = irr.needleman_wunsch_identity(cur, obs_a, obs_b, interval, subjects, include_modifiers)

        placeholders = ",".join("?" * len(subjects))
        first_ev = cur.execute(
            f"SELECT min(start) FROM aggregated_events WHERE observation in (?, ?) AND subject in ({placeholders})",
            (obs_a, obs_b, *subjects),
        ).fetchone()[0]
        last_ev = cur.execute(
            f"SELECT max(stop) FROM aggregated_events WHERE observation in (?, ?) AND subject in ({placeholders})",
            (obs_a, obs_b, *subjects),
        ).fetchone()[0]

        per_behavior: list[dict[str, Any]] = []
        n_bins = 0
        if first_ev is not None and last_ev is not None and interval > 0:
            counts: dict[str, list[int]] = {b: [0, 0, 0, 0] for b in behaviors}  # n11, n10, n01, n00
            t = dec(str(first_ev))
            end_t = dec(str(last_ev))
            while t <= end_t:
                n_bins += 1
                for subj in subjects:
                    s1 = {entry[1] for entry in irr.subj_behav_modif(cur, obs_a, subj, t, interval, include_modifiers)}
                    s2 = {entry[1] for entry in irr.subj_behav_modif(cur, obs_b, subj, t, interval, include_modifiers)}
                    for b in behaviors:
                        a_on, b_on = b in s1, b in s2
                        if a_on and b_on:
                            counts[b][0] += 1
                        elif a_on:
                            counts[b][1] += 1
                        elif b_on:
                            counts[b][2] += 1
                        else:
                            counts[b][3] += 1
                t += interval

            for b in behaviors:
                n11, n10, n01, n00 = counts[b]
                total = n11 + n10 + n01 + n00
                if (n11 + n10) == 0 and (n11 + n01) == 0:
                    continue
                p_o = (n11 + n00) / total if total else 0.0
                p_a = (n11 + n10) / total if total else 0.0
                p_b = (n11 + n01) / total if total else 0.0
                p_e = p_a * p_b + (1.0 - p_a) * (1.0 - p_b)
                bk = None if abs(1.0 - p_e) < 1e-12 else round((p_o - p_e) / (1.0 - p_e), 3)
                per_behavior.append({"behavior": b, "obs_a_bins": n11 + n10, "obs_b_bins": n11 + n01, "agreement_pct": round(p_o * 100.0, 1), "kappa": bk})
    finally:
        db_conn.close()

    span_txt = f"[{float(first_ev):.2f} s, {float(last_ev):.2f} s]" if first_ev is not None and last_ev is not None else "[empty]"
    semantics = (
        f"Time-unit alignment samples both observations every {float(interval):.2f} s across their combined span {span_txt} "
        f"({n_bins} time bins). Cohen's κ corrects observed agreement for chance across time-unit states, while Needleman-Wunsch "
        f"measures global sequence alignment identity."
    )
    mod_phrase = "including modifiers" if include_modifiers else "excluding modifiers"
    k_str = f"{kappa:.3f}" if isinstance(kappa, (int, float)) and kappa != -100 and not math.isnan(float(kappa)) else "NA"
    nw_str = f"{nw_id:.1f}%" if isinstance(nw_id, (int, float)) and nw_id != -100 and not math.isnan(float(nw_id)) else "NA"
    methods_text = (
        f"Inter-rater reliability between observations '{disp_a}' and '{disp_b}' was evaluated in "
        f"BORIS-next ({cfg.programName} v{version.__version__}) using a {float(interval):.2f} s time-unit interval "
        f"across {len(subjects)} subject(s) ({', '.join(subjects)}) and {len(behaviors)} ethogram behavior(s), "
        f"{mod_phrase}. Overall time-unit Cohen's κ was {k_str} and Needleman-Wunsch sequence alignment identity was {nw_str}."
    )
    return {"kappa": kappa, "kappa_text": _mask(kappa_txt), "nw_identity": nw_id, "nw_text": _mask(nw_txt), "per_behavior": per_behavior, "semantics": semantics, "methods_text": methods_text, "n_bins": n_bins}


EXPORT_FMT_AGGREGATED = "aggregated"
EXPORT_FMT_TIDY_LONG = "tidy_long"


def build_boris_aggregated_export(
    pj: dict[str, Any], obs_ids: list[str], *, obs_label_fn: Callable[[str], str] | None = None, mask_blind: bool = False
) -> tuple[list[str], list[list[Any]], list[str]]:
    """Build standard BORIS Aggregated events table matching upstream BORIS headers, order, and types."""
    ethogram, observations = pj.get(cfg.ETHOGRAM) or {}, pj.get(cfg.OBSERVATIONS) or {}
    label_fn = obs_label_fn or (lambda oid: oid)

    valid_ids, skipped_unpaired = [], []
    for oid in obs_ids:
        if (obs := observations.get(oid)) is None:
            continue
        if _obs_has_unpaired(ethogram, obs):
            skipped_unpaired.append(label_fn(oid))
        else:
            valid_ids.append(oid)

    parameters = {cfg.SELECTED_SUBJECTS: _all_project_subjects(pj, valid_ids), cfg.SELECTED_BEHAVIORS: _all_project_behaviors(pj), "time": cfg.TIME_EVENTS}
    tot_max_modifiers = max((export_observation.export_aggregated_events(pj, parameters, oid)[1] for oid in valid_ids), default=0)
    headers = list(export_events._aggregated_fields_type(pj, tot_max_modifiers).keys())
    if not valid_ids:
        return headers, [], skipped_unpaired

    start_idx, img_start_idx = headers.index("Start (s)"), headers.index("Image index start")
    indep_labels = {str((iv or {}).get("label") or "") for iv in (pj.get(cfg.INDEPENDENT_VARIABLES) or {}).values() if (iv or {}).get("label")}
    mask_always_cols = [i for i, h in enumerate(headers) if h in indep_labels]
    mask_nonempty_cols = [i for i, h in enumerate(headers) if h in {"Description", "Source", "Media file name", "Image file path start", "Image file path stop"}]

    rows: list[list[Any]] = []
    for oid in valid_ids:
        ds, _ = export_observation.export_aggregated_events(pj, parameters, oid, force_number_modifiers=tot_max_modifiers)
        obs_rows = [list(r) for r in ds]
        try:
            sort_idx = start_idx if cfg.NA not in [r[start_idx] for r in obs_rows] else img_start_idx
            obs_rows.sort(key=lambda r: float(r[sort_idx]))
        except (ValueError, TypeError, IndexError):
            pass

        disp_oid = label_fn(oid)
        for row in obs_rows:
            row[0] = disp_oid
            if mask_blind:
                for idx in mask_always_cols:
                    row[idx] = "Masked"
                for idx in mask_nonempty_cols:
                    if row[idx] not in ("", None, cfg.NA):
                        row[idx] = "Masked"
            rows.append(row)

    return headers, rows, skipped_unpaired


def build_tidy_long_export(
    pj: dict[str, Any],
    obs_ids: list[str],
    *,
    include_indep_vars: bool = True,
    include_frame_index: bool = True,
    obs_label_fn: Callable[[str], str] | None = None,
    mask_indep_vars: bool = False,
) -> tuple[list[str], list[list[Any]]]:
    """Build tidy long-format event table with globally unique headers, named modifiers, and independent variables."""
    ethogram = pj.get(cfg.ETHOGRAM) or {}
    state_codes = set(util.state_behavior_codes(ethogram))
    label_fn = obs_label_fn or (lambda oid: oid)

    fixed_prefix: list[str] = ["Observation id", "Observation type", "Time (s)"]
    if include_frame_index:
        fixed_prefix.append("Frame index")
    fixed_prefix.extend(["Subject", "Behavior", "Behavior type", "Duration (s)"])
    used_headers: set[str] = set(fixed_prefix) | {"Comment"}

    indep_defs = pj.get(cfg.INDEPENDENT_VARIABLES) or {}
    indep_entries: list[tuple[str, str, str]] = []
    if include_indep_vars:
        for k in util.sorted_keys(indep_defs):
            raw_lbl = str((indep_defs[k] or {}).get("label") or "")
            if raw_lbl:
                hdr = _alloc_unique_header(raw_lbl, "Var", used_headers)
                indep_entries.append((hdr, raw_lbl, str(indep_defs[k].get("default value", ""))))

    # Derive deterministic, globally unique named modifier columns from ethogram modifier definitions
    modifier_cols: list[str] = []
    behav_mod_col_map: dict[str, list[str]] = {}
    mod_header_for_name: dict[str, str] = {}
    for k in util.sorted_keys(ethogram):
        beh = ethogram[k]
        code = beh.get(cfg.BEHAVIOR_CODE, "")
        mods = beh.get(cfg.MODIFIERS) or {}
        if not isinstance(mods, dict) or not mods:
            behav_mod_col_map[code] = []
            continue
        cols_for_beh: list[str] = []
        used_in_beh: set[str] = set()
        for idx, mk in enumerate(util.sorted_keys(mods)):
            raw_name = str((mods[mk] or {}).get("name") or "").strip()
            base_name = raw_name if raw_name else f"Modifier #{idx + 1}"
            if base_name in mod_header_for_name and mod_header_for_name[base_name] not in used_in_beh:
                hdr = mod_header_for_name[base_name]
            elif base_name not in used_headers:
                hdr = base_name
                used_headers.add(hdr)
                mod_header_for_name[base_name] = hdr
                modifier_cols.append(hdr)
            else:
                hdr = _alloc_unique_header(base_name, "Modifier", used_headers)
                if base_name not in mod_header_for_name:
                    mod_header_for_name[base_name] = hdr
                modifier_cols.append(hdr)
            used_in_beh.add(hdr)
            cols_for_beh.append(hdr)
        behav_mod_col_map[code] = cols_for_beh

    headers: list[str] = [*fixed_prefix, *modifier_cols, "Comment", *(hdr for hdr, _, _ in indep_entries)]

    mod_col_idx = {name: i for i, name in enumerate(modifier_cols)}
    observations = pj.get(cfg.OBSERVATIONS) or {}
    rows: list[list[Any]] = []

    for oid in obs_ids:
        obs = observations.get(oid)
        if obs is None:
            continue
        disp_oid = label_fn(oid)
        obs_type = obs.get(cfg.TYPE, "")
        obs_vars = obs.get(cfg.INDEPENDENT_VARIABLES) or {}
        events = obs.get(cfg.EVENTS) or []

        # Pair state events chronologically per (subject, behavior, modifier)
        open_starts: dict[tuple[str, str, str], int] = {}
        ev_roles: list[str] = []
        ev_durations: list[str] = [""] * len(events)
        for i, ev in enumerate(events):
            code = ev[cfg.EVENT_BEHAVIOR_FIELD_IDX]
            if code not in state_codes:
                ev_roles.append(cfg.POINT)
                continue
            key = (ev[cfg.EVENT_SUBJECT_FIELD_IDX], code, ev[cfg.EVENT_MODIFIER_FIELD_IDX])
            if key in open_starts:
                start_i = open_starts.pop(key)
                ev_roles.append(cfg.STOP)
                t0 = events[start_i][cfg.EVENT_TIME_FIELD_IDX]
                t1 = ev[cfg.EVENT_TIME_FIELD_IDX]
                if t0 is not None and t1 is not None and not math.isnan(float(t0)) and not math.isnan(float(t1)):
                    ev_durations[start_i] = f"{float(t1) - float(t0):.3f}"
            else:
                open_starts[key] = i
                ev_roles.append(cfg.START)

        for i, ev in enumerate(events):
            t = ev[cfg.EVENT_TIME_FIELD_IDX]
            t_str = "" if (t is None or math.isnan(float(t))) else f"{float(t):.3f}"
            subj = ev[cfg.EVENT_SUBJECT_FIELD_IDX]
            code = ev[cfg.EVENT_BEHAVIOR_FIELD_IDX]
            raw_mod = str(ev[cfg.EVENT_MODIFIER_FIELD_IDX] or "")
            comment = str(ev[cfg.EVENT_COMMENT_FIELD_IDX] or "") if len(ev) > cfg.EVENT_COMMENT_FIELD_IDX else ""
            frame_val = ""
            if obs_type == cfg.MEDIA and len(ev) > 5 and ev[5] not in (None, cfg.NA):
                frame_val = str(ev[5])

            mod_values = [""] * len(modifier_cols)
            if raw_mod:
                parts = raw_mod.split("|")
                mapped_cols = behav_mod_col_map.get(code) or []
                for p_idx, part in enumerate(parts):
                    if p_idx < len(mapped_cols):
                        mod_values[mod_col_idx[mapped_cols[p_idx]]] = part
                    else:
                        fallback_key = f"Modifier #{p_idx + 1}"
                        fallback_hdr = mod_header_for_name.get(fallback_key)
                        if fallback_hdr is None:
                            fallback_hdr = _alloc_unique_header(fallback_key, "Modifier", used_headers)
                            mod_header_for_name[fallback_key] = fallback_hdr
                        if fallback_hdr not in mod_col_idx:
                            mod_col_idx[fallback_hdr] = len(modifier_cols)
                            modifier_cols.append(fallback_hdr)
                            headers.insert(headers.index("Comment"), fallback_hdr)
                            for prev in rows:
                                prev.insert(len(prev) - 1 - len(indep_entries), "")
                            mod_values.append(part)
                        else:
                            mod_values[mod_col_idx[fallback_hdr]] = part

            row: list[Any] = [disp_oid, obs_type, t_str]
            if include_frame_index:
                row.append(frame_val)
            row.extend([subj, code, ev_roles[i], ev_durations[i]])
            row.extend(mod_values)
            row.append(comment)
            for _hdr, raw_lbl, default_v in indep_entries:
                row.append("Masked" if mask_indep_vars else str(obs_vars.get(raw_lbl, default_v)))
            rows.append(row)

    return headers, rows


def _copy_table_tsv(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["\t".join(str(h) for h in headers)] + ["\t".join("" if c is None else str(c) for c in r) for r in rows]
    tsv = "\n".join(lines)
    if (cb := QApplication.clipboard()) is not None:
        cb.setText(tsv)
    return tsv


class ResultsSheetDialog(QDialog):
    """Single-sheet 4-tab Results window (Check | Time budget | Reliability | Export)."""

    def __init__(self, window, *, initial_tab: str = "time_budget", by_category: bool = False, current_only: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent or window)
        self._win, self.pj = window, window.pj
        self._by_category_init, self._current_only = by_category, current_only
        self._excluded_behaviors: set[str] = set()
        self._last_check_data: tuple[list[str], list[list[str]]] = ([], [])
        self._last_tb_data: tuple[list[str], list[list[str]]] = ([], [])
        self._last_irr_report: dict[str, Any] = {}
        self._last_export_data: tuple[list[str], list[list[Any]]] = ([], [])
        self._last_export_skipped_unpaired: list[str] = []
        self._last_fix_unpaired_added = self._last_fix_unpaired_skipped = 0
        self._refreshing_obs = False

        self.setWindowTitle("Results")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMaximizeButtonHint | Qt.WindowType.WindowMinimizeButtonHint)
        self.resize(1180, 720)
        self.setMinimumSize(900, 560)

        self._build_ui()
        self._populate_indep_var_filters()
        self._populate_observations()
        self.tabs.setCurrentIndex(_TAB_INDEX.get(initial_tab, 1))
        self.refresh_all_tabs()

    def _is_blind_mode(self) -> bool:
        return bool(getattr(self._win, "blind_mode_enabled", False) and getattr(self._win, "studio_stage", None) is not None)

    def _display_obs_id(self, oid: str) -> str:
        if self._is_blind_mode():
            return self._win.studio_stage.blind_label_for(oid)
        return oid

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        root.addWidget(splitter, 1)

        # Left Selector Rail
        rail = QWidget(splitter)
        rlay = QVBoxLayout(rail)
        rlay.setContentsMargins(0, 0, 6, 0)
        rlay.setSpacing(6)
        rlay.addWidget(QLabel("<b>Observations</b>", rail))

        self.ed_obs_search = QLineEdit(rail)
        self.ed_obs_search.setPlaceholderText("Filter observations…")
        self.ed_obs_search.textChanged.connect(self._apply_obs_filter)
        rlay.addWidget(self.ed_obs_search)

        vrow = QHBoxLayout()
        self.cb_indep_var_key = QComboBox(rail)
        self.cb_indep_var_key.currentIndexChanged.connect(self._on_indep_var_key_changed)
        self.cb_indep_var_val = QComboBox(rail)
        self.cb_indep_var_val.currentIndexChanged.connect(self._apply_obs_filter)
        vrow.addWidget(self.cb_indep_var_key, 1)
        vrow.addWidget(self.cb_indep_var_val, 1)
        rlay.addLayout(vrow)

        sbar = QHBoxLayout()
        self.btn_sel_all = QPushButton("All", rail)
        self.btn_sel_all.clicked.connect(lambda: self._bulk_check_obs("all"))
        self.btn_sel_none = QPushButton("None", rail)
        self.btn_sel_none.clicked.connect(lambda: self._bulk_check_obs("none"))
        self.btn_sel_coded = QPushButton("Coded", rail)
        self.btn_sel_coded.clicked.connect(lambda: self._bulk_check_obs("coded"))
        for b in (self.btn_sel_all, self.btn_sel_none, self.btn_sel_coded):
            sbar.addWidget(b)
        rlay.addLayout(sbar)

        self.lw_observations = QListWidget(rail)
        self.lw_observations.itemChanged.connect(self._on_obs_checked_changed)
        rlay.addWidget(self.lw_observations, 1)
        self.lb_obs_summary = QLabel("", rail)
        rlay.addWidget(self.lb_obs_summary)

        # Right 4-Tab Panel
        self.tabs = QTabWidget(splitter)
        self._build_check_tab()
        self._build_time_budget_tab()
        self._build_reliability_tab()
        self._build_export_tab()

        splitter.addWidget(rail)
        splitter.addWidget(self.tabs)
        splitter.setSizes([310, 840])

        foot = QHBoxLayout()
        foot.addStretch(1)
        btn_close = QPushButton("Close", self)
        btn_close.clicked.connect(self.accept)
        foot.addWidget(btn_close)
        root.addLayout(foot)

    @staticmethod
    def _make_readonly_table(parent: QWidget, cols: int, headers: list[str] | None = None, *, stretch_last: bool = True) -> QTableWidget:
        tbl = QTableWidget(0, cols, parent)
        if headers:
            tbl.setHorizontalHeaderLabels(headers)
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        if stretch_last:
            tbl.horizontalHeader().setStretchLastSection(True)
        return tbl

    # ---- Tab 0: Check ----
    def _build_check_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)
        bar = QHBoxLayout()
        self.lb_check_summary = QLabel("", tab)
        self.btn_recheck = QPushButton("Re-check", tab)
        self.btn_recheck.clicked.connect(self.refresh_check_tab)
        self.btn_fix_unpaired = QPushButton("Fix unpaired states…", tab)
        self.btn_fix_unpaired.clicked.connect(self.fix_unpaired_selected)
        self.btn_check_copy = QPushButton("Copy Table", tab)
        self.btn_check_copy.clicked.connect(lambda: _copy_table_tsv(*self._last_check_data))
        bar.addWidget(self.lb_check_summary, 1)
        for b in (self.btn_recheck, self.btn_fix_unpaired, self.btn_check_copy):
            bar.addWidget(b)
        lay.addLayout(bar)
        self.tw_check = self._make_readonly_table(tab, 4, ["Severity", "Observation", "Issue", "Details"])
        lay.addWidget(self.tw_check, 1)
        self.tabs.addTab(tab, "Check")

    # ---- Tab 1: Time budget ----
    def _build_time_budget_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)
        bar = QHBoxLayout()
        self.cb_tb_group = QCheckBox("Group observations", tab)
        self.cb_tb_group.setChecked(True)
        self.cb_tb_group.toggled.connect(self.refresh_time_budget_tab)
        self.cb_tb_modifiers = QCheckBox("Include modifiers", tab)
        self.cb_tb_modifiers.toggled.connect(self.refresh_time_budget_tab)
        self.cb_tb_category = QCheckBox("By category", tab)
        self.cb_tb_category.setChecked(self._by_category_init)
        self.cb_tb_category.toggled.connect(self.refresh_time_budget_tab)

        self.btn_excl_behaviors = QPushButton("Subtract excluded (0)", tab)
        self._excl_menu = QMenu(self.btn_excl_behaviors)
        self.excluded_behavior_actions: dict[str, Any] = {}
        state_codes = set(util.state_behavior_codes(self.pj.get(cfg.ETHOGRAM) or {}))
        for code in _all_project_behaviors(self.pj):
            if code not in state_codes:
                continue
            act = self._excl_menu.addAction(code)
            act.setCheckable(True)
            act.toggled.connect(lambda checked, c=code: self._on_excluded_toggled(c, checked))
            self.excluded_behavior_actions[code] = act
        self.btn_excl_behaviors.setMenu(self._excl_menu)

        self.cb_tb_subject = QComboBox(tab)
        self.cb_tb_subject.addItem("All subjects", "")
        for s in _all_project_subjects(self.pj, list((self.pj.get(cfg.OBSERVATIONS) or {}).keys())):
            self.cb_tb_subject.addItem(s, s)
        self.cb_tb_subject.currentIndexChanged.connect(self.refresh_time_budget_tab)

        self.btn_tb_copy = QPushButton("Copy Table", tab)
        self.btn_tb_copy.clicked.connect(lambda: _copy_table_tsv(*self._last_tb_data))
        self.btn_tb_export = QPushButton("Export…", tab)
        self.btn_tb_export.clicked.connect(lambda: self._export_dataset("Time budget", *self._last_tb_data))

        for w in (self.cb_tb_group, self.cb_tb_modifiers, self.cb_tb_category, self.btn_excl_behaviors, self.cb_tb_subject):
            bar.addWidget(w)
        bar.addStretch(1)
        bar.addWidget(self.btn_tb_copy)
        bar.addWidget(self.btn_tb_export)
        lay.addLayout(bar)

        self.lb_tb_summary = QLabel("", tab)
        lay.addWidget(self.lb_tb_summary)
        self.tw_time_budget = self._make_readonly_table(tab, 8)
        lay.addWidget(self.tw_time_budget, 1)
        self.tabs.addTab(tab, "Time budget")

    # ---- Tab 2: Reliability ----
    def _build_reliability_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Obs A:", tab))
        self.cb_irr_obs_a = QComboBox(tab)
        bar.addWidget(self.cb_irr_obs_a)
        bar.addWidget(QLabel("Obs B:", tab))
        self.cb_irr_obs_b = QComboBox(tab)
        bar.addWidget(self.cb_irr_obs_b)
        bar.addWidget(QLabel("Interval (s):", tab))
        self.sb_irr_interval = QDoubleSpinBox(tab)
        self.sb_irr_interval.setRange(0.05, 600.0)
        self.sb_irr_interval.setSingleStep(0.5)
        self.sb_irr_interval.setValue(1.0)
        bar.addWidget(self.sb_irr_interval)
        self.cb_irr_modifiers = QCheckBox("Include modifiers", tab)
        bar.addWidget(self.cb_irr_modifiers)
        self.btn_irr_compute = QPushButton("Compute", tab)
        self.btn_irr_compute.clicked.connect(self.refresh_reliability_tab)
        self.btn_irr_copy_methods = QPushButton("Copy methods text", tab)
        self.btn_irr_copy_methods.clicked.connect(self.copy_methods_text)
        self.btn_irr_copy_table = QPushButton("Copy Table", tab)
        self.btn_irr_copy_table.clicked.connect(self._copy_irr_table)
        bar.addWidget(self.btn_irr_compute)
        bar.addStretch(1)
        bar.addWidget(self.btn_irr_copy_methods)
        bar.addWidget(self.btn_irr_copy_table)
        lay.addLayout(bar)

        self.lb_irr_headline = QLabel("Select two observations and click Compute.", tab)
        lay.addWidget(self.lb_irr_headline)
        self.lb_irr_semantics = QLabel("", tab)
        self.lb_irr_semantics.setWordWrap(True)
        lay.addWidget(self.lb_irr_semantics)

        self.tw_irr_breakdown = self._make_readonly_table(tab, 5, ["Behavior", "Obs A bins", "Obs B bins", "Agreement %", "Binary κ"])
        lay.addWidget(self.tw_irr_breakdown, 1)
        self.tabs.addTab(tab, "Reliability")

    # ---- Tab 3: Export ----
    def _build_export_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("Format:", tab))
        self.cb_exp_format = QComboBox(tab)
        self.cb_exp_format.addItem("Aggregated events (BORIS standard)", EXPORT_FMT_AGGREGATED)
        self.cb_exp_format.addItem("Tidy long (experimental — START/STOP)", EXPORT_FMT_TIDY_LONG)
        self.cb_exp_format.currentIndexChanged.connect(self.refresh_export_tab)
        bar.addWidget(self.cb_exp_format)

        self.cb_exp_indep = QCheckBox("Include independent variables", tab)
        self.cb_exp_indep.setChecked(True)
        self.cb_exp_indep.toggled.connect(self.refresh_export_tab)
        self.cb_exp_frame = QCheckBox("Include frame index", tab)
        self.cb_exp_frame.setChecked(True)
        self.cb_exp_frame.toggled.connect(self.refresh_export_tab)
        self.lb_export_count = QLabel("", tab)
        self.btn_exp_copy = QPushButton("Copy Table", tab)
        self.btn_exp_copy.clicked.connect(lambda: _copy_table_tsv(*self._last_export_data))
        self.btn_exp_save = QPushButton("Export CSV / XLSX…", tab)
        self.btn_exp_save.clicked.connect(self._export_events_clicked)
        for w in (self.cb_exp_indep, self.cb_exp_frame):
            bar.addWidget(w)
        bar.addWidget(self.lb_export_count, 1)
        bar.addWidget(self.btn_exp_copy)
        bar.addWidget(self.btn_exp_save)
        lay.addLayout(bar)

        self.lb_exp_note = QLabel("", tab)
        self.lb_exp_note.setWordWrap(True)
        lay.addWidget(self.lb_exp_note)

        self.tw_export_preview = self._make_readonly_table(tab, 0, stretch_last=False)
        lay.addWidget(self.tw_export_preview, 1)
        self.tabs.addTab(tab, "Export")

    # ---- Observation Selector Logic ----
    def _populate_indep_var_filters(self) -> None:
        self.cb_indep_var_key.blockSignals(True)
        self.cb_indep_var_key.clear()
        if self._is_blind_mode():
            self.cb_indep_var_key.addItem("Hidden (Blind Mode)", "")
            self.cb_indep_var_key.setEnabled(False)
            self.cb_indep_var_key.blockSignals(False)
            self.cb_indep_var_val.blockSignals(True)
            self.cb_indep_var_val.clear()
            self.cb_indep_var_val.addItem("Masked", "")
            self.cb_indep_var_val.setEnabled(False)
            self.cb_indep_var_val.blockSignals(False)
            return
        self.cb_indep_var_key.setEnabled(True)
        self.cb_indep_var_key.addItem("All variables", "")
        for k in util.sorted_keys(self.pj.get(cfg.INDEPENDENT_VARIABLES) or {}):
            if lbl := (self.pj[cfg.INDEPENDENT_VARIABLES][k] or {}).get("label"):
                self.cb_indep_var_key.addItem(lbl, lbl)
        self.cb_indep_var_key.blockSignals(False)
        self._on_indep_var_key_changed()

    def _on_indep_var_key_changed(self) -> None:
        key = self.cb_indep_var_key.currentData() or ""
        self.cb_indep_var_val.blockSignals(True)
        self.cb_indep_var_val.clear()
        self.cb_indep_var_val.addItem("Any value", "")
        if key:
            vals = sorted(
                {
                    str((obs.get(cfg.INDEPENDENT_VARIABLES) or {}).get(key, ""))
                    for obs in (self.pj.get(cfg.OBSERVATIONS) or {}).values()
                    if str((obs.get(cfg.INDEPENDENT_VARIABLES) or {}).get(key, "")) != ""
                }
            )
            for v in vals:
                self.cb_indep_var_val.addItem(v, v)
        self.cb_indep_var_val.setEnabled(bool(key))
        self.cb_indep_var_val.blockSignals(False)
        self._apply_obs_filter()

    def _populate_observations(self, keep_checked: set[str] | None = None) -> None:
        self._refreshing_obs = True
        try:
            self.lw_observations.clear()
            obs_map = self.pj.get(cfg.OBSERVATIONS) or {}
            etho = self.pj.get(cfg.ETHOGRAM) or {}
            active_id = getattr(self._win, "observationId", "")
            coded_ids = [oid for oid in sorted(obs_map) if obs_map[oid].get(cfg.EVENTS)]
            for oid in sorted(obs_map):
                obs = obs_map[oid]
                n_ev = len(obs.get(cfg.EVENTS) or ())
                status = "Empty" if n_ev == 0 else ("⚠ Unpaired" if _obs_has_unpaired(etho, obs) else "OK")
                item = QListWidgetItem(f"{self._display_obs_id(oid)}  [{obs.get(cfg.TYPE, '')}] · {n_ev} ev · {status}")
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setData(Qt.ItemDataRole.UserRole, oid)
                if keep_checked is not None:
                    checked = oid in keep_checked
                elif active_id:
                    checked = oid == active_id
                else:
                    checked = (oid in coded_ids) if coded_ids else True
                item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                self.lw_observations.addItem(item)
            self._apply_obs_filter(refresh=False)
            self._sync_reliability_selectors()
        finally:
            self._refreshing_obs = False

    def _apply_obs_filter(self, *, refresh: bool = True) -> None:
        q = self.ed_obs_search.text().strip().casefold()
        vkey = self.cb_indep_var_key.currentData() or ""
        vval = self.cb_indep_var_val.currentData() or ""
        obs_map = self.pj.get(cfg.OBSERVATIONS) or {}
        visible_n = 0
        for i in range(self.lw_observations.count()):
            item = self.lw_observations.item(i)
            oid = item.data(Qt.ItemDataRole.UserRole)
            obs = obs_map.get(oid) or {}
            match_q = not q or q in item.text().casefold()
            match_v = True
            if vkey and vval:
                match_v = str((obs.get(cfg.INDEPENDENT_VARIABLES) or {}).get(vkey, "")) == vval
            show = match_q and match_v
            item.setHidden(not show)
            if show:
                visible_n += 1
        self._update_obs_summary(visible_n)
        if refresh and not self._refreshing_obs:
            self._sync_reliability_selectors()
            self.refresh_all_tabs()

    def _update_obs_summary(self, visible_n: int | None = None) -> None:
        checked = self.checked_observation_ids()
        total = self.lw_observations.count()
        vis = visible_n if visible_n is not None else sum(not self.lw_observations.item(i).isHidden() for i in range(total))
        self.lb_obs_summary.setText(f"{len(checked)} selected · {vis}/{total} shown")

    def _bulk_check_obs(self, mode: str) -> None:
        self._refreshing_obs = True
        try:
            obs_map = self.pj.get(cfg.OBSERVATIONS) or {}
            for i in range(self.lw_observations.count()):
                item = self.lw_observations.item(i)
                if item.isHidden():
                    continue
                oid = item.data(Qt.ItemDataRole.UserRole)
                if mode == "all":
                    state = Qt.CheckState.Checked
                elif mode == "none":
                    state = Qt.CheckState.Unchecked
                else:
                    state = Qt.CheckState.Checked if (obs_map.get(oid) or {}).get(cfg.EVENTS) else Qt.CheckState.Unchecked
                item.setCheckState(state)
        finally:
            self._refreshing_obs = False
        self._update_obs_summary()
        self._sync_reliability_selectors()
        self.refresh_all_tabs()

    def checked_observation_ids(self) -> list[str]:
        out: list[str] = []
        for i in range(self.lw_observations.count()):
            item = self.lw_observations.item(i)
            if not item.isHidden() and item.checkState() == Qt.CheckState.Checked:
                out.append(item.data(Qt.ItemDataRole.UserRole))
        return out

    def _on_obs_checked_changed(self, _item: QListWidgetItem) -> None:
        if self._refreshing_obs:
            return
        self._update_obs_summary()
        self._sync_reliability_selectors()
        self.refresh_all_tabs()

    def _clear_reliability_view(self, message: str) -> None:
        self.lb_irr_headline.setText(message)
        self.lb_irr_semantics.setText("")
        self.tw_irr_breakdown.setRowCount(0)
        self._last_irr_report = {}

    def _sync_reliability_selectors(self) -> None:
        checked = self.checked_observation_ids()
        cur_a, cur_b = self.cb_irr_obs_a.currentData(), self.cb_irr_obs_b.currentData()
        has_pair = len(checked) >= 2
        for cb in (self.cb_irr_obs_a, self.cb_irr_obs_b):
            cb.blockSignals(True)
            cb.clear()
            if has_pair:
                for oid in checked:
                    cb.addItem(self._display_obs_id(oid), oid)
            cb.setEnabled(has_pair)
            cb.blockSignals(False)
        self.btn_irr_compute.setEnabled(has_pair)
        if not has_pair:
            self._clear_reliability_view("Select at least 2 observations in the left list to compute reliability.")
            return
        if cur_a in checked:
            self.cb_irr_obs_a.setCurrentIndex(checked.index(cur_a))
        else:
            self.cb_irr_obs_a.setCurrentIndex(0)
        chosen_a = self.cb_irr_obs_a.currentData()
        if cur_b in checked and cur_b != chosen_a:
            self.cb_irr_obs_b.setCurrentIndex(checked.index(cur_b))
        else:
            other_idx = next((i for i, oid in enumerate(checked) if oid != chosen_a), 0)
            self.cb_irr_obs_b.setCurrentIndex(other_idx)

    _sync_irr_combos = _sync_reliability_selectors

    # ---- Tab Refreshers ----
    @staticmethod
    def _fill_table(table: QTableWidget, headers: list[str], rows: list[list[Any]]) -> None:
        table.setRowCount(0)
        table.setColumnCount(len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setRowCount(len(rows))
        for r, vals in enumerate(rows):
            for c, v in enumerate(vals):
                table.setItem(r, c, QTableWidgetItem("" if v is None else str(v)))
        table.resizeColumnsToContents()

    def refresh_all_tabs(self) -> None:
        self.refresh_check_tab()
        self.refresh_time_budget_tab()
        self.refresh_export_tab()
        self._sync_reliability_selectors()
        if len(self.checked_observation_ids()) >= 2 and self.cb_irr_obs_a.currentData() != self.cb_irr_obs_b.currentData():
            self.refresh_reliability_tab()

    def refresh_check_tab(self) -> None:
        obs_ids = self.checked_observation_ids()
        blocking, advisories = diagnose_observations(
            self.pj, obs_ids, project_file_name=getattr(self._win, "projectFileName", "")
        )
        headers = ["Severity", "Observation", "Issue", "Details"]
        blind = self._is_blind_mode()
        obs_map = self.pj.get(cfg.OBSERVATIONS, {})
        rows = []
        for d in blocking + advisories:
            raw_oid = d["obs_id"]
            disp_oid = self._display_obs_id(raw_oid) if raw_oid in obs_map else raw_oid
            details = "Media file missing (masked in Blind Mode)" if (blind and d["issue"] == "Missing media file") else d["details"]
            rows.append([d["severity"], disp_oid, d["issue"], details])
        self._last_check_data = (headers, rows)
        self._fill_table(self.tw_check, headers, rows)
        has_unpaired = any("Unpaired" in d["issue"] for d in blocking)
        self.btn_fix_unpaired.setEnabled(has_unpaired)
        self.lb_check_summary.setText(
            f"<b>Blocking errors:</b> {len(blocking)}  ·  <b>Advisories:</b> {len(advisories)}"
            if obs_ids
            else "Select one or more observations on the left to run checks."
        )

    def fix_unpaired_selected(self) -> int:
        obs_ids = self.checked_observation_ids()
        etho = self.pj.get(cfg.ETHOGRAM) or {}
        obs_map = self.pj.get(cfg.OBSERVATIONS) or {}
        total_added = 0
        total_skipped = 0
        fixed_active = False
        fixed_closed = False
        active_oid = getattr(self._win, "observationId", "")

        for oid in obs_ids:
            obs = obs_map.get(oid)
            if not obs or not _obs_has_unpaired(etho, obs):
                continue
            events = obs.get(cfg.EVENTS) or []
            media_end = _obs_media_end_time(obs)
            if media_end is not None:
                fix_t = media_end
                all_unpaired = project_functions._fix_unpaired_state_events(etho, events, fix_t, dec("0.001"), clamp_max=False)
                to_add = project_functions.fix_unpaired_state_events(etho, obs, fix_t, clamp_max=True)
                total_skipped += max(0, len(all_unpaired) - len(to_add))
            else:
                valid_t = [
                    ev[cfg.EVENT_TIME_FIELD_IDX]
                    for ev in events
                    if ev[cfg.EVENT_TIME_FIELD_IDX] is not None and not math.isnan(float(ev[cfg.EVENT_TIME_FIELD_IDX]))
                ]
                last_ev_t = max(valid_t) if valid_t else dec("0.000")
                last_dec = last_ev_t if isinstance(last_ev_t, dec) else dec(str(last_ev_t))
                fix_t = last_dec + dec("0.001")
                to_add = project_functions.fix_unpaired_state_events(etho, obs, fix_t, clamp_max=True)
            if not to_add:
                continue
            obs_type = obs.get(cfg.TYPE, cfg.MEDIA)
            n_fields = len(cfg.PJ_EVENTS_FIELDS.get(obs_type, cfg.MEDIA_PJ_EVENTS_FIELDS))
            normalized = []
            for ev in to_add:
                row = list(ev[:n_fields])
                while len(row) < n_fields:
                    row.append(cfg.NA)
                normalized.append(row)

            if oid == active_oid:
                store = self._win.get_event_store(oid) if hasattr(self._win, "get_event_store") else event_store_mod.for_window(self._win, oid)
                with event_undo.capture_deltas(self._win, store, "Fix unpaired states"):
                    for row in normalized:
                        store.insert(row, keep_sorted=True)
                fixed_active = True
                if (ci := getattr(self._win, "coding_inspector", None)) is not None:
                    ci.refresh_active_states()
                    ci.refresh_events_header()
                workspace_ux.update_unpaired_badge(self._win)
            else:
                existing = event_store_mod.lookup_store(obs[cfg.EVENTS])
                store = existing if existing is not None else event_store_mod.EventStore(obs[cfg.EVENTS], obs_type)
                try:
                    for row in normalized:
                        store.insert(row, keep_sorted=True)
                finally:
                    if existing is None:
                        store.detach()
                fixed_closed = True
            total_added += len(normalized)

        self._last_fix_unpaired_added = total_added
        self._last_fix_unpaired_skipped = total_skipped

        if total_added:
            prev_checked = set(obs_ids)
            if fixed_closed and hasattr(self._win, "project_changed"):
                self._win.project_changed()
            elif fixed_active:
                if event_undo.has_undo_stack(self._win) and hasattr(self._win, "project_changed"):
                    event_undo.mark_undoable_change(self._win)
                elif hasattr(self._win, "project_changed"):
                    self._win.project_changed()
            self._populate_observations(keep_checked=prev_checked)
            self.refresh_all_tabs()

        if total_skipped:
            self.lb_check_summary.setText(
                f"{self.lb_check_summary.text()}  ·  Fixed {total_added} unpaired state(s); "
                f"skipped {total_skipped} starting at/after media end."
            )
        elif total_added:
            self.lb_check_summary.setText(f"{self.lb_check_summary.text()}  ·  Fixed {total_added} unpaired state(s).")
        return total_added

    def _on_excluded_toggled(self, code: str, checked: bool) -> None:
        if checked:
            self._excluded_behaviors.add(code)
        else:
            self._excluded_behaviors.discard(code)
        self.btn_excl_behaviors.setText(f"Subtract excluded ({len(self._excluded_behaviors)})")
        self.refresh_time_budget_tab()

    def set_excluded_behaviors(self, codes: list[str] | set[str]) -> None:
        self._excluded_behaviors = set(codes)
        for code, act in self.excluded_behavior_actions.items():
            act.blockSignals(True)
            act.setChecked(code in self._excluded_behaviors)
            act.blockSignals(False)
        self.btn_excl_behaviors.setText(f"Subtract excluded ({len(self._excluded_behaviors)})")
        self.refresh_time_budget_tab()

    def refresh_time_budget_tab(self) -> None:
        obs_ids = self.checked_observation_ids()
        subj = self.cb_tb_subject.currentData() or ""
        headers, rows, total_s = compute_time_budget_table(
            self.pj, obs_ids,
            group_observations=self.cb_tb_group.isChecked(), include_modifiers=self.cb_tb_modifiers.isChecked(),
            by_category=self.cb_tb_category.isChecked(), excluded_behaviors=sorted(self._excluded_behaviors),
            selected_subjects=[subj] if subj else None, obs_label_fn=self._display_obs_id,
        )
        self._last_tb_data = (headers, rows)
        self._fill_table(self.tw_time_budget, headers, rows)
        excl_note = f"  ·  Excluded from denominator: {', '.join(sorted(self._excluded_behaviors))}" if self._excluded_behaviors else ""
        self.lb_tb_summary.setText(f"{len(obs_ids)} observation(s)  ·  Total duration: {total_s:.3f} s{excl_note}")

    @staticmethod
    def _irr_breakdown_rows(rep: dict[str, Any]) -> list[list[str]]:
        return [
            [b["behavior"], str(b["obs_a_bins"]), str(b["obs_b_bins"]), f"{b['agreement_pct']:.1f}%", _fmt_binary_kappa(b["kappa"])]
            for b in rep.get("per_behavior", ())
        ]

    def refresh_reliability_tab(self) -> dict[str, Any]:
        if len(self.checked_observation_ids()) < 2:
            self._clear_reliability_view("Select at least 2 observations in the left list to compute reliability.")
            return {}
        obs_a, obs_b = self.cb_irr_obs_a.currentData() or "", self.cb_irr_obs_b.currentData() or ""
        if not obs_a or not obs_b or obs_a == obs_b:
            self._clear_reliability_view("Select two different observations to compute reliability.")
            return {}
        rep = compute_reliability_report(
            self.pj, obs_a, obs_b, interval=dec(f"{self.sb_irr_interval.value():.3f}"),
            include_modifiers=self.cb_irr_modifiers.isChecked(), obs_label_fn=self._display_obs_id,
        )
        self._last_irr_report = rep
        if "error" in rep:
            self.lb_irr_headline.setText(f"Reliability error: {rep['error']}")
            return rep
        k_val, nw_val = rep["kappa"], rep["nw_identity"]
        k_str = f"{k_val:.3f}" if isinstance(k_val, (int, float)) and k_val != -100 and not math.isnan(float(k_val)) else "NA"
        nw_str = f"{nw_val:.1f}%" if isinstance(nw_val, (int, float)) and nw_val != -100 and not math.isnan(float(nw_val)) else "NA"
        self.lb_irr_headline.setText(f"<b>Cohen's κ:</b> {k_str}    ·    <b>Needleman-Wunsch identity:</b> {nw_str}")
        self.lb_irr_semantics.setText(rep["semantics"])
        self._fill_table(self.tw_irr_breakdown, ["Behavior", "Obs A bins", "Obs B bins", "Agreement %", "Binary κ"], self._irr_breakdown_rows(rep))
        return rep

    def copy_methods_text(self) -> str:
        txt = self._last_irr_report.get("methods_text", "")
        if txt and (cb := QApplication.clipboard()) is not None:
            cb.setText(txt)
        return txt

    def _copy_irr_table(self) -> str:
        return _copy_table_tsv(["Behavior", "Obs A bins", "Obs B bins", "Agreement %", "Binary κ"], self._irr_breakdown_rows(self._last_irr_report))

    def export_format(self) -> str:
        return str(self.cb_exp_format.currentData() or EXPORT_FMT_AGGREGATED)

    def refresh_export_tab(self) -> None:
        obs_ids = self.checked_observation_ids()
        is_tidy = self.export_format() == EXPORT_FMT_TIDY_LONG
        self.cb_exp_indep.setVisible(is_tidy)
        self.cb_exp_frame.setVisible(is_tidy)

        if is_tidy:
            headers, rows = build_tidy_long_export(
                self.pj, obs_ids, include_indep_vars=self.cb_exp_indep.isChecked(),
                include_frame_index=self.cb_exp_frame.isChecked(), obs_label_fn=self._display_obs_id, mask_indep_vars=self._is_blind_mode(),
            )
            skipped_unpaired: list[str] = []
            self.lb_exp_note.setText("Experimental boris-next format (separate START/STOP rows and named modifier columns — differs from upstream BORIS).")
        else:
            headers, rows, skipped_unpaired = build_boris_aggregated_export(
                self.pj, obs_ids, obs_label_fn=self._display_obs_id, mask_blind=self._is_blind_mode()
            )
            note = "Standard BORIS Aggregated events format (1 row per state interval, compatible with upstream BORIS)."
            if skipped_unpaired:
                note += f"  ·  Skipped {len(skipped_unpaired)} observation(s) with unpaired states (fix in Check tab)."
            self.lb_exp_note.setText(note)

        self._last_export_data, self._last_export_skipped_unpaired = (headers, rows), skipped_unpaired
        preview = rows[:200]
        self._fill_table(self.tw_export_preview, headers, preview)
        extra = f" (showing first {len(preview)})" if len(rows) > len(preview) else ""
        self.lb_export_count.setText(f"{len(rows)} row(s){extra}")

    def _export_events_clicked(self) -> bool:
        headers, rows = self._last_export_data
        if not rows and self._last_export_skipped_unpaired:
            QMessageBox.warning(self, cfg.programName, "All selected observations have unpaired state events. Fix them in the Check tab before exporting Aggregated events.")
            return False
        title = "Events" if self.export_format() == EXPORT_FMT_TIDY_LONG else "Aggregated events"
        return self._export_dataset(title, headers, rows)

    def _export_dataset(self, title: str, headers: list[str], rows: list[list[Any]]) -> bool:
        filters = "Comma Separated Values (*.csv);;Tab Separated Values (*.tsv);;Microsoft Excel (*.xlsx);;OpenDocument Spreadsheet (*.ods)"
        file_name, selected_filter = QFileDialog.getSaveFileName(self, f"Export {title}", "", filters)
        if not file_name:
            return False
        ext_map = {"csv": cfg.CSV_EXT, "tsv": cfg.TSV_EXT, "xlsx": cfg.XLSX_EXT, "ods": cfg.ODS_EXT}
        suffix = Path(file_name).suffix.lstrip(".").lower()
        if suffix not in ext_map:
            for key in ("csv", "tsv", "xlsx", "ods"):
                if f"*.{key}" in selected_filter:
                    suffix, file_name = key, f"{file_name}.{key}"
                    break
        ds = tablib.Dataset(title=title[:31])
        ds.headers = list(headers)
        for row in rows:
            ds.append(list(row))
        ok, msg = export_observation.dataset_write(ds, file_name, ext_map.get(suffix, cfg.CSV_EXT))
        if not ok:
            QMessageBox.critical(self, cfg.programName, msg or "Export failed.")
        return bool(ok)


def open_results_sheet(window, *, initial_tab: str = "time_budget", by_category: bool = False, current_only: bool = False) -> ResultsSheetDialog | None:
    if not getattr(window, "pj", None) or not window.pj.get(cfg.OBSERVATIONS):
        QMessageBox.information(window, cfg.programName, "No observations available in the current project.")
        return None
    dlg = ResultsSheetDialog(window, initial_tab=initial_tab, by_category=by_category, current_only=current_only, parent=window)
    window._last_results_sheet = dlg
    dlg.exec()
    return dlg
