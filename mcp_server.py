"""Minimal MCP stdio server (no dependencies): tg_notify, tg_ask, tg_inbox."""
import json
import sys
import threading

from common import RelayError, ensure_relay, load_config, session_name

SERVER_INFO = {"name": "telegram-bridge", "version": "1.0.0"}
_out_lock = threading.Lock()

TOOLS = [
    {
        "name": "tg_notify",
        "description": (
            "Send a short message to the user's Telegram (their phone). The user wants ONLY important "
            "things here: a long task is finished (with the result), a real blocker or failure that needs "
            "them, or something they must know now. Never send progress updates, routine steps, or "
            "'starting X' messages. When in doubt, don't send."),
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Message text (plain text, concise)."}},
            "required": ["text"]},
    },
    {
        "name": "tg_ask",
        "description": (
            "Ask the user a question in Telegram and wait for the reply. Use when you need a decision "
            "and the user may be away from the computer. Optional 'options' become buttons; the user "
            "can also reply with free text. Returns the answer, or a note that nobody answered in time."),
        "inputSchema": {"type": "object", "properties": {
            "question": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"},
                        "description": "Optional short button labels (2-4)."},
            "timeout_minutes": {"type": "number", "description": "How long to wait (default 30, max 240)."}},
            "required": ["question"]},
    },
    {
        "name": "tg_inbox",
        "description": "Check, without waiting, for new messages the user sent you in Telegram.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def write(msg):
    data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
    with _out_lock:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def text_result(text, error=False):
    return {"content": [{"type": "text", "text": text}], "isError": error}


def call_tool(name, args):
    relay = ensure_relay(load_config())
    if not relay:
        return text_result("Telegram relay не запущен или не настроен (см. README в claude-bot).", True)
    session = session_name()
    try:
        if name == "tg_notify":
            relay.send(session, args["text"])
            return text_result("sent")
        if name == "tg_ask":
            minutes = max(1, min(float(args.get("timeout_minutes") or 30), 240))
            res = relay.ask(session, "❓ " + args["question"], buttons=args.get("options") or None,
                            timeout=minutes * 60)
            ans = res.get("answer")
            if not ans:
                return text_result(f"Пользователь не ответил за {minutes:g} мин.")
            return text_result("Ответ пользователя: " + ans["text"])
        if name == "tg_inbox":
            msgs = relay.inbox(session)
            if not msgs:
                return text_result("Новых сообщений нет.")
            return text_result("Сообщения из Telegram:\n" + "\n".join(f"- {m['text']}" for m in msgs))
        return text_result(f"unknown tool {name}", True)
    except (RelayError, KeyError, ValueError) as e:
        return text_result(f"Ошибка: {e}", True)


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion") or "2025-06-18"
        write({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}})
    elif method == "tools/list":
        write({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        p = msg.get("params") or {}

        def run():
            try:
                result = call_tool(p.get("name"), p.get("arguments") or {})
            except Exception as e:
                result = text_result(f"Ошибка: {e}", True)
            write({"jsonrpc": "2.0", "id": mid, "result": result})

        threading.Thread(target=run, daemon=True).start()  # tg_ask may block for a long time
    elif method == "ping":
        write({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif mid is not None:
        write({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}})
    # notifications (no id) are ignored


def main():
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except ValueError:
            continue
        handle(msg)


if __name__ == "__main__":
    main()
