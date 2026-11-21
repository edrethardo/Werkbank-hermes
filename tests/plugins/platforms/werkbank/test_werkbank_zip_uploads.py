"""WB-1639: ZIP files from the Werkbank board — small ones the old one-shot way, big ones in pieces.

``begin {name, size, type, art: "zip"}`` announces a ZIP; the pieces are the WB-1574 ones; ``finish``
decides by the bytes (``PK\\x03\\x04`` or the empty archive's ``PK\\x05\\x06``), never by the name. No
poster, no unpacking, a video is still only a video and a ZIP only a ZIP.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import zipfile
from pathlib import Path

import pytest

from werkbank_testkit import FakeHost, KEY_SESSION, SID, call, running_server, session_path

PIECE = 1024
MP4_HEAD = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41"


def _zip_bytes(size_hint: int = 0) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("a.txt", "hallo")
        if size_hint:
            z.writestr("b.bin", os.urandom(size_hint))
    return buf.getvalue()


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


def _begin(s, name="a.zip", size=3 * PIECE, typ="application/zip", art="zip"):
    body = {"name": name, "size": size, "type": typ}
    if art is not None:
        body["art"] = art
    return call(s.port, "POST", session_path("uploads", "begin"), s.key, body)


def _put(s, upload_id, index, data):
    conn = http.client.HTTPConnection("127.0.0.1", s.port, timeout=5)
    try:
        conn.putrequest("PUT", session_path("uploads", upload_id, "chunks", str(index)))
        conn.putheader("Authorization", "Bearer " + s.key)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(len(data)))
        conn.endheaders()
        conn.send(data)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw) if raw else {})
    finally:
        conn.close()


def _finish(s, upload_id):
    return call(s.port, "POST", session_path("uploads", upload_id, "finish"), s.key, {})


def _send_all(s, upload_id, data):
    for i in range(0, len(data), PIECE):
        status, answer = _put(s, upload_id, i // PIECE, data[i:i + PIECE])
        assert status == 200, answer


def _documents(tmp_path):
    folder = tmp_path / "cache" / "documents"
    return sorted(folder.iterdir()) if folder.is_dir() else []


def test_a_zip_in_pieces_arrives_byte_identical_without_poster(srv, tmp_path):
    data = _zip_bytes(3 * PIECE)
    status, begun = _begin(srv, "Projekt Ä.ZIP", len(data), "application/x-zip-compressed")
    assert status == 200, begun
    up = begun["upload_id"]
    _send_all(srv, up, data)
    status, done = _finish(srv, up)
    assert status == 200, done
    assert (done["kind"], done["type"], done["name"], done["size"]) == ("document", "application/zip",
                                                                         "Projekt Ä.zip", len(data))
    assert done["poster"] is False
    path = Path(srv.uploads.file(KEY_SESSION, up)[0])
    assert path.read_bytes() == data
    assert [p.name for p in _documents(tmp_path)] == [path.name]          # no piece file, no poster
    assert srv.uploads.preview(KEY_SESSION, up) is None
    status, answer = call(srv.port, "POST", session_path("messages"), srv.key,
                          {"text": "zip", "client_message_id": "wb-z1", "attachments": [up]})
    assert (status, answer) == (200, {"accepted": True})
    assert srv.host.media[-1] == [(str(path), "application/zip")]
    assert zipfile.ZipFile(path).namelist()[0] == "a.txt" and not (tmp_path / "cache" / "documents" / "a.txt").exists()


def test_the_empty_archive_is_a_zip_too(srv):
    data = b"PK\x05\x06" + b"\x00" * 18
    status, begun = _begin(srv, "leer.zip", len(data))
    assert status == 200, begun
    status, _ = _put(srv, begun["upload_id"], 0, data)
    assert status == 200
    status, done = _finish(srv, begun["upload_id"])
    assert status == 200 and done["type"] == "application/zip"


def test_not_a_zip_with_a_zip_name_is_refused_and_removed(srv, tmp_path):
    data = b"MZ" + os.urandom(2 * PIECE)
    status, begun = _begin(srv, "virus.zip", len(data))
    assert status == 200
    _send_all(srv, begun["upload_id"], data)
    status, answer = _finish(srv, begun["upload_id"])
    assert status == 415, answer
    assert _documents(tmp_path) == []


def test_a_video_is_refused_as_zip_and_a_zip_as_video(srv, tmp_path):
    video = MP4_HEAD + os.urandom(PIECE)
    status, begun = _begin(srv, "clip.zip", len(video))
    assert status == 200
    _send_all(srv, begun["upload_id"], video)
    assert _finish(srv, begun["upload_id"])[0] == 415
    data = _zip_bytes(PIECE)
    status, begun = _begin(srv, "clip.mp4", len(data), "video/mp4", art=None)     # old default: video
    assert status == 200
    _send_all(srv, begun["upload_id"], data)
    assert _finish(srv, begun["upload_id"])[0] == 415
    assert _documents(tmp_path) == []


def test_begin_checks_extension_type_art_and_size(srv):
    assert _begin(srv, "a.mp4", PIECE)[0] == 415                       # a video name is no zip
    assert _begin(srv, "a.zip", PIECE, "video/mp4")[0] == 415
    assert _begin(srv, "a.zip", PIECE, "text/html")[0] == 415
    assert _begin(srv, "a.zip", PIECE, art="exe")[0] == 415
    assert _begin(srv, "a.zip", 0)[0] == 400
    assert _begin(srv, "a.zip", 1024 ** 3 + 1)[0] == 413
    assert _begin(srv, "a.zip", PIECE, "")[0] == 200
    assert _begin(srv, "a.zip", PIECE, "application/zip")[0] == 200


def test_one_shot_zip_up_to_20_mb(tmp_path):
    from plugins.platforms.werkbank import uploads
    store = uploads.Uploads(tmp_path)
    data = _zip_bytes()
    rec = store.store(KEY_SESSION, "klein.zip", data)
    assert (rec["kind"], rec["type"], rec["name"]) == ("document", "application/zip", "klein.zip")
    assert Path(store.file(KEY_SESSION, rec["id"])[0]).read_bytes() == data
    empty = store.store(KEY_SESSION, "leer.zip", b"PK\x05\x06" + b"\x00" * 18)
    assert empty["type"] == "application/zip"


def test_one_shot_zip_needs_zip_bytes_and_a_zip_name(tmp_path):
    from plugins.platforms.werkbank import uploads
    store = uploads.Uploads(tmp_path)
    with pytest.raises(uploads.UploadError) as e:
        store.store(KEY_SESSION, "x.zip", b"MZ" + b"\x00" * 100)
    assert e.value.status == 415
    with pytest.raises(uploads.UploadError):
        store.store(KEY_SESSION, "x.bin", _zip_bytes())                 # a ZIP under another name stays refused
    # office files keep their own type
    assert store.store(KEY_SESSION, "a.docx", _zip_bytes())["type"].endswith("wordprocessingml.document")


def test_open_zip_bytes_count_against_the_quota(srv, small_pieces, monkeypatch):
    monkeypatch.setattr(small_pieces, "MAX_OFFEN_BYTES", 5 * PIECE)
    assert _begin(srv, "a.zip", 3 * PIECE)[0] == 200
    status, answer = _begin(srv, "b.zip", 3 * PIECE)
    assert status == 429, answer


def test_get_upload_of_a_big_zip_is_404_never_truncated_bytes(srv):
    """WB-1639 Nachbesserung: a ZIP over MAX_FILE has no preview (like a video without poster)."""
    from plugins.platforms.werkbank import uploads
    data = _zip_bytes(PIECE)
    _, begun = _begin(srv, "gross.zip", len(data))
    up = begun["upload_id"]
    _send_all(srv, up, data)
    assert _finish(srv, up)[0] == 200
    small = call(srv.port, "GET", session_path("uploads", up), srv.key)
    assert small[0] == 200 and small[1] == data                     # a small ZIP still comes back
    path = Path(srv.uploads.file(KEY_SESSION, up)[0])
    with open(path, "ab") as handle:                                # grow it past the one-shot limit
        handle.write(b"\0" * (uploads.MAX_FILE + 10 - len(data)))
    status, answer = call(srv.port, "GET", session_path("uploads", up), srv.key)
    assert status == 404, status
    assert answer.get("error") == "no preview"
