# Third-Party Notices & Corresponding Source Information

`boris-next` is distributed under the **GNU General Public License v3.0 or later** (`LICENSE.TXT`).
Complete Corresponding Source for `boris-next` is available at:

- Repository: https://github.com/elgorrion/boris-next
- Upstream base: https://github.com/olivierfriard/BORIS (commit `9557ad384cce41269d5cfbdc3c08725181cdd17f`, v10.0.5)

When `boris-next` is distributed as a portable binary archive (such as the Windows x64 portable `.zip`), it includes the following third-party open-source components, all compatible with GPL-3.0:

## 1. Lucide Icons
- **License:** ISC License (with Feather-derived subset under the MIT License)
- **Full license text:** `boris/icons/lucide/LICENSE` (copied as `LUCIDE-LICENSE.TXT` in portable bundles)
- **Source:** https://github.com/lucide-icons/lucide

## 2. PySide6 / Qt for Python (Qt 6.12 LTS & QtMultimedia)
- **License:** LGPL-3.0-only (Qt libraries and PySide6 bindings); QtMultimedia bundles FFmpeg 9.0.2 built under LGPL-2.1-or-later
- **Source:** https://code.qt.io/cgit/pyside/pyside-setup.git/ and https://download.qt.io/official_releases/qt/

## 3. imageio-ffmpeg & Bundled FFmpeg Binary
- **Wrapper license:** BSD-2-Clause (`imageio-ffmpeg`)
- **Bundled FFmpeg binary license:** GPL-3.0 (built via BtbN/FFmpeg-Builds with `--enable-gpl --enable-version3` and `--disable-libfdk-aac`, no non-free components)
- **Source:**
  - https://github.com/imageio/imageio-ffmpeg
  - https://github.com/BtbN/FFmpeg-Builds
  - https://ffmpeg.org/download.html

## 4. CPython (Portable Windows Bundle)
- **License:** Python Software Foundation License Version 2 (`PSF-2.0`)
- **Source:** https://github.com/python/cpython and https://github.com/astral-sh/python-build-standalone

## 5. Core & Optional Python Libraries
- **NumPy:** BSD-3-Clause — https://github.com/numpy/numpy
- **Pillow:** MIT-CMU — https://github.com/python-pillow/Pillow
- **PyQtGraph:** MIT — https://github.com/pyqtgraph/pyqtgraph
- **Tablib** (and openpyxl / odfpy / xlrd / xlwt / defusedxml / tabulate): MIT / Apache-2.0 / BSD / PSF — https://github.com/jazzband/tablib
- **Matplotlib** (optional `[analysis]`): PSF-based — https://github.com/matplotlib/matplotlib
- **Pandas** (optional `[analysis]`): BSD-3-Clause — https://github.com/pandas-dev/pandas
- **pyreadr** (optional `[analysis]` / `[r]`): Apache-2.0 — https://github.com/ofajardo/pyreadr

## 6. Fira Fonts (Fira Sans, Fira Sans Condensed, Fira Mono)
- **License:** SIL Open Font License 1.1 (`OFL-1.1`)
- **Copyright:** Carrois Corporate & Edenspiekermann / The Mozilla Foundation and Telefonica S.A.
- **Full license text:** `boris/fonts/LICENSE` (copied as `FIRA-OFL-LICENSE.TXT` in portable bundles)
- **Source:** https://github.com/mozilla/Fira and https://github.com/google/fonts/tree/main/ofl/firasans (and `ofl/firamono`)
