"""Phone remote: HTTP server security/behaviour (fake backend), job pipeline with the
download/export classes mocked, and one end-to-end run with a real export of a local file.
No network."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import time

import pytest
from PySide6.QtCore import QObject, QTimer, Signal

from clipforge.media import MediaError
from clipforge.media.downloader import VideoInfo
from clipforge.remote import auth, jobs
from clipforge.remote.requests import RequestError, parse_job_request
from clipforge.remote.server import RemoteServer, content_disposition, parse_range
from clipforge.settings import Settings

URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
TOKEN = auth.new_token()


# ------------------------------------------------------------------ fake backend
class FakeBackend:
    def __init__(self, tmp_path):
        self.root = tmp_path
        self.file = tmp_path / "clip.mp4"
        self.file.write_bytes(bytes(range(256)) * 40)            # 10240 bytes
        self.created = []
        self.cancelled = []

    def fetch_info(self, url):
        return {"url": url, "title": "T", "duration": 10.0, "site": "youtube"}

    def submit_job(self, req):
        self.created.append(req)
        return {"id": "a" * 12, "state": "queued"}

    def list_jobs(self):
        return [{"id": "a" * 12, "state": "done"}]

    def get_job(self, job_id):
        return {"id": job_id, "state": "done"} if job_id == "a" * 12 else None

    def cancel_job(self, job_id):
        self.cancelled.append(job_id)
        return "cancelling" if job_id == "a" * 12 else None

    def file_for(self, job_id):
        return (str(self.file), "my clip \u00e9.mp4") if job_id == "a" * 12 else None

    def status(self):
        return {"version": "x", "whisper_model": False, "gpu": False}


@pytest.fixture()
def server(tmp_path):
    backend = FakeBackend(tmp_path)
    srv = RemoteServer("127.0.0.1", 0, TOKEN, backend)
    srv.start()
    srv.backend = backend
    yield srv
    srv.stop()


def call(srv, method, path, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    hdrs = {"Host": host or f"127.0.0.1:{srv.port}"}
    hdrs.update(headers or {})
    data = body
    if isinstance(body, (dict, list)):
        data = json.dumps(body)
        hdrs.setdefault("Content-Type", "application/json")
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for k, v in hdrs.items():
        conn.putheader(k, v)
    if data is not None:
        conn.putheader("Content-Length", str(len(data)))
    conn.endheaders(data.encode() if isinstance(data, str) else data)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp, raw


AUTH = {"Authorization": f"Bearer {TOKEN}"}


def jcall(srv, method, path, body=None, headers=None, **kw):
    resp, raw = call(srv, method, path, body, headers if headers is not None else AUTH, **kw)
    try:
        return resp.status, json.loads(raw or b"null"), resp
    except ValueError:
        return resp.status, raw, resp


# ------------------------------------------------------------------------ auth
def test_api_requires_token(server):
    assert jcall(server, "GET", "/api/status", headers={})[0] == 401
    assert jcall(server, "GET", "/api/status", headers={"Authorization": "Bearer nope"})[0] == 401
    status, data, _ = jcall(server, "GET", "/api/status")
    assert status == 200 and data["version"] == "x"
    assert jcall(server, "GET", "/api/status", headers={"X-ClipForge-Token": TOKEN})[0] == 200


def test_query_token_not_accepted_on_api(server):
    assert jcall(server, "GET", f"/api/status?t={TOKEN}", headers={})[0] == 401


def test_page_token_sets_cookie_and_redirects(server):
    resp, _ = call(server, "GET", f"/?t={TOKEN}", headers={})
    assert resp.status == 302 and resp.getheader("Location") == "/"
    cookie = resp.getheader("Set-Cookie")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and TOKEN in cookie
    resp, body = call(server, "GET", "/", headers={"Cookie": f"cf_token={TOKEN}"})
    assert resp.status == 200 and b"ClipForge Remote" in body
    assert "Content-Security-Policy" in dict(resp.getheaders())
    # the cookie also authenticates API calls
    assert jcall(server, "GET", "/api/status", headers={"Cookie": f"cf_token={TOKEN}"})[0] == 200


def test_page_locked_without_or_with_wrong_token(server):
    assert call(server, "GET", "/", headers={})[0].status == 401
    assert call(server, "GET", "/?t=wrong", headers={})[0].status == 401


def test_token_compare_and_short_token():
    assert auth.token_ok(TOKEN, TOKEN)
    assert not auth.token_ok(TOKEN[:-1] + "x", TOKEN)
    assert not auth.token_ok("", TOKEN) and not auth.token_ok(None, TOKEN)
    assert not auth.token_ok("short", "short")                    # too short never matches
    assert len(auth.new_token()) >= 40 and auth.new_token() != auth.new_token()
    with pytest.raises(ValueError):
        RemoteServer("127.0.0.1", 0, "short", None)


def test_failed_auth_is_rate_limited(tmp_path):
    srv = RemoteServer("127.0.0.1", 0, TOKEN, FakeBackend(tmp_path),
                       limiter=auth.FailureLimiter(max_failures=3, window=60, lockout=60))
    srv.start()
    try:
        bad = {"Authorization": "Bearer wrong"}
        codes = [jcall(srv, "GET", "/api/status", headers=bad)[0] for _ in range(4)]
        assert codes[:3] == [401, 401, 401] and codes[3] == 429
        resp = jcall(srv, "GET", "/api/status")[2]                # even the right token waits
        assert resp.status == 429 and resp.getheader("Retry-After")
    finally:
        srv.stop()


def test_limiter_expires_and_success_resets():
    now = [0.0]
    lim = auth.FailureLimiter(max_failures=2, window=10, lockout=30, clock=lambda: now[0])
    lim.failure("c"); lim.failure("c")
    assert lim.blocked_for("c") > 0
    now[0] = 31
    assert lim.blocked_for("c") == 0
    lim.failure("c"); lim.success("c"); lim.failure("c")
    assert lim.blocked_for("c") == 0


# ------------------------------------------------------------------ host / origin
@pytest.mark.parametrize("host, ok", [
    ("localhost:{p}", True), ("127.0.0.1:{p}", True), ("[::1]:{p}", True),
    ("192.168.1.20:{p}", True), ("100.101.102.103:{p}", True), ("pc.tail1234.ts.net:{p}", True),
    ("evil.example.com:{p}", False), ("evil.example.com", False), ("127.0.0.1:1", False),
    ("localhost.evil.com:{p}", False),
])
def test_host_header_allow_list(server, host, ok):
    status, _, _ = jcall(server, "GET", "/api/status", host=host.format(p=server.port))
    assert (status == 200) is ok


def test_origin_must_match_host(server):
    good = {**AUTH, "Origin": f"http://127.0.0.1:{server.port}"}
    assert jcall(server, "GET", "/api/status", headers=good)[0] == 200
    evil = {**AUTH, "Origin": "http://evil.example.com"}
    assert jcall(server, "POST", "/api/info", {"url": URL}, evil)[0] == 403
    assert jcall(server, "GET", "/api/status", headers={**AUTH, "Origin": "null"})[0] == 403


def test_no_cors_headers_and_options_refused(server):
    status, _, resp = jcall(server, "OPTIONS", "/api/jobs")
    assert status in (401, 405)
    _, _, resp = jcall(server, "GET", "/api/status")
    assert not any(k.lower().startswith("access-control") for k, _ in resp.getheaders())


# ------------------------------------------------------------------ paths / bodies
@pytest.mark.parametrize("path", [
    "/api/files/../../etc/passwd", "/api/files/..%2f..%2fsecret", "/api/files/%2e%2e",
    "/api/files/" + "a" * 11, "/api/jobs/not-an-id", "/../clip.mp4", "/web/index.html",
    "/api/files/aaaaaaaaaaaa/extra", "/api/unknown",
])
def test_traversal_and_unknown_routes_rejected(server, path):
    status, _, _ = jcall(server, "GET", path)
    assert status == 404


def test_unknown_job_file_is_404(server):
    assert jcall(server, "GET", "/api/files/" + "b" * 12)[0] == 404


def test_body_cap_and_content_type(server):
    big = json.dumps({"url": "x" * 20000})
    assert jcall(server, "POST", "/api/info", big, {**AUTH, "Content-Type": "application/json"})[0] == 413
    assert jcall(server, "POST", "/api/info", "{}", {**AUTH, "Content-Type": "text/plain"})[0] == 415
    assert jcall(server, "POST", "/api/info", "{nope", {**AUTH, "Content-Type": "application/json"})[0] == 400
    assert jcall(server, "POST", "/api/info", "[1]", {**AUTH, "Content-Type": "application/json"})[0] == 400


def test_post_without_content_length_rejected(server):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    conn.putrequest("POST", "/api/info", skip_host=True)
    conn.putheader("Host", f"127.0.0.1:{server.port}")
    conn.putheader("Authorization", f"Bearer {TOKEN}")
    conn.putheader("Content-Type", "application/json")
    conn.endheaders()
    assert conn.getresponse().status == 411
    conn.close()


def test_info_rejects_unsupported_urls(server):
    for url in ("https://evil.example.com/watch?v=dQw4w9WgXcQ", "file:///c:/x.mp4", "", "javascript:1",
                "https://www.youtube.com/@channel"):
        status, data, _ = jcall(server, "POST", "/api/info", {"url": url})
        assert status == 400 and "error" in data
    status, data, _ = jcall(server, "POST", "/api/info", {"url": URL})
    assert status == 200 and data["title"] == "T"


def test_job_creation_validation(server):
    ok = {"url": URL, "aspect": "9:16", "reframe": "fill", "captions": False, "quality": "720"}
    status, data, _ = jcall(server, "POST", "/api/jobs", ok)
    assert status == 201 and data["id"] == "a" * 12
    assert server.backend.created[0].quality == "720"
    for bad in ({**ok, "aspect": "2:1"}, {**ok, "reframe": "x"}, {**ok, "captions": "yes"},
                {**ok, "quality": "ultra"}, {**ok, "start": "abc"}, {**ok, "start": 10, "end": 10.1},
                {**ok, "bogus": 1}, {**ok, "url": "https://evil.com/x"}, {**ok, "caption_style": "neon"},
                {**ok, "start": -5}):
        assert jcall(server, "POST", "/api/jobs", bad)[0] == 400, bad
    assert len(server.backend.created) == 1


def test_parse_job_request_times_and_defaults():
    req = parse_job_request({"url": URL, "start": "1:00", "end": 75, "trim_start": "0:02"})
    assert (req.start, req.end, req.trim_start) == (60.0, 75.0, 2.0)
    assert req.aspect == "9:16" and req.reframe == "fill" and req.captions is False
    assert req.url == URL
    with pytest.raises(RequestError):
        parse_job_request("nope")


def test_job_routes(server):
    assert jcall(server, "GET", "/api/jobs")[1]["jobs"][0]["state"] == "done"
    assert jcall(server, "GET", "/api/jobs/" + "a" * 12)[0] == 200
    assert jcall(server, "GET", "/api/jobs/" + "c" * 12)[0] == 404
    status, data, _ = jcall(server, "DELETE", "/api/jobs/" + "a" * 12)
    assert status == 200 and data["result"] == "cancelling"
    assert server.backend.cancelled == ["a" * 12]
    assert jcall(server, "DELETE", "/api/jobs/" + "c" * 12)[0] == 404
    assert jcall(server, "PUT", "/api/jobs")[0] == 405


# ------------------------------------------------------------------------ files
def test_file_full_range_and_headers(server):
    data = server.backend.file.read_bytes()
    resp, body = call(server, "GET", "/api/files/" + "a" * 12, headers=AUTH)
    assert resp.status == 200 and body == data
    assert resp.getheader("Accept-Ranges") == "bytes" and resp.getheader("Content-Type") == "video/mp4"
    disp = resp.getheader("Content-Disposition")
    assert disp.startswith("attachment") and "filename*=UTF-8''my%20clip%20%C3%A9.mp4" in disp
    resp, body = call(server, "GET", "/api/files/" + "a" * 12 + "?inline=1", headers=AUTH)
    assert resp.getheader("Content-Disposition").startswith("inline")


@pytest.mark.parametrize("rng, expect", [
    ("bytes=0-99", (0, 99)), ("bytes=100-", (100, 10239)), ("bytes=-50", (10190, 10239)),
    ("bytes=10000-99999", (10000, 10239)),
])
def test_file_range(server, rng, expect):
    data = server.backend.file.read_bytes()
    resp, body = call(server, "GET", "/api/files/" + "a" * 12, headers={**AUTH, "Range": rng})
    a, b = expect
    assert resp.status == 206 and body == data[a:b + 1]
    assert resp.getheader("Content-Range") == f"bytes {a}-{b}/{len(data)}"


def test_file_range_unsatisfiable_and_head(server):
    resp, _ = call(server, "GET", "/api/files/" + "a" * 12, headers={**AUTH, "Range": "bytes=99999-"})
    assert resp.status == 416 and resp.getheader("Content-Range") == "bytes */10240"
    resp, body = call(server, "HEAD", "/api/files/" + "a" * 12, headers=AUTH)
    assert resp.status == 200 and body == b"" and resp.getheader("Content-Length") == "10240"
    resp, body = call(server, "GET", "/api/files/" + "a" * 12, headers={**AUTH, "Range": "bytes=0-1,5-6"})
    assert resp.status == 200 and len(body) == 10240          # multi-range: whole file


def test_file_requires_auth(server):
    assert call(server, "GET", "/api/files/" + "a" * 12, headers={})[0].status == 401


def test_parse_range_unit():
    assert parse_range(None, 10) is None
    assert parse_range("bytes=2-4", 10) == (2, 4)
    assert parse_range("bytes=-3", 10) == (7, 9)
    assert parse_range("bytes=-0", 10) == "invalid"
    assert parse_range("bytes=5-2", 10) == "invalid"
    assert parse_range("bytes=abc-", 10) is None
    assert parse_range("items=1-2", 10) is None
    assert "filename=\"a_b.mp4\"" in content_disposition('a"b.mp4')


def test_static_icons_public_manifest_token_only_for_authed(server):
    assert call(server, "GET", "/icon-192.png", headers={})[0].status == 200
    resp, body = call(server, "GET", "/manifest.webmanifest", headers={})
    assert resp.status == 200 and json.loads(body)["start_url"] == "/" and TOKEN.encode() not in body
    resp, body = call(server, "GET", "/manifest.webmanifest", headers={"Cookie": f"cf_token={TOKEN}"})
    assert json.loads(body)["start_url"] == f"/?t={TOKEN}"


def test_logs_do_not_contain_token(server, caplog):
    caplog.set_level("INFO")
    call(server, "GET", f"/?t={TOKEN}", headers={})
    jcall(server, "GET", "/api/status")
    assert TOKEN not in caplog.text and "remote GET" in caplog.text


def test_stop_releases_port(tmp_path):
    srv = RemoteServer("127.0.0.1", 0, TOKEN, FakeBackend(tmp_path))
    srv.start()
    port = srv.port
    srv.stop()
    srv2 = RemoteServer("127.0.0.1", port, TOKEN, FakeBackend(tmp_path))
    srv2.start()
    srv2.stop()


# ------------------------------------------------------------- pipeline with mocks
class FakeMetadata(QObject):
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()
    fail_with = None

    def __init__(self, url, parent=None):
        super().__init__(parent)
        self.url = url

    def start(self):
        QTimer.singleShot(10, self._emit)

    def _emit(self):
        if FakeMetadata.fail_with:
            self.failed.emit(FakeMetadata.fail_with)
        else:
            self.finished.emit(VideoInfo(url=self.url, video_id="dQw4w9WgXcQ", title="Fake: title?",
                                         duration=6.0, site="youtube", heights=[1080, 720]))

    def cancel(self):
        self.cancelled.emit()


class FakeDownload(QObject):
    progress = Signal(float, str, str)
    stage = Signal(str)
    finished = Signal(str, object)
    failed = Signal(str)
    cancelled = Signal()
    source_file = None
    hold = False
    instances = []

    def __init__(self, info, quality, dest_dir, parent=None, *, section=None):
        super().__init__(parent)
        self.info, self.dest, self.section = info, dest_dir, section
        self._cancel = False
        FakeDownload.instances.append(self)

    def start(self):
        QTimer.singleShot(10, self._step1)

    def _step1(self):
        if self._cancel:
            return
        self.progress.emit(0.5, "1 MB/s", "0:03")
        if not FakeDownload.hold:
            QTimer.singleShot(10, self._done)

    def _done(self):
        os.makedirs(self.dest, exist_ok=True)
        out = os.path.join(self.dest, "dl.mp4")
        shutil.copy(FakeDownload.source_file, out)
        self.progress.emit(1.0, "", "")
        self.finished.emit(out, self.info)

    def cancel(self):
        self._cancel = True
        self.cancelled.emit()


class FakeExport(QObject):
    progress = Signal(float, str)
    finished = Signal(str)
    failed = Signal(str)
    cancelled = Signal()
    last = None
    fail_with = None

    def __init__(self, sources, segments, settings, *, temp_dir, captions=(), caption_style=None,
                 hidden_layers=(), parent=None):
        super().__init__(parent)
        self.sources, self.segments, self.settings = sources, segments, settings
        self.captions = captions
        FakeExport.last = self

    def start(self):
        QTimer.singleShot(10, self._go)

    def _go(self):
        if FakeExport.fail_with:
            self.failed.emit(FakeExport.fail_with)
            return
        self.progress.emit(0.5, "Encoding… 50%")
        path = os.path.join(self.settings.folder, self.settings.filename + ".mp4")
        os.makedirs(self.settings.folder, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(b"fakevideo")
        self.finished.emit(path)

    def cancel(self):
        self.cancelled.emit()


@pytest.fixture()
def service(tmp_path, video_h, qtbot, monkeypatch):
    s = Settings.load(tmp_path / "settings.json")
    s.temp_dir = str(tmp_path / "temp")
    s.remote_output_dir = str(tmp_path / "out")
    svc = jobs.RemoteService(s)
    FakeMetadata.fail_with = FakeExport.fail_with = None
    FakeDownload.hold = False
    FakeDownload.instances = []
    FakeDownload.source_file = video_h.path
    monkeypatch.setattr(jobs, "MetadataJob", FakeMetadata)
    monkeypatch.setattr(jobs, "DownloadJob", FakeDownload)
    monkeypatch.setattr(jobs, "ExportJob", FakeExport)
    svc.tmp = tmp_path
    yield svc
    svc.shutdown()


def wait_state(qtbot, svc, job_id, states, timeout=20000):
    qtbot.waitUntil(lambda: svc.get_job(job_id)["state"] in states, timeout=timeout)
    return svc.get_job(job_id)


def request(**kw):
    return parse_job_request({"url": URL, **kw})


def test_lifecycle_done_and_unique_names(service, qtbot):
    first = service.submit_job(request())
    assert first["state"] in ("queued", "running")
    job = wait_state(qtbot, service, first["id"], ("done", "failed"))
    assert job["state"] == "done" and job["progress"] == 1.0 and job["error"] == ""
    assert job["title"] == "Fake: title?" and job["filename"] == "Fake_ title_ 9x16.mp4"
    assert job["size"] == 9 and job["file_url"] == f"/api/files/{job['id']}"
    path, name = service.file_for(job["id"])
    assert os.path.dirname(path) == os.path.realpath(service.settings.remote_output_dir)
    es = FakeExport.last.settings
    assert (es.aspect, es.reframe, es.resolution, es.fps, es.captions) == ("9:16", "fill", "1080", "30", False)
    # same clip again: never overwrites
    second = service.submit_job(request())
    job2 = wait_state(qtbot, service, second["id"], ("done", "failed"))
    assert job2["filename"] == "Fake_ title_ 9x16 (2).mp4"
    assert not os.path.exists(os.path.join(service.settings.temp_dir, f"remote-{job['id']}"))


def test_jobs_run_one_at_a_time(service, qtbot):
    FakeDownload.hold = True
    a = service.submit_job(request())
    b = service.submit_job(request())
    qtbot.waitUntil(lambda: service.get_job(a["id"])["step"] == "download", timeout=5000)
    assert service.get_job(b["id"])["state"] == "queued"
    assert len(FakeDownload.instances) == 1
    FakeDownload.hold = False
    FakeDownload.instances[0]._done()
    wait_state(qtbot, service, a["id"], ("done",))
    wait_state(qtbot, service, b["id"], ("done",))


def test_section_and_trim_reach_the_job_classes(service, qtbot):
    j = service.submit_job(request(start="0:01", end="0:05", trim_start=0.5, trim_end=2.5,
                                   aspect="1:1", reframe="blur"))
    wait_state(qtbot, service, j["id"], ("done",))
    assert FakeDownload.instances[0].section == (1.0, 5.0)
    seg = FakeExport.last.segments[0]
    assert (seg.source_in, seg.source_out) == (0.5, 2.5)
    assert FakeExport.last.settings.reframe == "blur" and FakeExport.last.settings.aspect == "1:1"


def test_trim_outside_video_fails_clearly(service, qtbot):
    j = service.submit_job(request(trim_start=100, trim_end=120))
    job = wait_state(qtbot, service, j["id"], ("failed", "done"))
    assert job["state"] == "failed" and "outside the video" in job["error"]


def test_lookup_failure_and_export_failure_surface_short_message(service, qtbot):
    FakeMetadata.fail_with = "Video unavailable"
    j = service.submit_job(request())
    job = wait_state(qtbot, service, j["id"], ("failed",))
    assert job["error"] == "Video unavailable"
    FakeMetadata.fail_with = None
    FakeExport.fail_with = "The export failed."
    j = service.submit_job(request())
    assert wait_state(qtbot, service, j["id"], ("failed",))["error"] == "The export failed."
    assert os.listdir(service.settings.temp_dir) == [] or not any(
        n.startswith("remote-") for n in os.listdir(service.settings.temp_dir))


def test_cancel_running_and_queued(service, qtbot):
    FakeDownload.hold = True
    a = service.submit_job(request())
    b = service.submit_job(request())
    qtbot.waitUntil(lambda: service.get_job(a["id"])["step"] == "download", timeout=5000)
    assert service.cancel_job(b["id"]) == "cancelled"
    assert service.get_job(b["id"])["state"] == "cancelled"
    assert service.cancel_job(a["id"]) == "cancelling"
    assert wait_state(qtbot, service, a["id"], ("cancelled",))["state"] == "cancelled"
    assert service.cancel_job("0" * 12) is None
    assert service.cancel_job(a["id"]) == "removed" and service.get_job(a["id"]) is None
    FakeDownload.hold = False
    c = service.submit_job(request())                       # the queue still works afterwards
    wait_state(qtbot, service, c["id"], ("done",))


def test_captions_refused_without_model(service, monkeypatch):
    monkeypatch.setattr(jobs.transcribe, "is_available", lambda: True)
    monkeypatch.setattr(jobs.transcribe, "model_downloaded", lambda key: False)
    with pytest.raises(RequestError, match="speech model"):
        service.submit_job(request(captions=True))


def test_captions_pipeline_with_mocked_transcriber(service, qtbot, monkeypatch):
    from clipforge.core.captions import Word

    class FakeAudio(FakeExport):
        pass

    class FakeExtract(QObject):
        progress = Signal(float, str)
        finished = Signal(str)
        failed = Signal(str)
        cancelled = Signal()

        def __init__(self, sources, segments, dest, fmt=None, *, temp_dir, parent=None):
            super().__init__(parent)
            self.dest = dest

        def start(self):
            QTimer.singleShot(5, lambda: self.finished.emit(self.dest))

        def cancel(self):
            self.cancelled.emit()

    class FakeTranscribe(FakeExtract):
        finished = Signal(list)

        def __init__(self, path, model="small", language=None, device="auto", parent=None):
            QObject.__init__(self, parent)
            self.model = model

        def start(self):
            words = [Word(0.1, 0.4, "hello"), Word(0.5, 0.9, "there")]
            QTimer.singleShot(5, lambda: self.finished.emit(words))

    monkeypatch.setattr(jobs.transcribe, "is_available", lambda: True)
    monkeypatch.setattr(jobs.transcribe, "model_downloaded", lambda key: key == "base")
    monkeypatch.setattr(jobs.transcribe, "recommended_model", lambda: "base")
    monkeypatch.setattr(jobs, "ExtractAudioJob", FakeExtract)
    monkeypatch.setattr(jobs.transcribe, "TranscribeJob", FakeTranscribe)
    j = service.submit_job(request(captions=True, caption_style="boxed"))
    job = wait_state(qtbot, service, j["id"], ("done", "failed"))
    assert job["state"] == "done"
    assert FakeExport.last.settings.captions is True
    assert [c.text for c in FakeExport.last.captions] == ["hello there"]


def test_file_for_never_leaves_output_folder(service, qtbot, tmp_path):
    j = service.submit_job(request())
    job = wait_state(qtbot, service, j["id"], ("done",))
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    service.registry._jobs[job["id"]].path = str(outside)
    assert service.file_for(job["id"]) is None
    service.registry._jobs[job["id"]].path = os.path.join(service.settings.remote_output_dir, "..", "secret.txt")
    assert service.file_for(job["id"]) is None


def test_status_fields(service):
    st = service.status()
    assert st["app"] == "ClipForge" and "version" in st and isinstance(st["gpu"], bool)
    assert "whisper_model" in st and "captions_available" in st


def test_registry_trims_old_finished_jobs():
    reg = jobs.JobRegistry(max_jobs=3)
    ids = []
    for _ in range(6):
        rec = reg.create(request())
        reg.finish(rec.id, "done", path="x", filename="x")
        ids.append(rec.id)
        time.sleep(0.002)
    assert len(reg.views()) == 3 and reg.view(ids[0]) is None and reg.view(ids[-1])


# --------------------------------------------------------------------- end to end
def test_end_to_end_real_export_through_http(service, qtbot, monkeypatch, tmp_path):
    """Real server + real service + real ExportJob/probe; only the downloader is fake and
    serves a local synthetic file. 16:9 source -> 9:16 filled clip, fetched with Range."""
    monkeypatch.setattr(jobs, "ExportJob", __import__("clipforge.media.export", fromlist=["ExportJob"]).ExportJob)
    service.settings.hw_accel = "off"
    srv = RemoteServer("127.0.0.1", 0, TOKEN, service)
    srv.start()
    try:
        # the HTTP threads and this (Qt main) thread are different: run requests in a thread
        import concurrent.futures as cf
        pool = cf.ThreadPoolExecutor(1)

        def api(method, path, body=None, headers=AUTH):
            fut = pool.submit(call, srv, method, path, body, headers)
            qtbot.waitUntil(fut.done, timeout=60000)
            resp, raw = fut.result()
            return resp, raw

        resp, raw = api("POST", "/api/jobs", {"url": URL, "aspect": "9:16", "reframe": "fill",
                                              "quality": "720", "trim_start": 0.5, "trim_end": 3.5})
        assert resp.status == 201
        job_id = json.loads(raw)["id"]

        def state():
            return json.loads(api("GET", f"/api/jobs/{job_id}")[1])

        qtbot.waitUntil(lambda: state()["state"] in ("done", "failed"), timeout=120000)
        job = state()
        assert job["state"] == "done", job
        resp, body = api("GET", job["file_url"])
        assert resp.status == 200 and len(body) == job["size"] > 1000
        resp, part = api("GET", job["file_url"], headers={**AUTH, "Range": "bytes=0-99"})
        assert resp.status == 206 and part == body[:100]
        out = tmp_path / "e2e.mp4"
        out.write_bytes(body)
        from clipforge.media.probe import probe_source
        src = probe_source(str(out))
        assert (src.width, src.height) == (1080, 1920)
        assert src.duration == pytest.approx(3.0, abs=0.2) and src.has_audio
        pool.shutdown()
    finally:
        srv.stop()
