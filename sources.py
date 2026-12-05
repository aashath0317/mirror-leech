"""Sources other than torrents.

Each source has a probe step, which works out which files a link holds (for
the file picker), and a run step, which sends one of those files to Drive:

  url     direct HTTP(S) links, and file-hoster pages turned into direct links
          by the resolvers copied from the Telegram bot (needs the venv)
  ytdlp   YouTube and other sites yt-dlp supports (needs the venv and ffmpeg)
  gdrive  Google Drive file and folder links, copied server-side by Google
  mega    mega.nz file and folder links, decrypted on the fly (needs the venv)
  rclone  any other rclone remote configured on this server ("remote:path")

Every file a probe returns carries a private "data" dict with what its run
step needs; it is stored with the job but never sent to the browser.
"""
import base64
import email.message
import http.client
import heapq
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import engine
from engine import Cancelled, StreamError, Upload

HERE = os.path.dirname(os.path.abspath(__file__))
TMP_DIR = os.path.join(HERE, "state", "tmp")
COOKIES = os.path.join(HERE, "state", "cookies.txt")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
CHUNK = 1 << 20
DISK_RESERVE = 3 << 30        # always leave this much free when yt-dlp needs temp space
CONNECTIONS = 8               # connections per downloaded file (Settings); 1 = one plain stream
BLOCK = 16 << 20              # bytes each connection fetches per request
FAST_SINGLE = 10e6            # bytes/s: a first connection this fast is not being throttled, so no extra ones
PROBE_TIME = 3.0              # seconds (from its first byte) the first connection runs alone before deciding


def venv_missing(what):
    return StreamError(f"{what} support isn't installed yet. On the server run: "
                       "sudo apt install -y python3.14-venv ffmpeg   then tell Claude it's done.")


def safe_name(s):
    s = re.sub(r'[\x00-\x1f\x7f/\\]', "_", s).strip()
    return s[:240] or "file"


# --------------------------------------------------------------- detection

_HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")


def rclone_remotes():
    try:
        out = subprocess.run(["rclone", "listremotes"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [r.rstrip(":") for r in out.split()]


def detect(link, mode="auto"):
    """Which kind of source a pasted link is."""
    link = link.strip()
    if link.startswith("magnet:?") or _HEX40.match(link):
        return "torrent"
    if mode == "ytdlp":
        return "ytdlp"
    if mode == "direct":
        return "url"
    m = re.match(r"^([A-Za-z0-9_.-]+):(.*)$", link)
    if m and not link.lower().startswith(("http:", "https:")):
        if m.group(1) in rclone_remotes():
            return "rclone"
        raise StreamError(f'There is no rclone remote called "{m.group(1)}" on this server.')
    if not re.match(r"^https?://", link, re.I):
        raise StreamError("Paste a link starting with http(s)://, a magnet link, or an rclone path like remote:folder.")
    host = urllib.parse.urlsplit(link).hostname or ""
    path = urllib.parse.urlsplit(link).path.lower()
    if path.endswith(".torrent"):
        return "torrent"
    if host.endswith(("drive.google.com", "docs.google.com")):
        return "gdrive"
    if host.endswith(("mega.nz", "mega.co.nz", "mega.io")):
        return "mega"
    if hoster_supports(link):
        return "url"
    if ytdlp_supports(link):
        return "ytdlp"
    return "url"


# ------------------------------------------------------------ direct links

def _filename_from(resp, url):
    cd = resp.headers.get("Content-Disposition")
    if cd:
        msg = email.message.Message()
        msg["content-disposition"] = cd
        name = msg.get_filename()
        if name:
            return safe_name(urllib.parse.unquote(name))
    name = urllib.parse.unquote(os.path.basename(urllib.parse.urlsplit(resp.url or url).path))
    return safe_name(name or "download")


def _open(url, headers, start=0, timeout=60):
    h = {"User-Agent": UA, "Accept-Encoding": "identity", **(headers or {})}
    if start:
        h["Range"] = f"bytes={start}-"
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)


def probe_http(url, headers=None):
    """Name, size and resumability of a direct download link."""
    try:
        h = {"User-Agent": UA, "Accept-Encoding": "identity", "Range": "bytes=0-0", **(headers or {})}
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
            ctype = r.headers.get("Content-Type", "")
            size = None
            if r.status == 206 and "/" in r.headers.get("Content-Range", ""):
                total = r.headers["Content-Range"].rsplit("/", 1)[1]
                size = int(total) if total.isdigit() else None
            elif r.headers.get("Content-Length", "").isdigit():
                size = int(r.headers["Content-Length"])
            name = _filename_from(r, url)
            resumable = r.status == 206
    except urllib.error.HTTPError as e:
        raise StreamError(f"The server answered HTTP {e.code} for that link.")
    except (urllib.error.URLError, OSError) as e:
        raise StreamError(f"Could not reach that link ({getattr(e, 'reason', e)}).")
    if ctype.startswith("text/html") and not resumable:
        raise StreamError("That link opens a web page, not a file. If it's a video page, "
                          "choose \"Video site (yt-dlp)\"; otherwise find the direct download link.")
    return {"name": name, "size": size, "resumable": resumable}


class HttpReader:
    """Reads a URL from start to finish, resuming with Range requests if it drops."""

    def __init__(self, task, url, headers, size, start=0):
        self.task, self.url, self.headers, self.size = task, url, headers, size
        self.pos = start
        self.resp = None
        self.last_data = time.monotonic()
        self.reconnects = 0

    def abort(self):
        r = self.resp
        try:
            if r is not None and r.fp is not None and r.fp.raw is not None:
                r.fp.raw._sock.shutdown(2)
        except (AttributeError, OSError):
            pass

    def close(self):
        if self.resp is not None:
            self.resp.close()
        self.resp = None

    def read(self, n=CHUNK):
        """Up to n bytes; b"" at the end of the file."""
        while True:
            self.task.check()
            if self.size is not None and self.pos >= self.size:
                return b""
            err = None
            try:
                if self.resp is None:
                    self.resp = _open(self.url, self.headers, self.pos)
                    if self.pos and self.resp.status != 206:
                        raise StreamError("the server can't resume this download")
                chunk = self.resp.read(n)
                if chunk:
                    self.pos += len(chunk)
                    self.last_data = time.monotonic()
                    return chunk
                if self.size is None:
                    return b""
                err = "connection ended early"
            except StreamError:
                raise
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 404, 410):
                    raise StreamError(f"the link stopped working (HTTP {e.code}); it may have expired")
                err = f"HTTP {e.code}"
            except (OSError, urllib.error.URLError) as e:
                err = str(e) or type(e).__name__
            self.close()
            self.task.check()
            if self.size is None:
                raise StreamError(f"download interrupted ({err}) and the size is unknown, so it can't resume")
            if time.monotonic() - self.last_data > engine.STALL_LIMIT:
                raise StreamError(f"no data for {engine.STALL_LIMIT // 60} minutes (last error: {err})")
            self.reconnects += 1
            self.task.log(f"reconnecting at byte {self.pos} after: {err}")
            self.task.sleep(min(2 * self.reconnects, 30))


class MultiReader:
    """Reads a URL in order while several connections fetch the blocks ahead in parallel.

    Many servers cap the speed of each connection, so fetching different parts at
    once is faster. The first connection runs alone for a moment: if it is already
    fast, the others never start (on a fast server they only add overhead).
    Blocks are handed out in order and at most a few are held in memory, so the
    reader still produces the file front to back without disk.
    Same interface as HttpReader: read(), close(), abort(), pos.
    """

    def __init__(self, task, url, headers, size, start, conns):
        self.task, self.url, self.headers, self.size = task, url, headers or {}, size
        self.pos = self.start = start
        self.first = start // BLOCK
        self.last = (size - 1) // BLOCK
        self.pending = list(range(self.first, self.last + 1))      # heap of blocks not yet assigned
        self.window = conns + 4                                      # blocks allowed ahead of the reader
        self.done = {}                                               # block -> bytes, waiting to be read
        self.buf, self.buf_pos = b"", 0
        self.reading = self.first
        self.cv = threading.Condition()
        self.error = None
        self.stopped = False
        self.workers = conns
        self.last_data = time.monotonic()
        self.conns = set()
        self.go = threading.Event()          # set once the first connection's speed has been judged
        self.single = False
        self.probe_start, self.probe_bytes = None, 0
        self.threads = [threading.Thread(target=self._work, args=(k,), daemon=True) for k in range(conns)]
        for t in self.threads:
            t.start()

    def _span(self, i):
        a = max(i * BLOCK, self.start)
        return a, min((i + 1) * BLOCK, self.size) - 1

    def _judge(self, n):
        """Called by the first connection as data arrives, until the others are released or not."""
        now = time.monotonic()
        if self.probe_start is None:            # time from the first byte: leave out connecting
            self.probe_start = now
            return
        self.probe_bytes += n
        took = now - self.probe_start
        if took < PROBE_TIME and self.probe_bytes < 2 * BLOCK:
            return
        rate = self.probe_bytes / max(took, 1e-3)
        with self.cv:
            if rate >= FAST_SINGLE:
                self.single = True
                self.workers = 1
                self.task.log(f"one connection already gets {rate / 1e6:.0f} MB/s; not opening more")
            else:
                self.task.log(f"one connection gets {rate / 1e6:.1f} MB/s; opening {len(self.threads)}")
            self.go.set()
            self.cv.notify_all()

    def _work(self, k):
        if k:
            while not self.go.wait(1):
                if self.stopped or self.error is not None:
                    return
            if self.single:
                return
        conn = _KeepAlive(self.url)        # one connection per worker, reused block after block
        with self.cv:
            self.conns.add(conn)
        try:
            while True:
                with self.cv:
                    while not self.stopped and self.error is None and (
                            not self.pending or self.pending[0] >= self.reading + self.window):
                        self.cv.wait(5)
                    if self.stopped or self.error is not None:
                        return
                    if self.single and k == 0:
                        rest = sorted(self.pending)
                        self.pending.clear()
                    else:
                        rest = None
                        i = heapq.heappop(self.pending)
                if rest is not None:
                    self._stream_rest(rest, conn)       # one connection is enough: one long request
                    continue
                try:
                    data = self._fetch(i, conn)
                except _TooMany:
                    with self.cv:
                        heapq.heappush(self.pending, i)
                        if self.workers > 1:
                            self.workers -= 1
                            self.task.log(f"the server refused an extra connection; using {self.workers}")
                            self.cv.notify_all()
                            return
                        self.error = StreamError("the server refused the download connection")
                        self.cv.notify_all()
                        return
                except BaseException as e:
                    with self.cv:
                        if self.error is None and not self.stopped:
                            self.error = e
                        self.cv.notify_all()
                    return
                with self.cv:
                    self.done[i] = data
                    self.cv.notify_all()
        finally:
            with self.cv:
                self.conns.discard(conn)
            conn.close()
            if k == 0 and not self.go.is_set():
                self.go.set()               # the first connection gave up before judging: let the others try

    def _fetch(self, i, conn):
        """One block, retrying and resuming inside it until it is complete."""
        a, b = self._span(i)
        need = b - a + 1
        got = bytearray()
        tries = 0
        while len(got) < need:
            if self.stopped:
                raise Cancelled()
            h = {"User-Agent": UA, "Accept-Encoding": "identity", **self.headers,
                 "Range": f"bytes={a + len(got)}-{b}"}
            err = None
            try:
                resp = conn.get(h)
                if resp.status in (401, 403, 404, 410):
                    resp.read()
                    if self.workers > 1 and time.monotonic() - self.last_data < 60:
                        raise _TooMany()        # the link still works for the others: a per-IP connection cap
                    raise StreamError(f"the link stopped working (HTTP {resp.status}); it may have expired")
                if resp.status in (429, 503) and self.workers > 1:
                    resp.read()
                    raise _TooMany()
                if resp.status != 206:
                    resp.read()
                    if resp.status == 200:
                        raise StreamError("the server stopped honouring partial downloads")
                    err = f"HTTP {resp.status}"
                else:
                    while len(got) < need:
                        chunk = resp.read(min(CHUNK, need - len(got)))
                        if not chunk:
                            err = "connection ended early"
                            conn.reset()
                            break
                        got += chunk
                        self.last_data = time.monotonic()
                        if not self.go.is_set():
                            self._judge(len(chunk))
            except (OSError, http.client.HTTPException) as e:
                conn.reset()
                if self.stopped:
                    raise Cancelled()
                err = str(e) or type(e).__name__
            if err is None:
                continue
            if time.monotonic() - self.last_data > engine.STALL_LIMIT:
                raise StreamError(f"no data for {engine.STALL_LIMIT // 60} minutes (last error: {err})")
            tries += 1
            self.task.log(f"block at byte {a + len(got)}: {err}; retrying")
            for _ in range(min(2 * tries, 30)):
                if self.stopped:
                    raise Cancelled()
                time.sleep(1)
        return bytes(got)

    def _stream_rest(self, blocks, conn):
        """Fetch the remaining blocks with a single open-ended request, cutting it into blocks as it arrives.
        If it breaks, the unfinished blocks go back in the queue and are fetched again from where they start."""
        a = self._span(blocks[0])[0]
        h = {"User-Agent": UA, "Accept-Encoding": "identity", **self.headers, "Range": f"bytes={a}-{self.size - 1}"}
        idx = 0
        try:
            resp = conn.get(h)
            if resp.status != 206:
                resp.read()
                raise OSError(f"HTTP {resp.status}")
            while idx < len(blocks):
                i = blocks[idx]
                with self.cv:
                    while not self.stopped and self.error is None and i >= self.reading + self.window:
                        self.cv.wait(5)
                    if self.stopped or self.error is not None:
                        return
                lo, hi = self._span(i)
                got = bytearray()
                while len(got) < hi - lo + 1:
                    chunk = resp.read(min(CHUNK, hi - lo + 1 - len(got)))
                    if not chunk:
                        raise OSError("connection ended early")
                    got += chunk
                    self.last_data = time.monotonic()
                with self.cv:
                    self.done[i] = bytes(got)
                    self.cv.notify_all()
                idx += 1
        except (OSError, http.client.HTTPException) as e:
            conn.reset()
            if self.stopped:
                return
            self.task.log(f"stream at block {blocks[idx]}: {e}; continuing block by block")
            with self.cv:
                for i in blocks[idx:]:
                    heapq.heappush(self.pending, i)
                self.single = False                 # fall back to block requests (with retries)
                self.cv.notify_all()

    def read(self, n=CHUNK):
        self.task.check()                  # stop at once on cancel, even with blocks buffered
        while self.buf_pos >= len(self.buf):
            if self.reading > self.last:
                return b""
            with self.cv:
                while self.reading not in self.done and self.error is None:
                    self.task.check()
                    self.cv.wait(1)
                if self.reading not in self.done:
                    raise self.error
                self.buf, self.buf_pos = self.done.pop(self.reading), 0
                self.reading += 1
                self.cv.notify_all()                # a slot in the window is free
        out = self.buf[self.buf_pos:self.buf_pos + n]
        self.buf_pos += len(out)
        self.pos += len(out)
        return out

    def abort(self):
        with self.cv:
            self.stopped = True
            conns = list(self.conns)
            self.cv.notify_all()
        for c in conns:
            c.shutdown()

    def close(self):
        self.abort()


class _KeepAlive:
    """A persistent HTTP(S) connection to one URL that follows redirects. Reusing it avoids a new
    TCP and TLS start (and TCP slow start) for every block."""

    def __init__(self, url):
        self.url = url
        self.conn = None

    def get(self, headers):
        for _ in range(6):
            u = urllib.parse.urlsplit(self.url)
            if self.conn is None or (self.conn.host, self.conn.port) != (u.hostname, u.port or (443 if u.scheme == "https" else 80)):
                self.reset()
                cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
                self.conn = cls(u.hostname, u.port, timeout=60)
            self.conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""), headers=headers)
            resp = self.conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                resp.read()
                self.url = urllib.parse.urljoin(self.url, resp.getheader("Location"))
                continue
            return resp
        raise StreamError("too many redirects")

    def shutdown(self):
        c = self.conn
        if c is not None and c.sock is not None:
            try:
                c.sock.shutdown(2)
            except OSError:
                pass

    def reset(self):
        if self.conn is not None:
            self.conn.close()
        self.conn = None

    def close(self):
        self.reset()


class _TooMany(Exception):
    """The server turned away one more connection (a per-IP limit), not the link itself."""


def open_reader(task, url, headers, size, start=0):
    """A MultiReader when the file is big enough and the server supports partial downloads, else an HttpReader."""
    n = CONNECTIONS
    if n > 1 and size is not None and size - start > 2 * BLOCK:
        try:
            h = {"User-Agent": UA, "Accept-Encoding": "identity", **(headers or {}), "Range": f"bytes={start}-{start}"}
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
                ranged = r.status == 206
                final = r.geturl()            # follow redirects once, not for every block
        except (urllib.error.URLError, OSError):
            ranged = False
        if ranged:
            task.log(f"downloading with up to {n} connections")
            return MultiReader(task, final, headers, size, start, n)
    return HttpReader(task, url, headers, size, start=start)


class HttpTask(engine.Task):
    def __init__(self, log_path, url, headers, size, remote_path):
        super().__init__(log_path)
        self.url, self.headers, self.size, self.remote_path = url, headers, size, remote_path
        self.phase = "streaming"

    def run(self):
        reader = self.track(open_reader(self, self.url, self.headers, self.size))
        up = Upload(self, self.remote_path, self.size)
        try:
            while True:
                chunk = reader.read()
                if not chunk:
                    break
                up.write(chunk)
                self.done += len(chunk)
            if self.size is not None and self.done != self.size:
                raise StreamError(f"got {self.done} bytes but the server said {self.size}")
            return up.finish()
        except BaseException:
            up.discard()
            raise
        finally:
            reader.close()
            self.untrack(reader)


# ------------------------------------------------------------ file hosters

_resolver = None


def _load_resolver():
    global _resolver
    if _resolver is None:
        try:
            import resolvers as dlg
        except ImportError:
            raise venv_missing("File-hoster")
        _resolver = dlg
    return _resolver


def hoster_supports(link):
    try:
        dlg = _load_resolver()
    except StreamError:
        return False
    return dlg.is_supported(link)


def resolve_hoster(link):
    """Turn a hoster page into direct links: [{path, url, headers, size}]."""
    dlg = _load_resolver()
    try:
        res = dlg.resolve(link)
    except dlg.DirectDownloadLinkException as e:
        raise StreamError(re.sub(r"<[^>]+>", "", str(e)).strip() or "that hoster link could not be resolved")
    except Exception as e:
        raise StreamError(f"resolving that link failed: {type(e).__name__}: {e}")
    return res


def probe_url(link, mode):
    if mode != "direct" and hoster_supports(link):
        items = resolve_hoster(link)
        name = items[0]["title"] if items and items[0].get("title") else None
        files = []
        for i, it in enumerate(items):
            size = it.get("size")
            path = it.get("path")
            if size is None or not path:
                info = probe_http(it["url"], it.get("headers"))
                size = info["size"] if size is None else size
                path = path or info["name"]
            files.append({"id": i, "path": path, "length": size,
                          "data": {"url": it["url"], "headers": it.get("headers") or {}}})
        return {"name": name or (files[0]["path"] if len(files) == 1 else "Files"), "files": files}
    info = probe_http(link)
    return {"name": info["name"],
            "files": [{"id": 0, "path": info["name"], "length": info["size"],
                       "data": {"url": link, "headers": {}}}]}


# ------------------------------------------------------------------ yt-dlp

def _ytdlp_cmd():
    return [sys.executable, "-m", "yt_dlp"]


def ytdlp_available():
    try:
        import yt_dlp  # noqa: F401
        return True
    except ImportError:
        return False


_YT_IES = None


def ytdlp_supports(link):
    global _YT_IES
    if not ytdlp_available():
        return False
    if _YT_IES is None:
        from yt_dlp.extractor import gen_extractor_classes
        _YT_IES = [ie for ie in gen_extractor_classes() if ie.IE_NAME != "generic"]
    return any(ie.suitable(link) for ie in _YT_IES)


QUALITIES = [
    ("best", "Best available", "bv*+ba/b"),
    ("2160", "Up to 2160p (4K)", "bv*[height<=2160]+ba/b[height<=2160]"),
    ("1440", "Up to 1440p", "bv*[height<=1440]+ba/b[height<=1440]"),
    ("1080", "Up to 1080p", "bv*[height<=1080]+ba/b[height<=1080]"),
    ("720", "Up to 720p", "bv*[height<=720]+ba/b[height<=720]"),
    ("480", "Up to 480p", "bv*[height<=480]+ba/b[height<=480]"),
    ("audio", "Audio only (best)", "ba/b"),
]


def _ytdlp_base_args():
    args = ["--no-warnings", "--no-progress", "--ignore-config"]
    if os.path.exists(COOKIES):
        args += ["--cookies", COOKIES]
    return args


def probe_ytdlp(link):
    if not ytdlp_available():
        raise venv_missing("YouTube / yt-dlp")
    try:
        out = subprocess.run(_ytdlp_cmd() + _ytdlp_base_args() + ["-J", "--flat-playlist", link],
                             capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise StreamError("yt-dlp took too long to read that page.")
    if out.returncode != 0:
        err = [l for l in out.stderr.splitlines() if "ERROR" in l]
        msg = (err[-1] if err else out.stderr.strip()[-300:]).replace("ERROR: ", "")
        if "Sign in to confirm" in msg or "bot" in msg.lower():
            msg += "  (YouTube wants a signed-in browser: export cookies.txt and upload it on the page.)"
        raise StreamError(msg or "yt-dlp could not read that link.")
    info = json.loads(out.stdout)
    heights = sorted({f.get("height") for f in info.get("formats") or [] if f.get("height")}, reverse=True)
    if info.get("_type") == "playlist":
        entries = [e for e in info.get("entries") or [] if e]
        files = []
        for i, e in enumerate(entries):
            url = e.get("url") or e.get("webpage_url")
            if not url:
                continue
            title = e.get("title") or e.get("id") or f"item {i + 1}"
            files.append({"id": i, "path": safe_name(title), "length": e.get("filesize_approx"),
                          "data": {"url": url}})
        name = info.get("title") or "Playlist"
    else:
        title = info.get("title") or info.get("id") or "video"
        files = [{"id": 0, "path": safe_name(title), "length": info.get("filesize_approx"),
                  "data": {"url": info.get("webpage_url") or link}}]
        name = title
    if not files:
        raise StreamError("yt-dlp found nothing to download on that page.")
    # For a single video only offer heights it actually has; playlists get every option.
    qualities = [{"value": k, "label": lbl} for k, lbl, _ in QUALITIES
                 if k in ("best", "audio") or not heights or int(k) <= heights[0]]
    return {"name": name, "files": files, "qualities": qualities, "max_height": heights[0] if heights else None}


class YtdlpTask(engine.Task):
    """Downloads one video to temporary disk (merging needs a real file), then uploads it."""

    def __init__(self, log_path, url, quality, remote_dir, est_size, tmp_dir):
        super().__init__(log_path)
        self.url, self.remote_dir, self.est = url, remote_dir, est_size
        self.fmt = next((f for k, _, f in QUALITIES if k == quality), QUALITIES[0][2])
        self.audio = quality == "audio"
        self.tmp_dir = tmp_dir
        self.proc = None
        self.phase = "downloading"

    def abort(self):
        super().abort()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()

    def run(self):
        os.makedirs(self.tmp_dir, exist_ok=True)
        free = shutil.disk_usage(self.tmp_dir).free
        need = int((self.est or 0) * 1.15) + DISK_RESERVE
        if free < need:
            raise StreamError(f"not enough free disk for this video: it needs about {need >> 30} GB "
                              f"of temporary space and {free >> 30} GB is free")
        args = _ytdlp_cmd() + _ytdlp_base_args() + [
            "-f", self.fmt, "--no-playlist", "--newline", "--progress",
            "--progress-template", "download:DSPROG %(progress.downloaded_bytes)s %(progress.total_bytes)s "
                                   "%(progress.total_bytes_estimate)s %(info.format_id)s",
            "-o", os.path.join(self.tmp_dir, "%(title).180B [%(id)s].%(ext)s"),
            "--print", "after_move:DSFILE %(filepath)s",
            "--retries", "10", "--fragment-retries", "10", "--concurrent-fragments", "4",
        ]
        if not self.audio:
            args += ["--merge-output-format", "mp4/mkv"]
        args.append(self.url)
        self.log(f"yt-dlp {self.url} format {self.fmt}")
        self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     errors="replace", cwd=self.tmp_dir)
        path, last_err, finished_streams, cur_fmt = None, "", 0, None
        cur_done = 0
        for line in self.proc.stdout:
            line = line.rstrip()
            if line.startswith("DSPROG "):
                parts = line.split()
                done = int(parts[1]) if parts[1].isdigit() else 0
                total = next((int(p) for p in (parts[2], parts[3].split(".")[0]) if p.isdigit()), None)
                fmt = parts[4] if len(parts) > 4 else None
                if fmt != cur_fmt and cur_fmt is not None:
                    finished_streams += cur_done
                cur_fmt, cur_done = fmt, done
                self.done = finished_streams + done
                if total:
                    self.size = max(self.size or 0, finished_streams + total)
            elif line.startswith("DSFILE "):
                path = line[7:]
            elif "ERROR" in line:
                last_err = line.replace("ERROR: ", "")
                self.log(line)
            elif "[Merger]" in line or "[ExtractAudio]" in line:
                self.phase = "merging video and audio"
        rc = self.proc.wait()
        self.check()
        if rc != 0 or not path or not os.path.exists(path):
            raise StreamError(last_err or "yt-dlp failed; see the transfer log")
        try:
            size = os.path.getsize(path)
            self.size, self.done = size, 0
            self.phase = "uploading"
            up = Upload(self, f"{self.remote_dir}/{safe_name(os.path.basename(path))}", size)
            try:
                with open(path, "rb") as fh:
                    while chunk := fh.read(4 * CHUNK):
                        self.check()
                        up.write(chunk)
                        self.done += len(chunk)
                md5 = up.finish()
            except BaseException:
                up.discard()
                raise
            self.remote_path = up.remote_path
            return md5
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


# ------------------------------------------------------------ Google Drive

_GD_ID = [re.compile(p) for p in (r"/file/d/([\w-]{20,})", r"/folders/([\w-]{20,})", r"[?&]id=([\w-]{20,})",
                                   r"/document/d/([\w-]{20,})", r"/spreadsheets/d/([\w-]{20,})",
                                   r"/presentation/d/([\w-]{20,})")]


def parse_gdrive(link):
    for rx in _GD_ID:
        m = rx.search(link)
        if m:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
            return m.group(1), (q.get("resourcekey") or [None])[0]
    raise StreamError("Could not find a file or folder ID in that Google Drive link.")


def _remote_name(remote):
    return remote.split(":", 1)[0].split(",", 1)[0]


def drive_token(remote):
    """A fresh OAuth access token for an rclone Drive remote (rclone refreshes it)."""
    name = _remote_name(remote)
    subprocess.run(["rclone", "about", name + ":"], capture_output=True, timeout=60)
    dump = json.loads(subprocess.run(["rclone", "config", "dump"], capture_output=True, text=True,
                                     timeout=30).stdout)
    return json.loads(dump[name]["token"])["access_token"]


def drive_api(remote, path, params, resource_key=None, file_id=None):
    url = "https://www.googleapis.com/drive/v3/" + path + "?" + urllib.parse.urlencode(params)
    h = {"Authorization": "Bearer " + drive_token(remote)}
    if resource_key and file_id:
        h["X-Goog-Drive-Resource-Keys"] = f"{file_id}/{resource_key}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise StreamError("Google Drive says that file doesn't exist or isn't shared with your account.")
        raise StreamError(f"Google Drive API error HTTP {e.code}.")


def _gd_conn(remote, folder_id, resource_key):
    s = f"{_remote_name(remote)},root_folder_id={folder_id}"
    if resource_key:
        s += f",resource_key={resource_key}"
    return s + ":"


def probe_gdrive(link, remote):
    fid, rkey = parse_gdrive(link)
    meta = drive_api(remote, f"files/{fid}", {"fields": "id,name,size,mimeType,md5Checksum",
                                              "supportsAllDrives": "true"}, rkey, fid)
    if meta["mimeType"] == "application/vnd.google-apps.folder":
        out = subprocess.run(["rclone", "lsjson", "-R", "--files-only", "--hash", "--hash-type", "md5",
                              _gd_conn(remote, fid, rkey)], capture_output=True, text=True, timeout=600)
        if out.returncode != 0:
            raise StreamError("Could not list that folder: " + (out.stderr.strip().splitlines() or ["?"])[-1])
        items = sorted(json.loads(out.stdout or "[]"), key=lambda d: d["Path"])
        files = [{"id": i, "path": d["Path"], "length": d["Size"] if d["Size"] >= 0 else None,
                  "data": {"file_id": d["ID"], "md5": (d.get("Hashes") or {}).get("md5")}}
                 for i, d in enumerate(items)]
        if not files:
            raise StreamError("That folder is empty.")
        return {"name": meta["name"], "files": files, "folder": True}
    size = int(meta["size"]) if meta.get("size") else None
    return {"name": meta["name"],
            "files": [{"id": 0, "path": meta["name"], "length": size,
                       "data": {"file_id": fid, "md5": meta.get("md5Checksum")}}]}


class GdriveTask(engine.Task):
    """Server-side copy inside Google Drive: no data passes through this server.

    When the destination is another account or a file host, the file is streamed
    through this server from the Drive API instead.
    """

    def __init__(self, log_path, remote, file_id, md5, size, remote_path):
        super().__init__(log_path)
        self.remote, self.file_id, self.md5 = remote, file_id, md5
        self.size, self.remote_path = size, remote_path
        self.proc = None
        self.phase = "copying inside Google Drive"

    def abort(self):
        super().abort()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()

    def run(self):
        if self.remote_path.split(":", 1)[0] != _remote_name(self.remote):
            return self._stream()
        dest_dir = self.remote_path.rsplit("/", 1)[0] + "/"
        self.log(f"copyid {self.file_id} -> {dest_dir}")
        engine.ensure_parent(self.remote_path)
        self.proc = subprocess.Popen(["rclone", "backend", "copyid", _remote_name(self.remote) + ":",
                                      self.file_id, dest_dir, "--log-level", "INFO",
                                      "--log-file", self.log_path], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        rc = self.proc.wait()
        self.check()
        if rc != 0:
            raise StreamError("Google Drive copy failed: " + engine._last_error(self.log_path))
        self.done = self.size or 0
        if self.md5:
            self.phase = "checking on Drive"
            got = engine.drive_md5(self.remote_path)
            if got is not None and got != self.md5:
                raise StreamError(f"MD5 of the copy ({got}) differs from the original ({self.md5})")
        return self.md5

    def _stream(self):
        self.phase = "streaming"
        url = (f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(self.file_id)}"
               "?alt=media&supportsAllDrives=true")
        self.log(f"streaming Drive file {self.file_id} -> {self.remote_path}")
        up = Upload(self, self.remote_path, self.size)
        pos, refreshes = 0, 0
        try:
            while True:
                hdr = {"Authorization": "Bearer " + drive_token(self.remote)}
                reader = self.track(open_reader(self, url, hdr, self.size, start=pos))
                try:
                    while True:
                        chunk = reader.read()
                        if not chunk:
                            break
                        up.write(chunk)
                        self.done += len(chunk)
                    break
                except StreamError as e:
                    # access tokens last an hour; long downloads need a fresh one
                    if "expired" not in str(e) or refreshes >= 50 or self.size is None:
                        raise
                    refreshes += 1
                    pos = reader.pos
                    self.log("Drive access token expired; refreshing and resuming")
                finally:
                    reader.close()
                    self.untrack(reader)
            md5 = up.finish()
        except BaseException:
            up.discard()
            raise
        if self.md5 and md5 != self.md5:
            raise StreamError(f"MD5 of the upload ({md5}) differs from the original ({self.md5})")
        return md5


# -------------------------------------------------------------------- Mega

_MEGA_API = "https://g.api.mega.co.nz/cs"


def _b64url(s):
    s = s.replace("-", "+").replace("_", "/").replace(",", "")
    return base64.b64decode(s + "=" * (-len(s) % 4))


def _a32(b):
    return list(struct.unpack(">%dI" % (len(b) // 4), b))


def _b(a):
    return struct.pack(">%dI" % len(a), *a)


def _aes():
    try:
        from Crypto.Cipher import AES
    except ImportError:
        raise venv_missing("Mega")
    return AES


def parse_mega(link):
    """(kind, handle, key, sub-handle) from a mega.nz link."""
    m = re.search(r"/(file|folder)/([\w-]+)#([\w-]+)(?:/(?:file|folder)/([\w-]+))?", link)
    if m:
        return m.group(1), m.group(2), m.group(3), m.group(4)
    m = re.search(r"#(F?)!([\w-]+)!([\w-]+)", link)
    if m:
        return ("folder" if m.group(1) else "file"), m.group(2), m.group(3), None
    raise StreamError("That doesn't look like a mega.nz file or folder link with its key.")


def _mega_req(payload, folder=None):
    q = {"id": str(int(time.time() * 1000) % 10 ** 9)}
    if folder:
        q["n"] = folder
    req = urllib.request.Request(_MEGA_API + "?" + urllib.parse.urlencode(q), data=json.dumps([payload]).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.load(r)
    res = res[0] if isinstance(res, list) else res
    if isinstance(res, int) and res < 0:
        msg = {-2: "bad request", -6: "the link is no longer available (too many downloads or removed)",
               -9: "the file or folder no longer exists", -11: "access denied",
               -16: "the file or folder has been taken down", -17: "Mega's transfer quota is used up"}
        raise StreamError("Mega: " + msg.get(res, f"error {res}"))
    return res


def _mega_attrs(enc, key_a32):
    AES = _aes()
    raw = AES.new(_b(key_a32), AES.MODE_CBC, bytes(16)).decrypt(_b64url(enc))
    raw = raw.rstrip(b"\0")
    if not raw.startswith(b"MEGA"):
        raise StreamError("Mega: wrong decryption key in the link")
    return json.loads(raw[4:].decode("utf-8", "replace"))


def _file_key(k):
    """Mega node key (8 words) -> (aes key, iv, meta mac)."""
    return [k[0] ^ k[4], k[1] ^ k[5], k[2] ^ k[6], k[3] ^ k[7]], k[4:6] + [0, 0], k[6:8]


def probe_mega(link):
    AES = _aes()
    kind, handle, key, sub = parse_mega(link)
    if kind == "file":
        k = _a32(_b64url(key))
        if len(k) != 8:
            raise StreamError("Mega: the key in that link is incomplete")
        res = _mega_req({"a": "g", "p": handle})
        attrs = _mega_attrs(res["at"], _file_key(k)[0])
        name = safe_name(attrs.get("n", "file"))
        return {"name": name, "files": [{"id": 0, "path": name, "length": res["s"],
                                         "data": {"handle": handle, "key": key, "folder": None}}]}
    master = _b64url(key)
    if len(master) != 16:
        raise StreamError("Mega: the key in that link is incomplete")
    ecb = AES.new(master, AES.MODE_ECB)
    res = _mega_req({"a": "f", "c": 1, "r": 1, "ca": 1}, folder=handle)
    nodes = {}
    for n in res["f"]:
        try:
            enc = _b64url(n["k"].split(":", 1)[1])
            nk = _a32(ecb.decrypt(enc))
            ak = _file_key(nk)[0] if n["t"] == 0 else nk
            nodes[n["h"]] = {"h": n["h"], "p": n.get("p"), "t": n["t"], "s": n.get("s"),
                             "name": safe_name(_mega_attrs(n["a"], ak).get("n", n["h"])),
                             "key": base64.urlsafe_b64encode(_b(nk)).decode().rstrip("=")}
        except (StreamError, ValueError, KeyError, IndexError):
            continue

    def path_of(n):
        parts = []
        while n is not None:
            parts.append(n["name"])
            n = nodes.get(n["p"])
        return "/".join(reversed(parts))

    roots = [n for n in nodes.values() if n["p"] not in nodes]
    top = nodes.get(sub) if sub else (roots[0] if len(roots) == 1 else None)
    files = []
    for n in sorted((n for n in nodes.values() if n["t"] == 0), key=path_of):
        p = path_of(n)
        if top is not None:
            if top["t"] == 0:
                if n["h"] != top["h"]:
                    continue
                p = n["name"]
            else:
                prefix = path_of(top) + "/"
                if not p.startswith(prefix):
                    continue
                p = p[len(prefix):]
        files.append({"id": len(files), "path": p, "length": n["s"],
                      "data": {"handle": n["h"], "key": n["key"], "folder": handle}})
    if not files:
        raise StreamError("Mega: that folder has no files")
    return {"name": top["name"] if top is not None else (roots[0]["name"] if roots else "Mega folder"),
            "files": files, "folder": True}


def _mega_chunks(size):
    """Mega's MAC chunk boundaries: 128K, 256K, ... up to 1M, then every 1M."""
    out, pos, step = [], 0, 1
    while pos < size:
        n = min(step * 131072, size - pos)
        out.append((pos, n))
        pos += n
        if step < 8:
            step += 1
    return out


class MegaTask(engine.Task):
    """Downloads a Mega file, decrypts it on the fly and checks Mega's own MAC."""

    def __init__(self, log_path, handle, key, folder, size, remote_path):
        super().__init__(log_path)
        self.handle, self.key, self.folder = handle, key, folder
        self.size, self.remote_path = size, remote_path
        self.phase = "streaming"

    def run(self):
        AES = _aes()
        k8 = _a32(_b64url(self.key))
        k, iv, meta_mac = _file_key(k8)
        payload = {"a": "g", "g": 1, "ssl": 2, ("n" if self.folder else "p"): self.handle}
        res = _mega_req(payload, folder=self.folder)
        if "g" not in res or not res["g"]:
            raise StreamError("Mega didn't give a download link (the file may be over the free transfer quota)")
        size = res["s"]
        self.size = size
        key = _b(k)
        ctr = AES.new(key, AES.MODE_CTR, nonce=_b(iv[:2]), initial_value=0)
        ecb = AES.new(key, AES.MODE_ECB)
        mac_iv = _b([iv[0], iv[1], iv[0], iv[1]])
        file_mac = bytes(16)
        reader = self.track(open_reader(self, res["g"], {}, size))
        up = Upload(self, self.remote_path, size)
        held = b""
        try:
            for pos, n in _mega_chunks(size):
                buf = bytearray()
                while len(buf) < n:
                    chunk = reader.read(min(CHUNK, n - len(buf)))
                    if not chunk:
                        raise StreamError("Mega download ended early")
                    buf += chunk
                plain = ctr.decrypt(bytes(buf))
                padded = plain + bytes(-len(plain) % 16)
                chunk_mac = AES.new(key, AES.MODE_CBC, mac_iv).encrypt(padded)[-16:]
                file_mac = ecb.encrypt(bytes(a ^ b for a, b in zip(file_mac, chunk_mac)))
                # Hold the last chunk back until the MAC checks out, so a bad file never completes on Drive.
                if held:
                    up.write(held)
                    self.done += len(held)
                held = plain
            m = _a32(file_mac)
            if [m[0] ^ m[1], m[2] ^ m[3]] != meta_mac:
                raise StreamError("Mega's integrity check (MAC) failed; the download was corrupted")
            if held:
                up.write(held)
                self.done += len(held)
            return up.finish()
        except urllib.error.HTTPError as e:
            up.discard()
            if e.code == 509:
                raise StreamError("Mega's free transfer quota for this server is used up; try again in a few hours")
            raise StreamError(f"Mega download failed: HTTP {e.code}")
        except BaseException:
            up.discard()
            raise
        finally:
            reader.close()
            self.untrack(reader)


# ---------------------------------------------------------- rclone remotes

def probe_rclone(link):
    out = subprocess.run(["rclone", "lsjson", "-R", "--files-only", "--hash", link],
                         capture_output=True, text=True, timeout=600)
    if out.returncode != 0:
        # It may be a single file rather than a folder.
        st = subprocess.run(["rclone", "lsjson", "--stat", "--hash", link], capture_output=True, text=True, timeout=120)
        if st.returncode != 0:
            raise StreamError("rclone could not list that path: " + (out.stderr.strip().splitlines() or ["?"])[-1])
        d = json.loads(st.stdout)
        return {"name": d["Name"], "files": [{"id": 0, "path": d["Name"], "length": d["Size"] if d["Size"] >= 0 else None,
                                              "data": {"src": link}}]}
    items = sorted(json.loads(out.stdout or "[]"), key=lambda d: d["Path"])
    if not items:
        st = json.loads(subprocess.run(["rclone", "lsjson", "--stat", link], capture_output=True, text=True,
                                       timeout=120).stdout or "{}")
        if st and not st.get("IsDir"):
            return {"name": st["Name"], "files": [{"id": 0, "path": st["Name"],
                                                   "length": st["Size"], "data": {"src": link}}]}
        raise StreamError("Nothing to copy at that rclone path.")
    base = link.rstrip("/")
    name = base.split(":", 1)[1].rstrip("/").rsplit("/", 1)[-1] or base.split(":", 1)[0]
    files = [{"id": i, "path": d["Path"], "length": d["Size"] if d["Size"] >= 0 else None,
              "data": {"src": f"{base}/{d['Path']}" if base.split(':', 1)[1] else f"{base}{d['Path']}"}}
             for i, d in enumerate(items)]
    return {"name": name, "files": files, "folder": True}


class RcloneTask(engine.Task):
    """Copies one file between rclone remotes (rclone streams it through memory)."""

    def __init__(self, log_path, src, size, remote_path):
        super().__init__(log_path)
        self.src, self.size, self.remote_path = src, size, remote_path
        self.proc = None
        self.phase = "copying"

    def abort(self):
        super().abort()
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()

    def run(self):
        if engine.is_host(self.remote_path):
            return self._cat()
        self.log(f"copyto {self.src} -> {self.remote_path}")
        engine.ensure_parent(self.remote_path)
        self.proc = subprocess.Popen(["rclone", "copyto", self.src, self.remote_path, "--use-json-log",
                                      "--stats", "2s", "--stats-log-level", "NOTICE", "--log-level", "NOTICE",
                                      "--drive-chunk-size", engine.DRIVE_CHUNK, "--drive-server-side-across-configs"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace")
        last_err = ""
        for line in self.proc.stderr:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            st = d.get("stats")
            if st:
                self.done = st.get("bytes", self.done)
                if st.get("totalBytes"):
                    self.size = st["totalBytes"]
            if d.get("level") == "error":
                last_err = d.get("msg", "")
                self.log("rclone: " + last_err)
        rc = self.proc.wait()
        self.check()
        if rc != 0:
            raise StreamError("rclone copy failed: " + (last_err or "see the transfer log"))
        self.done = self.size or self.done
        # rclone already compares sizes and any hash both sides support after each copy.
        return engine.drive_md5(self.remote_path)

    def _cat(self):
        """To a file host: `rclone cat` piped into the host's upload."""
        self.phase = "streaming"
        self.log(f"cat {self.src} -> {self.remote_path}")
        self.proc = subprocess.Popen(["rclone", "cat", self.src, "--log-level", "INFO", "--log-file", self.log_path],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        up = Upload(self, self.remote_path, self.size)
        try:
            while True:
                chunk = self.proc.stdout.read(CHUNK)
                if not chunk:
                    break
                up.write(chunk)
                self.done += len(chunk)
            rc = self.proc.wait()
            self.check()
            if rc != 0:
                raise StreamError("rclone could not read the source: " + engine._last_error(self.log_path))
            return up.finish()
        except BaseException:
            up.discard()
            if self.proc.poll() is None:
                self.proc.kill()
            raise
