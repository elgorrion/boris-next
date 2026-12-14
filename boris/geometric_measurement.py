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

import ast
import importlib.util
import io
import logging
import pathlib as pl

from PySide6.QtCore import QEvent, QPoint, QRectF, Qt, Signal
from PySide6.QtGui import QAction, QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpacerItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from . import config as cfg
from . import dialog, menu_options
from . import utilities as util
from .video_render_widget import paint_geometric_vectors, widget_to_video_px

logger = logging.getLogger(__name__)


class wgMeasurement(QDialog):
    """Widget for geometric measurements."""

    closeSignal = Signal()
    send_event_signal = Signal(QEvent)
    reload_image_signal = Signal()
    save_picture_signal = Signal(str)

    def __init__(self):
        super().__init__()
        self.mark_color: str = cfg.ACTIVE_MEASUREMENTS_COLOR
        self.flag_saved: bool = True
        self.draw_mem: dict = {}
        self.mem_points: list = []
        self.mem_video: list = []
        self.mem_player: int | None = None

        self.setWindowTitle("Geometric measurements")
        vbox = QVBoxLayout(self)

        self.rb_point = QRadioButton("Point (left click)", clicked=self.rb_clicked)
        self.rb_polyline = QRadioButton("Polyline (left click for vertices, right click to finish)", clicked=self.rb_clicked)
        self.rb_polygon = QRadioButton(
            "Polygon (left click for Polygon vertices, right click to close the polygon)", clicked=self.rb_clicked
        )
        self.rb_angle = QRadioButton("Angle (vertex: left click, segments: right click)", clicked=self.rb_clicked)
        self.rb_oriented_angle = QRadioButton("Oriented angle (vertex: left click, segments: right click)", clicked=self.rb_clicked)
        for rb in (self.rb_point, self.rb_polyline, self.rb_polygon, self.rb_angle, self.rb_oriented_angle):
            vbox.addWidget(rb)

        hbox = QHBoxLayout()
        self.cbPersistentMeasurements = QCheckBox("Measurements are persistent")
        self.cbPersistentMeasurements.setChecked(True)
        hbox.addWidget(self.cbPersistentMeasurements)
        self.bt_color_chooser = QPushButton("Choose color of marks", clicked=self.choose_marks_color)
        self.bt_color_chooser.setStyleSheet(f"QWidget {{background-color:{self.mark_color}}}")
        hbox.addWidget(self.bt_color_chooser)
        hbox.addItem(QSpacerItem(40, 20, QSizePolicy.Expanding, QSizePolicy.Minimum))
        vbox.addLayout(hbox)

        vbox.addWidget(QLabel("<b>Scale</b>"))
        hbox1 = QHBoxLayout()
        self.lbRef, self.lbPx = QLabel("Reference"), QLabel("Pixels")
        hbox1.addWidget(self.lbRef)
        hbox1.addWidget(self.lbPx)
        vbox.addLayout(hbox1)

        hbox2 = QHBoxLayout()
        self.leRef, self.lePx = QLineEdit("1"), QLineEdit("1")
        hbox2.addWidget(self.leRef)
        hbox2.addWidget(self.lePx)
        vbox.addLayout(hbox2)

        self.pte = QTableWidget()
        self.pte.verticalHeader().hide()
        self.measurements_header = [
            "Player", "media file name", "Time", "Frame index",
            "Type of measurement", "x", "y", "Distance", "Area", "Angle", "Coordinates",
        ]
        self.pte.setColumnCount(len(self.measurements_header))
        self.pte.setHorizontalHeaderLabels(self.measurements_header)
        self.pte.setSelectionBehavior(QTableWidget.SelectRows)
        self.pte.setSelectionMode(QTableWidget.MultiSelection)
        self.pte.setContextMenuPolicy(Qt.ActionsContextMenu)
        self.action = QAction("Delete measurement")
        self.action.triggered.connect(self.delete_measurement)
        self.pte.addAction(self.action)
        vbox.addWidget(self.pte)

        self.status_lb = QLabel()
        vbox.addWidget(self.status_lb)

        hbox3 = QHBoxLayout()
        hbox3.addItem(QSpacerItem(40, 20, QSizePolicy.Expanding, QSizePolicy.Minimum))
        self.pb_clear = QPushButton("Clear measurements", clicked=self.pbClear_clicked)
        self.pb_save_picture = QPushButton("Save current picture", clicked=self.pb_save_picture_clicked)
        self.pb_save_all_pictures = QPushButton("Save all pictures", clicked=self.pb_save_all_pictures_clicked)
        self.pb_save = QPushButton("Save results", clicked=self.pb_save_clicked)
        self.pb_close = QPushButton(cfg.CLOSE, clicked=self.pbClose_clicked)
        for pb in (self.pb_clear, self.pb_save_picture, self.pb_save_all_pictures, self.pb_save, self.pb_close):
            hbox3.addWidget(pb)
        vbox.addLayout(hbox3)

        self.installEventFilter(self)

    def rb_clicked(self):
        self.mem_points = []
        self.mem_video = []
        self.mem_player = None
        self.reload_image_signal.emit()

    def eventFilter(self, receiver, event):
        if event.type() == QEvent.KeyPress:
            self.send_event_signal.emit(event)
            return True
        return False

    def pb_save_picture_clicked(self):
        self.save_picture_signal.emit("current")

    def pb_save_all_pictures_clicked(self):
        self.save_picture_signal.emit("all")

    def delete_measurement(self):
        if not self.pte.selectedItems():
            return
        rows_to_delete = sorted({item.row() for item in self.pte.selectedItems()}, reverse=True)
        matched: set[tuple] = set()
        for row in rows_to_delete:
            player = int(self.pte.item(row, 0).text())
            frame_txt = self.pte.item(row, 3).text()
            frame_idx = int(frame_txt) if frame_txt.isdigit() else frame_txt
            obj_type = self.pte.item(row, 4).text()
            coord = ast.literal_eval(self.pte.item(row, 10).text())
            if frame_idx in self.draw_mem:
                for idx, element in enumerate(self.draw_mem[frame_idx]):
                    if (
                        (frame_idx, idx) not in matched
                        and element["player"] == player - 1
                        and element["object_type"] == obj_type
                        and element["coordinates"] == coord
                    ):
                        matched.add((frame_idx, idx))
                        break
            self.pte.removeRow(row)
            self.pte.flag_saved = False
        for frame_idx, idx in sorted(matched, key=lambda item: item[1], reverse=True):
            self.draw_mem[frame_idx].pop(idx)
        self.reload_image_signal.emit()

    def choose_marks_color(self):
        cd = QColorDialog()
        cd.setWindowFlags(Qt.WindowStaysOnTopHint)
        cd.setOptions(QColorDialog.ShowAlphaChannel | QColorDialog.DontUseNativeDialog)
        cd.setCurrentColor(QColor(self.mark_color))
        if cd.exec_():
            new_color = cd.currentColor()
            self.bt_color_chooser.setStyleSheet(f"QWidget {{background-color:{new_color.name()}}}")
            self.mark_color = new_color.name()

    def closeEvent(self, event):
        logger.debug("close event")
        if not self.flag_saved:
            response = dialog.MessageDialog(
                cfg.programName,
                "The current measurements are not saved. Do you want to save the measurement results before closing?",
                (cfg.YES, cfg.NO, cfg.CANCEL),
            )
            if response == cfg.YES and self.pb_save_clicked():
                event.ignore()
                return
            if response == cfg.CANCEL:
                event.ignore()
                return
        self.flag_saved = True
        self.draw_mem = {}
        self.closeSignal.emit()

    def pbClear_clicked(self):
        if not self.flag_saved:
            response = dialog.MessageDialog(cfg.programName, "Confirm clearing", (cfg.YES, cfg.CANCEL))
            if response == cfg.CANCEL:
                return
        self.draw_mem = {}
        self.mem_points = []
        self.mem_video = []
        self.mem_player = None
        self.pte.clear()
        self.pte.setColumnCount(len(self.measurements_header))
        self.pte.setRowCount(0)
        self.pte.setHorizontalHeaderLabels(self.measurements_header)
        self.flag_saved = True
        self.reload_image_signal.emit()

    def pbClose_clicked(self):
        logger.debug("close function")
        self.close()

    def pb_save_clicked(self) -> bool:
        file_formats = [cfg.TSV, cfg.CSV, cfg.ODS, cfg.XLSX, cfg.HTML, cfg.PANDAS_DF]
        if importlib.util.find_spec("pyreadr") is not None:
            file_formats.append(cfg.RDS)
        media_files = {self.pte.item(row, 1).text() for row in range(self.pte.rowCount())}
        default_file_name = str(pl.Path(next(iter(media_files))).with_suffix("")) if len(media_files) == 1 else ""

        file_name, filter_ = QFileDialog().getSaveFileName(self, "Save geometric measurements", default_file_name, ";;".join(file_formats))
        if not file_name:
            return True
        if pl.Path(file_name).suffix != f".{cfg.FILE_NAME_SUFFIX[filter_]}":
            file_name = f"{pl.Path(file_name)}.{cfg.FILE_NAME_SUFFIX[filter_]}"
            if (
                pl.Path(file_name).is_file()
                and dialog.MessageDialog(cfg.programName, f"The file {file_name} already exists.", (cfg.CANCEL, cfg.OVERWRITE))
                == cfg.CANCEL
            ):
                return True

        try:
            if filter_ in (cfg.PANDAS_DF, cfg.RDS):
                try:
                    pd = util.require_optional_package("pandas", parent=self, feature="Pandas/RDS export")
                    pyreadr = util.require_optional_package("pyreadr", parent=self, feature="RDS export") if filter_ == cfg.RDS else None
                except ImportError:
                    return True
                rows = ["\t".join(self.measurements_header)]
                for row in range(self.pte.rowCount()):
                    rows.append("\t".join(self.pte.item(row, col).text() for col in range(self.pte.columnCount())))
                df = pd.read_csv(io.StringIO("\n".join(rows)), sep="\t")
                if filter_ == cfg.PANDAS_DF:
                    df.to_pickle(file_name)
                elif pyreadr is not None:
                    pyreadr.write_rds(file_name, df)
            else:
                import tablib

                ds = tablib.Dataset(headers=self.measurements_header)
                ds.title = "Geometric measurements"
                for row in range(self.pte.rowCount()):
                    ds.append([self.pte.item(row, col).text() for col in range(self.pte.columnCount())])
                out = ds.export(cfg.FILE_NAME_SUFFIX[filter_])
                with open(file_name, "wb") as f:
                    f.write(out.encode("utf-8") if isinstance(out, str) else out)
                self.flag_saved = True
        except (OSError, ValueError, ImportError, RuntimeError):
            QMessageBox.warning(self, cfg.programName, "An error occured during saving the measurement results")
            return True
        return False


def _is_opengl_video_dock(self, dw) -> bool:
    """Return True when dw renders MEDIA video through VideoRenderWidget (regardless of enabled state)."""
    return getattr(self, "playerType", None) == cfg.MEDIA and hasattr(getattr(dw, "videoframe", None), "set_geometric_overlay")


def _is_dock_enabled(self, idx: int, dw) -> bool:
    """Return True when media dock idx is currently enabled (in offset range)."""
    sync = getattr(self, "_multicam_sync", None)
    if sync is not None and sync.is_disabled(idx):
        return False
    if hasattr(dw, "_media_enabled"):
        return bool(dw._media_enabled)
    return dw.stack.currentIndex() == cfg.VIDEO_VIEWER if _is_opengl_video_dock(self, dw) else True


def _geom_frame_state(self) -> tuple:
    return tuple(
        (_is_dock_enabled(self, idx, dw), getattr(dw.player, "playlist_pos", None), getattr(dw.player, "estimated_frame_number", None))
        for idx, dw in enumerate(self.dw_player)
    )


def refresh_overlays_if_changed(self, *, force: bool = False) -> bool:
    """Refresh OpenGL vector overlays and changed enabled legacy wid frames; return True if refreshed."""
    if not getattr(self, "geometric_measurements_mode", False) or not getattr(self, "dw_player", None):
        return False
    geom_frames = _geom_frame_state(self)
    prev_frames = getattr(self, "_last_geom_frame", None)
    if not force and geom_frames == prev_frames:
        return False
    self._last_geom_frame = geom_frames
    if getattr(self, "measurement_w", None) is not None:
        for idx, dw in enumerate(self.dw_player):
            enabled, pl_pos, frame_no = geom_frames[idx]
            prev_entry = prev_frames[idx] if isinstance(prev_frames, tuple) and idx < len(prev_frames) else None
            if enabled and hasattr(dw, "frame_viewer") and not _is_opengl_video_dock(self, dw) and (force or prev_entry != (enabled, pl_pos, frame_no)):
                self.extract_frame(dw)
    redraw_measurements(self)
    return True


def _uses_opengl_overlay(self, dw) -> bool:
    """Return True when dw renders live MEDIA video through VideoRenderWidget and is enabled."""
    return _is_opengl_video_dock(self, dw) and dw.stack.currentIndex() == cfg.VIDEO_VIEWER


def _current_frame(self, dw):
    obs_type = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]
    if obs_type == cfg.MEDIA:
        frame = dw.player.estimated_frame_number
        return frame if frame is not None else cfg.NA
    return self.image_idx


def _active_measurement_type(mw) -> str:
    if mw.rb_point.isChecked():
        return cfg.POINT_OBJECT
    if mw.rb_polyline.isChecked():
        return cfg.POLYLINE_OBJECT
    if mw.rb_polygon.isChecked():
        return cfg.POLYGON_OBJECT
    if mw.rb_angle.isChecked():
        return cfg.ANGLE_OBJECT
    if mw.rb_oriented_angle.isChecked():
        return cfg.ORIENTED_ANGLE_OBJECT
    return ""


def _media_file_name(self, n_player: int, current_frame) -> str:
    obs = self.pj[cfg.OBSERVATIONS][self.observationId]
    if obs[cfg.TYPE] == cfg.MEDIA:
        dw = self.dw_player[n_player]
        fn = dw.player.playlist[dw.player.playlist_pos]["filename"]
        if any(fn in files for files in obs[cfg.FILE].values()):
            return fn
        return str(pl.Path(fn).relative_to(pl.Path(self.projectFileName).parent))
    img_path = self.images_list[current_frame]
    if str(pl.Path(img_path).parent) not in obs.get(cfg.DIRECTORIES_LIST, []):
        return str(pl.Path(img_path).relative_to(pl.Path(self.projectFileName).parent))
    return img_path


def _scale_metric(mw, value: float, power: int = 1) -> float:
    try:
        return value / (float(mw.lePx.text()) ** power) * (float(mw.leRef.text()) ** power)
    except (ValueError, ZeroDivisionError):
        QMessageBox.critical(
            None,
            cfg.programName,
            "Check reference and pixel values! Values must be numeric.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Default,
            QMessageBox.StandardButton.NoButton,
        )
        return value


def _record_measurement(
    self,
    n_player: int,
    media_file_name: str,
    current_frame,
    object_type: str,
    coordinates: list,
    *,
    x=cfg.NA,
    y=cfg.NA,
    distance=cfg.NA,
    area=cfg.NA,
    angle=cfg.NA,
) -> None:
    mw = self.measurement_w
    pl_pos = getattr(self.dw_player[n_player].player, "playlist_pos", None) if getattr(self, "playerType", None) == cfg.MEDIA else None
    mw.draw_mem.setdefault(current_frame, []).append(
        {"player": n_player, "playlist_pos": pl_pos, "object_type": object_type, "color": mw.mark_color, "coordinates": coordinates}
    )
    append_results(
        self,
        (
            n_player + 1,
            media_file_name,
            f"{self.getLaps():.03f}",
            current_frame,
            object_type,
            x,
            y,
            distance,
            area,
            angle,
            str(coordinates),
        ),
    )
    mw.flag_saved = False


def show_widget(self) -> None:
    """Activate the geometric measurement widget."""
    gl_dws: list = []

    def close_measurement_widget():
        logger.debug("close_measurement_widget")
        for dw in gl_dws:
            try:
                dw.videoframe.geometric_click_signal.disconnect(self.frame_image_clicked)
            except (RuntimeError, TypeError):
                pass
            dw.videoframe.set_geometric_mode(False)

        obs_type = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE] if self.observationId else None
        if obs_type == cfg.MEDIA:
            for n_player, dw in enumerate(self.dw_player):
                if _is_dock_enabled(self, n_player, dw):
                    dw.frame_viewer.clear()
                    dw.stack.setCurrentIndex(cfg.VIDEO_VIEWER)
                    dw.setWindowTitle(f"Player #{n_player + 1}")
            self.actionPlay.setEnabled(True)
        elif obs_type == cfg.IMAGES:
            for dw in self.dw_player:
                self.extract_frame(dw)

        self.geometric_measurements_mode = False
        self._last_geom_frame = None
        self.measurement_w.draw_mem = {}
        self.measurement_w.close()
        menu_options.update_menu(self)

    self.pause_video()
    self.geometric_measurements_mode = True
    self._last_geom_frame = None
    menu_options.update_menu(self)
    self.actionPlay.setEnabled(False)

    self.measurement_w = wgMeasurement()
    self.measurement_w.closeSignal.connect(close_measurement_widget)
    self.measurement_w.send_event_signal.connect(self.signal_from_widget)
    self.measurement_w.reload_image_signal.connect(self.reload_frame)
    self.measurement_w.save_picture_signal.connect(self.save_picture_with_measurements)
    self.measurement_w.show()

    for idx, dw in enumerate(self.dw_player):
        if _is_opengl_video_dock(self, dw):
            dw.videoframe.set_geometric_mode(True)
            dw.videoframe.geometric_click_signal.connect(self.frame_image_clicked)
            gl_dws.append(dw)
            if _is_dock_enabled(self, idx, dw):
                dw.setWindowTitle("Geometric measurements")
                dw.stack.setCurrentIndex(cfg.VIDEO_VIEWER)
        elif getattr(self, "playerType", None) == cfg.MEDIA and not _is_dock_enabled(self, idx, dw):
            continue
        else:
            dw.setWindowTitle("Geometric measurements")
            dw.stack.setCurrentIndex(cfg.PICTURE_VIEWER)
            self.extract_frame(dw)

    self._last_geom_frame = _geom_frame_state(self)


def _paint_on_pixmap(self, n_player: int, paint_fn) -> None:
    viewer = self.dw_player[n_player].frame_viewer
    pixmap_copy = viewer.pixmap().copy()
    painter = QPainter(pixmap_copy)
    try:
        paint_fn(painter)
    finally:
        painter.end()
    viewer.setPixmap(pixmap_copy)
    viewer.update()


def draw_point(self, x: int, y: int, color: str, n_player: int = 0) -> None:
    """Draw point on frame-by-frame image."""
    RADIUS = 6

    def _paint(painter: QPainter) -> None:
        painter.setPen(QPen(QColor(color), 1))
        painter.drawEllipse(QPoint(x, y), RADIUS, RADIUS)
        painter.drawLine(x - RADIUS, y, x + RADIUS, y)
        painter.drawLine(x, y - RADIUS, x, y + RADIUS)

    _paint_on_pixmap(self, n_player, _paint)


def draw_line(self, x1: int, y1: int, x2: int, y2: int, color: str, n_player: int = 0) -> None:
    """Draw line on frame-by-frame image."""

    def _paint(painter: QPainter) -> None:
        painter.setPen(QColor(color))
        painter.drawLine(x1, y1, x2, y2)

    _paint_on_pixmap(self, n_player, _paint)


def append_results(self, results: list) -> None:
    """Append results to measurements table."""
    row = self.measurement_w.pte.rowCount()
    self.measurement_w.pte.setRowCount(row + 1)
    for idx, val in enumerate(results):
        item = QTableWidgetItem(str(val))
        item.setFlags(Qt.ItemIsSelectable | Qt.ItemIsEnabled)
        self.measurement_w.pte.setItem(row, idx, item)


def image_clicked(self, n_player: int, event) -> None:
    """Handle geometric measurement clicks on video or image viewer."""
    logger.debug("function image_clicked")
    if not self.geometric_measurements_mode:
        return

    mw = getattr(self, "measurement_w", None)
    if mw is None or not mw.isVisible():
        return

    if mw.mem_video and mw.mem_player is not None and mw.mem_player != n_player:
        mw.mem_points, mw.mem_video, mw.mem_player = [], [], None
        redraw_measurements(self)

    if self.mem_player != -1 and n_player != self.mem_player:
        self.mem_player = n_player
        return
    self.mem_player = n_player

    dw = self.dw_player[n_player]
    current_frame = _current_frame(self, dw)
    use_gl = _uses_opengl_overlay(self, dw)
    pos = event.position() if hasattr(event, "position") else event.pos()
    x, y = float(pos.x()), float(pos.y())

    if use_gl:
        viewport, video_w, video_h = dw.videoframe.video_viewport()
        video_pt = widget_to_video_px(x, y, viewport, video_w, video_h)
        if video_pt is None:
            mw.status_lb.setText("<b>The click is outside the video area</b>")
            return
        x_video, y_video = round(video_pt[0]), round(video_pt[1])
        pixmap_x, pixmap_y = x_video, y_video
    else:
        pixmap = dw.frame_viewer.pixmap()
        if pixmap is None or pixmap.isNull():
            return
        pixmap_x = int(x - (dw.frame_viewer.width() - pixmap.width()) / 2)
        pixmap_y = int(y - (dw.frame_viewer.height() - pixmap.height()) / 2)
        if not (0 <= pixmap_x <= pixmap.width() and 0 <= pixmap_y <= pixmap.height()):
            mw.status_lb.setText("<b>The click is outside the video area</b>")
            return
        obs_type = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]
        if obs_type == cfg.MEDIA:
            orig_w, orig_h = dw.player.width, dw.player.height
        else:
            orig_size = QPixmap(self.images_list[self.image_idx]).size()
            orig_w, orig_h = orig_size.width(), orig_size.height()
        x_video = round((pixmap_x / pixmap.width()) * orig_w)
        y_video = round((pixmap_y / pixmap.height()) * orig_h)

    mw.status_lb.clear()
    media_file_name = _media_file_name(self, n_player, current_frame)
    btn = event.button()

    if mw.rb_point.isChecked():
        if btn == Qt.LeftButton:
            if not use_gl:
                draw_point(self, pixmap_x, pixmap_y, mw.mark_color, n_player)
            _record_measurement(self, n_player, media_file_name, current_frame, cfg.POINT_OBJECT, [(x_video, y_video)], x=x_video, y=y_video)
    elif mw.rb_angle.isChecked() or mw.rb_oriented_angle.isChecked():
        if btn == Qt.LeftButton:
            if not use_gl:
                draw_point(self, pixmap_x, pixmap_y, mw.mark_color, n_player)
            mw.mem_points = [(pixmap_x, pixmap_y)]
            mw.mem_video = [(x_video, y_video)]
            mw.mem_player = n_player
        elif btn == Qt.RightButton and mw.mem_video:
            if not use_gl:
                draw_point(self, pixmap_x, pixmap_y, mw.mark_color, n_player)
                draw_line(self, mw.mem_points[0][0], mw.mem_points[0][1], pixmap_x, pixmap_y, mw.mark_color, n_player)
            mw.mem_points.append((pixmap_x, pixmap_y))
            mw.mem_video.append((x_video, y_video))
            if len(mw.mem_video) == 3:
                if mw.rb_angle.isChecked():
                    angle_val, obj_type = util.angle(*mw.mem_video), cfg.ANGLE_OBJECT
                else:
                    angle_val, obj_type = util.oriented_angle(*mw.mem_video), cfg.ORIENTED_ANGLE_OBJECT
                _record_measurement(self, n_player, media_file_name, current_frame, obj_type, list(mw.mem_video), angle=round(angle_val, 1))
                mw.mem_points, mw.mem_video, mw.mem_player = [], [], None
    elif mw.rb_polygon.isChecked() or mw.rb_polyline.isChecked():
        if btn == Qt.LeftButton:
            if not use_gl:
                draw_point(self, pixmap_x, pixmap_y, mw.mark_color, n_player)
                if mw.mem_points:
                    draw_line(self, mw.mem_points[-1][0], mw.mem_points[-1][1], pixmap_x, pixmap_y, mw.mark_color, n_player)
            mw.mem_points.append((pixmap_x, pixmap_y))
            mw.mem_video.append((x_video, y_video))
            mw.mem_player = n_player
        elif btn == Qt.RightButton and (len(mw.mem_video) >= 2 if mw.rb_polygon.isChecked() else bool(mw.mem_video)):
            length = _scale_metric(mw, util.polyline_length(mw.mem_video), power=1)
            if mw.rb_polygon.isChecked():
                if not use_gl:
                    draw_line(self, mw.mem_points[-1][0], mw.mem_points[-1][1], mw.mem_points[0][0], mw.mem_points[0][1], mw.mark_color, n_player)
                area = _scale_metric(mw, util.polygon_area(mw.mem_video), power=2)
                _record_measurement(
                    self, n_player, media_file_name, current_frame, cfg.POLYGON_OBJECT, list(mw.mem_video),
                    distance=round(length, 1), area=round(area, 1),
                )
            else:
                _record_measurement(
                    self, n_player, media_file_name, current_frame, cfg.POLYLINE_OBJECT, list(mw.mem_video),
                    distance=round(length, 1),
                )
            mw.mem_points, mw.mem_video, mw.mem_player = [], [], None
    else:
        mw.status_lb.setText("<b>Choose a measurement type!</b>")
        return

    if use_gl:
        redraw_measurements(self)


def redraw_measurements(self) -> None:
    """Redraw measurements on live OpenGL vector overlays or frame_viewer pixmaps."""
    logger.debug("Redraw measurement marks")
    mw = getattr(self, "measurement_w", None)
    if mw is None or not mw.isVisible():
        return

    persistent = mw.cbPersistentMeasurements.isChecked()
    has_gl = any(_uses_opengl_overlay(self, dw) for dw in self.dw_player)
    if not persistent and not has_gl:
        mw.draw_mem = {}
        return

    obs_type = self.pj[cfg.OBSERVATIONS][self.observationId][cfg.TYPE]
    preview_type = _active_measurement_type(mw)

    for idx, dw in enumerate(self.dw_player):
        current_frame = _current_frame(self, dw)
        cur_pl_pos = getattr(dw.player, "playlist_pos", None) if obs_type == cfg.MEDIA else None
        elements = [
            {**element, "frame": frame}
            for frame, frame_elements in mw.draw_mem.items()
            if persistent or frame == current_frame
            for element in frame_elements
            if element["player"] == idx and (persistent or element.get("playlist_pos") in (None, cur_pl_pos))
        ]
        if _uses_opengl_overlay(self, dw):
            owner = mw.mem_player if mw.mem_player is not None else getattr(self, "mem_player", -1)
            preview = list(mw.mem_video) if owner == idx else []
            dw.videoframe.set_geometric_overlay(
                elements,
                preview_points=preview,
                active_color=mw.mark_color,
                passive_color=cfg.PASSIVE_MEASUREMENTS_COLOR,
                active_frame=current_frame,
                preview_type=preview_type,
            )
            continue
        if not persistent or not elements:
            continue
        pixmap = dw.frame_viewer.pixmap()
        if pixmap is None or pixmap.isNull():
            continue
        if obs_type == cfg.IMAGES:
            orig_w, orig_h = self.current_image_size
        else:
            orig_w, orig_h = dw.player.width, dw.player.height
        viewport = QRectF(0.0, 0.0, float(pixmap.width()), float(pixmap.height()))
        _paint_on_pixmap(
            self,
            idx,
            lambda painter, _vp=viewport, _w=orig_w, _h=orig_h, _el=elements, _cf=current_frame: paint_geometric_vectors(
                painter, _vp, _w, _h, _el,
                active_color=mw.mark_color,
                passive_color=cfg.PASSIVE_MEASUREMENTS_COLOR,
                active_frame=_cf,
            ),
        )


if __name__ == "__main__":
    import sys

    app = QApplication(sys.argv)
    w = wgMeasurement()
    w.show()
    sys.exit(app.exec_())
