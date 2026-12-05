"""Drive Stream: a password-protected web page that streams downloads straight to Google Drive.

Runs on 127.0.0.1 only. Reach it through an SSH tunnel or a reverse proxy
(nginx) that adds HTTPS. Set the password with:  python3 app.py set-password
"""
import base64
import getpass
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import engine
import sources

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")
STATIC = os.path.join(HERE, "static")
CONFIG_PATH = os.path.join(STATE, "config.json")
JOBS_PATH = os.path.join(STATE, "jobs.json")
LOG_DIR = os.path.join(STATE, "logs")
TORRENT_DIR = os.path.join(STATE, "torrents")

LISTEN = ("127.0.0.1", 8192)
SESSION_TTL = 7 * 24 * 3600
MAX_BODY = 12 * 1024 * 1024
LOGIN_WINDOW, LOGIN_MAX_FAILS = 15 * 60, 5
IDLE_PROBE_TTL = 60 * 60     # drop links that were looked at but never queued
HEX40 = re.compile(r"^[0-9a-f]{40}$")
PROBE_ID = re.compile(r"^(?:[0-9a-f]{16}|[0-9a-f]{40})$")
MAX_COOKIES = 1024 * 1024

DEFAULT_CONFIG = {"remote": "gdrive:", "default_dest": "Torrents"}


# ------------------------------------------------------------------ config

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH) as fh:
            cfg.update(json.load(fh))
    except FileNotFoundError:
        pass
    return cfg


def save_json(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)


def hash_password(pw):
    salt = secrets.token_bytes(16)
    n = 600_000
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, n)
    return f"pbkdf2_sha256${n}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def check_password(pw, stored):
    try:
        _, n, salt, dk = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(n))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, AttributeError):
        return False


def set_password_cli():
    pw = getpass.getpass("New password for Drive Stream: ")
    if len(pw) < 10:
        sys.exit("Use at least 10 characters.")
    if getpass.getpass("Repeat it: ") != pw:
        sys.exit("The passwords do not match.")
    cfg = load_config()
    cfg["password_hash"] = hash_password(pw)
    save_json(CONFIG_PATH, cfg)
    print("Password saved. Restart the service to apply it (this signs everyone out):  systemctl --user restart drivestream")


# ------------------------------------------------------------------- utils

def _has_module(name):
    try:
        __import__(name)
        return True
    except ImportError:
        return False


def safe_part(s):
    s = re.sub(r"[\x00-\x1f\x7f]", "", s).strip()
    return "_" if s in ("", ".", "..") else s


def safe_folder(path):
    parts = [p for p in path.replace("\\", "/").split("/") if p.strip()]
    return "/".join(safe_part(p) for p in parts)


# -------------------------------------------------------------------- jobs

class Manager:
    """Links being looked at ("probes"), the job queue and the single worker."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.ts = engine.TorrServer()
        self.lock = threading.RLock()
        self.wake = threading.Condition(self.lock)
        self.probes = {}     # id -> probe (a pasted link whose file list is being worked out or picked)
        self.jobs = []
        self.current = None  # (job, task)
        self.peer_cache = {}
        for d in (LOG_DIR, TORRENT_DIR, sources.TMP_DIR):
            os.makedirs(d, exist_ok=True)
        shutil.rmtree(sources.TMP_DIR, ignore_errors=True)   # leftovers from a crash
        os.makedirs(sources.TMP_DIR, exist_ok=True)
        self._load_jobs()
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._janitor, daemon=True).start()

    # persistence
    def _load_jobs(self):
        try:
            with open(JOBS_PATH) as fh:
                self.jobs = json.load(fh)
        except (FileNotFoundError, ValueError):
            self.jobs = []
        for j in self.jobs:
            j.setdefault("kind", "torrent")
            if j["status"] in ("queued", "running"):
                j["status"] = "interrupted"
                j["error"] = "The server restarted before this finished. Press Retry to run the rest."
                for f in j["files"]:
                    if f["status"] in ("queued", "running"):
                        f["status"] = "interrupted"
                        f["done"] = 0

    def _save(self):
        save_json(JOBS_PATH, self.jobs)

    def capabilities(self):
        return {"ytdlp": sources.ytdlp_available(), "hosters": sources.hoster_supports("https://pixeldrain.com/u/x"),
                "mega": _has_module("Crypto"), "ffmpeg": shutil.which("ffmpeg") is not None,
                "cookies": os.path.exists(sources.COOKIES),
                "remotes": [r for r in sources.rclone_remotes() if r != self.cfg["remote"].split(":")[0]]}

    # probes
    def _torrent_link(self, link):
        if HEX40.match(link.lower()):
            link = "magnet:?xt=urn:btih:" + link.lower()
        if link.startswith("magnet:?") and not re.search(r"xt=urn:btih:[0-9a-fA-F]{40}", link):
            raise engine.StreamError("Only magnet links with a 40-character hex info hash are supported.")
        h = self.ts.add(link)
        with self.lock:
            self.probes.setdefault(h, {"id": h, "kind": "torrent", "link": link, "hash": h,
                                       "created": time.time(), "layout": None})
        return h

    def add_torrent_file(self, data):
        h, raw = engine.info_from_torrent_file(data)
        layout = engine.Layout(raw)
        self.ts.upload(data)
        with open(os.path.join(TORRENT_DIR, h + ".torrent"), "wb") as fh:
            fh.write(data)
        with self.lock:
            p = self.probes.setdefault(h, {"id": h, "kind": "torrent", "link": None, "hash": h,
                                           "created": time.time(), "layout": None})
            p["layout"] = p["layout"] or layout
        return h

    def add(self, link, mode="auto"):
        link = link.strip()
        if not link:
            raise engine.StreamError("Paste a link first.")
        kind = sources.detect(link, mode)
        if kind == "torrent":
            return self._torrent_link(link)
        pid = secrets.token_hex(8)
        probe = {"id": pid, "kind": kind, "link": link, "mode": mode, "created": time.time(),
                 "state": "probing", "error": None, "result": None}
        with self.lock:
            self.probes[pid] = probe
        threading.Thread(target=self._probe, args=(probe,), daemon=True).start()
        return pid

    def _probe(self, probe):
        try:
            kind, link = probe["kind"], probe["link"]
            if kind == "url":
                res = sources.probe_url(link, probe["mode"])
            elif kind == "ytdlp":
                res = sources.probe_ytdlp(link)
            elif kind == "gdrive":
                res = sources.probe_gdrive(link, self.cfg["remote"])
            elif kind == "mega":
                res = sources.probe_mega(link)
            elif kind == "rclone":
                res = sources.probe_rclone(link)
            else:
                raise engine.StreamError(f"Unknown source type {kind}.")
            probe["result"], probe["state"] = res, "ready"
        except engine.StreamError as e:
            probe["error"], probe["state"] = str(e), "error"
        except Exception as e:
            traceback.print_exc()
            probe["error"], probe["state"] = f"{type(e).__name__}: {e}", "error"

    def _torrent_layout(self, h):
        with self.lock:
            p = self.probes.get(h)
        if p is None:
            raise engine.StreamError("Unknown torrent; add it again.")
        if p["layout"] is None:
            raw = engine.info_bytes_from_db(h)
            if raw is None:
                return None, None
            p["layout"] = engine.Layout(raw)
        st = self.ts.get(h)
        stats = st.get("file_stats") or []
        if not stats:
            return None, st
        if not p["layout"].selectable():
            p["layout"].attach_ts_ids(stats)
        return p["layout"], st

    def _probe_files(self, pid):
        """(kind, name, files with private data, extra) for a ready probe, else None."""
        with self.lock:
            p = self.probes.get(pid)
        if p is None:
            raise engine.StreamError("That link is no longer loaded; add it again.")
        if p["kind"] == "torrent":
            layout, _ = self._torrent_layout(pid)
            if layout is None:
                return None
            files = [{"id": f["ts_id"], "path": "/".join(f["parts"]), "length": f["length"], "data": {}}
                     for f in layout.selectable()]
            return p, layout.name, files, {"folder": layout.multi}
        if p["state"] != "ready":
            return None
        r = p["result"]
        return p, r["name"], r["files"], {k: v for k, v in r.items() if k not in ("name", "files")}

    def meta(self, pid):
        with self.lock:
            p = self.probes.get(pid)
        if p is None:
            raise engine.StreamError("That link is no longer loaded; add it again.")
        if p["kind"] != "torrent" and p["state"] == "error":
            return {"ready": False, "error": p["error"], "kind": p["kind"]}
        got = self._probe_files(pid)
        if got is None:
            out = {"ready": False, "kind": p["kind"]}
            if p["kind"] == "torrent":
                st = self.ts.get(pid)
                out.update(peers=st.get("active_peers", 0), state=st.get("stat_string", "starting"))
            return out
        _, name, files, extra = got
        known = [f["length"] for f in files if f["length"] is not None]
        return {"ready": True, "id": pid, "kind": p["kind"], "name": name,
                "files": [{"id": f["id"], "path": f["path"], "length": f["length"]} for f in files],
                "total": sum(known), "unknown_sizes": len(known) < len(files),
                "qualities": extra.get("qualities"), "folder": bool(extra.get("folder")) or len(files) > 1}

    def discard(self, pid):
        with self.lock:
            if any(j.get("probe") == pid and j["status"] in ("queued", "running") for j in self.jobs):
                return
            p = self.probes.pop(pid, None)
        if p is not None and p["kind"] == "torrent":
            self.ts.rem(pid)

    # jobs
    def create_job(self, pid, ids, dest, quality=None):
        got = self._probe_files(pid)
        if got is None:
            raise engine.StreamError("The file list is not ready yet.")
        p, name, files, extra = got
        by_id = {f["id"]: f for f in files}
        chosen = [by_id[i] for i in ids if i in by_id]
        if not chosen:
            raise engine.StreamError("Pick at least one file.")
        dest = safe_folder(dest)
        in_folder = bool(extra.get("folder")) or len(files) > 1
        base = (dest + "/" if dest else "") + (safe_part(name) + "/" if in_folder else "")
        jfiles = []
        for f in chosen:
            rel = "/".join(safe_part(x) for x in f["path"].split("/"))
            jfiles.append({"id": f["id"], "path": f["path"], "remote": base + rel, "length": f["length"],
                           "status": "queued", "done": 0, "repaired": 0, "error": None, "md5": None,
                           "data": f.get("data") or {}})
        if p["kind"] == "ytdlp":
            if not quality or quality not in {k for k, _, _ in sources.QUALITIES}:
                quality = "best"
            for f in jfiles:      # yt-dlp picks the file name and extension itself
                f["remote_dir"] = base.rstrip("/") or ""
        with self.lock:
            job = {"id": secrets.token_hex(6), "kind": p["kind"], "probe": pid, "hash": p.get("hash"),
                   "name": name, "link": p["link"], "mode": p.get("mode", "auto"), "dest": dest,
                   "quality": quality if p["kind"] == "ytdlp" else None,
                   "status": "queued", "created": time.time(), "started": None, "finished": None,
                   "error": None, "files": jfiles, "retry_of": None}
            self.jobs.append(job)
            self._save()
            self.wake.notify_all()
        return job["id"]

    def _find(self, jid):
        for j in self.jobs:
            if j["id"] == jid:
                return j
        raise engine.StreamError("No such job.")

    def cancel(self, jid):
        with self.lock:
            j = self._find(jid)
            if j["status"] == "queued":
                j["status"] = "cancelled"
                j["finished"] = time.time()
                for f in j["files"]:
                    if f["status"] == "queued":
                        f["status"] = "cancelled"
                self._save()
            elif j["status"] == "running":
                j["cancel"] = True
                if self.current and self.current[0] is j:
                    self.current[1].abort()

    def retry(self, jid):
        """Queue the unfinished files of a job again."""
        with self.lock:
            j = self._find(jid)
            if j["status"] in ("queued", "running"):
                raise engine.StreamError("That job is still active.")
            todo = [f for f in j["files"] if f["status"] != "done"]
            if not todo:
                raise engine.StreamError("Every file in that job finished already.")
        kind = j.get("kind", "torrent")
        if kind == "torrent":
            tpath = os.path.join(TORRENT_DIR, j["hash"] + ".torrent")
            if os.path.exists(tpath):
                with open(tpath, "rb") as fh:
                    self.add_torrent_file(fh.read())
            else:
                self._torrent_link(j["link"] or j["hash"])
        keep = ("id", "path", "remote", "length", "data", "remote_dir")
        files = [{k: f[k] for k in keep if k in f} |
                 {"status": "queued", "done": 0, "repaired": 0, "error": None, "md5": None} for f in todo]
        with self.lock:
            job = {k: j.get(k) for k in ("kind", "probe", "hash", "name", "link", "mode", "dest", "quality")}
            job.update(id=secrets.token_hex(6), status="queued", created=time.time(), started=None,
                       finished=None, error=None, files=files, retry_of=jid)
            job["kind"] = kind
            self.jobs.append(job)
            self._save()
            self.wake.notify_all()
        return job["id"]

    def remove(self, jid):
        with self.lock:
            j = self._find(jid)
            if j["status"] in ("queued", "running"):
                raise engine.StreamError("Cancel the job first.")
            self.jobs.remove(j)
            self._save()

    def _worker(self):
        while True:
            with self.lock:
                job = next((j for j in self.jobs if j["status"] == "queued"), None)
                if job is None:
                    self.wake.wait(30)
                    continue
                job["status"] = "running"
                job["started"] = time.time()
                self._save()
            try:
                self._run_job(job)
            except Exception as e:   # keep the worker alive whatever happens
                traceback.print_exc()
                job["status"] = "failed"
                job["error"] = str(e)
            finally:
                shutil.rmtree(os.path.join(sources.TMP_DIR, job["id"]), ignore_errors=True)
            with self.lock:
                job["finished"] = time.time()
                job.pop("cancel", None)
                self.current = None
                self._save()
                still_needed = any(j.get("probe") == job.get("probe") and j["status"] in ("queued", "running")
                                   for j in self.jobs)
                if not still_needed:
                    self.probes.pop(job.get("probe"), None)
            if job["kind"] == "torrent" and not still_needed:
                self.ts.rem(job["hash"])

    def _task(self, job, f, log_path, layout):
        remote = self.cfg["remote"]
        kind = job["kind"]
        if kind == "torrent":
            tf = next((x for x in layout.selectable() if x["ts_id"] == f["id"]), None)
            if tf is None:
                raise engine.StreamError("This file is no longer in the torrent's file list.")
            return engine.Transfer(self.ts, job["hash"], layout, tf, remote + f["remote"], log_path)
        d = f.get("data") or {}
        if kind == "url":
            return sources.HttpTask(log_path, d["url"], d.get("headers"), f["length"], remote + f["remote"])
        if kind == "ytdlp":
            return sources.YtdlpTask(log_path, d["url"], job.get("quality") or "best",
                                     remote + f.get("remote_dir", ""), f["length"],
                                     os.path.join(sources.TMP_DIR, job["id"]))
        if kind == "gdrive":
            return sources.GdriveTask(log_path, remote, d["file_id"], d.get("md5"), f["length"], remote + f["remote"])
        if kind == "mega":
            return sources.MegaTask(log_path, d["handle"], d["key"], d.get("folder"), f["length"], remote + f["remote"])
        if kind == "rclone":
            return sources.RcloneTask(log_path, d["src"], f["length"], remote + f["remote"])
        raise engine.StreamError(f"Unknown source type {kind}.")

    def _refresh_url(self, job, f):
        """Hoster links often expire: resolve the page again and pick up this file's new link."""
        if job["kind"] != "url" or job.get("mode") == "direct" or not sources.hoster_supports(job["link"] or ""):
            return False
        fresh = sources.probe_url(job["link"], "auto")["files"]
        match = next((x for x in fresh if x["path"] == f["path"]), fresh[0] if len(fresh) == 1 else None)
        if match is None:
            return False
        f["data"] = match["data"]
        return True

    def _run_job(self, job):
        layout = None
        if job["kind"] == "torrent":
            h = job["hash"]
            deadline = time.time() + 600
            while layout is None:
                if job.get("cancel"):
                    break
                if time.time() > deadline:
                    raise engine.StreamError("Timed out waiting for the torrent's metadata.")
                with self.lock:
                    self.probes.setdefault(h, {"id": h, "kind": "torrent", "link": job["link"], "hash": h,
                                               "created": time.time(), "layout": None})
                    job["probe"] = h
                layout, _ = self._torrent_layout(h)
                if layout is None:
                    time.sleep(2)
        log_path = os.path.join(LOG_DIR, job["id"] + ".log")
        failed = 0
        for f in job["files"]:
            if job.get("cancel"):
                break
            if f["status"] != "queued":
                continue
            with self.lock:
                f["status"] = "running"
                f["started"] = time.time()
                self._save()
            refreshed = False
            while True:
                tr = None
                try:
                    tr = self._task(job, f, log_path, layout)
                    with self.lock:
                        self.current = (job, tr)
                    f["md5"] = tr.run()
                    if getattr(tr, "remote_path", None) and job["kind"] == "ytdlp":
                        f["remote"] = tr.remote_path.split(":", 1)[1]
                        f["length"] = tr.size
                    f["status"] = "done"
                except engine.Cancelled:
                    f["status"] = "cancelled"
                except engine.StreamError as e:
                    if not refreshed and "expired" in str(e) and self._refresh_url(job, f):
                        refreshed = True
                        tr.log("link expired; resolved the hoster page again and retrying")
                        continue
                    f["status"], f["error"] = "failed", str(e)
                    failed += 1
                except Exception as e:
                    traceback.print_exc()
                    f["status"], f["error"] = "failed", f"{type(e).__name__}: {e}"
                    failed += 1
                break
            if tr is not None:
                f["done"], f["repaired"] = tr.done, tr.repaired
                if f["length"] is None and tr.size:
                    f["length"] = tr.size
            f["finished"] = time.time()
            with self.lock:
                self.current = None
                self._save()
        if job.get("cancel"):
            for f in job["files"]:
                if f["status"] in ("queued", "running"):
                    f["status"] = "cancelled"
            job["status"] = "cancelled"
        elif failed:
            job["status"] = "failed" if failed == len(job["files"]) else "partial"
            job["error"] = f"{failed} of {len(job['files'])} file(s) failed."
        else:
            job["status"] = "done"

    def _janitor(self):
        while True:
            time.sleep(300)
            now = time.time()
            with self.lock:
                busy = {j.get("probe") for j in self.jobs if j["status"] in ("queued", "running")}
                stale = [p for pid, p in self.probes.items() if pid not in busy and now - p["created"] > IDLE_PROBE_TTL]
                for p in stale:
                    self.probes.pop(p["id"], None)
            for p in stale:
                if p["kind"] == "torrent":
                    self.ts.rem(p["id"])

    def snapshot(self):
        with self.lock:
            cur = self.current
            out = []
            for j in reversed(self.jobs):
                d = {k: v for k, v in j.items() if k not in ("link", "cancel", "probe")}
                d["files"] = [{k: v for k, v in f.items() if k != "data"} for f in j["files"]]
                if cur and cur[0] is j:
                    tr = cur[1]
                    for f in d["files"]:
                        if f["status"] == "running":
                            f["done"], f["repaired"], f["phase"] = tr.done, tr.repaired, tr.phase
                            if tr.size:
                                f["length"] = tr.size
                    if j.get("kind", "torrent") == "torrent":
                        d["peers"] = self._peers(j["hash"])
                d["cancelling"] = bool(j.get("cancel"))
                out.append(d)
            return out

    def _peers(self, h):
        c = self.peer_cache.get(h)
        if c and time.time() - c[0] < 3:
            return c[1]
        try:
            st = self.ts.get(h)
            v = {"active": st.get("active_peers", 0), "seeders": st.get("connected_seeders", 0),
                 "total": st.get("total_peers", 0)}
        except engine.StreamError:
            v = None
        self.peer_cache[h] = (time.time(), v)
        return v


# ---------------------------------------------------------------- sessions

class Sessions:
    def __init__(self):
        self.lock = threading.Lock()
        self.tokens = {}
        self.fails = {}

    def new(self):
        tok = secrets.token_urlsafe(32)
        with self.lock:
            self.tokens[tok] = time.time() + SESSION_TTL
        return tok

    def valid(self, tok):
        with self.lock:
            exp = self.tokens.get(tok or "")
            if exp is None:
                return False
            if exp < time.time():
                del self.tokens[tok]
                return False
            return True

    def drop(self, tok):
        with self.lock:
            self.tokens.pop(tok or "", None)

    def locked_for(self, ip):
        now = time.time()
        with self.lock:
            fails = [t for t in self.fails.get(ip, []) if now - t < LOGIN_WINDOW]
            self.fails[ip] = fails
            if len(fails) >= LOGIN_MAX_FAILS:
                return int(LOGIN_WINDOW - (now - fails[0])) + 1
            return 0

    def failed(self, ip):
        with self.lock:
            self.fails.setdefault(ip, []).append(time.time())

    def cleared(self, ip):
        with self.lock:
            self.fails.pop(ip, None)


# ------------------------------------------------------------------ server

class Handler(BaseHTTPRequestHandler):
    server_version = "DriveStream"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), self.client_ip(), fmt % args))

    # helpers
    def client_ip(self):
        peer = self.client_address[0]
        if peer == "127.0.0.1" and self.headers.get("X-Real-IP"):
            return self.headers["X-Real-IP"]
        return peer

    def cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def secure(self):
        return self.headers.get("X-Forwarded-Proto") == "https"

    def send(self, code, body=b"", ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def error(self, code, msg):
        self.send(code, {"error": msg})

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise engine.StreamError("That request is too large.")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(raw)
        except ValueError:
            raise engine.StreamError("Bad request.")
        if not isinstance(data, dict):
            raise engine.StreamError("Bad request.")
        return data

    def authed(self):
        return self.server.sessions.valid(self.cookie(self.server.cookie_name))

    # routing
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        if path == "/":
            path = "/index.html"
        if not path.startswith("/api/"):
            return self.static(path)
        if not self.authed():
            return self.error(401, "Please sign in.")
        q = urllib.parse.parse_qs(url.query)
        m = self.server.manager
        try:
            if path == "/api/me":
                return self.send(200, {"remote": m.cfg["remote"], "default_dest": m.cfg["default_dest"]})
            if path == "/api/meta":
                pid = (q.get("id") or [""])[0].lower()
                if not PROBE_ID.match(pid):
                    return self.error(400, "Bad id.")
                return self.send(200, m.meta(pid))
            if path == "/api/capabilities":
                return self.send(200, m.capabilities())
            if path == "/api/jobs":
                return self.send(200, {"jobs": m.snapshot()})
            if path == "/api/dirs":
                folder = safe_folder((q.get("path") or [""])[0])
                return self.send(200, {"path": folder, "dirs": engine.list_dirs(m.cfg["remote"], folder)})
        except engine.StreamError as e:
            return self.error(400, str(e))
        except Exception as e:
            traceback.print_exc()
            return self.error(500, f"{type(e).__name__}: {e}")
        return self.error(404, "Not found.")

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        # Cross-site requests cannot set this header without a CORS preflight, which we never allow.
        if self.headers.get("X-Requested-With") != "drivestream":
            return self.error(403, "Forbidden.")
        try:
            data = self.body_json()
        except engine.StreamError as e:
            return self.error(400, str(e))
        if path == "/api/login":
            return self.login(data)
        if path == "/api/logout":
            self.server.sessions.drop(self.cookie(self.server.cookie_name))
            return self.send(200, {"ok": True}, headers={"Set-Cookie": self.session_cookie("", 0)})
        if not self.authed():
            return self.error(401, "Please sign in.")
        m = self.server.manager
        try:
            if path == "/api/add":
                if data.get("torrent_b64"):
                    try:
                        raw = base64.b64decode(data["torrent_b64"], validate=True)
                    except ValueError:
                        return self.error(400, "That file could not be read.")
                    return self.send(200, {"id": m.add_torrent_file(raw)})
                mode = data.get("mode") if data.get("mode") in ("auto", "direct", "ytdlp") else "auto"
                return self.send(200, {"id": m.add(str(data.get("link", "")), mode)})
            if path == "/api/discard":
                pid = str(data.get("id", "")).lower()
                if PROBE_ID.match(pid):
                    m.discard(pid)
                return self.send(200, {"ok": True})
            if path == "/api/jobs":
                pid = str(data.get("id", "")).lower()
                if not PROBE_ID.match(pid):
                    return self.error(400, "Bad id.")
                ids = [i for i in data.get("file_ids", []) if isinstance(i, int)]
                quality = data.get("quality") if isinstance(data.get("quality"), str) else None
                return self.send(200, {"id": m.create_job(pid, ids, str(data.get("dest", "")), quality)})
            if path == "/api/cookies":
                if data.get("clear"):
                    try:
                        os.remove(sources.COOKIES)
                    except FileNotFoundError:
                        pass
                    return self.send(200, {"ok": True})
                try:
                    raw = base64.b64decode(str(data.get("cookies_b64", "")), validate=True)
                except ValueError:
                    return self.error(400, "That file could not be read.")
                if not raw or len(raw) > MAX_COOKIES or b"\t" not in raw:
                    return self.error(400, "That doesn't look like a Netscape-format cookies.txt file.")
                fd = os.open(sources.COOKIES, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                return self.send(200, {"ok": True})
            if path == "/api/jobs/cancel":
                m.cancel(str(data.get("id", "")))
                return self.send(200, {"ok": True})
            if path == "/api/jobs/retry":
                return self.send(200, {"id": m.retry(str(data.get("id", "")))})
            if path == "/api/jobs/remove":
                m.remove(str(data.get("id", "")))
                return self.send(200, {"ok": True})
        except engine.StreamError as e:
            return self.error(400, str(e))
        except Exception as e:
            traceback.print_exc()
            return self.error(500, f"{type(e).__name__}: {e}")
        return self.error(404, "Not found.")

    def session_cookie(self, value, max_age):
        flags = "; Secure" if self.secure() else ""
        # Behind nginx at a sub-path (e.g. /drive/) the cookie must stay inside it, so it never
        # reaches the other site on the same domain.
        prefix = self.headers.get("X-Forwarded-Prefix", "")
        path = prefix.rstrip("/") + "/" if re.fullmatch(r"(/[A-Za-z0-9_-]+)+/?", prefix) else "/"
        return f"{self.server.cookie_name}={value}; Path={path}; Max-Age={max_age}; HttpOnly; SameSite=Strict{flags}"

    def login(self, data):
        ip = self.client_ip()
        s = self.server.sessions
        wait = s.locked_for(ip)
        if wait:
            return self.error(429, f"Too many wrong passwords. Try again in {wait // 60 + 1} minute(s).")
        stored = self.server.manager.cfg.get("password_hash")
        if not stored:
            return self.error(503, "No password is set yet. On the server run: python3 ~/drivestream/app.py set-password")
        if not check_password(str(data.get("password", "")), stored):
            s.failed(ip)
            time.sleep(1)
            return self.error(401, "Wrong password.")
        s.cleared(ip)
        return self.send(200, {"ok": True}, headers={"Set-Cookie": self.session_cookie(s.new(), SESSION_TTL)})

    def static(self, path):
        name = os.path.normpath(path.lstrip("/"))
        full = os.path.join(STATIC, name)
        if name.startswith("..") or not os.path.isfile(full):
            return self.error(404, "Not found.")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as fh:
            self.send(200, fh.read(), ctype)


def main():
    if sys.argv[1:] == ["set-password"]:
        return set_password_cli()
    os.makedirs(STATE, exist_ok=True)
    cfg = load_config()
    srv = ThreadingHTTPServer(LISTEN, Handler)
    srv.daemon_threads = True
    srv.manager = Manager(cfg)
    srv.sessions = Sessions()
    srv.cookie_name = "ds_session"
    print(f"Drive Stream on http://{LISTEN[0]}:{LISTEN[1]}  (password {'set' if cfg.get('password_hash') else 'NOT set'})",
          flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
