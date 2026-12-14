"""Claude Code hook entrypoint (one script for all events).

Never breaks Claude: any error -> logged to hook.log, exit 0 with no output.
  SessionStart      start relay if it's down
  UserPromptSubmit  you typed in the terminal -> stop the idle listener
  PostToolUse       deliver your Telegram messages into Claude's context mid-turn
  Notification      (away) forward notices
  PermissionRequest (away) Allow/Deny buttons in Telegram
  Stop              send the result to Telegram if away, or if this turn answered a Telegram message
  SessionEnd        stop the idle listener

  `hook.py listen`  (SessionStart + Stop, asyncRewake) background listener: waits for your
                    Telegram message while the session is idle and wakes Claude with it (exit 2).
"""
import json
import logging
import os
import sys
import time
import traceback
import uuid

from common import (ROOT, Relay, RelayError, ensure_relay, is_configured, load_config, pid_alive,
                    read_state, session_name, write_state, wsl_pid_alive)

ALLOW, DENY = "✅ Разрешить", "❌ Запретить"
TG_NOTE = ("Ответ уйдёт пользователю в Telegram автоматически, когда закончишь ход: пиши кратко, "
           "по делу, без лишнего форматирования.")


def clip(text, n):
    text = (text or "").strip()
    return text if len(text) <= n else text[:n] + " …"


def describe_tool(name, inp):
    inp = inp or {}
    if "command" in inp:
        detail = inp["command"]
    elif "file_path" in inp:
        detail = inp["file_path"]
    elif "url" in inp:
        detail = inp["url"]
    else:
        detail = json.dumps(inp, ensure_ascii=False)
    return f"{name}\n{clip(detail, 1500)}"


def format_msgs(msgs):
    return "\n".join(f"- {m['text']}" for m in msgs)


# ---------------------------------------------------------------- sync hooks
def on_session_start(data, cfg, session):
    ensure_relay(cfg)


def on_user_prompt(data, cfg, session):
    try:
        Relay(cfg).call("POST", "/listen_cancel", {"session": session}, timeout=2)
    except RelayError:
        pass


def on_session_end(data, cfg, session):
    on_user_prompt(data, cfg, session)


def on_post_tool(data, cfg, session):
    try:
        msgs = Relay(cfg).inbox(session, mark=True)
    except RelayError:
        return None
    if not msgs:
        return None
    return {"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "additionalContext": "📩 Пользователь написал тебе в Telegram во время работы (учти это). "
                             + TG_NOTE + "\n" + format_msgs(msgs)}}


def on_notification(data, cfg, session):
    if data.get("notification_type") in ("permission_prompt", "idle_prompt"):
        return  # handled by PermissionRequest / Stop
    relay = Relay(cfg)
    h = relay.health(timeout=1)
    if h and h.get("away"):
        relay.send(session, "🔔 " + clip(data.get("message"), 1000))


def on_permission(data, cfg, session):
    relay = ensure_relay(cfg)
    if not relay:
        return None
    st = relay.call("POST", "/turn_end", {"session": session, "peek": True})
    if not (st.get("away") or st.get("reply_due")):
        return None  # turn started in the terminal -> normal terminal dialog
    wait = int(cfg["permission_wait_minutes"]) * 60
    res = relay.ask(session, "🔐 Нужно разрешение:\n" + describe_tool(data.get("tool_name"), data.get("tool_input"))
                    + "\n\n(кнопка, или текст = запретить с этим комментарием)",
                    buttons=[ALLOW, DENY], timeout=wait, cancel_on_back=bool(st.get("away")))
    ans = res.get("answer")
    if not ans:
        return None  # timeout / back at the laptop -> normal terminal dialog
    if ans["kind"] == "callback" and ans["text"] == ALLOW:
        decision = {"behavior": "allow"}
    elif ans["kind"] == "callback":
        decision = {"behavior": "deny", "message": "Пользователь запретил это действие через Telegram."}
    else:
        decision = {"behavior": "deny",
                    "message": "Пользователь не разрешил это действие и ответил из Telegram: " + ans["text"]}
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}


def on_stop(data, cfg, session):
    relay = ensure_relay(cfg)
    if not relay:
        return None
    st = relay.call("POST", "/turn_end", {"session": session})
    if st.get("away") or st.get("reply_due"):
        relay.send(session, clip(data.get("last_assistant_message") or "✅ Готово (без текста).", 3800))
    return None


HANDLERS = {
    "SessionStart": on_session_start,
    "UserPromptSubmit": on_user_prompt,
    "PostToolUse": on_post_tool,
    "Notification": on_notification,
    "PermissionRequest": on_permission,
    "Stop": on_stop,
    "SessionEnd": on_session_end,
}


# ---------------------------------------------------------------- async listener
def listen(data, cfg, session):
    """Runs in the background (asyncRewake). Exit 2 + stderr wakes the idle session."""
    if os.environ.get("TGBRIDGE_HOME") or os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
        return 0  # claude -p (ours or yours): nobody to wake, and a running listener breaks -p
    if data.get("hook_event_name") == "SessionStart":
        ensure_relay(cfg)
    lid = uuid.uuid4().hex
    parent = int(os.environ.get("CLAUDE_PID") or os.getppid())  # Claude Code; when it's gone, stop
    argv = sys.argv[2:]
    wsl = (dict(zip(argv[::2], argv[1::2])) if "--wsl-ppid" in argv else None)  # Claude runs in WSL

    def claude_alive():
        if wsl:
            return wsl_pid_alive(wsl.get("--wsl-distro") or "Debian", wsl["--wsl-ppid"])
        return pid_alive(parent)

    deadline = time.time() + int(cfg.get("listen_hours", 8)) * 3600 - 60
    start = True
    while time.time() < deadline:
        if not claude_alive():
            return 0
        try:
            res = Relay(cfg).call("POST", "/listen", {"session": session, "listener_id": lid,
                                                      "wait": 25, "start": start}, timeout=45)
        except RelayError:
            time.sleep(5)
            ensure_relay(cfg)
            start = True  # relay may have restarted and forgotten us
            continue
        start = False
        if res.get("superseded"):
            return 0
        if res.get("messages"):
            text = ("📩 Пользователь написал тебе из Telegram (он не у терминала). " + TG_NOTE + "\n"
                    + format_msgs(res["messages"]))
            sys.stderr.buffer.write(text.encode("utf-8"))
            sys.stderr.flush()
            return 2
    return 0


def record_state(session, data):
    """Keep model/effort/mode per session for /model, /effort, /usage (works without a status line)."""
    prev = read_state(session, "hook")
    snap = {k: prev.get(k) for k in ("model", "effort", "permission_mode") if prev.get(k)}
    for k in ("model", "effort", "permission_mode"):
        if data.get(k):
            snap[k] = data[k]
    if snap != {k: prev.get(k) for k in snap} or time.time() - prev.get("_ts", 0) > 300:
        write_state(session, "hook", snap)


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
        cfg = load_config()
        session = session_name(data.get("cwd"))
        if len(sys.argv) > 1 and sys.argv[1] == "listen":
            return listen(data, cfg, session) if is_configured(cfg) else 0
        record_state(session, data)
        handler = HANDLERS.get(data.get("hook_event_name"))
        if not handler or not is_configured(cfg):
            return 0
        out = handler(data, cfg, session)
        if out:
            sys.stdout.write(json.dumps(out))  # ASCII-escaped: safe for any console encoding
            sys.stdout.flush()
    except Exception:
        logging.basicConfig(filename=ROOT / "hook.log", level=logging.ERROR, encoding="utf-8")
        logging.error("hook failed:\n%s", traceback.format_exc())
    return 0


if __name__ == "__main__":
    sys.exit(main())
