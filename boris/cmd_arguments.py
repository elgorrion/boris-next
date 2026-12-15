"""
BORIS
Behavioral Observation Research Interactive Software
Copyright 2012-2026 Olivier Friard


  This program is free software; you can redistribute it and/or modify
  it under the terms of the GNU General Public License as published by
  the Free Software Foundation; either version 2 of the License, or
  (at your option) any later version.

  This program is distributed in the hope that it will be useful,
  but WITHOUT ANY WARRANTY; without even the implied warranty of
  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
  GNU General Public License for more details.

  You should have received a copy of the GNU General Public License
  along with this program; if not, write to the Free Software
  Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston,
  MA 02110-1301, USA.

"""

import sys
from optparse import OptionParser
from pathlib import Path


def parse_arguments(argv=None):
    # check if argument
    usage = 'usage: %prog [options] [PROJECT_PATH] [-p PROJECT_PATH] [-o "OBSERVATION ID"]'
    parser = OptionParser(usage=usage)

    parser.add_option("-d", "--debug", action="store_true", default=False, dest="debug", help="Use debugging mode")
    parser.add_option("-q", "--quit", action="store_true", default=False, dest="quit", help="Quit after launch")
    parser.add_option("-v", "--version", action="store_true", default=False, dest="version", help="Print version")
    parser.add_option("-n", "--nosplashscreen", action="store_true", default=False, help="No splash screen")
    parser.add_option("-p", "--project", action="store", default="", dest="project", help="Project file")
    parser.add_option("-o", "--observation", action="store", default="", dest="observation", help="Observation id")
    parser.add_option("-i", "--ipc", action="store_true", default="", dest="ipc", help="MPV IPC mode")

    parser.add_option(
        "-f",
        "--no-first-launch-dialog",
        action="store_true",
        default=True,
        dest="no_first_launch_dialog",
        help="No first launch dialog (for new version automatic check)",
    )

    raw_argv = [a for a in (sys.argv[1:] if argv is None else list(argv)) if not a.startswith("-psn_")]
    options, args = parser.parse_args(raw_argv)
    if not options.project and args:
        for arg in args:
            if not arg:
                continue
            if arg.lower().endswith((".boris", ".boris.gz")) or Path(arg).is_file():
                options.project = arg
                break
    return options, args
