#!/usr/bin/env python3
"""PreToolUse on Bash: refuse wait loops that can outlive the agent.

An agent that waits for a slow job writes `until <check>; do sleep N; done`.
The harness moves a foreground command to the background after a few minutes
instead of killing it, so the agent writes its report and finishes while the
loop keeps running: the session lists the agent as "waiting on 1 shell" for
days. Two shapes did that in real runs:

  1. `until ! pgrep -f mutate.py` — `pgrep -f` skips its own ancestors, but it
     matches every *other* shell whose command line names the job, including
     the next agent's identical wait loop. Two such loops keep each other
     alive forever. Refused for every caller: a process-name wait is never
     the right tool when the PID or the completion notice is at hand.
  2. `until grep -q MARKER file` — waits forever when the job crashed or
     printed something else. Refused only for this plugin's subagents: the
     user's own shell loops are not this plugin's business.

The check is lexical, not a shell parser. Quoted data is dropped, so a loop
quoted as data passes and a quoted `done` cannot hide a loop's `sleep`; quoted
code (`bash -c '...'`, `"$(...)"`) is kept and inspected. Heredoc bodies are
data too, unless the heredoc feeds a shell (`bash <<EOF`). Each rule looks only
inside one loop, from its keyword to its own `done`, so a `pgrep` or `sleep`
next to a finished loop is not a wait.
macOS ships no `timeout`, so the bounded form offered is a counted `for` loop,
which this hook never matches.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROLES = {"implementer", "verifier", "triage", "planner", "plan-validator",
         "plan-reviewer", "writer", "code-reviewer"}
# A quoted string, or a comment: `#` starting a word, outside quotes, to end of line.
QUOTED_RE = re.compile(
    r"'[^']*'|\"(?:\\.|[^\"\\])*\"|(?:^|(?<=[\s;&|()]))#[^\n]*", re.M
)
# A shell word, not a suffix: `/bin/zsh` and `nohup bash` count, `wait.sh` does not.
SHELL = r"(?:^|(?<=[\s;&|({/`]))(?:ba|z|da|k)?sh\b"
SHELL_C_RE = re.compile(SHELL + r"(?:\s+-[a-zA-Z]+)*\s+-[a-zA-Z]*c\s*$")
# A shell reading stdin, flags and redirects allowed: `bash -s >log 2>&1 <<EOF`.
SHELL_STDIN_RE = re.compile(SHELL + r"(?:\s+(?:-[a-zA-Z]+|\d*>>?&?\s*\S+))*\s*$")
HEREDOC_RE = re.compile(
    r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n(.*?)(?:\n[ \t]*\2[ \t]*(?=\n|$)|\Z)",
    re.DOTALL)
# `\$(...)` is literal text, not a substitution.
SUBST_RE = re.compile(r"(?<!\\)\$\(([^()]*)\)")
# A keyword only in command position: at the start or after a separator.
LOOP_RE = re.compile(r"(?:^|[;&|({`\n]|\bdo|\bthen|\belse)\s*(?:until|while)\b")
DO_DONE_RE = re.compile(r"(?:^|[;&|(){}\n])\s*(do|done)\b")
# A command word, not an argument: `do sleep 5` and `until ! pgrep -f x` count,
# `grep -n sleep f` and `echo pgrep -f x` do not.
COMMAND = (r"(?:^|[;&|({`!\n]|\bdo|\bthen|\belse|\bwhile|\buntil|\bif)\s*"
           # assignments, wrappers and their flags: `LC_ALL=C`, `time`, `nice -n 5`
           # `command -v x` only looks x up, so it is no wrapper
           r"(?:(?:\w+=\S*|command(?!\s+-[vV])|exec|time|nice|nohup|env|sudo|-\S+|\d+)"
           r"\s+)*"
           r"(?:\S*/)?")
SLEEP_RE = re.compile(COMMAND + r"sleep\b")
PROCESS_WAIT_RE = re.compile(COMMAND + r"p(?:grep|kill)\b[^;&|\n]*\s-[a-zA-Z]*f")

BOUNDED = (
    "Do not poll in an until/while loop: the harness moves it to the "
    "background after a few minutes and it outlives you if its condition never "
    "comes true. Either run the job with run_in_background and wait for its "
    "completion notice, or poll with a counted loop such as "
    "`for i in $(seq 60); do grep -q DONE \"$F\" && break; sleep 10; done` "
    "(macOS has no `timeout`). To wait on a process, use its PID "
    "(`kill -0 $PID`) inside that counted loop."
)
PROCESS_WAIT = (
    "`pgrep -f`/`pkill -f` in a wait loop matches every other shell whose "
    "command line names the job, including another agent's identical loop, so "
    "such loops keep each other alive forever. "
)


def plugin_name() -> str:
    manifest = Path(__file__).resolve().parent.parent / ".claude-plugin" / "plugin.json"
    try:
        name = json.loads(manifest.read_text()).get("name")
    except (OSError, ValueError, AttributeError):
        return "teamlead"
    return name if isinstance(name, str) and name else "teamlead"


def is_plugin_agent(event: dict) -> bool:
    """`<this plugin>:<role>` exactly: another plugin's `x:verifier` is not ours."""
    agent_type = event.get("agent_type")
    if not isinstance(agent_type, str) or ":" not in agent_type:
        return False
    plugin, role = agent_type.rsplit(":", 1)
    return plugin == plugin_name() and role in ROLES


def drop_heredocs(command: str) -> str:
    """Heredoc bodies are data (`cat <<'EOF'`) unless a shell reads them.

    Done before quotes: an apostrophe in a body would pair with a quote on
    another line and swallow the code between them.
    """
    def keep(match: re.Match[str]) -> str:
        # The logical line: `bash \<newline> <<EOF` still feeds the body to bash.
        line = command[:match.start()].replace("\\\n", " ").rsplit("\n", 1)[-1]
        rest = match.group(3)
        if SHELL_STDIN_RE.search(line):
            return f"{rest}\n{match.group(4)}\n"
        if match.group(1):
            return f"{rest}\n"
        # Unquoted `<<EOF` still runs each $(...) in the body, whatever reads it.
        subs = "".join(f"; {sub} ;" for sub in SUBST_RE.findall(match.group(4)))
        return f"{rest}{subs}\n"
    return HEREDOC_RE.sub(keep, command)


def code_only(command: str) -> str:
    """The command with quoted data dropped and quoted code kept inline.

    A quoted string is data (`printf '...'`, `grep -c '...'`) unless a shell
    runs it: the argument of `sh|bash|zsh|dash|ksh -c`, or a `$(...)` inside
    double quotes.
    """
    def keep(match: re.Match[str]) -> str:
        quoted = match.group(0)
        if quoted.startswith("#"):
            return ""
        if SHELL_C_RE.search(command[:match.start()]):
            return f"; {code_only(quoted[1:-1])} ;"
        if quoted.startswith('"'):
            inner = [code_only(sub) for sub in SUBST_RE.findall(quoted)]
            return "".join(f"; {sub} ;" for sub in inner) or "''"
        return "''"
    return QUOTED_RE.sub(keep, command)


def loop_spans(code: str) -> list[str]:
    """Each until/while loop from its keyword to its own `done`, nesting counted."""
    spans = []
    for start in LOOP_RE.finditer(code):
        depth, end = 0, len(code)
        for word in DO_DONE_RE.finditer(code, start.end()):
            depth += 1 if word.group(1) == "do" else -1
            if depth == 0:
                end = word.end()
                break
        spans.append(code[start.start():end])
    return spans


def reason_to_refuse(command: str, plugin_agent: bool) -> str | None:
    # An escaped backtick is a literal character: glue it to the next word so it
    # never starts a command. shortcut: misreads `\\`` (escaped backslash, then a
    # real backtick), which nobody writes in a wait loop.
    command = command.replace("\\`", "_")
    # bash joins a continued line, but not inside a quoted heredoc body: join after
    # the bodies are gone, or a body's trailing `\` would swallow its EOF line.
    code = drop_heredocs(command).replace("\\\n", " ")
    loops = loop_spans(code_only(code))
    if any(PROCESS_WAIT_RE.search(loop) for loop in loops):
        return PROCESS_WAIT + BOUNDED
    if plugin_agent and any(SLEEP_RE.search(loop) for loop in loops):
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
    reason = reason_to_refuse(command, is_plugin_agent(event))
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
