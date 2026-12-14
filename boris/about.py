"""
BORIS
Behavioral Observation Research Interactive Software
Copyright 2012-2026 Olivier Friard

This file is part of BORIS.

  BORIS is free software; you can redistribute it and/or modify
  it under the terms of the GNU General Public License as published by
  the Free Software Foundation; either version 3 of the License, or
  any later version.

  BORIS is distributed in the hope that it will be useful,
  but WITHOUT ANY WARRANTY; without even the implied warranty of
  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
  GNU General Public License for more details.

  You should have received a copy of the GNU General Public License
  along with this program; if not see <http://www.gnu.org/licenses/>.

"""

import shutil
import subprocess
from pathlib import Path

import numpy as np
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QMessageBox

from . import config as cfg
from . import utilities as util
from . import version


def actionAbout_activated(self):
    """
    About dialog
    """

    backend_name, qt_media_backend, backend_versions = util.mpv_lib_version()
    programs_versions: list[str] = [
        backend_name,
        f"Backend: {qt_media_backend}\nRuntime: {backend_versions}",
    ]

    # ffmpeg
    ffmpeg_bin = getattr(self, "ffmpeg_bin", "") or ""
    ffmpeg_true_path = (
        str(Path(ffmpeg_bin))
        if (ffmpeg_bin and Path(ffmpeg_bin).is_file())
        else (shutil.which(ffmpeg_bin) or "" if ffmpeg_bin else "")
    )
    ffmpeg_version = "not installed"
    if ffmpeg_true_path:
        try:
            proc = subprocess.run([ffmpeg_true_path, "-version"], capture_output=True, text=True, shell=False, timeout=3, check=False)
            lines = (proc.stdout or proc.stderr or "").splitlines()
            if lines:
                ffmpeg_version = lines[0]
        except (OSError, subprocess.SubprocessError):
            ffmpeg_version = "unavailable"
    programs_versions.extend(
        [
            "\nFFmpeg",
            ffmpeg_version,
            f"Path: {ffmpeg_true_path or 'not installed'}",
            "https://www.ffmpeg.org",
        ]
    )

    # numpy
    programs_versions.extend(["\nNumpy", f"version {np.__version__}", "https://numpy.org"])

    # matplotlib
    try:
        import matplotlib

        mpl_ver = f"version {matplotlib.__version__}"
    except ModuleNotFoundError:
        mpl_ver = "not installed (optional [analysis])"
    programs_versions.extend(["\nMatplotlib", mpl_ver, "https://matplotlib.org"])

    # pandas
    try:
        import pandas as pd

        pd_ver = f"version {pd.__version__}"
    except ModuleNotFoundError:
        pd_ver = "not installed (optional [analysis])"
    programs_versions.extend(["\nPandas", pd_ver, "https://pandas.pydata.org"])

    # graphviz (optional; pure-Qt renderer built in)
    gv_version = "not installed (built-in Qt renderer active)"
    if dot_bin := shutil.which("dot"):
        try:
            proc = subprocess.run([dot_bin, "-V"], capture_output=True, text=True, shell=False, timeout=3, check=False)
            gv_out = (proc.stderr or proc.stdout or "").strip()
            if "graphviz" in gv_out.lower():
                gv_version = gv_out
        except (OSError, subprocess.SubprocessError):
            pass

    programs_versions.extend(["\nGraphViz", gv_version, "https://www.graphviz.org/"])

    about_dialog: QMessageBox = QMessageBox()
    # about_dialog.setIconPixmap(QPixmap(":/boris_unito"))
    about_dialog.setIconPixmap(QPixmap(":/dbios_unito"))

    about_dialog.setWindowTitle(f"About {cfg.programName}")
    about_dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
    about_dialog.setDefaultButton(QMessageBox.StandardButton.Ok)
    about_dialog.setEscapeButton(QMessageBox.StandardButton.Ok)

    about_dialog.setInformativeText(
        f"<b>{cfg.programName}-next</b> (based on {cfg.programName} v. {version.__version__} - {version.__version_date__})"
        "<p>Modified fork: Copyright &copy; 2026 ElGorrion &mdash; "
        '<a href="https://github.com/elgorrion/boris-next">github.com/elgorrion/boris-next</a><br>'
        "Original BORIS: Copyright &copy; 2012-2026 Olivier Friard - Marco Gamba<br>"
        "Department of Life Sciences and Systems Biology<br>"
        "University of Torino - Italy<br>"
        "<br>"
        'Released under the <a href="https://www.gnu.org/copyleft/gpl.html">GNU General Public License v3.0 or later</a>.<br>'
        'Upstream project: <a href="https://www.boris.unito.it">www.boris.unito.it</a> &middot; '
        "Icons: Lucide (ISC/MIT).<br>"
        "<br>"
        "The original authors acknowledge Valentina Matteucci for her precious help."
        "<hr>"
        "How to cite BORIS:<br>"
        "Friard, O. and Gamba, M. (2016), BORIS: a free, versatile open-source event-logging software for video/audio "
        "coding and live observations. Methods Ecol Evol, 7: 1325–1330.<br>"
        '<a href="https://besjournals.onlinelibrary.wiley.com/doi/full/10.1111/2041-210X.12584">DOI:10.1111/2041-210X.12584</a>'
    )
    details = util.get_systeminfo() + "\n".join(programs_versions)
    about_dialog.setDetailedText(details)
    _ = about_dialog.exec()
