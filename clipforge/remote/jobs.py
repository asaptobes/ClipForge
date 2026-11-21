"""Job registry and the serial pipeline behind the phone remote.

One remote job is: download (optionally only a section) -> optional captions
(extract audio, transcribe) -> export. Every step reuses the app's own job classes
(:class:`DownloadJob`, :class:`ExtractAudioJob`, :class:`TranscribeJob`,
:class:`ExportJob`); no FFmpeg logic lives here.

Threading: the HTTP server calls the thread-safe methods of :class:`RemoteService` from
its worker threads. Anything that creates Qt job objects is marshalled onto the Qt main
thread with queued signals; job state lives in a lock-protected :class:`JobRegistry` that
the HTTP threads read.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any, Optional

from PySide6.QtCore import QObject, QTimer, Signal

from .. import __version__
from ..core.captions import CaptionLine, CaptionStyle, style_for_preset
from ..core.model import ExportSettings, MediaSource, Segment, new_id
from ..media import MediaError, ffmpeg, transcribe
from ..media.audio_extract import ExtractAudioJob
from ..media.downloader import SUPPORTED_SITES, DownloadJob, MetadataJob, VideoInfo, unique_path
from ..media.export import ExportJob, output_path_for, partial_path
from ..media.probe import probe_source
from ..settings import Settings
from ..workers import Task
from .requests import JobRequest, RequestError

log = logging.getLogger(__name__)

ACTIVE_STATES = ("queued", "running")
FINAL_STATES = ("done", "failed", "cancelled")
MAX_QUEUED = 20
MAX_JOBS_KEPT = 50
INFO_TIMEOUT = 45.0
INFO_CACHE_SECONDS = 600.0
MAX_INFO_AT_ONCE = 3
_MAX_THUMBNAIL_BYTES = 200_000


# ---------------------------------------------------------------------- registry
@dataclass
class JobRecord:
    id: str
    request: JobRequest
    model: str = ""
    state: str = "queued"                 # queued | running | done | failed | cancelled
    step: str = "queued"                  # queued | info | download | audio | transcribe | export | done
    step_label: str = "Waiting in the queue"
    progress: float = 0.0
    detail: str = ""
    error: str = ""
    warning: str = ""
    title: str = ""
    site: str = ""
    created: float = field(default_factory=time.time)
    finished_at: float = 0.0
    filename: str = ""
    size: int = 0
    path: str = ""

    def public(self) -> dict:
        req = self.request
        out: dict[str, Any] = {
            "id": self.id, "state": self.state, "step": self.step,
            "step_label": self.step_label, "progress": round(self.progress, 4),
            "detail": self.detail, "error": self.error, "warning": self.warning,
            "title": self.title, "site": self.site, "created": self.created,
            "finished_at": self.finished_at or None,
            "aspect": req.aspect, "captions": req.captions,
            "start": req.start, "end": req.end,
            "filename": self.filename, "size": self.size,
        }
        if self.state == "done":
            out["file_url"] = f"/api/files/{self.id}"
        return out


class JobRegistry:
    """Small thread-safe store of :class:`JobRecord`."""

    def __init__(self, max_jobs: int = MAX_JOBS_KEPT) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, JobRecord] = {}
        self._max = max_jobs

    def create(self, request: JobRequest, model: str = "") -> JobRecord:
        rec = JobRecord(id=uuid.uuid4().hex[:12], request=request, model=model)
        with self._lock:
            self._jobs[rec.id] = rec
            self._trim()
        return rec

    def _trim(self) -> None:
        finished = [j for j in self._jobs.values() if j.state in FINAL_STATES]
        extra = len(self._jobs) - self._max
        for rec in sorted(finished, key=lambda j: j.created)[:max(0, extra)]:
            del self._jobs[rec.id]

    def view(self, job_id: str) -> Optional[dict]:
        with self._lock:
            rec = self._jobs.get(job_id)
            return rec.public() if rec else None

    def views(self) -> list[dict]:
        with self._lock:
            recs = sorted(self._jobs.values(), key=lambda j: j.created, reverse=True)
            return [r.public() for r in recs]

    def request_of(self, job_id: str) -> Optional[tuple[JobRequest, str]]:
        with self._lock:
            rec = self._jobs.get(job_id)
            return (rec.request, rec.model) if rec else None

    def state_of(self, job_id: str) -> Optional[str]:
        with self._lock:
            rec = self._jobs.get(job_id)
            return rec.state if rec else None

    def update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None or rec.state in FINAL_STATES:
                return
            if "progress" in fields:                      # never goes backwards
                fields["progress"] = max(rec.progress, min(1.0, max(0.0, fields["progress"])))
            for key, value in fields.items():
                setattr(rec, key, value)

    def finish(self, job_id: str, state: str, **fields: Any) -> None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None or rec.state in FINAL_STATES:
                return
            for key, value in fields.items():
                setattr(rec, key, value)
            rec.state = state
            rec.finished_at = time.time()
            rec.detail = ""
            if state == "done":
                rec.progress, rec.step, rec.step_label = 1.0, "done", "Done"
            elif state == "cancelled":
                rec.step_label = "Cancelled"

    def cancel_if_queued(self, job_id: str) -> bool:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is not None and rec.state == "queued":
                self.finish(job_id, "cancelled")
                return True
            return False

    def remove(self, job_id: str) -> bool:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None or rec.state not in FINAL_STATES:
                return False
            del self._jobs[job_id]
            return True

    def file_of(self, job_id: str) -> Optional[tuple[str, str]]:
        """(path, download filename) of a finished job, else None."""
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None or rec.state != "done" or not rec.path:
                return None
            return rec.path, rec.filename


# ---------------------------------------------------------------------- helpers
def site_label(site: str) -> str:
    return SUPPORTED_SITES.get(site, site.title())


def pick_model() -> Optional[str]:
    """The speech model to use: the recommended one if downloaded, else any downloaded."""
    try:
        wanted = transcribe.recommended_model()
    except Exception:  # noqa: BLE001
        wanted = "base"
    for key in (wanted, "small", "base", "tiny", "medium"):
        if transcribe.model_downloaded(key):
            return key
    return None


def captions_ready() -> tuple[bool, str]:
    """(usable, reason when not)."""
    if not transcribe.is_available():
        return False, "The caption engine isn't available in this copy of ClipForge."
    if pick_model() is None:
        return False, ("Captions need a speech model. Open ClipForge on the PC, choose "
                       "Captions and download one first.")
    return True, ""


def info_to_dict(info: VideoInfo) -> dict:
    thumb = ""
    if info.thumbnail_jpeg and len(info.thumbnail_jpeg) <= _MAX_THUMBNAIL_BYTES:
        thumb = "data:image/jpeg;base64," + base64.b64encode(info.thumbnail_jpeg).decode("ascii")
    return {"url": info.url, "title": info.title, "duration": float(info.duration or 0),
            "site": info.site, "site_label": site_label(info.site), "uploader": info.uploader,
            "is_live": bool(info.is_live), "is_short": bool(info.is_short),
            "qualities": info.available_qualities(), "thumbnail": thumb}


_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def output_stem(title: str, aspect: str) -> str:
    base = _BAD_NAME.sub("_", re.sub(r"\s+", " ", title or "").strip()).strip(" .")[:80].strip(" .")
    tag = aspect.replace(":", "x") if aspect != "source" else "original"
    return f"{base or 'clip'} {tag}"


def free_output_path(settings: ExportSettings) -> str:
    """``output_path_for`` made unique (never overwrites a file or a leftover partial)."""
    path = output_path_for(settings)
    root, ext = os.path.splitext(path)
    cand, n = path, 2
    while os.path.exists(cand) or os.path.exists(partial_path(cand)):
        cand = f"{root} ({n}){ext}"
        n += 1
    return cand


def export_settings_for(req: JobRequest, folder: str, title: str, codec: str,
                        hw_accel: str, with_captions: bool) -> ExportSettings:
    es = ExportSettings(
        filename=output_stem(title, req.aspect), folder=folder, container="mp4", codec=codec,
        resolution="1080" if req.aspect != "source" else "source",
        fps="30" if req.aspect in ("9:16", "4:5", "1:1") else "source",
        quality="high", audio=True, hw_accel=hw_accel, mode="auto", scope="timeline",
        aspect=req.aspect, reframe=req.reframe, captions=with_captions, preset="custom")
    final = free_output_path(es)
    es.filename = os.path.splitext(os.path.basename(final))[0]
    return es


# ------------------------------------------------------------------- pipeline run
class _Run(QObject):
    """One job's pipeline. Lives on the Qt main thread; its collaborators run their own
    worker threads and reach it through queued signals."""

    finished = Signal(str)                 # job id, whatever the outcome

    def __init__(self, service: "RemoteService", job_id: str, req: JobRequest, model: str) -> None:
        super().__init__(service)
        self._svc = service
        self._id = job_id
        self._req = req
        self._model = model
        self._reg = service.registry
        self._job: Optional[QObject] = None
        self._task: Optional[Task] = None
        self._stage = ""
        self._cancelled = False
        self._ended = False
        self._work = ""
        self._info: Optional[VideoInfo] = None
        self._source: Optional[MediaSource] = None
        self._segment: Optional[Segment] = None
        self._lines: list[CaptionLine] = []
        self._style: Optional[CaptionStyle] = None
        self._captions = req.captions
        self._export_path = ""

    # ------------------------------------------------------------- bookkeeping
    def _weights(self) -> dict[str, tuple[float, float]]:
        if self._captions:
            return {"info": (0.0, 0.0), "download": (0.0, 0.35), "probe": (0.35, 0.35),
                    "audio": (0.35, 0.38), "transcribe": (0.38, 0.58), "export": (0.58, 1.0)}
        return {"info": (0.0, 0.0), "download": (0.0, 0.45), "probe": (0.45, 0.45),
                "export": (0.45, 1.0)}

    def _set(self, step: str, label: str, fraction: float = 0.0, detail: str = "") -> None:
        self._stage = step
        lo, hi = self._weights().get(step, (0.0, 0.0))
        self._reg.update(self._id, state="running", step=step, step_label=label,
                         progress=lo + (hi - lo) * min(1.0, max(0.0, fraction)), detail=detail)

    def _frac(self, step: str, fraction: float, detail: str = "") -> None:
        lo, hi = self._weights().get(step, (0.0, 0.0))
        fields: dict[str, Any] = {"detail": detail}
        if fraction is not None and fraction >= 0:
            fields["progress"] = lo + (hi - lo) * min(1.0, fraction)
        self._reg.update(self._id, **fields)

    def _attach(self, job: QObject, step: str) -> None:
        self._job = job
        job.finished.connect(self._on_finished)
        job.failed.connect(self._on_failed)
        job.cancelled.connect(self._on_cancelled)
        if step == "download":
            job.progress.connect(self._on_download_progress)
            job.stage.connect(self._on_download_stage)
        elif step != "info":
            job.progress.connect(self._on_progress)

    def _drop_job(self) -> None:
        job, self._job = self._job, None
        if job is not None:
            for signal in ("finished", "failed", "cancelled", "progress", "stage"):
                try:
                    getattr(job, signal).disconnect(self)
                except (RuntimeError, TypeError, AttributeError):
                    pass
            try:
                job.deleteLater()
            except RuntimeError:
                pass

    def cancel(self) -> None:
        self._cancelled = True
        if self._job is not None:
            try:
                self._job.cancel()
            except Exception:  # noqa: BLE001
                log.exception("Cancel failed")
        elif self._task is not None:
            self._task.cancel()

    # ------------------------------------------------------------------ steps
    def start(self) -> None:
        try:
            self._work = os.path.join(str(self._svc.settings.temp_path()),
                                      f"remote-{self._id}")
            os.makedirs(self._work, exist_ok=True)
            self._set("info", "Reading the link…")
            cached = self._svc.cached_info(self._req.url)
            if cached is not None:
                self._start_download(cached)
                return
            job = MetadataJob(self._req.url, parent=self)
            self._attach(job, "info")
            job.start()
        except Exception as exc:  # noqa: BLE001
            log.exception("Remote job could not start")
            self._end("failed", self._short(exc))

    @staticmethod
    def _short(exc: BaseException) -> str:
        return str(exc) if isinstance(exc, MediaError) and str(exc) else \
            "Something went wrong on the PC. Details are in the ClipForge log."

    def _section(self, info: VideoInfo) -> Optional[tuple[float, float]]:
        req = self._req
        if req.start is None and req.end is None:
            return None
        duration = float(info.duration or 0)
        start = req.start or 0.0
        end = req.end if req.end is not None else duration
        if end <= 0:
            raise MediaError("This video's length is unknown, so give both a start and an end time.")
        return start, end

    def _start_download(self, info: VideoInfo) -> None:
        self._info = info
        self._reg.update(self._id, title=info.title, site=info.site)
        if info.is_live:
            self._end("failed", "Live streams can't be downloaded; wait until the VOD is available.")
            return
        try:
            section = self._section(info)
            job = DownloadJob(info, self._req.quality, os.path.join(self._work, "dl"),
                              parent=self, section=section)
        except (ValueError, MediaError) as exc:
            self._end("failed", str(exc) or "The section is not valid.")
            return
        self._set("download", "Downloading the section…" if section else "Downloading…")
        self._attach(job, "download")
        job.start()

    def _start_probe(self, path: str) -> None:
        info = self._info
        self._set("probe", "Checking the file…")
        url, title = (info.url, info.title) if info else (None, None)
        task = Task(lambda cancel, progress: probe_source(path, source_url=url, title=title),
                    name="remote-probe")
        self._task = task
        task.signals.result.connect(self._on_probed)
        task.signals.failed.connect(self._on_task_failed)
        task.signals.cancelled.connect(self._on_cancelled)
        task.start()

    def _build_segment(self, source: MediaSource) -> Segment:
        req = self._req
        tin = req.trim_start or 0.0
        tout = min(req.trim_end if req.trim_end is not None else source.duration,
                   source.duration)
        if tout - tin < 0.2:
            raise MediaError("The trim range is outside the video. The downloaded clip is "
                             f"{source.duration:.1f} s long.")
        return Segment(new_id(), source.id, float(tin), float(tout), 0.0)

    def _on_probed(self, source: MediaSource) -> None:
        self._task = None
        if self._cancelled:
            self._end("cancelled")
            return
        try:
            if not source.has_video:
                raise MediaError("That link has no video.")
            self._source = source
            self._segment = self._build_segment(source)
            if self._captions and not source.has_audio:
                self._captions = False
                self._reg.update(self._id, warning="This video has no sound, so captions were skipped.")
            if self._captions:
                self._start_audio()
            else:
                self._start_export()
        except MediaError as exc:
            self._end("failed", str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("Remote job failed after probing")
            self._end("failed", self._short(exc))

    def _start_audio(self) -> None:
        assert self._source is not None and self._segment is not None
        wav = os.path.join(self._work, "captions.wav")
        self._set("audio", "Preparing the sound for captions…")
        job = ExtractAudioJob({self._source.id: self._source}, [self._segment], wav, "wav",
                              temp_dir=self._work, parent=self)
        self._attach(job, "audio")
        job.start()

    def _start_transcribe(self, wav: str) -> None:
        self._set("transcribe", "Writing captions…")
        job = transcribe.TranscribeJob(wav, model=self._model, language=None, device="auto",
                                       parent=self)
        self._attach(job, "transcribe")
        job.start()

    def _apply_words(self, words: list) -> None:
        style = style_for_preset(self._req.caption_style)
        self._style = style
        lines: list[CaptionLine] = []
        if words:
            try:
                lines = transcribe.words_to_lines(list(words), style.words_per_line)
            except Exception:  # noqa: BLE001
                log.exception("words_to_lines failed")
        if not lines:
            self._captions = False
            self._reg.update(self._id, warning="No speech was found, so the clip has no captions.")
        self._lines = lines
        self._start_export()

    def _start_export(self) -> None:
        assert self._source is not None and self._segment is not None
        s = self._svc.settings
        folder = str(s.remote_output_path())
        title = (self._info.title if self._info else "") or self._source.title
        es = export_settings_for(self._req, folder, title, s.export_codec, s.hw_accel,
                                 bool(self._lines))
        self._export_path = output_path_for(es)
        self._set("export", "Exporting…")
        job = ExportJob({self._source.id: self._source}, [self._segment], es,
                        temp_dir=self._work, captions=self._lines if self._lines else (),
                        caption_style=self._style if self._lines else None, parent=self)
        self._attach(job, "export")
        job.start()

    # ---------------------------------------------------------------- signals
    def _on_download_progress(self, fraction: float, speed: str, eta: str) -> None:
        if self.sender() is not self._job:
            return
        detail = "  ·  ".join(t for t in (speed, f"{eta} left" if eta else "") if t)
        self._frac("download", fraction, detail)

    def _on_download_stage(self, text: str) -> None:
        if self.sender() is not self._job:
            return
        if text and text not in ("Done", "Cancelled"):
            self._reg.update(self._id, step_label=text)

    def _on_progress(self, fraction: float, text: str = "") -> None:
        if self.sender() is not self._job:
            return
        self._frac(self._stage, fraction, text if self._stage == "export" else "")

    def _on_finished(self, *args: Any) -> None:
        if self.sender() is not self._job:
            return
        stage = self._stage
        self._drop_job()
        if self._cancelled:
            self._end("cancelled")
            return
        try:
            if stage == "info":
                self._svc.remember_info(args[0])
                self._start_download(args[0])
            elif stage == "download":
                self._start_probe(str(args[0]))
            elif stage == "audio":
                self._start_transcribe(str(args[0]))
            elif stage == "transcribe":
                self._apply_words(list(args[0]) if args and args[0] else [])
            elif stage == "export":
                self._finish_export(str(args[0]))
        except MediaError as exc:
            self._end("failed", str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("Remote job step %s failed", stage)
            self._end("failed", self._short(exc))

    def _finish_export(self, path: str) -> None:
        try:
            size = os.path.getsize(path)
        except OSError:
            raise MediaError("The finished clip could not be found on the PC.") from None
        self._end("done", path=path, filename=os.path.basename(path), size=size)

    def _on_failed(self, message: str) -> None:
        if self.sender() is not self._job:
            return
        self._drop_job()
        self._end("cancelled" if self._cancelled else "failed", message or "The job failed.")

    def _on_task_failed(self, message: str) -> None:
        self._task = None
        self._end("cancelled" if self._cancelled else "failed", message or "The job failed.")

    def _on_cancelled(self) -> None:
        if self._job is not None and self.sender() is not self._job:
            return
        self._drop_job()
        self._task = None
        self._end("cancelled")

    def _end(self, state: str, error: str = "", **fields: Any) -> None:
        if self._ended:
            return
        self._ended = True
        self._drop_job()
        shutil.rmtree(self._work, ignore_errors=True)
        if state == "failed":
            log.warning("Remote job %s failed: %s", self._id, error)
            fields["error"] = error
        self._reg.finish(self._id, state, **fields)
        self.finished.emit(self._id)


class _InfoWaiter(QObject):
    """Runs one :class:`MetadataJob` on the main thread and completes a Future."""

    def __init__(self, service: "RemoteService", url: str, future: Future) -> None:
        super().__init__(service)
        self._svc = service
        self._future = future
        self._job = MetadataJob(url, parent=self)
        self._job.finished.connect(self._ok)
        self._job.failed.connect(self._fail)
        self._job.cancelled.connect(lambda: self._fail("Timed out reading that link."))
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._job.cancel)
        self._timer.start(int(INFO_TIMEOUT * 1000))
        self._job.start()

    def _ok(self, info: VideoInfo) -> None:
        self._svc.remember_info(info)
        if not self._future.done():
            self._future.set_result(info)
        self.deleteLater()

    def _fail(self, message: str) -> None:
        if not self._future.done():
            self._future.set_exception(MediaError(message or "That link could not be read."))
        self.deleteLater()


# ------------------------------------------------------------------------ service
class RemoteService(QObject):
    """What the HTTP server talks to (see ``server.Backend``)."""

    _enqueue = Signal(str)
    _cancel_job = Signal(str)
    _info_request = Signal(str, object)

    def __init__(self, settings: Settings, parent: Optional[QObject] = None,
                 registry: Optional[JobRegistry] = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.registry = registry or JobRegistry()
        self._queue: list[str] = []
        self._current: Optional[_Run] = None
        self._info_cache: dict[str, tuple[float, VideoInfo]] = {}
        self._info_lock = threading.Lock()
        self._info_busy = threading.BoundedSemaphore(MAX_INFO_AT_ONCE)
        self._gpu: Optional[dict] = None
        self._enqueue.connect(self._on_enqueue)
        self._cancel_job.connect(self._on_cancel)
        self._info_request.connect(self._on_info_request)

    # ------------------------------------------------- thread-safe (HTTP threads)
    def cached_info(self, url: str) -> Optional[VideoInfo]:
        with self._info_lock:
            hit = self._info_cache.get(url)
            if hit and time.monotonic() - hit[0] < INFO_CACHE_SECONDS:
                return hit[1]
            self._info_cache.pop(url, None)
            return None

    def remember_info(self, info: VideoInfo) -> None:
        with self._info_lock:
            if len(self._info_cache) > 32:
                self._info_cache.clear()
            self._info_cache[info.url] = (time.monotonic(), info)

    def fetch_info(self, url: str) -> dict:
        """Title/duration/site of a (validated) URL. Raises ``MediaError``/``RequestError``."""
        cached = self.cached_info(url)
        if cached is not None:
            return info_to_dict(cached)
        if not self._info_busy.acquire(blocking=False):
            raise RequestError("Too many link lookups at once; try again in a moment.")
        try:
            future: Future = Future()
            self._info_request.emit(url, future)
            try:
                info = future.result(timeout=INFO_TIMEOUT + 15)
            except FutureTimeout:
                raise MediaError("Timed out reading that link.") from None
        finally:
            self._info_busy.release()
        if info.is_live:
            raise MediaError("Live streams can't be downloaded; wait until the VOD is available.")
        return info_to_dict(info)

    def submit_job(self, req: JobRequest) -> dict:
        model = ""
        if req.captions:
            ok, why = captions_ready()
            if not ok:
                raise RequestError(why)
            model = pick_model() or ""
        queued = sum(1 for j in self.registry.views() if j["state"] in ACTIVE_STATES)
        if queued > MAX_QUEUED:
            raise RequestError("The queue is full; wait for a job to finish or cancel one.")
        try:
            self.settings.remote_output_path()
        except OSError:
            raise RequestError("The PC can't write to the remote output folder.") from None
        rec = self.registry.create(req, model)
        self._enqueue.emit(rec.id)
        return rec.public()

    def list_jobs(self) -> list[dict]:
        return self.registry.views()

    def get_job(self, job_id: str) -> Optional[dict]:
        return self.registry.view(job_id)

    def cancel_job(self, job_id: str) -> Optional[str]:
        """Cancel (queued/running) or dismiss (finished) a job. Returns what happened:
        "cancelled", "cancelling", "removed" or None if there is no such job."""
        state = self.registry.state_of(job_id)
        if state is None:
            return None
        if state in FINAL_STATES:
            self.registry.remove(job_id)
            return "removed"
        if self.registry.cancel_if_queued(job_id):
            return "cancelled"
        self._cancel_job.emit(job_id)
        return "cancelling"

    def file_for(self, job_id: str) -> Optional[tuple[str, str]]:
        """(absolute path, filename) of a finished clip, only if it lies in the output folder."""
        found = self.registry.file_of(job_id)
        if found is None:
            return None
        path, name = found
        try:
            root = os.path.realpath(str(self.settings.remote_output_dir))
            real = os.path.realpath(path)
            if os.path.commonpath([root, real]) != root or not os.path.isfile(real):
                return None
        except (ValueError, OSError):
            return None
        return real, name

    def status(self) -> dict:
        ready, why = captions_ready()
        keys = [k for k in transcribe.MODELS if transcribe.model_downloaded(k)]
        if self._gpu is None:
            self._gpu = self._probe_gpu()
        return {"app": "ClipForge", "version": __version__,
                "whisper_model": bool(keys), "whisper_models": keys,
                "captions_available": ready, "captions_note": "" if ready else why,
                "gpu": self._gpu["encode"] or self._gpu["transcribe"], "gpu_detail": self._gpu,
                "output_dir_name": os.path.basename(os.path.normpath(
                    self.settings.remote_output_dir)) or "",
                "sites": site_names(),
                "active_jobs": sum(1 for j in self.registry.views()
                                   if j["state"] in ACTIVE_STATES)}

    @staticmethod
    def _probe_gpu() -> dict:
        encoder, usable = "", False
        try:
            encoder = ffmpeg.pick_video_encoder("h264", "auto")
            usable = ffmpeg.is_hardware_encoder(encoder)
        except Exception:  # noqa: BLE001
            log.warning("Hardware encoder probe failed", exc_info=True)
        try:
            gpu = transcribe.gpu_status().usable
        except Exception:  # noqa: BLE001
            gpu = False
        return {"encode": bool(usable), "encoder": encoder, "transcribe": bool(gpu)}

    # ------------------------------------------------------ main thread (slots)
    def _on_info_request(self, url: str, future: Future) -> None:
        try:
            _InfoWaiter(self, url, future)
        except Exception:  # noqa: BLE001
            log.exception("Link lookup could not start")
            if not future.done():
                future.set_exception(MediaError("That link could not be read."))

    def _on_enqueue(self, job_id: str) -> None:
        self._queue.append(job_id)
        self._pump()

    def _on_cancel(self, job_id: str) -> None:
        if self._current is not None and self._current._id == job_id:
            self._current.cancel()
        elif job_id in self._queue:
            self._queue.remove(job_id)
            self.registry.finish(job_id, "cancelled")

    def _pump(self) -> None:
        while self._current is None and self._queue:
            job_id = self._queue.pop(0)
            if self.registry.state_of(job_id) != "queued":
                continue
            found = self.registry.request_of(job_id)
            if found is None:
                continue
            run = _Run(self, job_id, found[0], found[1])
            run.finished.connect(self._on_run_finished)
            self._current = run
            run.start()

    def _on_run_finished(self, _job_id: str) -> None:
        run, self._current = self._current, None
        if run is not None:
            run.deleteLater()
        QTimer.singleShot(0, self._pump)

    def shutdown(self) -> None:
        """Cancel everything (main thread). Called when the remote is switched off."""
        for job_id in list(self._queue):
            self.registry.finish(job_id, "cancelled")
        self._queue.clear()
        if self._current is not None:
            self._current.cancel()


def site_names() -> list[str]:
    return [site_label(k) for k in SUPPORTED_SITES]
