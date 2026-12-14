"""Home session: a headless Claude Code (`claude -p --resume`) run by the relay itself.

Messages routed to session "home" (no live session around, or written to @home) are picked up
here: one `claude -p` run per batch of messages, resuming the same conversation, in home_dir.
Messages that arrive during a run reach Claude through the PostToolUse hook as usual; the turn's
result goes to Telegram through the Stop hook (reply_due), or from here if the hook didn't.
"""
import json
import logging
import os
import shutil
import subprocess
import threading
import time

log = logging.getLogger("relay.home")
HOME = "home"
SYSTEM_PROMPT = (
    "Ты — «домашняя» сессия Claude Code, которую пользователь вызывает из Telegram, когда он не у "
    "компьютера. Твой ответ уйдёт ему в Telegram: пиши кратко и по делу, без таблиц и лишней "
    "разметки. Рабочая папка — его проекты; WSL-проекты доступны через wsl.exe (дистрибутив Debian). "
    "Если задача долгая или рискованная, сначала коротко скажи, что собираешься сделать.")


class HomeWorker:
    def __init__(self, bridge, cfg):
        self.b = bridge
        self.cfg = cfg
        self.proc = None
        self.started = None

    @property
    def running(self):
        return self.proc is not None

    def claude_exe(self):
        return self.cfg.get("claude_path") or shutil.which("claude") or "claude"

    def run_forever(self):
        st = self.b.st
        while True:
            try:
                msgs = st.wait_for(self._take, 60)
                if msgs:
                    self._run(msgs)
            except Exception:
                log.exception("home worker failed")
                time.sleep(5)

    def _take(self):
        # an interactive session opened in home_dir listens itself -> let it take the message
        if self.b.listener_live(HOME) or self.b.waiters.get(HOME):
            return None
        return self.b._take_texts(HOME, mark=True) or None

    def _args(self, prompt, resume):
        exe = self.claude_exe()
        a = (list(exe) if isinstance(exe, list) else [exe]) + ["-p", prompt, "--output-format", "json",
             "--permission-mode", self.cfg.get("home_permission_mode") or "auto",
             "--append-system-prompt", SYSTEM_PROMPT]
        if self.cfg.get("home_model"):
            a += ["--model", self.cfg["home_model"]]
        if resume:
            a += ["--resume", resume]
        return a

    def _exec(self, prompt, resume):
        env = dict(os.environ, TGBRIDGE_HOME="1", CLAUDE_PROJECT_DIR=self.cfg["home_dir"])
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
        self.proc = subprocess.Popen(self._args(prompt, resume), cwd=self.cfg["home_dir"], env=env,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, creationflags=flags)
        self.started = time.time()
        try:
            out, err = self.proc.communicate(timeout=int(self.cfg.get("home_timeout_minutes", 120)) * 60)
            code = self.proc.returncode
        except subprocess.TimeoutExpired:
            self.proc.kill()
            out, err = self.proc.communicate()
            code = "timeout"
        finally:
            self.proc = None
        try:
            res = json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])
        except (ValueError, IndexError):
            res = {"is_error": True, "result": (err or out).decode("utf-8", "replace")[-1500:]}
        return code, res

    def _run(self, msgs):
        prompt = "\n".join(m["text"] for m in msgs)
        sid = self.b.st.get("home_session_id")
        log.info("home run (resume=%s): %r", sid, prompt[:100])
        code, res = self._exec(prompt, sid)
        if sid and res.get("is_error") and not res.get("session_id"):
            log.warning("resume failed (%s), starting a fresh home conversation", res.get("result"))
            code, res = self._exec(prompt, None)
        if res.get("session_id"):
            self.b.st.set("home_session_id", res["session_id"])
        due = self.b.turn_end(HOME)["reply_due"]  # still set -> the Stop hook didn't deliver
        if code == "timeout":
            self.b.send(HOME, f"⏱ Прервал: дольше {self.cfg.get('home_timeout_minutes', 120)} мин.")
        elif res.get("is_error"):
            self.b.send(HOME, "⚠️ Ошибка домашней сессии:\n" + str(res.get("result") or res)[:1500])
        elif due:
            self.b.send(HOME, (res.get("result") or "✅ Готово.")[:3800])

    def reset(self):
        self.b.st.q("DELETE FROM kv WHERE k='home_session_id'")

    def status(self):
        sid = self.b.st.get("home_session_id")
        state = (f"работает {int((time.time() - self.started) / 60)} мин" if self.running else "ждёт")
        return (f"🏠 Домашняя сессия: {state}\nПапка: {self.cfg['home_dir']}\n"
                f"Разговор: {sid[:8] + '…' if sid else 'новый'}  (/new — начать заново)")


def start(bridge, cfg):
    if not cfg.get("home_enabled", True):
        return None
    w = HomeWorker(bridge, cfg)
    threading.Thread(target=w.run_forever, daemon=True).start()
    return w
