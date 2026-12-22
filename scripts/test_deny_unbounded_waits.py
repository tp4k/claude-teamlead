#!/usr/bin/env python3
"""Regression suite for hooks/deny-unbounded-waits.py.

Run it with:  python3 scripts/test_deny_unbounded_waits.py

The loops below are copied from real agent transcripts that stayed "waiting on
1 shell" for days. The silent cases matter as much: this hook sees every Bash
call in every session that loads the plugin.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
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
    ("bracket pattern is still a process wait",
     None, "while pgrep -f '[m]utate.py' >/dev/null; do sleep 15; done", True),
    ("option operand before -f",
     None, 'while pgrep -u "$USER" -f mutate.py; do sleep 1; done', True),
    ("loop quoted as data passes",
     None, "printf '%s' 'while pgrep -f mutate.py; do sleep 1; done'", False),
    ("quoted done cannot hide sleep",
     AGENT, "until grep -q READY f; do echo 'done waiting'; sleep 1; done", True),
    ("nested loop cannot hide sleep",
     AGENT, "until false; do for i in 1; do :; done; sleep 1; done", True),
    ("another plugin's verifier",
     "other-plugin:verifier", "until true; do sleep 1; done", False),
    ("un-namespaced verifier",
     "release-verifier", "until true; do sleep 1; done", False),
    ("pgrep after a finished loop",
     None, "git log --format=%H | while read sha; do echo $sha; done; "
     "pgrep -f worker.py", False),
    ("sleep after a finished loop, agent",
     AGENT, "while read l; do echo $l; done < f; sleep 2", False),
    ("wait loop inside bash -c",
     None, "bash -c 'while pgrep -f mutate.py; do sleep 10; done'", True),
    ("wait loop inside zsh -lc, agent",
     AGENT, "zsh -lc 'until grep -q DONE f; do sleep 5; done'", True),
    ("wait loop in a quoted command substitution, agent",
     AGENT, 'echo "$(until grep -q DONE f; do sleep 5; done)"', True),
    ("grep -c pattern is not shell code",
     None, "grep -c 'while pgrep -f mutate.py; do sleep 1; done' t.txt", False),
    ("heredoc body is data",
     None, "cat <<'EOF'\nwhile pgrep -f mutate.py; do sleep 1; done\nEOF", False),
    ("heredoc body with an apostrophe is data, agent",
     AGENT, "cat > f <<EOF\nit's until x; do sleep 1; done\nEOF\necho ok", False),
    ("heredoc fed to a shell is code",
     None, "bash <<'EOF'\nwhile pgrep -f mutate.py; do sleep 1; done\nEOF", True),
    ("loop after a heredoc still counts, agent",
     AGENT, "cat > f <<'EOF'\nx\nEOF\nuntil grep -q x f; do sleep 1; done", True),
    ("$(...) in an unquoted heredoc runs, agent",
     AGENT, "cat <<EOF\n$(until grep -q DONE f; do sleep 5; done)\nEOF", True),
    ("$(...) in a quoted heredoc is data, agent",
     AGENT, "cat <<'EOF'\n$(until grep -q DONE f; do sleep 5; done)\nEOF", False),
    ("a comment is not code",
     None,
     "while read l; do echo $l  # pgrep -f worker.py was the old check\ndone < f",
     False),
    ("a quoted # is not a comment",
     None, "echo '#'; while pgrep -f mutate.py; do sleep 1; done", True),
    ("sleep as a grep argument is not a sleep, agent",
     AGENT, 'while read -r f; do grep -n sleep "$f"; done < files.txt', False),
    ("heredoc fed to a redirected shell is code",
     None, "bash >out.log 2>&1 <<EOF\nwhile pgrep -f mutate.py; do sleep 1; done\nEOF",
     True),
    ("/bin/sleep is a sleep, agent",
     AGENT, "until grep -q DONE f; do /bin/sleep 5; done", True),
    ("command sleep is a sleep, agent",
     AGENT, "until grep -q DONE f; do command sleep 5; done", True),
    ("heredoc written to a .sh file is data",
     None,
     "cat > wait.sh 2>/dev/null <<'EOF'\nwhile pgrep -f w.py; do sleep 1; done\nEOF",
     False),
    ("shell inside backticks",
     None, "echo `bash -c 'while pgrep -f worker.py; do sleep 1; done'`", True),
    ("loop inside backticks, agent",
     AGENT, "x=`until grep -q DONE f; do sleep 5; done`", True),
    ("escaped backticks are printed text",
     None, "echo \\`bash -c 'while pgrep -f worker.py; do sleep 1; done'\\`", False),
    ("printed pgrep is not a wait",
     None, 'while read -r job; do echo pgrep -f "$job"; done < jobs.txt', False),
    ("continued pgrep line is a wait",
     None, "while pgrep \\\n    -f mutate.py; do sleep 5; done", True),
    ("assignment before pgrep",
     None, "while LC_ALL=C pgrep -f mutate.py; do sleep 5; done", True),
    ("time before pgrep",
     None, "while time pgrep -f mutate.py; do sleep 5; done", True),
    ("continued line in a quoted heredoc keeps its EOF",
     None,
     "cat <<'EOF'\nexample \\\nEOF\nwhile pgrep -f mutate.py; do sleep 5; done",
     True),
    ("continued line joins a shell to its heredoc",
     None, "bash \\\n  <<'EOF'\nwhile pgrep -f mutate.py; do sleep 5; done\nEOF", True),
    ("command -v only looks sleep up, agent",
     AGENT, 'while read -r t; do command -v sleep "$t"; done < tools.txt', False),
    ("escaped $(...) in an unquoted heredoc is text",
     None, "cat <<EOF\n\\$(while pgrep -f worker.py; do sleep 1; done)\nEOF", False),
    ("path-qualified shell -fc",
     None, "/bin/zsh -fc 'while pgrep -f mutate.py; do sleep 1; done'", True),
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


def registered_command_survives_spaced_root() -> bool:
    """hooks.json's own command line, run by a shell from a root with a space."""
    hooks = json.loads((HOOK.parent / "hooks.json").read_text())["hooks"]
    command = next(h["command"] for entry in hooks["PreToolUse"]
                   for h in entry["hooks"] if HOOK.name in h["command"])
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "plugin with spaces"
        shutil.copytree(HOOK.parent.parent, root,
                        ignore=shutil.ignore_patterns(".git", "evals"))
        event = {"tool_name": "Bash", "agent_type": AGENT,
                 "tool_input": {"command": "until x; do sleep 1; done"}}
        done = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(event),
                              capture_output=True, text=True, check=False,
                              env={**os.environ, "CLAUDE_PLUGIN_ROOT": str(root)})
    return done.returncode == 0 and '"deny"' in done.stdout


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
    ok = registered_command_survives_spaced_root()
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  registered command from a spaced root")
    print(f"\n{len(cases) + 1 - failed}/{len(cases) + 1} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
