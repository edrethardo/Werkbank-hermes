"""WB-1574: videos from the Werkbank board — announced, sent in raw pieces, assembled and checked.

``POST …/uploads/begin {name, size, type}`` → an upload id and the piece size; ``PUT
…/uploads/{id}/chunks/{index}`` (raw bytes, exactly one piece) any order, any number of times;
``POST …/uploads/{id}/finish`` checks that every piece is there, the size and the ``ftyp`` box, and
makes it an ordinary upload a message can name. ``DELETE …/uploads/{id}`` takes a half one back.

The plugin server runs with ``werkbank_testkit.FakeHost``; files land under ``tmp_path/cache``.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import stat
import time
from pathlib import Path

import pytest

from werkbank_testkit import FakeHost, KEY_SESSION, SID, call, running_server, session_path

PIECE = 1024
MP4_HEAD = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41"
MOV_HEAD = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  "


def _video(head: bytes, size: int) -> bytes:
    body = os.urandom(size - len(head))
    return head + body


@pytest.fixture
def small_pieces(monkeypatch):
    from plugins.platforms.werkbank import uploads
    monkeypatch.setattr(uploads, "CHUNK", PIECE)
    return uploads


@pytest.fixture
def srv(tmp_path, small_pieces):
    host = FakeHost()
    s = running_server(tmp_path, host)
    call(s.port, "GET", f"/v1/resolve?session_id={SID}", s.key)
    yield s
    s.server.stop()


def _begin(s, name="clip.mp4", size=3 * PIECE + 100, typ="video/mp4", key=None):
    return call(s.port, "POST", session_path("uploads", "begin", **({"key": key} if key else {})), s.key,
                {"name": name, "size": size, "type": typ})


def _put(s, upload_id, index, data, key=None, length=None, ctype="application/octet-stream"):
    conn = http.client.HTTPConnection("127.0.0.1", s.port, timeout=5)
    headers = {"Authorization": "Bearer " + s.key, "Content-Type": ctype,
               "Content-Length": str(len(data) if length is None else length)}
    try:
        conn.putrequest("PUT", session_path("uploads", upload_id, "chunks", str(index),
                                            **({"key": key} if key else {})))
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        if data:
            conn.send(data)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else {})
    finally:
        conn.close()


def _finish(s, upload_id, key=None):
    return call(s.port, "POST", session_path("uploads", upload_id, "finish", **({"key": key} if key else {})),
                s.key, {})


def _pieces(data):
    return [data[i:i + PIECE] for i in range(0, len(data), PIECE)]


def _send_all(s, upload_id, data, order=None):
    parts = _pieces(data)
    for i in (order or range(len(parts))):
        status, answer = _put(s, upload_id, i, parts[i])
        assert status == 200, answer


def _documents(tmp_path):
    folder = tmp_path / "cache" / "documents"
    return sorted(folder.iterdir()) if folder.is_dir() else []


def test_a_video_in_pieces_arrives_byte_identical_and_reaches_the_turn(srv, tmp_path):
    data = _video(MP4_HEAD, 3 * PIECE + 100)
    status, begun = _begin(srv, "IMG_0042.MOV", len(data), "video/quicktime")
    assert status == 200, begun
    assert begun["chunk_size"] == PIECE and begun["chunks"] == 4 and begun["upload_id"].startswith("up_")
    up = begun["upload_id"]
    parts = _pieces(data)
    for i in (2, 0, 3, 1, 1):                                   # any order; a repeat changes nothing
        status, answer = _put(srv, up, i, parts[i])
        assert status == 200, answer
    assert answer["received"] == 4 and answer["chunks"] == 4
    status, done = _finish(srv, up)
    assert status == 200, done
    # the bytes decide: an isom brand is an MP4 whatever the name said
    assert (done["kind"], done["type"], done["name"], done["size"]) == ("document", "video/mp4", "IMG_0042.mp4",
                                                                         len(data))
    path = Path(srv.uploads.file(KEY_SESSION, up)[0])
    assert path.read_bytes() == data
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.parent == tmp_path / "cache" / "documents"
    assert [p.name for p in _documents(tmp_path)] == [path.name]          # no piece file left over
    status, answer = call(srv.port, "POST", session_path("messages"), srv.key,
                          {"text": "schau", "client_message_id": "wb-v1", "attachments": [up]})
    assert (status, answer) == (200, {"accepted": True})
    assert srv.host.media[-1] == [(str(path), "video/mp4")]


def test_a_quicktime_brand_stays_a_mov(srv):
    data = _video(MOV_HEAD, PIECE + 1)
    up = _begin(srv, "film.mov", len(data), "video/quicktime")[1]["upload_id"]
    _send_all(srv, up, data)
    status, done = _finish(srv, up)
    assert status == 200, done
    assert (done["type"], done["name"]) == ("video/quicktime", "film.mov")


def test_finish_waits_for_every_piece(srv):
    data = _video(MP4_HEAD, 3 * PIECE)
    up = _begin(srv, size=len(data))[1]["upload_id"]
    parts = _pieces(data)
    _put(srv, up, 0, parts[0])
    _put(srv, up, 2, parts[2])
    status, answer = _finish(srv, up)
    assert status == 409 and answer["fehlend"] == [1]
    assert _put(srv, up, 1, parts[1])[0] == 200
    assert _finish(srv, up)[0] == 200
    assert _finish(srv, up)[0] == 200                     # a repeated finish (lost answer) is the same upload


def test_no_video_at_the_end_is_refused_and_the_piece_file_goes(srv, tmp_path):
    data = b"MZ\x90\x00" + os.urandom(2 * PIECE)
    up = _begin(srv, size=len(data))[1]["upload_id"]
    _send_all(srv, up, data)
    status, answer = _finish(srv, up)
    assert status == 415 and answer["error"] == "unsupported type"
    assert _documents(tmp_path) == []
    assert _put(srv, up, 0, data[:PIECE])[0] == 404
    # an image brand (HEIF) in an ftyp box is no video either
    heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + os.urandom(PIECE)
    up = _begin(srv, size=len(heic))[1]["upload_id"]
    _send_all(srv, up, heic)
    assert _finish(srv, up)[0] == 415


@pytest.mark.parametrize("body,want", [
    ({"name": "clip.mp4", "size": 0, "type": "video/mp4"}, 400),
    ({"name": "clip.mp4", "size": True, "type": "video/mp4"}, 400),
    ({"name": "clip.mp4", "size": "100", "type": "video/mp4"}, 400),
    ({"name": "clip.exe", "size": 100, "type": "video/mp4"}, 415),
    ({"name": "clip.mp4", "size": 100, "type": "text/html"}, 415),
    ({"name": "clip.webm", "size": 100, "type": "video/webm"}, 415),
])
def test_begin_checks_size_name_and_type(srv, body, want):
    status, answer = call(srv.port, "POST", session_path("uploads", "begin"), srv.key, body)
    assert status == want, answer


def test_begin_over_one_gigabyte_is_413(srv, small_pieces):
    status, answer = _begin(srv, size=small_pieces.MAX_VIDEO + 1)
    assert status == 413 and "1 GB" in answer["grund"]
    assert small_pieces.MAX_VIDEO == 1024 ** 3


def test_a_piece_must_have_its_exact_length_and_index(srv):
    data = _video(MP4_HEAD, 2 * PIECE + 10)
    up = _begin(srv, size=len(data))[1]["upload_id"]
    assert _put(srv, up, 0, data[:PIECE - 1])[0] == 400               # short
    assert _put(srv, up, 2, data[2 * PIECE:] + b"x")[0] == 400         # the last one is 10 bytes
    assert _put(srv, up, 3, data[:10])[0] == 400                       # no such piece
    assert _put(srv, up, -1, data[:PIECE])[0] in (400, 404)
    status, answer = _finish(srv, up)
    assert status == 409 and answer["fehlend"] == [0, 1, 2]


def test_a_piece_above_the_limit_is_refused_before_the_body_is_read(srv):
    up = _begin(srv, size=2 * PIECE)[1]["upload_id"]
    status, answer = _put(srv, up, 0, b"", length=PIECE * 50)     # no body ever comes
    assert status == 413 and answer["error"] == "too large"


def test_another_session_cannot_write_finish_or_drop_a_video(tmp_path, small_pieces):
    host = FakeHost()
    other_key, other_sid = "agent:main:telegram:dm:4711:52", "20261013_130000_aaaaaa"
    host.sessions[other_sid] = {"session_key": other_key, "session_id": other_sid, "platform": "telegram",
                                "live": True}
    s = running_server(tmp_path, host)
    try:
        call(s.port, "GET", f"/v1/resolve?session_id={SID}", s.key)
        call(s.port, "GET", f"/v1/resolve?session_id={other_sid}", s.key)
        data = _video(MP4_HEAD, PIECE + 5)
        up = _begin(s, size=len(data))[1]["upload_id"]
        assert _put(s, up, 0, data[:PIECE], key=other_key)[0] == 404
        assert _finish(s, up, key=other_key)[0] == 404
        assert call(s.port, "DELETE", session_path("uploads", up, key=other_key), s.key)[0] == 404
        _send_all(s, up, data)
        assert _finish(s, up)[0] == 200
    finally:
        s.server.stop()


def test_a_bad_upload_id_in_the_path_is_400(srv):
    assert _put(srv, "..%2F..%2Fetc", 0, b"x")[0] in (400, 404)
    assert _put(srv, "up_" + "0" * 24, 0, b"x")[0] == 404
    assert _finish(srv, "up_xyz")[0] == 400


def test_abort_removes_the_half_file(srv, tmp_path):
    data = _video(MP4_HEAD, 3 * PIECE)
    up = _begin(srv, size=len(data))[1]["upload_id"]
    _put(srv, up, 0, data[:PIECE])
    assert len(_documents(tmp_path)) == 1
    assert call(srv.port, "DELETE", session_path("uploads", up), srv.key)[0] == 200
    assert _documents(tmp_path) == []
    assert _put(srv, up, 1, data[PIECE:2 * PIECE])[0] == 404


def test_a_message_cannot_name_a_half_video(srv):
    data = _video(MP4_HEAD, 2 * PIECE)
    up = _begin(srv, size=len(data))[1]["upload_id"]
    _put(srv, up, 0, data[:PIECE])
    status, answer = call(srv.port, "POST", session_path("messages"), srv.key,
                          {"text": "x", "client_message_id": "wb-v2", "attachments": [up]})
    assert status == 400 and answer["accepted"] is False


def test_an_idle_half_upload_and_orphans_of_an_earlier_process_are_swept(tmp_path, small_pieces):
    from plugins.platforms.werkbank.uploads import Uploads
    now = [time.time()]
    store = Uploads(tmp_path, clock=lambda: now[0])
    rec = store.begin(KEY_SESSION, "a.mp4", 2 * PIECE, "video/mp4")
    part = Path(store.part_path(rec["id"]))
    assert part.is_file()
    # a piece file a crashed gateway left behind, old enough
    orphan = part.parent / ".teil_aaaaaaaaaaaa.part"
    orphan.write_bytes(b"x")
    old = now[0] - small_pieces.PENDING_TTL_S - 10
    os.utime(orphan, (old, old))
    young = part.parent / ".teil_bbbbbbbbbbbb.part"
    young.write_bytes(b"x")
    os.utime(young, (now[0] + 600, now[0] + 600))
    now[0] += small_pieces.PENDING_TTL_S + 1
    store.sweep()
    assert not part.exists() and not orphan.exists()
    assert young.exists(), "a young piece file may belong to another process"
    assert store.file(KEY_SESSION, rec["id"]) is None


def test_open_video_bytes_have_a_quota_and_the_disk_keeps_room(srv, small_pieces, monkeypatch):
    monkeypatch.setattr(small_pieces, "MAX_OFFEN_BYTES", 5 * PIECE)
    assert _begin(srv, size=3 * PIECE)[0] == 200
    status, answer = _begin(srv, size=3 * PIECE)
    assert status == 429 and "Uploads" in answer["grund"]
    monkeypatch.setattr(small_pieces, "MAX_OFFEN_BYTES", 10 ** 12)
    monkeypatch.setattr(small_pieces, "_frei", lambda folder: small_pieces.MIN_FREI + PIECE)
    status, answer = _begin(srv, size=3 * PIECE)
    assert status == 507 and "Platz" in answer["grund"]


def test_get_of_a_video_never_sends_the_video_itself(srv):
    data = _video(MP4_HEAD, PIECE + 1)
    up = _begin(srv, size=len(data))[1]["upload_id"]
    _send_all(srv, up, data)
    status, done = _finish(srv, up)
    assert done["poster"] is False
    status, answer = call(srv.port, "GET", session_path("uploads", up), srv.key)
    assert status == 404 and "Vorschaubild" in answer["grund"]


class _Werkstatt:
    """Runs the poster job at once; ``ffmpeg`` writes a JPEG and records its arguments."""

    available = True

    def __init__(self):
        self.calls = []

    def submit(self, job, prio=1):
        job()

    def ffmpeg(self, args, out, *, fmt, timeout=None, mem_bytes=None):
        self.calls.append((list(args), Path(out), fmt))
        Path(out).write_bytes(b"\xff\xd8\xff\xe0poster")
        os.chmod(out, 0o600)
        return True


def test_with_ffmpeg_the_video_gets_a_poster(tmp_path, small_pieces):
    from plugins.platforms.werkbank import medien
    from plugins.platforms.werkbank.uploads import Uploads
    werk = _Werkstatt()
    store = Uploads(tmp_path, werkstatt=werk)
    data = _video(MP4_HEAD, PIECE + 3)
    rec = store.begin(KEY_SESSION, "a.mp4", len(data), "video/mp4")
    store.chunk(KEY_SESSION, rec["id"], 0, _Reader(data[:PIECE]), PIECE)
    store.chunk(KEY_SESSION, rec["id"], 1, _Reader(data[PIECE:]), len(data) - PIECE)
    done = store.finish(KEY_SESSION, rec["id"])
    assert done["poster"] is True
    args, out, fmt = werk.calls[0]
    assert medien.inputs_locked(args) and fmt == "mjpeg"
    assert args[args.index("-i") - 1] == "mov"                       # the demuxer is fixed, never probed
    preview = store.preview(KEY_SESSION, rec["id"])
    assert preview == (str(out), "image/jpeg")
    assert out.parent == tmp_path / "cache" / "documents"


class _Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def read(self, n):
        out = self.data[self.pos:self.pos + n]
        self.pos += len(out)
        return out


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg fehlt")
@pytest.mark.parametrize("codec,ext", [("libx264", "mp4"), ("libx265", "mov")])
def test_a_real_h264_or_hevc_video_gets_a_real_poster(tmp_path, codec, ext):
    """The real workshop (``medien.Werkstatt``) on a real H.264 MP4 / HEVC MOV (what an iPhone sends)."""
    import subprocess
    from plugins.platforms.werkbank import medien
    from plugins.platforms.werkbank.uploads import Uploads
    src = tmp_path / f"quelle.{ext}"
    made = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
                           "-t", "2", "-c:v", codec, "-pix_fmt", "yuv420p", "-y", str(src)],
                          capture_output=True, timeout=120)
    if made.returncode != 0:
        pytest.skip(f"{codec} fehlt in diesem ffmpeg")
    data = src.read_bytes()
    werk = medien.Werkstatt()
    store = Uploads(tmp_path / "home", werkstatt=werk)
    try:
        rec = store.begin(KEY_SESSION, f"IMG_1.{ext.upper()}", len(data), "")
        for i in range(0, len(data), store_chunk()):
            part = data[i:i + store_chunk()]
            store.chunk(KEY_SESSION, rec["id"], i // store_chunk(), _Reader(part), len(part))
        done = store.finish(KEY_SESSION, rec["id"])
    finally:
        werk.stop()
    assert done["poster"] is True and done["type"] in ("video/mp4", "video/quicktime")
    path, mtype = store.preview(KEY_SESSION, rec["id"])
    assert mtype == "image/jpeg" and Path(path).read_bytes()[:3] == b"\xff\xd8\xff"
    assert Path(store.file(KEY_SESSION, rec["id"])[0]).read_bytes() == data


def store_chunk():
    from plugins.platforms.werkbank import uploads
    return uploads.CHUNK


# -- WB-1574 Nachbesserung ---------------------------------------------------------------------

def test_finish_is_409_while_a_piece_is_still_being_written(tmp_path, small_pieces):
    import threading
    from plugins.platforms.werkbank.uploads import Uploads, UploadError
    store = Uploads(tmp_path)
    data = _video(MP4_HEAD, 2 * PIECE)
    rec = store.begin(KEY_SESSION, "a.mp4", len(data), "video/mp4")
    store.chunk(KEY_SESSION, rec["id"], 0, _Reader(data[:PIECE]), PIECE)
    store.chunk(KEY_SESSION, rec["id"], 1, _Reader(data[PIECE:]), PIECE)
    inside, release = threading.Event(), threading.Event()

    class Slow(_Reader):
        def read(self, n):
            inside.set()
            release.wait(10)
            return super().read(n)

    errors = []
    worker = threading.Thread(target=lambda: errors.append(
        store.chunk(KEY_SESSION, rec["id"], 1, Slow(data[PIECE:]), PIECE)))
    worker.start()
    try:
        assert inside.wait(5)                              # the repeat passed the lock check and is writing
        with pytest.raises(UploadError) as err:
            store.finish(KEY_SESSION, rec["id"])
        assert err.value.status == 409 and "unterwegs" in err.value.grund
    finally:
        release.set()
        worker.join(10)
    assert store.finish(KEY_SESSION, rec["id"])["size"] == len(data)   # after it ended, finish goes
    with pytest.raises(UploadError) as err:
        store.chunk(KEY_SESSION, rec["id"], 0, _Reader(data[:PIECE]), PIECE)
    assert err.value.status == 409


def test_a_timer_sweeps_orphans_without_any_new_upload(tmp_path, small_pieces):
    from plugins.platforms.werkbank.uploads import Uploads
    now = [time.time()]
    store = Uploads(tmp_path, clock=lambda: now[0])
    rec = store.begin(KEY_SESSION, "a.mp4", 2 * PIECE, "video/mp4")
    part = Path(store.part_path(rec["id"]))
    orphan = part.parent / ".teil_cccccccccccc.part"
    orphan.write_bytes(b"x")
    os.utime(orphan, (now[0], now[0]))
    store.start_sweeper(interval=0.02)
    try:
        time.sleep(0.1)
        assert part.exists() and orphan.exists()              # nothing is old yet
        now[0] += small_pieces.PENDING_TTL_S + 1             # 30 min pass, no request comes
        for _ in range(250):
            if not part.exists() and not orphan.exists():
                break
            time.sleep(0.02)
        assert not part.exists() and not orphan.exists()
    finally:
        store.stop()
    assert store._sweeper is None


def test_the_sweeper_stops_with_the_server(tmp_path):
    from plugins.platforms.werkbank.uploads import Uploads
    store = Uploads(tmp_path)
    store.start_sweeper(interval=0.02)
    thread = store._sweeper
    assert thread is not None and thread.daemon and thread.is_alive()
    store.stop()
    assert not thread.is_alive()


def test_the_poster_ffmpeg_runs_under_an_address_space_limit(tmp_path, monkeypatch):
    import resource
    from plugins.platforms.werkbank import medien, uploads
    calls, limits = [], []

    class Done:
        returncode = 1

    monkeypatch.setattr(medien.subprocess, "run", lambda cmd, **kw: calls.append(kw) or Done())
    monkeypatch.setattr(resource, "setrlimit", lambda which, pair: limits.append((which, pair)))
    werk = medien.Werkstatt(ffmpeg="/usr/bin/ffmpeg", ffprobe="/usr/bin/ffprobe", synchron=True)
    args = ["-protocol_whitelist", "file", "-f", "mov", "-i", str(tmp_path / "v.mp4")]
    werk.ffmpeg(args, tmp_path / "p.jpg", fmt="mjpeg", mem_bytes=uploads.POSTER_AS)
    pre = calls[-1]["preexec_fn"]
    assert callable(pre)
    pre()
    assert limits == [(resource.RLIMIT_AS, (uploads.POSTER_AS, uploads.POSTER_AS))]
    assert 1024 ** 3 <= uploads.POSTER_AS <= 2 * 1024 ** 3
    werk.ffmpeg(args, tmp_path / "q.jpg", fmt="mjpeg")                # no limit asked: none set
    assert calls[-1].get("preexec_fn") is None


def test_the_poster_job_asks_for_the_limit(tmp_path, small_pieces):
    from plugins.platforms.werkbank import uploads
    seen = []

    class Werk(_Werkstatt):
        def ffmpeg(self, args, out, *, fmt, timeout=None, mem_bytes=None):
            seen.append(mem_bytes)
            return super().ffmpeg(args, out, fmt=fmt, timeout=timeout)

    store = uploads.Uploads(tmp_path, werkstatt=Werk())
    data = _video(MP4_HEAD, PIECE)
    rec = store.begin(KEY_SESSION, "a.mp4", len(data), "video/mp4")
    store.chunk(KEY_SESSION, rec["id"], 0, _Reader(data), PIECE)
    assert store.finish(KEY_SESSION, rec["id"])["poster"] is True
    assert seen == [uploads.POSTER_AS]
