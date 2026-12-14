"""Setup & control.

  python cli.py init <BOT_TOKEN>   save token, generate relay token, check the bot
  python cli.py pair               link your Telegram chat (send the shown code to the bot)
  python cli.py install            add hooks to ~/.claude/settings.json + register MCP server
  python cli.py uninstall          remove them
  python cli.py start              start relay in background (hooks also do this)
  python cli.py autostart on|off   start relay at Windows logon (Startup folder shortcut)
  python cli.py home on|off [dir]  headless "home" Claude session answering when no session is live
  python cli.py status | away on|off | send <text>
"""
import json
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

from common import ROOT, Relay, ensure_relay, is_configured, load_config, save_config, session_name

SETTINGS = Path.home() / ".claude" / "settings.json"
HOOK = str(ROOT / "hook.py").replace("\\", "/")
STATUSLINE = str(ROOT / "statusline.py").replace("\\", "/")
MCP_NAME = "telegram-bridge"


def tg(cfg):
    from relay import Telegram
    return Telegram(cfg)


def cmd_init(token):
    cfg = load_config()
    cfg["bot_token"] = token.strip()
    cfg["relay_token"] = cfg.get("relay_token") or secrets.token_urlsafe(24)
    me = tg(cfg).call("getMe")
    save_config(cfg)
    print(f"OK: бот @{me['username']}. Дальше: python cli.py pair")


def cmd_pair():
    cfg = load_config()
    if Relay(cfg).health():
        sys.exit("Relay запущен — останови его (python cli.py stop), иначе он перехватит сообщение.")
    t = tg(cfg)
    code = f"{secrets.randbelow(900000) + 100000}"
    print(f"Отправь боту в Telegram:  /pair {code}   (жду 5 минут)")
    offset, deadline = 0, time.time() + 300
    while time.time() < deadline:
        for u in t.call("getUpdates", _timeout=40, offset=offset, timeout=25, allowed_updates=["message"]):
            offset = u["update_id"] + 1
            m = u.get("message") or {}
            print(f"получено от chat {m.get('chat', {}).get('id')}: {m.get('text')!r}", flush=True)
            if code in (m.get("text") or "") and m.get("chat", {}).get("type") == "private":
                cfg["chat_id"] = m["chat"]["id"]
                save_config(cfg)
                t.call("getUpdates", offset=offset, timeout=0)  # ack
                t.call("sendMessage", chat_id=cfg["chat_id"],
                       text="✅ Привязано. /help — команды. /away — когда уходишь от компа.")
                print(f"OK: chat_id={cfg['chat_id']}")
                return
    sys.exit("Код не пришёл за 5 минут.")


def hook_entry(event, timeout, matcher=None, listen=False):
    h = {"type": "command", "command": sys.executable.replace("\\", "/"),
         "args": [HOOK, "listen"] if listen else [HOOK], "timeout": timeout}
    if listen:
        h["asyncRewake"] = True  # background; exit 2 wakes the idle session
    entry = {"hooks": [h]}
    if matcher is not None:
        entry["matcher"] = matcher
    return entry


def is_ours(group):
    return any(HOOK in (h.get("args") or []) or HOOK in h.get("command", "") for h in group.get("hooks", []))


def load_settings():
    return json.loads(SETTINGS.read_text("utf-8")) if SETTINGS.exists() else {}


def write_settings(s):
    if SETTINGS.exists():
        shutil.copy2(SETTINGS, SETTINGS.with_name(f"settings.json.bak-{int(time.time())}"))
    SETTINGS.write_text(json.dumps(s, indent=2, ensure_ascii=False) + "\n", "utf-8")


def strip_ours(s):
    hooks = s.get("hooks", {})
    for ev in list(hooks):
        hooks[ev] = [g for g in hooks[ev] if not is_ours(g)]
        if not hooks[ev]:
            del hooks[ev]
    if not hooks:
        s.pop("hooks", None)
    if STATUSLINE in (s.get("statusLine") or {}).get("command", ""):
        s.pop("statusLine")
    return s


def cmd_install():
    cfg = load_config()
    s = strip_ours(load_settings())
    hooks = s.setdefault("hooks", {})
    listen_timeout = int(cfg["listen_hours"]) * 3600
    wanted = {
        "SessionStart": hook_entry("SessionStart", 15),
        "SessionEnd": hook_entry("SessionEnd", 5),
        "UserPromptSubmit": hook_entry("UserPromptSubmit", 10),
        "PostToolUse": hook_entry("PostToolUse", 10, "*"),
        "Notification": hook_entry("Notification", 15),
        "PermissionRequest": hook_entry("PermissionRequest", int(cfg["permission_wait_minutes"]) * 60 + 60, "*"),
        "Stop": hook_entry("Stop", 30),
    }
    for ev, entry in wanted.items():
        hooks.setdefault(ev, []).append(entry)
    for ev in ("SessionStart", "Stop"):
        hooks[ev].append(hook_entry(ev, listen_timeout, listen=True))
    if not s.get("statusLine") or STATUSLINE in s["statusLine"].get("command", ""):
        py = sys.executable.replace("\\", "/")
        s["statusLine"] = {"type": "command", "command": f'"{py}" "{STATUSLINE}"', "padding": 0}
    else:
        print("У тебя своя statusLine — не трогаю; /usage покажет лимиты только из нашей.")
    write_settings(s)
    print(f"Хуки и statusLine добавлены в {SETTINGS}")
    claude = shutil.which("claude")
    if claude:
        cfg = load_config()
        cfg["claude_path"] = claude
        save_config(cfg)
    if not claude:
        print(f"Не нашёл `claude` в PATH. Выполни вручную:\n  claude mcp add -s user {MCP_NAME} -- "
              f"\"{sys.executable}\" \"{ROOT / 'mcp_server.py'}\"")
        return
    subprocess.run([claude, "mcp", "remove", "-s", "user", MCP_NAME], capture_output=True)
    r = subprocess.run([claude, "mcp", "add", "-s", "user", MCP_NAME, "--", sys.executable,
                        str(ROOT / "mcp_server.py")], capture_output=True, text=True)
    print((r.stdout or r.stderr).strip())


def cmd_uninstall():
    write_settings(strip_ours(load_settings()))
    claude = shutil.which("claude")
    if claude:
        subprocess.run([claude, "mcp", "remove", "-s", "user", MCP_NAME])
    print("Хуки и MCP-сервер удалены.")


def cmd_stop():
    if sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*relay.py*' "
              f"-and $_.CommandLine -like '*{ROOT.name}*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }}")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
        print("Остановлен PID: " + (r.stdout.strip() or "— (не был запущен)"))
    else:
        subprocess.run(["pkill", "-f", str(ROOT / "relay.py")])


def startup_lnk():
    r = subprocess.run(["powershell", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Startup')"],
                       capture_output=True, text=True, check=True)
    return Path(r.stdout.strip()) / "claude-telegram-relay.lnk"


def cmd_autostart(on):
    if sys.platform != "win32":
        sys.exit("autostart реализован только для Windows")
    STARTUP_LNK = startup_lnk()
    if not on:
        STARTUP_LNK.unlink(missing_ok=True)
        print("Автозагрузка выключена.")
        return
    exe = Path(sys.executable).with_name("pythonw.exe")
    exe = exe if exe.exists() else Path(sys.executable)
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK);"
          "$s.TargetPath=$env:EXE;$s.Arguments='\"'+$env:SCRIPT+'\"';$s.WorkingDirectory=$env:WD;"
          "$s.WindowStyle=7;$s.Description='Claude Code Telegram relay';$s.Save()")
    env = dict(__import__("os").environ, LNK=str(STARTUP_LNK), EXE=str(exe),
               SCRIPT=str(ROOT / "relay.py"), WD=str(ROOT))
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, env=env)
    print(f"Автозагрузка включена: {STARTUP_LNK}")


def cmd_home(on, folder=None):
    cfg = load_config()
    cfg["home_enabled"] = on
    if folder:
        if not Path(folder).is_dir():
            sys.exit(f"Нет такой папки: {folder}")
        cfg["home_dir"] = str(Path(folder).resolve())
    if on and not cfg.get("claude_path"):
        cfg["claude_path"] = shutil.which("claude") or ""
    save_config(cfg)
    print(f"Домашняя сессия: {'включена' if on else 'выключена'}"
          + (f", папка {cfg['home_dir']}, permission-mode {cfg['home_permission_mode']}" if on else "")
          + ". Перезапусти relay: python cli.py stop && python cli.py start")


def main():
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    cmd = a[0]
    if cmd == "init" and len(a) == 2:
        return cmd_init(a[1])
    if cmd == "pair":
        return cmd_pair()
    if cmd == "install":
        return cmd_install()
    if cmd == "uninstall":
        return cmd_uninstall()
    if cmd == "stop":
        return cmd_stop()
    if cmd == "home" and len(a) in (2, 3):
        return cmd_home(a[1] in ("on", "1", "true"), a[2] if len(a) == 3 else None)
    if cmd == "autostart" and len(a) == 2:
        return cmd_autostart(a[1] in ("on", "1", "true"))
    cfg = load_config()
    if not is_configured(cfg):
        sys.exit("Не настроено: init + pair.")
    relay = ensure_relay(cfg)
    if not relay:
        sys.exit("Relay не стартовал — смотри relay.log")
    if cmd == "start":
        print("Relay работает.")
    elif cmd == "status":
        print(json.dumps(relay.health(), ensure_ascii=False, indent=2))
    elif cmd == "away" and len(a) == 2:
        print("away =", relay.set_away(a[1] in ("on", "1", "true"))["away"])
    elif cmd == "send" and len(a) >= 2:
        print(relay.send(session_name(), " ".join(a[1:])))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
