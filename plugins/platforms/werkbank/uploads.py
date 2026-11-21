"""Attachments the Werkbank board uploads for a message (WB-1174).

One file per ``POST /v1/s/{key}/uploads``; the board binds the returned ids to a message
(``POST …/messages {attachments}``) and the plugin hands their paths to the turn
(``inject_message(media_urls=…, media_types=…)``) — the way a photo or document sent in Telegram reaches
the agent.

Where: the media cache of THIS plugin's profile (``<home>/cache/images`` / ``cache/documents``,
``hermes_constants.get_hermes_dir`` like the gateway's own cache accessors) — the place Telegram
downloads land, owner-only (directory 0700, file 0600, created with ``O_EXCL``), pruned hourly by the
gateway's housekeeping (older than 24 h). Never in a project, never in the board's state.

What: the bytes decide, never the name or a declared type (``sniff``). Images JPEG/PNG/GIF/WebP go to
the turn as images; HEIC/HEIF as a file (``application/octet-stream``: the vision path cannot decode it
without ``pillow_heif``); PDF, office documents (ZIP + their extension), ``.zip`` archives (ZIP head + extension; WB-1639) and UTF-8
text as documents. Anything else — SVG, executables, other archives — is refused.

The index (id → file, message → ids) lives in this process only: after a gateway restart a message
shows its ``media_count`` again, nothing more. Unbound uploads go after ``OPEN_TTL_S``.

WB-1574: videos (MP4/MOV, up to ``MAX_VIDEO``) come in raw pieces instead of base64: ``begin``
announces name, size and type and creates an owner-only piece file ``.teil_<id>.part`` next to the
documents; ``chunk`` writes ONE piece of exactly its length at its offset (any order, a repeat
rewrites the same bytes); ``finish`` wants every piece and the announced size, then the ``ftyp`` box
decides (``sniff_video``) and the piece file is renamed to ``doc_<id>_<name>`` — from then on it is
an ordinary upload. ``discard`` and the sweep (``PENDING_TTL_S`` without a piece; orphan piece files
of an earlier process by their age) delete the piece file. Open video bytes have a quota
(``MAX_OFFEN_BYTES``) and the disk keeps ``MIN_FREI`` free. With a ``werkstatt`` (ffmpeg) a finished
video gets a JPEG poster; the video itself is never served back.

WB-1639: the same pieces carry a ZIP (``begin(..., art="zip")``, ``.zip`` name, ``ZIP_ANGABEN``): ``finish``
checks ``PK\\x03\\x04`` / ``PK\\x05\\x06`` (``sniff_zip``), there is no poster and nothing is ever
unpacked. Up to ``MAX_FILE`` a ZIP may also come in one request (``sniff``: bytes + ``.zip`` name).
"""

from __future__ import annotations

import errno
import os
import re
import secrets
import shutil
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_FILE = 20 * 1024 * 1024        # bytes of one file
MAX_PER_MESSAGE = 10
MAX_OPEN = 20                      # uploads of one session not bound to a message yet
OPEN_TTL_S = 3600                  # an unbound upload is deleted after this
KEEP_S = 24 * 3600                 # = the gateway's media cache age (MEDIA_CACHE_MAX_AGE_HOURS)
MAX_INDEX = 500                    # uploads kept in the index (oldest bound ones are forgotten first)
NAME_MAX = 80
NAME_BYTES = 200                   # UTF-8 bytes of a name: ``doc_<12>_<name>`` stays below NAME_MAX of ext4 (255)
ID_RE = re.compile(r"up_[0-9a-f]{24}")

IMAGE, DOCUMENT = "image", "document"
_IMAGES = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}
_HEIF_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1")
_OFFICE = {".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
           ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
           ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
_TEXT = {".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv", ".json": "application/json",
         ".log": "text/plain", ".yaml": "application/yaml", ".yml": "application/yaml"}

# WB-1574: videos in pieces
MAX_VIDEO = 1024 ** 3              # bytes of one video (1 GB)
CHUNK = 8 * 1024 * 1024            # bytes of one piece (the last one is shorter)
PENDING_TTL_S = 1800               # a half video without a new piece for this long goes
MAX_OFFEN_BYTES = 4 * 1024 ** 3    # announced bytes of videos not sent yet, all sessions together
MIN_FREI = 1024 ** 3               # free disk that stays after every announced video is written
POSTER_WAIT_S = 15.0               # how long ``finish`` waits for the poster
POSTER_PX = 640
POSTER_AS = 1536 * 1024 ** 2       # RLIMIT_AS of a poster ffmpeg (≈1.5 GB): a hostile video cannot eat the host
SWEEP_S = 300                      # the periodic sweep (5 min)
VIDEO_ENDUNGEN = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime"}
VIDEO_ANGABEN = ("", "video/mp4", "video/quicktime", "video/x-m4v")    # what a browser may announce
ZIP_TYP = "application/zip"
ZIP_ANGABEN = ("", "application/zip", "application/x-zip-compressed")   # WB-1639: what a browser may announce
_QT_BRANDS = (b"qt  ",)
_MP4_BRANDS = (b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ",
               b"M4VH", b"M4VP", b"MSNV", b"dash", b"3gp4", b"3gp5", b"3gp6", b"hvc1", b"mmp4")
_TEIL_RE = re.compile(r"\.teil_[0-9a-f]{12}\.part")
_POSTER_RE = re.compile(r"\.poster_[0-9a-f]{12}\.jpg(\.part)?")


class UploadError(Exception):
    """A refusal the board may show: HTTP status, short error code, German reason."""

    def __init__(self, status: int, error: str, grund: str, **extra: Any) -> None:
        super().__init__(grund)
        self.status, self.error, self.grund = status, error, grund
        self.extra = extra


def _ext(name: str) -> str:
    return os.path.splitext(name or "")[1].lower()


def sniff(data: bytes, name: str = "") -> Optional[Tuple[str, str, str]]:
    """``(kind, media type for Hermes, extension)`` from the magic bytes, or ``None`` (refused)."""
    head = bytes(data[:64])
    if head.startswith(b"\xff\xd8\xff"):
        return IMAGE, "image/jpeg", ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return IMAGE, "image/png", ".png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return IMAGE, "image/gif", ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return IMAGE, "image/webp", ".webp"
    if head[4:8] == b"ftyp" and head[8:12] in _HEIF_BRANDS:
        return DOCUMENT, "application/octet-stream", ".heic"
    if head.startswith(b"%PDF-"):
        return DOCUMENT, "application/pdf", ".pdf"
    ext = _ext(name)
    if head.startswith(b"PK\x03\x04") and ext in _OFFICE:
        return DOCUMENT, _OFFICE[ext], ext
    if ext == ".zip" and sniff_zip(head):                  # WB-1639: stored, never unpacked
        return DOCUMENT, ZIP_TYP, ".zip"
    if ext in _TEXT and b"\x00" not in data[:65536]:
        try:
            bytes(data[:65536]).decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.start < len(data[:65536]) - 3:       # a cut multi-byte character at the end is fine
                return None
        return DOCUMENT, _TEXT[ext], ext
    return None


def sniff_zip(head: bytes) -> bool:
    """WB-1639: a ZIP starts with a local file header (``PK\\x03\\x04``) or is the empty archive
    (``PK\\x05\\x06``). Nothing else — the name only pre-checks."""
    head = bytes(head[:4])
    return head in (b"PK\x03\x04", b"PK\x05\x06")


def sniff_video(head: bytes) -> Optional[Tuple[str, str]]:
    """WB-1574: ``(media type, extension)`` of an MP4/QuickTime video from its first box — an ``ftyp``
    box of a sane size whose major brand is a video brand (HEIF image brands are no video) — or
    ``None``. H.264 and HEVC both sit in these containers; the codec is not looked at."""
    head = bytes(head[:64])
    if len(head) < 12 or head[4:8] != b"ftyp":
        return None
    box = int.from_bytes(head[:4], "big")
    if not 16 <= box <= 4096:
        return None
    brand = head[8:12]
    if brand in _QT_BRANDS:
        return "video/quicktime", ".mov"
    if brand in _MP4_BRANDS:
        return "video/mp4", ".mp4"
    return None


def _frei(folder: Path) -> int:
    """Free bytes on the disk of *folder* (a seam for tests)."""
    return shutil.disk_usage(str(folder)).free


def clean_name(name: Any, ext: str) -> str:
    """A display/file name: base name only, no control/format (bidi, zero-width) characters, only
    letters, digits, space and ``._()-``, at most ``NAME_MAX`` characters and ``NAME_BYTES`` UTF-8 bytes
    (whole characters), ending in *ext*."""
    raw = name if isinstance(name, str) else ""
    raw = unicodedata.normalize("NFC", raw).replace("\\", "/").rsplit("/", 1)[-1]
    raw = "".join(ch for ch in raw if unicodedata.category(ch)[0] != "C")
    stem = os.path.splitext(raw)[0] if _ext(raw) else raw
    stem = re.sub(r"[^\w .()-]", "_", stem, flags=re.UNICODE)
    stem = re.sub(r"\s+", " ", stem).strip(" ._")
    stem = stem[:NAME_MAX - len(ext)]
    stem = stem.encode("utf-8")[:NAME_BYTES - len(ext.encode("utf-8"))].decode("utf-8", "ignore")
    return (stem.rstrip(" ._") or "anhang") + ext


def _secure_dir(folder: Path) -> None:
    try:
        from gateway.platforms.base import _secure_media_cache_dir   # the gateway's own policy (managed installs)
        _secure_media_cache_dir(folder)
    except Exception:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not folder.is_dir():
        raise UploadError(500, "internal", "Der Medien-Cache ist nicht anlegbar.")


def _cache_dir(home: Path, kind: str) -> Path:
    new, old = ("cache/images", "image_cache") if kind == IMAGE else ("cache/documents", "document_cache")
    try:
        from hermes_constants import get_hermes_dir
        return Path(get_hermes_dir(new, old, home=Path(home)))
    except Exception:
        return Path(home) / new


def _write(folder: Path, filename: str, data: bytes) -> Path:
    path = folder / filename
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return path


class Uploads:
    """The plugin's upload index (thread-safe; the HTTP server is threaded)."""

    def __init__(self, home: Path, clock: Callable[[], float] = time.time, werkstatt: Any = None) -> None:
        self.home = Path(home)
        self.clock = clock
        self.werkstatt = werkstatt                        # WB-1574: medien.Werkstatt for posters, or None
        self._lock = threading.Lock()
        self._items: Dict[str, Dict[str, Any]] = {}        # id -> record (insertion order = age)
        self._bound: Dict[Tuple[str, str], List[str]] = {}  # (session_key, client_message_id) -> ids
        self._sweeper: Optional[threading.Thread] = None   # WB-1574: periodic sweep (daemon thread)
        self._halt = threading.Event()

    # -- periodic sweep (WB-1574) ----------------------------------------------------------------
    def start_sweeper(self, interval: float = SWEEP_S) -> None:
        """Sweep now and then every *interval* seconds until :meth:`stop` — orphan piece files go
        even when no new upload ever comes."""
        if self._sweeper is not None and self._sweeper.is_alive():
            return
        self._halt = halt = threading.Event()

        def loop() -> None:
            while not halt.is_set():
                try:
                    self.sweep()
                except Exception:                      # a sweep must never end the timer
                    pass
                halt.wait(interval)

        self._sweeper = threading.Thread(target=loop, name="werkbank-uploads-sweep", daemon=True)
        self._sweeper.start()

    def stop(self) -> None:
        self._halt.set()
        thread, self._sweeper = self._sweeper, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(5)

    @staticmethod
    def public(rec: Dict[str, Any]) -> Dict[str, Any]:
        out = {"id": rec["id"], "name": rec["name"], "type": rec["type"], "size": rec["size"],
               "kind": rec["kind"]}
        if rec.get("video"):
            out["poster"] = bool(rec.get("poster"))
        return out

    # -- store ---------------------------------------------------------------------------------
    def store(self, session_key: str, name: Any, data: bytes) -> Dict[str, Any]:
        if len(data) > MAX_FILE:
            raise UploadError(413, "too large", f"Die Datei ist größer als {MAX_FILE // (1024 * 1024)} MB.")
        if not data:
            raise UploadError(400, "empty", "Die Datei ist leer.")
        found = sniff(data, name if isinstance(name, str) else "")
        if found is None:
            raise UploadError(415, "unsupported type",
                              "Dieser Dateityp geht nicht (Bilder, PDF, Office, Text).")
        kind, media_type, ext = found
        self.sweep()
        with self._lock:
            open_ = sum(1 for r in self._items.values() if r["session_key"] == session_key and not r["bound"])
            if open_ >= MAX_OPEN:
                raise UploadError(429, "too many uploads",
                                  "Zu viele noch nicht gesendete Anhänge — erst senden oder entfernen.")
        shown = clean_name(name, ext)
        upload_id = "up_" + secrets.token_hex(12)
        folder = _cache_dir(self.home, kind)
        filename = (f"img_{upload_id[3:15]}{ext}" if kind == IMAGE
                    else f"doc_{upload_id[3:15]}_{shown}")      # doc_<id>_<name>: the gateway shows <name>
        try:
            _secure_dir(folder)
            path = _write(folder, filename, data)
        except OSError as exc:                                  # disk full, name too long, permissions
            code = errno.errorcode.get(exc.errno or 0, "OSError")
            raise UploadError(500, "storage failed",
                              f"Die Datei ließ sich im Medien-Cache von Hermes nicht speichern ({code}).") from None
        rec = {"id": upload_id, "session_key": session_key, "name": shown, "type": media_type,
               "size": len(data), "kind": kind, "path": str(path), "created": self.clock(), "bound": None}
        with self._lock:
            self._items[upload_id] = rec
            self._trim()
        return self.public(rec)

    # -- videos in pieces (WB-1574) --------------------------------------------------------------
    def part_path(self, upload_id: str) -> str:
        return str(_cache_dir(self.home, DOCUMENT) / f".teil_{upload_id[3:15]}.part")

    @staticmethod
    def _pieces(size: int) -> int:
        return (size + CHUNK - 1) // CHUNK

    def begin(self, session_key: str, name: Any, size: Any, declared: Any, art: Any = "video") -> Dict[str, Any]:
        """Announce a video (or, WB-1639, ``art="zip"`` a ZIP): ``{id, name, size, chunk_size, chunks}``.
        The name's extension and the browser's type only pre-check (``finish`` reads the bytes);
        size, quota and free disk are checked here, before a byte is written."""
        if art not in ("video", "zip"):
            raise UploadError(415, "unsupported type", "Diese Art von Datei geht nicht in Stücken.")
        zip_ = art == "zip"
        wort = "Die ZIP-Datei" if zip_ else "Das Video"
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise UploadError(400, "bad size", f"Die Größe {'der ZIP-Datei' if zip_ else 'des Videos'} fehlt.")
        if size > MAX_VIDEO:
            raise UploadError(413, "too large", f"{wort} ist größer als {MAX_VIDEO // 1024 ** 3} GB.")
        ext = _ext(name if isinstance(name, str) else "")
        angabe = declared if isinstance(declared, str) else None
        if zip_:
            if ext != ".zip" or angabe not in ZIP_ANGABEN:
                raise UploadError(415, "unsupported type", "Das ist keine ZIP-Datei (.zip).")
        elif ext not in VIDEO_ENDUNGEN or angabe not in VIDEO_ANGABEN:
            raise UploadError(415, "unsupported type", "Als Video gehen MP4 und MOV (iPhone).")
        self.sweep()
        folder = _cache_dir(self.home, DOCUMENT)
        with self._lock:
            open_ = sum(1 for r in self._items.values() if r["session_key"] == session_key and not r["bound"])
            if open_ >= MAX_OPEN:
                raise UploadError(429, "too many uploads",
                                  "Zu viele noch nicht gesendete Anhänge — erst senden oder entfernen.")
            offen = sum(r["size"] for r in self._items.values() if r.get("stueck") and not r["bound"])
            if offen + size > MAX_OFFEN_BYTES:
                raise UploadError(429, "quota", "Zu viele große Uploads warten noch auf das Senden — erst "
                                                "senden oder entfernen.")
            rest = sum(r["size"] - len(r["chunks"]) * CHUNK for r in self._items.values()
                       if r.get("teil"))
            try:
                _secure_dir(folder)
                frei = _frei(folder)
            except OSError:
                frei = 0
            if frei - max(0, rest) - size < MIN_FREI:
                raise UploadError(507, "disk full", f"Auf dem Hermes-Rechner ist zu wenig Platz für {'diese ZIP-Datei' if zip_ else 'dieses Video'}.")
            upload_id = "up_" + secrets.token_hex(12)
            path = self.part_path(upload_id)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                os.close(fd)
            except OSError as exc:
                code = errno.errorcode.get(exc.errno or 0, "OSError")
                raise UploadError(500, "storage failed",
                                  f"{wort} ließ sich im Medien-Cache von Hermes nicht anlegen ({code}).") from None
            now = self.clock()
            rec = {"id": upload_id, "session_key": session_key, "name": clean_name(name, ".zip" if zip_ else ext),
                   "type": ZIP_TYP if zip_ else VIDEO_ENDUNGEN[ext], "size": size, "kind": DOCUMENT, "path": path,
                   "created": now, "bound": None, "video": not zip_, "stueck": True, "art": art, "teil": True,
                   "chunks": set(), "touched": now, "poster": None}
            self._items[upload_id] = rec
            self._trim()
        return {"id": upload_id, "name": rec["name"], "size": size, "chunk_size": CHUNK,
                "chunks": self._pieces(size)}

    def _pending(self, session_key: str, upload_id: str) -> Dict[str, Any]:
        rec = self._items.get(upload_id)
        if rec is None or rec["session_key"] != session_key or not rec.get("stueck"):
            raise UploadError(404, "unknown upload", "Diesen Anhang gibt es (nicht mehr).")
        return rec

    def chunk(self, session_key: str, upload_id: str, index: Any, reader: Any, length: int) -> Dict[str, Any]:
        """Write piece *index* (exactly its length, read from *reader*) at its offset. A repeat
        writes the same place again; a piece that does not arrive whole is not counted."""
        with self._lock:
            rec = self._pending(session_key, upload_id)
            if not rec.get("teil"):
                raise UploadError(409, "finished", "Dieses Video ist schon vollständig.")
            n = self._pieces(rec["size"])
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < n:
                raise UploadError(400, "bad index", "Dieses Stück gehört nicht zum Video.")
            want = min(CHUNK, rec["size"] - index * CHUNK)
            if length != want:
                raise UploadError(400, "bad length", "Das Stück hat nicht die angekündigte Länge.")
            path = rec["path"]
            rec["schreibend"] = rec.get("schreibend", 0) + 1     # ``finish`` waits for this to end
            rec["touched"] = self.clock()
        try:
            return self._write_piece(session_key, upload_id, rec, path, index, reader, want, n)
        finally:
            with self._lock:
                rec["schreibend"] = max(0, rec.get("schreibend", 0) - 1)

    def _write_piece(self, session_key: str, upload_id: str, rec: Dict[str, Any], path: str, index: int,
                     reader: Any, want: int, n: int) -> Dict[str, Any]:
        try:
            fd = os.open(path, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            raise UploadError(404, "unknown upload", "Diesen Anhang gibt es (nicht mehr).") from None
        got = 0
        try:
            offset = index * CHUNK
            while got < want:
                block = reader.read(min(1024 * 1024, want - got))
                if not block:
                    break
                os.pwrite(fd, block, offset + got)
                got += len(block)
        except OSError as exc:
            if isinstance(exc, (ConnectionError, TimeoutError)):
                got = -1
            else:
                code = errno.errorcode.get(exc.errno or 0, "OSError")
                raise UploadError(500, "storage failed",
                                  f"Das Stück ließ sich nicht speichern ({code}).") from None
        finally:
            os.close(fd)
        if got != want:
            raise UploadError(400, "incomplete", "Das Stück kam nicht vollständig an.")
        with self._lock:
            rec = self._pending(session_key, upload_id)
            if rec.get("teil"):
                rec["chunks"].add(index)
                rec["touched"] = self.clock()
            return {"index": index, "received": len(rec["chunks"]) if rec.get("teil") else n, "chunks": n}

    def finish(self, session_key: str, upload_id: str) -> Dict[str, Any]:
        """Every piece there, the announced size, an ``ftyp`` video box: the piece file becomes
        ``doc_<id>_<name>`` and an ordinary upload. A video that fails the type check goes."""
        with self._lock:
            rec = self._pending(session_key, upload_id)
            if not rec.get("teil"):
                return self.public(rec)                # a repeated finish (its answer got lost)
            if rec.get("schreibend", 0) > 0:
                raise UploadError(409, "writing", "Es sind noch Stücke unterwegs — gleich nochmal versuchen.")
            n = self._pieces(rec["size"])
            missing = [i for i in range(n) if i not in rec["chunks"]]
            if missing:
                raise UploadError(409, "incomplete", f"Es fehlen noch {len(missing)} von {n} Stücken.",
                                  fehlend=missing[:50])
            rec["teil"] = False                         # no piece writes from here on
            rec["created"] = self.clock()               # OPEN_TTL_S counts from the finished video
            path = rec["path"]
        try:
            with open(path, "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                head = handle.read(64)
        except OSError:
            size, head = -1, b""
        found = None
        if size == rec["size"]:
            found = (ZIP_TYP, ".zip") if (rec.get("art") == "zip" and sniff_zip(head)) else (
                sniff_video(head) if rec.get("art") != "zip" else None)
        if found is None:
            with self._lock:
                self._forget(upload_id, delete=True)
            if size != rec["size"]:
                raise UploadError(400, "bad size", "Die Datei kam nicht in der angekündigten Größe an.")
            if rec.get("art") == "zip":
                raise UploadError(415, "unsupported type", "Das ist keine ZIP-Datei.")
            raise UploadError(415, "unsupported type", "Das ist kein MP4- oder MOV-Video.")
        media_type, ext = found
        shown = clean_name(rec["name"], ext)
        final = str(Path(path).with_name(f"doc_{upload_id[3:15]}_{shown}"))
        try:
            os.link(path, final)                       # never over an existing file
            os.unlink(path)
        except OSError as exc:
            with self._lock:
                self._forget(upload_id, delete=True)
            code = errno.errorcode.get(exc.errno or 0, "OSError")
            raise UploadError(500, "storage failed",
                              f"Das Video ließ sich im Medien-Cache von Hermes nicht ablegen ({code}).") from None
        with self._lock:
            rec.update(path=final, name=shown, type=media_type, created=self.clock())
            rec.pop("chunks", None)
        if rec.get("video"):                                   # WB-1639: a ZIP gets no poster
            self._poster(rec)
        return self.public(rec)

    def _poster(self, rec: Dict[str, Any]) -> None:
        """A JPEG poster (first frame after 0.5 s, else the first) by the shared ffmpeg workshop;
        waits ``POSTER_WAIT_S`` at most — a later one still lands and shows on the next read."""
        werk = self.werkstatt
        if werk is None or not getattr(werk, "available", False):
            return
        out = Path(rec["path"]).with_name(f".poster_{rec['id'][3:15]}.jpg")
        done = threading.Event()
        base = ["-protocol_whitelist", "file", "-f", "mov", "-i", rec["path"], "-frames:v", "1",
                "-vf", f"scale='min({POSTER_PX},iw)':-2", "-c:v", "mjpeg", "-q:v", "7"]

        def job() -> None:
            try:
                ok = werk.ffmpeg(["-ss", "0.5"] + base, out, fmt="mjpeg", timeout=60, mem_bytes=POSTER_AS)
                if not ok:
                    ok = werk.ffmpeg(base, out, fmt="mjpeg", timeout=60, mem_bytes=POSTER_AS)
                if ok:
                    with self._lock:
                        if self._items.get(rec["id"]) is rec:
                            rec["poster"] = str(out)
                        else:
                            try:
                                os.unlink(out)
                            except OSError:
                                pass
            finally:
                done.set()

        werk.submit(job, prio=0)
        done.wait(POSTER_WAIT_S)

    def preview(self, session_key: str, upload_id: str) -> Optional[Tuple[str, str]]:
        """``(path, "image/jpeg")`` of a finished video's poster, else ``None``."""
        with self._lock:
            rec = self._items.get(upload_id)
            if (rec is None or rec["session_key"] != session_key or not rec.get("video") or rec.get("teil")
                    or not rec.get("poster") or not os.path.isfile(rec["poster"])):
                return None
            return rec["poster"], "image/jpeg"

    def _trim(self) -> None:
        while len(self._items) > MAX_INDEX:
            victim = next((i for i, r in self._items.items() if r["bound"]), next(iter(self._items)))
            self._forget(victim, delete=not self._items[victim]["bound"])

    def _forget(self, upload_id: str, *, delete: bool) -> None:
        rec = self._items.pop(upload_id, None)
        if rec is None:
            return
        if rec["bound"]:
            ids = self._bound.get((rec["session_key"], rec["bound"]))
            if ids and upload_id in ids:
                ids.remove(upload_id)
                if not ids:
                    del self._bound[(rec["session_key"], rec["bound"])]
        if delete:
            for path in (rec["path"], rec.get("poster")):
                if not path:
                    continue
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def sweep(self) -> None:
        """Delete unbound uploads older than ``OPEN_TTL_S``; forget entries whose file is gone or older
        than ``KEEP_S`` (the gateway deletes those files itself). WB-1574: a half video goes after
        ``PENDING_TTL_S`` without a new piece; piece and poster files no record knows (an earlier
        process) go once they are that old."""
        now = self.clock()
        with self._lock:
            for upload_id, rec in list(self._items.items()):
                age = now - rec["created"]
                if rec.get("teil"):
                    if rec.get("schreibend", 0) > 0:
                        continue                         # a piece is being written right now
                    if now - rec["touched"] > PENDING_TTL_S or not os.path.exists(rec["path"]):
                        self._forget(upload_id, delete=True)
                elif not rec["bound"] and age > OPEN_TTL_S:
                    self._forget(upload_id, delete=True)
                elif age > KEEP_S or not os.path.exists(rec["path"]):
                    self._forget(upload_id, delete=False)
            known = {os.path.basename(p) for r in self._items.values() for p in (r["path"], r.get("poster")) if p}
        self._sweep_orphans(known)

    def _sweep_orphans(self, known: set) -> None:
        folder = _cache_dir(self.home, DOCUMENT)
        limit = self.clock() - PENDING_TTL_S
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        for entry in entries:
            if entry.name in known or not (_TEIL_RE.fullmatch(entry.name) or _POSTER_RE.fullmatch(entry.name)):
                continue
            try:
                if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < limit:
                    os.unlink(entry.path)
            except OSError:
                pass

    def discard(self, session_key: str, upload_id: str) -> str:
        """The owner took an unsent attachment back (the chip's ✕): ``"deleted"`` (index entry and file
        gone), ``"unknown"`` (none of THIS session) or ``"bound"`` (already part of a message — stays)."""
        with self._lock:
            rec = self._items.get(upload_id)
            if rec is None or rec["session_key"] != session_key:
                return "unknown"
            if rec["bound"]:
                return "bound"
            self._forget(upload_id, delete=True)
            return "deleted"

    # -- read ----------------------------------------------------------------------------------
    def file(self, session_key: str, upload_id: str) -> Optional[Tuple[str, str, str, str]]:
        """``(path, media type, name, kind)`` of an upload of THIS session whose file still exists."""
        with self._lock:
            rec = self._items.get(upload_id)
            if (rec is None or rec["session_key"] != session_key or rec.get("teil")
                    or not os.path.isfile(rec["path"])):
                return None
            return rec["path"], rec["type"], rec["name"], rec["kind"]

    def attachments(self, session_key: str, client_message_id: Any) -> List[Dict[str, Any]]:
        if not isinstance(client_message_id, str) or not client_message_id:
            return []
        with self._lock:
            ids = self._bound.get((session_key, client_message_id)) or []
            return [self.public(self._items[i]) for i in ids if i in self._items]

    # -- bind to a message -----------------------------------------------------------------------
    def bind(self, session_key: str, client_message_id: str, ids: Any) -> List[Dict[str, Any]]:
        """Bind *ids* (this session's, unbound, existing, 1..``MAX_PER_MESSAGE``, no repeats) to the
        message; returns the full records in the given order. ``UploadError(400)`` otherwise."""
        if (not isinstance(ids, list) or not 0 < len(ids) <= MAX_PER_MESSAGE
                or not all(isinstance(i, str) and ID_RE.fullmatch(i) for i in ids) or len(set(ids)) != len(ids)):
            raise UploadError(400, "bad attachments",
                              f"Anhänge: 1 bis {MAX_PER_MESSAGE} gültige Upload-IDs ohne Wiederholung.")
        self.sweep()
        with self._lock:
            recs = [self._items.get(i) for i in ids]
            if any(r is None or r["session_key"] != session_key or r["bound"] or r.get("teil")
                   or not os.path.isfile(r["path"]) for r in recs):
                raise UploadError(400, "unknown attachment",
                                  "Ein Anhang ist unbekannt, abgelaufen oder schon gesendet.")
            for r in recs:
                r["bound"] = client_message_id
            self._bound[(session_key, client_message_id)] = list(ids)
            return [dict(r) for r in recs]

    def release(self, session_key: str, client_message_id: str) -> None:
        """The message was not accepted: its uploads are unbound again (the board may resend them)."""
        with self._lock:
            for upload_id in self._bound.pop((session_key, client_message_id), []):
                rec = self._items.get(upload_id)
                if rec is not None:
                    rec["bound"] = None
                    rec["created"] = self.clock()
