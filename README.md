# BORIS-next

**Self-contained, modernized fork of [BORIS](https://github.com/olivierfriard/BORIS) (Behavioral Observation Research Interactive Software)**

> **Fork Notice (GNU GPL v3 §5):** `boris-next` is an independent, unofficial modernization fork of BORIS, branched from upstream [`olivierfriard/BORIS`](https://github.com/olivierfriard/BORIS) (`v10.0.5`, commit `9557ad38`), with modifications © 2026 ElGorrion. It preserves 100% bidirectional compatibility with canonical `.boris` and `.boris.gz` project files. Please report bugs and feature requests for this fork in [this repository's issue tracker](https://github.com/elgorrion/boris-next/issues), not upstream.

---

## Key Improvements

- **Zero External System Dependencies:** Video playback runs natively on **PySide6 6.12 LTS `QtMultimedia`** (bundled FFmpeg 9.0.2 LGPL) with **`imageio-ffmpeg`** bundled for audio extraction and metadata probing. No system `libmpv`, `ffmpeg`, `ffprobe`, `Graphviz (dot)`, `wmic`, `kdialog`, or `zenity` installation is required.
- **Modern Cross-Platform Interface:**
  - Live OS Light, Dark, and High-Contrast themes with tabular numeric typography.
  - Uniform **Lucide SVG** icon set (`ISC`/`MIT` licensed).
  - Native 60 FPS `QPainter` event timeline (`TimelineWidget`), streaming `ffmpeg` audio peak pyramids (`zstd` cache) and pure-NumPy spectrograms, plus pure-Qt transition flow diagrams.
  - Native Qt6 workspace presets, `Ctrl+K` command palette, non-modal modifier popover (`1–9`), inline event filter, drag-and-drop media loader, multi-camera relinker, and unpaired-state navigation.
- **High Performance & Crash Safety:**
  - `O(log N)` indexed `EventStore`, incremental `EventsTableModel`, and compact delta `QUndoStack` with Redo.
  - Non-blocking media probing (`QProcess`) and background compute (`QThreadPool`).
  - Revision-tracked atomic background saving (`QSaveFile`) with JSONL crash-recovery journaling.
  - Multi-camera playback synchronization and direct vector geometric overlays.
- **Modern Python Packaging:** Python `3.13–3.15` managed with `uv`, slim core dependencies with optional `[analysis]` and `[r]` extras, and a reproducible script for portable Windows x64 bundles.

---

## Quick Start

### Run from Source (Linux, macOS, Windows)

Requires [`uv`](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/elgorrion/boris-next.git
cd boris-next

# Launch GUI (core profile — self-contained media & export)
uv run boris-next

# Launch with optional scientific plotting/DataFrame extras (matplotlib, pandas, pyreadr)
uv run --extra analysis boris-next

# CLI interface
uv run boris-next-cli --help
```

### Build a Portable Windows x64 Bundle

On Windows x64 (PowerShell 7+):

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts\deployment\build_windows_portable.ps1
```

This produces `dist\BORIS-next-10.0.5-win64-portable.zip` containing a standalone CPython 3.15.3 runtime, PySide6 6.12 LTS, bundled FFmpeg, `BORIS-next.exe`, `BORIS-next-console.bat`, `boris-next-cli.bat`, and full license notices.

---

## Testing & Verification

```bash
# Core profile (without optional [analysis] extra)
QT_QPA_PLATFORM=offscreen uv run --no-extra analysis --group dev pytest -q \
  tests/test_packaging_and_deps.py tests/test_boris_interchange.py tests/test_lazy_imports.py

# Full test suite
QT_QPA_PLATFORM=offscreen uv run --extra analysis --group dev pytest -q tests/

# Benchmarks
QT_QPA_PLATFORM=offscreen uv run --extra analysis python benchmarks/bench_boris.py --json
```

---

## Documentation & Bug Reports

- **Original BORIS User Guide:** [https://www.boris.unito.it/user_guide/](https://www.boris.unito.it/user_guide/)
- **Original BORIS Project:** [https://github.com/olivierfriard/BORIS](https://github.com/olivierfriard/BORIS)
- **BORIS-next Issues & Feature Requests:** [https://github.com/elgorrion/boris-next/issues](https://github.com/elgorrion/boris-next/issues)

---

## Citing BORIS

When using this software in scientific publications, please cite the original BORIS paper:

```bibtex
@article{MEE3:MEE312584,
    author = {Friard, Olivier and Gamba, Marco},
    title = {BORIS: a free, versatile open-source event-logging software for video/audio coding and live observations},
    journal = {Methods in Ecology and Evolution},
    issn = {2041-210X},
    url = {http://dx.doi.org/10.1111/2041-210X.12584},
    doi = {10.1111/2041-210X.12584},
    pages = {1324--1330},
    year = {2016},
}
```

---

## License & Attribution

`boris-next` is free software distributed under the **GNU General Public License v3.0 or later** ([LICENSE.TXT](LICENSE.TXT)).

- Original BORIS: Copyright (C) 2012–2026 Olivier Friard
- `boris-next` modifications: Copyright (C) 2026 ElGorrion
- Third-party components and bundled binary notices: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and [boris/icons/lucide/LICENSE](boris/icons/lucide/LICENSE)

This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
