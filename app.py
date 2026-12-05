"""Drive Stream: a password-protected web page that streams downloads straight to Google Drive.

Runs on 127.0.0.1 only. Reach it through an SSH tunnel or a reverse proxy
(nginx) that adds HTTPS. Create the first admin (or reset any account's
password) with:  python3 app.py set-password <username>
Admins add and manage the other accounts on the page.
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

import destinations
import engine
import sources

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")
STATIC = os.path.join(HERE, "static")
CONFIG_PATH = os.path.join(STATE, "config.json")
JOBS_PATH = os.path.join(STATE, "jobs.json")
LOG_DIR = os.path.join(STATE, "logs")
TORRENT_DIR = os.path.join(STATE, "torrents")
SESSIONS_PATH = os.path.join(STATE, "sessions.json")

LISTEN = ("127.0.0.1", 8192)
SESSION_TTL = 12 * 3600            # "Remember me" off: also ends when the browser closes
REMEMBER_TTL = 30 * 24 * 3600     # "Remember me" on
MAX_BODY = 12 * 1024 * 1024
LOGIN_WINDOW, LOGIN_MAX_FAILS = 15 * 60, 5
IDLE_PROBE_TTL = 60 * 60     # drop links that were looked at but never queued
MAX_PARALLEL = 20            # worker threads (idle ones only wait); Settings picks how many may run
DEFAULT_PARALLEL = 3
MAX_CONNECTIONS = 16         # per downloaded file
DEFAULT_CONNECTIONS = 8
HEX40 = re.compile(r"^[0-9a-f]{40}$")
PROBE_ID = re.compile(r"^(?:[0-9a-f]{16}|[0-9a-f]{40})$")
MAX_COOKIES = 1024 * 1024
USER_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,31}$")
ROLES = ("admin", "user")
MIN_PASSWORD = 8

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


def set_password_cli(name):
    name = name.strip().lower()
    if not USER_NAME.match(name):
        sys.exit("Usernames are 2-32 characters: a-z, 0-9, dot, dash, underscore.")
    users = Users(load_config())
    new = users.get(name) is None
    pw = getpass.getpass(f"New password for {name}: ")
    if len(pw) < MIN_PASSWORD:
        sys.exit(f"Use at least {MIN_PASSWORD} characters.")
    if getpass.getpass("Repeat it: ") != pw:
        sys.exit("The passwords do not match.")
    if new:
        users.create(name, pw, "admin", "")
        print(f"Admin account {name} created.")
    else:
        users.update(name, None, password=pw, disabled=False)
        print(f"Password for {name} changed.")
    print("Restart the service to apply it:  systemctl --user restart drivestream")


# ------------------------------------------------------------------- users

class Users:
    """Accounts, kept in config.json as {"users": {name: {hash, role, folder, disabled, created}}}.

    role "admin" manages accounts and sees everyone's transfers; role "user" sees only their own.
    A non-empty folder confines that user's uploads and folder browsing to it.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self._dummy = None
        if "users" not in cfg:
            cfg["users"] = {}
            if cfg.get("password_hash"):     # single-password setup from before accounts existed
                cfg["users"]["admin"] = {"hash": cfg.pop("password_hash"), "role": "admin", "folder": "",
                                         "disabled": False, "created": time.time()}
            self._save()

    def _save(self):
        save_json(CONFIG_PATH, self.cfg)

    def get(self, name):
        u = self.cfg["users"].get(name or "")
        return dict(u, name=name) if u else None

    def first_admin(self):
        return next((n for n, u in self.cfg["users"].items() if u["role"] == "admin"), None)

    def check(self, name, pw):
        """The account if name and password match and it is enabled, else None (same cost either way)."""
        u = self.get(str(name).strip().lower())
        if u is None:
            if self._dummy is None:
                self._dummy = hash_password(secrets.token_hex(8))
            check_password(pw, self._dummy)
            return None
        return u if check_password(pw, u["hash"]) and not u.get("disabled") else None

    def public(self):
        return [{"name": n, "role": u["role"], "folder": u.get("folder", ""), "disabled": bool(u.get("disabled")),
                 "created": u.get("created")} for n, u in sorted(self.cfg["users"].items())]

    def _active_admins(self, users):
        return [n for n, u in users.items() if u["role"] == "admin" and not u.get("disabled")]

    def create(self, name, pw, role, folder):
        name = str(name).strip().lower()
        if not USER_NAME.match(name):
            raise engine.StreamError("Usernames are 2-32 characters: a-z, 0-9, dot, dash, underscore.")
        if role not in ROLES:
            raise engine.StreamError("Unknown role.")
        if len(pw) < MIN_PASSWORD:
            raise engine.StreamError(f"Passwords need at least {MIN_PASSWORD} characters.")
        with self.lock:
            if name in self.cfg["users"]:
                raise engine.StreamError("That username is taken.")
            self.cfg["users"][name] = {"hash": hash_password(pw), "role": role, "folder": safe_folder(folder),
                                       "disabled": False, "created": time.time()}
            self._save()
        return name

    def update(self, name, actor, password=None, role=None, folder=None, disabled=None):
        """Change an account. actor is the admin doing it (None from the command line)."""
        with self.lock:
            u = self.cfg["users"].get(name)
            if u is None:
                raise engine.StreamError("No such user.")
            after = dict(u)
            if role is not None:
                if role not in ROLES:
                    raise engine.StreamError("Unknown role.")
                after["role"] = role
            if disabled is not None:
                after["disabled"] = bool(disabled)
            if folder is not None:
                after["folder"] = safe_folder(folder)
            if password is not None:
                if len(password) < MIN_PASSWORD:
                    raise engine.StreamError(f"Passwords need at least {MIN_PASSWORD} characters.")
                after["hash"] = hash_password(password)
            if actor == name and ((u["role"] == "admin" and after["role"] != "admin") or after["disabled"]):
                raise engine.StreamError("You can't remove your own admin access or disable yourself.")
            if not self._active_admins(dict(self.cfg["users"], **{name: after})):
                raise engine.StreamError("There must always be at least one enabled admin.")
            self.cfg["users"][name] = after
            self._save()

    def delete(self, name, actor):
        with self.lock:
            if name not in self.cfg["users"]:
                raise engine.StreamError("No such user.")
            if name == actor:
                raise engine.StreamError("You can't delete your own account.")
            rest = {n: u for n, u in self.cfg["users"].items() if n != name}
            if not self._active_admins(rest):
                raise engine.StreamError("There must always be at least one enabled admin.")
            del self.cfg["users"][name]
            self._save()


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
    parts = [p for p in str(path).replace("\\", "/").split("/") if p.strip()]
    return "/".join(safe_part(p) for p in parts)


def join_folder(root, path):
    return "/".join(p for p in (root, path) if p)


def strip_root(path, root):
    """A path inside a user's folder, shown relative to it."""
    if not root or path is None:
        return path
    if path == root:
        return ""
    return path[len(root) + 1:] if path.startswith(root + "/") else path


def archive_link(path):
    """Direct download link for a file uploaded to Internet Archive (path is "<item>/<file path>")."""
    item, _, rest = path.partition("/")
    return f"https://archive.org/download/{urllib.parse.quote(item)}/{urllib.parse.quote(rest)}"


def is_admin(user):
    return user["role"] == "admin"


# -------------------------------------------------------------------- jobs

class Manager:
    """Links being looked at ("probes"), the job queue and the single worker."""

    def __init__(self, cfg, users, dests):
        self.cfg = cfg
        self.users = users
        self.dests = dests
        self.ts = engine.TorrServer()
        self.lock = threading.RLock()
        self.wake = threading.Condition(self.lock)
        self.probes = {}     # id -> probe (a pasted link whose file list is being worked out or picked)
        self.jobs = []
        self.running = {}    # job id -> its task that is running now
        self.peer_cache = {}
        for d in (LOG_DIR, TORRENT_DIR, sources.TMP_DIR):
            os.makedirs(d, exist_ok=True)
        shutil.rmtree(sources.TMP_DIR, ignore_errors=True)   # leftovers from a crash
        os.makedirs(sources.TMP_DIR, exist_ok=True)
        self._load_jobs()
        self.apply_connections()
        for i in range(MAX_PARALLEL):
            threading.Thread(target=self._worker, daemon=True, name=f"worker-{i}").start()
        threading.Thread(target=self._janitor, daemon=True).start()

    # persistence
    def _load_jobs(self):
        try:
            with open(JOBS_PATH) as fh:
                self.jobs = json.load(fh)
        except (FileNotFoundError, ValueError):
            self.jobs = []
        owner = self.users.first_admin()
        for j in self.jobs:
            j.setdefault("kind", "torrent")
            j.setdefault("owner", owner)     # jobs from before accounts existed
            if j["status"] == "running":
                # Cut off by a restart: queue it again. Finished files stay done; the file that was
                # in progress starts over (uploads can't be resumed half way).
                j["status"], j["started"] = "queued", None
                j.pop("cancel", None)
                for f in j["files"]:
                    if f["status"] == "running":
                        f["status"], f["done"], f["repaired"] = "queued", 0, 0

    def _save(self):
        save_json(JOBS_PATH, self.jobs)

    def capabilities(self):
        return {"ytdlp": sources.ytdlp_available(), "hosters": sources.hoster_supports("https://pixeldrain.com/u/x"),
                "mega": _has_module("Crypto"), "ffmpeg": shutil.which("ffmpeg") is not None,
                "cookies": os.path.exists(sources.COOKIES),
                "remotes": [r for r in sources.rclone_remotes()
                            if r != self.cfg["remote"].split(":")[0] and not r.startswith("dsd")]}

    # probes
    def _torrent_probe(self, h, link, owner):
        with self.lock:
            p = self.probes.setdefault(h, {"id": h, "kind": "torrent", "link": link, "hash": h,
                                           "created": time.time(), "layout": None, "owners": set()})
            p["owners"].add(owner)
        return p

    def _torrent_link(self, link, owner):
        if HEX40.match(link.lower()):
            link = "magnet:?xt=urn:btih:" + link.lower()
        if link.startswith("magnet:?") and not re.search(r"xt=urn:btih:[0-9a-fA-F]{40}", link):
            raise engine.StreamError("Only magnet links with a 40-character hex info hash are supported.")
        h = self.ts.add(link)
        self._torrent_probe(h, link, owner)
        return h

    def add_torrent_file(self, data, owner):
        h, raw = engine.info_from_torrent_file(data)
        layout = engine.Layout(raw)
        self.ts.upload(data)
        with open(os.path.join(TORRENT_DIR, h + ".torrent"), "wb") as fh:
            fh.write(data)
        p = self._torrent_probe(h, None, owner)
        with self.lock:
            p["layout"] = p["layout"] or layout
        return h

    def add(self, link, mode, user):
        link = link.strip()
        if not link:
            raise engine.StreamError("Paste a link first.")
        kind = sources.detect(link, mode)
        if kind == "torrent":
            return self._torrent_link(link, user["name"])
        if kind == "rclone" and not is_admin(user):
            # an rclone path can read anything on the server's remotes, including other users' folders
            raise engine.StreamError("Only admins can copy from rclone paths.")
        pid = secrets.token_hex(8)
        probe = {"id": pid, "kind": kind, "link": link, "mode": mode, "created": time.time(),
                 "state": "probing", "error": None, "result": None, "owners": {user["name"]}}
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

    def _probe_for(self, pid, user):
        """The probe if this user may see it (admins see all), else None."""
        with self.lock:
            p = self.probes.get(pid)
        if p is not None and (user is None or is_admin(user) or user["name"] in p["owners"]):
            return p
        return None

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

    def _probe_files(self, pid, user):
        """(probe, name, files with private data, extra) for a ready probe, else None."""
        p = self._probe_for(pid, user)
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

    def meta(self, pid, user):
        p = self._probe_for(pid, user)
        if p is None:
            raise engine.StreamError("That link is no longer loaded; add it again.")
        if p["kind"] != "torrent" and p["state"] == "error":
            return {"ready": False, "error": p["error"], "kind": p["kind"]}
        got = self._probe_files(pid, user)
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

    def discard(self, pid, user):
        with self.lock:
            p = self._probe_for(pid, user)
            if p is None or any(j.get("probe") == pid and j["status"] in ("queued", "running") for j in self.jobs):
                return
            p["owners"].discard(user["name"])
            if p["owners"] and not is_admin(user):
                return                  # someone else added the same torrent and is still looking at it
            self.probes.pop(pid, None)
        if p["kind"] == "torrent":
            self.ts.rem(pid)

    # jobs
    def create_job(self, pid, ids, dest, quality, user, target=None):
        got = self._probe_files(pid, user)
        if got is None:
            raise engine.StreamError("The file list is not ready yet.")
        p, name, files, extra = got
        by_id = {f["id"]: f for f in files}
        chosen = [by_id[i] for i in ids if i in by_id]
        if not chosen:
            raise engine.StreamError("Pick at least one file.")
        d = self.dests.for_user(target, user) if target else None
        if d is None:
            dest = join_folder(user.get("folder", ""), safe_folder(dest))
        elif d["type"] in destinations.RCLONE_TYPES:
            dest = safe_folder(dest)
            if d["type"] == "archive":
                if not dest:
                    raise engine.StreamError("Enter an Internet Archive item name (it becomes archive.org/details/<name>).")
                destinations.check_archive_item(dest)
        else:
            dest = ""                   # file hosts keep plain file names
            if d["type"] in ("buzzheavier", "telegram") and p["kind"] != "ytdlp" and \
                    any(f["length"] is None for f in chosen):
                raise engine.StreamError(f"{destinations.TYPES[d['type']]} needs each file's size in advance, "
                                         "and this link doesn't say how big some files are. Pick another destination.")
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
            job = {"id": secrets.token_hex(6), "owner": user["name"], "kind": p["kind"], "probe": pid,
                   "hash": p.get("hash"),
                   "name": name, "link": p["link"], "mode": p.get("mode", "auto"), "dest": dest,
                   "quality": quality if p["kind"] == "ytdlp" else None,
                   "status": "queued", "created": time.time(), "started": None, "finished": None,
                   "error": None, "files": jfiles, "retry_of": None,
                   "target": d["id"] if d else None, "target_label": d["label"] if d else None,
                   "target_type": d["type"] if d else None}
            self.jobs.append(job)
            self._save()
            self.wake.notify_all()
        return job["id"]

    def _find(self, jid, user):
        for j in self.jobs:
            if j["id"] == jid and (is_admin(user) or j.get("owner") == user["name"]):
                return j
        raise engine.StreamError("No such job.")

    def cancel(self, jid, user):
        with self.lock:
            j = self._find(jid, user)
            if j["status"] == "queued":
                j["status"] = "cancelled"
                j["finished"] = time.time()
                for f in j["files"]:
                    if f["status"] == "queued":
                        f["status"] = "cancelled"
                self._save()
            elif j["status"] == "running":
                j["cancel"] = True
                tr = self.running.get(j["id"])
                if tr is not None:
                    tr.abort()

    def retry(self, jid, user):
        """Queue the unfinished files of a job again (it stays the original owner's job)."""
        with self.lock:
            j = self._find(jid, user)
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
                    self.add_torrent_file(fh.read(), j["owner"])
            else:
                self._torrent_link(j["link"] or j["hash"], j["owner"])
        keep = ("id", "path", "remote", "length", "data", "remote_dir")
        files = [{k: f[k] for k in keep if k in f} |
                 {"status": "queued", "done": 0, "repaired": 0, "error": None, "md5": None} for f in todo]
        with self.lock:
            job = {k: j.get(k) for k in ("owner", "kind", "probe", "hash", "name", "link", "mode", "dest", "quality",
                                         "target", "target_label", "target_type", "host_ctx")}
            job.update(id=secrets.token_hex(6), status="queued", created=time.time(), started=None,
                       finished=None, error=None, files=files, retry_of=jid)
            job["kind"] = kind
            self.jobs.append(job)
            self._save()
            self.wake.notify_all()
        return job["id"]

    def remove(self, jid, user):
        with self.lock:
            j = self._find(jid, user)
            if j["status"] in ("queued", "running"):
                raise engine.StreamError("Cancel the job first.")
            self.jobs.remove(j)
            self._save()

    def apply_connections(self):
        try:
            n = int(self.cfg.get("connections", DEFAULT_CONNECTIONS))
        except (TypeError, ValueError):
            n = DEFAULT_CONNECTIONS
        sources.CONNECTIONS = max(1, min(MAX_CONNECTIONS, n))
        return sources.CONNECTIONS

    def parallel(self):
        try:
            return max(1, min(MAX_PARALLEL, int(self.cfg.get("parallel", DEFAULT_PARALLEL))))
        except (TypeError, ValueError):
            return DEFAULT_PARALLEL

    def _next_job(self):
        """The oldest queued job that may start now, or None. Call with the lock held."""
        active = [j for j in self.jobs if j["status"] == "running"]
        if len(active) >= self.parallel():
            return None
        video_running = any(j["kind"] == "ytdlp" for j in active)
        for j in self.jobs:
            # Videos need temporary disk; one at a time keeps the free-space check honest.
            if j["status"] == "queued" and not (j["kind"] == "ytdlp" and video_running):
                return j
        return None

    def _worker(self):
        while True:
            with self.lock:
                job = self._next_job()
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
                self.running.pop(job["id"], None)
                self._save()
                self.wake.notify_all()          # a slot is free
                still_needed = any(j.get("probe") == job.get("probe") and j["status"] in ("queued", "running")
                                   for j in self.jobs)
                if not still_needed:
                    self.probes.pop(job.get("probe"), None)
            if job["kind"] == "torrent" and not still_needed:
                self.ts.rem(job["hash"])

    def _remote(self, job):
        """rclone remote (or file-host pseudo remote) this job uploads to."""
        if job.get("target"):
            return destinations.Store.remote(self.dests.get(job["target"]))
        return self.cfg["remote"]

    def _task(self, job, f, log_path, layout):
        remote = self._remote(job)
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
            return sources.GdriveTask(log_path, self.cfg["remote"], d["file_id"], d.get("md5"), f["length"],
                                      remote + f["remote"])
        if kind == "mega":
            return sources.MegaTask(log_path, d["handle"], d["key"], d.get("folder"), f["length"], remote + f["remote"])
        if kind == "rclone":
            return sources.RcloneTask(log_path, d["src"], f["length"], remote + f["remote"])
        raise engine.StreamError(f"Unknown source type {kind}.")

    def _file_link(self, job, f):
        """A link for a finished file when the upload itself didn't give one (Drive, Internet Archive)."""
        t = job.get("target_type")
        if t == "archive":
            return archive_link(f["remote"])
        if t in (None, "gdrive"):
            fid = engine.drive_file_id(self._remote(job) + f["remote"])
            return f"https://drive.google.com/file/d/{fid}/view" if fid else None
        if t == "mega":
            return engine.share_link(self._remote(job) + f["remote"])
        return None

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

    def _ensure_torrent(self, job):
        """Make sure TorrServer has the job's torrent (it may have been dropped, e.g. after a restart)."""
        tpath = os.path.join(TORRENT_DIR, job["hash"] + ".torrent")
        if os.path.exists(tpath):
            with open(tpath, "rb") as fh:
                self.ts.upload(fh.read())
        else:
            self.ts.add(job["link"] or "magnet:?xt=urn:btih:" + job["hash"])

    def _run_job(self, job):
        layout = None
        if job["kind"] == "torrent":
            h = job["hash"]
            self._ensure_torrent(job)
            deadline = time.time() + 600
            while layout is None:
                if job.get("cancel"):
                    break
                if time.time() > deadline:
                    raise engine.StreamError("Timed out waiting for the torrent's metadata.")
                self._torrent_probe(h, job["link"], job.get("owner"))
                with self.lock:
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
                    tr.host_ctx = job.setdefault("host_ctx", {})     # e.g. one GoFile folder per transfer
                    with self.lock:
                        self.running[job["id"]] = tr
                    f["md5"] = tr.run()
                    if getattr(tr, "remote_path", None) and job["kind"] == "ytdlp":
                        f["remote"] = tr.remote_path.split(":", 1)[1]
                        f["length"] = tr.size
                    f["url"] = getattr(tr, "result_url", None) or self._file_link(job, f)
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
                self.running.pop(job["id"], None)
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

    def snapshot(self, user=None):
        """Jobs as the page sees them: admins get everyone's, users their own, with paths inside their folder."""
        user_root = "" if user is None or is_admin(user) else user.get("folder", "")
        with self.lock:
            out = []
            for j in reversed(self.jobs):
                if user is not None and not is_admin(user) and j.get("owner") != user["name"]:
                    continue
                d = {k: v for k, v in j.items() if k not in ("link", "cancel", "probe", "host_ctx")}
                d["files"] = [{k: v for k, v in f.items() if k not in ("data", "remote_dir")} for f in j["files"]]
                root = "" if j.get("target") else user_root
                for f in d["files"]:
                    if f["status"] == "done" and not f.get("url") and j.get("target_type") == "archive":
                        f["url"] = archive_link(f["remote"])      # uploads from before links were saved
                    if not j.get("target") and user is not None and not is_admin(user):
                        f.pop("url", None)      # the server's Drive only opens for its owner
                if root:
                    d["dest"] = strip_root(d["dest"], root)
                    for f in d["files"]:
                        f["remote"] = strip_root(f["remote"], root)
                tr = self.running.get(j["id"])
                if tr is not None:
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
    """Signed-in browsers. Saved to disk (only a hash of each token) so a restart doesn't sign anyone out."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fails = {}
        try:
            with open(SESSIONS_PATH) as fh:
                self.tokens = {k: v for k, v in json.load(fh).items() if v["exp"] > time.time()}
        except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
            self.tokens = {}

    @staticmethod
    def _key(tok):
        return hashlib.sha256((tok or "").encode()).hexdigest()

    def _save(self):
        now = time.time()
        self.tokens = {k: v for k, v in self.tokens.items() if v["exp"] > now}
        save_json(SESSIONS_PATH, self.tokens)

    def new(self, user, remember):
        tok = secrets.token_urlsafe(32)
        with self.lock:
            self.tokens[self._key(tok)] = {"user": user, "exp": time.time() + (REMEMBER_TTL if remember else SESSION_TTL)}
            self._save()
        return tok

    def user(self, tok):
        """The username a session token belongs to, or None."""
        if not tok:
            return None
        with self.lock:
            s = self.tokens.get(self._key(tok))
            return s["user"] if s and s["exp"] > time.time() else None

    def drop(self, tok):
        with self.lock:
            if self.tokens.pop(self._key(tok), None):
                self._save()

    def drop_user(self, user, keep=None):
        """Sign a user out everywhere (except the session `keep`)."""
        k = self._key(keep) if keep else None
        with self.lock:
            self.tokens = {t: v for t, v in self.tokens.items() if v["user"] != user or t == k}
            self._save()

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

    def public_base(self):
        """This app's own URL as the browser sees it, e.g. https://example.com/drive/."""
        proto = "https" if self.secure() else "http"
        prefix = self.headers.get("X-Forwarded-Prefix", "")
        prefix = prefix.rstrip("/") + "/" if re.fullmatch(r"(/[A-Za-z0-9_-]+)+/?", prefix) else "/"
        host = re.sub(r"[^A-Za-z0-9.:\[\]-]", "", self.headers.get("Host", "localhost"))
        return f"{proto}://{host}{prefix}"

    def google_redirect_uri(self):
        return self.public_base() + "oauth/google/callback"

    def oauth_callback(self, q):
        """Google sends the browser back here. Cookies may be missing (SameSite), so the state identifies the user."""
        dests = self.server.dests
        try:
            if q.get("error"):
                raise engine.StreamError("Google sign-in was cancelled." if q["error"][0] == "access_denied"
                                         else f"Google sign-in failed: {q['error'][0]}")
            dests.google_finish((q.get("state") or [""])[0], (q.get("code") or [""])[0])
            target = "../../?connected=google"
        except engine.StreamError as e:
            target = "../../?oauth_error=" + urllib.parse.quote(str(e)[:300])
        except Exception as e:
            traceback.print_exc()
            target = "../../?oauth_error=" + urllib.parse.quote(f"{type(e).__name__}: {e}"[:300])
        return self.send(302, b"", "text/plain", headers={"Location": target})

    def settings(self):
        g = self.server.manager.cfg.get("google_oauth") or {}
        t = self.server.manager.cfg.get("telegram") or {}
        return {"google": {"client_id": g.get("client_id", ""), "has_secret": bool(g.get("client_secret")),
                           "redirect_uri": self.google_redirect_uri()},
                "telegram": {"api_id": str(t.get("api_id", "")), "has_hash": bool(t.get("api_hash")),
                             "has_token": bool(t.get("bot_token"))},
                "parallel": self.server.manager.parallel(), "max_parallel": MAX_PARALLEL,
                "connections": sources.CONNECTIONS, "max_connections": MAX_CONNECTIONS}

    def save_settings(self, data):
        users = self.server.users
        cfg = self.server.manager.cfg
        with users.lock:
            g = dict(cfg.get("google_oauth") or {})
            if "google_client_id" in data:
                g["client_id"] = str(data["google_client_id"]).strip()
            if data.get("google_client_secret"):
                g["client_secret"] = str(data["google_client_secret"]).strip()
            cfg["google_oauth"] = g
            t = dict(cfg.get("telegram") or {})
            if "telegram_api_id" in data:
                api_id = str(data["telegram_api_id"]).strip()
                if api_id and not api_id.isdigit():
                    raise engine.StreamError("The Telegram API ID is a number (from my.telegram.org).")
                t["api_id"] = api_id
            if data.get("telegram_api_hash"):
                t["api_hash"] = str(data["telegram_api_hash"]).strip()
            if data.get("telegram_bot_token"):
                t["bot_token"] = str(data["telegram_bot_token"]).strip()
            cfg["telegram"] = t
            if "parallel" in data:
                try:
                    n = int(data["parallel"])
                except (TypeError, ValueError):
                    raise engine.StreamError("Transfers at once must be a number.")
                cfg["parallel"] = max(1, min(MAX_PARALLEL, n))
            if "connections" in data:
                try:
                    n = int(data["connections"])
                except (TypeError, ValueError):
                    raise engine.StreamError("Connections per file must be a number.")
                cfg["connections"] = max(1, min(MAX_CONNECTIONS, n))
            users._save()
        m = self.server.manager
        m.apply_connections()
        with m.lock:
            m.wake.notify_all()             # start queued jobs now if the limit went up

    def current_user(self):
        """The signed-in, enabled account for this request, or None."""
        name = self.server.sessions.user(self.cookie(self.server.cookie_name))
        u = self.server.users.get(name)
        return u if u and not u.get("disabled") else None

    # routing
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        if path == "/":
            path = "/index.html"
        if path == "/oauth/google/callback":
            return self.oauth_callback(urllib.parse.parse_qs(url.query))
        if not path.startswith("/api/"):
            return self.static(path)
        user = self.current_user()
        if user is None:
            return self.error(401, "Please sign in.")
        q = urllib.parse.parse_qs(url.query)
        m = self.server.manager
        root = "" if is_admin(user) else user.get("folder", "")
        try:
            if path == "/api/me":
                return self.send(200, {"user": user["name"], "role": user["role"], "folder": root,
                                       "default_dest": m.cfg["default_dest"]})
            if path == "/api/meta":
                pid = (q.get("id") or [""])[0].lower()
                if not PROBE_ID.match(pid):
                    return self.error(400, "Bad id.")
                return self.send(200, m.meta(pid, user))
            if path == "/api/capabilities":
                caps = m.capabilities()
                if not is_admin(user):
                    caps["remotes"] = []
                return self.send(200, caps)
            if path == "/api/jobs":
                return self.send(200, {"jobs": m.snapshot(user)})
            if path == "/api/destinations":
                import tg
                return self.send(200, {"items": self.server.dests.public(user["name"]),
                                       "google": self.server.dests.google_ready(), "telegram": tg.configured(m.cfg)})
            if path == "/api/oauth/google/start":
                return self.send(200, {"url": self.server.dests.google_start(user, self.google_redirect_uri())})
            if path == "/api/settings":
                if not is_admin(user):
                    return self.error(403, "Only admins can change settings.")
                return self.send(200, self.settings())
            if path == "/api/dirs":
                folder = safe_folder((q.get("path") or [""])[0])
                target = (q.get("target") or [""])[0]
                if target:
                    d = self.server.dests.for_user(target, user)
                    if d["type"] not in ("gdrive", "mega"):
                        return self.error(400, "That destination has no folders to browse.")
                    return self.send(200, {"path": folder, "dirs": engine.list_dirs(destinations.Store.remote(d), folder)})
                try:
                    dirs = engine.list_dirs(m.cfg["remote"], join_folder(root, folder))
                except engine.StreamError:
                    if root and not folder:
                        dirs = []           # the user's folder is created by their first upload
                    else:
                        raise
                return self.send(200, {"path": folder, "dirs": dirs})
            if path == "/api/users":
                if not is_admin(user):
                    return self.error(403, "Only admins can manage users.")
                return self.send(200, {"users": self.server.users.public()})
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
        user = self.current_user()
        if user is None:
            return self.error(401, "Please sign in.")
        m = self.server.manager
        users = self.server.users
        try:
            if path == "/api/add":
                if data.get("torrent_b64"):
                    try:
                        raw = base64.b64decode(data["torrent_b64"], validate=True)
                    except ValueError:
                        return self.error(400, "That file could not be read.")
                    return self.send(200, {"id": m.add_torrent_file(raw, user["name"])})
                mode = data.get("mode") if data.get("mode") in ("auto", "direct", "ytdlp") else "auto"
                return self.send(200, {"id": m.add(str(data.get("link", "")), mode, user)})
            if path == "/api/discard":
                pid = str(data.get("id", "")).lower()
                if PROBE_ID.match(pid):
                    m.discard(pid, user)
                return self.send(200, {"ok": True})
            if path == "/api/jobs":
                pid = str(data.get("id", "")).lower()
                if not PROBE_ID.match(pid):
                    return self.error(400, "Bad id.")
                ids = [i for i in data.get("file_ids", []) if isinstance(i, int)]
                quality = data.get("quality") if isinstance(data.get("quality"), str) else None
                target = str(data["target"]) if data.get("target") else None
                return self.send(200, {"id": m.create_job(pid, ids, str(data.get("dest", "")), quality, user, target)})
            if path == "/api/destinations/add":
                dests = self.server.dests
                typ, label = data.get("type"), str(data.get("label", "")).strip()
                if typ in ("gofile", "buzzheavier", "pixeldrain"):
                    d = dests.add_key(user["name"], typ, str(data.get("key", "")), label)
                elif typ == "mega":
                    d = dests.add_mega(user["name"], str(data.get("email", "")), str(data.get("password", "")), label)
                elif typ == "archive":
                    d = dests.add_archive(user["name"], str(data.get("access", "")), str(data.get("secret", "")), label)
                elif typ == "telegram":
                    d = dests.add_telegram(user["name"], str(data.get("chat", "")), label)
                else:
                    return self.error(400, "Unknown destination type.")
                return self.send(200, {"id": d["id"]})
            if path == "/api/destinations/remove":
                self.server.dests.remove(str(data.get("id", "")), user)
                return self.send(200, {"ok": True})
            if path == "/api/jobs/cancel":
                m.cancel(str(data.get("id", "")), user)
                return self.send(200, {"ok": True})
            if path == "/api/jobs/retry":
                return self.send(200, {"id": m.retry(str(data.get("id", "")), user)})
            if path == "/api/jobs/remove":
                m.remove(str(data.get("id", "")), user)
                return self.send(200, {"ok": True})
            if path == "/api/password":
                if not check_password(str(data.get("current", "")), user["hash"]):
                    return self.error(400, "Your current password is wrong.")
                users.update(user["name"], user["name"], password=str(data.get("new", "")))
                self.server.sessions.drop_user(user["name"], keep=self.cookie(self.server.cookie_name))
                return self.send(200, {"ok": True})
            if not is_admin(user):
                if path in ("/api/cookies", "/api/settings") or path.startswith("/api/users"):
                    return self.error(403, "Only admins can do that.")
                return self.error(404, "Not found.")
            # ---- admin only below
            if path == "/api/settings":
                self.save_settings(data)
                return self.send(200, self.settings())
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
            if path == "/api/users/create":
                role = data.get("role") if data.get("role") in ROLES else "user"
                name = users.create(str(data.get("name", "")), str(data.get("password", "")), role,
                                    str(data.get("folder", "")))
                return self.send(200, {"name": name})
            if path == "/api/users/update":
                name = str(data.get("name", ""))
                pw = data.get("password")
                users.update(name, user["name"],
                             password=str(pw) if pw else None,
                             role=data.get("role") if "role" in data else None,
                             folder=str(data["folder"]) if "folder" in data else None,
                             disabled=bool(data["disabled"]) if "disabled" in data else None)
                if pw or data.get("disabled"):
                    # a reset password or a disabled account signs that user out everywhere
                    self.server.sessions.drop_user(name, keep=self.cookie(self.server.cookie_name))
                return self.send(200, {"ok": True})
            if path == "/api/users/delete":
                name = str(data.get("name", ""))
                users.delete(name, user["name"])
                self.server.sessions.drop_user(name)
                self.server.dests.remove_owner(name)
                return self.send(200, {"ok": True})
        except engine.StreamError as e:
            return self.error(400, str(e))
        except Exception as e:
            traceback.print_exc()
            return self.error(500, f"{type(e).__name__}: {e}")
        return self.error(404, "Not found.")

    def session_cookie(self, value, max_age):
        """max_age None: a browser-session cookie, gone when the browser closes."""
        flags = "; Secure" if self.secure() else ""
        if max_age is not None:
            flags = f"; Max-Age={max_age}" + flags
        # Behind nginx at a sub-path (e.g. /drive/) the cookie must stay inside it, so it never
        # reaches the other site on the same domain.
        prefix = self.headers.get("X-Forwarded-Prefix", "")
        path = prefix.rstrip("/") + "/" if re.fullmatch(r"(/[A-Za-z0-9_-]+)+/?", prefix) else "/"
        return f"{self.server.cookie_name}={value}; Path={path}; HttpOnly; SameSite=Strict{flags}"

    def login(self, data):
        ip = self.client_ip()
        s = self.server.sessions
        wait = s.locked_for(ip)
        if wait:
            return self.error(429, f"Too many wrong passwords. Try again in {wait // 60 + 1} minute(s).")
        if not self.server.users.cfg["users"]:
            return self.error(503, "No accounts yet. On the server run: python3 ~/drivestream/app.py set-password <username>")
        u = self.server.users.check(str(data.get("username", "")), str(data.get("password", "")))
        if u is None:
            s.failed(ip)
            time.sleep(1)
            return self.error(401, "Wrong username or password.")
        s.cleared(ip)
        remember = bool(data.get("remember"))
        cookie = self.session_cookie(s.new(u["name"], remember), REMEMBER_TTL if remember else None)
        return self.send(200, {"ok": True}, headers={"Set-Cookie": cookie})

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
    if sys.argv[1:2] == ["set-password"]:
        if len(sys.argv) != 3:
            sys.exit("usage: app.py set-password <username>   (creates an admin account if it doesn't exist)")
        return set_password_cli(sys.argv[2])
    os.makedirs(STATE, exist_ok=True)
    cfg = load_config()
    srv = ThreadingHTTPServer(LISTEN, Handler)
    srv.daemon_threads = True
    srv.users = Users(cfg)
    srv.dests = destinations.Store(cfg)
    srv.manager = Manager(cfg, srv.users, srv.dests)
    srv.sessions = Sessions()
    srv.cookie_name = "ds_session"
    print(f"Drive Stream on http://{LISTEN[0]}:{LISTEN[1]}  ({len(cfg['users'])} account(s))", flush=True)
    srv.serve_forever()

if __name__ == "__main__":
    main()
