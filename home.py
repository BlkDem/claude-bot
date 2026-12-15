"""Headless sessions: `claude -p --resume` started by the relay when nobody live would read a message.

Targets:
  home          home_dir (Windows) — plain messages when no session is live
  <project>     a folder in a project root: Windows (claude.exe) or WSL (`wsl.exe ... claude`)
                — when you write "@project ..." or reply to a project whose session is gone

One `claude -p` run per batch of messages, resuming that target's conversation. The prompt goes
through stdin. Messages arriving during a run reach Claude via the PostToolUse hook; the result
goes to Telegram through the Stop hook (reply_due), or from here if the hook didn't.
"""
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path, PurePosixPath

from common import win_project_exists

log = logging.getLogger("relay.headless")
HOME = "home"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
SYSTEM_PROMPT = (
    "Тебя вызвали из Telegram: пользователь не у компьютера, твой ответ уйдёт ему в Telegram. "
    "Пиши кратко и по делу, без таблиц и лишней разметки. Если задача долгая или рискованная "
    "(удаление, деплой, миграции, push), сначала коротко опиши план и дождись подтверждения.")
HOME_PROMPT = (" Ты — «домашняя» сессия: рабочая папка — его проекты на Windows; WSL-проекты "
               "доступны через wsl.exe.")


class Projects:
    """Resolve a session name to a project folder (Windows or WSL), with a small cache for WSL."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._wsl_cache = {}  # (distro, path) -> (ts, set(names))

    def _wsl_names(self, root):
        key = (root.get("distro", "Debian"), root["path"])
        ts, names = self._wsl_cache.get(key, (0, set()))
        if time.time() - ts > 120:
            try:
                r = subprocess.run(["wsl.exe", "-d", key[0], "-e", "find", key[1], "-mindepth", "1",
                                    "-maxdepth", "1", "-type", "d", "-printf", "%f\\n"],
                                   capture_output=True, timeout=30, creationflags=NO_WINDOW)
                names = set(r.stdout.decode("utf-8", "replace").split())
            except (OSError, subprocess.SubprocessError):
                names = set()
            self._wsl_cache[key] = (time.time(), names)
        return names

    def resolve(self, name):
        if not name or name == HOME or "/" in name or "\\" in name or name.startswith("."):
            return None
        roots = self.cfg.get("project_roots", [])
        if name.endswith("-wsl"):
            base, want = name[:-4], ("wsl",)
        else:
            base, want = name, ("win", "wsl")
        for kind in want:
            for r in roots:
                if r.get("kind") != kind:
                    continue
                if kind == "win" and (Path(r["path"]) / base).is_dir():
                    return {"name": name, "kind": "win", "dir": str(Path(r["path"]) / base)}
                if kind == "wsl" and base in self._wsl_names(r):
                    if name == base and win_project_exists(self.cfg, base):
                        continue  # plain "pool" means the Windows one; WSL is "pool-wsl"
                    return {"name": name, "kind": "wsl", "distro": r.get("distro", "Debian"),
                            "dir": str(PurePosixPath(r["path"]) / base)}
        return None

    def names(self):
        out = []
        for r in self.cfg.get("project_roots", []):
            if r.get("kind") == "win" and Path(r["path"]).is_dir():
                out += [p.name for p in Path(r["path"]).iterdir() if p.is_dir() and not p.name.startswith(".")]
            elif r.get("kind") == "wsl":
                out += [n + "-wsl" if win_project_exists(self.cfg, n) else n
                        for n in self._wsl_names(r) if not n.startswith(".")]
        return sorted(set(out))


class Headless:
    def __init__(self, bridge, cfg):
        self.b = bridge
        self.cfg = cfg
        self.projects = Projects(cfg)
        self.runs = {}  # session -> {"proc", "started"}
        self.finished = {}  # session -> when its last headless run ended
        self.lock = threading.Lock()

    # ---- public
    def running(self, session):
        return session in self.runs

    def eligible(self, session):
        return session == HOME or self.projects.resolve(session) is not None

    def target(self, session):
        if session == HOME:
            return {"name": HOME, "kind": "win", "dir": self.cfg["home_dir"]}
        return self.projects.resolve(session)

    def reset(self, session=HOME):
        self.b.st.q("DELETE FROM kv WHERE k=?", self._sid_key(session))

    def status(self):
        lines = [f"🏠 Домашняя: {self.cfg['home_dir']}"]
        with self.lock:
            runs = dict(self.runs)
        for s, r in runs.items():
            lines.append(f"⚙️ {s}: работает {int((time.time() - r['started']) / 60)} мин")
        known = [r["k"].split(":", 1)[1] for r in self.b.st.q("SELECT k FROM kv WHERE k LIKE 'headless_sid:%'")]
        if known:
            lines.append("Разговоры: " + ", ".join(sorted(known)) + "  (/new [проект] — начать заново)")
        lines.append("Проект: «@имя текст» — запущу Claude прямо в нём (WSL-проекты тоже). /projects — список.")
        return "\n".join(lines)

    # ---- dispatcher
    def run_forever(self):
        seen = -1
        while True:
            try:
                st = self.b.st
                with st.cond:
                    if st.version == seen:
                        st.cond.wait(10)
                    seen = st.version
                self._dispatch()
            except Exception:
                log.exception("dispatcher failed")
                time.sleep(5)

    def _dispatch(self):
        pending = [r["session"] for r in self.b.st.q(
            "SELECT DISTINCT session FROM inbound WHERE consumed=0 AND kind='text'")]
        for s in pending:
            with self.lock:
                if s in self.runs or len(self.runs) >= int(self.cfg.get("headless_max_parallel", 3)):
                    continue
            if self._interactive_live(s):
                continue  # a live interactive session will read it
            target = self.target(s)  # may call wsl.exe: outside the store lock
            if not target:
                continue
            msgs = self.b._take_texts(s, mark=True)
            if not msgs:
                continue
            with self.lock:
                self.runs[s] = {"proc": None, "started": time.time()}
            threading.Thread(target=self._run, args=(s, target, msgs), daemon=True).start()

    def _interactive_live(self, s):
        """Like bridge.is_live, but activity caused by our own headless run doesn't count."""
        b = self.b
        if b.waiters.get(s) or b.listener_live(s):
            return True
        seen = b.st.q("SELECT last_seen FROM sessions WHERE name=?", s)
        if not seen:
            return False
        ls = seen[0]["last_seen"]
        return time.time() - ls < b.idle_after and ls > self.finished.get(s, 0) + 1

    # ---- one run
    @staticmethod
    def _sid_key(session):
        return f"headless_sid:{session}"

    def _claude(self):
        exe = self.cfg.get("claude_path") or shutil.which("claude") or "claude"
        return list(exe) if isinstance(exe, list) else [exe]

    def _args(self, target, resume):
        sp = SYSTEM_PROMPT + (HOME_PROMPT if target["name"] == HOME else f" Проект: {target['name']}.")
        common = ["-p", "--output-format", "json",
                  "--permission-mode", self.cfg.get("home_permission_mode") or "auto",
                  "--append-system-prompt", sp]
        if self.cfg.get("home_model"):
            common += ["--model", self.cfg["home_model"]]
        if resume:
            common += ["--resume", resume]
        if target["kind"] == "wsl":
            fake = self.cfg.get("wsl_claude_cmd")  # tests: run something else instead of wsl.exe
            if fake:
                return list(fake) + common, None
            # -e: no shell between wsl.exe and bash (with `--` a shell re-parses and eats the quotes);
            # cd inside bash: fails loudly instead of silently running in "/"
            return (["wsl.exe", "-d", target["distro"], "-e", "bash", "-lc",
                     'cd -- "$0" || exit 97; exec claude "$@"', target["dir"]] + common, None)
        return self._claude() + common, target["dir"]

    def _exec(self, session, target, prompt, resume):
        args, cwd = self._args(target, resume)
        env = dict(os.environ, TGBRIDGE_HOME="1", TGBRIDGE_TARGET=json.dumps(target))
        env["WSLENV"] = ":".join(filter(None, [env.get("WSLENV", ""), "TGBRIDGE_HOME"]))
        if target["kind"] == "win":
            env["CLAUDE_PROJECT_DIR"] = target["dir"]
        proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, creationflags=NO_WINDOW)
        with self.lock:
            self.runs[session]["proc"] = proc
        try:
            out, err = proc.communicate(prompt.encode("utf-8"),
                                        timeout=int(self.cfg.get("home_timeout_minutes", 120)) * 60)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            code = "timeout"
        try:
            res = json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])
        except (ValueError, IndexError):
            res = {"is_error": True, "result": (err or out).decode("utf-8", "replace")[-1500:] or f"exit {code}"}
        return code, res

    def _run(self, session, target, msgs):
        try:
            prompt = "\n".join(m["text"] for m in msgs)
            key = self._sid_key(session)
            sid = self.b.st.get(key)
            log.info("headless %s (%s %s, resume=%s): %r", session, target["kind"], target["dir"], sid, prompt[:100])
            code, res = self._exec(session, target, prompt, sid)
            if sid and res.get("is_error") and not res.get("session_id"):
                log.warning("resume failed for %s (%s), starting fresh", session, res.get("result"))
                code, res = self._exec(session, target, prompt, None)
            if res.get("session_id"):
                self.b.st.set(key, res["session_id"])
            due = self.b.turn_end(session)["reply_due"]  # still set -> the Stop hook didn't deliver
            if code == "timeout":
                self.b.send(session, f"⏱ Прервал: дольше {self.cfg.get('home_timeout_minutes', 120)} мин.")
            elif res.get("is_error"):
                self.b.send(session, "⚠️ Ошибка:\n" + str(res.get("result") or res)[:1500])
            elif due:
                self.b.send(session, (res.get("result") or "✅ Готово.")[:3800])
        except Exception as e:
            log.exception("headless run failed")
            self.b.send(session, f"⚠️ Не смог запустить Claude: {e}")
        finally:
            with self.lock:
                self.runs.pop(session, None)
                self.finished[session] = time.time()
            self.b.st.notify()  # maybe more messages queued meanwhile


def start(bridge, cfg):
    if not cfg.get("home_enabled"):
        return None
    h = Headless(bridge, cfg)
    if bridge.st.get("home_session_id"):  # migrate the old single-home key
        bridge.st.set(h._sid_key(HOME), bridge.st.get("home_session_id"))
        bridge.st.q("DELETE FROM kv WHERE k='home_session_id'")
    threading.Thread(target=h.run_forever, daemon=True).start()
    return h
