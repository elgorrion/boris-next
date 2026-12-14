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

import csv
import datetime
import datetime as dt
import importlib
import json
import logging
import math
import os
import platform
import re
import subprocess
import sys
import wave
from decimal import ROUND_DOWN, getcontext
from decimal import Decimal as dec
from pathlib import Path
from shutil import copyfile, which
from typing import Any

from PySide6 import __version__ as pyside6_version
from PySide6.QtCore import qVersion
from PySide6.QtGui import QImage, QPixmap

from . import config as cfg
from . import event_store as event_store_mod
from . import media_backend, version

logger = logging.getLogger(__name__)


def is_subdir(a: Path, b: Path) -> bool:
    """
    Return True if directory A is inside directory B.
    """
    a = a.resolve()
    b = b.resolve()
    return a.is_relative_to(b)


def require_optional_package(pkg: str, extra: str = "analysis", *, parent: Any = None, feature: str = "") -> Any:
    """Import an optional package or raise ImportError (showing QMessageBox.warning if parent is given)."""
    try:
        return importlib.import_module(pkg)
    except ModuleNotFoundError as exc:
        msg = (
            f"{feature or 'This feature'} requires optional package '{pkg}' ([{extra}] extra).\n"
            f"Install it with: uv sync --extra {extra}  or  pip install 'boris-next[{extra}]'"
        )
        if parent is not None:
            from PySide6.QtWidgets import QMessageBox, QWidget

            QMessageBox.warning(parent if isinstance(parent, QWidget) else None, cfg.programName, msg)
        raise ImportError(msg) from exc


def extract_exif_DateTimeOriginal(file_path: str) -> int:
    """Extract EXIF DateTimeOriginal/DateTimeDigitized/DateTime via Pillow, falling back to filename; return epoch int or -1."""
    if not Path(file_path).is_file():
        return -1
    try:
        from PIL import Image

        with Image.open(file_path) as img:
            exif = img.getexif()
        ifd = exif.get_ifd(0x8769)
        for raw in (ifd.get(36867), ifd.get(36868), exif.get(36867), exif.get(36868), exif.get(306)):
            if not raw:
                continue
            text = (raw.decode("ascii", errors="ignore") if isinstance(raw, bytes) else str(raw)).strip("\x00 \t\r\n")
            parts = text.split()
            if len(parts) >= 2 and len(parts[0]) >= 10:
                try:
                    dt_str = f"{parts[0][:10].replace(':', '-')} {parts[1][:8]}"
                    return int(datetime.datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S").timestamp())
                except ValueError:
                    continue
    except Exception:  # noqa: BLE001
        logger.debug("EXIF extraction failed for %s; falling back to filename", file_path)
    stem = Path(file_path).stem
    for fmt in ("%Y-%m-%d_%H%M%S", "%Y-%m-%d_%H:%M:%S"):
        try:
            return int(datetime.datetime.strptime(stem, fmt).timestamp())
        except ValueError:
            continue
    return -1


def _parse_creation_time(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(str(raw).strip())
    except ValueError:
        return None
    if parsed.year == 1904 and parsed.month == 1 and parsed.day == 1:
        return None
    return parsed.timestamp()


def extract_video_creation_date(file_path: str, ffmpeg_bin: str = "ffmpeg") -> float | None:
    """Return the media creation_time epoch timestamp via ffprobe or ffmpeg -i fallback (None if absent or 1904-01-01)."""
    logger.debug(f"extract_video_creation_date for {file_path}")
    if not Path(file_path).is_file():
        logger.debug(f"{file_path} not found")
        return None
    ffprobe_bin = ""
    if ffmpeg_bin:
        cand = ffmpeg_bin.replace("ffmpeg", "ffprobe")
        if cand != ffmpeg_bin and (Path(cand).is_file() or which(cand) is not None):
            ffprobe_bin = cand
    if not ffprobe_bin:
        ffprobe_bin = which("ffprobe") or ""
    if ffprobe_bin:
        try:
            proc = subprocess.run(
                [ffprobe_bin, "-hide_banner", "-v", "error", "-print_format", "json", "-show_format", str(file_path)],
                capture_output=True,
                text=True,
                shell=False,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                tags = (json.loads(proc.stdout).get("format") or {}).get("tags") or {}
                raw = next((v for k, v in tags.items() if k.lower() == "creation_time" and v), None)
                return _parse_creation_time(raw)
        except Exception as exc:  # noqa: BLE001
            logger.debug("ffprobe creation_time lookup failed for %s: %s", file_path, exc)
    ff_bin = ffmpeg_bin if (ffmpeg_bin and (Path(ffmpeg_bin).is_file() or which(ffmpeg_bin) is not None)) else (which("ffmpeg") or "")
    if not ff_bin:
        ok, cand = check_ffmpeg_path()
        ff_bin = cand if ok else ""
    if not ff_bin:
        return None
    try:
        proc = subprocess.run(
            [ff_bin, "-hide_banner", "-i", str(file_path)],
            capture_output=True,
            text=True,
            shell=False,
            check=False,
        )
        m = re.search(r"^\s*creation_time\s*:\s*(.+)$", proc.stderr or "", re.IGNORECASE | re.MULTILINE)
        return _parse_creation_time(m.group(1)) if m else None
    except Exception:  # noqa: BLE001
        return None


def extract_date_time_from_file_name(file_path: str) -> int | None:
    """
    extract YYYY-MM-DD_HHMMSS or YYYY-MM-DD_HH:MM:SS from file name
    """

    patterns = (r"\d{4}-\d{2}-\d{2}_\d{6}", r"\d{4}-\d{2}-\d{2}_\d{2}:\d{2}:\d{2}")
    for pattern in patterns:
        matches = re.findall(pattern, file_path)

        if matches:
            if pattern == r"\d{4}-\d{2}-\d{2}_\d{6}":
                logger.debug(
                    f"extract_date_time_from_file_name timestamp from {file_path}: {int(datetime.datetime.strptime(matches[0], '%Y-%m-%d_%H%M%S').timestamp())}"
                )

                return int(datetime.datetime.strptime(matches[0], "%Y-%m-%d_%H%M%S").timestamp())

            if pattern == r"\d{4}-\d{2}-\d{2}_\d{2}:\d{2}:\d{2}":
                logger.debug(
                    f"extract_date_time_from_file_name timestamp from {file_path}: {int(datetime.datetime.strptime(matches[0], '%Y-%m-%d_%H:%M:%S').timestamp())}"
                )

                return int(datetime.datetime.strptime(matches[0], "%Y-%m-%d_%H:%M:%S").timestamp())

    return None


def mpv_lib_version(argv=None) -> tuple[str, str, str]:
    """Return active media backend metadata as (backend_name, qt_media_backend, versions)."""
    info = media_backend.backend_info()
    return (
        info["name"],
        info["qt_media_backend"],
        f"Qt {info['qt_version']} / PySide6 {info['pyside6_version']}",
    )


def error_info(exc_info: tuple) -> tuple:
    """
    return details about error
    usage: error_info(sys.exc_info())

    Args:
        sys.exc_info() (tuple):

    Returns:
        tuple: error type, error file name, error line number
    """

    exc_type, exc_obj, exc_tb = exc_info
    fname = os.path.split(exc_tb.tb_frame.f_code.co_filename)[1]

    return (f"{exc_type}: {exc_obj}", fname, exc_tb.tb_lineno)


def pil2pixmap(im: Any) -> QPixmap:
    """
    convert PIL image to pixmap
    see https://stackoverflow.com/questions/34697559/pil-image-to-qpixmap-conversion-issue
    """
    from PIL.ImageQt import Image

    if im.mode == "RGB":
        r, g, b = im.split()
        im = Image.merge("RGB", (b, g, r))
    elif im.mode == "RGBA":
        r, g, b, a = im.split()
        im = Image.merge("RGBA", (b, g, r, a))
    elif im.mode == "L":
        im = im.convert("RGBA")

    im2 = im.convert("RGBA")
    data = im2.tobytes("raw", "RGBA")
    qim = QImage(data, im.size[0], im.size[1], QImage.Format_ARGB32)
    pixmap = QPixmap.fromImage(qim)
    return pixmap


def replace_leading_trailing_chars(s: str, old_char: str, new_char: str) -> str:
    """
    replace leading and trailing old_char by new_char

    Args:
        s: string
        old_char: character to be replaced
        new_char: character for replacing

    Returns:
        str: string with characters replaced
    """

    sp = s.partition(s.strip(old_char))

    return f"{sp[0].replace(old_char, new_char)}{sp[1]}{sp[2].replace(old_char, new_char)}"


def return_file_header(file_name: str, row_number: int = 5) -> list:
    """
    return file header

    Args:
        file_name (str): path of file
        row_number (int): number of rows to return

    Returns:
        list: first row_number row(s) of file_name
    """
    header: list = []
    try:
        with open(file_name) as f_in:
            for _ in range(row_number):
                header.append(f_in.readline())
    except Exception:  # noqa: BLE001
        return []
    return header


def return_file_header_footer(file_name: str, file_row_number: int = 0, row_number: int = 5) -> tuple[list, list]:
    """
    return file header and footer

    Args:
        file_name (str): path of file
        file_row_number (int): total rows number of file
        row_number (int): number of rows to return

    Returns:
        list: first row_number row(s) of file_name
    """
    header: list = []
    footer: list = []
    try:
        row_idx: int = 0
        with open(file_name, "rt") as f_in:
            for row in f_in:
                if row_idx < row_number:
                    header.append(row.strip())
                if file_row_number > row_number * 2 and (row_idx >= file_row_number - row_number):
                    footer.append(row.strip())
                row_idx += 1

    except Exception:  # noqa: BLE001
        return [], []
    return header, footer


def convertTime(time_format: str, sec: float | dec) -> str | None:
    """
    convert time in base at the current format (S or HHMMSS)

    Args:
        sec (float): time in seconds

    Returns:
        string: time in base of current format (self.config_param["time_format"] S or cfg.HHMMSS)
    """

    if isinstance(sec, dec) and sec.is_nan():
        return cfg.NA

    if time_format == cfg.S:
        return f"{sec:.3f}"

    if time_format == cfg.HHMMSS:
        return seconds2time(sec)

    return None


def smart_time_format(sec: float | dec, time_format: str = cfg.S, cutoff: dec = cfg.SMART_TIME_CUTOFF_DEFAULT) -> str:
    """
    Smart time format
    returns time in seconds if <= cutoff else in HH:MM:SS.ZZZ format
    """
    # cutoff = 0 follows the time format selectd by user
    if cutoff == 0:
        return convertTime(time_format, sec)
    if sec <= cutoff:
        return f"{sec:.3f}"
    else:
        return seconds2time(sec)


def convert_time_to_decimal(pj: dict) -> dict:
    """
    convert time of project from float to decimal

    Args:
        pj (dict): BORIS project

    Returns:
        dict: BORIS project
    """
    for obs_id in pj[cfg.OBSERVATIONS]:
        if cfg.TIME_OFFSET in pj[cfg.OBSERVATIONS][obs_id]:
            if pj[cfg.OBSERVATIONS][obs_id][cfg.TIME_OFFSET] is not None:
                pj[cfg.OBSERVATIONS][obs_id][cfg.TIME_OFFSET] = dec(str(pj[cfg.OBSERVATIONS][obs_id][cfg.TIME_OFFSET]))
            else:
                pj[cfg.OBSERVATIONS][obs_id][cfg.TIME_OFFSET] = dec("0.000")
        for idx, _ in enumerate(pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS]):
            pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS][idx][cfg.EVENT_TIME_FIELD_IDX] = dec(
                pj[cfg.OBSERVATIONS][obs_id][cfg.EVENTS][idx][cfg.EVENT_TIME_FIELD_IDX]
            ).quantize(dec(".001"))

    return pj


def count_media_file(media_files: dict) -> int:
    """
    count number of media file for observation
    """
    return sum([len(media_files[idx]) for idx in media_files])


def txt2np_array(
    file_name: str, columns_str: str, substract_first_value: str, converters=None, column_converter=None
) -> tuple[bool, str, Any]:
    """
    read a txt file (tsv or csv) and return a np array with columns cited in columns_str

    Args:
        file_name (str): path of the file to load in numpy array
        columns_str (str): indexes of columns to be loaded. First columns must be the timestamp. Example: "4,5"
        substract_first_value (str): "True" or "False"
        converters (dict): dictionary containing converters
        column_converter (dict): dictionary key: column index, value: converter name

    Returns:
        bool: True if data successfullly loaded, False if case of error
        str: error message. Empty if success
        numpy array: data. Empty if not data failed to be loaded

    """
    import numpy as np
    if converters is None:
        converters = {}
    if column_converter is None:
        column_converter = {}

    # check columns
    try:
        columns = [int(x) - 1 for x in columns_str.split(",")]
    except Exception:  # noqa: BLE001
        return False, f"Problem with columns {columns_str}", np.array([])

    # check converters
    np_converters: dict = {}
    for column_idx in column_converter:
        if column_converter[column_idx] in converters:
            conv_name = column_converter[column_idx]

            function = f"""def {conv_name}(INPUT):\n"""
            function += """    INPUT = INPUT.decode("utf-8") if isinstance(INPUT, bytes) else INPUT\n\n"""
            for line in converters[conv_name]["code"].split("\n"):
                function += f"    {line}\n"
            function += """    return OUTPUT"""

            print("=============")
            print(function)
            print("=============")

            import types

            mod = types.ModuleType("converter_module")
            exec(function, mod.__dict__)

            # np_converters[column_idx - 1] = locals()['conv_name']
            np_converters[column_idx - 1] = getattr(mod, conv_name)

        else:
            return False, f"converter {column_converter[column_idx]} not found", np.array([])

    # snif txt file
    try:
        with open(file_name) as csvfile:
            buff = csvfile.read(4096)
            snif = csv.Sniffer()
            dialect = snif.sniff(buff)

        # count number of header rows
        header_rows_nb = 0
        csv.register_dialect("dialect", dialect)
        with open(file_name, "r") as f:
            reader = csv.reader(f, dialect="dialect")
            for row in reader:
                for value in row:
                    try:
                        float(value)
                    except ValueError:
                        continue
                    break
                else:
                    header_rows_nb += 1
                    continue
                # Only leading nonnumeric rows are part of the header.
                break

    except Exception:  # noqa: BLE001
        return False, f"{sys.exc_info()[1]}", np.array([])

    try:
        data = np.loadtxt(file_name, delimiter=dialect.delimiter, usecols=columns, skiprows=header_rows_nb, converters=np_converters)

    except Exception:  # noqa: BLE001
        return False, f"{sys.exc_info()[1]}", np.array([])

    # check if first value must be substracted
    if substract_first_value == "True":
        data[:, 0] -= data[:, 0][0]

    return True, "", data


def versiontuple(version_str: str) -> tuple:
    """
    Convert version from str to tuple of str

    Args:
        version_str (str): version

    Returns:
        tuple[str, str, str]: version in tuple format (for comparison)
    """
    filled = []
    for point in version_str.split("."):
        filled.append(point.zfill(8))
    return tuple(filled)


def behavior_user_color(ethogram: dict, behavior_code: str) -> str | None:
    """
    returns the color of behavior if defined else None
    """
    for value in ethogram.values():
        if value[cfg.BEHAVIOR_CODE] == behavior_code:
            if value.get(cfg.COLOR, None) == "":
                return None
            else:
                return value.get(cfg.COLOR, None)

    return None


def behav_category_user_color(behavioral_categories: dict, name: str) -> str | None:
    """
    returns the color of the behavioral category if defined else None
    """
    for key in behavioral_categories:
        if behavioral_categories[key]["name"] == name:
            return behavioral_categories[key].get(cfg.COLOR, None)

    return None


def state_behavior_codes(ethogram: dict) -> list:
    """
    returns a list of behavior codes defined as STATE event

    Args:
        ethogram (dict): ethogram dictionary

    Returns:
        list: list of behavior codes defined as STATE event

    """
    return [ethogram[x][cfg.BEHAVIOR_CODE] for x in ethogram if ethogram[x][cfg.TYPE] in cfg.STATE_EVENT_TYPES]


def point_behavior_codes(ethogram: dict) -> list:
    """
    returns a list of behavior codes defined as POINT event

    Args:
        ethogram (dict): ethogram dictionary

    Returns:
        list: list of behavior codes defined as POINT event

    """
    return [ethogram[x][cfg.BEHAVIOR_CODE] for x in ethogram if ethogram[x][cfg.TYPE] in (cfg.POINT_EVENT, cfg.POINT_EVENT_WITH_CODING_MAP)]


def flatten_list(nested_list) -> list:
    """
    Flatten a list of lists.
    """
    flattened: list = []
    for item in nested_list:
        if isinstance(item, list):
            flattened.extend(flatten_list(item))
        else:
            flattened.append(item)
    return flattened


def get_current_states_modifiers_by_subject(
    state_behaviors_codes: list, events: list, subjects: dict, time_: dec, include_modifiers: bool = False
) -> dict:
    """
    get current states and modifiers (if requested) for subjects at given time

    Args:
        state_behaviors_codes (list): list of behavior codes defined as STATE event
        events (list): list of events
        subjects (dict): dictionary of subjects
        time (Decimal): time or image index for an observation from images
        include_modifiers (bool): include modifier if True (default: False)

    Returns:
        dict: current states by subject. dict of list
    """
    current_states: dict = {}
    if (isinstance(time_, dec) and time_.is_nan()) or (isinstance(time_, float) and math.isnan(time_)):
        for idx in subjects:
            current_states[idx] = []
        return current_states

    store = event_store_mod.lookup_store(events)
    if store is not None:
        return store.active_states_at(time_, state_codes=state_behaviors_codes, subjects=subjects, include_modifiers=include_modifiers)

    img_col = cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_INDEX]
    path_col = cfg.PJ_OBS_FIELDS[cfg.IMAGES][cfg.IMAGE_PATH]
    is_images = any(
        len(x) > path_col
        and event_store_mod._is_nan(x[cfg.EVENT_TIME_FIELD_IDX])
        and isinstance(x[img_col], int)
        and not isinstance(x[img_col], bool)
        and isinstance(x[path_col], str)
        for x in events
    )
    return event_store_mod._legacy_active_states(state_behaviors_codes, events, subjects, time_, include_modifiers, is_images)


def get_current_states_modifiers_by_subject_2(state_behaviors_codes: list, events: list, subjects: dict, time: dec) -> dict:
    """
    get current states and modifiers for subjects at given time
    differs from get_current_states_modifiers_by_subject in the output format: [behavior, modifiers]

    Args:
        state_behaviors_codes (list): list of behavior codes defined as STATE event
        events (list): list of events
        subjects (dict): dictionary of subjects
        time (Decimal): time

    Returns:
        dict: current states by subject. dict of list
    """
    current_states = {}
    for idx in subjects:
        current_states[idx] = []
        for sbc in state_behaviors_codes:
            bl = [
                (x[cfg.EVENT_BEHAVIOR_FIELD_IDX], x[cfg.EVENT_MODIFIER_FIELD_IDX])
                for x in events
                if x[cfg.EVENT_SUBJECT_FIELD_IDX] == subjects[idx][cfg.SUBJECT_NAME]
                and x[cfg.EVENT_BEHAVIOR_FIELD_IDX] == sbc
                and x[cfg.EVENT_TIME_FIELD_IDX] <= time
            ]

            if len(bl) % 2:  # test if odd
                current_states[idx].append(bl[-1])

    return current_states


def get_current_points_by_subject(
    point_behaviors_codes: list,
    events: list,
    subjects: dict,
    time: dec,
    tolerance: dec,
    include_modifiers: bool = False,
) -> dict:
    """
    get point events for subjects between given time (time) and (time + tolerance)
    includes modifiers
    Args:
        point_behaviors_codes (list): list of behavior codes defined as POINT event
        events (list): list of events
        subjects (dict): dictionary of subjects
        time (Decimal): time (s)
        tolerance (Decimal): tolerance (s)
        include_modifiers (bool): True to include modifiers

    Returns:
        dict: current point behaviors by subject. dict of list
    """

    current_points = {}
    for idx in subjects:
        current_points[idx] = []
        for sbc in point_behaviors_codes:
            # if include_modifiers:
            point_events = [
                (x[cfg.EVENT_BEHAVIOR_FIELD_IDX], x[cfg.EVENT_MODIFIER_FIELD_IDX])
                for x in events
                if x[cfg.EVENT_SUBJECT_FIELD_IDX] == subjects[idx]["name"]
                and x[cfg.EVENT_BEHAVIOR_FIELD_IDX] == sbc
                # and abs(x[EVENT_TIME_FIELD_IDX] - time) <= tolerance
                and time <= x[cfg.EVENT_TIME_FIELD_IDX] < (time + tolerance)
            ]
            for point_event in point_events:
                current_points[idx].append(point_event)

    return current_points


def check_txt_file(file_name: str) -> dict:
    """
    Extract parameters of txt file (test for tsv csv)

    Args:
        filename (str): path of file to be analyzed

    Returns:
        dict: {"homogeneous": True or False,
               "fields_number": number of fields,
               "separator": separator char
              }
    """
    try:
        # snif txt file
        with open(file_name) as csvfile:
            buff = csvfile.read(4096)
            snif = csv.Sniffer()
            dialect = snif.sniff(buff)
            has_header = snif.has_header(buff)

        csv.register_dialect("dialect", dialect)
        rows_len: list = []
        with open(file_name, "r") as f:
            reader = csv.reader(f, dialect="dialect")
            for row in reader:
                if not row:
                    continue
                rows_len.append(len(row))

        rows_number = len(rows_len)
        rows_uniq_len = set(rows_len)

        # test if file empty
        if not rows_uniq_len:
            return {"error": "The file is empty"}

        if len(rows_uniq_len) == 1:
            return {
                "homogeneous": True,
                "fields number": rows_len[0],
                "separator": dialect.delimiter,
                "rows number": rows_number,
                "has header": has_header,
            }
        else:
            return {"homogeneous": False}
    except Exception:
        return {"error": str(sys.exc_info()[1])}


def extract_wav(ffmpeg_bin: str, media_file_path: str, tmp_dir: str) -> str:
    """
    extract wav from media file and save file in tmp_dir

    Args:
        media_file_path (str): media file path
        tmp_dir (str): temporary dir where to save wav file

    Returns:
        str: wav file path or "" if error
    """

    wav_file_path = Path(tmp_dir) / Path(media_file_path + ".wav").name

    # check if media file is a wav file
    try:
        wav = wave.open(media_file_path, "r")
        wav.close()
        logger.debug(f"{media_file_path} is a WAV file. Copying in the temp directory...")
        copyfile(media_file_path, wav_file_path)
        logger.debug(f"{media_file_path} copied in {wav_file_path}")
        return str(wav_file_path)
    except Exception:
        if wav_file_path.is_file():
            return str(wav_file_path)
        # extract wav file using FFmpeg

        try:
            p = subprocess.Popen(
                [ffmpeg_bin, "-i", media_file_path, "-y", "-ac", "1", "-vn", str(wav_file_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
            )
        except OSError as exc:
            logger.debug(f"extract_wav failed to launch {ffmpeg_bin}: {exc}")
            return ""
        out, error = p.communicate()
        out, error = out.decode("utf-8"), error.decode("utf-8")
        logger.debug(f"{out}, {error}")

        if "does not contain any stream" not in error:
            if wav_file_path.is_file():
                return str(wav_file_path)
            return ""
        else:
            return ""


def decimal_default(obj):
    if isinstance(obj, dec):
        return float(round(obj, 3))
    raise TypeError


def complete(lst: list, max_: int) -> list:
    """
    complete list with empty string ("") until len = max

    Args:
        lst (list): list to complete
        max_ (int): number of items to reach

    Returns:
        list: list completed to max_ items with empty string ("")
    """
    while len(lst) < max_:
        lst.append("")
    return lst


def datetime_iso8601(dt) -> str:
    """
    current date time in ISO8601 format without microseconds
    example: 2019-06-13 10:01:02

    Returns:
        str: date time in ISO8601 format without microseconds
    """
    return dt.isoformat(sep=" ", timespec="seconds")


def seconds_of_day(timestamp: dt.datetime) -> dec:
    """
    return the number of seconds since start of the day

    Returns:
        dev: number of seconds since the start of the day
    """

    # logger.debug("function: seconds_of_day")
    # logger.debug(f"{timestamp = }")

    t = timestamp.time()
    return dec(t.hour * 3600 + t.minute * 60 + t.second + t.microsecond / 1000000).quantize(dec("0.001"))


def sorted_keys(d: dict) -> list:
    """
    return list of sorted keys of provided dictionary

    Args:
        d (dict): dictionary

    Returns:
         list: dictionary keys sorted numerically
    """
    return [str(x) for x in sorted([int(x) for x in d.keys()])]


def intfloatstr(s: str) -> int:
    """
    convert str in int or float or return str
    """

    try:
        return int(s)
    except Exception:
        try:
            return f"{float(s):0.3f}"
        except Exception:
            return s


def distance(p1: tuple, p2: tuple) -> float:
    """
    euclidean distance between 2 points
    """
    x1, y1 = p1
    x2, y2 = p2
    return ((x1 - x2) ** 2 + (y1 - y2) ** 2) ** 0.5


def angle(vertex: tuple, side1: tuple, side2: tuple) -> float:
    """
    Determine the angle between 3 points (p1 must be the vertex)
    return angle in degree

    Args:
        vertex (tuple): vertex
        side1 (tuple): side 1
        side2 (tuple): side 2

    Returns:
        float: angle between side1 - vertex - side2
    """
    return (
        math.acos(
            (distance(vertex, side1) ** 2 + distance(vertex, side2) ** 2 - distance(side1, side2) ** 2)
            / (2 * distance(vertex, side1) * distance(vertex, side2))
        )
        / math.pi
        * 180
    )


def oriented_angle(P1: tuple, P2: tuple, P3: tuple) -> float:
    """
    Calculate the oriented angle between two segments.

    Args:
        P1 (tuple): Coordinates of the vertex
        P2 (tuple): Coordinates of the first point
        P3 (tuple): Coordinates of the second point

    Returns:
        float: The oriented angle between the two segments in degrees.
    """

    x1, y1 = P1
    x2, y2 = P2
    x3, y3 = P1
    x4, y4 = P3

    angle_AB = math.atan2(y2 - y1, x2 - x1)
    angle_CD = math.atan2(y4 - y3, x4 - x3)

    oriented_angle = math.degrees(angle_AB - angle_CD)

    return oriented_angle


def oriented_angle_trigo(B: tuple[float, float], A: tuple[float, float], C: tuple[float, float]) -> float:
    """
    Calculates the oriented angle between vectors BA and BC, in degrees.
    The angle is positive in the counter-clockwise (trigonometric) direction.

    Parameters:
        B: The pivot point (the origin of the vectors BA and BC).
        A, C: Points that define the vectors.

    Returns:
        Angle in degrees, between 0 and 360.
    """
    # Vectors BA and BC
    v1 = (A[0] - B[0], A[1] - B[1])
    v2 = (C[0] - B[0], C[1] - B[1])

    # Dot product and 2D cross product (determinant)
    dot = v1[0] * v2[0] + v1[1] * v2[1]
    det = v1[0] * v2[1] - v1[1] * v2[0]

    # Signed angle in radians, then converted to degrees
    angle_rad = math.atan2(det, dot)
    angle_deg = math.degrees(angle_rad)

    if angle_deg < 0:
        angle_deg += 360

    return angle_deg


def mem_info():
    """Return RAM stats (total_memory, used_memory, free_memory in MiB) without spawning subprocesses."""

    if sys.platform.startswith("linux"):
        try:
            info: dict[str, int] = {}
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    if ":" in line:
                        key, rest = line.split(":", 1)
                        parts = rest.split()
                        if parts and parts[0].isdigit():
                            info[key] = int(parts[0])
            tot_mb = info["MemTotal"] // 1024
            avail_mb = info.get("MemAvailable", info.get("MemFree", 0)) // 1024
            return False, {
                "total_memory": tot_mb,
                "used_memory": max(0, tot_mb - avail_mb),
                "free_memory": avail_mb,
            }
        except Exception:
            return True, {"msg": error_info(sys.exc_info())[0]}

    if sys.platform.startswith("darwin"):
        try:
            import ctypes
            import ctypes.util

            libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib")
            total = ctypes.c_uint64(0)
            size = ctypes.c_size_t(ctypes.sizeof(total))
            if libc.sysctlbyname(b"hw.memsize", ctypes.byref(total), ctypes.byref(size), None, 0) != 0:
                total.value = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            free_pages = ctypes.c_uint64(0)
            fsize = ctypes.c_size_t(ctypes.sizeof(free_pages))
            free_bytes = (
                free_pages.value * page_size
                if libc.sysctlbyname(b"vm.page_free_count", ctypes.byref(free_pages), ctypes.byref(fsize), None, 0) == 0
                else 0
            )
            tot_mb, free_mb = total.value // (1024 * 1024), free_bytes // (1024 * 1024)
            return False, {"total_memory": tot_mb, "used_memory": max(0, tot_mb - free_mb), "free_memory": free_mb}
        except Exception:
            return True, {"msg": error_info(sys.exc_info())[0]}

    if sys.platform.startswith("win"):
        try:
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32)] + [
                    (f, ctypes.c_uint64)
                    for f in ("ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile", "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")
                ]

            stat = _MEMORYSTATUSEX(dwLength=ctypes.sizeof(_MEMORYSTATUSEX))
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                raise OSError("GlobalMemoryStatusEx failed")
            tot_mb, free_mb = stat.ullTotalPhys / (1024 * 1024), stat.ullAvailPhys / (1024 * 1024)
            return False, {"total_memory": tot_mb, "used_memory": max(0.0, tot_mb - free_mb), "free_memory": free_mb}
        except Exception:
            return True, {"msg": error_info(sys.exc_info())[0]}

    return True, {"msg": "Unknown operating system"}


get_memory = mem_info


def polygon_area(poly: list) -> float:
    """
    area of polygon
    from http://www.mathopenref.com/coordpolygonarea.html
    """
    tot = 0
    for p in range(len(poly)):
        x1, y1 = poly[p]
        n = (p + 1) % len(poly)
        x2, y2 = poly[n]
        tot += x1 * y2 - x2 * y1

    return abs(tot / 2)


def polyline_length(poly: list) -> float:
    """
    length of polyline
    """
    tot = 0
    for p in range(1, len(poly)):
        x1, y1 = poly[p - 1]
        x2, y2 = poly[p]
        tot += ((x1 - x2) ** 2 + (y1 - y2) ** 2) ** 0.5

    return tot


def url2path(url: str) -> str:
    """
    convert URL in local path name
    under windows, check if path name begin with /
    """

    import urllib.parse

    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    # check / for windows
    if sys.platform.startswith("win") and path.startswith("/"):
        path = path[1:]
    return path


def float2decimal(f):
    """
    return decimal value
    """
    return dec(str(f))


def time2seconds(time_: str) -> dec:
    """
    convert hh:mm:ss.s to number of seconds (decimal)

    Args
        time (str): time (hh:mm:ss.zzz format)

    Returns:
        Decimal: time in seconds
    """

    if " " in time_:
        try:
            return dec(str(dt.datetime.strptime(time_, "%Y-%m-%d %H:%M:%S.%f").timestamp()))
        except Exception:
            return dec("0.000")
    else:
        try:
            flag_neg = "-" in time_
            time_ = time_.replace("-", "")
            tsplit = time_.split(":")
            h, m, s = int(tsplit[0]), int(tsplit[1]), dec(tsplit[2])
            return dec(-(h * 3600 + m * 60 + s)) if flag_neg else dec(h * 3600 + m * 60 + s)
        except Exception:
            return dec("0.000")


def seconds2time(sec: dec | None) -> str:
    """
    convert seconds to hh:mm:ss.sss duration format

    Args:
        sec (Decimal): time in seconds
    Returns:
        str: time in format hh:mm:ss
    """
    if sec is None:
        return cfg.NA

    try:
        sec_dec = dec(str(sec))
    except (ArithmeticError, TypeError, ValueError):
        return cfg.NA

    if not sec_dec.is_finite():
        return cfg.NA

    neg_sign = "-" if sec_dec < 0 else ""
    total_ms = int((abs(sec_dec) * dec("1000")).to_integral_value())

    hours, remainder_ms = divmod(total_ms, 3_600_000)
    minutes, remainder_ms = divmod(remainder_ms, 60_000)
    seconds, milliseconds = divmod(remainder_ms, 1_000)

    return f"{neg_sign}{hours:02}:{minutes:02}:{seconds:02}.{milliseconds:03}"


def safeFileName(s: str) -> str:
    """
    replace characters not allowed in file name by _
    """
    fileName = s
    notAllowedChars = ["/", "\\", ":", "*", "?", '"', "<", ">", "|", "\n", "\r"]
    for char in notAllowedChars:
        fileName = fileName.replace(char, "_")

    return fileName


def safe_xl_worksheet_title(title: str, output_format: str):
    """
    sanitize the XLS and XLSX worksheet title

    Args:
        title (str): title for worksheet
        output_format (str): xls or xlsx
    """
    if output_format in ("xls", "xlsx"):
        if output_format in ("xls"):
            title = title[:31]
        for forbidden_char in cfg.EXCEL_FORBIDDEN_CHARACTERS:
            title = title.replace(forbidden_char, " ")
    return title


def eol2space(s: str) -> str:
    """
    replace EOL char by space for all platforms

    Args:
        s (str): string to be converted

    Returns:
        str: string where /rn /r /n are converted in space
    """
    return s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def test_ffmpeg_path(FFmpegPath: str) -> tuple[bool, str]:
    """
    test if ffmpeg has valid path

    Args:
        FFmpegPath (str): ffmepg path to test

    Returns:
        bool: True: path found
        str: message
    """

    try:
        out, error = subprocess.Popen(
            [FFmpegPath, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
        ).communicate()
    except OSError as exc:
        logger.debug(f"test ffmpeg path error: {exc}")
        return False, "FFmpeg is required but it was not found.<br>See https://www.ffmpeg.org"
    logger.debug(f"test ffmpeg path output: {out}")
    logger.debug(f"test ffmpeg path error: {error}")

    if (b"avconv" in out) or (b"the Libav developers" in error):
        return False, "Please use FFmpeg from https://www.ffmpeg.org in place of FFmpeg from Libav project."

    if (b"ffmpeg version" not in out) and (b"ffmpeg version" not in error):
        return False, "FFmpeg is required but it was not found.<br>See https://www.ffmpeg.org"

    return True, ""


def check_ffmpeg_path() -> tuple[bool, str]:
    """Resolve an FFmpeg binary lazily via BORIS_FFMPEG_BIN, embedded misc/, PATH, then bundled imageio-ffmpeg."""
    seen: set[str] = set()

    def _try(cand: str | None) -> str | None:
        if not cand or cand in seen:
            return None
        seen.add(cand)
        return cand if test_ffmpeg_path(cand)[0] else None

    if (env_bin := os.environ.get("BORIS_FFMPEG_BIN", "").strip()) and (Path(env_bin).is_file() or which(env_bin) is not None) and (valid := _try(env_bin)):
        return True, valid
    embedded = Path(__file__).parent / "misc" / ("ffmpeg.exe" if sys.platform.startswith("win") else "ffmpeg")
    if embedded.is_file() and (valid := _try(str(embedded))):
        return True, valid
    if (sys_ffmpeg := which("ffmpeg")) and (valid := _try(sys_ffmpeg)):
        return True, valid
    try:
        import imageio_ffmpeg

        if (bundled := imageio_ffmpeg.get_ffmpeg_exe()) and Path(bundled).is_file() and (valid := _try(bundled)):
            return True, valid
    except Exception as exc:  # noqa: BLE001
        logger.debug("imageio-ffmpeg lookup unavailable: %s", exc)
    return False, "FFmpeg is not available"


def smart_size_format(n: float | int | str | None) -> str:
    """
    format with kb, Mb or Gb in base of value
    """
    if n is None:
        return cfg.NA
    if str(n) == "NA":
        return cfg.NA
    if math.isnan(n):
        return cfg.NA
    if n < 1_000:
        return f"{n:,.1f} b"
    if n < 1_000_000:
        return f"{n / 1_000:,.1f} Kb"
    if n < 1_000_000_000:
        return f"{n / 1_000_000:,.1f} Mb"
    return f"{n / 1_000_000_000:,.1f} Gb"


def get_systeminfo(argv=None) -> str:
    """
    returns info about the system
    """

    backend_name, qt_media_backend, backend_versions = mpv_lib_version(argv)

    system_info = (
        f"BORIS version: {version.__version__}\n"
        f"OS: {platform.uname().system} {platform.uname().release} {platform.uname().version}\n"
        f"CPU: {platform.uname().machine} {platform.uname().processor}\n"
        f"Python {platform.python_version()} ({'64-bit' if sys.maxsize > 2**32 else '32-bit'})\n"
        f"Qt {qVersion()} - PySide {pyside6_version}\n"
        f"Media backend: {backend_name}\n"
        f"Media backend driver: {qt_media_backend} ({backend_versions})\n\n"
    )

    r, memory = mem_info()
    if not r:
        system_info += (
            f"Memory (RAM)  Total: {memory.get('total_memory', 'Not available'):.2f} Mb  "
            f"Free: {memory.get('free_memory', 'Not available'):.2f} Mb\n\n"
        )

    return system_info


def parse_ffprobe_output(stdout_bytes: bytes, file_name: str, stderr_bytes: bytes = b"") -> dict:
    """Parse JSON stdout and stderr from ffprobe into BORIS media metadata."""
    if stderr_bytes and b"invalid data" in stderr_bytes:
        return {"error": f"{stderr_bytes}"}

    try:
        hasVideo = False
        hasAudio = False
        video_bitrate = None
        audio_bitrate = []
        resolution = None
        fps: float = 0
        sample_rate = None
        duration = None
        audio_duration = cfg.NA
        frames_number = None
        size = None
        audio_codec = None
        video_codec = None

        video_param = json.loads(stdout_bytes.decode("utf-8"))
        if "size" in video_param["format"]:
            size = int(video_param["format"]["size"])

        for stream in video_param["streams"]:
            if stream["codec_type"] == "video":
                hasVideo = True
                video_bitrate = int(stream["bit_rate"]) if "bit_rate" in stream else None
                resolution = f"{stream['width']}x{stream['height']}"

                if "r_frame_rate" in stream:
                    if stream["r_frame_rate"] == "0/0":
                        fps = 0
                    else:
                        try:
                            fps = eval(stream["r_frame_rate"])
                        except Exception:
                            fps = 0
                        if fps >= 1000 and "avg_frame_rate" in stream:  # case for some h265 video ("r_frame_rate": "1200000/1")
                            try:
                                fps = eval(stream["avg_frame_rate"])
                            except Exception:
                                pass

                fps = round(fps, 3)

                if "duration" in stream:
                    duration = float(stream["duration"])
                if "duration_ts" in stream:
                    frames_number = int(stream["duration_ts"])
                elif "nb_frames" in stream:
                    frames_number = int(stream["nb_frames"])
                else:
                    frames_number = None

                video_codec = stream["codec_long_name"] if "codec_long_name" in stream else None

            if stream["codec_type"] == "audio":
                hasAudio = True
                sample_rate = float(stream["sample_rate"]) if "sample_rate" in stream else cfg.NA
                audio_duration = float(stream["duration"]) if "duration" in stream else cfg.NA
                audio_codec = stream["codec_long_name"]
                audio_bitrate.append(int(stream.get("bit_rate", 0)))

        if duration is None:
            if "duration" in video_param["format"]:
                duration = float(video_param["format"]["duration"])
            else:
                duration = 0

        if "bit_rate" in video_param["format"]:
            all_bitrate = int(video_param["format"]["bit_rate"])
        else:
            all_bitrate = None

        if video_bitrate is None and all_bitrate is not None:
            video_bitrate = all_bitrate - sum(audio_bitrate)

        format_long_name = video_param["format"]["format_long_name"] if "format_long_name" in video_param["format"] else cfg.NA

        creation_time = cfg.NA
        if "tags" in video_param["format"] and "creation_time" in video_param["format"]["tags"]:
            creation_time = video_param["format"]["tags"]["creation_time"].replace("T", " ")
            if "." in creation_time:
                creation_time = creation_time.split(".")[0]

        return {
            "analysis_program": "ffprobe",
            "frames_number": frames_number,
            "duration_ms": duration * 1000,
            "duration": duration,
            "audio_duration": audio_duration,
            "fps": fps,
            "has_video": hasVideo,
            "has_audio": hasAudio,
            "bitrate": video_bitrate,
            "resolution": resolution,
            "sample_rate": sample_rate,
            "file size": size,
            "audio_codec": audio_codec,
            "video_codec": video_codec,
            "creation_time": creation_time,
            "format_long_name": format_long_name,
        }

    except Exception as e:
        return {"error": str(e)}


def parse_ffmpeg_output(stderr_bytes: bytes, file_name: str) -> dict:
    """Parse stderr output from `ffmpeg -hide_banner -i <file>` into BORIS media metadata."""
    duration, fps, hasVideo, hasAudio, bitrate = 0, 0, False, False, None
    rows = stderr_bytes.split(b"\n")

    for row in rows:
        if b"No such file or directory" in row:
            return {"error": "No such file or directory"}
        if b"Invalid data found when processing input" in row:
            return {"error": "This file does not seem to be a media file"}

    try:
        for row in rows:
            if b"Duration" in row:
                duration = time2seconds(row.split(b"Duration: ")[1].split(b",")[0].strip().decode("utf-8"))
                break
    except (ValueError, TypeError, IndexError, UnicodeDecodeError):
        duration = 0

    try:
        for row in rows:
            if b"bitrate:" in row:
                re_results = re.search(b"bitrate: (.{1,10}) kb", row, re.IGNORECASE)
                if re_results:
                    bitrate = int(re_results.group(1).strip()) * 1000
                break
    except (ValueError, TypeError, IndexError):
        bitrate = None

    fps = 0
    try:
        for row in rows:
            if b" fps," in row:
                re_results = re.search(b", (.{1,10}) fps,", row, re.IGNORECASE)
                if re_results:
                    fps = dec(re_results.group(1).strip().decode("utf-8"))
                    break
    except (ArithmeticError, ValueError, TypeError, IndexError, UnicodeDecodeError):
        fps = 0

    hasVideo, resolution = False, None
    try:
        for row in rows:
            if b"Stream #" in row and b"Video:" in row:
                hasVideo = True
                re_results = re.search(rb"\d{3,5}x\d{3,5}", row, re.IGNORECASE)
                if re_results:
                    resolution = re_results.group(0).decode("utf-8")
                break
    except (ValueError, TypeError, UnicodeDecodeError):
        hasVideo, resolution = False, None

    hasAudio = any(b"Stream #" in row and b"Audio:" in row for row in rows)

    if not hasVideo and not hasAudio:
        return {"error": "This file does not seem to be a media file"}

    return {
        "analysis_program": "ffmpeg",
        "frames_number": int(fps * duration),
        "duration_ms": duration * 1000,
        "duration": duration,
        "audio_duration": cfg.NA,
        "fps": fps,
        "has_video": hasVideo,
        "has_audio": hasAudio,
        "bitrate": bitrate,
        "resolution": resolution,
        "format_long_name": "",
    }


def ffprobe_media_analysis(ffmpeg_bin: str, file_name: str) -> dict:
    """
    analyse video parameters with ffprobe (if available)

    Args:
        ffmpeg_bin (str): ffmpeg path
        file_name (str): path of media file

    Returns:
        dict
    """

    # check ffprobe executable in same place than ffmpeg
    ffprobe_bin = ffmpeg_bin.replace("ffmpeg", "ffprobe")
    if not Path(ffprobe_bin).is_file() and which(ffprobe_bin) is None:
        return {"error": "ffprobe not found"}

    command = [
        ffprobe_bin,
        "-hide_banner",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        file_name,
    ]

    try:
        p = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False)
        out, error = p.communicate()
    except OSError as e:
        return {"error": str(e)}

    return parse_ffprobe_output(out, file_name, error)


def accurate_media_analysis(ffmpeg_bin: str, file_name: str) -> dict:
    """
    analyse frame rate and video duration with ffprobe or ffmpeg if ffprobe not available
    Returns parameters: duration, duration_ms, bitrate, frames_number, fps, has_video (True/False), has_audio (True/False)

    Args:
        ffmpeg_bin (str): ffmpeg path
        file_name (str): path of media file

    Returns:
        dict containing keys: duration, duration_ms, frames_number, bitrate, fps, has_video, has_audio

    """

    ffprobe_results = ffprobe_media_analysis(ffmpeg_bin, file_name)

    logger.debug(f"file_name: {file_name}")
    logger.debug(f"ffprobe_results: {ffprobe_results}")

    if ("error" not in ffprobe_results) and (ffprobe_results["bitrate"] is not None):
        return ffprobe_results

    command = [ffmpeg_bin, "-hide_banner", "-i", file_name]
    try:
        p = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, shell=False)
        _, error = p.communicate()
    except OSError as e:
        return {"error": str(e)}

    return parse_ffmpeg_output(error, file_name)


def behavior_color(colors_list: list, idx: int, default_color: str = "darkgray"):
    """
    return color with index corresponding to behavior index

    see BEHAVIORS_PLOT_COLORS list in config.py

    Args:
        colors_list (list): list of colors
        idx (int): index of behavior in all behaviors list (sorted)
        default_color (str): default color (if problem)

    Returns:
        str: color corresponding to behavior index

    """

    try:
        return colors_list[idx % len(colors_list)].replace("tab:", "")
    except Exception:
        return default_color


def all_behaviors(ethogram: dict) -> list:
    """
    extract all behaviors from the submitted ethogram
    behaviors are alphabetically sorted

    Args:
        ethogram (dict): ethogram

    Returns:
        list: behaviors code (alphabetically sorted)
    """

    return [ethogram[x][cfg.BEHAVIOR_CODE] for x in sorted_keys(ethogram)]


def all_subjects(subjects: dict) -> list:
    """
    extract all subjects from the subject configuration dictionary

    Args:
        subject configuration (dict)

    Returns:
        list: subjects name
    """

    return [subjects[x][cfg.SUBJECT_NAME] for x in sorted_keys(subjects)]


def has_coding_map(ethogram: dict, behavior_idx: str) -> bool:
    """
    check if behavior index has a coding map
    """
    if not ethogram.get(behavior_idx, False):
        return False
    if not ethogram[behavior_idx].get("coding map", False):
        return False
    return True


def dir_images_number(dir_path_str: str) -> dict:
    """
    return number of images in dir_path (see cfg.IMAGE_EXTENSIONS)
    """

    dir_path = Path(dir_path_str)
    if not dir_path.is_dir():
        return {"error": f"The directory {dir_path_str} does not exists"}
    img_count = 0
    for pattern in cfg.IMAGE_EXTENSIONS:
        img_count += len(list(dir_path.glob(pattern)))
        img_count += len(list(dir_path.glob(pattern.upper())))
    return {"number of images": img_count}


def intersection(A, B, C, D):
    """
    line segments intersection with decimal precision
    return True when intersection else False
    """
    getcontext().prec = 28

    xa, ya = dec(str(A[0])), dec(str(A[1]))
    xb, yb = dec(str(B[0])), dec(str(B[1]))
    xc, yc = dec(str(C[0])), dec(str(C[1]))
    xd, yd = dec(str(D[0])), dec(str(D[1]))

    # check if first segment is vertical
    try:
        if xa == xb:
            slope = (yc - yd) / (xc - xd)
            intersept = yc - slope * xc
            xm = xa
            ym = slope * xm + intersept

        # check if second segment is vertical
        elif xc == xd:
            slope = (ya - yb) / (xa - xb)
            intersept = ya - slope * xa
            xm = xc
            ym = slope * xm + intersept
        else:
            xm = (
                (xd * xa * yc - xd * xb * yc - xd * xa * yb - xc * xa * yd + xc * xa * yb + xd * ya * xb + xc * xb * yd - xc * ya * xb)
                / (-yb * xd + yb * xc + ya * xd - ya * xc + xb * yd - xb * yc - xa * yd + xa * yc)
            ).quantize(dec(".001"), rounding=ROUND_DOWN)
            ym = (
                (yb * xc * yd - yb * yc * xd - ya * xc * yd + ya * yc * xd - xa * yb * yd + xa * yb * yc + ya * xb * yd - ya * xb * yc)
                / (-yb * xd + yb * xc + ya * xd - ya * xc + xb * yd - xb * yc - xa * yd + xa * yc)
            ).quantize(dec(".001"), rounding=ROUND_DOWN)

        xmin1, xmax1 = min(xa, xb), max(xa, xb)
        xmin2, xmax2 = min(xc, xd), max(xc, xd)
        ymin1, ymax1 = min(ya, yb), max(ya, yb)
        ymin2, ymax2 = min(yc, yd), max(yc, yd)

        return xm >= xmin1 and xm <= xmax1 and xm >= xmin2 and xm <= xmax2 and ym >= ymin1 and ym <= ymax1 and ym >= ymin2 and ym <= ymax2

    except Exception:  # for cases xa=xb=xc=xd
        return True
