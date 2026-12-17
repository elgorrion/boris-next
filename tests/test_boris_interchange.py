"""Canonical bidirectional .boris interchange and legacy migration tests (upstream BORIS 10.0.4 contract)."""

import gzip
import json
import math
import os
import pickle
import shutil
from decimal import Decimal as dec
from pathlib import Path

import pytest

from boris import config as cfg
from boris import project_functions as pf
from boris import project_import_export as pie

INTERCHANGE_DIR = Path(__file__).resolve().parent / "files" / "interchange"


def assert_canonical_equal(actual: object, expected: object, path: str = "root") -> None:
    """Assert exact structural, value, scale, NaN, and type equality."""
    assert type(actual) is type(expected), f"{path}: type {type(actual).__name__} != {type(expected).__name__}"

    if isinstance(expected, dec):
        assert isinstance(actual, dec)
        if expected.is_nan():
            assert actual.is_nan(), f"{path}: expected Decimal('NaN'), got {actual!r}"
        else:
            assert not actual.is_nan(), f"{path}: expected {expected!r}, got Decimal('NaN')"
            assert actual == expected, f"{path}: {actual!r} != {expected!r}"
            assert actual.as_tuple() == expected.as_tuple(), f"{path}: Decimal scale {actual!r} != {expected!r}"
        return

    if isinstance(expected, float):
        assert isinstance(actual, float)
        if math.isnan(expected):
            assert math.isnan(actual), f"{path}: expected float('nan'), got {actual!r}"
        else:
            assert actual == expected, f"{path}: {actual!r} != {expected!r}"
        return

    if isinstance(expected, dict):
        assert isinstance(actual, dict)
        assert set(actual.keys()) == set(expected.keys()), f"{path}: keys {set(actual.keys())} != {set(expected.keys())}"
        for key in expected:
            assert_canonical_equal(actual[key], expected[key], f"{path}[{key!r}]")
        return

    if isinstance(expected, list):
        assert isinstance(actual, list)
        assert len(actual) == len(expected), f"{path}: len {len(actual)} != {len(expected)}"
        for idx, (a_item, e_item) in enumerate(zip(actual, expected)):
            assert_canonical_equal(a_item, e_item, f"{path}[{idx}]")
        return

    assert actual == expected, f"{path}: {actual!r} != {expected!r}"


def assert_canonical_json_equal(raw_actual: str, raw_expected: str) -> None:
    """Compare two JSON payloads with exact type and NaN semantics."""
    assert_canonical_equal(json.loads(raw_actual), json.loads(raw_expected), "json")


def _round_trip_both_formats(pj: dict, golden_path: Path, tmp_path: Path) -> None:
    """Write pj to .boris and .boris.gz, assert canonical JSON/byte parity, and verify reload equality."""
    golden_text = golden_path.read_text(encoding="utf-8")
    _, golden_changed, golden_pj, golden_msg = pf.open_project_json(str(golden_path))
    assert golden_changed is False
    assert golden_msg == ""

    for indent in (2, None):
        stem = f"roundtrip_indent_{indent}"
        boris_out = tmp_path / f"{stem}.boris"
        gz_out = tmp_path / f"{stem}.boris.gz"

        pf.write_project_json(str(boris_out), pj, indent)
        pf.write_project_json(str(gz_out), pj, indent)

        boris_bytes = boris_out.read_bytes()
        gz_decompressed = gzip.decompress(gz_out.read_bytes())
        assert gz_decompressed == boris_bytes

        if indent == 2:
            assert boris_bytes.decode("utf-8") == golden_text
        else:
            assert_canonical_json_equal(boris_bytes.decode("utf-8"), golden_text)

        for out_file in (boris_out, gz_out):
            ret_path, changed, reloaded, msg = pf.open_project_json(str(out_file))
            assert ret_path == str(out_file)
            assert changed is False
            assert msg == ""
            assert_canonical_equal(reloaded, golden_pj)


def test_canonical_helper_strictness() -> None:
    assert_canonical_equal({"t": dec("NaN"), "f": float("nan"), "v": dec("1.200")}, {"t": dec("NaN"), "f": float("nan"), "v": dec("1.200")})

    with pytest.raises(AssertionError):
        assert_canonical_equal(dec("NaN"), float("nan"))
    with pytest.raises(AssertionError):
        assert_canonical_equal(dec("1.2"), dec("1.200"))
    with pytest.raises(AssertionError):
        assert_canonical_equal(True, 1)


def test_canonical_media_and_live_round_trip(tmp_path: Path) -> None:
    golden_path = INTERCHANGE_DIR / "canonical_media_live.boris"
    ret_path, changed, pj, msg = pf.open_project_json(str(golden_path))

    assert ret_path == str(golden_path)
    assert changed is False
    assert msg == ""
    assert pj[cfg.PROJECT_VERSION] == cfg.project_format_version

    # MEDIA core: point & state events, modifiers, Unicode comment, time offset, frame index variants, ties
    media_core = pj[cfg.OBSERVATIONS]["media_core"]
    assert media_core[cfg.TYPE] == cfg.MEDIA
    assert_canonical_equal(media_core[cfg.TIME_OFFSET], dec("12.5"))
    assert media_core[cfg.MEDIA_CREATION_DATE_AS_OFFSET] is False
    assert_canonical_equal(
        media_core[cfg.EVENTS],
        [
            [dec("1.234"), "alpha", "groom", "self", "start groom", 31],
            [dec("2.500"), "alpha", "jump", "left|low,high", "Mélodie — café", cfg.NA],
            [dec("2.500"), "alpha", "jump", "right|high", "same-key tie second", None],
            [dec("2.500"), "beta", "jump", "left|low", "legacy 5-elem no frame"],
            [dec("4.000"), "alpha", "groom", "self", "stop groom", 100],
        ],
    )

    # State START/STOP pairing + 5-element missing frame index padded to NA at runtime
    flagged = pf.events_start_stop(pj[cfg.ETHOGRAM], media_core[cfg.EVENTS], cfg.MEDIA)
    assert [row[-1] for row in flagged] == [cfg.START, cfg.POINT, cfg.POINT, cfg.POINT, cfg.STOP]
    assert [row[5] for row in flagged] == [31, cfg.NA, None, cfg.NA, 100]

    # MEDIA with MEDIA_CREATION_DATE_AS_OFFSET enabled + negative time offset + epoch timestamps
    media_creation = pj[cfg.OBSERVATIONS]["media_creation_offset"]
    assert media_creation[cfg.MEDIA_CREATION_DATE_AS_OFFSET] is True
    assert_canonical_equal(media_creation[cfg.TIME_OFFSET], dec("-5.25"))
    assert media_creation[cfg.MEDIA_INFO][cfg.MEDIA_CREATION_TIME] == {"field.mp4": 1700000000.0}
    assert_canonical_equal(
        media_creation[cfg.EVENTS],
        [
            [dec("1700000001.250"), "alpha", "jump", "left|low", "epoch timestamp", 37],
            [dec("1700000005.500"), "beta", "groom", "partner", "start", 165],
            [dec("1700000009.750"), "beta", "groom", "partner", "stop", 292],
        ],
    )

    # MEDIA single NaN timestamp event
    media_nan = pj[cfg.OBSERVATIONS]["media_nan_single"]
    assert_canonical_equal(media_nan[cfg.TIME_OFFSET], dec("0.0"))
    assert_canonical_equal(media_nan[cfg.EVENTS], [[dec("NaN"), "alpha", "jump", "left|low", "nan media timestamp", cfg.NA]])

    # LIVE observation: schema, offset, ties, START/STOP
    live_core = pj[cfg.OBSERVATIONS]["live_core"]
    assert live_core[cfg.TYPE] == cfg.LIVE
    assert_canonical_equal(live_core[cfg.TIME_OFFSET], dec("3.75"))
    assert live_core[cfg.SCAN_SAMPLING_TIME] == 10
    assert live_core[cfg.START_FROM_CURRENT_TIME] is False
    assert live_core[cfg.START_FROM_CURRENT_EPOCH_TIME] is False
    assert_canonical_equal(
        live_core[cfg.EVENTS],
        [
            [dec("0.500"), "alpha", "groom", "self", "live start"],
            [dec("2.000"), "alpha", "jump", "left|low", "tie 1"],
            [dec("2.000"), "alpha", "jump", "right|high", "tie 2"],
            [dec("2.000"), "beta", "jump", "left|low", "tie beta"],
            [dec("5.125"), "alpha", "groom", "self", "live stop"],
        ],
    )
    assert [row[-1] for row in pf.events_start_stop(pj[cfg.ETHOGRAM], live_core[cfg.EVENTS], cfg.LIVE)] == [
        cfg.START,
        cfg.POINT,
        cfg.POINT,
        cfg.POINT,
        cfg.STOP,
    ]

    _round_trip_both_formats(pj, golden_path, tmp_path)


def test_canonical_boris_gz_fixture_interchange(tmp_path: Path) -> None:
    plain_path = INTERCHANGE_DIR / "canonical_media_live.boris"
    gz_path = INTERCHANGE_DIR / "canonical_media_live.boris.gz"

    assert gzip.decompress(gz_path.read_bytes()) == plain_path.read_bytes()

    _, plain_changed, plain_pj, plain_msg = pf.open_project_json(str(plain_path))
    ret_path, gz_changed, gz_pj, gz_msg = pf.open_project_json(str(gz_path))

    assert ret_path == str(gz_path)
    assert plain_changed is False and gz_changed is False
    assert plain_msg == "" and gz_msg == ""
    assert_canonical_equal(gz_pj, plain_pj)

    _round_trip_both_formats(gz_pj, plain_path, tmp_path)


def test_canonical_images_v86_round_trip(tmp_path: Path) -> None:
    golden_path = INTERCHANGE_DIR / "canonical_images_v86.boris"
    ret_path, changed, pj, msg = pf.open_project_json(str(golden_path))

    assert ret_path == str(golden_path)
    assert changed is False
    assert msg == ""
    assert pj[cfg.PROJECT_VERSION] == "8.6"

    images_no_time = pj[cfg.OBSERVATIONS]["images_no_time"]
    assert images_no_time[cfg.TYPE] == cfg.IMAGES
    assert images_no_time[cfg.DIRECTORIES_LIST] == ["frames/set_a"]
    assert images_no_time[cfg.USE_EXIF_DATE] is False
    assert images_no_time[cfg.TIME_LAPSE] == 0
    assert images_no_time[cfg.IMAGE_DISPLAY_DURATION] == 2
    assert_canonical_equal(
        images_no_time[cfg.EVENTS],
        [
            [dec("NaN"), "alpha", "groom", "self", "img 1", 0, "frames/set_a/img_001.jpg"],
            [dec("NaN"), "beta", "jump", "right|high", "img 2", 1, "frames/set_a/img_002.jpg"],
            [dec("NaN"), "alpha", "groom", "self", "img 3", 2, "frames/set_a/img_003.jpg"],
        ],
    )

    # IMAGES observations preserve original event order (open_project_json sorts only LIVE/MEDIA)
    images_timed = pj[cfg.OBSERVATIONS]["images_timed"]
    assert images_timed[cfg.TYPE] == cfg.IMAGES
    assert images_timed[cfg.USE_EXIF_DATE] is True
    assert images_timed[cfg.SUBSTRACT_FIRST_EXIF_DATE] is True
    assert images_timed[cfg.TIME_LAPSE] == 5
    assert_canonical_equal(images_timed[cfg.TIME_OFFSET], dec("1.5"))
    assert_canonical_equal(
        images_timed[cfg.EVENTS],
        [
            [dec("10.000"), "beta", "jump", "left|low", "second chronologically", 1, "frames/set_b/img_002.jpg"],
            [dec("5.000"), "alpha", "jump", "right|high", "first chronologically", 0, "frames/set_b/img_001.jpg"],
            [dec("NaN"), "alpha", "jump", "left|high", "missing exif", 2, "frames/set_b/img_003.jpg"],
        ],
    )

    _round_trip_both_formats(pj, golden_path, tmp_path)


def test_unsorted_and_subms_quantization_normalization(tmp_path: Path) -> None:
    input_path = INTERCHANGE_DIR / "unsorted_subms_input.boris"
    golden_path = INTERCHANGE_DIR / "unsorted_subms.golden.boris"

    ret_path, changed, pj, msg = pf.open_project_json(str(input_path))
    assert ret_path == str(input_path)
    assert changed is False
    assert msg == ""

    # First load converts time offset via Decimal(str(val)) (not quantized until write) and null -> Decimal("0.000")
    media_obs = pj[cfg.OBSERVATIONS]["media_unsorted"]
    live_obs = pj[cfg.OBSERVATIONS]["live_unsorted"]
    assert_canonical_equal(media_obs[cfg.TIME_OFFSET], dec("12.3456"))
    assert_canonical_equal(live_obs[cfg.TIME_OFFSET], dec("0.000"))

    # Events are quantized to ms BEFORE sorting; equal-key ties (2.5002 then 2.5001 -> both 2.500) keep input order
    assert_canonical_equal(
        media_obs[cfg.EVENTS],
        [
            [dec("-1.235"), "alpha", "jump", "left|high", "negative quantized"],
            [dec("0.000"), "alpha", "jump", "left|low", "integer zero", 0],
            [dec("1.234"), "alpha", "groom", "self", "round half-even down", 30],
            [dec("1.235"), "alpha", "groom", "self", "round up", cfg.NA],
            [dec("1.236"), "alpha", "jump", "left|low", "round half-even up", 31],
            [dec("2.500"), "alpha", "jump", "left|low", "tie alpha 1", 62],
            [dec("2.500"), "alpha", "jump", "right|high", "tie alpha 2", None],
            [dec("2.500"), "beta", "jump", "left|low", "tie beta", 63],
        ],
    )
    assert_canonical_equal(
        live_obs[cfg.EVENTS],
        [
            [dec("1.001"), "alpha", "groom", "self", "first by code"],
            [dec("1.001"), "alpha", "jump", "right|low", "second"],
            [dec("3.000"), "beta", "jump", "left|low", "third"],
        ],
    )

    # Save -> reload matches captured upstream 10.0.4 golden (where time offsets round to 12.346 and 0.0)
    _round_trip_both_formats(pj, golden_path, tmp_path)


@pytest.mark.parametrize("fixture_name", ["canonical_media_live.boris", "canonical_images_v86.boris"])
def test_unknown_extra_fields_preserved_round_trip(fixture_name: str, tmp_path: Path) -> None:
    source_path = INTERCHANGE_DIR / fixture_name
    _, _, pj, _ = pf.open_project_json(str(source_path))

    out_boris = tmp_path / "extra.boris"
    out_gz = tmp_path / "extra.boris.gz"
    pf.write_project_json(str(out_boris), pj, 2)
    pf.write_project_json(str(out_gz), pj, 2)

    for candidate in (out_boris, out_gz):
        _, changed, reloaded, msg = pf.open_project_json(str(candidate))
        assert changed is False
        assert msg == ""
        assert_canonical_equal(reloaded["x_custom_root"], {"schema_tag": "interchange-v1", "flags": [True, 42]})
        assert_canonical_equal(reloaded[cfg.SUBJECTS]["0"]["x_subject_meta"], {"ring_id": "B42"})
        assert_canonical_equal(reloaded[cfg.ETHOGRAM]["0"]["x_behavior_meta"], {"ontology_id": "ETH:001"})
        assert_canonical_equal(reloaded[cfg.ETHOGRAM]["0"][cfg.MODIFIERS]["0"]["x_mod_extra"], 7)

        if fixture_name == "canonical_media_live.boris":
            assert_canonical_equal(
                reloaded[cfg.OBSERVATIONS]["media_core"]["x_obs_meta"],
                {"camera_rig": "north-1", "calibrated": True},
            )
            assert_canonical_equal(reloaded[cfg.OBSERVATIONS]["media_core"][cfg.MEDIA_INFO]["x_media_extra"], "kept")
        else:
            assert_canonical_equal(reloaded[cfg.OBSERVATIONS]["images_no_time"]["x_obs_meta"], {"camera": "trap-04"})


def test_legacy_v0_migration_matches_golden(tmp_path: Path) -> None:
    input_copy = tmp_path / "legacy_v0_input.boris"
    shutil.copy2(INTERCHANGE_DIR / "legacy_v0_input.boris", input_copy)
    golden_path = INTERCHANGE_DIR / "legacy_v0.golden.boris"

    ret_path, changed, pj, msg = pf.open_project_json(str(input_copy))
    assert ret_path == ""
    assert changed is True
    assert f"v. {cfg.project_format_version}" in msg
    assert pj[cfg.PROJECT_VERSION] == cfg.project_format_version
    assert pj[cfg.CODING_MAP] == {}
    assert pj[cfg.BEHAVIORAL_CATEGORIES] == []
    assert pj[cfg.BEHAVIORAL_CATEGORIES_CONF] == {}
    assert pj["x_legacy_v0_extra"] == "preserved-v0"
    assert pj[cfg.SUBJECTS] == {
        "0": {"key": "1", "name": "alpha", "description": ""},
        "1": {"key": "2", "name": "beta", "description": ""},
    }
    assert pj[cfg.ETHOGRAM]["0"][cfg.BEHAVIOR_CATEGORY] == ""

    obs_video = pj[cfg.OBSERVATIONS]["obs_video"]
    assert obs_video[cfg.TYPE] == cfg.MEDIA
    assert "replace audio" not in obs_video
    assert obs_video[cfg.FILE] == {"1": ["cam1.mp4"], "2": ["cam2.mp4"]}
    assert obs_video[cfg.MEDIA_INFO][cfg.PLAYER_PLOT_DISPLAY] == {"cam1.mp4": cfg.SPECTROGRAM_PLOT}
    assert_canonical_equal(
        obs_video[cfg.EVENTS],
        [
            [dec("1.000"), "alpha", "jump", "", "earlier"],
            [dec("5.123"), "beta", "jump", "", "later"],
        ],
    )
    assert pj[cfg.OBSERVATIONS]["obs_audio"][cfg.TYPE] == cfg.MEDIA
    assert pj[cfg.OBSERVATIONS]["obs_audio"][cfg.FILE] == {"1": ["sound.wav"]}
    assert pj[cfg.OBSERVATIONS]["obs_audio"][cfg.MEDIA_INFO][cfg.PLAYER_PLOT_DISPLAY] == {"sound.wav": cfg.NOTHING}

    _round_trip_both_formats(pj, golden_path, tmp_path)


def test_legacy_v3_v6_migration_matches_golden(tmp_path: Path) -> None:
    input_copy = tmp_path / "legacy_v3_v6_input.boris"
    shutil.copy2(INTERCHANGE_DIR / "legacy_v3_v6_input.boris", input_copy)
    golden_path = INTERCHANGE_DIR / "legacy_v3_v6.golden.boris"

    ret_path, changed, pj, msg = pf.open_project_json(str(input_copy))
    backup_path = tmp_path / "legacy_v3_v6_input.v3.0.boris"

    assert ret_path == str(input_copy)
    assert changed is True
    assert f"({cfg.project_format_version})" in msg
    assert backup_path.is_file()
    assert backup_path.read_bytes() == input_copy.read_bytes()

    assert pj[cfg.PROJECT_VERSION] == cfg.project_format_version
    assert pj[cfg.SUBJECTS]["0"]["description"] == ""
    assert pj[cfg.SUBJECTS]["0"]["x_subj_keep"] == 1
    assert pj[cfg.ETHOGRAM]["0"][cfg.MODIFIERS] == {
        "0": {"name": "", "type": cfg.SINGLE_SELECTION, "values": ["left", "right"]},
        "1": {"name": "", "type": cfg.SINGLE_SELECTION, "values": ["low", "high"]},
    }
    assert pj[cfg.ETHOGRAM]["0"]["x_beh_keep"] == "yes"
    assert pj[cfg.ETHOGRAM]["1"][cfg.MODIFIERS] == {}
    assert pj[cfg.BEHAVIORAL_CATEGORIES_CONF] == {"0": {"name": "Locomotion"}, "1": {"name": "Social"}}
    assert pj["x_root_keep"] == {"migrated": True}

    obs_dual = pj[cfg.OBSERVATIONS]["obs_dual"]
    assert "time offset second player" not in obs_dual
    assert obs_dual[cfg.MEDIA_INFO][cfg.OFFSET] == {"1": 0.0, "2": 12.5}
    assert obs_dual[cfg.MEDIA_INFO][cfg.PLAYER_PLOT_DISPLAY] == {"clip1.mp4": f"{cfg.SPECTROGRAM_PLOT},{cfg.WAVEFORM_PLOT}"}
    assert obs_dual["x_obs_keep"] == [1, 2]
    assert_canonical_equal(obs_dual[cfg.TIME_OFFSET], dec("0.000"))

    _round_trip_both_formats(pj, golden_path, tmp_path)


def test_open_project_json_error_cases(tmp_path: Path) -> None:
    missing_path = tmp_path / "does_not_exist.boris"
    _, changed, err_pj, _ = pf.open_project_json(str(missing_path))
    assert changed is False
    assert "not found" in err_pj["error"]

    corrupt_path = tmp_path / "corrupt.boris"
    corrupt_path.write_text("{not valid json", encoding="utf-8")
    _, changed, err_pj, _ = pf.open_project_json(str(corrupt_path))
    assert changed is False
    assert "corrupted" in err_pj["error"]

    future_path = tmp_path / "future.boris"
    future_pj = {
        "project_format_version": "99.0",
        "subjects_conf": {},
        "behaviors_conf": {},
        "observations": {},
        "coding_map": {},
    }
    future_path.write_text(json.dumps(future_pj), encoding="utf-8")
    _, changed, err_pj, _ = pf.open_project_json(str(future_path))
    assert changed is False
    assert "99.0" in err_pj["error"]


def _refuse_dialog(*args: object, **kwargs: object) -> None:
    raise AssertionError(f"unexpected dialog: {args}")


@pytest.mark.parametrize("suffix", [".boris", ".boris.gz"])
@pytest.mark.parametrize("golden_path", sorted(INTERCHANGE_DIR.glob("*.boris")), ids=lambda p: p.stem)
def test_open_project_exported_as_pickle(golden_path: Path, suffix: str, tmp_path: Path) -> None:
    source, saved, pickled = tmp_path / golden_path.name, tmp_path / "saved.boris", tmp_path / f"project{suffix}"
    shutil.copyfile(golden_path, source)
    _, _, original, _ = pf.open_project_json(str(source))
    pickled.write_bytes(pickle.dumps(original))
    before = pickled.read_bytes()
    pf.write_project_json(str(saved), original, None)
    _, _, expected, _ = pf.open_project_json(str(saved))

    ret_path, changed, pj, msg = pf.open_project_json(str(pickled))

    assert_canonical_equal(pj, expected)
    assert ret_path == "", "saving must not replace the opened file"
    assert changed is True
    assert "pickle" in msg
    assert pickled.read_bytes() == before


class _RunsCode:
    def __init__(self, marker: Path) -> None:
        self.marker = marker

    def __reduce__(self) -> tuple:
        return os.mkdir, (str(self.marker),)


def test_open_pickle_never_runs_code(tmp_path: Path) -> None:
    marker, hostile = tmp_path / "executed", tmp_path / "hostile.boris"
    hostile.write_bytes(pickle.dumps({cfg.OBSERVATIONS: _RunsCode(marker)}))
    _, changed, err_pj, _ = pf.open_project_json(str(hostile))
    assert changed is False
    assert "not a BORIS project" in err_pj["error"]
    assert not marker.exists()


def test_open_truncated_pickle_reports_error(tmp_path: Path) -> None:
    truncated = tmp_path / "truncated.boris"
    truncated.write_bytes(pickle.dumps({cfg.OBSERVATIONS: {}})[:-5])
    _, changed, err_pj, _ = pf.open_project_json(str(truncated))
    assert changed is False
    assert str(truncated) in err_pj["error"]


@pytest.mark.parametrize("overwrite", [True, False])
def test_export_as_pickle_never_replaces_project_file(overwrite: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_path = tmp_path / "project.boris"
    shutil.copyfile(sorted(INTERCHANGE_DIR.glob("*.boris"))[0], project_path)
    before = project_path.read_bytes()
    _, _, pj, _ = pf.open_project_json(str(project_path))
    exported = tmp_path / "project.boris.pkl"
    monkeypatch.setattr(pie.QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(project_path), ""))
    monkeypatch.setattr(pie.dialog, "MessageDialog", _refuse_dialog)

    pie.export_project_as_pickle_object(pj)
    assert project_path.read_bytes() == before
    assert_canonical_equal(pf.open_project_json(str(exported))[2], pj)

    exported.write_bytes(b"previous")
    monkeypatch.setattr(pie.dialog, "MessageDialog", lambda *_a, **_k: cfg.OVERWRITE if overwrite else cfg.CANCEL)
    pie.export_project_as_pickle_object(pj)
    assert (exported.read_bytes() != b"previous") is overwrite
    assert project_path.read_bytes() == before
