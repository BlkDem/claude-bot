"""Claude Code status line: saves the session snapshot for /usage and prints a compact line.

  Opus · high · ctx 34% · 5h 23% · 7d 41% · ✈ away
"""
import json
import sys
from pathlib import Path

from common import STATE_DIR, session_name, write_state


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    except ValueError:
        data = {}
    ws = data.get("workspace") or {}
    base = ws.get("project_dir") or data.get("cwd")
    session = session_name(project_dir=base) if base else None
    if session:
        write_state(session, "status", data)

    parts = []
    model = (data.get("model") or {}).get("display_name")
    if model:
        parts.append(model)
    effort = (data.get("effort") or {}).get("level")
    if effort:
        parts.append(effort)
    ctx = (data.get("context_window") or {}).get("used_percentage")
    if ctx is not None:
        parts.append(f"ctx {ctx:.0f}%")
    rl = data.get("rate_limits") or {}
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        pct = (rl.get(key) or {}).get("used_percentage")
        if pct is not None:
            parts.append(f"{label} {pct:.0f}%")
    if (STATE_DIR / "away.flag").exists():
        parts.append("✈ away")
    sys.stdout.buffer.write(" · ".join(parts).encode("utf-8"))


if __name__ == "__main__":
    main()
