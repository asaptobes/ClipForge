from clipforge.core.model import MediaSource, Timeline, IMAGE_DEFAULT_DURATION


def _img():
    return MediaSource(id="i", path="x.png", duration=IMAGE_DEFAULT_DURATION, width=100, height=100,
                       fps=30.0, has_audio=False, kind="image")


def test_left_edge_extends_image_and_keeps_end():
    src = _img()
    tl = Timeline({src.id: src})
    seg = tl.place_source(src, 0, 10.0)
    end = seg.timeline_end
    applied = tl.trim_start(seg.id, 6.0)
    assert abs(applied - 6.0) < 1e-6
    assert abs(seg.timeline_start - 6.0) < 1e-6 and abs(seg.timeline_end - end) < 1e-6
    tl.validate()


def test_left_extension_stops_at_previous_clip_and_zero():
    src = _img()
    tl = Timeline({src.id: src})
    a = tl.place_source(src, 0, 0.0)
    b = tl.place_source(src, 0, 8.0)
    assert abs(tl.trim_start(b.id, 0.0) - a.timeline_end) < 1e-6
    tl.add_track()
    c = tl.place_source(src, 1, 2.0)
    assert abs(tl.trim_start(c.id, -5.0) - 0.0) < 1e-6
