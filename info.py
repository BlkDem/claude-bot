"""/usage /model /effort: read session snapshots, change defaults in ~/.claude/settings.json.

A running Claude Code session can't be switched from outside (only /model, /effort in the
terminal or Remote Control), so /model and /effort with an argument change the default
for NEW sessions; without an argument they show what each session runs on now.
"""
import json
import os
import time
from datetime import datetime
from pathlib import Path

from common import STATE_DIR, read_state

SETTINGS = Path(os.environ.get("TGBRIDGE_CLAUDE_SETTINGS") or Path.home() / ".claude" / "settings.json")
MODEL_ALIASES = ["default", "best", "fable", "opus", "sonnet", "haiku", "opusplan", "opus[1m]", "sonnet[1m]"]
EFFORT_LEVELS = ["low", "medium", "high", "xhigh", "max", "auto"]
EFFORT_IN_SETTINGS = ["low", "medium", "high", "xhigh"]  # 'max' is per-session only
FRESH = 6 * 3600  # ignore snapshots older than this


# ---------------------------------------------------------------- snapshots
def snapshots():
    """{session: merged dict} from state/*.status.json and state/*.hook.json, freshest first."""
    out = {}
    if not STATE_DIR.exists():
        return out
    for p in STATE_DIR.glob("*.json"):
        session, kind = p.name[:-5].rsplit(".", 1)
        d = read_state(session, kind)
        if d and time.time() - d.get("_ts", 0) < FRESH:
            out.setdefault(session, {})[kind] = d
    return dict(sorted(out.items(), key=lambda kv: -max(v.get("_ts", 0) for v in kv[1].values())))


def session_model(snap):
    st, hk = snap.get("status", {}), snap.get("hook", {})
    m = st.get("model") or {}
    name = m.get("display_name") or m.get("id") or hk.get("model")
    if isinstance(name, dict):
        name = name.get("display_name") or name.get("id")
    return name or "?"


def session_effort(snap):
    st, hk = snap.get("status", {}), snap.get("hook", {})
    fresher = st if st.get("_ts", 0) >= hk.get("_ts", 0) else hk
    other = hk if fresher is st else st
    return (fresher.get("effort") or {}).get("level") or (other.get("effort") or {}).get("level") or "—"


def fmt_reset(ts):
    if not ts:
        return ""
    left = int(ts - time.time())
    if left <= 0:
        return "уже сброшен"
    h, m = divmod(left // 60, 60)
    d, h = divmod(h, 24)
    when = datetime.fromtimestamp(ts).strftime("%d.%m %H:%M" if d else "%H:%M")
    span = (f"{d} д {h} ч" if d else f"{h} ч {m} мин" if h else f"{m} мин")
    return f"сброс {when} (через {span})"


def bar(pct, width=10):
    filled = round(min(max(pct, 0), 100) / 100 * width)
    return "▓" * filled + "░" * (width - filled)


# ---------------------------------------------------------------- /usage
def usage_text(active=None):
    snaps = snapshots()
    lines = []
    limits_src = next(((s, v["status"]) for s, v in snaps.items()
                       if v.get("status", {}).get("rate_limits")), None)
    if limits_src:
        s, st = limits_src
        rl = st["rate_limits"]
        ago = int((time.time() - st["_ts"]) / 60)
        lines.append(f"📊 Лимиты (данные {ago} мин назад):")
        for key, title in (("five_hour", "5 часов"), ("seven_day", "Неделя")):
            w = rl.get(key)
            if w:
                pct = w.get("used_percentage") or 0
                lines.append(f"{title}: {bar(pct)} {pct:.0f}% · {fmt_reset(w.get('resets_at'))}")
        sp = rl.get("spend_limit")
        if sp:
            lines.append(f"Бюджет: {bar(sp.get('used_percentage') or 0)} ${sp.get('used_usd', 0):.2f} "
                         f"из ${sp.get('limit_usd', 0):.0f} · {fmt_reset(sp.get('resets_at'))}")
    else:
        lines.append("📊 Лимитов пока нет: Claude Code отдаёт их статусной строке после первого ответа "
                     "модели (только для подписки Pro/Max/Ultra).")
    if snaps:
        lines.append("\nСессии:")
        for s, v in snaps.items():
            st = v.get("status", {})
            ctx = (st.get("context_window") or {}).get("used_percentage")
            parts = [session_model(v), session_effort(v)]
            if ctx is not None:
                parts.append(f"контекст {ctx:.0f}%")
            lines.append(f"{'▶' if s == active else '·'} {s} — " + " · ".join(parts))
    return "\n".join(lines)


# ---------------------------------------------------------------- settings
def read_settings():
    try:
        return json.loads(SETTINGS.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def update_settings(key, value):
    s = read_settings()
    if value is None:
        s.pop(key, None)
    else:
        s[key] = value
    tmp = SETTINGS.with_name(f"settings.json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(s, indent=2, ensure_ascii=False) + "\n", "utf-8")
    os.replace(tmp, SETTINGS)


def sessions_line(fn):
    snaps = snapshots()
    if not snaps:
        return "Активных сессий с данными нет."
    return "\n".join(f"· {s}: {fn(v)}" for s, v in snaps.items())


NOTE = ("\n\nℹ️ Запущенную сессию снаружи не переключить: это делается командой в терминале "
        "или через Remote Control. Новое значение подхватят новые сессии.")


def model_cmd(arg):
    default = read_settings().get("model") or "default"
    if not arg:
        return (f"🧠 Сейчас:\n{sessions_line(session_model)}\n\nПо умолчанию для новых сессий: {default}\n"
                f"Сменить: /model <{'|'.join(MODEL_ALIASES)}> или полный id (claude-…)")
    arg = arg.strip()
    if arg not in MODEL_ALIASES and not arg.startswith("claude-"):
        return f"Не знаю модель «{arg}». Варианты: {', '.join(MODEL_ALIASES)} или полный id claude-…"
    update_settings("model", None if arg == "default" else arg)
    return f"✅ Модель по умолчанию: {arg} (было {default})." + NOTE.replace("командой", "командой /model")


def effort_cmd(arg):
    default = read_settings().get("effortLevel") or "auto"
    if not arg:
        return (f"⚡ Сейчас:\n{sessions_line(session_effort)}\n\nПо умолчанию для новых сессий: {default}\n"
                f"Сменить: /effort <{'|'.join(EFFORT_LEVELS)}>")
    arg = arg.strip().lower()
    if arg not in EFFORT_LEVELS:
        return f"Не знаю уровень «{arg}». Варианты: {', '.join(EFFORT_LEVELS)}"
    if arg == "max":
        return "«max» нельзя задать по умолчанию: Claude Code принимает его только внутри сессии (/effort max)."
    update_settings("effortLevel", None if arg == "auto" else arg)
    return f"✅ Effort по умолчанию: {arg} (было {default})." + NOTE.replace("командой", "командой /effort")
