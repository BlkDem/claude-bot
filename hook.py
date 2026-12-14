"""Claude Code hook entrypoint (one script for all events).

Never breaks Claude: any error -> logged to hook.log, exit 0 with no output.
  SessionStart      start relay if it's down
  UserPromptSubmit  you typed in the terminal -> away mode off
  PostToolUse       deliver your Telegram messages into Claude's context
  Notification      (away) forward notices
  PermissionRequest (away) Allow/Deny buttons in Telegram
  Stop              (away) send the result, wait for your reply, continue with it
"""
import json
import logging
import sys
import time
import traceback

from common import (ROOT, Relay, ensure_relay, is_configured, load_config, read_state, session_name,
                    write_state)

STOP_BUTTON = "✋ Завершить"
ALLOW, DENY = "✅ Разрешить", "❌ Запретить"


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


def on_session_start(data, cfg, session):
    ensure_relay(cfg)


def on_user_prompt(data, cfg, session):
    relay = Relay(cfg)
    h = relay.health(timeout=1)
    if h and h.get("away"):
        relay.set_away(False)


def on_post_tool(data, cfg, session):
    relay = Relay(cfg)
    try:
        msgs = relay.inbox(session)
    except Exception:
        return None
    if not msgs:
        return None
    text = "\n".join(f"- {m['text']}" for m in msgs)
    return {"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "additionalContext": "📩 Пользователь написал тебе в Telegram во время работы "
                             "(учти это; ответить можно инструментом tg_notify):\n" + text}}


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
    h = relay.health()
    if not (h and h.get("away")):
        return None
    wait = int(cfg["permission_wait_minutes"]) * 60
    res = relay.ask(session, "🔐 Нужно разрешение:\n" + describe_tool(data.get("tool_name"), data.get("tool_input"))
                    + "\n\n(кнопка, или текст = запретить с этим комментарием)",
                    buttons=[ALLOW, DENY], timeout=wait, cancel_on_back=True)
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
    h = relay.health()
    if not (h and h.get("away")):
        return None
    wait = int(cfg["stop_wait_minutes"]) * 60
    res = relay.ask(session, "✅ Готово:\n\n" + clip(data.get("last_assistant_message") or "(без текста)", 3500)
                    + "\n\nОтветь, чтобы продолжить работу.",
                    buttons=[STOP_BUTTON], timeout=wait, include_pending=True, cancel_on_back=True)
    ans = res.get("answer")
    if res.get("timed_out"):
        relay.send(session, f"💤 Ответа не было {cfg['stop_wait_minutes']} мин — сессия остановилась.")
        return None
    if not ans or ans["kind"] == "callback":
        return None
    return {"decision": "block",
            "reason": "Пользователь ответил из Telegram (он не за компьютером, твой финальный ответ "
                      "уйдёт ему в Telegram — пиши кратко): " + ans["text"]}


def record_state(session, data):
    """Keep model/effort/mode per session for /model, /effort, /usage (works without a status line)."""
    prev = read_state(session, "hook")
    snap = {k: prev.get(k) for k in ("model", "effort", "permission_mode") if prev.get(k)}
    for k in ("model", "effort", "permission_mode"):
        if data.get(k):
            snap[k] = data[k]
    if snap != {k: prev.get(k) for k in snap} or time.time() - prev.get("_ts", 0) > 300:
        write_state(session, "hook", snap)


HANDLERS = {
    "SessionStart": on_session_start,
    "UserPromptSubmit": on_user_prompt,
    "PostToolUse": on_post_tool,
    "Notification": on_notification,
    "PermissionRequest": on_permission,
    "Stop": on_stop,
}


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
        cfg = load_config()
        session = session_name(data.get("cwd"))
        record_state(session, data)
        handler = HANDLERS.get(data.get("hook_event_name"))
        if not handler or not is_configured(cfg):
            return
        out = handler(data, cfg, session)
        if out:
            sys.stdout.write(json.dumps(out))  # ASCII-escaped: safe for any console encoding
            sys.stdout.flush()
    except Exception:
        logging.basicConfig(filename=ROOT / "hook.log", level=logging.ERROR, encoding="utf-8")
        logging.error("hook failed:\n%s", traceback.format_exc())


if __name__ == "__main__":
    main()
