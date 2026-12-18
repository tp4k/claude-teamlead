#!/usr/bin/env python3
"""In-place mutation gate: does the stream's test command notice a broken line?

Usage: python3 mutate.py --repo <worktree> --base <sha> --cmd "<test command>"
           (--commits <sha> [<sha> ...] | --files <path> [<path> ...])
           [--probes <probes.json>] [--check-cmd "<cmd with {file}>"]
           [--max-generic 20] [--time-box 600] [--out <report.md>]
           [--equivalents <equivalents.json>]

The verifier runs this after every brief command passes and while every
repository writer is idle. Before any mutant the test command runs once on the
unmodified tree, inside the time box; a failure or timeout there is a refusal,
because a command that fails for any reason would otherwise kill every mutant.
It works in the given worktree, one mutant at a
time: patch one file, run the test command, restore the file with
`git checkout -- <file>`. A survivor (the command still passes on broken code)
means the tests do not pin that line.

Mutants, in run order:
  * probes — `--probes` is a JSON list of {"probe", "file", "old", "new"}: the
    implementer's concrete patch per brief `probe:` line. `old` is replaced once,
    verbatim. An `old` absent from the file is NOT APPLIED and fails the gate,
    because an unapplied probe measures nothing. `file` must be a tracked regular
    file (not a symlink, not untracked or ignored) inside the repo, or the run is
    a usage error. Probes do not count against `--max-generic`. A probe on a
    file the generic pass skips (a stylesheet, say) still runs: it is explicit.
  * generic — text ops on this stream's changed lines only: delete the line,
    flip `==`/`!=`, `<`/`<=`, `&&`/`||`, `true`/`false`, drop `return`, drop
    `await`. Blank lines, comment-only lines, bare-string/docstring lines in `.py`
    files, files ending `.md`/`.markdown`/`.rst`, stylesheets (`.css`, `.scss`,
    `.sass`, `.less`, `*.module.css` and the like, any case: jsdom applies no
    layout, so no unit test can pin a declaration), test files, and paths that
    are not tracked regular files inside the repo are skipped. So is data no test
    can pin: lockfiles (by basename: `pnpm-lock.yaml`, `package-lock.json`,
    `yarn.lock`, `Cargo.lock`, `go.sum`, ... see LOCKFILES), files
    `.gitattributes` marks `linguist-generated`, and the dependency data of a
    `package.json`: every line inside a `dependencies`, `devDependencies`,
    `peerDependencies`, `optionalDependencies`, `bundledDependencies`,
    `peerDependenciesMeta`, `overrides`, `resolutions` or `engines` object at
    any depth, and the top-level `version` and `packageManager` lines. Its
    `scripts` and every other line stay mutable. Candidates are sampled by
    sha256 of `file:line` (stable across runs and machines), at most
    `--max-generic` of them.

When there is nothing to mutate (no probe, and no changed line is a candidate),
the gate still prints `MUTATION: PASS` with every count 0, preceded by a
`NOTE: nothing mutable changed ...` line naming each changed file and why it
is exempt. That PASS means "nothing to measure", not "the tests pin every line".

Stream scope: parallel implementers share one tree, so candidates are the lines
this stream changed, never the whole `<base>..HEAD` range. With `--commits`
that is every HEAD line `git blame <base>..HEAD` attributes to a listed commit;
with `--files` it is every line `git diff -U0 <base> HEAD` shows in the listed
paths (a directory covers the files beneath it).

Results: KILLED (test command failed), SURVIVED (it passed), INVALID (the mutant
does not parse: stdlib `compile()` for `.py`, or `--check-cmd` exiting non-zero),
UNCLASSIFIED (a non-`.py` mutant failed and no `--check-cmd` could say whether
it parses: never counted killed, not a gate failure), NOT RUN (the time box ran
out: never counted killed), NOT APPLIED (probe text absent), EQUIVALENT (a
survivor the user accepted as equivalent: not a gate failure).

Equivalent mutants: `--equivalents` is a JSON list of {"file", "op",
"line_text", "mutated", "reason", "decision"}: the generic mutant's file, op,
original line and mutated line (both compared without surrounding whitespace;
`mutated` is "" for delete-line), why no test can kill it, and the user's
decision. An entry must match exactly one generic mutant among all candidates,
sampled or not: one that matches several is `ambiguous` and one that matches
none is `unused`, and neither waives anything. A `line_text` that occurs on
several lines of its file is `ambiguous` unless the entry carries an optional
positive integer "line": then it matches only the mutant at that line, and is
`unused` once that line's text no longer equals `line_text` (a stale waiver
never moves to another line). Probes are never waivable. A
matched mutant still runs: a survivor becomes EQUIVALENT, a kill stays KILLED.
The report lists every entry with its status, reason and decision.

The last stdout line is
`MUTATION: PASS|FAIL killed=<n> survived=<n> invalid=<n> unclassified=<n>
not_run=<n> not_applied=<n> equivalent=<n>` on one line.
Exit 0 PASS, 1 FAIL (any survivor or unapplied probe), 2 usage error (including
neither or both of `--commits` / `--files`, or a probe file that is not a
tracked regular file), 3 cannot run (dirty tree at start, the test command
failing or not finishing on the unmutated tree, restore failed, interrupted, or
a dirty tree at the end). SIGTERM and SIGINT
kill the test command's process group and restore the file being mutated
before exiting. The group is also killed when the command exits on its own, so
nothing it backgrounded survives into the restore or the next mutant.

No dependencies beyond git, for the same reason as the rest of `scripts/`.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Union

from red_freeze import TEST_PATH, GitError, _git, git

EXIT_PASS, EXIT_FAIL, EXIT_USAGE, EXIT_CANNOT_RUN = 0, 1, 2, 3
DEFAULT_MAX_GENERIC = 20
DEFAULT_TIME_BOX = 600.0
COMMENT_PREFIXES = ("#", "//", "/*", "*", "--")
PROSE_SUFFIXES = (".md", ".markdown", ".rst")
STYLESHEET_SUFFIXES = (".css", ".scss", ".sass", ".less")
LOCKFILES = frozenset((
    "pnpm-lock.yaml", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock",
    "bun.lock", "bun.lockb", "Cargo.lock", "poetry.lock", "uv.lock",
    "Pipfile.lock", "Gemfile.lock", "go.sum", "composer.lock",
))
MANIFEST = "package.json"
# package.json objects that hold dependency data, not behaviour: a range there
# is pinned by the lockfile and the install, never by a test.
MANIFEST_DATA_SECTIONS = frozenset((
    "dependencies", "devDependencies", "peerDependencies",
    "optionalDependencies", "bundledDependencies", "bundleDependencies",
    "peerDependenciesMeta", "overrides", "resolutions", "engines",
))
MANIFEST_DATA_KEYS = frozenset(("version", "packageManager"))
REGULAR_FILE_MODES = ("100644", "100755")
KILL_GRACE = 5.0
# How often a running test command is checked for a recorded signal.
POLL_SECONDS = 0.1

KILLED, SURVIVED, INVALID = "KILLED", "SURVIVED", "INVALID"
UNCLASSIFIED, NOT_RUN, NOT_APPLIED = "UNCLASSIFIED", "NOT RUN", "NOT APPLIED"
EQUIVALENT = "EQUIVALENT"

Repl = Union[str, Callable[["re.Match[str]"], str]]


def _flip_bool(m: "re.Match[str]") -> str:
    word = m.group(0)
    flipped = {"true": "false", "false": "true", "True": "False", "False": "True"}
    return flipped[word]


# (name, pattern, replacement). Every flip is listed in both directions; a
# pattern must not match inside a longer operator (`<` in `<=` or `<<`).
OPS: list[tuple[str, "re.Pattern[str]", Repl]] = [
    ("eq->ne", re.compile(r"(?<![=!<>])==(?!=)"), "!="),
    ("ne->eq", re.compile(r"!=(?!=)"), "=="),
    ("lt->le", re.compile(r"(?<!<)<(?![<=])"), "<="),
    ("le->lt", re.compile(r"(?<!<)<=(?![=>])"), "<"),
    ("and->or", re.compile(r"&&"), "||"),
    ("or->and", re.compile(r"\|\|"), "&&"),
    ("true->false", re.compile(r"\b(?:true|True)\b"), _flip_bool),
    ("false->true", re.compile(r"\b(?:false|False)\b"), _flip_bool),
    ("drop-return", re.compile(r"\breturn\b[ \t]*"), ""),
    ("drop-await", re.compile(r"\bawait\b[ \t]*"), ""),
]
DELETE_LINE = "delete-line"


@dataclass(frozen=True)
class Mutant:
    file: str
    line: int
    label: str
    old: str = ""  # probes: exact text to replace
    new: str = ""  # probes: replacement
    replacement: Optional[str] = None  # generic: the whole new line, "" deletes
    is_probe: bool = False
    original: str = ""  # generic: the line before mutation, without its ending


class Terminated(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class UsageError(Exception):
    pass


def generic_mutations(line: str) -> list[tuple[str, str]]:
    """(op name, mutated line text) for one line, without its line ending."""
    out: list[tuple[str, str]] = [(DELETE_LINE, "")]
    for name, pattern, repl in OPS:
        for m in pattern.finditer(line):
            new = repl(m) if callable(repl) else repl
            out.append((name, line[:m.start()] + new + line[m.end():]))
    return [(n, t) for n, t in out if n == DELETE_LINE or t != line]


def is_candidate_line(text: str) -> bool:
    stripped = text.strip()
    return bool(stripped) and not stripped.startswith(COMMENT_PREFIXES)


def docstring_lines(text: str) -> set[int]:
    """Lines of `text` that hold a bare string statement (a docstring)."""
    found: set[int] = set()
    first = -1
    only_strings = True
    seen = False
    skip = (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type in skip:
                continue
            if tok.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
                if seen and only_strings:
                    found.update(range(first, tok.start[0] + 1))
                first, only_strings, seen = -1, True, False
                continue
            if not seen:
                first, seen = tok.start[0], True
            if tok.type != tokenize.STRING:
                only_strings = False
    except (tokenize.TokenError, SyntaxError):
        return found
    return found


def tracked_regular_file(repo: str, rel: str) -> bool:
    """`rel` is a tracked regular file that resolves inside the repo, not in .git."""
    try:
        listing = git(repo, "--literal-pathspecs", "ls-files", "-s", "-z", "--", rel)
    except GitError:
        return False
    entries = [e for e in listing.split("\0") if e]
    if len(entries) != 1:
        return False
    info, _, path = entries[0].partition("\t")
    if path != rel or info.split()[0] not in REGULAR_FILE_MODES:
        return False
    root = Path(repo).resolve()
    resolved = (root / rel).resolve()
    return root in resolved.parents and (root / ".git") not in (
        resolved, *resolved.parents)


def read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8", "surrogateescape")


def write_text(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8", "surrogateescape"))


def resolve_commit(repo: str, rev: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").strip()


def changed_files(repo: str, base: str) -> list[str]:
    out = git(repo, "-c", "core.quotepath=off", "diff", "--name-only", "-z",
              "--no-renames", "--diff-filter=d", base, "HEAD")
    return [p for p in out.split("\0") if p]


BLAME_HEADER = re.compile(r"^([0-9a-f]{40}) \d+ (\d+)(?: \d+)?$")


def blame_lines(repo: str, base: str, path: str, commits: set[str]) -> set[int]:
    """HEAD line numbers of `path` that one of `commits` last wrote."""
    out = git(repo, "blame", "--porcelain", f"{base}..HEAD", "--", path)
    lines: set[int] = set()
    for raw in out.splitlines():
        m = BLAME_HEADER.match(raw)
        if m and m.group(1) in commits:
            lines.add(int(m.group(2)))
    return lines


HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def diff_lines(repo: str, base: str, paths: list[str]) -> dict[str, set[int]]:
    """HEAD line numbers added or changed since `base` in `paths`."""
    out = git(repo, "-c", "core.quotepath=off", "diff", "-U0", "--no-color",
              "--no-ext-diff", "--no-renames", base, "HEAD", "--", *paths)
    found: dict[str, set[int]] = {}
    current: Optional[str] = None
    for raw in out.splitlines():
        if raw.startswith("+++ "):
            current = raw[6:] if raw.startswith("+++ b/") else None
            continue
        m = HUNK.match(raw)
        if m and current is not None:
            start = int(m.group(1))
            count = 1 if m.group(2) is None else int(m.group(2))
            found.setdefault(current, set()).update(range(start, start + count))
    return found


def stream_lines(repo: str, base: str, commits: list[str],
                 files: list[str]) -> dict[str, set[int]]:
    if files:
        return diff_lines(repo, base, files)
    wanted = {resolve_commit(repo, c) for c in commits}
    found: dict[str, set[int]] = {}
    for path in changed_files(repo, base):
        lines = blame_lines(repo, base, path, wanted)
        if lines:
            found[path] = lines
    return found


def manifest_data_lines(text: str) -> set[int]:
    """Exempt lines wholly inside dependency properties, never shared script lines.

    Use the JSON decoder to locate values in source order. Brace counts lose
    a close/open transition on one line; key names alone mistake a script named
    'dependencies' for a dependency table. Invalid JSON stays mutable.
    """
    decoder = json.JSONDecoder()
    try:
        if not isinstance(json.loads(text), dict):
            return set()
    except ValueError:
        return set()
    spans: list[tuple[int, int]] = []

    def whitespace(offset: int) -> int:
        while offset < len(text) and text[offset].isspace():
            offset += 1
        return offset

    def properties(offset: int, parent: tuple[str, ...]) -> None:
        offset = whitespace(offset + 1)
        while text[offset] != "}":
            start = offset
            key, offset = decoder.raw_decode(text, offset)
            offset = whitespace(whitespace(offset) + 1)  # colon
            value_start = offset
            value, end = decoder.raw_decode(text, offset)
            data = (not parent and key in MANIFEST_DATA_KEYS) or (
                key in MANIFEST_DATA_SECTIONS and isinstance(value, (dict, list))
                and "scripts" not in parent)
            if data:
                spans.append((start, end))
            elif isinstance(value, dict) and key != "scripts":
                properties(value_start, parent + (key,))
            offset = whitespace(end)
            if text[offset] == ",":
                offset = whitespace(offset + 1)

    properties(whitespace(0), ())
    found: set[int] = set()
    offset = 0
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        content = line.strip().rstrip(",").rstrip()
        start = offset + len(line) - len(line.lstrip())
        end = start + len(content)
        if content and any(left <= start and end <= right for left, right in spans):
            found.add(number)
        offset += len(line)
    return found


def generated(repo: str, path: str) -> bool:
    """`.gitattributes` marks `path` linguist-generated."""
    try:
        out = git(repo, "check-attr", "-z", "linguist-generated", "--", path)
    except GitError:
        return False
    fields = out.split("\0")
    return len(fields) >= 3 and fields[2] in ("set", "true")


def exempt_file(repo: str, path: str) -> Optional[str]:
    """Why no line of `path` is a generic candidate, or None."""
    if TEST_PATH.search(path):
        return "test"
    if path.endswith(PROSE_SUFFIXES):
        return "prose"
    if path.lower().endswith(STYLESHEET_SUFFIXES):
        return "stylesheet"
    if Path(path).name in LOCKFILES:
        return "lockfile"
    if generated(repo, path):
        return "generated"
    return None


def sample_key(file: str, line: int) -> str:
    return hashlib.sha256(f"{file}:{line}".encode()).hexdigest()


def generic_mutants(repo: str, scope: dict[str, set[int]],
                    cap: int) -> list[Mutant]:
    keyed: list[tuple[str, str, int, int, Mutant]] = []
    for path, numbers in scope.items():
        if exempt_file(repo, path):
            continue
        target = Path(repo) / path
        if not tracked_regular_file(repo, path) or not target.is_file():
            continue
        content = read_text(target)
        lines = content.splitlines(keepends=True)
        skipped = docstring_lines(content) if path.endswith(".py") else set()
        if Path(path).name == MANIFEST:
            skipped = manifest_data_lines(content)
        for number in sorted(numbers):
            if not 1 <= number <= len(lines):
                continue
            raw = lines[number - 1]
            body = raw.rstrip("\r\n")
            ending = raw[len(body):]
            if number in skipped or not is_candidate_line(body):
                continue
            for idx, (op, text) in enumerate(generic_mutations(body)):
                replacement = "" if op == DELETE_LINE else text + ending
                mutant = Mutant(path, number, op, replacement=replacement,
                                original=body)
                keyed.append((sample_key(path, number), path, number, idx, mutant))
    keyed.sort(key=lambda row: row[:4])
    return [row[4] for row in keyed[:max(cap, 0)]]


def load_probes(path: str, repo: str) -> list[Mutant]:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise UsageError(f"--probes {path}: {exc}") from exc
    if not isinstance(data, list):
        raise UsageError(f"--probes {path}: expected a JSON list")
    probes: list[Mutant] = []
    for i, item in enumerate(data):
        ok = isinstance(item, dict) and all(
            isinstance(item.get(k), str) for k in ("probe", "file", "old", "new"))
        if not ok or not item["old"]:
            raise UsageError(f"--probes {path}: entry {i} needs string "
                             "probe/file/new and a non-empty old")
        rel = Path(item["file"])
        if rel.is_absolute() or ".." in rel.parts:
            raise UsageError(f"--probes {path}: entry {i} file must be "
                             "repo-relative")
        if not tracked_regular_file(repo, item["file"]):
            raise UsageError(f"--probes {path}: entry {i} file must be a tracked "
                             "regular file inside the repo")
        probes.append(Mutant(item["file"], 0, item["probe"], old=item["old"],
                             new=item["new"], is_probe=True))
    return probes


EQUIVALENT_KEYS = ("file", "op", "line_text", "mutated", "reason", "decision")


def load_equivalents(path: str) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise UsageError(f"--equivalents {path}: {exc}") from exc
    if not isinstance(data, list):
        raise UsageError(f"--equivalents {path}: expected a JSON list")
    for i, item in enumerate(data):
        if not (isinstance(item, dict)
                and all(isinstance(item.get(k), str) for k in EQUIVALENT_KEYS)
                and all(item[k].strip() for k in EQUIVALENT_KEYS if k != "mutated")):
            raise UsageError(f"--equivalents {path}: entry {i} needs string "
                             + "/".join(EQUIVALENT_KEYS)
                             + " (only mutated may be empty)")
        line = item.get("line")
        if "line" in item and (isinstance(line, bool)
                               or not isinstance(line, int) or line < 1):
            raise UsageError(f"--equivalents {path}: entry {i} line must be "
                             "a positive integer")
    return data


def match_equivalents(repo: str, entries: list[dict], candidates: list[Mutant]
                      ) -> tuple[dict[Mutant, dict], list[tuple[dict, str]]]:
    """Waived mutant → its entry, and every entry with its match status.

    The accepted line must be unique in its file, not only in this round's
    scope: otherwise a waiver carried to a later round could land on a twin
    line the user never judged. An entry's "line" pins it to one line instead.
    """
    waived: dict[Mutant, dict] = {}
    status: list[tuple[dict, str]] = []
    for e in entries:
        path = Path(repo) / e["file"]
        text = read_text(path) if path.is_file() else ""
        lines = text.splitlines()
        want = e["line_text"].strip()
        at = e.get("line")
        if at is not None and not (at <= len(lines) and lines[at - 1].strip() == want):
            status.append((e, f"unused (line {at} no longer reads this text)"))
            continue
        twins = sum(ln.strip() == want for ln in lines)
        if at is None and twins > 1:
            status.append((e, f"ambiguous ({twins} lines with this text)"))
            continue
        hits = [m for m in candidates
                if m.file == e["file"] and m.label == e["op"]
                and (at is None or m.line == at)
                and m.original.strip() == want
                and (m.replacement or "").strip() == e["mutated"].strip()]
        if len(hits) == 1:
            waived[hits[0]] = e
            status.append((e, f"matches {hits[0].file}:{hits[0].line}"))
        else:
            status.append((e, f"ambiguous ({len(hits)} mutants)" if hits
                           else "unused (no mutant matches)"))
    return waived, status


def mutated_text(text: str, m: Mutant) -> Optional[str]:
    """The file text with `m` applied, or None when it does not apply."""
    if m.is_probe:
        return text.replace(m.old, m.new, 1) if m.old in text else None
    lines = text.splitlines(keepends=True)
    if m.replacement is None or not 1 <= m.line <= len(lines):
        return None
    lines[m.line - 1] = m.replacement
    return "".join(lines)


def status_porcelain(repo: str) -> str:
    return git(repo, "status", "--porcelain").strip()


def restore(repo: str, path: str) -> None:
    # Its own session: a Ctrl-C sent to our process group must not kill the
    # checkout that puts the mutated file back. The handler only records it.
    try:
        _git(repo, ("checkout", "--", path), new_session=True)
    except GitError as exc:
        raise RestoreError(f"could not restore {path}: {exc}") from exc


class RestoreError(Exception):
    pass


def run_shell(cmd: str, repo: str, timeout: float) -> Optional[int]:
    """Exit code of `cmd`, or None when it outlived `timeout` and was killed.

    The command's whole process group is killed however it ends, so a child it
    backgrounded cannot outlive it into the restore or the next mutant.
    """
    exit_if_signalled()
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.Popen(cmd, shell=True, cwd=repo, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        return wait_polling(proc, time.monotonic() + max(timeout, 0.0))
    finally:
        kill_group(proc)


def wait_polling(proc: "subprocess.Popen[bytes]", deadline: float) -> Optional[int]:
    """Wait for `proc`, raising Terminated within POLL_SECONDS of a signal."""
    while True:
        exit_if_signalled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            return proc.wait(timeout=min(POLL_SECONDS, remaining))
        except subprocess.TimeoutExpired:
            continue


def kill_group(proc: "subprocess.Popen[bytes]") -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=KILL_GRACE)
    except subprocess.TimeoutExpired:
        pass


@dataclass
class Row:
    mutant: Mutant
    result: str


def line_of(text: str, needle: str) -> int:
    return text[:text.index(needle)].count("\n") + 1


def evaluate(repo: str, m: Mutant, args: argparse.Namespace,
             deadline: float) -> tuple[Mutant, str]:
    """Apply `m`, classify it, and always restore the file."""
    target = Path(repo) / m.file
    if not target.is_file():
        return m, NOT_APPLIED
    original = read_text(target)
    text = mutated_text(original, m)
    if text is None:
        return m, NOT_APPLIED
    if m.is_probe:
        m = Mutant(m.file, line_of(original, m.old), m.label, m.old, m.new,
                   is_probe=True)
    try:
        write_text(target, text)
        return m, classify(repo, m, text, args, deadline)
    finally:
        restore(repo, m.file)


def classify(repo: str, m: Mutant, text: str, args: argparse.Namespace,
             deadline: float) -> str:
    is_python = m.file.endswith(".py")
    if is_python:
        try:
            compile(text, m.file, "exec")
        except (SyntaxError, ValueError):
            return INVALID
    if args.check_cmd:
        cmd = args.check_cmd.replace("{file}", shlex.quote(m.file))
        code = run_shell(cmd, repo, deadline - time.monotonic())
        if code is None:
            return NOT_RUN
        if code != 0:
            return INVALID
    code = run_shell(args.cmd, repo, deadline - time.monotonic())
    if code is None:
        return NOT_RUN
    if code == 0:
        return SURVIVED
    if is_python or args.check_cmd:
        return KILLED
    return UNCLASSIFIED


def one_line(text: str) -> str:
    return text.replace("\r", " ").replace("\n", " ")


def describe(row: Row) -> str:
    m = row.mutant
    file = one_line(m.file)
    where = f"{file}:{m.line}" if m.line else file
    kind = "probe" if m.is_probe else "op"
    return f"{row.result}  {where}  {kind}={one_line(m.label)}"


def cell(text: str) -> str:
    return one_line(text).replace("|", "\\|")


def write_report(path: str, rows: list[Row], summary: str,
                 note: str = "", waivers: Optional[list[str]] = None) -> None:
    lines = ["| file | line | op / probe | result |", "|---|---|---|---|"]
    for r in rows:
        m = r.mutant
        label = m.label.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {m.file} | {m.line or '-'} | {label} | {r.result} |")
    if waivers:
        lines += ["", "## Equivalent mutants", "", *waivers]
    tail = f"{note}\n\n{summary}" if note else summary
    Path(path).write_text("\n".join(lines) + f"\n\n{tail}\n")


def nothing_mutable_note(repo: str, scope: dict[str, set[int]]) -> str:
    """The NOTE line for a run that has no mutant to try."""
    if not scope:
        return ("NOTE: nothing mutable changed: this stream changed no line, "
                "so this PASS measured nothing")
    files = []
    for path in sorted(scope):
        reason = exempt_file(repo, path)
        if not reason and not tracked_regular_file(repo, path):
            reason = "not a tracked regular file"
        files.append(f"{one_line(path)} ({reason or 'no mutable line'})")
    return ("NOTE: nothing mutable changed: every changed line is exempt, so "
            "this PASS measured nothing: " + ", ".join(files))


def summarize(rows: list[Row]) -> tuple[str, int]:
    count = {r: sum(1 for row in rows if row.result == r)
             for r in (KILLED, SURVIVED, INVALID, UNCLASSIFIED, NOT_RUN, NOT_APPLIED,
                       EQUIVALENT)}
    failed = count[SURVIVED] > 0 or count[NOT_APPLIED] > 0
    line = (f"MUTATION: {'FAIL' if failed else 'PASS'} killed={count[KILLED]} "
            f"survived={count[SURVIVED]} invalid={count[INVALID]} "
            f"unclassified={count[UNCLASSIFIED]} not_run={count[NOT_RUN]} "
            f"not_applied={count[NOT_APPLIED]} equivalent={count[EQUIVALENT]}")
    return line, EXIT_FAIL if failed else EXIT_PASS


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="In-place mutation gate.")
    p.add_argument("--repo", required=True)
    p.add_argument("--base", required=True)
    p.add_argument("--cmd", required=True)
    p.add_argument("--commits", nargs="+", default=[])
    p.add_argument("--files", nargs="+", default=[])
    p.add_argument("--probes")
    p.add_argument("--check-cmd")
    p.add_argument("--max-generic", type=int, default=DEFAULT_MAX_GENERIC)
    p.add_argument("--time-box", type=float, default=DEFAULT_TIME_BOX)
    p.add_argument("--out")
    p.add_argument("--equivalents")
    args = p.parse_args(argv)
    if bool(args.commits) == bool(args.files):
        p.error("give exactly one of --commits or --files")
    return args


# Signals are only recorded by the handler and acted on at fixed points (before
# a command starts, while it is polled, between mutants), so no signal can land
# between Popen and its handle or between a mutation and its restore.
_signalled: list[int] = []


def on_signal(signum: int, _frame: object) -> None:
    _signalled.append(signum)


def exit_if_signalled() -> None:
    if _signalled:
        raise Terminated(_signalled[0])


def run(args: argparse.Namespace) -> int:
    repo = args.repo
    try:
        base = resolve_commit(repo, args.base)
        if status_porcelain(repo):
            print("cannot run: the working tree is not clean", file=sys.stderr)
            return EXIT_CANNOT_RUN
        probes = load_probes(args.probes, repo) if args.probes else []
        entries = load_equivalents(args.equivalents) if args.equivalents else []
        scope = stream_lines(repo, base, args.commits, args.files)
    except GitError as exc:
        print(f"usage error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except UsageError as exc:
        print(f"usage error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    candidates = generic_mutants(repo, scope, sys.maxsize)
    queue = probes + candidates[:max(args.max_generic, 0)]
    nothing = not queue and not candidates
    # Matched against every candidate, so a sampled-out twin still makes it ambiguous.
    waived, status = match_equivalents(repo, entries, candidates)
    note = nothing_mutable_note(repo, scope) if nothing else ""
    _signalled.clear()
    old_handlers = {s: signal.signal(s, on_signal)
                    for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        return run_queue(repo, queue, args, note, waived, status)
    finally:
        for s, handler in old_handlers.items():
            signal.signal(s, handler)


def report_leftover(repo: str) -> str:
    leftover = status_porcelain(repo)
    if leftover:
        print(f"cannot run: the tree is not clean after the run:\n{leftover}",
              file=sys.stderr)
    return leftover


def unmutated_failure(repo: str, args: argparse.Namespace,
                      deadline: float) -> Optional[str]:
    """Why `--cmd` cannot be trusted on the unmodified tree, or None when it passes."""
    remaining = deadline - time.monotonic()
    code = run_shell(args.cmd, repo, remaining) if remaining > 0 else None
    if code is None:
        return "the test command did not finish on the unmutated tree in the time box"
    if code != 0:
        return f"the test command exits {code} on the unmutated tree"
    return None


def run_queue(repo: str, queue: list[Mutant], args: argparse.Namespace,
              note: str = "", waived: Optional[dict[Mutant, dict]] = None,
              status: Optional[list[tuple[dict, str]]] = None) -> int:
    waived = waived or {}
    deadline = time.monotonic() + args.time_box
    rows: list[Row] = []
    try:
        try:
            refusal = unmutated_failure(repo, args, deadline)
            if refusal:
                print(f"cannot run: {refusal}", file=sys.stderr)
                report_leftover(repo)
                return EXIT_CANNOT_RUN
            if report_leftover(repo):
                return EXIT_CANNOT_RUN
            for m in queue:
                exit_if_signalled()
                if time.monotonic() >= deadline:
                    rows.append(Row(m, NOT_RUN))
                    print(describe(rows[-1]), flush=True)
                    continue
                done, result = evaluate(repo, m, args, deadline)
                if result == SURVIVED and m in waived:
                    result = EQUIVALENT
                rows.append(Row(done, result))
                print(describe(rows[-1]), flush=True)
            exit_if_signalled()
        except Terminated as exc:
            print(f"cannot run: interrupted by signal {exc.signum}", file=sys.stderr)
            report_leftover(repo)
            return EXIT_CANNOT_RUN
        except RestoreError as exc:
            print(f"cannot run: {exc}", file=sys.stderr)
            return EXIT_CANNOT_RUN
        if report_leftover(repo):
            return EXIT_CANNOT_RUN
        summary, code = summarize(rows)
        results = {row.mutant: row.result for row in rows}
        waivers = []
        for e, how in status or []:
            hit = next((m for m, w in waived.items() if w is e), None)
            if hit is not None:
                how += f", {results.get(hit, 'not sampled')}"
            waivers.append(f"- {cell(e['file'])} op={cell(e['op'])} "
                           f"`{cell(e['line_text'].strip())}`: {how}. "
                           f"Reason: {cell(e['reason'])}. "
                           f"Decision: {cell(e['decision'])}.")
        if args.out:
            write_report(args.out, rows, summary, note, waivers)
        for line in waivers:
            print(f"equivalent: {line[2:]}")
        if note:
            print(note)
        print(summary)
        return code
    except Terminated as exc:
        print(f"cannot run: interrupted by signal {exc.signum}", file=sys.stderr)
        return EXIT_CANNOT_RUN


def main(argv: Optional[list[str]] = None) -> int:
    return run(parse_args(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
