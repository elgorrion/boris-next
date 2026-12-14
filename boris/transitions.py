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

import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QFileDialog, QMessageBox

from . import config as cfg
from . import dialog, export_observation, select_observations, select_subj_behav

logger = logging.getLogger(__name__)


def behavioral_strings_analysis(strings, behav_seq_separator):
    """
    Analyze behavioral strings
    """

    rows = strings[:]
    sequences = []
    for row in rows:
        if behav_seq_separator:
            r = row.strip().split(behav_seq_separator)
        else:
            r = list(row.strip())

        sequences.append(r)

    # extract unique behaviors
    unique_behaviors = []
    for seq in sequences:
        for c in seq:
            if c not in unique_behaviors:
                unique_behaviors.append(c)

    unique_behaviors.sort()

    return sequences, unique_behaviors


def observed_transitions_matrix(sequences, behaviours, mode="frequency") -> str:
    """
    create the normalized matrix of observed transitions
    mode:
    * frequency:
    * number
    * frequencies_after_behaviors
    """

    logger.debug("function: observed_transitions_matrix")
    logger.debug(f"behaviours: {behaviours}")

    if "" in behaviours:
        behaviours.remove("")

    transitions = {}
    for behaviour in behaviours:
        if not behaviour:
            continue
        transitions[behaviour] = {}
        for behaviour2 in behaviours:
            transitions[behaviour][behaviour2] = 0

    for seq in sequences:
        for i in range(len(seq) - 1):
            if not seq[i]:
                continue
            if seq[i] in behaviours and seq[i + 1] in behaviours:
                transitions[seq[i]][seq[i + 1]] += 1

    transitions_total_number = sum([sum(transitions[x].values()) for x in transitions])

    if not transitions_total_number:
        return False

    out = "\t" + "\t".join(list(behaviours)) + "\n"
    for behaviour in behaviours:
        out += f"{behaviour}\t"
        for behaviour2 in behaviours:
            if mode == "frequency":
                out += f"{transitions[behaviour][behaviour2] / transitions_total_number}\t"
            elif mode == "number":
                out += f"{transitions[behaviour][behaviour2]}\t"
            elif mode == "frequencies_after_behaviors":
                if sum(transitions[behaviour].values()):
                    out += f"{transitions[behaviour][behaviour2] / sum(transitions[behaviour].values())}\t"
                else:
                    out += f"{transitions[behaviour][behaviour2]}\t"
        out = out[:-1] + "\n"

    return out


def create_transitions_gv_from_matrix(matrix, cutoff_all=0, cutoff_behavior=0, edge_label="percent_node") -> tuple:
    """
    create code for GraphViz
    matrix: matrix of frequency
    edge_label: (percent_node, fraction_node)
    return string containing graphviz code
    """

    behaviours = matrix.split("\n")[0].strip().split("\t")
    transitions = {}

    for row in matrix.split("\n")[1:]:
        if not row:
            continue

        transitions[row.split("\t")[0]] = {}
        for idx, r in enumerate(row.split("\t")[1:]):
            if "." in r:
                transitions[row.split("\t")[0]][behaviours[idx]] = float(r)
            else:
                transitions[row.split("\t")[0]][behaviours[idx]] = int(r)

    out = "digraph G { \n"

    for behaviour1 in behaviours:
        for behaviour2 in behaviours:
            if behaviour1 not in transitions or behaviour2 not in transitions:
                return True, "Error: the file does not seem a transition matrix"
            if transitions[behaviour1][behaviour2]:
                if edge_label == "percent_node" and transitions[behaviour1][behaviour2] > cutoff_all:
                    out += f'"{behaviour1}" -> "{behaviour2}" [label="{transitions[behaviour1][behaviour2]:0.3f}"];\n'

                if edge_label == "fraction_node":
                    transition_sum = sum(transitions[behaviour1].values())
                    if transitions[behaviour1][behaviour2] / transition_sum > cutoff_behavior:
                        out += '"{behaviour1}" -> "{behaviour2}" [label="{round(transitions[behaviour1][behaviour2] / transition_sum * 100, 1)}%"];\n'

    out += "\n}"
    return False, out


def transitions_matrix(self, mode):
    """
    create transitions frequencies matrix with selected observations, subjects and behaviors
    mode:
    * frequency
    * number
    * frequencies_after_behaviors
    """
    logger.debug("flag transitions_matrix function")

    # ask user observations to analyze
    _, selected_observations = select_observations.select_observations2(
        self, cfg.MULTIPLE, windows_title="Select observations for transitions matrix"
    )

    if not selected_observations:
        return

    parameters = select_subj_behav.choose_obs_subj_behav_category(
        self,
        selected_observations,
        show_include_modifiers=True,
        show_exclude_non_coded_behaviors=False,
        n_observations=len(selected_observations),
    )

    if parameters == {}:
        return

    if not parameters[cfg.SELECTED_SUBJECTS] or not parameters[cfg.SELECTED_BEHAVIORS]:
        return

    flagMulti = False
    if len(parameters[cfg.SELECTED_SUBJECTS]) == 1:
        file_name, _ = QFileDialog().getSaveFileName(
            None,
            "Create matrix of transitions " + mode,
            "",
            "Transitions matrix files (*.txt *.tsv);;All files (*)",
        )
        if not file_name:
            return
    else:
        exportDir = QFileDialog.getExistingDirectory(
            self,
            "Choose a directory to save the transitions matrices",
            str(Path.home()),
            options=QFileDialog.ShowDirsOnly,
        )
        if not exportDir:
            return
        flagMulti = True

    flag_overwrite_all = False
    for subject in parameters[cfg.SELECTED_SUBJECTS]:
        logger.debug(f"subjects: {subject}")

        strings_list = []
        for obs_id in selected_observations:
            strings_list.append(
                export_observation.events_to_behavioral_sequences(
                    self.pj, obs_id, subject, parameters, self.config_param["behav_seq_separator"]
                )
            )

        sequences, observed_behaviors = behavioral_strings_analysis(strings_list, self.config_param["behav_seq_separator"])

        observed_matrix = observed_transitions_matrix(
            sequences, sorted(list(set(observed_behaviors + parameters[cfg.SELECTED_BEHAVIORS]))), mode=mode
        )

        if not observed_matrix:
            QMessageBox.warning(self, cfg.programName, f"No transitions found for <b>{subject}</b>")
            continue

        logger.debug(f"observed_matrix {mode}:\n{observed_matrix}")

        if flagMulti:
            try:
                nf = f"{exportDir}{os.sep}{subject}_transitions_{mode}_matrix.tsv"

                if os.path.isfile(nf) and not flag_overwrite_all:
                    answer = dialog.MessageDialog(
                        cfg.programName,
                        f"A file with same name already exists.<br><b>{nf}</b>",
                        (cfg.OVERWRITE, cfg.OVERWRITE_ALL, cfg.CANCEL),
                    )
                    if answer == cfg.CANCEL:
                        continue
                    if answer == cfg.OVERWRITE_ALL:
                        flag_overwrite_all = True

                with open(nf, "w") as outfile:
                    outfile.write(observed_matrix)
            except Exception:  # noqa: BLE001
                QMessageBox.critical(self, cfg.programName, f"The file {nf} can not be saved")
        else:
            try:
                with open(file_name, "w") as outfile:
                    outfile.write(observed_matrix)

            except Exception:  # noqa: BLE001
                QMessageBox.critical(self, cfg.programName, f"The file {file_name} can not be saved")


def transitions_dot_script():
    """
    create dot script (graphviz language) from transitions frequencies matrix
    """

    file_names, _ = QFileDialog().getOpenFileNames(
        None,
        "Select one or more transitions matrix files",
        "",
        "Transitions matrix files (*.txt *.tsv);;All files (*)",
    )

    out = ""

    for file_name in file_names:
        with open(file_name, "r") as infile:
            result, gv = create_transitions_gv_from_matrix(infile.read(), cutoff_all=0, cutoff_behavior=0, edge_label="percent_node")
            if result:
                QMessageBox.critical(
                    None,
                    cfg.programName,
                    gv,
                )
                return

            try:
                with open(file_name + ".gv", "w") as file_out:
                    file_out.write(gv)
            except Exception:  # noqa: BLE001
                QMessageBox.critical(
                    None,
                    cfg.programName,
                    ("Error saving the file"),
                )
                return

            out += f"<b>{file_name}.gv</b> created<br>"

    if out:
        QMessageBox.information(
            None,
            cfg.programName,
            (f"{out}<br><br>The DOT scripts can be used with the Graphviz package or WebGraphviz to generate diagram"),
        )


_DOT_EDGE_RE = re.compile(r'"([^"]+)"\s*->\s*"([^"]+)"(?:\s*\[[^\]]*label="([^"]*)"[^\]]*\])?')


def _parse_transition_graph(dot_or_matrix: str) -> tuple[list[str], list[tuple[str, str, str]]]:
    """Extract ordered node labels and directed edges (src, dst, label) from DOT text or a TSV transition matrix."""
    text = (dot_or_matrix or "").strip()
    if not text:
        return [], []
    if "->" not in text:
        err, gv = create_transitions_gv_from_matrix(text, cutoff_all=0, cutoff_behavior=0, edge_label="percent_node")
        if err:
            return [], []
        text = gv
    nodes: list[str] = []
    edges: list[tuple[str, str, str]] = []
    for src, dst, label in _DOT_EDGE_RE.findall(text):
        for n in (src, dst):
            if n not in nodes:
                nodes.append(n)
        edges.append((src, dst, label or ""))
    return nodes, edges


def _draw_arrowhead(painter: QPainter, tip: QPointF, angle: float, size: float = 11.0) -> None:
    p1 = QPointF(tip.x() - size * math.cos(angle - 0.42), tip.y() - size * math.sin(angle - 0.42))
    p2 = QPointF(tip.x() - size * math.cos(angle + 0.42), tip.y() - size * math.sin(angle + 0.42))
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(QColor("#2b5c8f")))
    painter.drawPolygon(QPolygonF([tip, p1, p2]))
    painter.restore()


def _draw_edge_label(painter: QPainter, pos: QPointF, text: str) -> None:
    if not text:
        return
    fm = QFontMetricsF(painter.font())
    rect = QRectF(0.0, 0.0, fm.horizontalAdvance(text) + 10.0, fm.height() + 4.0)
    rect.moveCenter(pos)
    painter.save()
    painter.setPen(QPen(QColor("#cbd5e1"), 1.0))
    painter.setBrush(QBrush(QColor("#ffffff")))
    painter.drawRoundedRect(rect, 4.0, 4.0)
    painter.setPen(QPen(QColor("#1e293b")))
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
    painter.restore()


def render_transition_diagram_qt(dot_or_matrix: str, out_path: str | Path) -> bool:
    """Render a directed transition flow diagram directly to PNG or SVG via QPainter (zero Graphviz required)."""
    nodes, edges = _parse_transition_graph(dot_or_matrix)
    if not nodes:
        return False
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    n, is_svg = len(nodes), out.suffix.lower() == ".svg"
    size = max(760, min(1400, 560 + n * 70))
    if is_svg:
        from PySide6.QtSvg import QSvgGenerator

        device = QSvgGenerator()
        device.setFileName(str(out))
        device.setSize(QSize(size, size))
        device.setViewBox(QRectF(0, 0, size, size))
    else:
        device = QImage(size, size, QImage.Format.Format_ARGB32)
        device.fill(QColor("#ffffff"))
    painter = QPainter(device)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        if is_svg:
            painter.fillRect(0, 0, size, size, QColor("#ffffff"))
        node_font, edge_font = QFont("Sans Serif", 11, QFont.Weight.DemiBold), QFont("Sans Serif", 9)
        nr = max(34.0, min(68.0, max(QFontMetricsF(node_font).horizontalAdvance(lbl) for lbl in nodes) * 0.55 + 16.0))
        cx = cy = size / 2.0
        orbit = 0.0 if n == 1 else max(nr * 2.1, size * 0.34 - nr * 0.3)
        centers = {
            lbl: QPointF(cx + orbit * math.cos(-math.pi / 2 + 2.0 * math.pi * i / n), cy + orbit * math.sin(-math.pi / 2 + 2.0 * math.pi * i / n))
            for i, lbl in enumerate(nodes)
        }
        edge_set, edge_pen = {(s, d) for s, d, _ in edges}, QPen(QColor("#2b5c8f"), 2.0)
        painter.setFont(edge_font)
        for src, dst, label in edges:
            p0, p1 = centers[src], centers[dst]
            painter.setPen(edge_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if src == dst:
                ang = math.atan2(p0.y() - cy, p0.x() - cx) if (p0.x() != cx or p0.y() != cy) else -math.pi / 2
                s_pt = QPointF(p0.x() + nr * math.cos(ang - 0.38), p0.y() + nr * math.sin(ang - 0.38))
                e_pt = QPointF(p0.x() + nr * math.cos(ang + 0.38), p0.y() + nr * math.sin(ang + 0.38))
                c1 = QPointF(p0.x() + nr * 2.15 * math.cos(ang - 0.72), p0.y() + nr * 2.15 * math.sin(ang - 0.72))
                c2 = QPointF(p0.x() + nr * 2.15 * math.cos(ang + 0.72), p0.y() + nr * 2.15 * math.sin(ang + 0.72))
                path = QPainterPath(s_pt)
                path.cubicTo(c1, c2, e_pt)
                painter.drawPath(path)
                _draw_arrowhead(painter, e_pt, math.atan2(e_pt.y() - c2.y(), e_pt.x() - c2.x()))
                _draw_edge_label(painter, QPointF(p0.x() + nr * 1.95 * math.cos(ang), p0.y() + nr * 1.95 * math.sin(ang)), label)
                continue
            dx, dy = p1.x() - p0.x(), p1.y() - p0.y()
            dist = math.hypot(dx, dy) or 1.0
            nx, ny = -dy / dist, dx / dist
            bidir = (dst, src) in edge_set
            bend = min(70.0, dist * 0.22) if bidir else 0.0
            mid = QPointF((p0.x() + p1.x()) / 2.0 + nx * bend, (p0.y() + p1.y()) / 2.0 + ny * bend)
            ang0, ang1 = math.atan2(mid.y() - p0.y(), mid.x() - p0.x()), math.atan2(p1.y() - mid.y(), p1.x() - mid.x())
            s_pt, e_pt = QPointF(p0.x() + nr * math.cos(ang0), p0.y() + nr * math.sin(ang0)), QPointF(p1.x() - nr * math.cos(ang1), p1.y() - nr * math.sin(ang1))
            if bidir:
                path = QPainterPath(s_pt)
                path.quadTo(mid, e_pt)
                painter.drawPath(path)
                lbl_pos = QPointF(0.25 * s_pt.x() + 0.5 * mid.x() + 0.25 * e_pt.x(), 0.25 * s_pt.y() + 0.5 * mid.y() + 0.25 * e_pt.y())
            else:
                painter.drawLine(s_pt, e_pt)
                lbl_pos = QPointF((s_pt.x() + e_pt.x()) / 2.0 + nx * 12.0, (s_pt.y() + e_pt.y()) / 2.0 + ny * 12.0)
            _draw_arrowhead(painter, e_pt, ang1)
            _draw_edge_label(painter, lbl_pos, label)
        painter.setFont(node_font)
        node_pen, node_brush, text_pen = QPen(QColor("#2b5c8f"), 2.2), QBrush(QColor("#eef4fb")), QPen(QColor("#0f172a"))
        for lbl, center in centers.items():
            rect = QRectF(center.x() - nr, center.y() - nr, nr * 2.0, nr * 2.0)
            painter.setPen(node_pen)
            painter.setBrush(node_brush)
            painter.drawEllipse(rect)
            painter.setPen(text_pen)
            painter.drawText(rect.adjusted(6, 4, -6, -4), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, lbl)
    finally:
        painter.end()
    return bool(device.save(str(out))) if not is_svg else (out.is_file() and out.stat().st_size > 0)


def transitions_flow_diagram():
    """
    Create flow diagram PNG from transitions matrix using Graphviz `dot` if installed,
    or the built-in pure-Qt QPainter renderer otherwise.
    """
    file_names, _ = QFileDialog().getOpenFileNames(
        None,
        "Select one or more transitions matrix files",
        "",
        "Transitions matrix files (*.txt *.tsv);;All files (*)",
    )
    dot_bin = shutil.which("dot")
    out = ""
    for file_name in file_names:
        with open(file_name, "r", encoding="utf-8") as infile:
            err, gv = create_transitions_gv_from_matrix(infile.read(), cutoff_all=0, cutoff_behavior=0, edge_label="percent_node")
        if err:
            QMessageBox.critical(None, cfg.programName, gv)
            return

        out_png = f"{file_name}.png"
        rendered = False
        if dot_bin:
            tmp_gv = Path(tempfile.gettempdir()) / f"{Path(file_name).name}.tmp.gv"
            try:
                tmp_gv.write_text(gv, encoding="utf-8")
                proc = subprocess.run([dot_bin, "-Tpng", "-o", out_png, str(tmp_gv)], capture_output=True, text=True, shell=False, check=False)
                rendered = proc.returncode == 0 and Path(out_png).is_file()
            except (OSError, subprocess.SubprocessError):
                rendered = False
            finally:
                tmp_gv.unlink(missing_ok=True)
        if not rendered:
            rendered = render_transition_diagram_qt(gv, out_png)

        if rendered:
            out += f"<b>{out_png}</b> created<br>"
        else:
            out += f"Problem with <b>{file_name}</b><br>"

    if out:
        QMessageBox.information(None, cfg.programName, out)
