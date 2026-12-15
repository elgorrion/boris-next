"""
BORIS
Behavioral Observation Research Interactive Software
Copyright 2012-2026 Olivier Friard
Modified 2026 ElGorrion (delegate time budget entry points to single-sheet ResultsSheetDialog)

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

from . import results_sheet


def time_budget(self, mode: str = "by_behavior", mode2: str = ""):
    """Open the single-sheet Results window on the Time budget tab."""
    return results_sheet.open_results_sheet(
        self,
        initial_tab="time_budget",
        by_category=(mode == "by_category"),
        current_only=(mode2 == "current"),
    )
