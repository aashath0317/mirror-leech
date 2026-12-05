"""Verified torrent -> Google Drive streaming.

A file is read from TorrServer as a plain HTTP stream. Every torrent piece is
checked against the SHA-1 hash in the torrent's metadata before it is passed
on; a piece that fails is fetched again. Only verified bytes are piped into
`rclone rcat`, so nothing is written to local disk, and after the upload the
MD5 that Google Drive reports is compared with the MD5 of what was sent.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time

TS_HOST, TS_PORT = "127.0.0.1", 8191
TS_DB = os.environ.get("TORRSERVER_DB", os.path.expanduser("~/torrserver/data/config.db"))

READ_CHUNK = 1 << 20
MAX_REPAIRS = 8          # re-fetches of one piece before giving up
STALL_LIMIT = 20 * 60    # seconds without any data before a transfer fails
DRIVE_CHUNK = "128M"     # rclone upload chunk, held in RAM


class StreamError(Exception):
    pass


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- bencode

def _bdec(data, i):
    c = data[i:i + 1]
    if c == b"i":
        e = data.index(b"e", i)
        return int(data[i + 1:e]), e + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = _bdec(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = _bdec(data, i)
            v, i = _bdec(data, i)
            out[k] = v
        return out, i + 1
    if c.isdigit():
        e = data.index(b":", i)
        n = int(data[i:e])
        if e + 1 + n > len(data):
            raise ValueError("truncated string")
        return data[e + 1:e + 1 + n], e + 1 + n
    raise ValueError("invalid bencode")


def bdecode(data):
    return _bdec(data, 0)[0]


def info_from_torrent_file(data):
    """Return (infohash, raw info bytes) from the contents of a .torrent file."""
    try:
        if data[:1] != b"d":
            raise ValueError
        i = 1
        while data[i:i + 1] != b"e":
            key, i = _bdec(data, i)
            start = i
            _, i = _bdec(data, i)
            if key == b"info":
                raw = data[start:i]
                return hashlib.sha1(raw).hexdigest(), raw
    except (ValueError, IndexError):
        pass
    raise StreamError("that file is not a valid .torrent")


def _text(d, key):
    v = d.get(key + b".utf-8", d.get(key, b""))
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)


class Layout:
    """Files, offsets and piece hashes of a torrent, from its info section."""

    def __init__(self, info_bytes):
        info = bdecode(info_bytes)
        if b"pieces" not in info:
            raise StreamError("BitTorrent v2-only torrents are not supported")
        self.name = _text(info, b"name")
        self.piece_length = info[b"piece length"]
        p = info[b"pieces"]
        self.hashes = [p[i:i + 20] for i in range(0, len(p), 20)]
        self.files = []
        off = 0
        if b"files" in info:
            self.multi = True
            for f in info[b"files"]:
                parts = f.get(b"path.utf-8", f.get(b"path"))
                self.files.append({
                    "parts": [x.decode("utf-8", "replace") for x in parts],
                    "length": f[b"length"],
                    "offset": off,
                    "pad": b"p" in f.get(b"attr", b""),
                    "ts_id": None,
                })
                off += f[b"length"]
        else:
            self.multi = False
            self.files.append({"parts": [self.name], "length": info[b"length"],
                               "offset": 0, "pad": False, "ts_id": None})
            off = info[b"length"]
        self.total = off
        if len(self.hashes) != -(-off // self.piece_length):
            raise StreamError("piece count does not match the torrent size")

    def attach_ts_ids(self, file_stats):
        """Map TorrServer's file ids onto our files, by path and size."""
        by_key = {}
        for st in file_stats:
            by_key.setdefault((st["path"].strip("/"), st["length"]), st["id"])
        real = [f for f in self.files if not f["pad"]]
        for f in real:
            rel = "/".join(f["parts"])
            for cand in (rel, self.name + "/" + rel):
                if (cand, f["length"]) in by_key:
                    f["ts_id"] = by_key[(cand, f["length"])]
                    break
        if any(f["ts_id"] is None for f in real):
            # Fall back to order when the path spelling differs.
            stats = sorted((s for s in file_stats if not s["path"].split("/")[-1].startswith(".pad")),
                           key=lambda s: s["id"])
            if len(stats) == len(real) and all(s["length"] == f["length"] for s, f in zip(stats, real)):
                for s, f in zip(stats, real):
                    f["ts_id"] = s["id"]

    def selectable(self):
        return [f for f in self.files if not f["pad"] and f["ts_id"] is not None]


# ------------------------------------------------------------- TorrServer

class TorrServer:
    def _req(self, method, path, body=None, headers=None, timeout=30):
        conn = http.client.HTTPConnection(TS_HOST, TS_PORT, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            r = conn.getresponse()
            data = r.read()
            if r.status >= 400:
                raise StreamError(f"TorrServer said HTTP {r.status}: {data[:200].decode('utf-8', 'replace')}")
            return data
        except OSError as e:
            raise StreamError(f"TorrServer is not reachable ({e})")
        finally:
            conn.close()

    def _torrents(self, payload):
        data = self._req("POST", "/torrents", json.dumps(payload).encode(),
                         {"Content-Type": "application/json"})
        return json.loads(data or b"null")

    def add(self, link):
        return self._torrents({"action": "add", "link": link, "save_to_db": True})["hash"]

    def upload(self, torrent_bytes):
        b = "----drivestream" + secrets.token_hex(8)
        body = (f"--{b}\r\nContent-Disposition: form-data; name=\"save\"\r\n\r\ntrue\r\n"
                f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"upload.torrent\"\r\n"
                f"Content-Type: application/x-bittorrent\r\n\r\n").encode() + torrent_bytes + f"\r\n--{b}--\r\n".encode()
        self._req("POST", "/torrent/upload", body, {"Content-Type": f"multipart/form-data; boundary={b}"})

    def get(self, h):
        return self._torrents({"action": "get", "hash": h})

    def rem(self, h):
        try:
            self._torrents({"action": "rem", "hash": h})
        except StreamError:
            pass

    def stream_path(self, h, ts_id):
        return f"/stream/file?link={h}&index={ts_id}&play"


_INFO_RE = re.compile(rb'"InfoBytes":"([A-Za-z0-9+/=]+)"')


def info_bytes_from_db(h):
    """Find a torrent's info section in TorrServer's database.

    TorrServer has no API for it, but it stores the metadata (base64) once it
    has it. Any copy whose SHA-1 equals the infohash is the genuine one.
    """
    try:
        with open(TS_DB, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    for m in _INFO_RE.finditer(data):
        try:
            raw = base64.b64decode(m.group(1))
        except ValueError:
            continue
        if hashlib.sha1(raw).hexdigest() == h:
            return raw
    return None


# ---------------------------------------------------------------- reading

class RangeReader:
    """Sequential reader over [start, end) of one TorrServer file.

    Reconnects from the current position when the connection drops or goes
    quiet, and gives up only after STALL_LIMIT seconds without any data.
    """

    def __init__(self, path, start, end, cancel, timeout=60):
        self.path, self.pos, self.end = path, start, end
        self.cancel, self.timeout = cancel, timeout
        self.conn = self.resp = None
        self.reconnects = 0
        self.last_data = time.monotonic()
        self.last_error = ""

    def _open(self):
        self.close()
        conn = http.client.HTTPConnection(TS_HOST, TS_PORT, timeout=self.timeout)
        self.conn = conn
        conn.request("GET", self.path, headers={"Range": f"bytes={self.pos}-{self.end - 1}"})
        resp = conn.getresponse()
        if resp.status != 206 and not (resp.status == 200 and self.pos == 0):
            raise StreamError(f"TorrServer stream returned HTTP {resp.status}")
        self.resp = resp

    def read(self, n):
        """Read exactly n bytes, or fewer only at the end of the range."""
        n = min(n, self.end - self.pos)
        buf = bytearray()
        while len(buf) < n:
            if self.cancel.is_set():
                raise Cancelled()
            chunk = b""
            try:
                if self.resp is None:
                    self._open()
                chunk = self.resp.read(min(READ_CHUNK, n - len(buf)))
            except (OSError, http.client.HTTPException, StreamError) as e:
                self.last_error = str(e) or type(e).__name__
            if chunk:
                buf += chunk
                self.pos += len(chunk)
                self.last_data = time.monotonic()
                continue
            self.close()
            if self.cancel.is_set():
                raise Cancelled()
            if time.monotonic() - self.last_data > STALL_LIMIT:
                raise StreamError(f"no data from the torrent for {STALL_LIMIT // 60} minutes"
                                  + (f" (last error: {self.last_error})" if self.last_error else ""))
            self.reconnects += 1
            if self.cancel.wait(2):
                raise Cancelled()
        return bytes(buf)

    def abort(self):
        """Wake a read blocked in another thread."""
        conn = self.conn
        if conn is not None and conn.sock is not None:
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        if self.conn is not None:
            self.conn.close()
        self.conn = self.resp = None


# ---------------------------------------------------------------- rclone

def _last_error(log_path):
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()[-80:]
    except OSError:
        return "see the rclone log"
    for line in reversed(lines):
        if "ERROR" in line or "Failed" in line or "CRITICAL" in line:
            return line.strip()[-300:]
    return lines[-1].strip()[-300:] if lines else "rclone exited with an error"


def drive_md5(remote_path):
    """MD5 that Drive reports for a file, or None if it cannot be read."""
    try:
        out = subprocess.run(["rclone", "lsjson", "--stat", "--hash", "--hash-type", "md5", remote_path],
                             capture_output=True, text=True, timeout=120)
        return json.loads(out.stdout).get("Hashes", {}).get("md5")
    except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError):
        return None


def drive_file_id(remote_path):
    """Google Drive's ID for an uploaded file (for an "open in Drive" link), or None."""
    try:
        out = subprocess.run(["rclone", "lsjson", "--stat", "--no-modtime", remote_path],
                             capture_output=True, text=True, timeout=120)
        return json.loads(out.stdout).get("ID")
    except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError):
        return None


def share_link(remote_path):
    """A shareable download link made by the storage itself (`rclone link`), or None."""
    try:
        out = subprocess.run(["rclone", "link", remote_path], capture_output=True, text=True, timeout=120)
        url = out.stdout.strip()
        return url if out.returncode == 0 and url.startswith("http") else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def list_dirs(remote, path):
    target = remote + path.strip("/")
    out = subprocess.run(["rclone", "lsjson", "--dirs-only", "--no-modtime", target],
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise StreamError(out.stderr.strip().splitlines()[-1] if out.stderr.strip() else "cannot list that folder")
    return sorted(d["Name"] for d in json.loads(out.stdout or "[]"))


# ------------------------------------------------------------ task, upload

class Task:
    """Progress, cancellation and logging shared by every kind of transfer."""

    def __init__(self, log_path):
        self.log_path = log_path
        self.size = None
        self.done = 0
        self.repaired = 0
        self.phase = "starting"
        self.cancel = threading.Event()
        self._lock = threading.Lock()
        self._abortables = set()   # objects with .abort(): readers, uploads, processes

    def track(self, obj):
        with self._lock:
            self._abortables.add(obj)
        if self.cancel.is_set():
            obj.abort()
        return obj

    def untrack(self, obj):
        with self._lock:
            self._abortables.discard(obj)

    def abort(self):
        self.cancel.set()
        with self._lock:
            objs = list(self._abortables)
        for o in objs:
            o.abort()

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def sleep(self, seconds):
        if self.cancel.wait(seconds):
            raise Cancelled()

    def log(self, msg):
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y/%m/%d %H:%M:%S ") + "DRIVESTREAM " + msg + "\n")


HOST_UPLOADERS = {}   # pseudo remote name -> callable(task, remote_path, size), for file hosts rclone can't reach
_mkdir_lock = threading.Lock()


def ensure_parent(remote_path):
    """Create the folder a file is about to go into, one transfer at a time.

    Google Drive allows two folders with the same name, so transfers running in
    parallel that each create a missing folder would split files between duplicates.
    """
    remote, _, path = remote_path.partition(":")
    if "/" not in path.strip("/"):
        return
    with _mkdir_lock:
        subprocess.run(["rclone", "mkdir", f"{remote}:{path.strip('/').rsplit('/', 1)[0]}"],
                       capture_output=True, timeout=120)


def Upload(task, remote_path, size=None):
    """Starts uploading one stream: to a file host's own API if the remote is one, else with rclone."""
    host = HOST_UPLOADERS.get(remote_path.split(":", 1)[0])
    if host is not None:
        return host(task, remote_path, size)
    return RcloneUpload(task, remote_path, size)


def is_host(remote_path):
    return remote_path.split(":", 1)[0] in HOST_UPLOADERS


class RcloneUpload:
    """Pipes bytes into `rclone rcat`, then checks the MD5 that Drive reports.

    The upload only completes when finish() closes the pipe, so a caller can
    still abandon it (nothing is left on Drive) right up to that point.
    """

    def __init__(self, task, remote_path, size=None):
        self.task, self.remote_path, self.size = task, remote_path, size
        ensure_parent(remote_path)
        args = ["rclone", "rcat", "--drive-chunk-size", DRIVE_CHUNK, "--low-level-retries", "20",
                "--log-level", "INFO", "--log-file", task.log_path]
        if size is not None:
            args += ["--size", str(size)]
        self.proc = subprocess.Popen(args + [remote_path], stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.md5 = hashlib.md5()
        self.sent = 0
        task.track(self)
        task.log(f"upload {remote_path} ({'unknown size' if size is None else f'{size} bytes'})")

    def abort(self):
        if self.proc.poll() is None:
            self.proc.kill()

    def _failed(self, what):
        self.proc.wait()
        if self.task.cancel.is_set():
            raise Cancelled()
        raise StreamError(f"{what}: " + _last_error(self.task.log_path))

    def write(self, data):
        try:
            self.proc.stdin.write(data)
        except OSError:
            self._failed("upload stopped")
        self.md5.update(data)
        self.sent += len(data)

    def finish(self):
        """Complete the upload and verify it; returns the MD5 of what was sent."""
        self.task.phase = "finishing upload"
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        if self.proc.wait() != 0:
            self._failed("upload failed")
        self.task.untrack(self)
        if self.size is not None and self.sent != self.size:
            raise StreamError(f"sent {self.sent} bytes but expected {self.size}")
        self.task.phase = "checking on Drive"
        sent = self.md5.hexdigest()
        got = drive_md5(self.remote_path)
        if got is None:
            self.task.log("could not read the MD5 back from Drive")
        elif got != sent:
            raise StreamError(f"MD5 on Drive ({got}) does not match what was sent ({sent})")
        self.task.log(f"done {self.remote_path} md5={sent}")
        return sent

    def discard(self):
        """Abandon the upload; Drive never finalises it, so no file is created."""
        self.abort()
        self.proc.wait()
        self.task.untrack(self)


# --------------------------------------------------------------- torrents

class Transfer(Task):
    """Streams one torrent file to one Drive path, verifying every piece."""

    def __init__(self, ts, infohash, layout, f, remote_path, log_path):
        super().__init__(log_path)
        self.ts, self.h, self.layout, self.f = ts, infohash, layout, f
        self.remote_path = remote_path
        self.size = f["length"]
        self.reconnects = 0
        self.phase = "streaming"

    def _reader(self, ts_id, start, end):
        return self.track(RangeReader(self.ts.stream_path(self.h, ts_id), start, end, self.cancel))

    def _drop(self, r):
        r.close()
        self.reconnects += r.reconnects
        self.untrack(r)

    def _read_once(self, ts_id, start, end):
        r = self._reader(ts_id, start, end)
        try:
            return r.read(end - start)
        finally:
            self._drop(r)

    def _torrent_bytes(self, a, b):
        """Bytes [a, b) of the whole torrent, from whichever files hold them."""
        out = bytearray()
        for g in self.layout.files:
            s, e = max(a, g["offset"]), min(b, g["offset"] + g["length"])
            if s >= e:
                continue
            if g["pad"]:
                out += bytes(e - s)
            elif g["ts_id"] is None:
                raise StreamError("cannot read a neighbouring file needed to check a piece")
            else:
                out += self._read_once(g["ts_id"], s - g["offset"], e - g["offset"])
        return bytes(out)

    def _piece(self, k, main):
        """Verified bytes of piece k that belong to this file."""
        pl, fo = self.layout.piece_length, self.f["offset"]
        ps, pe = k * pl, min((k + 1) * pl, self.layout.total)
        s, e = max(ps, fo), min(pe, fo + self.size)
        head = self._torrent_bytes(ps, s) if ps < s else b""
        tail = self._torrent_bytes(e, pe) if e < pe else b""
        body = main.read(e - s)
        want = self.layout.hashes[k]
        for attempt in range(MAX_REPAIRS + 1):
            if len(body) == e - s and hashlib.sha1(head + body + tail).digest() == want:
                if attempt:
                    self.repaired += 1
                    self.log(f"piece {k} repaired after {attempt} re-fetch(es)")
                return body
            if attempt == MAX_REPAIRS:
                break
            self.log(f"piece {k} failed its hash check, fetching it again")
            self.sleep(min(2 * (attempt + 1), 15))
            body = self._read_once(self.f["ts_id"], s - fo, e - fo)
            if attempt % 2:
                head = self._torrent_bytes(ps, s) if ps < s else b""
                tail = self._torrent_bytes(e, pe) if e < pe else b""
        raise StreamError(f"piece {k} kept failing its hash check after {MAX_REPAIRS} re-fetches")

    def run(self):
        if self.f["ts_id"] is None:
            raise StreamError("TorrServer does not list this file")
        up = Upload(self, self.remote_path, self.size)
        main = None
        try:
            if self.size:
                main = self._reader(self.f["ts_id"], 0, self.size)
                pl, fo = self.layout.piece_length, self.f["offset"]
                for k in range(fo // pl, (fo + self.size - 1) // pl + 1):
                    body = self._piece(k, main)
                    up.write(body)
                    self.done += len(body)
            md5 = up.finish()
        except BaseException:
            up.discard()
            raise
        finally:
            if main is not None:
                self._drop(main)
        if self.repaired:
            self.log(f"{self.repaired} piece(s) repaired in {self.remote_path}")
        return md5
