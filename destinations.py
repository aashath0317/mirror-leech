"""Where finished files can go besides the server's own Google Drive.

Each user keeps their own list of destinations:

  gdrive       their own Google Drive, connected with Google sign-in (scope drive.file:
               the app only sees files and folders it created)
  mega         a Mega account (email + password), via rclone
  archive      Internet Archive (S3-style keys from archive.org/account/s3.php), via rclone
  gofile       GoFile, as a guest or with an account token
  buzzheavier  BuzzHeavier, anonymous (files expire after a few days) or with an account ID
  pixeldrain   Pixeldrain, with an API key
  telegram     a Telegram chat or channel, sent by the server's bot (see tg.py)

rclone-backed ones get a remote in the server's rclone config called "dsd<id>".
The others get a pseudo remote "dsh<id>" that engine.Upload routes to the
uploaders below. Credentials stay on the server and are never sent back to the page.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import engine
from engine import StreamError

HERE = os.path.dirname(os.path.abspath(__file__))
STORE_PATH = os.path.join(HERE, "state", "destinations.json")
UA = "DriveStream/1.0"

TYPES = {
    "gdrive": "Google Drive", "mega": "Mega", "archive": "Internet Archive", "gofile": "GoFile",
    "buzzheavier": "BuzzHeavier", "pixeldrain": "Pixeldrain", "telegram": "Telegram",
}
RCLONE_TYPES = ("gdrive", "mega", "archive")      # keep folders; the rest get flat file names

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/drive.file openid email"
OAUTH_TTL = 15 * 60
CFG = {}                    # the app config, set by Store (tg.py reads the bot settings from it)


def _save_json(path, data):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)


def _http_json(url, headers=None, data=None, method=None, timeout=60):
    """(status, parsed JSON or None) without raising on HTTP errors."""
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, body = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read()
    except (OSError, urllib.error.URLError) as e:
        raise StreamError(f"could not reach {urllib.parse.urlsplit(url).netloc}: {e}")
    try:
        return status, json.loads(body or b"null")
    except ValueError:
        return status, None


def _rclone(*args, stdin=None, timeout=120):
    out = subprocess.run(["rclone", *args], input=stdin, capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise StreamError((out.stderr.strip().splitlines() or ["rclone failed"])[-1])
    return out.stdout


# ----------------------------------------------------------------- the store

class Store:
    def __init__(self, cfg):
        global CFG
        CFG = self.cfg = cfg               # app config; holds the Google and Telegram settings
        self.lock = threading.RLock()
        self.pending = {}                  # Google sign-in state -> {user, redirect_uri, exp}
        try:
            with open(STORE_PATH) as fh:
                self.items = json.load(fh)
        except (FileNotFoundError, ValueError):
            self.items = {}
        for d in self.items.values():
            self._register(d)

    def _save(self):
        _save_json(STORE_PATH, self.items)

    # what the page sees
    def public(self, owner):
        out = []
        for d in sorted(self.items.values(), key=lambda d: d["created"]):
            if d["owner"] == owner:
                out.append({"id": d["id"], "type": d["type"], "type_label": TYPES[d["type"]], "label": d["label"],
                            "folders": d["type"] in RCLONE_TYPES, "browse": d["type"] in ("gdrive", "mega"),
                            "needs_size": d["type"] in ("buzzheavier", "telegram"), "created": d["created"]})
        return out

    def for_user(self, did, user):
        with self.lock:
            d = self.items.get(did)
        if d is None or d["owner"] != user["name"]:
            raise StreamError("That destination doesn't exist any more.")
        return d

    def get(self, did):
        with self.lock:
            d = self.items.get(did)
        if d is None:
            raise StreamError("The destination for this transfer was removed.")
        return d

    @staticmethod
    def remote(d):
        return ("dsd" if d["type"] in RCLONE_TYPES else "dsh") + d["id"] + ":"

    def _register(self, d):
        if d["type"] not in RCLONE_TYPES:
            engine.HOST_UPLOADERS["dsh" + d["id"]] = lambda task, path, size, d=d: UPLOADERS[d["type"]](task, path, size, d)

    def _add(self, owner, typ, label, secret, extra=None):
        return self._add_with_id(secrets.token_hex(5), owner, typ, label, secret, extra)

    def remove(self, did, user):
        d = self.for_user(did, user)
        self._drop(d)

    def remove_owner(self, owner):
        for d in [d for d in self.items.values() if d["owner"] == owner]:
            self._drop(d)

    def _drop(self, d):
        if d["type"] in RCLONE_TYPES:
            try:
                _rclone("config", "delete", "dsd" + d["id"])
            except StreamError:
                pass
        engine.HOST_UPLOADERS.pop("dsh" + d["id"], None)
        with self.lock:
            self.items.pop(d["id"], None)
            self._save()

    # adding hosts that use a key or token
    def add_key(self, owner, typ, key, label):
        key = (key or "").strip()
        if typ == "pixeldrain":
            if not key:
                raise StreamError("Pixeldrain needs an API key (pixeldrain.com/user/api_keys).")
            st, body = _http_json("https://pixeldrain.com/api/user", {"Authorization": _basic(key)})
            if st != 200:
                raise StreamError("Pixeldrain didn't accept that API key.")
            default = f"Pixeldrain · {(body or {}).get('username', 'account')}"
        elif typ == "gofile":
            default = "GoFile · guest"
            if key:
                st, body = _http_json("https://api.gofile.io/accounts/getid", {"Authorization": "Bearer " + key})
                if st != 200 or (body or {}).get("status") != "ok":
                    raise StreamError("GoFile didn't accept that account token (gofile.io/myprofile).")
                default = "GoFile · account"
        elif typ == "buzzheavier":
            default = "BuzzHeavier · anonymous"
            if key:
                st, body = _http_json("https://buzzheavier.com/api/account", {"Authorization": "Bearer " + key})
                if st != 200:
                    raise StreamError("BuzzHeavier didn't accept that account ID (buzzheavier.com/settings).")
                default = "BuzzHeavier · account"
        else:
            raise StreamError("Unknown destination type.")
        return self._add(owner, typ, label or default, key)

    def add_mega(self, owner, email, password, label):
        email = (email or "").strip()
        if not email or not password:
            raise StreamError("Enter your Mega email and password.")
        did = secrets.token_hex(5)
        name = "dsd" + did
        obscured = _rclone("obscure", "-", stdin=password).strip()
        _rclone("config", "create", name, "mega", f"user={email}", f"pass={obscured}", "--no-obscure",
                "--non-interactive")
        try:
            _rclone("about", name + ":", timeout=120)
        except StreamError as e:
            _rclone("config", "delete", name)
            raise StreamError(f"Mega login failed: {e}")
        return self._add_with_id(did, owner, "mega", label or f"Mega · {email}", None)

    def add_archive(self, owner, access, secret, label):
        access, secret = (access or "").strip(), (secret or "").strip()
        if not access or not secret:
            raise StreamError("Enter both keys from archive.org/account/s3.php.")
        st, _ = _http_json("https://s3.us.archive.org/?check_auth=1", {"Authorization": f"LOW {access}:{secret}"})
        if st in (401, 403):
            raise StreamError("Internet Archive didn't accept those keys.")
        did = secrets.token_hex(5)
        _rclone("config", "create", "dsd" + did, "internetarchive", f"access_key_id={access}",
                f"secret_access_key={secret}", "--non-interactive")
        return self._add_with_id(did, owner, "archive", label or "Internet Archive", None)

    def add_telegram(self, owner, chat, label):
        import tg
        chat = (chat or "").strip()
        if not chat:
            raise StreamError("Enter the chat: @channelname, or a numeric ID like -1001234567890.")
        title = tg.check_chat(self.cfg, chat)
        return self._add(owner, "telegram", label or f"Telegram · {title}", None, {"chat": chat})

    def _add_with_id(self, did, owner, typ, label, secret, extra=None):
        d = {"id": did, "owner": owner, "type": typ, "label": label[:80], "secret": secret,
             "created": time.time(), **(extra or {})}
        with self.lock:
            self.items[did] = d
            self._save()
        self._register(d)
        return d

    # Google sign-in
    def google_ready(self):
        g = self.cfg.get("google_oauth") or {}
        return bool(g.get("client_id") and g.get("client_secret"))

    def google_start(self, user, redirect_uri):
        if not self.google_ready():
            raise StreamError("Google sign-in isn't set up yet. An admin has to add a Google OAuth client first.")
        state = secrets.token_urlsafe(24)
        now = time.time()
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if v["exp"] > now}
            self.pending[state] = {"user": user["name"], "redirect_uri": redirect_uri, "exp": now + OAUTH_TTL}
        q = {"client_id": self.cfg["google_oauth"]["client_id"], "redirect_uri": redirect_uri,
             "response_type": "code", "scope": GOOGLE_SCOPE, "access_type": "offline",
             "prompt": "consent select_account", "include_granted_scopes": "true", "state": state}
        return GOOGLE_AUTH + "?" + urllib.parse.urlencode(q)

    def google_finish(self, state, code):
        """Swap the sign-in code for tokens and save the Drive. Returns the owner's username."""
        with self.lock:
            p = self.pending.pop(state or "", None)
        if p is None or p["exp"] < time.time():
            raise StreamError("That Google sign-in expired or was already used. Try again.")
        g = self.cfg["google_oauth"]
        body = urllib.parse.urlencode({"code": code, "client_id": g["client_id"], "client_secret": g["client_secret"],
                                       "redirect_uri": p["redirect_uri"], "grant_type": "authorization_code"}).encode()
        st, tok = _http_json(GOOGLE_TOKEN, {"Content-Type": "application/x-www-form-urlencoded"}, body)
        if st != 200 or not tok or "access_token" not in tok:
            raise StreamError("Google refused the sign-in: " + str((tok or {}).get("error_description") or
                                                                   (tok or {}).get("error") or st))
        if "drive.file" not in tok.get("scope", ""):
            raise StreamError("Google Drive access wasn't granted. Try again and tick the Drive permission.")
        if not tok.get("refresh_token"):
            raise StreamError("Google didn't return a long-lived token. Remove Drive Stream's access in your "
                              "Google account settings (Security → Third-party access) and connect again.")
        email = _id_token_email(tok.get("id_token")) or "Google account"
        expiry = (datetime.now(timezone.utc) + timedelta(seconds=int(tok.get("expires_in", 3600)) - 60))
        rtok = json.dumps({"access_token": tok["access_token"], "token_type": "Bearer",
                           "refresh_token": tok["refresh_token"], "expiry": expiry.isoformat()})
        # Connecting the same Google account again just refreshes its token.
        same = next((d for d in self.items.values()
                     if d["owner"] == p["user"] and d["type"] == "gdrive" and d.get("email") == email), None)
        did = same["id"] if same else secrets.token_hex(5)
        _rclone("config", "create", "dsd" + did, "drive", f"client_id={g['client_id']}",
                f"client_secret={g['client_secret']}", "scope=drive.file", f"token={rtok}", "--non-interactive")
        if not same:
            self._add_with_id(did, p["user"], "gdrive", f"Google Drive · {email}", None, {"email": email})
        return p["user"]


def _id_token_email(id_token):
    # The token came straight from Google over HTTPS, so its payload can be read without checking the signature.
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email")
    except (AttributeError, IndexError, ValueError):
        return None


def check_archive_item(dest):
    """Checks that the item (first folder of the path) is a valid, unused archive.org identifier.

    Item names are global on archive.org, so a name like "Torrents" is almost always taken
    by someone else, and the upload would fail only after streaming had started.
    """
    item = dest.split("/", 1)[0]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{4,99}", item):
        raise StreamError("Internet Archive item names are 5-100 characters: letters, numbers, dot, dash "
                          "and underscore, starting with a letter or number.")
    st, body = _http_json("https://archive.org/services/check_identifier.php?"
                          + urllib.parse.urlencode({"output": "json", "identifier": item}))
    if st == 200 and (body or {}).get("code") == "not_available":
        raise StreamError(f'The item name "{item}" is already taken on archive.org (names are shared by '
                          "everyone there). Use a new, unique name.")
    return dest


def _basic(key):
    return "Basic " + base64.b64encode(b":" + key.encode()).decode()


def file_name(remote_path):
    return remote_path.split(":", 1)[-1].rstrip("/").rsplit("/", 1)[-1] or "file"


# ------------------------------------------------------------ host uploads

class HostUpload:
    """Streams one file to a host's HTTP upload API, with the same interface as engine.RcloneUpload.

    Hosts drop an upload whose body never completes, so abandoning one before
    finish() leaves nothing behind.
    """
    netloc = None
    needs_size = False

    def __init__(self, task, remote_path, size, dest):
        if size is None and self.needs_size:
            raise StreamError(f"{TYPES[dest['type']]} needs to know the file size before uploading, "
                              "and this source doesn't say how big the file is.")
        self.task, self.remote_path, self.size, self.dest = task, remote_path, size, dest
        self.name = file_name(remote_path)
        self.md5 = hashlib.md5()
        self.sent = 0
        self.conn = None
        self.chunked = size is None
        task.track(self)
        task.log(f"upload {self.name} to {TYPES[dest['type']]} ({'unknown size' if size is None else f'{size} bytes'})")
        self.start()

    # subclasses: start() calls _open(); finish() calls _response()
    def _open(self, method, path, headers, length):
        self.conn = http.client.HTTPSConnection(self.netloc, timeout=600)
        self.conn.putrequest(method, path, skip_accept_encoding=True)
        for k, v in {"User-Agent": UA, **headers}.items():
            self.conn.putheader(k, v)
        if length is None:
            self.conn.putheader("Transfer-Encoding", "chunked")
        else:
            self.conn.putheader("Content-Length", str(length))
        self.conn.endheaders()

    def _send(self, data):
        try:
            if self.chunked:
                self.conn.send(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            else:
                self.conn.send(data)
        except OSError as e:
            self.task.check()
            raise StreamError(f"upload to {TYPES[self.dest['type']]} stopped: {e}")

    def write(self, data):
        self._send(data)
        self.md5.update(data)
        self.sent += len(data)

    def _check_size(self):
        if self.size is not None and self.sent != self.size:
            self.abort()
            raise StreamError(f"sent {self.sent} bytes but expected {self.size}")

    def _response(self):
        """End the request body and read the host's JSON answer."""
        self._check_size()
        self.task.phase = "finishing upload"
        if self.chunked:
            self.conn.send(b"0\r\n\r\n")
        try:
            r = self.conn.getresponse()
            body = r.read()
        except OSError as e:
            self.task.check()
            raise StreamError(f"{TYPES[self.dest['type']]} didn't answer after the upload: {e}")
        finally:
            self.conn.close()
            self.task.untrack(self)
        try:
            data = json.loads(body or b"null")
        except ValueError:
            data = None
        if r.status >= 300 or data is None:
            msg = body[:300].decode("utf-8", "replace")
            raise StreamError(f"{TYPES[self.dest['type']]} rejected the upload (HTTP {r.status}): {msg}")
        return data

    def _verify(self, got_md5):
        sent = self.md5.hexdigest()
        if got_md5 and got_md5.lower() != sent:
            raise StreamError(f"MD5 at {TYPES[self.dest['type']]} ({got_md5}) does not match what was sent ({sent})")
        if not got_md5:
            self.task.log("the host didn't report an MD5; checked the size only")
        return sent

    def _done(self, url):
        self.task.result_url = url
        self.task.log(f"done {self.name} -> {url}")

    def abort(self):
        c = self.conn
        if c is not None and c.sock is not None:
            try:
                c.sock.shutdown(2)
            except OSError:
                pass

    def discard(self):
        self.abort()
        if self.conn is not None:
            self.conn.close()
        self.task.untrack(self)


class GofileUpload(HostUpload):
    """GoFile multipart upload. Every file of one transfer goes into the same GoFile folder."""
    netloc = "upload.gofile.io"

    def start(self):
        ctx = getattr(self.task, "host_ctx", None)
        if ctx is None:
            ctx = self.task.host_ctx = {}
        self.ctx = ctx
        fields = {}
        token = ctx.get("token") or self.dest.get("secret")
        if token:
            fields["token"] = token
        if ctx.get("folderId") and token:
            fields["folderId"] = ctx["folderId"]
        b = "----DriveStream" + secrets.token_hex(12)
        pre = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                       for k, v in fields.items())
        fname = self.name.replace('"', "'").replace("\r", " ").replace("\n", " ")
        pre += (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{fname}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n").encode()
        self.post = f"\r\n--{b}--\r\n".encode()
        length = None if self.size is None else len(pre) + self.size + len(self.post)
        self._open("POST", "/uploadfile", {"Content-Type": f"multipart/form-data; boundary={b}"}, length)
        self._send(pre)

    def finish(self):
        self._check_size()
        self._send(self.post)     # the multipart trailer; not counted in self.sent
        data = self._response()
        if data.get("status") != "ok":
            raise StreamError(f"GoFile rejected the upload: {data.get('status')}")
        d = data["data"]
        self.ctx.setdefault("folderId", d.get("parentFolder"))
        self.ctx.setdefault("token", d.get("guestToken") or self.dest.get("secret"))
        sent = self._verify(d.get("md5"))
        self._done(d.get("downloadPage") or f"https://gofile.io/d/{d.get('parentFolderCode', '')}")
        return sent


class BuzzheavierUpload(HostUpload):
    netloc = "w.buzzheavier.com"
    needs_size = True

    def start(self):
        h = {"Content-Type": "application/octet-stream"}
        if self.dest.get("secret"):
            h["Authorization"] = "Bearer " + self.dest["secret"]
        self._open("PUT", "/" + urllib.parse.quote(self.name), h, self.size)

    def finish(self):
        data = self._response()
        d = data.get("data") or {}
        if not d.get("id"):
            raise StreamError(f"BuzzHeavier rejected the upload: {data.get('error') or data}")
        sent = self._verify(d.get("md5"))
        self._done(f"https://buzzheavier.com/{d['id']}")
        return sent


class PixeldrainUpload(HostUpload):
    netloc = "pixeldrain.com"

    def start(self):
        self.sha256 = hashlib.sha256()
        self._open("PUT", "/api/file/" + urllib.parse.quote(self.name),
                   {"Authorization": _basic(self.dest["secret"]), "Content-Type": "application/octet-stream"}, self.size)

    def write(self, data):
        super().write(data)
        self.sha256.update(data)

    def finish(self):
        data = self._response()
        fid = data.get("id")
        if not fid:
            raise StreamError(f"Pixeldrain rejected the upload: {data.get('message') or data}")
        self.task.phase = "checking on Pixeldrain"
        st, info = _http_json(f"https://pixeldrain.com/api/file/{fid}/info", {"Authorization": _basic(self.dest["secret"])})
        got = (info or {}).get("hash_sha256")
        if got and got != self.sha256.hexdigest():
            raise StreamError(f"SHA-256 at Pixeldrain ({got}) does not match what was sent ({self.sha256.hexdigest()})")
        if (info or {}).get("size") not in (None, self.sent):
            raise StreamError(f"Pixeldrain stored {info['size']} bytes but {self.sent} were sent")
        sent = self.md5.hexdigest()
        self._done(f"https://pixeldrain.com/u/{fid}")
        return sent


def _telegram_upload(task, path, size, dest):
    import tg
    return tg.TelegramUpload(task, path, size, dest)


UPLOADERS = {"gofile": GofileUpload, "buzzheavier": BuzzheavierUpload, "pixeldrain": PixeldrainUpload,
             "telegram": _telegram_upload}
