"""Tests for Wave 6 Step 20: slimmed dependencies, Pillow EXIF + ffprobe metadata,
optional [analysis] guards, Python 3.15 + PEP 784 zstd, cold-start, and uv build.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import tablib
from PIL import Image

from boris import about, audio_stream, export_observation, plot_data_module, plot_events, project_functions
from boris import config as cfg
from boris import utilities as util

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BORIS_DIR = PROJECT_ROOT / "boris"


def _save_jpeg_with_exif(
    path: Path,
    *,
    date_time_original: str | None = None,
    date_time_digitized: str | None = None,
    date_time: str | None = None,
) -> None:
    img = Image.new("RGB", (8, 8), color=(12, 34, 56))
    exif = img.getexif()
    if date_time is not None:
        exif[306] = date_time
    if date_time_original is not None or date_time_digitized is not None:
        ifd = exif.get_ifd(0x8769)
        if date_time_original is not None:
            ifd[36867] = date_time_original
        if date_time_digitized is not None:
            ifd[36868] = date_time_digitized
    if date_time or date_time_original or date_time_digitized:
        img.save(path, format="JPEG", exif=exif)
    else:
        img.save(path, format="JPEG")


def _normalize_dep_name(spec: str) -> str:
    return re.split(r"[<>=!~;\[\s]", spec.strip(), maxsplit=1)[0].lower().replace("_", "-")


# ---------------------------------------------------------------------------
# 1. Pillow EXIF datetime extraction
# ---------------------------------------------------------------------------


def test_exif_datetime_original_and_fallbacks(tmp_path: Path):
    # EXIF IFD DateTimeOriginal (36867) takes priority over DateTimeDigitized (36868) and DateTime (306)
    p_orig = tmp_path / "with_orig.jpg"
    _save_jpeg_with_exif(
        p_orig,
        date_time_original="2024:06:15 12:34:56",
        date_time_digitized="2023:01:02 03:04:05",
        date_time="2022:01:02 03:04:05",
    )
    assert util.extract_exif_DateTimeOriginal(str(p_orig)) == int(dt.datetime(2024, 6, 15, 12, 34, 56).timestamp())

    # EXIF IFD DateTimeDigitized (36868) fallback when DateTimeOriginal is absent
    p_dig = tmp_path / "with_digitized.jpg"
    _save_jpeg_with_exif(p_dig, date_time_digitized="2023:07:20 09:10:11", date_time="2022:01:02 03:04:05")
    assert util.extract_exif_DateTimeOriginal(str(p_dig)) == int(dt.datetime(2023, 7, 20, 9, 10, 11).timestamp())

    # Top-level DateTime (306) fallback when EXIF IFD timestamps are absent
    p_dt = tmp_path / "with_datetime.jpg"
    _save_jpeg_with_exif(p_dt, date_time="2022:11:05 18:22:33")
    assert util.extract_exif_DateTimeOriginal(str(p_dt)) == int(dt.datetime(2022, 11, 5, 18, 22, 33).timestamp())

    # Non-EXIF image with filename timestamp fallback
    p_name = tmp_path / "2025-03-14_150926.jpg"
    _save_jpeg_with_exif(p_name)
    assert util.extract_exif_DateTimeOriginal(str(p_name)) == int(dt.datetime(2025, 3, 14, 15, 9, 26).timestamp())

    # Non-EXIF image without timestamp in name -> -1
    p_plain = tmp_path / "plain.jpg"
    _save_jpeg_with_exif(p_plain)
    assert util.extract_exif_DateTimeOriginal(str(p_plain)) == -1

    # Missing file -> -1
    assert util.extract_exif_DateTimeOriginal(str(tmp_path / "does_not_exist.jpg")) == -1


# ---------------------------------------------------------------------------
# 2. ffprobe video creation_time extraction
# ---------------------------------------------------------------------------


def test_video_creation_date_ffprobe_parsing_and_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"fake")

    seen_calls: list[tuple[list[str], bool]] = []

    def _mock_run_factory(payload: dict, returncode: int = 0):
        def _fake_run(cmd, *, capture_output=True, text=True, shell=False, check=False):
            seen_calls.append((list(cmd), bool(shell)))
            return SimpleNamespace(returncode=returncode, stdout=json.dumps(payload), stderr="")

        return _fake_run

    monkeypatch.setattr(util, "which", lambda name: "/usr/bin/ffprobe")

    # Valid UTC ISO timestamp
    monkeypatch.setattr(
        util.subprocess,
        "run",
        _mock_run_factory({"format": {"tags": {"creation_time": "2024-06-15T12:34:56.000000Z"}}}),
    )
    ts = util.extract_video_creation_date(str(video))
    expected = dt.datetime(2024, 6, 15, 12, 34, 56, tzinfo=dt.UTC).timestamp()
    assert ts == pytest.approx(expected)
    assert seen_calls[-1][1] is False
    assert "-show_format" in seen_calls[-1][0]

    # QuickTime/MP4 1904-01-01 default epoch must be rejected
    monkeypatch.setattr(
        util.subprocess,
        "run",
        _mock_run_factory({"format": {"tags": {"creation_time": "1904-01-01T00:00:00.000000Z"}}}),
    )
    assert util.extract_video_creation_date(str(video)) is None

    # Missing creation_time tag -> None
    monkeypatch.setattr(util.subprocess, "run", _mock_run_factory({"format": {"tags": {}}}))
    assert util.extract_video_creation_date(str(video)) is None

    # Missing file -> None (without invoking ffprobe)
    calls_before = len(seen_calls)
    assert util.extract_video_creation_date(str(tmp_path / "missing.mp4")) is None
    assert len(seen_calls) == calls_before


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe required")
def test_video_creation_date_real_ffprobe(tmp_path: Path):
    mp4 = tmp_path / "real_meta.mp4"
    res = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=16x16:d=0.1",
            "-metadata",
            "creation_time=2025-08-19T14:25:36Z",
            str(mp4),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    ts = util.extract_video_creation_date(str(mp4))
    assert ts == pytest.approx(dt.datetime(2025, 8, 19, 14, 25, 36, tzinfo=dt.UTC).timestamp())


# ---------------------------------------------------------------------------
# 3. Zero static imports of removed dependencies in boris/*.py
# ---------------------------------------------------------------------------


def test_zero_static_imports_of_removed_dependencies():
    banned = {"scipy", "sklearn", "exifread", "hachoir"}
    violations: list[str] = []
    for py_file in sorted(BORIS_DIR.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top in banned:
                        violations.append(f"{py_file.name}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".", 1)[0]
                if top in banned:
                    violations.append(f"{py_file.name}:{node.lineno}: from {node.module} import ...")
    assert not violations, f"Removed dependencies imported in boris/: {violations}"


# ---------------------------------------------------------------------------
# 4. pyproject.toml dependency hygiene
# ---------------------------------------------------------------------------


def test_pyproject_slimmed_dependencies_and_extras():
    data = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert project["requires-python"] == ">=3.13,<3.16"

    core_specs = project["dependencies"]
    core_names = {_normalize_dep_name(dep) for dep in core_specs}

    for forbidden in ("scipy", "scikit-learn", "exifread", "hachoir", "pandas", "matplotlib", "pyreadr", "pytest", "pytest-cov"):
        assert forbidden not in core_names, f"{forbidden} must not be in core dependencies"

    for required in ("imageio-ffmpeg", "pillow", "numpy", "pyqtgraph", "pyside6", "tablib"):
        assert required in core_names, f"{required} must be in core dependencies"

    tablib_specs = [dep for dep in core_specs if _normalize_dep_name(dep) == "tablib"]
    assert tablib_specs and "pandas" not in tablib_specs[0].lower()

    analysis_names = {_normalize_dep_name(dep) for dep in project["optional-dependencies"]["analysis"]}
    assert {"matplotlib", "pandas", "pyreadr"}.issubset(analysis_names)

    r_names = {_normalize_dep_name(dep) for dep in project["optional-dependencies"]["r"]}
    assert {"pyreadr", "rpy2"}.issubset(r_names)

    dev_names = {_normalize_dep_name(dep) for dep in data["dependency-groups"]["dev"]}
    assert {"pytest", "pytest-cov"}.issubset(dev_names)


# ---------------------------------------------------------------------------
# 5. Graceful missing-[analysis] guards and tablib core export
# ---------------------------------------------------------------------------


def _block_modules(monkeypatch: pytest.MonkeyPatch, blocked: set[str]) -> None:
    for name in list(sys.modules):
        if name.split(".", 1)[0] in blocked:
            monkeypatch.delitem(sys.modules, name, raising=False)
    for mod in blocked:
        monkeypatch.setitem(sys.modules, mod, None)


def test_missing_analysis_extra_guards_and_core_tablib_exports(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _block_modules(monkeypatch, {"matplotlib", "pandas", "pyreadr"})

    # Shared helper raises clear install message matching pyproject.toml distribution name
    with pytest.raises(ImportError, match=r"boris-next\[analysis\]") as exc_info:
        util.require_optional_package("pandas", feature="Test feature")
    assert "boris-behavioral-observation" not in str(exc_info.value)

    # About dialog displays "not installed (optional [analysis])" without crashing
    captured: dict[str, str] = {}

    class _FakeMsgBox:
        StandardButton = SimpleNamespace(Ok=1)

        def setIconPixmap(self, _pm): ...
        def setWindowTitle(self, _t): ...
        def setStandardButtons(self, _b): ...
        def setDefaultButton(self, _b): ...
        def setEscapeButton(self, _b): ...
        def setInformativeText(self, text: str):
            captured["info"] = text

        def setDetailedText(self, text: str):
            captured["details"] = text

        def exec(self):
            return 0

    monkeypatch.setattr(about, "QMessageBox", _FakeMsgBox)
    about.actionAbout_activated(SimpleNamespace(ffmpeg_bin="ffmpeg"))
    assert "not installed (optional [analysis])" in captured["details"]
    assert "BORIS-next" in captured["info"]
    assert "ElGorrion" in captured["info"]
    assert "Olivier Friard" in captured["info"]

    # Core tablib exports (CSV, TSV, XLSX, ODS, HTML) work without pandas; PANDAS/RDS return clean error
    ds = tablib.Dataset(["1.0", "Alice", "Run"], headers=["Time", "Subject", "Behavior"])
    ds.title = "Obs1"
    for ext in (cfg.CSV_EXT, cfg.TSV_EXT, cfg.HTML_EXT, cfg.XLSX_EXT, cfg.ODS_EXT):
        out_path = tmp_path / f"events.{ext}"
        ok, msg = export_observation.dataset_write(ds, str(out_path), ext)
        assert ok is True, f"{ext} export failed without pandas: {msg}"
        assert out_path.is_file() and out_path.stat().st_size > 0

    ok_pd, msg_pd = export_observation.dataset_write(ds, str(tmp_path / "events.pkl"), cfg.PANDAS_DF_EXT)
    assert ok_pd is False and "[analysis]" in msg_pd

    # Plot_data sets clean error_msg without traceback crash
    w = plot_data_module.Plot_data("", 10, "0", "b-", "Title", "Y", "1,2", "False", {}, {})
    assert "[analysis]" in w.error_msg
    w.deleteLater()

    # Behaviors bar plot returns clean error dict
    pj = {cfg.ETHOGRAM: {}, cfg.OBSERVATIONS: {}}
    with patch.object(plot_events.db_functions, "load_aggregated_events_in_db", return_value=(True, "", None)):
        res = plot_events.create_behaviors_bar_plot(
            pj,
            ["obs1"],
            {
                cfg.SELECTED_SUBJECTS: ["Alice"],
                cfg.SELECTED_BEHAVIORS: ["Run"],
                cfg.INCLUDE_MODIFIERS: False,
                cfg.TIME_INTERVAL: cfg.TIME_FULL_OBS,
                cfg.START_TIME: 0,
                cfg.END_TIME: 0,
            },
            "",
            "",
        )
    assert res.get("error") and "[analysis]" in res.get("message", "")

    # project2dataframe returns clean (error, None)
    err, df = project_functions.project2dataframe(pj, [])
    assert df is None and "[analysis]" in err


# ---------------------------------------------------------------------------
# 6. PEP 784 stdlib compression.zstd active on Python 3.14+
# ---------------------------------------------------------------------------


def test_stdlib_zstd_active_on_python_314_plus():
    if sys.version_info >= (3, 14):
        assert audio_stream._zstd is not None
        assert audio_stream._zstd.__name__ == "compression.zstd"


# ---------------------------------------------------------------------------
# 7. Cold-start smoke (< 1.0 s) and uv build sdist+wheel smoke
# ---------------------------------------------------------------------------


def test_cold_start_import_and_first_paint_under_one_second(tmp_path: Path):
    probe = r"""
import time
t0 = time.perf_counter()
import boris.core
from PySide6.QtWidgets import QApplication
app = QApplication([])
win = boris.core.MainWindow("", no_first_launch_dialog=True)
win.show()
app.processEvents()
elapsed = time.perf_counter() - t0
print(f"{elapsed:.4f}")
win.deleteLater()
app.processEvents()
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["HOME"] = str(tmp_path)
    env["XDG_CONFIG_HOME"] = str(tmp_path)
    res = subprocess.run([sys.executable, "-c", probe], cwd=PROJECT_ROOT, capture_output=True, text=True, env=env, check=False)
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    elapsed = float(res.stdout.strip().splitlines()[-1])
    assert elapsed < 1.0, f"Cold start import + QMainWindow first paint took {elapsed:.3f}s (budget < 1.0s)"


def test_uv_build_wheel_and_sdist_smoke(tmp_path: Path):
    out_dir = tmp_path / "dist"
    env = os.environ.copy()
    env.setdefault("UV_CACHE_DIR", "/tmp/boris-uv-cache")
    res = subprocess.run(
        ["uv", "build", "--out-dir", str(out_dir)],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    wheels = list(out_dir.glob("*.whl"))
    sdists = list(out_dir.glob("*.tar.gz"))
    assert len(wheels) == 1 and len(sdists) == 1

    with zipfile.ZipFile(wheels[0]) as whl:
        whl_names = whl.namelist()
        assert any(n.endswith("boris/core_qrc.py") for n in whl_names)
        assert any(b"Lucide Icons and Contributors" in whl.read(n) for n in whl_names if "license" in n.lower())
        assert any(b"Third-Party Notices" in whl.read(n) for n in whl_names if "third_party_notices" in n.lower())

    with tarfile.open(sdists[0]) as sdist:
        sdist_members = [m for m in sdist.getmembers() if m.isfile()]
        assert any(m.name.endswith("boris/core_qrc.py") for m in sdist_members)
        assert any(
            b"Lucide Icons and Contributors" in (sdist.extractfile(m).read() if sdist.extractfile(m) is not None else b"")
            for m in sdist_members
            if "license" in m.name.lower()
        )
        assert any(m.name.endswith("THIRD_PARTY_NOTICES.md") for m in sdist_members)
