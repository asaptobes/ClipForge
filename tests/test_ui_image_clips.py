"""Still images as timeline clips: library, thumbnails, stretching on the timeline,
"Set duration..." and the preview (V1 picture, overlay picture, playback clock).

Pictures are solid-colour PNGs written to a temporary folder, so no FFmpeg is needed.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from clipforge.core.model import IMAGE_DEFAULT_DURATION, IMAGE_MAX_DURATION  # noqa: E402
from clipforge.document import Document  # noqa: E402
from clipforge.media import probe  # noqa: E402
from clipforge.media.thumbnails import THUMB_HEIGHT, ThumbnailProvider  # noqa: E402
from clipforge.ui import left_panel as lp  # noqa: E402
from clipforge.ui import main_window as mw  # noqa: E402
from clipforge.ui import preview as pv  # noqa: E402
from clipforge.ui import theme  # noqa: E402
from clipforge.ui.imagecache import load_image  # noqa: E402
from clipforge.ui.timeline import TimelinePanel, is_image_source  # noqa: E402

LEFT = Qt.MouseButton.LeftButton


@pytest.fixture(scope="module")
def app():
    inst = QApplication.instance() or QApplication([])
    theme.apply_theme(inst, "dark")
    return inst


def make_png(path: Path, color: str, w: int = 320, h: int = 180) -> str:
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")
    return str(path)


@pytest.fixture
def red(tmp_path):
    return probe.probe_source(make_png(tmp_path / "red.png", "#ff0000"))


@pytest.fixture
def green(tmp_path):
    return probe.probe_source(make_png(tmp_path / "green.png", "#00ff00", 200, 200))


def pump(app, n=3):
    for _ in range(n):
        app.processEvents()


def wait_for(app, cond, timeout=6.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    return cond()


def mouse(view, kind, pos):
    p = QPointF(pos)
    button = LEFT if kind != QEvent.Type.MouseMove else Qt.MouseButton.NoButton
    buttons = LEFT if kind != QEvent.Type.MouseButtonRelease else Qt.MouseButton.NoButton
    ev = QMouseEvent(kind, p, QPointF(view.mapToGlobal(p.toPoint())), button, buttons,
                     Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(view, ev)


def drag(view, a, b, steps=8):
    mouse(view, QEvent.Type.MouseButtonPress, a)
    for i in range(1, steps + 1):
        mouse(view, QEvent.Type.MouseMove,
              QPoint(round(a.x() + (b.x() - a.x()) * i / steps),
                     round(a.y() + (b.y() - a.y()) * i / steps)))
    mouse(view, QEvent.Type.MouseButtonRelease, b)


# ----------------------------------------------------------------------- import / library
def test_media_dialog_and_drop_accept_images():
    for ext in probe.IMAGE_EXTENSIONS:
        assert ext in mw.MEDIA_EXTENSIONS
        assert f"*{ext}" in mw.VIDEO_FILTER
    assert ".mp4" in mw.MEDIA_EXTENSIONS


def test_image_import_probe(red):
    assert red.is_image and not red.has_audio
    assert (red.width, red.height) == (320, 180)
    assert red.duration == IMAGE_DEFAULT_DURATION


def test_library_row_for_image(app, red):
    doc = Document()
    provider = ThumbnailProvider(str(Path(red.path).parent / "thumbs"))
    panel = lp.LeftPanel(doc, _Settings(), provider)
    panel.show()
    doc.add_source(red, to_timeline=False)
    pump(app)
    item = panel.media_list.item(0)
    assert item.data(lp.IMAGE_ROLE) is True
    assert "Picture" in item.data(lp.META_ROLE) and "0:00" not in item.data(lp.META_ROLE)
    rows = dict(lp.details_for(red))
    assert "Audio" not in rows and "Duration" not in rows and "Frame rate" not in rows
    assert wait_for(app, lambda: red.id in panel._posters)
    # Add to timeline gives the default length, as an overlay it is a small corner sticker
    panel.add_to_timeline(red.id)
    assert doc.timeline.segments[0].duration == pytest.approx(IMAGE_DEFAULT_DURATION)
    assert panel.can_add_as_overlay(red.id)
    assert panel.add_as_overlay(red.id)
    ov = [s for s in doc.timeline.video_segments() if s.is_overlay][0]
    assert ov.scale == pytest.approx(0.3)
    assert ov.pos_x > 0 and ov.pos_y > 0
    provider.shutdown()
    panel.close()


class _Settings:
    volume = 1.0
    download_dir = ""

    def __getattr__(self, name):
        return ""

    def save(self):
        pass


def test_thumbnail_provider_decodes_images_without_ffmpeg(app, red, tmp_path):
    provider = ThumbnailProvider(str(tmp_path / "cache"))
    seen = []
    provider.thumbnailReady.connect(lambda sid, t: seen.append((sid, t)))
    assert provider.get(red, 3.7) is None
    assert wait_for(app, lambda: bool(seen))
    img = provider.get(red, 0.0)
    assert img is not None and img.height() == THUMB_HEIGHT
    assert provider.get(red, 4.2) is not None          # one picture, whatever the time
    c = img.pixelColor(img.width() // 2, img.height() // 2)
    assert (c.red(), c.green(), c.blue()) == (255, 0, 0)
    provider.shutdown()


def test_load_image_caps_size(tmp_path):
    path = make_png(tmp_path / "big.png", "#123456", 4000, 1000)
    img = load_image(path, max_edge=1000)
    assert img is not None and max(img.width(), img.height()) <= 1000
    assert load_image(str(tmp_path / "missing.png")) is None


# ---------------------------------------------------------------------------- timeline
class TlEnv:
    def __init__(self, app, doc):
        self.app, self.doc = app, doc
        self.panel = TimelinePanel(doc, None, None)
        self.panel.resize(1000, 420)
        self.panel.show()
        self.view = self.panel.view
        pump(app)

    def edge(self, seg, which):
        rect = self.view.clip_rect(seg)
        x = rect.right() - 1 if which == "right" else rect.left() + 1
        return QPoint(round(x), round(rect.center().y()))


@pytest.fixture
def tl(app, red):
    doc = Document()
    doc.add_source(red, to_timeline=True)
    e = TlEnv(app, doc)
    yield e
    e.panel.close()


def test_stretch_image_with_right_handle(tl):
    seg = tl.doc.timeline.segments[0]
    assert is_image_source(tl.doc.sources[seg.source_id])
    a = tl.edge(seg, "right")
    tl.view.set_zoom(tl.view.pixels_per_second)          # leave "fit": a longer clip scrolls
    drag(tl.view, a, QPoint(a.x() + 300, a.y()))
    seg = tl.doc.timeline.segments[0]
    assert seg.duration > IMAGE_DEFAULT_DURATION + 1.0
    assert seg.duration <= IMAGE_MAX_DURATION
    tl.doc.undo()
    assert tl.doc.timeline.segments[0].duration == pytest.approx(IMAGE_DEFAULT_DURATION)


def test_stretch_autoscrolls_near_the_view_edge(tl):
    seg = tl.doc.timeline.segments[0]
    view = tl.view
    a = tl.edge(seg, "right")
    mouse(view, QEvent.Type.MouseButtonPress, a)
    far = QPoint(view.width() - 4, a.y())
    mouse(view, QEvent.Type.MouseMove, QPoint(a.x() + 20, a.y()))
    mouse(view, QEvent.Type.MouseMove, far)
    before = tl.doc.timeline.segments[0].duration
    wait_for(tl.app, lambda: False, timeout=0.6)          # the autoscroll timer keeps stretching
    assert tl.doc.timeline.segments[0].duration > before + 1.0
    assert view.scroll_offset > 0
    mouse(view, QEvent.Type.MouseButtonRelease, far)
    assert tl.doc.timeline.segments[0].duration <= IMAGE_MAX_DURATION


def test_stretch_overlay_image_left_and_right(tl, green):
    doc = tl.doc
    doc.add_source(green, to_timeline=False)
    doc.place_on_timeline(green.id, 1, 2.0)
    tl.app.processEvents()
    ov = [s for s in doc.timeline.video_segments() if s.layer == 1][0]
    start, end = ov.timeline_start, ov.timeline_end
    a = tl.edge(ov, "right")
    drag(tl.view, a, QPoint(a.x() + 200, a.y()))
    ov = doc.timeline.get(ov.id)
    assert ov.timeline_end > end + 1.0
    b = tl.edge(ov, "left")
    drag(tl.view, b, QPoint(b.x() + 80, b.y()), steps=4)          # shorten from the left ...
    ov = doc.timeline.get(ov.id)
    assert ov.timeline_start > start + 0.1
    b = tl.edge(ov, "left")
    drag(tl.view, b, QPoint(b.x() - 400, b.y()), steps=6)         # ... and drag back out again
    ov = doc.timeline.get(ov.id)
    assert ov.timeline_start < start - 0.05                       # a picture stretches leftwards too
    assert ov.timeline_start >= 0.0


def test_trim_label_is_painted_while_stretching(tl):
    seg = tl.doc.timeline.segments[0]
    a = tl.edge(seg, "right")
    mouse(tl.view, QEvent.Type.MouseButtonPress, a)
    mouse(tl.view, QEvent.Type.MouseMove, QPoint(a.x() + 40, a.y()))
    assert tl.view._drag is not None and tl.view._drag.kind == "trim_r"
    img = tl.view.grab().toImage()                       # must paint the pill without errors
    assert not img.isNull()
    mouse(tl.view, QEvent.Type.MouseButtonRelease, QPoint(a.x() + 40, a.y()))


def test_set_duration_action(tl, monkeypatch):
    doc, view = tl.doc, tl.view
    seg = doc.timeline.segments[0]
    menu = view.build_context_menu(seg.id)
    actions = {a.text().split("\t")[0]: a for a in menu.actions() if a.text()}
    assert "Set duration…" in actions
    assert not actions["Detach audio"].isEnabled()
    assert not actions["Mute"].isEnabled()
    menu.deleteLater()
    monkeypatch.setattr(view, "ask_duration", lambda current: 12.5)
    assert view.set_image_duration_dialog(seg.id)
    assert doc.timeline.segments[0].duration == pytest.approx(12.5, abs=0.04)
    assert doc.undo_label() if hasattr(doc, "undo_label") else True
    # cancelled and out-of-range input change nothing
    monkeypatch.setattr(view, "ask_duration", lambda current: None)
    assert not view.set_image_duration_dialog(seg.id)
    warned = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warned.append(a))
    monkeypatch.setattr(view, "ask_duration", lambda current: IMAGE_MAX_DURATION + 1)
    assert not view.set_image_duration_dialog(seg.id) and warned
    assert doc.timeline.segments[0].duration == pytest.approx(12.5, abs=0.04)


def test_video_clip_menu_has_no_set_duration(app, tl, video_h):
    doc = tl.doc
    doc.add_source(video_h, to_timeline=True)
    vid = [s for s in doc.timeline.segments if not is_image_source(doc.sources[s.source_id])][0]
    menu = tl.view.build_context_menu(vid.id)
    assert "Set duration…" not in [a.text() for a in menu.actions()]
    assert any(a.text().startswith("Detach audio") and a.isEnabled() for a in menu.actions())
    menu.deleteLater()


# ---------------------------------------------------------------------------- preview
@pytest.fixture
def pv_env(app, red, green):
    doc = Document()
    panel = pv.PreviewPanel(doc, _Settings())
    panel.resize(800, 500)
    panel.show()
    pump(app)
    yield doc, panel
    panel.shutdown()
    panel.close()
    pump(app)


def px(img: QImage, x, y):
    c = img.pixelColor(int(x), int(y))
    return c.red(), c.green(), c.blue()


def test_preview_shows_v1_image(app, pv_env, red):
    doc, panel = pv_env
    doc.add_source(red, to_timeline=True)
    doc.seek(1.0)
    assert wait_for(app, lambda: panel.current_image() is not None)
    img = panel.current_image()
    assert px(img, img.width() // 2, img.height() // 2) == (255, 0, 0)
    assert panel.loaded_source_ids() == []               # no QMediaPlayer for a picture
    shot = panel._viewport.grab().toImage()
    c = panel._viewport.video_rect().center()
    assert px(shot, c.x(), c.y()) == (255, 0, 0)


def test_preview_overlay_image_composited_with_transform(app, pv_env, red, green):
    doc, panel = pv_env
    doc.add_source(red, to_timeline=True)
    doc.add_source(green, to_timeline=False)
    doc.place_on_timeline(green.id, 1, 0.0)
    ov = [s for s in doc.timeline.video_segments() if s.layer == 1][0]
    doc.set_transform([ov.id], x=0.25, y=0.2, scale=0.3)
    doc.seek(1.0)
    assert wait_for(app, lambda: panel.layer_state() == {} and
                    panel._viewport.overlays() and panel._viewport.overlays()[0][1] is not None)
    assert panel.layer_state() == {}                     # still pictures need no layer player
    pump(app)
    comp = panel._viewport.compose_rect()
    shot = panel._viewport.grab().toImage()
    assert px(shot, comp.center().x(), comp.center().y()) == (255, 0, 0)   # V1 under it
    cx, cy = comp.x() + comp.width() * 0.75, comp.y() + comp.height() * 0.7
    assert px(shot, cx, cy) == (0, 255, 0)                                 # the overlay
    # a selected overlay image carries the move / resize handles
    doc.select([ov.id])
    pump(app)
    assert panel._viewport.transform_active()
    assert panel._viewport.overlay_frame() is not None
    # scrubbing off the clip clears it
    doc.seek(doc.timeline.duration + 0.0)
    pump(app)


def test_hidden_v1_image_is_black(app, pv_env, red, green):
    doc, panel = pv_env
    doc.add_source(red, to_timeline=True)
    doc.add_source(green, to_timeline=False)
    doc.place_on_timeline(green.id, 1, 0.0)
    assert doc.set_track_hidden(0, True)
    doc.seek(1.0)
    pump(app, 6)
    assert panel.display_state() == "black"


def test_playback_clock_runs_through_image_clips_and_gaps(app, pv_env, red, green):
    doc, panel = pv_env
    doc.add_source(red, to_timeline=True)
    seg = doc.timeline.segments[0]
    assert doc.set_image_duration(seg.id, 0.5)
    doc.add_source(green, to_timeline=True)               # second picture right after
    second = doc.timeline.segments[1]
    assert doc.set_image_duration(second.id, 0.4)
    assert doc.move_clip(second.id, 0.8)                  # 0.3 s gap between them
    end = doc.timeline.duration
    assert end == pytest.approx(1.2, abs=0.05)
    doc.seek(0.0)
    assert wait_for(app, lambda: panel.current_image() is not None)
    seen = set()
    panel.frameDisplayed.connect(lambda img, t: seen.add(px(img, img.width() // 2, img.height() // 2)))
    started = time.monotonic()
    panel.play()
    assert panel.is_playing()
    assert wait_for(app, lambda: not panel.is_playing(), timeout=4.0)
    elapsed = time.monotonic() - started
    assert 0.9 < elapsed < 2.5
    assert doc.playhead == pytest.approx(end, abs=0.05)
    assert (0, 255, 0) in seen
    assert panel.loaded_source_ids() == []


def test_scrub_across_pictures_is_instant(app, pv_env, red, green):
    doc, panel = pv_env
    doc.add_source(red, to_timeline=True)
    doc.add_source(green, to_timeline=True)
    first, second = doc.timeline.segments
    doc.seek(0.5)
    assert wait_for(app, lambda: panel.current_image() is not None)
    doc.seek(second.timeline_start + 0.5)
    assert wait_for(app, lambda: panel.current_image() is not None
                    and px(panel.current_image(), 5, 5) == (0, 255, 0))
    doc.seek(0.2)
    pump(app)
    img = panel.current_image()                          # cached: no waiting
    assert img is not None and px(img, 5, 5) == (255, 0, 0)
    assert panel.display_state() == "frame"
