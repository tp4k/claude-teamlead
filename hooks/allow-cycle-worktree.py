#!/usr/bin/env python3
"""PreToolUse: pre-approve `EnterWorktree` into any linked git worktree.

`/teamlead:cycle` moves the session into its tree with one `EnterWorktree({path})`
call, and later sessions re-enter existing trees the same way (after `--resume`,
on a rework round, to look at another stream). Each prompt lands mid-run where it
reads as the cycle stalling, so every switch into a real linked worktree is
granted — not only a fresh one the cycle just handed over.

The call must be exactly `{path}`, absolute, and name a worktree git registered:
the `.git` → admin dir → `gitdir` link holds both ways (see `linked_tree`), so
fabricated `.git` and `HEAD` files are not enough. A primary checkout, an
arbitrary directory, or a `{name}` call that creates a new tree gets no decision.

Switching only moves the session's cwd and workspace roots; every later tool
call still goes through its own permission check.

It only ever *grants*: anything it does not recognise produces no output and
falls through to the normal permission flow.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def resolved(p: str) -> Path | None:
    """An absolute path with symlinks and `..` resolved, or `None`.

    A relative path would resolve against this hook's cwd, not the session's,
    so it is never granted.
    """
    candidate = Path(p)
    if not candidate.is_absolute():
        return None
    try:
        return candidate.resolve()
    except OSError:
        return None


def linked_tree(tree: Path) -> bool:
    """Whether `tree` is a worktree git registered.

    Registered means git's own two-way link holds: the tree's `.git` names an
    admin dir under `<common>/worktrees/`, that dir's `gitdir` names the tree's
    `.git` back, and `<common>` is a repository. A `.git` file and a `HEAD`
    alone are two files anyone can write.

    Read as files, never by running git: git run inside a fabricated repo
    honours that repo's config, and `core.fsmonitor` there is a command.
    """
    try:
        dot_git = tree / ".git"
        if dot_git.is_symlink():  # would borrow another tree's registration
            return False
        pointer = dot_git.read_text().rstrip("\r\n")
        if not pointer.startswith("gitdir: "):
            return False
        named = tree / pointer.removeprefix("gitdir: ")
        # Checked before `resolve()`, which turns `<file>/..` into a directory
        # that exists although git cannot follow it.
        if not named.is_dir():
            return False
        admin = named.resolve()
        # Relative under `worktree.useRelativePaths`, and then relative to the
        # admin dir, not to this hook's cwd; an absolute one survives the join.
        shared = admin / (admin / "commondir").read_text().rstrip("\r\n")
        backlink = admin / (admin / "gitdir").read_text().rstrip("\r\n")
        if not shared.is_dir() or not backlink.is_file():
            return False
        common, back = shared.resolve(), backlink.resolve()
        return (
            admin.parent == common / "worktrees"
            and back == dot_git
            and (admin / "HEAD").is_file()
            and (common / "HEAD").is_file()
            and (common / "objects").is_dir()
            and (common / "refs").is_dir()
        )
    except OSError:
        return False


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(event, dict) or event.get("tool_name") != "EnterWorktree":
        return 0
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict) or set(tool_input) != {"path"}:
        return 0
    raw = tool_input["path"]
    target = resolved(raw) if isinstance(raw, str) else None
    if target is None or not (target / ".git").is_file() or not linked_tree(target):
        return 0
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "permissionDecisionReason": "teamlead: linked worktree",
            }
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
