#!/usr/bin/env python3
"""PreToolUse on Bash: refuse wait loops that can never end.

An agent that waits for a slow job writes `until <check>; do sleep N; done`.
The harness moves a foreground command to the background after a few minutes
instead of killing it, so the agent writes its report and finishes while the
loop keeps running: the session lists the agent as "waiting on 1 shell" for
days. Two shapes did that in real runs:

  1. `until ! pgrep -f mutate.py` — `pgrep -f` matches full command lines, and
     the loop's own `zsh -c '... pgrep -f mutate.py ...'` contains the pattern,
     so the check always succeeds. Every such loop also keeps its siblings
     alive. This is a bug in any session, so it is refused for every caller.
  2. `until grep -q MARKER file` — waits forever when the job crashed or
     printed something else. Refused only for teamlead subagents: the user's
     own shell loops are not this plugin's business.

macOS ships no `timeout`, so the bounded form offered is a counted `for` loop,
which this hook never matches.
"""
from __future__ import annotations

import json
import re
import sys

ROLES = ("implementer", "verifier", "triage", "planner", "plan-validator",
         "plan-reviewer", "writer", "code-reviewer")
LOOP_RE = re.compile(r"\b(?:until|while)\b.*?\bdo\b.*?\bdone\b", re.DOTALL)
# `[m]utate.py` is the bracket trick that keeps pgrep from matching itself.
SELF_MATCH_RE = re.compile(
    r"\bp(?:grep|kill)\s+(?:-\w+\s+)*-\w*f\w*\s+['\"]?[^\[\s;|&'\"]")

BOUNDED = (
    "Do not poll in an until/while loop: the harness moves it to the "
    "background after a few minutes and it outlives you if its condition never "
    "comes true. Either run the job with run_in_background and wait for its "
    "completion notice, or poll with a counted loop such as "
    "`for i in $(seq 60); do grep -q DONE \"$F\" && break; sleep 10; done` "
    "(macOS has no `timeout`). To wait on a process, use its PID "
    "(`kill -0 $PID`) inside that counted loop."
)


def is_teamlead_agent(event: dict) -> bool:
    """Matched on the role suffix: the plugin's installed name is the user's."""
    agent_type = event.get("agent_type")
    return isinstance(agent_type, str) and agent_type.endswith(ROLES)


def reason_to_refuse(command: str, teamlead: bool) -> str | None:
    loops = LOOP_RE.findall(command)
    if any(SELF_MATCH_RE.search(loop) for loop in loops):
        return ("`pgrep -f`/`pkill -f` in a wait loop matches the loop's own "
                "shell, whose command line contains the pattern, so the loop "
                "never ends. " + BOUNDED)
    if teamlead and any(re.search(r"\bsleep\b", loop) for loop in loops):
        return BOUNDED
    return None


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(event, dict) or event.get("tool_name") != "Bash":
        return 0
    tool_input = event.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return 0
    reason = reason_to_refuse(command, is_teamlead_agent(event))
    if reason is None:
        return 0
    # JSON with exit 0, not exit 2: see deny() in deny-out-of-scope-writes.py.
    json.dump({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
