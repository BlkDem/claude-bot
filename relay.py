"""Local relay: Telegram long-polling <-> REST API on localhost.

REST (all require header  Authorization: Bearer <relay_token>):
  GET  /health                          -> {ok, away, sessions}
  POST /send   {session, text, buttons?} -> {message_id}
  POST /ask    {session, text, buttons?, timeout, include_pending?, cancel_on_back?}
                                         -> {answer: {kind, text, data} | null, cancelled}
  POST /inbox  {session, wait?}          -> {messages: [{text, ts}]}
  POST /away   {away, notify?}           -> {away}

Telegram commands: /status /usage /model /effort /away /back /use <session> /home /new /help
Routing of your messages: reply to a bot message -> its session; "@session text" -> that
session; otherwise -> the session that wrote to you last.
"""
import hmac
import json
import logging
import logging.handlers
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import home
import info
import voice
from common import CONFIG_PATH, STATE_DIR, is_configured, load_config

BOT_COMMANDS = [
    ("status", "сессии и режим"), ("usage", "лимиты и контекст"), ("model", "модель"),
    ("effort", "effort"), ("away", "я ушёл: всё в Telegram"), ("back", "я вернулся"),
    ("use", "выбрать сессию"), ("projects", "проекты"), ("home", "домашняя и headless-сессии"),
    ("new", "новый разговор"),
    ("help", "справка"),
]

log = logging.getLogger("relay")
MAX_LEN = 4000
IDLE_AFTER = 120  # seconds without hook activity -> session counts as idle
TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "i", "k", "l", "m", "n", "o", "p", "r",
                     "s", "t", "u", "f", "h", "c", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))
SPOKEN_FILLER = {"проект", "проекта", "проекту", "проекте", "проектом", "в", "во", "по", "для", "на", "про",
                 "project", "слушай", "привет", "смотри", "так", "ну", "а"}


def norm_name(s):
    """'А410' / 'a-410' / 'A410' -> 'a410': compare spoken/typed names with session names."""
    return re.sub(r"[^a-z0-9]", "", "".join(TRANSLIT.get(ch, ch) for ch in s.lower()))


LISTENER_TTL = 45  # listener polls every 25 s; silent longer -> it's gone


# ---------------------------------------------------------------- Telegram
class TgError(Exception):
    pass


class Telegram:
    def __init__(self, cfg):
        self.base = f"{cfg['api_base'].rstrip('/')}/bot{cfg['bot_token']}/"
        handlers = []
        if cfg.get("proxy"):
            handlers.append(urllib.request.ProxyHandler({"http": cfg["proxy"], "https": cfg["proxy"]}))
        self.opener = urllib.request.build_opener(*handlers)

    def call(self, method, _timeout=15, **params):
        req = urllib.request.Request(self.base + method, data=json.dumps(params).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=_timeout) as r:
                res = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                res = json.loads(e.read().decode("utf-8"))
            except Exception:
                raise TgError(f"{method}: HTTP {e.code}")
        except (urllib.error.URLError, OSError) as e:
            raise TgError(f"{method}: {e}")
        if not res.get("ok"):
            raise TgError(f"{method}: {res.get('description')}")
        return res["result"]

    def download(self, file_id, dest):
        """getFile + fetch the bytes (bot API limit: 20 MB)."""
        path = self.call("getFile", file_id=file_id)["file_path"]
        url = self.base.replace("/bot", "/file/bot", 1) + path
        try:
            with self.opener.open(url, timeout=60) as r, open(dest, "wb") as f:
                f.write(r.read())
        except (urllib.error.URLError, OSError) as e:
            raise TgError(f"download: {e}")
        return dest


# ---------------------------------------------------------------- Storage
class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.version = 0
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS outbound (msg_id INTEGER PRIMARY KEY, session TEXT,
                                                 buttons TEXT, ts REAL);
            CREATE TABLE IF NOT EXISTS inbound (id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_msg_id INTEGER, session TEXT, kind TEXT, text TEXT, data TEXT,
                reply_to INTEGER, ts REAL, consumed INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS sessions (name TEXT PRIMARY KEY, last_seen REAL);
        """)

    def q(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def get(self, k, default=None):
        rows = self.q("SELECT v FROM kv WHERE k=?", k)
        return rows[0]["v"] if rows else default

    def set(self, k, v):
        self.q("INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, str(v))

    def touch(self, session):
        self.q("INSERT INTO sessions(name, last_seen) VALUES(?, ?) "
               "ON CONFLICT(name) DO UPDATE SET last_seen=excluded.last_seen", session, time.time())

    def notify(self):
        with self.cond:
            self.version += 1  # lets waiters that were busy see they missed a wake-up
            self.cond.notify_all()

    def wait_for(self, fn, timeout):
        deadline = time.time() + timeout
        with self.cond:
            while True:
                r = fn()
                if r is not None:
                    return r
                left = deadline - time.time()
                if left <= 0:
                    return None
                self.cond.wait(min(left, 30))


# ---------------------------------------------------------------- Relay core
class Bridge:
    def __init__(self, cfg):
        self.cfg = cfg
        self.chat_id = int(cfg["chat_id"])
        self.tg = Telegram(cfg)
        self.st = Store(str(CONFIG_PATH.parent / "relay.db"))
        self.waiters = {}  # session -> number of /ask calls waiting for an answer
        self.listeners = {}  # session -> {"id", "ts"} of the current idle listener
        self.home = None      # HomeWorker (home.py), set in main()
        self.voice = voice.Transcriber(cfg)
        self.idle_after = float(cfg.get("idle_after_seconds", IDLE_AFTER))

    # ---- helpers
    @property
    def away(self):
        return self.st.get("away", "0") == "1"

    def active_session(self):
        return self.st.get("active")

    def sessions(self):
        return [dict(r) for r in self.st.q("SELECT name, last_seen FROM sessions ORDER BY last_seen DESC")]

    def reply(self, text):
        """Service message from the bot itself (not bound to a session)."""
        try:
            self.tg.call("sendMessage", chat_id=self.chat_id, text=text)
        except TgError as e:
            log.warning("reply failed: %s", e)

    def react(self, tg_msg_id, emoji="👀"):
        try:
            self.tg.call("setMessageReaction", chat_id=self.chat_id, message_id=tg_msg_id,
                         reaction=[{"type": "emoji", "emoji": emoji}])
        except TgError as e:
            log.debug("reaction failed: %s", e)

    # ---- outbound
    def send(self, session, text, buttons=None):
        self.st.touch(session)
        self.st.set("active", session)
        full = f"[{session}] {text}".strip()
        chunks = [full[i:i + MAX_LEN] for i in range(0, len(full), MAX_LEN)] or [full]
        msg_id = None
        for i, chunk in enumerate(chunks):
            params = {"chat_id": self.chat_id, "text": chunk, "disable_web_page_preview": True}
            last = i == len(chunks) - 1
            if last and buttons:
                params["reply_markup"] = {"inline_keyboard": [[
                    {"text": b, "callback_data": f"b:{n}"} for n, b in enumerate(buttons)]]}
            msg = self.tg.call("sendMessage", **params)
            msg_id = msg["message_id"]
            self.st.q("INSERT OR REPLACE INTO outbound(msg_id, session, buttons, ts) VALUES(?,?,?,?)",
                      msg_id, session, json.dumps(buttons if last and buttons else None), time.time())
        return msg_id

    def _consume(self, row):
        self.st.q("UPDATE inbound SET consumed=1 WHERE id=?", row["id"])
        if row["kind"] == "text" and row["tg_msg_id"]:  # network call: keep it out of the lock
            threading.Thread(target=self.react, args=(row["tg_msg_id"],), daemon=True).start()
        return {"kind": row["kind"], "text": row["text"], "data": row["data"], "ts": row["ts"]}

    def ask(self, session, text, buttons=None, timeout=1800, include_pending=False, cancel_on_back=False):
        with self.st.lock:
            after = 0 if include_pending else (self.st.q("SELECT COALESCE(MAX(id),0) m FROM inbound")[0]["m"])
        msg_id = self.send(session, text, buttons)
        with self.st.lock:
            self.waiters[session] = self.waiters.get(session, 0) + 1
        try:
            return self._wait_answer(session, msg_id, after, timeout, cancel_on_back)
        finally:
            with self.st.lock:
                self.waiters[session] -= 1

    def _wait_answer(self, session, msg_id, after, timeout, cancel_on_back):
        def check():
            if cancel_on_back and not self.away:
                return {"cancelled": True}
            rows = self.st.q(
                "SELECT * FROM inbound WHERE consumed=0 AND ("
                " (kind='callback' AND reply_to=?) OR (kind='text' AND session=? AND id>?)"
                ") ORDER BY id LIMIT 1", msg_id, session, after)
            return {"answer": self._consume(rows[0])} if rows else None

        res = self.st.wait_for(check, timeout)
        if res is None:
            return {"answer": None, "cancelled": False, "timed_out": True}
        if res.get("cancelled"):
            return {"answer": None, "cancelled": True}
        return {"answer": res["answer"], "cancelled": False}

    def _take_texts(self, session, mark):
        rows = self.st.q("SELECT * FROM inbound WHERE consumed=0 AND kind='text' AND session=? "
                         "ORDER BY id", session)
        msgs = [self._consume(r) for r in rows]
        if msgs and mark:
            self.st.set(f"reply_due:{session}", "1")  # this turn answers Telegram -> send result there
        return msgs

    def inbox(self, session, wait=0, mark=False):
        self.st.touch(session)
        return self.st.wait_for(lambda: self._take_texts(session, mark) or None, wait) or []

    def listen(self, session, lid, wait, start=False):
        """Idle-session listener (asyncRewake hook). Newest listener of a session wins."""
        with self.st.lock:
            if start:
                self.listeners[session] = {"id": lid, "ts": time.time()}
                self.st.touch(session)
                self.st.notify()
            elif (self.listeners.get(session) or {}).get("id") == lid:
                self.listeners[session]["ts"] = time.time()  # heartbeat

        def check():
            if (self.listeners.get(session) or {}).get("id") != lid:
                return {"superseded": True}
            msgs = self._take_texts(session, mark=True)
            if msgs:
                self.listeners[session] = None  # session wakes up and gets busy
                self.st.touch(session)
                return {"messages": msgs}
            return None

        return self.st.wait_for(check, wait) or {"messages": []}

    def listener_live(self, session):
        lst = self.listeners.get(session)
        return bool(lst) and time.time() - lst["ts"] < LISTENER_TTL

    def is_live(self, session):
        """Will this session read a message soon? (listening, waiting, working)"""
        if not session:
            return False
        if self.waiters.get(session) or self.listener_live(session):
            return True
        if self.home and self.home.running(session):
            return True
        seen = self.st.q("SELECT last_seen FROM sessions WHERE name=?", session)
        return bool(seen) and time.time() - seen[0]["last_seen"] < self.idle_after

    def listen_cancel(self, session):
        with self.st.lock:
            self.listeners[session] = None
            self.st.notify()

    def turn_end(self, session, peek=False):
        """Is the current turn talking to Telegram? (Stop clears the flag, PermissionRequest peeks.)"""
        with self.st.lock:
            due = self.st.get(f"reply_due:{session}") == "1"
            if not peek:
                self.st.q("DELETE FROM kv WHERE k=?", f"reply_due:{session}")
        return {"away": self.away, "reply_due": due}

    def set_away(self, away, notify=True):
        changed = self.away != bool(away)
        self.st.set("away", "1" if away else "0")
        self.st.notify()
        self.write_away_flag()
        if notify and changed:
            self.reply("🚶 Away: итоги всех задач и запросы разрешений будут приходить сюда. /back — вернулся."
                       if away else "🏠 Away выключен. Писать мне сюда можно и дальше: отвечу здесь же.")
        return self.away

    def write_away_flag(self):
        """state/away.flag exists while away — shown by the status line."""
        flag = STATE_DIR / "away.flag"
        try:
            STATE_DIR.mkdir(exist_ok=True)
            flag.touch() if self.away else flag.unlink(missing_ok=True)
        except OSError:
            pass

    def setup_bot(self):
        self.write_away_flag()
        commands = [{"command": c, "description": d} for c, d in BOT_COMMANDS]
        # A private-chats list (e.g. left by another bot framework on this token) overrides the
        # default one in private chats, so set ours in both scopes.
        for scope in ({"type": "default"}, {"type": "all_private_chats"}):
            try:
                self.tg.call("setMyCommands", commands=commands, scope=scope)
            except TgError as e:
                log.warning("setMyCommands (%s) failed: %s", scope["type"], e)

    # ---- inbound
    def route(self, text, reply_to):
        if reply_to:
            rows = self.st.q("SELECT session FROM outbound WHERE msg_id=?", reply_to)
            if rows:
                return rows[0]["session"], text
        m = re.match(r"^@([\w.\-]+)\s+(.+)$", text, re.S)
        if m and (self.st.q("SELECT 1 FROM sessions WHERE name=?", m.group(1))
                  or self.home and self.home.eligible(m.group(1))):
            return m.group(1), m.group(2)
        active = self.active_session()
        if not self.home or self.is_live(active) or self.home.eligible(active):
            return active, text  # continue the last conversation (a gone project revives headless)
        return home.HOME, text  # nothing to continue -> the home session answers

    def handle_command(self, text):
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()
        if cmd in ("/start", "/help"):
            self.reply("Пиши в любой момент: открытая сессия Claude проснётся и ответит здесь.\n\n"
                       "Команды:\n/away — задачи из терминала тоже шли сюда (итоги, разрешения)\n/back — выключить away\n"
                       "/status — сессии и режим\n/usage — лимиты 5 ч / неделя, контекст сессий\n"
                       "/model [имя] — модели сессий / сменить по умолчанию\n"
                       "/effort [уровень] — effort сессий / сменить по умолчанию\n"
                       "/use <сессия> — куда слать сообщения без reply\n"
                       "/home — домашняя и headless-сессии, /new [проект] — начать разговор заново\n"
                       "/projects — проекты, куда можно писать «@проект текст» (Windows и WSL)\n\n"
                       "Сообщение уходит: в сессию, на чьё сообщение ты ответил (reply); "
                       "или по префиксу «@сессия текст»; иначе в последнюю активную, а если она "
                       "не на связи — в домашнюю (headless Claude, работает без открытого VS Code).")
        elif cmd == "/new" and self.home:
            target = arg or home.HOME
            self.home.reset(target)
            self.reply(f"🆕 [{target}] начнёт новый разговор со следующего сообщения.")
        elif cmd == "/projects" and self.home:
            names = self.home.projects.names()
            self.reply(f"📁 Проекты ({len(names)}), пиши «@имя текст»:\n" + ", ".join(names)
                       if names else "Корни проектов не настроены (cli.py home on).")
        elif cmd == "/home" and self.home:
            self.reply(self.home.status())
        elif cmd == "/usage":
            self.reply(info.usage_text(self.active_session(), self.cfg.get("usage_api", True)))
        elif cmd == "/model":
            self.reply(info.model_cmd(arg))
        elif cmd == "/effort":
            self.reply(info.effort_cmd(arg))
        elif cmd == "/away":
            self.set_away(True)
        elif cmd == "/back":
            self.set_away(False)
        elif cmd == "/use":
            self.switch_to(arg)
        elif cmd == "/status":
            active = self.active_session()
            lines = [f"Режим: {'away 🚶' if self.away else 'за компом 🏠'}", "Сессии:"]
            for s in self.sessions()[:15]:
                pending = self.st.q("SELECT COUNT(*) c FROM inbound WHERE consumed=0 AND kind='text' "
                                    "AND session=?", s["name"])[0]["c"]
                ago = int((time.time() - s["last_seen"]) / 60)
                state = "на связи" if self.is_live(s["name"]) else f"не на связи, {ago} мин назад"
                lines.append(f"{'▶' if s['name'] == active else '·'} {s['name']} — {state}"
                             + (f", непрочитано: {pending}" if pending else ""))
            if self.home:
                lines.append("\n" + self.home.status())
            self.reply("\n".join(lines))
        else:
            return False
        return True

    def on_voice(self, msg):
        """Runs in its own thread: download, transcribe locally, then handle as a text message."""
        media = msg.get("voice") or msg.get("audio") or msg.get("video_note")
        if not self.voice.available():
            self.reply("🎤 Голосовые не настроены: python -m pip install --user faster-whisper \"av>=14,<16\"")
            return
        self.react(msg["message_id"], "✍")
        dest = Path(tempfile.gettempdir()) / f"tg_voice_{msg['message_id']}"
        try:
            self.tg.download(media["file_id"], dest)
            text = self.voice.transcribe(dest)
        except Exception as e:
            log.exception("voice failed")
            self.reply(f"🎤 Не смог распознать голосовое: {e}")
            return
        finally:
            dest.unlink(missing_ok=True)
        if not text:
            self.reply("🎤 Не расслышал ни слова.")
            return
        try:
            self.tg.call("sendMessage", chat_id=self.chat_id, text=f"🎤 {text}",
                         reply_parameters={"message_id": msg["message_id"]})
        except TgError as e:
            log.debug("voice echo failed: %s", e)
        note = "\n\n(голосовое, распознано автоматически — возможны ошибки)"
        target = None if msg.get("reply_to_message") else self.spoken_target(text)
        routed = f"@{target} {text}{note}" if target else text + note
        self.on_message(dict(msg, text=routed, voice=None, audio=None, video_note=None))

    def known(self, name):
        return bool(name) and (bool(self.st.q("SELECT 1 FROM sessions WHERE name=?", name))
                               or bool(self.home and self.home.eligible(name)))

    def switch_to(self, name):
        if self.known(name):
            self.st.set("active", name)
            self.reply(f"▶ Теперь пишу в [{name}]. Сообщения без адреса пойдут туда.")
        else:
            self.reply(f"Не знаю «{name}». /status — сессии, /projects — проекты.")

    def spoken_target(self, text):
        """Project named at the start of a voice message: 'Проект A410, …', 'а410 …' -> 'a410'."""
        names = {s["name"] for s in self.sessions()}
        if self.home:
            names |= set(self.home.projects.names()) | {home.HOME}
        index = {norm_name(n): n for n in names if norm_name(n)}
        words = re.findall(r"\w+", text.lower())[:8]
        i = 0
        while i < len(words) and words[i] in SPOKEN_FILLER:
            i += 1
        for size in (3, 2, 1):
            key = norm_name("".join(words[i:i + size]))
            if len(words) >= i + size and key in index:
                return index[key]
        return None

    def on_message(self, msg):
        if not msg.get("text") and (msg.get("voice") or msg.get("audio") or msg.get("video_note")):
            threading.Thread(target=self.on_voice, args=(msg,), daemon=True).start()
            return
        text = msg.get("text") or msg.get("caption") or ""
        if not text:
            self.reply("Пока понимаю текст и голосовые.")
            return
        if text.startswith("/") and self.handle_command(text):
            return
        m = re.match(r"^@([\w.\-]+)\s*$", text)
        if m:  # "@a410" alone: switch the conversation there
            self.switch_to(m.group(1))
            return
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        session, text = self.route(text, reply_to)
        if not session:
            self.reply("Нет активных сессий Claude — некому передать.")
            return
        self.st.q("INSERT INTO inbound(tg_msg_id, session, kind, text, reply_to, ts) VALUES(?,?,?,?,?,?)",
                  msg["message_id"], session, "text", text, reply_to, time.time())
        self.st.notify()
        if self.waiters.get(session) or self.listener_live(session):
            return  # an ask or the idle listener takes it right away (👀)
        if self.is_live(session):
            self.react(msg["message_id"], "✍")  # will be read after the next tool call (then 👀)
        elif self.home and self.home.eligible(session):
            return  # a headless run starts right away (👀)
        else:
            self.reply(f"📥 [{session}] сейчас не на связи: прочитает, когда продолжит работу."
                       + ("\nЧтобы ответила домашняя сессия, пиши без reply или «@home текст»."
                          if self.home else ""))

    def on_callback(self, cq):
        msg = cq.get("message") or {}
        msg_id = msg.get("message_id")
        rows = self.st.q("SELECT session, buttons FROM outbound WHERE msg_id=?", msg_id)
        idx = int(str(cq.get("data", "b:-1")).split(":")[1])
        buttons = json.loads(rows[0]["buttons"] or "null") if rows else None
        label = buttons[idx] if buttons and 0 <= idx < len(buttons) else "?"
        try:
            self.tg.call("answerCallbackQuery", callback_query_id=cq["id"], text=label)
            self.tg.call("editMessageText", chat_id=self.chat_id, message_id=msg_id,
                         text=(msg.get("text") or "")[:MAX_LEN - 50] + f"\n\n→ {label}")
        except TgError as e:
            log.debug("callback ui update failed: %s", e)
        if rows:
            self.st.q("INSERT INTO inbound(tg_msg_id, session, kind, text, data, reply_to, ts) "
                      "VALUES(?,?,?,?,?,?,?)", None, rows[0]["session"], "callback", label, str(idx),
                      msg_id, time.time())
            self.st.notify()

    def poll_forever(self):
        offset = int(self.st.get("offset", "0"))
        backoff = 1
        while True:
            try:
                updates = self.tg.call("getUpdates", _timeout=40, offset=offset, timeout=25,
                                       allowed_updates=["message", "callback_query"])
                backoff = 1
            except TgError as e:
                log.warning("getUpdates failed: %s (retry in %ss)", e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                self.st.set("offset", offset)
                try:
                    if "message" in u:
                        if u["message"]["chat"]["id"] == self.chat_id:
                            self.on_message(u["message"])
                        else:
                            log.info("ignored message from chat %s", u["message"]["chat"]["id"])
                    elif "callback_query" in u:
                        if u["callback_query"]["from"]["id"] == self.chat_id:
                            self.on_callback(u["callback_query"])
                except Exception:
                    log.exception("failed to handle update")


# ---------------------------------------------------------------- HTTP API
DISCONNECTS = (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)


class Server(ThreadingHTTPServer):
    """Owns the port exclusively (the port is the 'one relay' lock) and ignores client disconnects."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], DISCONNECTS):
            return  # a hook/listener went away before we answered: nothing to do
        super().handle_error(request, client_address)
def make_handler(bridge, token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            log.debug("http: " + fmt, *args)

        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authed(self):
            got = self.headers.get("Authorization", "")
            return hmac.compare_digest(got.encode(), f"Bearer {token}".encode())

        def _dispatch(self, method):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            body = {}
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                try:
                    body = json.loads(self.rfile.read(n).decode("utf-8"))
                except ValueError:
                    return self._send(400, {"error": "bad json"})
            path = self.path.split("?")[0]
            try:
                if method == "GET" and path == "/health":
                    return self._send(200, {"ok": True, "away": bridge.away, "sessions": bridge.sessions()})
                if method == "POST" and path == "/send":
                    return self._send(200, {"message_id": bridge.send(body["session"], body["text"],
                                                                      body.get("buttons"))})
                if method == "POST" and path == "/ask":
                    return self._send(200, bridge.ask(
                        body["session"], body["text"], body.get("buttons"),
                        float(body.get("timeout", 1800)), bool(body.get("include_pending")),
                        bool(body.get("cancel_on_back"))))
                if method == "POST" and path == "/inbox":
                    return self._send(200, {"messages": bridge.inbox(
                        body["session"], float(body.get("wait", 0)), bool(body.get("mark")))})
                if method == "POST" and path == "/listen":
                    return self._send(200, bridge.listen(body["session"], body["listener_id"],
                                                         float(body.get("wait", 25)), bool(body.get("start"))))
                if method == "POST" and path == "/listen_cancel":
                    bridge.listen_cancel(body["session"])
                    return self._send(200, {"ok": True})
                if method == "POST" and path == "/turn_end":
                    return self._send(200, bridge.turn_end(body["session"], bool(body.get("peek"))))
                if method == "POST" and path == "/away":
                    return self._send(200, {"away": bridge.set_away(body.get("away"),
                                                                    body.get("notify", True))})
                return self._send(404, {"error": "not found"})
            except KeyError as e:
                return self._send(400, {"error": f"missing field {e}"})
            except TgError as e:
                return self._send(502, {"error": str(e)})
            except DISCONNECTS:
                return  # client went away (hook timeout, Claude exited)
            except Exception as e:
                log.exception("handler error")
                return self._send(500, {"error": str(e)})

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    return Handler


def main():
    cfg = load_config()
    handler = logging.handlers.RotatingFileHandler(CONFIG_PATH.parent / "relay.log", maxBytes=1_000_000,
                                                   backupCount=2, encoding="utf-8")
    handlers = [handler] + ([logging.StreamHandler()] if sys.stderr else [])  # pythonw has no stderr
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")
    if not is_configured(cfg):
        log.error("not configured: run `python cli.py init` and `python cli.py pair`")
        sys.exit(1)
    try:
        server = Server((cfg["host"], int(cfg["port"])), None)
    except OSError as e:
        log.error("cannot bind %s:%s (%s) — relay already running?", cfg["host"], cfg["port"], e)
        sys.exit(1)
    bridge = Bridge(cfg)
    server.RequestHandlerClass = make_handler(bridge, cfg["relay_token"])
    server.daemon_threads = True
    bridge.home = home.start(bridge, cfg)
    threading.Thread(target=bridge.setup_bot, daemon=True).start()
    threading.Thread(target=bridge.poll_forever, daemon=True).start()
    log.info("relay listening on http://%s:%s", cfg["host"], cfg["port"])
    server.serve_forever()


if __name__ == "__main__":
    main()
