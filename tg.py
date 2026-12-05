"""Telegram as a destination: the server's bot posts each file into a chat or channel.

Files are streamed with MTProto's upload.saveBigFilePart, so nothing is written
to disk. Telegram caps one file at 4000 parts of 512 KB (2000 MiB) for bots, so
bigger files are posted as name.001, name.002, ... (join them afterwards with
`cat name.0* > name`, or 7-Zip's "Combine files"). The final piece is only posted
in finish(), and pieces already posted are deleted if the transfer fails.

Settings (admin page): cfg["telegram"] = {"api_id", "api_hash", "bot_token"}.
"""
import asyncio
import collections
import hashlib
import os
import random
import threading

import engine
from engine import Cancelled, StreamError

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state")

PART = 512 * 1024
MAX_PARTS = 4000
PIECE = PART * MAX_PARTS          # 2000 MiB, the most one bot message can carry
SMALL = 10 * 1024 * 1024          # files up to this size use saveFilePart instead of saveBigFilePart
INFLIGHT = 8                      # parts uploading at once
TIMEOUT = 900

_lock = threading.Lock()
_client = None                    # (settings tuple, _Bot)


class _Bot:
    """One pyrogram client on its own event loop thread, shared by every transfer."""

    def __init__(self, api_id, api_hash, bot_token):
        from pyrogram import Client
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="telegram").start()

        async def start():
            # Built and used only inside the loop: outside a running loop pyrogram turns its methods
            # into blocking calls on some other loop.
            self.app = Client("drivestream-bot", api_id=int(api_id), api_hash=api_hash, bot_token=bot_token,
                              workdir=STATE, no_updates=True, sleep_threshold=600)
            await self.app.start()
            self.username = (await self.app.get_me()).username
        self.call(start, 120)

    @staticmethod
    async def _run(fn):
        return await fn()

    def call(self, fn, timeout=TIMEOUT):
        """Run fn() (which returns an awaitable) on the bot's loop and wait for the result."""
        return asyncio.run_coroutine_threadsafe(self._run(fn), self.loop).result(timeout)

    def submit(self, fn):
        return asyncio.run_coroutine_threadsafe(self._run(fn), self.loop)

    def stop(self):
        try:
            self.call(lambda: self.app.stop(), 30)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)


def configured(cfg):
    t = cfg.get("telegram") or {}
    return bool(t.get("api_id") and t.get("api_hash") and t.get("bot_token"))


def bot(cfg):
    global _client
    if not configured(cfg):
        raise StreamError("Telegram isn't set up yet. An admin has to add the bot's details first.")
    t = cfg["telegram"]
    key = (str(t["api_id"]), t["api_hash"], t["bot_token"])
    with _lock:
        if _client is not None and _client[0] != key:
            _client[1].stop()
            _client = None
        if _client is None:
            try:
                _client = (key, _Bot(*key))
            except Exception as e:
                raise StreamError(f"Telegram login failed: {type(e).__name__}: {e}")
        return _client[1]


def _chat_ref(chat):
    chat = chat.strip()
    if chat.lstrip("-").isdigit():
        return int(chat)
    return chat if chat.startswith("@") else "@" + chat.split("/")[-1]


def check_chat(cfg, chat):
    """Make sure the bot can post there (it posts a short note), and return the chat's title."""
    b = bot(cfg)
    ref = _chat_ref(chat)
    try:
        c = b.call(lambda: b.app.get_chat(ref), 60)
        b.call(lambda: b.app.send_message(c.id, "✅ Drive Stream can post here."), 60)
    except Exception as e:
        raise StreamError("The bot can't post in that chat. Add the bot to the channel or group as an admin "
                          f"(or start a chat with it first), then try again. ({type(e).__name__}: {e})")
    me = b.call(lambda: b.app.get_me(), 30)
    return (c.title or c.first_name or str(c.id)) + f" (via @{me.username})"


def _link(chat, msg_id):
    """t.me link to a message; only channels and groups have them (None for private chats)."""
    from pyrogram.enums import ChatType
    if chat.type not in (ChatType.CHANNEL, ChatType.SUPERGROUP):
        return None
    if chat.username:
        return f"https://t.me/{chat.username}/{msg_id}"
    s = str(chat.id)
    if s.startswith("-100"):
        return f"https://t.me/c/{s[4:]}/{msg_id}"
    return None


class TelegramUpload:
    """Same interface as engine.RcloneUpload: write(), finish(), discard(), abort()."""

    def __init__(self, task, remote_path, size, dest):
        import destinations
        if size == 0:
            raise StreamError("Telegram doesn't accept empty files.")
        if size is None:
            raise StreamError("Telegram needs to know the file size before uploading, "
                              "and this source doesn't say how big the file is.")
        self.task, self.remote_path, self.size, self.dest = task, remote_path, size, dest
        self.bot = bot(destinations.CFG)
        self.name = destinations.file_name(remote_path)
        ref = _chat_ref(dest["chat"])
        self.chat = self.bot.call(lambda: self.bot.app.get_chat(ref), 60)
        self.pieces = max(1, -(-size // PIECE))
        self.md5 = hashlib.md5()
        self.sent = 0
        self.buf = bytearray()
        self.posted = []              # message ids posted so far
        self.links = []
        self.pending = collections.deque()
        self.aborted = False
        self.piece = -1
        self._next_piece()
        task.track(self)
        task.log(f"upload {self.name} to Telegram chat {self.chat.id}"
                 + (f" in {self.pieces} pieces" if self.pieces > 1 else ""))

    def _next_piece(self):
        self.piece += 1
        self.piece_size = min(PIECE, self.size - self.piece * PIECE)
        self.piece_parts = max(1, -(-self.piece_size // PART))
        self.piece_pos = 0
        self.part = 0
        self.file_id = random.getrandbits(63)

    def _piece_name(self):
        return self.name if self.pieces == 1 else f"{self.name}.{self.piece + 1:03d}"

    def _wait(self, fut):
        try:
            ok = fut.result(TIMEOUT)
        except Exception as e:
            if self.aborted or self.task.cancel.is_set():
                raise Cancelled()
            raise StreamError(f"Telegram upload failed: {type(e).__name__}: {e}")
        if ok is not True:
            raise StreamError("Telegram didn't accept a part of the file")

    def _emit(self, chunk):
        from pyrogram import raw
        if self.aborted:
            raise Cancelled()
        if self.piece_size > SMALL:
            q = raw.functions.upload.SaveBigFilePart(file_id=self.file_id, file_part=self.part,
                                                     file_total_parts=self.piece_parts, bytes=bytes(chunk))
        else:
            q = raw.functions.upload.SaveFilePart(file_id=self.file_id, file_part=self.part, bytes=bytes(chunk))
        self.pending.append(self.bot.submit(lambda: self.bot.app.invoke(q)))
        if len(self.pending) >= INFLIGHT:
            self._wait(self.pending.popleft())
        self.part += 1
        self.piece_pos += len(chunk)

    def _post(self):
        """Wait for the current piece's parts and post it as a document."""
        from pyrogram import raw
        while self.pending:
            self._wait(self.pending.popleft())
        name = self._piece_name()
        if self.piece_size > SMALL:
            f = raw.types.InputFileBig(id=self.file_id, parts=self.piece_parts, name=name)
        else:
            f = raw.types.InputFile(id=self.file_id, parts=self.piece_parts, name=name, md5_checksum="")
        caption = name if self.pieces == 1 else f"{name}  (part {self.piece + 1} of {self.pieces})"
        media = raw.types.InputMediaUploadedDocument(
            file=f, mime_type="application/octet-stream", force_file=True,
            attributes=[raw.types.DocumentAttributeFilename(file_name=name)])

        async def send():
            peer = await self.bot.app.resolve_peer(self.chat.id)
            r = await self.bot.app.invoke(raw.functions.messages.SendMedia(
                peer=peer, media=media, message=caption, random_id=self.bot.app.rnd_id()))
            for u in getattr(r, "updates", []):
                m = getattr(u, "message", None)
                if m is not None and getattr(m, "media", None) is not None:
                    return m.id, getattr(getattr(m.media, "document", None), "size", None)
            return None, None
        try:
            mid, got = self.bot.call(send)
        except Exception as e:
            raise StreamError(f"Telegram didn't accept {name}: {type(e).__name__}: {e}")
        if mid is not None:
            self.posted.append(mid)
            self.links.append(_link(self.chat, mid))
        if got is not None and got != self.piece_size:
            raise StreamError(f"Telegram stored {got} bytes of {name} but {self.piece_size} were sent")
        self.task.log(f"posted {name} ({self.piece_size} bytes)")

    def write(self, data):
        self.md5.update(data)
        self.sent += len(data)
        if self.sent > self.size:
            raise StreamError(f"got more than the expected {self.size} bytes")
        self.buf += data
        while self.buf:
            left = self.piece_size - self.piece_pos
            if len(self.buf) < min(PART, left):
                break
            n = min(PART, left)
            chunk, self.buf = self.buf[:n], self.buf[n:]
            self._emit(chunk)
            if self.piece_pos == self.piece_size and self.piece + 1 < self.pieces:
                self._post()                   # earlier pieces go out as soon as they are complete
                self._next_piece()

    def finish(self):
        if self.sent != self.size:
            raise StreamError(f"sent {self.sent} bytes but expected {self.size}")
        if self.buf:
            self._emit(self.buf)
            self.buf = bytearray()
        self.task.phase = "posting to Telegram"
        self._post()
        self.task.untrack(self)
        from pyrogram.enums import ChatType
        url = next((x for x in self.links if x), None)
        if url is None and self.chat.type == ChatType.PRIVATE:
            url = f"https://t.me/{self.bot.username}"     # private chats have no message links: open the bot's chat
        self.task.result_url = url
        return self.md5.hexdigest()

    def abort(self):
        self.aborted = True
        for f in self.pending:
            f.cancel()

    def discard(self):
        self.abort()
        self.task.untrack(self)
        if self.posted:
            try:
                self.bot.call(lambda: self.bot.app.delete_messages(self.chat.id, self.posted), 60)
                self.task.log(f"deleted {len(self.posted)} piece(s) already posted")
            except Exception as e:
                self.task.log(f"could not delete the pieces already posted: {e}")
