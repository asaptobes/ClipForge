"""Decoded still pictures for the preview, loaded off the GUI thread.

A still-image clip never uses a media player: the preview paints a ``QImage`` of the picture.
:class:`ImageStore` decodes each source once (capped to :data:`MAX_EDGE` pixels on its long
side, EXIF rotation applied) on the global thread pool and keeps a few of them in an LRU
cache, so scrubbing across image clips is instant once the picture is in.
"""

from __future__ import annotations

import logging
import os
from collections import OrderedDict
from typing import Optional

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtGui import QImage, QImageReader

from ..core.model import MediaSource
from ..workers import Task

log = logging.getLogger(__name__)

#: Longest side, in pixels, a picture is kept at (the viewport scales it down anyway).
MAX_EDGE = 2560
CACHE_SIZE = 12


def _file_stamp(path: str) -> tuple[int, int]:
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime_ns
    except OSError:
        return -1, -1


def load_image(path: str, max_edge: int = MAX_EDGE) -> Optional[QImage]:
    """Decode ``path`` into a premultiplied ARGB image no larger than ``max_edge``.
    Safe on any thread; ``None`` when the file cannot be decoded."""
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and max(size.width(), size.height()) > max_edge:
        reader.setScaledSize(size.scaled(QSize(max_edge, max_edge),
                                         Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    if image.isNull():
        image = _load_with_av(path, max_edge)
    if image is None or image.isNull():
        return None
    if max(image.width(), image.height()) > max_edge:
        image = image.scaled(max_edge, max_edge, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
    return image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)


def _load_with_av(path: str, max_edge: int) -> Optional[QImage]:
    """Fallback for formats Qt has no plugin for (PyAV / FFmpeg decodes them)."""
    try:
        import av
        with av.open(path) as container:
            stream = next((s for s in container.streams if s.type == "video"), None)
            if stream is None:
                return None
            for frame in container.decode(stream):
                w, h = frame.width, frame.height
                if w <= 0 or h <= 0:
                    return None
                k = min(1.0, max_edge / max(w, h))
                arr = frame.reformat(width=max(2, int(w * k)), height=max(2, int(h * k)),
                                     format="rgb24").to_ndarray()
                h2, w2, _ = arr.shape
                return QImage(arr.tobytes(), w2, h2, w2 * 3, QImage.Format.Format_RGB888).copy()
    except Exception as exc:  # noqa: BLE001 - a picture that cannot be read is just "failed"
        log.debug("PyAV could not decode %s: %s", path, exc)
    return None


class ImageStore(QObject):
    """Asynchronous picture cache. ``get`` never blocks: it returns the cached picture or
    ``None`` and emits :attr:`loaded` (source id) once the decode finished or failed."""

    loaded = Signal(str)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._cache: "OrderedDict[tuple, QImage]" = OrderedDict()
        self._failed: set[tuple] = set()
        self._pending: dict[tuple, Task] = {}
        self._closed = False

    @staticmethod
    def _key(source: MediaSource) -> tuple:
        return (source.id, source.path, *_file_stamp(source.path))

    def get(self, source: MediaSource) -> Optional[QImage]:
        key = self._key(source)
        image = self._cache.get(key)
        if image is not None:
            self._cache.move_to_end(key)
            return image
        if self._closed or key in self._failed or key in self._pending or key[2] < 0:
            return None
        task = Task(lambda cancel, progress, p=source.path: load_image(p), name="image-load")
        task.signals.result.connect(lambda img, k=key, sid=source.id: self._done(k, sid, img))
        task.signals.failed.connect(lambda _m, k=key, sid=source.id: self._done(k, sid, None))
        self._pending[key] = task
        task.start()
        return None

    def failed(self, source: MediaSource) -> bool:
        """True when the picture was tried and cannot be decoded (or the file is gone)."""
        key = self._key(source)
        return key in self._failed or key[2] < 0

    def ready(self, source: MediaSource) -> bool:
        return self._key(source) in self._cache

    def _done(self, key: tuple, source_id: str, image: object) -> None:
        if self._pending.pop(key, None) is None or self._closed:   # cleared meanwhile
            return
        if isinstance(image, QImage) and not image.isNull():
            self._cache[key] = image
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_SIZE:
                self._cache.popitem(last=False)
        else:
            self._failed.add(key)
        self.loaded.emit(source_id)

    def clear(self) -> None:
        """Forget every picture (project reset); loads still in flight are ignored."""
        for task in self._pending.values():
            task.cancel()
        self._pending.clear()
        self._cache.clear()
        self._failed.clear()

    def shutdown(self) -> None:
        self._closed = True
        self.clear()
