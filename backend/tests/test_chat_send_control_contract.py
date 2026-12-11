"""Static contract: UI controls must never be injected into user prose."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "frontend" / "src" / "App.vue"
SERVER = ROOT / "backend" / "agent_framework" / "server.py"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_checks = 0
_fails = 0


def check(condition: bool, label: str) -> None:
    global _checks, _fails
    _checks += 1
    if not condition:
        _fails += 1
    print(f"  {'✓' if condition else '✗'} {label}")


def main() -> None:
    source = APP.read_text(encoding="utf-8")
    server = SERVER.read_text(encoding="utf-8")
    check("【全自动：不用给我看分镜，直接出片】" not in source,
          "frontend does not inject the hidden full-auto instruction prefix")
    check("const goStraight = filmMode.value === \"auto\"" in source,
          "full-auto is represented as a structured per-turn flag")
    check("go_straight: goStraight" in source,
          "the structured go_straight flag is sent to the backend")
    check('localStorage.getItem("ca.filmMode")' not in source,
          "full-auto is not restored as hidden persistent state")
    check('localStorage.setItem("ca.filmMode"' not in source,
          "full-auto is not persisted across messages")
    check('localStorage.removeItem("ca.filmMode")' in source,
          "legacy persisted full-auto state is removed")
    check(source.count('setFilmMode("preview")') >= 2,
          "new conversations and dispatched direct turns reset to preview")
    check(server.count("strip_frontend_control_prefix(req.message)") == 2,
          "both async and sync chat endpoints strip the legacy UI prefix")
    check("from .intent_router import strip_frontend_control_prefix" in server,
          "server uses the shared prefix sanitizer before Agent handling")
    print(f"\n{_checks - _fails}/{_checks} 通过")
    if _fails:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
