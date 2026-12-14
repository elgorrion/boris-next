"""Headless tests for live OpenGL vector geometric annotations in VideoRenderWidget."""

from decimal import Decimal as dec
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QStackedWidget, QWidget

from boris import config as cfg
from boris import core, geometric_measurement, menu_options
from boris import utilities as util
from boris.player_dock_widget import Clickable_label, Clickable_video_frame
from boris.video_render_widget import (
    VideoRenderWidget,
    compute_video_viewport,
    paint_geometric_vectors,
    video_to_widget_px,
    widget_to_video_px,
)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _make_mouse_event(pos: QPointF, button: Qt.MouseButton = Qt.MouseButton.LeftButton, etype=QEvent.Type.MouseButtonPress):
    return QMouseEvent(etype, pos, pos, button, button, Qt.KeyboardModifier.NoModifier)


def _make_gl_dock(qapp, player_id: int, *, video_w: int = 1920, video_h: int = 1080, filename: str = "cam1.mp4", dpr: float = 1.0):
    container = QWidget()
    stack = QStackedWidget(container)
    vf = VideoRenderWidget(container, id_=player_id)
    vf.resize(800, 600)
    vf.devicePixelRatioF = lambda: dpr

    player = SimpleNamespace(
        width=video_w,
        height=video_h,
        osd_dimensions=None,
        video_zoom=0.0,
        video_pan_x=0.0,
        video_pan_y=0.0,
        estimated_frame_number=10,
        playlist=[{"filename": filename}],
        playlist_pos=0,
        screenshot_raw=Mock(side_effect=AssertionError("screenshot_raw must not be called in OpenGL vector mode")),
        keypress=Mock(),
        command=Mock(),
        frame_step=Mock(),
        frame_back_step=Mock(),
    )
    vf.player = player

    frame_viewer = Clickable_label(player_id, container)
    frame_viewer.resize(800, 600)
    stack.addWidget(vf)
    stack.addWidget(frame_viewer)
    stack.setCurrentIndex(cfg.VIDEO_VIEWER)

    dock = SimpleNamespace(
        id_=player_id,
        videoframe=vf,
        frame_viewer=frame_viewer,
        stack=stack,
        player=player,
        setWindowTitle=Mock(),
        _container=container,
    )
    return dock


def _make_harness(monkeypatch, *, obs_type: str, docks: list, files_map: dict, images_list=None):
    monkeypatch.setattr(menu_options, "update_menu", lambda _self: None)
    harness = SimpleNamespace(
        observationId="obs1",
        playerType=obs_type,
        pj={
            cfg.OBSERVATIONS: {
                "obs1": {
                    cfg.TYPE: obs_type,
                    cfg.FILE: files_map,
                    cfg.DIRECTORIES_LIST: [],
                    cfg.MEDIA_INFO: {},
                }
            }
        },
        projectFileName="/tmp/proj.boris",
        dw_player=docks,
        geometric_measurements_mode=False,
        mem_player=-1,
        image_idx=0,
        images_list=images_list or [],
        current_image_size=(0, 0),
        actionPlay=SimpleNamespace(setEnabled=Mock(), setIcon=Mock()),
        pause_video=Mock(),
        signal_from_widget=Mock(),
        save_picture_with_measurements=Mock(),
        extract_frame=Mock(),
        getLaps=lambda: dec("1.250"),
        mpv_timer_out=Mock(),
        plot_timer_out=Mock(),
        plot_data={},
        timer_plot_data_out=Mock(),
    )
    harness.frame_image_clicked = lambda n_player, ev: geometric_measurement.image_clicked(harness, n_player, ev)
    harness.reload_frame = lambda: core.MainWindow.reload_frame(harness)
    return harness


# ---------------------------------------------------------------------------
# 1. Viewport & coordinate mapping across DPI, resize, letterbox, zoom, pan
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dpr", [1.0, 1.5, 2.0])
@pytest.mark.parametrize(
    ("widget_w", "widget_h", "video_w", "video_h"),
    [
        (800, 600, 1920, 1080),  # landscape letterbox (top/bottom bars)
        (1200, 450, 1920, 1080),  # landscape pillarbox (left/right bars)
        (800, 600, 1080, 1920),  # portrait video in landscape widget
        (600, 900, 1920, 1080),  # landscape video in portrait widget
    ],
)
@pytest.mark.parametrize("zoom", [0.0, 0.5, 1.0])
@pytest.mark.parametrize(("pan_x", "pan_y"), [(0.0, 0.0), (0.25, -0.25), (-0.25, 0.25)])
def test_viewport_and_coordinate_roundtrip_fallback_and_osd(dpr, widget_w, widget_h, video_w, video_h, zoom, pan_x, pan_y):
    """Both fallback math and osd-dimensions round-trip within < 0.5 px across DPI, aspect, zoom, and pan."""
    vp_fallback = compute_video_viewport(
        widget_w, widget_h, dpr, video_w, video_h, None, video_zoom=zoom, video_pan_x=pan_x, video_pan_y=pan_y
    )
    assert vp_fallback.width() > 0 and vp_fallback.height() > 0

    # Construct matching physical FBO osd_dimensions (including negative margins when zoomed/panned)
    fbo_w = widget_w * dpr
    fbo_h = widget_h * dpr
    ml = vp_fallback.x() * dpr
    mt = vp_fallback.y() * dpr
    mr = fbo_w - (vp_fallback.x() + vp_fallback.width()) * dpr
    mb = fbo_h - (vp_fallback.y() + vp_fallback.height()) * dpr
    osd_dims = {"w": fbo_w, "h": fbo_h, "ml": ml, "mr": mr, "mt": mt, "mb": mb}

    vp_osd = compute_video_viewport(widget_w, widget_h, dpr, video_w, video_h, osd_dims)
    assert vp_osd.x() == pytest.approx(vp_fallback.x(), abs=1e-6)
    assert vp_osd.y() == pytest.approx(vp_fallback.y(), abs=1e-6)
    assert vp_osd.width() == pytest.approx(vp_fallback.width(), abs=1e-6)
    assert vp_osd.height() == pytest.approx(vp_fallback.height(), abs=1e-6)

    # Test representative native video pixels round-tripping through logical widget space
    for vx, vy in [(0.0, 0.0), (video_w * 0.25, video_h * 0.35), (video_w * 0.5, video_h * 0.5), (video_w - 1.0, video_h - 1.0)]:
        for vp in (vp_fallback, vp_osd):
            wpt = video_to_widget_px(vx, vy, vp, video_w, video_h)
            mapped = widget_to_video_px(wpt.x(), wpt.y(), vp, video_w, video_h)
            assert mapped is not None
            assert abs(mapped[0] - vx) < 0.5
            assert abs(mapped[1] - vy) < 0.5


def test_clicks_outside_video_letterbox_or_pillarbox_return_none():
    """Clicks in black letterbox/pillarbox margins map to None."""
    # 16:9 video in 800x600 widget -> rendered height 450, vertical margins [0..75) and (525..600]
    vp = compute_video_viewport(800, 600, 1.5, 1920, 1080)
    assert widget_to_video_px(400, 10, vp, 1920, 1080) is None
    assert widget_to_video_px(400, 590, vp, 1920, 1080) is None
    assert widget_to_video_px(400, 300, vp, 1920, 1080) == pytest.approx((960.0, 540.0), abs=1e-6)

    # Pillarboxed: 4:3 video in 1200x600 widget -> rendered width 800, horizontal margins [0..200) and (1000..1200]
    vp_p = compute_video_viewport(1200, 600, 2.0, 1200, 900)
    assert widget_to_video_px(50, 300, vp_p, 1200, 900) is None
    assert widget_to_video_px(1150, 300, vp_p, 1200, 900) is None
    assert widget_to_video_px(600, 300, vp_p, 1200, 900) == pytest.approx((600.0, 450.0), abs=1e-6)


# ---------------------------------------------------------------------------
# 2. Live geometric measurements parity (< 1 px / < 0.01 deg) & mouse routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dpr", "w_size", "zoom", "pan_x", "pan_y", "use_osd"),
    [
        (1.0, (800, 600), 0.0, 0.0, 0.0, False),
        (1.5, (960, 540), 0.5, 0.15, -0.1, False),
        (2.0, (1000, 700), 1.0, -0.2, 0.15, True),
        (1.5, (640, 800), 0.0, 0.0, 0.0, True),
    ],
)
def test_opengl_geometric_measurements_parity_and_no_screenshot_swap(qapp, monkeypatch, dpr, w_size, zoom, pan_x, pan_y, use_osd):
    """Distance, polyline, polygon area, angle, and oriented angle match utilities formulas within 1 px / 0.01 deg."""
    dock = _make_gl_dock(qapp, 0, video_w=1920, video_h=1080, filename="cam1.mp4", dpr=dpr)
    dock.videoframe.resize(*w_size)
    dock.player.video_zoom = zoom
    dock.player.video_pan_x = pan_x
    dock.player.video_pan_y = pan_y

    if use_osd:
        vp_ref = compute_video_viewport(w_size[0], w_size[1], dpr, 1920, 1080, video_zoom=zoom, video_pan_x=pan_x, video_pan_y=pan_y)
        fbo_w, fbo_h = w_size[0] * dpr, w_size[1] * dpr
        dock.player.osd_dimensions = {
            "w": fbo_w,
            "h": fbo_h,
            "ml": vp_ref.x() * dpr,
            "mr": fbo_w - (vp_ref.x() + vp_ref.width()) * dpr,
            "mt": vp_ref.y() * dpr,
            "mb": fbo_h - (vp_ref.y() + vp_ref.height()) * dpr,
        }

    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[dock], files_map={"1": ["cam1.mp4"]})

    geometric_measurement.show_widget(harness)
    try:
        assert dock.stack.currentIndex() == cfg.VIDEO_VIEWER
        assert dock.videoframe._geometric_mode is True
        harness.extract_frame.assert_not_called()
        dock.player.screenshot_raw.assert_not_called()

        vp, vw, vh = dock.videoframe.video_viewport()

        def click_video(vx: float, vy: float, button=Qt.MouseButton.LeftButton):
            wpt = video_to_widget_px(vx, vy, vp, vw, vh)
            dock.videoframe.mousePressEvent(_make_mouse_event(wpt, button))

        # 1. Point
        harness.measurement_w.rb_point.setChecked(True)
        click_video(400, 300)
        assert harness.measurement_w.pte.rowCount() == 1
        assert int(harness.measurement_w.pte.item(0, 5).text()) == 400
        assert int(harness.measurement_w.pte.item(0, 6).text()) == 300
        assert harness.measurement_w.pte.item(0, 1).text() == "cam1.mp4"

        # 2. Polyline (distance)
        poly_pts = [(300, 400), (600, 400), (600, 800)]
        harness.measurement_w.rb_polyline.setChecked(True)
        for vx, vy in poly_pts:
            click_video(vx, vy, Qt.MouseButton.LeftButton)
        assert len(dock.videoframe._geometric_preview_points) == 3
        click_video(600, 800, Qt.MouseButton.RightButton)
        expected_len = util.polyline_length(poly_pts)
        recorded_len = float(harness.measurement_w.pte.item(1, 7).text())
        assert abs(recorded_len - round(expected_len, 1)) < 1.0
        assert dock.videoframe._geometric_preview_points == []

        # 3. Polygon (area + perimeter)
        rect_pts = [(500, 200), (900, 200), (900, 500), (500, 500)]
        harness.measurement_w.rb_polygon.setChecked(True)
        for vx, vy in rect_pts:
            click_video(vx, vy, Qt.MouseButton.LeftButton)
        click_video(500, 500, Qt.MouseButton.RightButton)
        expected_area = util.polygon_area(rect_pts)
        expected_perim = util.polyline_length(rect_pts)
        assert abs(float(harness.measurement_w.pte.item(2, 8).text()) - round(expected_area, 1)) < 1.0
        assert abs(float(harness.measurement_w.pte.item(2, 7).text()) - round(expected_perim, 1)) < 1.0

        # 4. Angle
        ang_pts = [(600, 500), (900, 500), (600, 200)]
        harness.measurement_w.rb_angle.setChecked(True)
        click_video(*ang_pts[0], Qt.MouseButton.LeftButton)
        click_video(*ang_pts[1], Qt.MouseButton.RightButton)
        click_video(*ang_pts[2], Qt.MouseButton.RightButton)
        recorded_ang_coords = eval(harness.measurement_w.pte.item(3, 10).text())
        assert abs(util.angle(*recorded_ang_coords) - util.angle(*ang_pts)) < 0.01
        assert float(harness.measurement_w.pte.item(3, 9).text()) == pytest.approx(round(util.angle(*ang_pts), 1), abs=0.01)

        # 5. Oriented angle
        oang_pts = [(600, 500), (900, 500), (750, 760)]
        harness.measurement_w.rb_oriented_angle.setChecked(True)
        click_video(*oang_pts[0], Qt.MouseButton.LeftButton)
        click_video(*oang_pts[1], Qt.MouseButton.RightButton)
        click_video(*oang_pts[2], Qt.MouseButton.RightButton)
        recorded_oang_coords = eval(harness.measurement_w.pte.item(4, 10).text())
        assert abs(util.oriented_angle(*recorded_oang_coords) - util.oriented_angle(*oang_pts)) < 0.01
        assert float(harness.measurement_w.pte.item(4, 9).text()) == pytest.approx(
            round(util.oriented_angle(*oang_pts), 1), abs=0.01
        )

        # No mouse clicks ever forwarded to mpv zoom/pan while in geometric mode
        dock.player.keypress.assert_not_called()
        dock.player.command.assert_not_called()

        # Double-click in geometric mode also must not forward to mpv
        wpt = video_to_widget_px(500, 500, vp, vw, vh)
        dock.videoframe.mouseDoubleClickEvent(_make_mouse_event(wpt, Qt.MouseButton.LeftButton, QEvent.Type.MouseButtonDblClick))
        dock.player.keypress.assert_not_called()

        # Overlay holds all 5 completed elements and tracks frame step without extract_frame
        assert len(dock.videoframe._geometric_elements) == 5
        assert dock.videoframe._geometric_active_frame == 10
        dock.player.estimated_frame_number = 11
        core.MainWindow._refresh_after_frame_step(harness)
        assert dock.videoframe._geometric_active_frame == 11
        harness.extract_frame.assert_not_called()
        dock.player.screenshot_raw.assert_not_called()

        # resize_dw updates the OpenGL widget without error
        update_spy = Mock(wraps=dock.videoframe.update)
        dock.videoframe.update = update_spy
        core.MainWindow.resize_dw(harness, 0)
        update_spy.assert_called_once()
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()

    # After closing: geometric mode off, signal disconnected, normal mpv forwarding restored
    assert dock.videoframe._geometric_mode is False
    assert dock.videoframe._geometric_elements == []
    assert dock.stack.currentIndex() == cfg.VIDEO_VIEWER
    dock.videoframe.mousePressEvent(_make_mouse_event(QPointF(100, 100), Qt.MouseButton.LeftButton))
    dock.player.keypress.assert_called_once_with("MBTN_LEFT")


def test_multicam_filename_indexing_uses_clicked_player_not_previous(qapp, monkeypatch):
    """Clicking player 0 vs player 1 records each player's own media filename (fixes n_player - 1 bug)."""
    d0 = _make_gl_dock(qapp, 0, filename="cam0.mp4")
    d1 = _make_gl_dock(qapp, 1, filename="cam1.mp4")
    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[d0, d1], files_map={"1": ["cam0.mp4"], "2": ["cam1.mp4"]})

    geometric_measurement.show_widget(harness)
    try:
        harness.measurement_w.rb_point.setChecked(True)
        vp0, vw0, vh0 = d0.videoframe.video_viewport()
        d0.videoframe.mousePressEvent(_make_mouse_event(video_to_widget_px(500, 500, vp0, vw0, vh0)))
        assert harness.measurement_w.pte.item(0, 0).text() == "1"
        assert harness.measurement_w.pte.item(0, 1).text() == "cam0.mp4"

        # First click on player 1 switches mem_player, second click records measurement
        vp1, vw1, vh1 = d1.videoframe.video_viewport()
        wpt1 = video_to_widget_px(700, 400, vp1, vw1, vh1)
        d1.videoframe.mousePressEvent(_make_mouse_event(wpt1))
        d1.videoframe.mousePressEvent(_make_mouse_event(wpt1))
        assert harness.measurement_w.pte.rowCount() == 2
        assert harness.measurement_w.pte.item(1, 0).text() == "2"
        assert harness.measurement_w.pte.item(1, 1).text() == "cam1.mp4"
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()


def test_paint_geometric_vectors_renders_expected_pixels_offscreen(qapp):
    """paint_geometric_vectors renders all shapes and preview vertices onto a QImage at transformed positions."""
    img = QImage(400, 300, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.black)

    # 16:9 video in 400x300 -> viewport (0, 37.5, 400, 225)
    vp = compute_video_viewport(400, 300, 1.0, 1920, 1080)
    elements = [
        {"frame": 5, "object_type": cfg.POINT_OBJECT, "color": "#00ff00", "coordinates": [(960, 540)]},
        {"frame": 5, "object_type": cfg.SEGMENT_OBJECT, "color": "#00ff00", "coordinates": [(192, 108), (384, 108)]},
        {"frame": 5, "object_type": cfg.POLYLINE_OBJECT, "color": "#00ff00", "coordinates": [(192, 324), (384, 324), (384, 540)]},
        {"frame": 5, "object_type": cfg.POLYGON_OBJECT, "color": "#00ff00", "coordinates": [(1200, 200), (1600, 200), (1600, 600)]},
        {"frame": 5, "object_type": cfg.ANGLE_OBJECT, "color": "#00ff00", "coordinates": [(1200, 800), (1500, 800), (1200, 980)]},
        {"frame": 3, "object_type": cfg.POINT_OBJECT, "color": "#00ff00", "coordinates": [(192, 900)]},  # passive frame -> red
    ]
    preview = [(700, 800), (900, 800)]

    painter = QPainter(img)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_geometric_vectors(
            painter,
            vp,
            1920,
            1080,
            elements,
            preview_points=preview,
            active_color="#00ff00",
            passive_color="#ff0000",
            active_frame=5,
            preview_type=cfg.POLYLINE_OBJECT,
        )
    finally:
        painter.end()

    # Active point at video center (960, 540) -> widget center (200, 150) should have green pixel
    center_px = QColor(img.pixel(200, 150))
    assert center_px.green() > 150 and center_px.red() < 50

    # Passive point from frame 3 at (192, 900) -> widget (40, 225) should be red, not green
    passive_pt = video_to_widget_px(192, 900, vp, 1920, 1080)
    passive_px = QColor(img.pixel(round(passive_pt.x()), round(passive_pt.y())))
    assert passive_px.red() > 150 and passive_px.green() < 50

    # Preview segment midpoint at (800, 800) should be painted green
    prev_mid = video_to_widget_px(800, 800, vp, 1920, 1080)
    prev_px = QColor(img.pixel(round(prev_mid.x()), round(prev_mid.y())))
    assert prev_px.green() > 150

    # Black letterbox bar top (200, 5) stays untouched black
    assert QColor(img.pixel(200, 5)) == QColor(0, 0, 0)


# ---------------------------------------------------------------------------
# 3. IMAGES observation & disabled secondary player preservation
# ---------------------------------------------------------------------------


def test_images_observation_preserves_frame_viewer_flow(qapp, monkeypatch, tmp_path):
    """IMAGES observations keep using frame_viewer (PICTURE_VIEWER), extract_frame, and pixmap measurements."""
    img_path = tmp_path / "sample.png"
    src = QImage(400, 200, QImage.Format.Format_ARGB32)
    src.fill(QColor(20, 20, 20))
    assert src.save(str(img_path))

    container = QWidget()
    stack = QStackedWidget(container)
    vf = Clickable_video_frame(0, container)
    fv = Clickable_label(0, container)
    fv.resize(400, 200)
    stack.addWidget(vf)
    stack.addWidget(fv)
    stack.setCurrentIndex(cfg.PICTURE_VIEWER)

    dock = SimpleNamespace(id_=0, videoframe=vf, frame_viewer=fv, stack=stack, player=None, setWindowTitle=Mock())
    harness = _make_harness(monkeypatch, obs_type=cfg.IMAGES, docks=[dock], files_map={}, images_list=[str(img_path)])
    harness.pj[cfg.OBSERVATIONS]["obs1"][cfg.DIRECTORIES_LIST] = [str(tmp_path)]

    def fake_extract(dw):
        pm = QPixmap(str(img_path))
        harness.current_image_size = (pm.width(), pm.height())
        dw.frame_viewer.setPixmap(pm)

    harness.extract_frame = Mock(side_effect=fake_extract)

    geometric_measurement.show_widget(harness)
    try:
        assert geometric_measurement._uses_opengl_overlay(harness, dock) is False
        assert dock.stack.currentIndex() == cfg.PICTURE_VIEWER
        harness.extract_frame.assert_called_once_with(dock)

        harness.measurement_w.rb_point.setChecked(True)
        geometric_measurement.image_clicked(harness, 0, _make_mouse_event(QPointF(100, 50)))
        assert harness.measurement_w.pte.rowCount() == 1
        assert int(harness.measurement_w.pte.item(0, 5).text()) == 100
        assert int(harness.measurement_w.pte.item(0, 6).text()) == 50

        # Redraw paints onto frame_viewer pixmap cleanly
        fake_extract(dock)
        geometric_measurement.redraw_measurements(harness)
        painted = dock.frame_viewer.pixmap().toImage()
        assert QColor(painted.pixel(100, 50)).green() > 150
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()

    # Closing IMAGES measurement widget re-extracts clean frame
    assert harness.extract_frame.call_count == 2


def test_disabled_secondary_video_player_is_unaffected(qapp, monkeypatch):
    """A disabled out-of-offset secondary VideoRenderWidget player stays on PICTURE_VIEWER and is never altered."""
    d0 = _make_gl_dock(qapp, 0, filename="cam0.mp4")
    d1 = _make_gl_dock(qapp, 1, filename="cam1.mp4")
    d1.stack.setCurrentIndex(cfg.PICTURE_VIEWER)  # disabled by media_player_enabled(1, False)

    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[d0, d1], files_map={"1": ["cam0.mp4"], "2": ["cam1.mp4"]})

    assert geometric_measurement._uses_opengl_overlay(harness, d0) is True
    assert geometric_measurement._uses_opengl_overlay(harness, d1) is False

    geometric_measurement.show_widget(harness)
    try:
        assert d0.stack.currentIndex() == cfg.VIDEO_VIEWER
        assert d0.videoframe._geometric_mode is True
        assert d1.stack.currentIndex() == cfg.PICTURE_VIEWER
        assert d1.videoframe._geometric_mode is True  # armed for dynamic enable on seek (F10)
        harness.extract_frame.assert_not_called()
        d1.player.screenshot_raw.assert_not_called()

        # Clicking player 0 and redrawing leaves disabled player 1 untouched
        harness.measurement_w.rb_point.setChecked(True)
        vp0, vw0, vh0 = d0.videoframe.video_viewport()
        d0.videoframe.mousePressEvent(_make_mouse_event(video_to_widget_px(400, 300, vp0, vw0, vh0)))
        geometric_measurement.redraw_measurements(harness)
        assert d1.stack.currentIndex() == cfg.PICTURE_VIEWER
        assert d1.frame_viewer.pixmap().isNull()
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()

    assert d0.stack.currentIndex() == cfg.VIDEO_VIEWER
    assert d1.stack.currentIndex() == cfg.PICTURE_VIEWER
    assert d1.videoframe._geometric_mode is False


def test_legacy_wid_player_preserves_picture_viewer_and_extract_frame(qapp, monkeypatch):
    """Non-OpenGL (wid/IPC) MEDIA players keep using PICTURE_VIEWER and extract_frame."""
    container = QWidget()
    stack = QStackedWidget(container)
    vf = Clickable_video_frame(0, container)
    fv = Clickable_label(0, container)
    fv.resize(640, 360)
    stack.addWidget(vf)
    stack.addWidget(fv)
    stack.setCurrentIndex(cfg.VIDEO_VIEWER)

    player = SimpleNamespace(width=1280, height=720, estimated_frame_number=4, playlist=[{"filename": "wid.mp4"}], playlist_pos=0)
    dock = SimpleNamespace(id_=0, videoframe=vf, frame_viewer=fv, stack=stack, player=player, setWindowTitle=Mock())
    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[dock], files_map={"1": ["wid.mp4"]})

    assert geometric_measurement._uses_opengl_overlay(harness, dock) is False
    geometric_measurement.show_widget(harness)
    try:
        assert dock.stack.currentIndex() == cfg.PICTURE_VIEWER
        harness.extract_frame.assert_called_once_with(dock)
        core.MainWindow._refresh_after_frame_step(harness)
        assert harness.extract_frame.call_count == 2
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()

    assert dock.stack.currentIndex() == cfg.VIDEO_VIEWER


def test_legacy_wid_frame_step_no_sleep_preserves_stack_and_skips_disabled(qapp, monkeypatch):
    """F9: Legacy wid frame step never sleeps, preserves PICTURE_VIEWER, extracts once, and skips disabled docks."""
    import time as _time

    from boris import playback_sync

    def _forbid_sleep(secs):
        raise AssertionError(f"time.sleep({secs}) forbidden in extract_frame")

    monkeypatch.setattr(_time, "sleep", _forbid_sleep)
    monkeypatch.setattr(core.time, "sleep", _forbid_sleep)

    def _make_wid_dock(idx, *, enabled=True):
        container = QWidget()
        stack = QStackedWidget(container)
        vf = Clickable_video_frame(idx, container)
        fv = Clickable_label(idx, container)
        fv.resize(320, 180)
        stack.addWidget(vf)
        stack.addWidget(fv)
        stack.setCurrentIndex(cfg.VIDEO_VIEWER if enabled else cfg.PICTURE_VIEWER)
        player = SimpleNamespace(
            width=640, height=360, estimated_frame_number=10, playlist=[{"filename": f"wid{idx}.mp4"}], playlist_pos=0,
            video_format="h264", audio_bitrate=128000, mute=not enabled,
            frame_step=Mock(), frame_back_step=Mock(),
        )
        return SimpleNamespace(
            id_=idx, videoframe=vf, frame_viewer=fv, stack=stack, player=player,
            _media_enabled=enabled, _user_muted=False, setWindowTitle=Mock(), _container=container,
        )

    d0, d1 = _make_wid_dock(0, enabled=True), _make_wid_dock(1, enabled=True)
    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[d0, d1], files_map={"1": ["wid0.mp4"], "2": ["wid1.mp4"]})
    harness._multicam_sync = playback_sync.MultiCamSyncController()
    harness.media_player_enabled = lambda n, enable: core.MainWindow.media_player_enabled(harness, n, enable)
    harness.mpv_timer_out = lambda force=False: harness.media_player_enabled(1, True)
    harness._refresh_after_frame_step = lambda **kw: core.MainWindow._refresh_after_frame_step(harness, **kw)
    harness._after_frame_step = lambda: core.MainWindow._after_frame_step(harness)
    harness._step_frame = lambda delta: core.MainWindow._step_frame(harness, delta)

    geometric_measurement.show_widget(harness)
    try:
        assert [d0.stack.currentIndex(), d1.stack.currentIndex()] == [cfg.PICTURE_VIEWER, cfg.PICTURE_VIEWER]
        assert harness.extract_frame.call_count == 2

        core.MainWindow.next_frame(harness)
        qapp.processEvents()
        # Stack stays on PICTURE_VIEWER and each dock extracted exactly once more (2 -> 4, not 6)
        assert [d0.stack.currentIndex(), d1.stack.currentIndex()] == [cfg.PICTURE_VIEWER, cfg.PICTURE_VIEWER]
        assert harness.extract_frame.call_count == 4

        # Disable secondary dock -> reload_frame and step skip it
        harness.media_player_enabled(1, False)
        harness.extract_frame.reset_mock()
        core.MainWindow.reload_frame(harness)
        assert [c.args[0] for c in harness.extract_frame.call_args_list] == [d0]
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()


def test_measurement_dialog_dynamic_offset_enable_and_disable_transitions(qapp, monkeypatch):
    """F10: Secondary OpenGL docks handle disabled->enabled and enabled->disabled transitions cleanly."""
    from boris import playback_sync

    d0 = _make_gl_dock(qapp, 0, filename="cam0.mp4")
    d1 = _make_gl_dock(qapp, 1, filename="cam1.mp4")
    d0._media_enabled, d0._user_muted = True, False
    d1._media_enabled, d1._user_muted = False, False
    d1.player.video_format, d1.player.audio_bitrate, d1.player.mute = "h264", 128000, True
    d1.stack.setCurrentIndex(cfg.PICTURE_VIEWER)

    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[d0, d1], files_map={"1": ["cam0.mp4"], "2": ["cam1.mp4"]})
    harness._multicam_sync = playback_sync.MultiCamSyncController()
    harness._multicam_sync._disabled.add(1)
    harness.media_player_enabled = lambda n, enable: core.MainWindow.media_player_enabled(harness, n, enable)

    geometric_measurement.show_widget(harness)
    try:
        assert d1.stack.currentIndex() == cfg.PICTURE_VIEWER
        assert d1.videoframe._geometric_mode is True

        # Seek brings secondary into offset range -> flips to VIDEO_VIEWER already in geometric mode
        harness._multicam_sync._disabled.discard(1)
        harness.media_player_enabled(1, True)
        assert d1.stack.currentIndex() == cfg.VIDEO_VIEWER
        assert d1.videoframe._geometric_mode is True

        # Reverse direction: seek moves secondary out of range before closing dialog
        harness._multicam_sync._disabled.add(1)
        harness.media_player_enabled(1, False)
        assert d1.stack.currentIndex() == cfg.PICTURE_VIEWER
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()

    # Closing dialog restores enabled cam0 to VIDEO_VIEWER and keeps disabled cam1 on PICTURE_VIEWER
    assert d0.stack.currentIndex() == cfg.VIDEO_VIEWER
    assert d1.stack.currentIndex() == cfg.PICTURE_VIEWER
    assert d0.videoframe._geometric_mode is False
    assert d1.videoframe._geometric_mode is False


def test_vertices_never_cross_camera_boundaries(qapp, monkeypatch):
    """F11: Starting a polyline on camera 1 and switching to camera 2 clears camera 1 vertices."""
    d0 = _make_gl_dock(qapp, 0, filename="cam0.mp4")
    d1 = _make_gl_dock(qapp, 1, filename="cam1.mp4")
    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[d0, d1], files_map={"1": ["cam0.mp4"], "2": ["cam1.mp4"]})

    geometric_measurement.show_widget(harness)
    try:
        mw = harness.measurement_w
        mw.rb_polyline.setChecked(True)

        vp0, vw0, vh0 = d0.videoframe.video_viewport()
        vp1, vw1, vh1 = d1.videoframe.video_viewport()

        # Start polyline on cam 0 at (100, 100)
        d0.videoframe.mousePressEvent(_make_mouse_event(video_to_widget_px(100, 100, vp0, vw0, vh0)))
        assert mw.mem_video == [(100, 100)]
        assert mw.mem_player == 0

        # First click on cam 1 switches active camera and clears cam 0's pending vertex
        d1.videoframe.mousePressEvent(_make_mouse_event(video_to_widget_px(200, 200, vp1, vw1, vh1)))
        assert mw.mem_video == []
        assert mw.mem_player is None

        # Second click on cam 1 starts fresh polyline at (200, 200), right-click finishes
        d1.videoframe.mousePressEvent(_make_mouse_event(video_to_widget_px(200, 200, vp1, vw1, vh1)))
        d1.videoframe.mousePressEvent(
            _make_mouse_event(video_to_widget_px(200, 200, vp1, vw1, vh1), button=Qt.MouseButton.RightButton)
        )
        assert mw.pte.rowCount() == 1
        assert mw.pte.item(0, 0).text() == "2"
        assert mw.pte.item(0, 10).text() == "[(200, 200)]"
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()


def test_delete_measurement_uses_correct_table_columns(qapp, monkeypatch):
    """Bonus fix: delete_measurement reads frame index (col 3), type (col 4), and coordinates (col 10)."""
    d0 = _make_gl_dock(qapp, 0, filename="cam0.mp4")
    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[d0], files_map={"1": ["cam0.mp4"]})
    harness.getLaps = lambda: dec("3.000")

    geometric_measurement.show_widget(harness)
    try:
        mw = harness.measurement_w
        mw.rb_point.setChecked(True)
        vp0, vw0, vh0 = d0.videoframe.video_viewport()
        d0.videoframe.mousePressEvent(_make_mouse_event(video_to_widget_px(400, 300, vp0, vw0, vh0)))
        assert mw.pte.rowCount() == 1
        assert mw.pte.item(0, 2).text() == "3.000"
        assert mw.pte.item(0, 3).text() == "10"
        assert len(mw.draw_mem[10]) == 1

        mw.pte.selectRow(0)
        mw.delete_measurement()
        assert mw.pte.rowCount() == 0
        assert mw.draw_mem[10] == []
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()


def test_r2_7_delete_duplicate_measurements_removes_exact_selected_count(qapp, monkeypatch):
    """R2-7: Deleting one duplicate removes one overlay; deleting both removes both without IndexError."""
    d0 = _make_gl_dock(qapp, 0, filename="cam0.mp4")
    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[d0], files_map={"1": ["cam0.mp4"]})
    harness.getLaps = lambda: dec("3.000")

    geometric_measurement.show_widget(harness)
    try:
        mw = harness.measurement_w
        mw.rb_point.setChecked(True)
        vp0, vw0, vh0 = d0.videoframe.video_viewport()
        pt = video_to_widget_px(100, 100, vp0, vw0, vh0)
        d0.videoframe.mousePressEvent(_make_mouse_event(pt))
        d0.videoframe.mousePressEvent(_make_mouse_event(pt))
        assert mw.pte.rowCount() == 2
        assert len(mw.draw_mem[10]) == 2

        # Delete 1 of 2 identical points -> 1 row and 1 overlay remain
        mw.pte.selectRow(0)
        mw.delete_measurement()
        assert mw.pte.rowCount() == 1
        assert len(mw.draw_mem[10]) == 1

        # Add a second duplicate again and select BOTH rows -> deletes both without IndexError
        d0.videoframe.mousePressEvent(_make_mouse_event(pt))
        assert mw.pte.rowCount() == 2 and len(mw.draw_mem[10]) == 2
        mw.pte.selectAll()
        mw.delete_measurement()
        assert mw.pte.rowCount() == 0
        assert mw.draw_mem[10] == []
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()


def test_r2_6_legacy_wid_reentry_extracts_after_seek_and_skips_disabled_step(qapp, monkeypatch):
    """R2-6: Legacy wid extracts after secondary seek on re-entry, skips disabled frame_step, and captures delayed steps."""
    from tests.test_playback_sync import FakeMpvPlayer, _build_media_window, _teardown_window

    p0 = FakeMpvPlayer([30.0], fps=30.0)
    p1 = FakeMpvPlayer([30.0], fps=30.0)
    p0.step_calls = 0
    p1.step_calls = 0

    def _make_wid_dock(idx, player):
        container = QWidget()
        stack = QStackedWidget(container)
        vf = Clickable_video_frame(idx, container)
        fv = Clickable_label(idx, container)
        fv.resize(320, 180)
        stack.addWidget(vf)
        stack.addWidget(fv)
        stack.setCurrentIndex(cfg.VIDEO_VIEWER)
        player.frame_step = lambda pl=player: setattr(pl, "step_calls", pl.step_calls + 1)
        player.frame_back_step = lambda pl=player: setattr(pl, "step_calls", pl.step_calls + 1)
        return SimpleNamespace(
            id_=idx,
            videoframe=vf,
            frame_viewer=fv,
            stack=stack,
            player=player,
            media_durations=[30000],
            cumul_media_durations=[0, 30000],
            cumul_media_durations_sec=[dec(0), dec(30)],
            _media_enabled=True,
            _user_muted=False,
            _mute_forced_by_disable=False,
            setWindowTitle=Mock(),
            _container=container,
        )

    d0, d1 = _make_wid_dock(0, p0), _make_wid_dock(1, p1)
    win = _build_media_window(qapp, [d0, d1], offsets={"2": 1.5})
    extracted: list[tuple[int, int]] = []
    win.extract_frame = lambda dw: extracted.append((dw.id_, dw.player.estimated_frame_number))
    try:
        win.seek_mediaplayer(dec("3.0"), player=0)
        geometric_measurement.show_widget(win)
        try:
            assert extracted == [(0, 90), (1, 45)]
            extracted.clear()

            # Seek outside offset (1.0 s) then re-enter (5.0 s) -> secondary extracted AFTER seek at frame 105
            win.seek_mediaplayer(dec("1.0"), player=0)
            assert d1._media_enabled is False
            extracted.clear()
            win.seek_mediaplayer(dec("5.0"), player=0)
            assert (1, 105) in extracted
            assert all(frame == 105 for pid, frame in extracted if pid == 1)

            # While disabled at 1.0 s, _step_frame must NOT send frame_step to disabled secondary
            win.seek_mediaplayer(dec("1.0"), player=0)
            p0.step_calls = p1.step_calls = 0
            extracted.clear()
            win._step_frame(1)
            qapp.processEvents()
            assert p0.step_calls == 1 and p1.step_calls == 0

            # Delayed frame step advancing 90 -> 91 and 45 -> 46 refreshes both legacy docks
            win.seek_mediaplayer(dec("3.0"), player=0)
            extracted.clear()
            p0.time_pos = 91.0 / 30.0
            win.mpv_timer_out(value=p0.time_pos)
            assert (0, 91) in extracted and (1, 46) in extracted
        finally:
            win.measurement_w.flag_saved = True
            win.measurement_w.close()
            qapp.processEvents()
    finally:
        _teardown_window(win)


def test_r3_3_same_local_frame_across_playlist_clips_refreshes_legacy_and_hides_gl_mark(qapp, monkeypatch):
    """R3-3: Switching clips at identical local frame 90 re-extracts legacy wid and hides nonpersistent GL mark."""
    from tests.test_playback_sync import FakeMpvPlayer, _build_media_window, _teardown_window

    # 1. Legacy wid re-extracts on clip 0 frame 90 -> clip 1 frame 90
    p0 = FakeMpvPlayer([10.0, 10.0], fps=30.0)
    container = QWidget()
    stack = QStackedWidget(container)
    vf = Clickable_video_frame(0, container)
    fv = Clickable_label(0, container)
    fv.resize(320, 180)
    stack.addWidget(vf)
    stack.addWidget(fv)
    stack.setCurrentIndex(cfg.VIDEO_VIEWER)
    d0 = SimpleNamespace(
        id_=0, videoframe=vf, frame_viewer=fv, stack=stack, player=p0,
        media_durations=[10000, 10000], cumul_media_durations=[0, 10000, 20000],
        cumul_media_durations_sec=[dec(0), dec(10), dec(20)],
        _media_enabled=True, _user_muted=False, _mute_forced_by_disable=False, setWindowTitle=Mock(), _container=container,
    )
    win = _build_media_window(qapp, [d0])
    extracted: list[tuple[int, int]] = []
    win.extract_frame = lambda dw: extracted.append((dw.player.playlist_pos, dw.player.estimated_frame_number))
    try:
        win.seek_mediaplayer(dec("3.0"), player=0)
        geometric_measurement.show_widget(win)
        try:
            assert extracted == [(0, 90)]
            extracted.clear()
            win.seek_mediaplayer(dec("13.0"), player=0)
            assert extracted == [(1, 90)]
        finally:
            win.measurement_w.flag_saved = True
            win.measurement_w.close()
            qapp.processEvents()
    finally:
        _teardown_window(win)

    # 2. Nonpersistent GL mark from clip 0 frame 90 is hidden on clip 1 frame 90
    gl0 = _make_gl_dock(qapp, 0, filename="clip0.mp4")
    gl0.player.playlist = [{"filename": "clip0.mp4"}, {"filename": "clip1.mp4"}]
    gl0.player.playlist_pos = 0
    gl0.player.estimated_frame_number = 90
    harness = _make_harness(monkeypatch, obs_type=cfg.MEDIA, docks=[gl0], files_map={"1": ["clip0.mp4", "clip1.mp4"]})
    harness.getLaps = lambda: dec("3.000")
    geometric_measurement.show_widget(harness)
    try:
        mw = harness.measurement_w
        mw.cbPersistentMeasurements.setChecked(False)
        mw.rb_point.setChecked(True)
        vp0, vw0, vh0 = gl0.videoframe.video_viewport()
        gl0.videoframe.mousePressEvent(_make_mouse_event(video_to_widget_px(100, 100, vp0, vw0, vh0)))
        assert len(gl0.videoframe._geometric_elements) == 1

        gl0.player.playlist_pos = 1
        assert geometric_measurement.refresh_overlays_if_changed(harness) is True
        assert gl0.videoframe._geometric_elements == []
    finally:
        harness.measurement_w.flag_saved = True
        harness.measurement_w.close()
        qapp.processEvents()

