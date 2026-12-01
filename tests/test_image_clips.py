"""Still images as stretchable timeline clips: probe, timeline rules, project file, export."""

from __future__ import annotations

import uuid

import pytest
from conftest import luma_at_pixel, read_video, run_job, settings_for, sources_of, stream_info

from clipforge.core.model import (IMAGE_DEFAULT_DURATION, IMAGE_MAX_DURATION, EditError,
                                  MediaSource, Segment, Timeline)
from clipforge.core.project import Project
from clipforge.document import Document
from clipforge.media import MediaError, probe
from clipforge.media.export import ExportJob, build_plan, can_fast_export


def make_image(path, w, h, rgb, fmt="PNG") -> str:
    from PySide6.QtGui import QColor, QImage
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(QColor(*rgb))
    assert img.save(str(path), fmt)
    return str(path)


@pytest.fixture(scope="module")
def white_png(media_dir):
    return probe.probe_source(make_image(media_dir / "white.png", 400, 200, (255, 255, 255)))


@pytest.fixture(scope="module")
def blue_png(media_dir):
    return probe.probe_source(make_image(media_dir / "blue image.png", 320, 240, (0, 0, 255)))


def iclip(src, a, b, start, layer=0, **kw) -> Segment:
    return Segment(uuid.uuid4().hex[:12], src.id, a, b, start, layer=layer, **kw)


def vclip(src, a, b, start, layer=0, **kw) -> Segment:
    return Segment(uuid.uuid4().hex[:12], src.id, a, b, start, layer=layer, **kw)


# ------------------------------------------------------------------------------ probe
def test_probe_png_and_jpeg(media_dir):
    png = probe.probe_source(make_image(media_dir / "a.png", 300, 100, (10, 200, 30)))
    assert png.is_image and png.kind == "image"
    assert (png.width, png.height) == (300, 100)
    assert png.has_audio is False and png.has_video is True
    assert png.duration == IMAGE_DEFAULT_DURATION and png.fps == 30.0
    assert png.video_codec == "image" and png.file_size > 0
    jpg = probe.probe_source(make_image(media_dir / "b.JPG", 64, 128, (200, 10, 30), "JPG"))
    assert jpg.is_image and (jpg.width, jpg.height) == (64, 128)
    for ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
        assert ext in probe.IMAGE_EXTENSIONS
    assert probe.is_image_path("C:/x/Photo.JPEG") and not probe.is_image_path("clip.mp4")


def test_probe_rejects_bad_images(media_dir):
    bad = media_dir / "garbage.png"
    bad.write_bytes(b"this is not a picture" * 20)
    with pytest.raises(MediaError):
        probe.probe_source(str(bad))
    empty = media_dir / "empty.png"
    empty.write_bytes(b"")
    with pytest.raises(MediaError):
        probe.probe_source(str(empty))
    with pytest.raises(MediaError):
        probe.probe_source(str(media_dir / "nope.png"))


def test_source_roundtrip_and_old_projects(white_png):
    d = white_png.to_dict()
    assert d["kind"] == "image"
    assert MediaSource.from_dict(d).is_image
    d.pop("kind")
    assert not MediaSource.from_dict(d).is_image


# ---------------------------------------------------------------------------- timeline
def test_new_image_clip_default_length(white_png):
    tl = Timeline()
    seg = tl.append_source(white_png)
    assert seg.duration == IMAGE_DEFAULT_DURATION


def test_stretch_right_edge_and_left_edge_clamp(white_png):
    tl = Timeline()
    seg = tl.append_source(white_png)
    assert tl.trim_end(seg.id, 42.0) == pytest.approx(42.0)
    assert seg.duration == pytest.approx(42.0)
    tl.validate()
    assert tl.trim_end(seg.id, 1e9) == pytest.approx(IMAGE_MAX_DURATION)
    tl.trim_end(seg.id, 3.0)
    assert seg.duration == pytest.approx(3.0, abs=1 / 30)
    # a left-edge drag past the start stretches the picture leftwards, keeping its end
    seg.timeline_start = 10.0
    end = seg.timeline_end
    tl.trim_start(seg.id, 0.0)
    assert seg.source_in == 0.0 and seg.timeline_start == pytest.approx(0.0)
    assert seg.timeline_end == pytest.approx(end)
    seg.timeline_start = 10.0
    seg.source_out = seg.source_in + (end - 10.0)
    tl.trim_start(seg.id, 12.0)
    assert seg.source_in == pytest.approx(2.0, abs=1 / 30)
    tl.trim_start(seg.id, 5.0)                       # back out: source_in clamps at 0
    assert seg.source_in == 0.0
    tl.validate()


def test_stretch_stops_at_next_clip(white_png, blue_png):
    tl = Timeline()
    a = tl.append_source(white_png)
    b = tl.append_source(blue_png)
    assert tl.trim_end(a.id, 100.0) == pytest.approx(b.timeline_start)
    tl.validate()


def test_split_move_and_ripple(white_png, blue_png):
    tl = Timeline()
    a = tl.append_source(white_png)
    tl.trim_end(a.id, 20.0)
    left, right = tl.split(a.id, 8.0)
    assert left.duration == pytest.approx(8.0, abs=1 / 30)
    assert right.source_in == pytest.approx(left.source_out)
    assert right.duration == pytest.approx(12.0, abs=1 / 30)
    b = tl.append_source(blue_png)
    tl.delete([left.id], ripple=True)
    assert right.timeline_start == pytest.approx(0.0)
    assert b.timeline_start == pytest.approx(right.timeline_end)
    tl.add_track()
    tl.move_to(right.id, 3.0, track=1)
    assert right.layer == 1 and right.timeline_start == pytest.approx(3.0)
    tl.validate()


def test_set_image_duration(white_png, blue_png):
    tl = Timeline()
    a = tl.append_source(white_png)
    b = tl.append_source(blue_png)                   # starts at 5
    assert tl.set_image_duration(a.id, 2.0) == pytest.approx(2.0)
    assert a.duration == pytest.approx(2.0)
    assert tl.set_image_duration(a.id, 99.0) == pytest.approx(b.timeline_start - a.timeline_start)
    with pytest.raises(EditError):
        tl.set_image_duration(a.id, 99.0)            # nothing changes
    assert tl.set_image_duration(b.id, 600.0) == pytest.approx(600.0)
    assert tl.set_image_duration(b.id, 0.0) == pytest.approx(1 / 30)
    with pytest.raises(EditError):
        tl.set_image_duration(b.id, float("nan"))
    tl.validate()


def test_set_image_duration_rejects_video(video_h):
    tl = Timeline()
    v = tl.append_source(video_h)
    with pytest.raises(EditError):
        tl.set_image_duration(v.id, 2.0)


def test_detach_audio_refused_on_image(white_png):
    tl = Timeline()
    a = tl.append_source(white_png)
    with pytest.raises(EditError):
        tl.detach_audio([a.id])
    assert not tl.audio


def test_document_image_flow(white_png, blue_png):
    doc = Document()
    doc.add_source(white_png)
    seg = doc.timeline.segments[0]
    assert seg.duration == IMAGE_DEFAULT_DURATION
    assert doc.set_image_duration(seg.id, 12.0) is True
    assert seg.duration == pytest.approx(12.0)
    assert len(doc.history.undo_stack) == 2          # add + one duration step
    doc.undo()
    assert doc.timeline.segments[0].duration == pytest.approx(IMAGE_DEFAULT_DURATION)
    doc.redo()
    assert doc.timeline.segments[0].duration == pytest.approx(12.0)
    assert doc.set_image_duration(seg.id, 12.0) is False
    assert doc.detach_audio() is False
    doc.add_source(blue_png, track=1, at=2.0)
    assert doc.timeline.track(1)[0].duration == IMAGE_DEFAULT_DURATION


# ------------------------------------------------------------------------------ project
def test_project_roundtrip(tmp_path, white_png, video_h):
    proj = Project()
    proj.sources[white_png.id] = white_png
    proj.sources[video_h.id] = video_h
    tl = proj.timeline
    a = tl.append_source(white_png)
    tl.trim_end(a.id, 90.0)
    tl.append_source(video_h)
    path = str(tmp_path / "img.clipforge")
    proj.save(path)
    back = Project.load(path)
    assert back.sources[white_png.id].is_image
    assert not back.sources[video_h.id].is_image
    s = back.timeline.get(a.id)
    assert s.duration == pytest.approx(90.0)
    back.timeline.validate()


def test_project_missing_image_reported(tmp_path, media_dir):
    p = make_image(tmp_path / "gone.png", 40, 40, (1, 2, 3))
    src = probe.probe_source(p)
    proj = Project()
    proj.sources[src.id] = src
    proj.timeline.append_source(src)
    path = str(tmp_path / "m.clipforge")
    proj.save(path)
    import os
    os.remove(p)
    back = Project.load(path)
    assert [s.id for s in back.missing_sources()] == [src.id]


# ------------------------------------------------------------------------ export planning
def graph_of(plan):
    a = plan.steps[0].args
    return a[a.index("-filter_complex") + 1]


def test_plan_input_args_and_no_audio_reference(tmp_path, white_png, video_h):
    img = iclip(white_png, 0, 3, 0)
    vid = vclip(video_h, 0, 2, 3)
    plan = build_plan(sources_of(white_png, video_h), [img, vid],
                      settings_for(tmp_path), temp_dir=str(tmp_path / "t"),
                      video_encoder="libx264")
    args = plan.steps[0].args
    i = args.index(white_png.path)
    assert args[i - 7:i + 1] == ["-loop", "1", "-framerate", "30", "-t", "3", "-i", white_png.path] \
        or args[i - 6:i + 1] == ["-loop", "1", "-framerate", "30", "-t", "3", "-i", white_png.path]
    g = graph_of(plan)
    assert "[0:a" not in g                          # image input never feeds audio
    assert "anullsrc" in g
    assert "[1:a:0]" in g                           # the video clip keeps its sound
    assert plan.duration == pytest.approx(5.0)
    assert plan.fps == pytest.approx(30.0)          # taken from the video, not the image


def test_plan_overlay_image(tmp_path, white_png, video_h):
    base = vclip(video_h, 0, 4, 0)
    ov = iclip(white_png, 0, 3, 1.0, layer=1, scale=0.5)
    plan = build_plan(sources_of(white_png, video_h), [base, ov], settings_for(tmp_path),
                      temp_dir=str(tmp_path / "t"), video_encoder="libx264")
    a = plan.steps[0].args
    assert "-loop" in a
    g = graph_of(plan)
    assert "setpts=PTS+1/TB[o0]" in g and "scale=640:320" in g
    assert "[1:a" not in g
    assert "enable='between(t,1,4)'" in g


def test_fast_mode_disabled_for_images(tmp_path, white_png, video_h):
    segs = [vclip(video_h, 0, 2, 0), iclip(white_png, 0, 2, 2)]
    ok, why = can_fast_export(sources_of(white_png, video_h), segs, settings_for(tmp_path, mode="auto"))
    assert not ok and "image clips" in why
    plan = build_plan(sources_of(white_png, video_h), segs, settings_for(tmp_path, mode="auto"),
                      temp_dir=str(tmp_path / "t"), video_encoder="libx264")
    assert plan.mode == "accurate"
    with pytest.raises(MediaError):
        build_plan(sources_of(white_png, video_h), segs, settings_for(tmp_path, mode="fast"),
                   temp_dir=str(tmp_path / "t"))


def test_plan_image_only_blur_reframe(tmp_path, blue_png):
    plan = build_plan(sources_of(blue_png), [iclip(blue_png, 0, 2, 0)],
                      settings_for(tmp_path, aspect="9:16", reframe="blur", resolution="720"),
                      temp_dir=str(tmp_path / "t"), video_encoder="libx264")
    assert (plan.width, plan.height) == (720, 1280)
    assert "gblur" in graph_of(plan)


# --------------------------------------------------------------------------- real export
def test_real_export_overlay_image(tmp_path, white_png, video_h):
    base = vclip(video_h, 0, 5, 0)
    ov = iclip(white_png, 0, 3, 1.0, layer=1, scale=0.5)         # stretched to 3 s: 1..4 s
    job = ExportJob(sources_of(white_png, video_h), [base, ov], settings_for(tmp_path, "ovl"),
                    temp_dir=str(tmp_path / "t"))
    res = run_job(job)
    assert res.ok, res.failed
    info = read_video(res.finished)
    assert (info.width, info.height) == (1280, 720)
    assert info.duration == pytest.approx(5.0, abs=0.1)
    assert stream_info(res.finished)["has_audio"]
    assert luma_at_pixel(res.finished, 2.5, 0.5, 0.5) > 220       # white image over the ramp
    assert luma_at_pixel(res.finished, 0.5, 0.5, 0.5) < 60        # before it starts
    assert 140 < luma_at_pixel(res.finished, 4.5, 0.5, 0.5) < 190 # after it ends: ramp again
    assert luma_at_pixel(res.finished, 2.5, 0.05, 0.5) < 130      # outside the image rectangle


def test_real_export_image_sequence(tmp_path, white_png, blue_png, video_h):
    segs = [iclip(white_png, 0, 2, 0), vclip(video_h, 3, 4.5, 2.0), iclip(blue_png, 0, 1, 3.5)]
    job = ExportJob(sources_of(white_png, blue_png, video_h), segs,
                    settings_for(tmp_path, "seq"), temp_dir=str(tmp_path / "t"))
    res = run_job(job)
    assert res.ok, res.failed
    info = read_video(res.finished)
    assert (info.width, info.height) == (400, 200)        # first clip's shape
    assert info.duration == pytest.approx(4.5, abs=0.1)
    assert luma_at_pixel(res.finished, 1.0, 0.5, 0.5) > 225       # white
    mid = luma_at_pixel(res.finished, 2.5, 0.5, 0.5)
    assert 115 < mid < 150                                        # video ramp at source 3.5 s
    assert luma_at_pixel(res.finished, 4.0, 0.5, 0.5) < 60        # blue
    streams = stream_info(res.finished)
    assert streams["has_audio"]
