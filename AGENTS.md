# AGENTS.md

`boris-next` is a standalone GPL-3.0-only modernization of BORIS (Behavioral Observation Research Interactive Software), pinned to upstream `olivierfriard/BORIS` commit `9557ad384cce41269d5cfbdc3c08725181cdd17f` (`master`; `pyproject.toml` distribution version `10.0.4`, runtime `boris/version.py` version `10.0.5`).

## Stack & runtime

- Python `>=3.13,<3.15` managed with `uv`
- Desktop GUI: PySide6 `>=6.10,<6.11` (Qt6 Widgets + OpenGL `libmpv` / `ffmpeg`)
- Scientific & export stack: NumPy, SciPy, scikit-learn, Matplotlib, Pandas, Tablib, PyQtGraph, Hachoir, ExifRead, pyreadr (optional `rpy2` via `r` extra)
- Entry points: `boris = boris.launcher:main`, `boris_cli = boris.boris_cli:main`

## Build & run

```bash
uv run --python 3.13 boris
uv run --python 3.13 boris_cli --help
uv build
```

## Test

Headless test gate (must pass without system `libmpv2`, GUI dialogs, or network access):

```bash
QT_QPA_PLATFORM=offscreen UV_PYTHON=3.13 uv run --python 3.13 pytest -q tests/
```

Set `UV_PYTHON=3.13` so nested `uv run` calls in `tests/test_boris_cli.py` stay on Python 3.13 despite upstream `.python-version` (`3.14.10`).

Targeted runs:

```bash
QT_QPA_PLATFORM=offscreen UV_PYTHON=3.13 uv run --python 3.13 pytest -q tests/test_boris_interchange.py
QT_QPA_PLATFORM=offscreen UV_PYTHON=3.13 uv run --python 3.13 pytest -q -k "pattern" tests/
```

## Lint & benchmarks

```bash
uvx ruff check <changed-files>
QT_QPA_PLATFORM=offscreen UV_PYTHON=3.13 uv run --python 3.13 python benchmarks/bench_boris.py --json
```

`pyproject.toml` configures Ruff with `line-length = 140` and excludes `*_ui.py` and `mpv*`.

## Layout

- `boris/` — application package (`core.py`, `utilities.py`, `project_functions.py`, `observation_operations.py`, `event_operations.py`, `player_dock_widget.py`, `video_render_widget.py`, `boris_cli.py`, generated `*_ui.py` and `core_qrc.py`)
- `tests/` — pytest suite and fixture files (`tests/files/`)
- `benchmarks/` — reproducible startup, event-scale, I/O, and LOC benchmarks
- `scripts/` — launch and packaging scripts

## Project constraints & conventions

- **GPL-3.0-or-later compliance:** Preserve upstream copyright notices (`Olivier Friard`) and cite modifications (`ElGorrion`).
- **Canonical `.boris` compatibility:** Preserve bidirectional interchange with pinned upstream BORIS (`pyproject.toml` `10.0.4` / runtime `boris/version.py` `10.0.5` at `9557ad384cce41269d5cfbdc3c08725181cdd17f`; MEDIA, LIVE, IMAGES v8.6+, `.boris.gz`, unknown fields, `Decimal` ms quantization, offsets, modifiers, `Decimal("NaN")`, missing frame indices).
- **Handwritten LOC budget:** Keep recursive handwritten Python LOC in `boris/` (excluding `*_qrc.py`, `qrc_boris.py`, and `*_ui.py`) at or below the 51,478 LOC baseline (net negative preferred).
- **Zero new mandatory runtime dependencies:** Keep all core modernization changes on stdlib + existing declared dependencies so upstream PR slices stay clean and cherry-pickable.
- **Branching:** Keep `master` pinned to upstream `9557ad384cce41269d5cfbdc3c08725181cdd17f`; integrate waves into `modernization` via per-wave PRs (`wave-N` → `modernization`) with atomic commits per upstream PR slice.

## Non-goals

- No cloud accounts, telemetry, or remote media uploads (100% local-first).
- No speculative dependencies or premature native bindings (`orjson`, `msgspec`, `PyO3`, `polars`, `PySide6-QtAds`).
