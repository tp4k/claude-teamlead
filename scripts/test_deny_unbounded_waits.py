#!/usr/bin/env python3
"""Regression suite for hooks/deny-unbounded-waits.py.

Run it with:  python3 scripts/test_deny_unbounded_waits.py

The loops below are copied from real agent transcripts that stayed "waiting on
1 shell" for days. The silent cases matter as much: this hook sees every Bash
call in every session that loads the plugin.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "hooks" / "deny-unbounded-waits.py"
AGENT = "teamlead:verifier"

CASES: list[tuple[str, str | None, str, bool]] = [
    # (name, agent_type, command, refused)
    ("self-matching pgrep loop, agent",
     AGENT, "until ! pgrep -f mutate.py >/dev/null; do sleep 10; done; echo ok", True),
    ("self-matching pgrep loop, any session",
     None, "while pgrep -f mutate.py >/dev/null; do sleep 15; done", True),
    ("pgrep with combined flags",
     None, "while pgrep -lf mutate.py; do sleep 5; done", True),
    ("bracket trick does not self-match",
     None, "while pgrep -f '[m]utate.py' >/dev/null; do sleep 15; done", False),
    ("pgrep without -f", None, "while pgrep python3; do sleep 5; done", False),
    ("unbounded grep loop, agent",
     AGENT, 'F=out.txt; until grep -q "^# fail" $F; do sleep 5; done; cat $F', True),
    ("multi-line loop, agent",
     "teamlead:implementer", "until [ -s f ]\ndo\n  sleep 15\ndone", True),
    ("unbounded grep loop, user's own session",
     None, "until grep -q done f; do sleep 5; done", False),
    ("unbounded loop, non-teamlead agent",
     "general-purpose", "until grep -q done f; do sleep 5; done", False),
    ("counted for loop, agent",
     AGENT, 'for i in $(seq 60); do grep -q DONE "$F" && break; sleep 10; done', False),
    ("while-read loop without sleep, agent",
     AGENT, "git log --format=%H | while read sha; do echo $sha; done", False),
    ("plain command, agent", AGENT, "python3 scripts/mutate.py --repo .", False),
]


def run(agent_type: str | None, command: str, tool: str = "Bash") -> str:
    event: dict[str, object] = {"tool_name": tool, "tool_input": {"command": command}}
    if agent_type is not None:
        event["agent_type"] = agent_type
    done = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event),
                          capture_output=True, text=True, check=True)
    return done.stdout


def main() -> int:
    failed = 0
    cases = [*CASES, ("other tool is ignored", AGENT, "", False)]
    for name, agent_type, command, refused in cases:
        tool = "Read" if name == "other tool is ignored" else "Bash"
        out = run(agent_type, command or "until x; do sleep 1; done", tool)
        got = bool(out) and json.loads(out)["hookSpecificOutput"][
            "permissionDecision"] == "deny"
        ok = got == refused
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    print(f"\n{len(cases) - failed}/{len(cases)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
