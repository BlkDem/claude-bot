"""Shared config + tiny HTTP client for the local relay."""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("TGBRIDGE_CONFIG", ROOT / "config.json"))

DEFAULTS = {
    "bot_token": "",
    "chat_id": None,
    "relay_token": "",
    "host": "127.0.0.1",
    "port": 8787,
    "api_base": "https://api.telegram.org",
    "proxy": "",                    # e.g. "http://127.0.0.1:1080" for Telegram API calls
    "permission_wait_minutes": 30,  # how long PermissionRequest waits for a button press
    "listen_hours": 8,              # how long an idle session keeps listening for Telegram messages
    # "home" session: headless `claude -p` started by the relay when no live session is around
    "home_enabled": False,          # `cli.py home on` turns it on
    "home_dir": str(Path.home() / "projects"),
    "home_permission_mode": "auto",
    "home_model": "",               # empty = your default model
    "home_timeout_minutes": 120,
    "claude_path": "",              # filled by `cli.py install`
    # where `@project` can start a headless session (cli.py home on fills these):
    #   {"kind": "win", "path": "C:/Users/me/projects"}, {"kind": "wsl", "distro": "Debian", "path": "/home/me/projects"}
    "project_roots": [],
    "headless_max_parallel": 3,
    "usage_api": True,
}


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text("utf-8")))
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), "utf-8")


def is_configured(cfg):
    return bool(cfg.get("bot_token") and cfg.get("chat_id") and cfg.get("relay_token"))


def _norm(p):
    return os.path.normcase(os.path.abspath(str(p))).rstrip("\\/")


def is_wsl_path(p):
    p = str(p)
    return p.startswith("/") or p.lower().startswith(("\\\\wsl.localhost\\", "\\\\wsl$\\"))


def win_project_exists(cfg, name):
    return any(r.get("kind") == "win" and (Path(r["path"]) / name).is_dir() for r in cfg.get("project_roots", []))


def session_name(cwd=None, project_dir=None):
    """Session key shown in Telegram: the project folder name ('home' for the home dir).

    A WSL project whose name is also a Windows project gets a '-wsl' suffix (pool vs pool-wsl).
    """
    base = str(project_dir or os.environ.get("CLAUDE_PROJECT_DIR") or cwd or os.getcwd())
    cfg = load_config()
    if is_wsl_path(base):
        name = PurePosixPath(base.replace("\\", "/")).name or "wsl"
        return f"{name}-wsl" if win_project_exists(cfg, name) else name
    home = cfg.get("home_dir")
    if home and _norm(base) == _norm(home):
        return "home"
    return Path(base).name or "claude"


def wsl_pid_alive(distro, pid):
    """Is Linux process `pid` alive in WSL `distro`? (unknown -> True, so we never drop a live session)"""
    try:
        r = subprocess.run(["wsl.exe", "-d", distro, "-e", "test", "-d", f"/proc/{int(pid)}"],
                           capture_output=True, timeout=20, creationflags=0x08000000 if os.name == "nt" else 0)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return True


STATE_DIR = CONFIG_PATH.parent / "state"


def write_state(session, kind, data):
    """Per-session snapshot: kind = 'status' (statusline JSON) or 'hook' (hook input bits)."""
    try:
        STATE_DIR.mkdir(exist_ok=True)
        p = STATE_DIR / f"{session}.{kind}.json"
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(dict(data, _ts=time.time()), ensure_ascii=False), "utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def read_state(session, kind):
    try:
        return json.loads((STATE_DIR / f"{session}.{kind}.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def pid_alive(pid):
    """True while process `pid` runs. (os.kill(pid, 0) would KILL it on Windows.)"""
    if not pid or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    try:
        return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


# localhost must never go through a system proxy
_local_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class RelayError(Exception):
    pass


class Relay:
    def __init__(self, cfg=None):
        self.cfg = cfg or load_config()
        self.base = f"http://{self.cfg['host']}:{self.cfg['port']}"

    def call(self, method, path, body=None, timeout=10):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Authorization": "Bearer " + self.cfg["relay_token"],
                     "Content-Type": "application/json"})
        try:
            with _local_opener.open(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise RelayError(f"relay HTTP {e.code}: {e.read().decode('utf-8', 'replace')}")
        except (urllib.error.URLError, OSError) as e:
            raise RelayError(f"relay unreachable: {e}")

    def health(self, timeout=1.5):
        try:
            return self.call("GET", "/health", timeout=timeout)
        except RelayError:
            return None

    def send(self, session, text, buttons=None):
        return self.call("POST", "/send", {"session": session, "text": text, "buttons": buttons})

    def ask(self, session, text, buttons=None, timeout=1800, include_pending=False, cancel_on_back=False):
        return self.call("POST", "/ask", {
            "session": session, "text": text, "buttons": buttons, "timeout": timeout,
            "include_pending": include_pending, "cancel_on_back": cancel_on_back,
        }, timeout=timeout + 30)

    def inbox(self, session, wait=0, mark=False):
        return self.call("POST", "/inbox", {"session": session, "wait": wait, "mark": mark},
                         timeout=wait + 10)["messages"]

    def set_away(self, away, notify=True):
        return self.call("POST", "/away", {"away": bool(away), "notify": notify})


def ensure_relay(cfg=None, wait=4.0):
    """Start relay.py detached if it is not running. Returns a Relay or None."""
    cfg = cfg or load_config()
    if not is_configured(cfg):
        return None
    relay = Relay(cfg)
    if relay.health():
        return relay
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    cmd = [str(pyw if pyw.exists() else exe), str(ROOT / "relay.py")]
    kw = dict(cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == "nt":
        base = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_GROUP | NO_WINDOW
        try:
            subprocess.Popen(cmd, creationflags=base | 0x01000000, **kw)  # + BREAKAWAY_FROM_JOB
        except OSError:
            subprocess.Popen(cmd, creationflags=base, **kw)
    else:
        subprocess.Popen(cmd, start_new_session=True, **kw)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.25)
        if relay.health(timeout=0.5):
            return relay
    return None
