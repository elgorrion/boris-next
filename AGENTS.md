# AGENTS.md

`boris-next` is a standalone GPL-3.0-or-later modernization fork of BORIS (Behavioral Observation Research Interactive Software), pinned to upstream `olivierfriard/BORIS` commit `9557ad384cce41269d5cfbdc3c08725181cdd17f` (`master`; `pyproject.toml` distribution version `10.0.4`, runtime `boris/version.py` version `10.0.5`).

## Stack & runtime

- Python `>=3.13,<3.16` managed with `uv` (default `.python-version`: `3.15.3`, stdlib `compression.zstd` active on `3.14+`)
- Desktop GUI & media (100% self-contained, zero required system tools): PySide6 `>=6.10,<7` (`6.12 LTS`, Qt6 Widgets + `QtMultimedia` bundled FFmpeg 9.0.2 + pure-Qt `QPainter` transition diagrams) and `imageio-ffmpeg` core wheel — zero system `libmpv`, `ffmpeg`, `ffprobe`, `dot` (Graphviz), `wmic`, `kdialog`, or `zenity` required
- Core scientific & export stack: NumPy, Pillow, PyQtGraph, Tablib (`csv`, `tsv`, `html`, `ods`, `xls`, `xlsx`)
- Optional extras: `[analysis]` (`matplotlib`, `pandas`, `pyreadr`), `[r]` (`pyreadr`, `rpy2`)
- Entry points: `boris-next = boris.launcher:main`, `boris-next-cli = boris.boris_cli:main` (aliases: `boris`, `boris_cli`)

## Build & run

```bash
uv run boris-next
uv run boris-next-cli --help
uv build
```

## Test

Headless test gate (must pass without system `libmpv2`, GUI dialogs, or network access):

```bash
# Core profile (without optional [analysis] extra)
QT_QPA_PLATFORM=offscreen uv run --no-extra analysis --group dev pytest -q tests/test_packaging_and_deps.py tests/test_boris_interchange.py tests/test_lazy_imports.py

# Full profile (with optional [analysis] extra)
QT_QPA_PLATFORM=offscreen uv run --extra analysis --group dev pytest -q tests/
```

Targeted runs:

```bash
QT_QPA_PLATFORM=offscreen uv run --extra analysis --group dev pytest -q tests/test_boris_interchange.py
QT_QPA_PLATFORM=offscreen uv run --extra analysis --group dev pytest -q -k "pattern" tests/
```

## Lint & benchmarks

```bash
uvx ruff check <changed-files>
QT_QPA_PLATFORM=offscreen uv run --extra analysis python benchmarks/bench_boris.py --json
```

`pyproject.toml` configures Ruff with `line-length = 140` and excludes `*_ui.py` and `mpv*`.

## Layout

- `boris/` — application package (`core.py`, `utilities.py`, `project_functions.py`, `observation_operations.py`, `event_operations.py`, `player_dock_widget.py`, `qt_media_player.py`, `boris_cli.py`, generated `*_ui.py` and `core_qrc.py`)
- `tests/` — pytest suite and fixture files (`tests/files/`)
- `benchmarks/` — reproducible startup, event-scale, I/O, and LOC benchmarks
- `scripts/` — launch and packaging scripts (including `scripts/deployment/build_windows_portable.ps1`)
- `THIRD_PARTY_NOTICES.md` — bundled third-party licenses and corresponding source notices

## Project constraints & conventions

- **GPL-3.0-or-later compliance:** Preserve upstream copyright notices (`Olivier Friard`), cite modifications (`ElGorrion`), and keep `THIRD_PARTY_NOTICES.md` and `boris/icons/lucide/LICENSE` accurate when changing dependencies or bundled assets.
- **Canonical `.boris` compatibility:** Preserve bidirectional interchange with pinned upstream BORIS (`pyproject.toml` `10.0.4` / runtime `boris/version.py` `10.0.5` at `9557ad384cce41269d5cfbdc3c08725181cdd17f`; MEDIA, LIVE, IMAGES v8.6+, `.boris.gz`, unknown fields, `Decimal` ms quantization, offsets, modifiers, `Decimal("NaN")`, missing frame indices).
- **Handwritten LOC budget:** Keep recursive handwritten Python LOC in `boris/` (excluding `*_qrc.py`, `qrc_boris.py`, and `*_ui.py`) at or below the 51,478 LOC baseline (net negative preferred).
- **Zero new mandatory runtime dependencies:** Keep all core modernization changes on stdlib + existing declared dependencies so upstream PR slices stay clean and cherry-pickable.
- **Branching:** Keep `master` pinned to upstream `9557ad384cce41269d5cfbdc3c08725181cdd17f`; integrate feature branches into `modernization` with atomic commits.

## Non-goals

- No cloud accounts, telemetry, or remote media uploads (100% local-first).
- No speculative dependencies or premature native bindings (`orjson`, `msgspec`, `PyO3`, `polars`, `PySide6-QtAds`).
