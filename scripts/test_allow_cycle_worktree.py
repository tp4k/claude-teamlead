#!/usr/bin/env python3
"""Regression suite for hooks/allow-cycle-worktree.py.

Run it with:  python3 scripts/test_allow_cycle_worktree.py

The hook grants `EnterWorktree({path})` into any linked worktree git registered
and must stay silent for every other switch. Each case builds a real git repo
with a linked worktree, because "is a linked worktree" is the whole grant.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "hooks" / "allow-cycle-worktree.py"

results: list[tuple[str, bool, str]] = []


def check(name: str, event: object, allow: bool) -> None:
    payload = event if isinstance(event, str) else json.dumps(event)
    r = subprocess.run([sys.executable, str(HOOK)], input=payload,
                       capture_output=True, text=True, check=False)
    if allow:
        try:
            out = json.loads(r.stdout)["hookSpecificOutput"]
            ok = out["permissionDecision"] == "allow" and r.returncode == 0
        except (ValueError, KeyError, TypeError):
            ok = False
    else:
        ok = r.stdout.strip() == "" and r.returncode == 0
    results.append(
        (name, ok, f"exit={r.returncode} stdout={r.stdout!r} stderr={r.stderr!r}")
    )


def enter(path: object) -> dict:
    return {"tool_name": "EnterWorktree", "session_id": "s",
            "tool_input": {"path": path}}


def git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


def fixture(tmp: Path) -> tuple[Path, Path]:
    repo, tree = tmp / "repo", tmp / "repo-slug"
    repo.mkdir()
    git("-C", str(repo), "init", "-q", "-b", "main")
    git("-C", str(repo), "-c", "user.email=e@x", "-c", "user.name=e",
        "commit", "-q", "--allow-empty", "-m", "base")
    git("-C", str(repo), "worktree", "add", "-q", "-b", "feat/slug", str(tree))
    return repo, tree


def case_linked_worktrees_are_allowed(tmp: Path) -> None:
    repo, tree = fixture(tmp)
    check("a linked worktree is allowed", enter(str(tree)), allow=True)
    check("a spelling with `..` that lands on it is allowed too",
          enter(str(tree / "sub" / "..")), allow=True)
    detached = tmp / "repo-detached"
    git("-C", str(repo), "worktree", "add", "-q", "--detach", str(detached))
    check("a detached-HEAD worktree is allowed", enter(str(detached)), allow=True)
    rel = tmp / "repo-rel"
    git("-C", str(repo), "-c", "worktree.useRelativePaths=true", "worktree", "add",
        "-q", "-b", "feat/rel", str(rel))
    check("a worktree made with relative links is allowed", enter(str(rel)),
          allow=True)


def case_everything_else_gets_no_decision(tmp: Path) -> None:
    repo, tree = fixture(tmp)
    check("the primary checkout is not granted", enter(str(repo)), allow=False)
    check("a plain directory is not granted", enter(str(tmp)), allow=False)
    check("a relative path is not granted", enter("repo-slug"), allow=False)
    check("a `name` call (create a new tree) is not granted",
          {"tool_name": "EnterWorktree", "tool_input": {"name": "x"}}, allow=False)
    check("a call carrying both `path` and `name` is not granted",
          {"tool_name": "EnterWorktree",
           "tool_input": {"path": str(tree), "name": "x"}}, allow=False)
    check("another tool is not our business",
          {"tool_name": "Bash", "tool_input": {"path": str(tree)}}, allow=False)
    check("malformed stdin exits 0 silently", "{not json", allow=False)


def case_a_removed_tree_loses_the_grant(tmp: Path) -> None:
    repo, tree = fixture(tmp)
    git("-C", str(repo), "worktree", "remove", str(tree))
    tree.mkdir()
    check("a plain directory where a tree used to be is not granted",
          enter(str(tree)), allow=False)


def case_fabricated_git_files_are_not_a_worktree(tmp: Path) -> None:
    """`.git` and `HEAD` are just files anyone can write."""
    _, tree = fixture(tmp)
    fake, admin = tmp / "fake", tmp / "fake-admin"
    fake.mkdir()
    admin.mkdir()
    (admin / "HEAD").write_text("ref: refs/heads/feat/slug\n")
    (admin / "commondir").write_text("..\n")
    (admin / "gitdir").write_text(f"{fake}/.git\n")
    (fake / ".git").write_text(f"gitdir: {admin}\n")
    check("fabricated `.git`, `HEAD` and `commondir` are not granted",
          enter(str(fake)), allow=False)
    twin = tmp / "twin"
    twin.mkdir()
    (twin / ".git").write_text((tree / ".git").read_text())
    check("a directory claiming a real tree's admin dir is not granted",
          enter(str(twin)), allow=False)
    pointer = (tree / ".git").read_text()
    (tree / ".git").write_text(pointer.replace("gitdir: ", "gitdir:"))
    check("a pointer git itself cannot parse is not granted", enter(str(tree)),
          allow=False)
    (tree / ".git").write_text(pointer)
    links = Path(pointer.removeprefix("gitdir: ").rstrip("\n"))
    for name in ("commondir", "gitdir"):
        kept = (links / name).read_text()
        (links / name).write_text(" " + kept)
        check(f"a `{name}` git would not resolve is not granted", enter(str(tree)),
              allow=False)
        (links / name).write_text(kept)
    # `<file>/..` reads as a directory once normalised; git cannot follow it.
    (tree / ".git").write_text(f"gitdir: {links}/HEAD/..\n")
    check("a pointer through a file is not granted", enter(str(tree)), allow=False)
    (tree / ".git").write_text(pointer)
    for name, through in (("commondir", "HEAD/../../.."),
                          ("gitdir", f"{links}/HEAD/../../../../../{tree.name}/.git")):
        kept = (links / name).read_text()
        (links / name).write_text(through + "\n")
        check(f"a `{name}` through a file is not granted", enter(str(tree)),
              allow=False)
        (links / name).write_text(kept)
    check("the restored links are granted again", enter(str(tree)), allow=True)
    (twin / ".git").unlink()
    (twin / ".git").symlink_to(tree / ".git")
    check("a directory whose `.git` is a symlink to a real tree's is not granted",
          enter(str(twin)), allow=False)


def case_incomplete_metadata_is_not_a_worktree(tmp: Path) -> None:
    """The right layout, with a part git itself requires taken away."""
    for part in ("repo/.git/worktrees/repo-slug/HEAD", "repo/.git/refs"):
        base = tmp / Path(part).name
        base.mkdir()
        _, tree = fixture(base)
        (base / part).rename(base / "gone")
        check(f"a tree whose repository lacks {part} is not granted",
              enter(str(tree)), allow=False)


CASES = [
    case_linked_worktrees_are_allowed,
    case_everything_else_gets_no_decision,
    case_a_removed_tree_loses_the_grant,
    case_fabricated_git_files_are_not_a_worktree,
    case_incomplete_metadata_is_not_a_worktree,
]


def main() -> int:
    for case in CASES:
        with tempfile.TemporaryDirectory() as d:
            case(Path(d).resolve())
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
        if not ok:
            print(f"      {detail}")
    failed = sum(1 for _, ok, _ in results if not ok)
    print(f"\n=== {len(results) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
