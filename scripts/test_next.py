#!/usr/bin/env python3
"""Regression suite for next.py:  python3 scripts/test_next.py

next.py is the coordinator's router: one call per phase, which waits for what the
last call dispatched, reads the verdicts, checks the implementer's commits in git
and prints the exact next spawns. Each case here builds a real $RUN beside a real
git repository and drives the CLI, because the claim under test is the printed
instruction, not a helper's return value:

  * the commits an implementer lists are looked up in git before any verifier is
    paid for, and a missing or unrelated one halts instead;
  * a failed mutation gate leads to a rework brief, never to reviewers;
  * the RED run (`red_freeze.py --run`, which moves HEAD) is in the verifier's
    prompt only — nobody else may run it while writers share the tree;
  * the Codex gate (or its Opus fallback) loops until a gate triage at the
    current HEAD has no blocking row, and shares the one `reworkCap` count with
    ordinary rework;
  * a NEEDS_DECISION is logged and routed on, a docs-only rework goes to a
    writer, a `coordinator-fix:` commit is re-verified before the gate.

No pytest dependency, like every other suite here.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

import next as next_step
import run_metrics
import run_state

SCRIPTS = Path(__file__).resolve().parent
NEXT = SCRIPTS / "next.py"
PLUGIN = SCRIPTS.parent

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str) -> None:
    results.append((name, ok, detail))


GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, env=dict(os.environ, **GIT_ENV), check=True)
    return proc.stdout.strip()


def options_json(autopilot: bool = False, **options: str) -> str:
    """A `config.json` as run_config.py writes it, with the pre-dispatch options off."""
    opts = {"codexPlanReview": "off", "opusPlanReview": "off",
            "humanReadablePlan": "off", "securityReview": "off",
            "perfReview": "off", "codexCodeReview": "on",
            "opusCodeReview": "fallback", "adr": "off"}
    opts.update(options)
    return json.dumps({"options": opts, "sources": {k: "default" for k in opts},
                       "autopilot": autopilot, "optionsCard": "shown"})


class Result:
    def __init__(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.code = proc.returncode
        self.out = proc.stdout
        self.err = proc.stderr

    def spawns(self) -> list[tuple[str, str]]:
        """(subagent type, prompt) per `spawn:` block, in printed order."""
        lines, found, i = self.out.splitlines(), [], 0
        while i < len(lines):
            if lines[i].startswith("spawn: "):
                kind = lines[i][len("spawn: "):].split()[0]
                body: list[str] = []
                j = i + 2 if lines[i + 1:i + 2] == ["<<<"] else i + 1
                while j < len(lines) and lines[j] != ">>>":
                    body.append(lines[j])
                    j += 1
                found.append((kind, "\n".join(body)))
                i = j
            i += 1
        return found

    def kinds(self) -> list[str]:
        return [k for k, _ in self.spawns()]

    def prompts(self, kind: str) -> list[str]:
        return [p for k, p in self.spawns() if k == kind]

    def commands(self) -> list[str]:
        return [ln.split(": ", 1)[1] for ln in self.out.splitlines()
                if ln.startswith(("run: ", "run-background: "))]

    def detail(self) -> str:
        return f"exit={self.code} out={self.out.strip()!r} err={self.err.strip()!r}"


class World:
    """A ready-to-dispatch run (plan validated, relay answered) beside a git repo."""

    def __init__(self, tmp: Path, streams: int = 1, deps: dict[int, int] | None = None,
                 cap: int | None = None, check_cmd: bool = False,
                 **options: str) -> None:
        self.tmp, self.streams = tmp, streams
        self.repo, self.home = tmp / "repo", tmp / "home"
        self.run = self.home / "runs" / "proj" / "2026-10-14-1000-feature"
        self.env = dict(os.environ, TEAMLEAD_HOME=str(self.home), **GIT_ENV)
        self.counter = 0
        self.repo.mkdir(parents=True)
        git(self.repo, "init", "-q")
        (self.repo / "app.py").write_text("x = 0\n")
        git(self.repo, "add", "app.py")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        (self.run / "briefs").mkdir(parents=True)
        if cap is not None:
            self.home.mkdir(exist_ok=True)
            (self.home / "config.json").write_text(json.dumps({"reworkCap": cap}))
        self.put("repo.txt", f"{self.repo}\n")
        self.put("task.md", "Build it.\n\nflags: none\n")
        self.put("config.json", options_json(**options))
        heads = "".join(f"## WS-{n} — stream {n}\n\n" for n in range(1, streams + 1))
        self.put("plan.md", f"# Plan\n\n{heads}")
        routes = "".join(
            f"WS-{n} | stream {n} | S | deps: "
            f"{'WS-' + str(deps[n]) if deps and n in deps else 'none'} | "
            f"input: no | hot: no | public: yes | wave {n}\n"
            for n in range(1, streams + 1))
        self.put("questions.md", "No open questions.\n\n## Routing\n"
                 f"PLAN_WRITTEN ws={streams} complex=no questions=0 decisions=0 "
                 f"adr_conflict=no\n{routes}")
        self.put("plan-validation.md",
                 "# Plan validation\n\nVerdict: PLAN_VALID\n\nSmaller: none\n")
        for n in range(1, streams + 1):
            self.put(f"briefs/impl-ws{n}-r1.md", self.brief_text(n, check_cmd))

    # --- files ---------------------------------------------------------------

    def put(self, name: str, text: str) -> Path:
        path = self.run / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def read(self, name: str) -> str:
        path = self.run / name
        return path.read_text() if path.exists() else ""

    @staticmethod
    def brief_text(ws: int, check_cmd: bool = False) -> str:
        return (f"# Implementer brief — WS-{ws} — round 1\n\n## Verification "
                "commands\n\n- `python3 -m unittest discover`\n"
                "- `ruff check .`\n"
                + ("check: python3 -m py_compile {file}\n" if check_cmd else ""))

    def infix(self, ws: int) -> str:
        return f"ws{ws}-" if self.streams > 1 else ""

    def tag(self, ws: int, rnd: int) -> str:
        return f"{self.infix(ws)}r{rnd}"

    # --- git -----------------------------------------------------------------

    def commit(self, subject: str, name: str = "app.py") -> str:
        self.counter += 1
        with (self.repo / name).open("a") as f:
            f.write(f"x = {self.counter}\n")
        git(self.repo, "add", name)
        git(self.repo, "commit", "-q", "-m", subject)
        return git(self.repo, "rev-parse", "HEAD")

    def head(self) -> str:
        return git(self.repo, "rev-parse", "HEAD")

    def pin_base(self) -> None:
        self.put("base-sha.txt", f"{self.base}\n")

    # --- the phases a fixture run has already finished -----------------------

    def report(self, ws: int, rnd: int, commits: list[str],
               reds: list[str] | None = None, status: str = "done") -> Path:
        lines = "".join(f"{c} subject\n" for c in commits)
        red = " ".join(reds if reds is not None else commits[:1])
        return self.put(
            f"implementer-ws{ws}-r{rnd}.md",
            f"# Implementer report — WS-{ws} — round {rnd}\n\n## Commits\n{lines}\n"
            f"## TDD\ntdd: APPLIED\nred: {red}\n\n```\nstatus: {status}\n"
            f"confidence: high — x\ncommits: {' '.join(commits)}\n```\n")

    def verifier(self, ws: int, rnd: int, outcome: str = "PASS",
                 touched: str = "") -> None:
        self.put(f"verifier-{self.tag(ws, rnd)}.md",
                 f"# Verifier — round {rnd}\n\nOUTCOME: {outcome}\n\n"
                 + (f"touched by these commits: {touched}\n" if touched else ""))

    def mutation(self, ws: int, rnd: int, ok: bool = True) -> None:
        self.put(f"mutation-{self.tag(ws, rnd)}.md",
                 "| probe | result |\n|---|---|\n"
                 + ("" if ok else "| app.py:2 | SURVIVED |\n")
                 + f"MUTATION: {'PASS' if ok else 'FAIL'} killed=3 "
                 f"survived={0 if ok else 1} invalid=0 unclassified=0 "
                 "not_run=0 not_applied=0\n")

    def reviews(self, ws: int, rnd: int, axes: tuple[str, ...] = ("code",)) -> None:
        for axis in axes:
            self.put(f"review-{self.tag(ws, rnd)}-{axis}.md",
                     "# Review\n\n| # | finding |\n\nVERDICT: APPROVED\n")

    def triage(self, ws: int, rnd: int, verdict: str, extra: str = "") -> None:
        self.put(f"triage-{self.tag(ws, rnd)}.md",
                 f"# Triage — round {rnd}\n\n{extra}\nVERDICT: {verdict}\n")

    def rework_brief(self, ws: int, rnd: int) -> None:
        self.put(f"briefs/impl-ws{ws}-r{rnd}.md", f"# rework — round {rnd}\n")

    def finished_round(self, ws: int, rnd: int, verdict: str,
                       commits: list[str] | None = None) -> list[str]:
        """Every file of a round up to its triage; a rework verdict writes the brief."""
        made = commits or [self.commit(f"round {rnd}")]
        self.report(ws, rnd, made)
        self.verifier(ws, rnd)
        self.mutation(ws, rnd)
        self.reviews(ws, rnd)
        self.triage(ws, rnd, verdict)
        if verdict == "NEEDS_REWORK":
            self.rework_brief(ws, rnd + 1)
        return made

    def gate_round(self, ws: int, rnd: int) -> list[str]:
        """A round a gate triage asked for: report, verifier and mutation only."""
        made = [self.commit(f"round {rnd}")]
        self.report(ws, rnd, made)
        self.verifier(ws, rnd)
        self.mutation(ws, rnd)
        return made

    # --- the gate ------------------------------------------------------------

    @property
    def pkg(self) -> Path:
        return self.run / "codex-gate-package"

    def attempt(self, line: str) -> None:
        self.pkg.mkdir(exist_ok=True)
        with (self.pkg / "codex-gate-attempts.log").open("a") as f:
            f.write(f"2026-10-14T10:00:00 {line}\n")

    def codex_review(self, n: int) -> None:
        self.pkg.mkdir(exist_ok=True)
        (self.pkg / f"codex-gate-r{n}.md").write_text(
            "| # | finding |\nVerification: COMPLETE\n")
        self.attempt(f"done: {self.pkg}/codex-gate-r{n}.md")

    def gate_triage(self, k: int, verdict: str, extra: str = "") -> None:
        self.put(f"triage-gate-r{k}.md",
                 f"# Triage — gate {k}\n\n{extra}\nVERDICT: {verdict}\n")

    # --- running -------------------------------------------------------------

    def step(self, *args: str, timeout: int = 5) -> Result:
        proc = subprocess.run(
            [sys.executable, str(NEXT), str(self.run), "--poll", "0", "--timeout",
             str(timeout), *args], capture_output=True, text=True, env=self.env,
            check=False)
        return Result(proc)

    def approved(self, ws: int = 1) -> None:
        """Stream `ws` finished round 1 and was approved by its triage."""
        self.pin_base()
        self.finished_round(ws, 1, "APPROVED")


IN_PKG = ("import os, sys\n"
          "sys.exit(0 if os.path.basename(os.getcwd()) == 'pkg' else 1)\n")
IN_SPACE = ("import os, sys\n"
            "sys.exit(0 if os.path.basename(os.getcwd()) == 'sp ace' else 1)\n")
AT_ROOT = "import os, sys\nsys.exit(0 if os.path.exists('app.py') else 1)\n"
VERIFICATION = "# Implementer brief — WS-1 — round 1\n\n## Verification commands\n\n"


def add_files(w: World, files: dict[str, str]) -> None:
    """Fixture files committed into the base the run pins."""
    for name, text in files.items():
        path = w.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(w.repo, "add", name)
    git(w.repo, "commit", "-q", "-m", "fixture files")
    w.base = w.head()


def flag_value(line: str, flag: str) -> str:
    words = shlex.split(line) if line else []
    return words[words.index(flag) + 1] if flag in words else ""


def sh_code(cmd: str, cwd: Path) -> int:
    proc = subprocess.run(["sh", "-c", cmd], cwd=cwd, capture_output=True,
                          check=False)
    return proc.returncode


def red_and_cmd(r: Result) -> tuple[str, str]:
    """The `--run` value of the RED line and the `--cmd` value of the mutation line."""
    p = (r.prompts("teamlead:verifier") or [""])[0]
    red = next((ln for ln in p.splitlines() if "red_freeze.py" in ln), "")
    mut = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    return flag_value(red, "--run"), flag_value(mut, "--cmd")


def reported(w: World) -> Result:
    """The stream reported a RED and a green commit: the verifier spawn."""
    w.pin_base()
    red, green = w.commit("tests: red"), w.commit("green")
    w.report(1, 1, [red, green], reds=[red])
    return w.step()


def halted_on(r: Result, brief_line: int, cwd_text: str) -> bool:
    return (r.code == 1 and "halt:" in r.out and not r.kinds()
            and "impl-ws1-r1.md" in r.out and f"line {brief_line}" in r.out
            and cwd_text in r.out and "planner Fix" in r.out
            and "call next.py again" in r.out and "no user question" in r.out)


def cwd_line(w: World) -> int:
    lines = w.read("briefs/impl-ws1-r1.md").splitlines()
    return next(i for i, ln in enumerate(lines, 1) if ln.startswith("cwd:"))


def all_approved(w: World) -> None:
    """Every stream approved at round 1: the run is at the Codex gate."""
    w.pin_base()
    for ws in range(1, w.streams + 1):
        w.finished_round(ws, 1, "APPROVED")


# ------------------------------------------------------------------------ kickoff

def case_exit_codes(tmp: Path) -> None:
    empty = tmp / "empty"
    empty.mkdir()
    proc = subprocess.run([sys.executable, str(NEXT), str(empty)],
                          capture_output=True, text=True, check=False)
    check("not a run directory → exit 2", proc.returncode == 2,
          f"exit={proc.returncode} out={proc.stdout!r}")

    w = World(tmp / "a")
    (w.run / "questions.md").unlink()
    r = w.step()
    check("a plan the planner never finished → step 4, the coordinator acts alone",
          r.code == 0 and "step: 4" in r.out, r.detail())

    w = World(tmp / "b")
    w.put("questions.md", "1. Round half-up? Recommend yes.\n\n## Routing\n"
          "PLAN_WRITTEN ws=1 complex=no questions=1 decisions=0 adr_conflict=no\n")
    r = w.step()
    check("an unanswered relay → exit 1, the user is needed",
          r.code == 1 and "step: 6" in r.out, r.detail())

    w = World(tmp / "c")
    r = w.step()
    check("a dispatchable run → exit 0", r.code == 0 and r.kinds(), r.detail())

    w = World(tmp / "d")
    w.pin_base()
    w.report(1, 1, [w.commit("work")], status="blocked")
    r = w.step()
    check("a blocked implementer → exit 1 with a halt line",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())

    w = World(tmp / "e")
    r = w.step()
    r = w.step(timeout=1)
    check("a phase file that never lands → exit 3 with the RETRY line",
          r.code == 3 and "RETRY:" in r.out, r.detail())


def case_kickoff_prints_baseline_verifier(tmp: Path) -> None:
    w = World(tmp, streams=2)
    r = w.step()
    verifiers = r.prompts("teamlead:verifier")
    ok = (r.code == 0 and len(verifiers) == 2 and r.kinds() == ["teamlead:verifier"] * 2
          and all(w.base in p for p in verifiers)
          and "baseline-ws1.md" in verifiers[0] and "baseline-ws2.md" in verifiers[1])
    check("kickoff: one baseline verifier per stream, at the base SHA, in one batch",
          ok, r.detail())
    check("kickoff pins the base SHA beside the run",
          w.read("base-sha.txt").strip() == w.base, w.read("base-sha.txt"))
    check("kickoff names no implementer yet",
          "teamlead:implementer" not in r.out, r.detail())

    r = w.step(timeout=1)
    check("the baseline files are awaited, not skipped", r.code == 3, r.detail())

    r = w.step("--redo")
    check("--redo re-prints the same dispatch instead of waiting",
          r.code == 0 and r.kinds() == ["teamlead:verifier"] * 2, r.detail())

    for ws in (1, 2):
        w.put(f"baseline-ws{ws}.md", "# Verifier — baseline\n\nOUTCOME: PASS\n")
    r = w.step()
    prompts = r.prompts("teamlead:implementer")
    ok = (r.code == 0 and len(prompts) == 2
          and "briefs/impl-ws1-r1.md" in prompts[0]
          and "briefs/impl-ws2-r1.md" in prompts[1]
          and all("--run" not in p and "red_freeze" not in p for p in prompts))
    check("baselines in → both implementers in one batch, no --run in their prompts",
          ok, r.detail())

    w2 = World(tmp / "second", streams=1)
    w2.step()
    w2.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: CANNOT_RUN\n")
    r = w2.step()
    check("a baseline that CANNOT_RUN is an environment problem → halt",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())

    w3 = World(tmp / "third", streams=1)
    w3.step()
    w3.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: FAIL\n")
    r = w3.step()
    check("a baseline that already FAILs is pre-existing, not a stop",
          r.code == 0 and r.kinds() == ["teamlead:implementer"], r.detail())


def case_dependent_stream_waits(tmp: Path) -> None:
    w = World(tmp, streams=2, deps={2: 1})
    w.pin_base()
    for ws in (1, 2):
        w.put(f"baseline-ws{ws}.md", "# b\n\nOUTCOME: PASS\n")
    r = w.step()
    ok = (r.kinds() == ["teamlead:implementer"]
          and "briefs/impl-ws1-r1.md" in r.spawns()[0][1])
    check("WS-2 depends on WS-1: only WS-1's implementer is dispatched", ok,
          r.detail())
    w.finished_round(1, 1, "APPROVED")
    r = w.step()
    ok = r.kinds() == ["teamlead:implementer"] and \
        "briefs/impl-ws2-r1.md" in r.spawns()[0][1]
    check("WS-1 approved → WS-2's implementer", ok, r.detail())


# ------------------------------------------------------------------- the commits

def case_commits_checked_before_verifier(tmp: Path) -> None:
    w = World(tmp / "missing")
    w.pin_base()
    w.report(1, 1, ["deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"])
    r = w.step()
    check("a listed SHA that git does not have halts, with no verifier",
          r.code == 1 and "halt:" in r.out and "deadbeef" in r.out
          and not r.kinds(), r.detail())

    w = World(tmp / "side")
    good = w.commit("first")
    side_base = good
    w.base = w.commit("second")  # the base the run pinned
    w.pin_base()
    git(w.repo, "checkout", "-q", "-b", "side", side_base)
    stray = w.commit("stray")
    git(w.repo, "checkout", "-q", "-")
    w.report(1, 1, [stray])
    r = w.step()
    check("a commit on a side branch is not on HEAD's history → halt",
          r.code == 1 and "halt:" in r.out and stray[:7] in r.out
          and not r.kinds(), r.detail())

    w = World(tmp / "isbase")
    w.pin_base()
    w.commit("work")
    w.report(1, 1, [w.base])
    r = w.step()
    check("the base itself is not one of the run's commits → halt, no verifier",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())

    w = World(tmp / "fork")
    w.pin_base()
    w.commit("main work")
    git(w.repo, "checkout", "-q", "-b", "fork", w.base)
    stray = w.commit("forked from the base")
    git(w.repo, "checkout", "-q", "-")
    w.report(1, 1, [stray])
    r = w.step()
    check("a commit that descends from the base but is off HEAD's history → halt "
          "naming that", r.code == 1 and "not on HEAD's history" in r.out
          and not r.kinds(), r.detail())

    w = World(tmp / "before")
    old = w.commit("before the base")
    w.base = w.commit("the base")
    w.pin_base()
    w.report(1, 1, [old])
    r = w.step()
    check("a commit older than the base does not descend from it → halt",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())

    w = World(tmp / "ok")
    w.pin_base()
    c = w.commit("good work")
    w.report(1, 1, [c])
    r = w.step()
    check("commits that exist and descend from the base → the verifier",
          r.code == 0 and r.kinds() == ["teamlead:verifier"], r.detail())

    w = World(tmp / "fallback")
    w.pin_base()
    c = w.commit("good work")
    w.put("implementer-r1.md", "# Report\n\n```\nstatus: done\nconfidence: high — x\n"
          f"commits: {c}\n```\n")
    r = w.step()
    check("a report with no ## Commits section falls back to its commits: line",
          r.code == 0 and r.kinds() == ["teamlead:verifier"]
          and c in r.spawns()[0][1], r.detail())


def case_verifier_spawn_carries_red_run(tmp: Path) -> None:
    w = World(tmp, check_cmd=True)
    w.pin_base()
    red = w.commit("tests: red")
    green = w.commit("green")
    w.report(1, 1, [red, green], reds=[red])
    r = w.step()
    prompts = r.prompts("teamlead:verifier")
    p = prompts[0] if prompts else ""
    cmd = "python3 -m unittest discover && ruff check ."
    ok = (r.code == 0 and len(prompts) == 1
          and f"Expected HEAD: {w.head()}" in p and w.base in p
          and re.search(rf"red_freeze\.py --repo {re.escape(str(w.repo))} "
                        rf"--run '?{re.escape(cmd)}'? {red}\b(?! {green})", p)
          and f"--commits {red} {green}" in p
          and "mutate.py" in p and f"--base {w.base}" in p
          and "--check-cmd 'python3 -m py_compile {file}'" in p
          and f"--out {w.run}/mutation-r1.md" in p
          and f"{w.run}/verifier-r1.md" in p)
    check("the verifier spawn names the RED run, the mutation gate and the HEAD",
          bool(ok), r.detail())
    check("the verifier waits on its own report", f"expect: {w.run}/verifier-r1.md"
          in r.out, r.detail())

    w2 = World(tmp / "plain")
    w2.pin_base()
    c = w2.commit("work")
    w2.report(1, 1, [c], reds=[])
    r = w2.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    check("no RED commit this round → no --run, but the mutation gate stays",
          "--run" not in p and "mutate.py" in p and "--check-cmd" not in p,
          r.detail())

    w3 = World(tmp / "rework")
    w3.pin_base()
    first = w3.finished_round(1, 1, "NEEDS_REWORK")
    red2 = w3.commit("tests: round two red")
    green2 = w3.commit("round two green")
    w3.report(1, 2, [red2, green2], reds=first + [red2])
    r = w3.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    check("a rework round runs only this round's RED, not the earlier one",
          f"{red2}" in p and first[0] not in p.split("--run", 1)[-1].split("\n")[0]
          and f"--commits {red2} {green2}" in p, r.detail())

    # A rework brief that restates its commands but drops `check:` keeps the
    # nearest earlier round's check: without it every killed mutant of a
    # compiled language comes back UNCLASSIFIED.
    w4 = World(tmp / "rework-check", check_cmd=True)
    w4.pin_base()
    w4.finished_round(1, 1, "NEEDS_REWORK")
    w4.rework_brief(1, 2)
    w4.finished_round(1, 2, "NEEDS_REWORK")
    w4.put("briefs/impl-ws1-r3.md", "# rework — round 3\n\n## Verification "
           "commands\n\n- `python3 -m unittest -q`\n")
    w4.report(1, 3, [w4.commit("round three")])
    r = w4.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mutate = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    check("a rework brief with its own commands but no check: line inherits the "
          "nearest earlier check, and runs its own commands",
          "--check-cmd 'python3 -m py_compile {file}'" in mutate
          and "python3 -m unittest -q" in mutate
          and "ruff check" not in mutate, r.detail())


def case_baseline_failures_leave_the_mutation_gate(tmp: Path) -> None:
    """A command that already fails at the base kills every mutant, so the gate
    would report PASS over nothing: it must not be in mutate.py's --cmd."""
    w = World(tmp)
    w.pin_base()
    w.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: FAIL\n\n## Commands\n\n"
          "python3 -m unittest discover → exit 1\nruff check . → exit 0\n")
    w.report(1, 1, [w.commit("work")])
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mutate = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    check("a baseline-failing command is absent from mutate.py --cmd, the passing "
          "one stays", "--cmd 'ruff check .'" in mutate and "unittest" not in mutate,
          r.detail())
    check("the mutation step waits for the commands that are not pre-existing",
          "not pre-existing" in p, p)

    w2 = World(tmp / "clean")
    w2.pin_base()
    w2.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: PASS\n\n## Commands\n"
           "\npython3 -m unittest discover → exit 0\nruff check . → exit 0\n")
    w2.report(1, 1, [w2.commit("work")])
    r = w2.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    check("a clean baseline leaves the whole command joined",
          "--cmd 'python3 -m unittest discover && ruff check .'" in p, r.detail())

    w3 = World(tmp / "allfail")
    w3.pin_base()
    w3.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: FAIL\n\n## Commands\n"
           "\npython3 -m unittest discover → exit 1\nruff check . → exit 2\n")
    w3.report(1, 1, [w3.commit("work")])
    r = w3.step()
    check("every command failing at the base leaves nothing to kill mutants → halt",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())

    w4 = World(tmp / "timeout")
    w4.pin_base()
    w4.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: FAIL\n\n## Commands\n"
           "\npython3 -m unittest discover → TIMEOUT\nruff check . → exit 0\n")
    w4.report(1, 1, [w4.commit("work")])
    r = w4.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mutate = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    check("a command that timed out at the base is absent from mutate.py --cmd",
          "--cmd 'ruff check .'" in mutate and "unittest" not in mutate, r.detail())


def case_probes_file_reaches_the_mutation_gate(tmp: Path) -> None:
    w = World(tmp)
    w.pin_base()
    w.report(1, 1, [w.commit("work")])
    w.put("probes-r1.json", "[]\n")
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mutate = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    check("a probes file beside the run → mutate.py gets --probes with its path",
          f"--probes {w.run}/probes-r1.json" in mutate, r.detail())

    w2 = World(tmp / "none")
    w2.pin_base()
    w2.report(1, 1, [w2.commit("work")])
    r = w2.step()
    check("no probes file → no --probes", "--probes" not in r.out, r.detail())

    # One stream: the implementer writes probes-ws1-r1.json, as its brief says.
    w3 = World(tmp / "ws-name")
    w3.pin_base()
    w3.report(1, 1, [w3.commit("work")])
    w3.put("probes-ws1-r1.json", "[]\n")
    w3.put("probes-r1.json", "[]\n")
    r = w3.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mutate = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    check("one stream: probes-ws1-r1.json reaches --probes, beating probes-r1.json",
          f"--probes {w3.run}/probes-ws1-r1.json" in mutate, r.detail())

    # Workstream 0 is a real stream; round 0 is the coordinator-fix verification.
    w3.put("probes-ws0-r1.json", "[]\n")
    w3.put("probes-ws0-r0.json", "[]\n")
    router = next_step.Router(w3.run, argparse.Namespace())
    check("WS-0 keeps its probes; a coordinator-fix verification has none",
          router.probes(0, 1) == w3.run / "probes-ws0-r1.json"
          and router.probes(0, 0) is None,
          f"{router.probes(0, 1)} {router.probes(0, 0)}")
    waiver = w3.put("equivalents-ws0.json", json.dumps([
        {"file": "app.py", "op": "delete-line", "line_text": "x = 2", "mutated": "",
         "reason": "dead store", "decision": "D-7 accept"}]))
    w3.put("decisions-log.md", "- D-7 accept: user\n")
    check("WS-0 keeps its waivers; a coordinator-fix verification has none",
          router.equivalents(0, 1) == waiver and router.equivalents(0, 0) is None,
          f"{router.equivalents(0, 1)} {router.equivalents(0, 0)}")


def case_implementer_files_use_the_ws_name(tmp: Path) -> None:
    w = World(tmp)
    w.pin_base()
    w.finished_round(1, 1, "NEEDS_REWORK")
    r = w.step()
    expects = json.loads(w.read("next-state.json"))["dispatch"]["expects"]
    check("one stream: the implementer's report file is implementer-ws1-r2.md",
          r.kinds() == ["teamlead:implementer"]
          and [Path(e).name for e in expects] == ["implementer-ws1-r2.md"]
          and "implementer-ws1-r2.md" in r.out, r.detail())

    w2 = World(tmp / "settled")
    w2.pin_base()
    w2.put("settled-ws1-r1.md", "SETTLED-WS-NAME\n")
    w2.put("settled-r1.md", "SETTLED-LEGACY\n")
    w2.report(1, 1, [w2.commit("work")])
    w2.verifier(1, 1)
    w2.mutation(1, 1)
    w2.step()
    brief = w2.read("briefs/review-r1-code.md")
    check("settled-ws1-r1.md reaches the reviewer brief and wins over settled-r1.md",
          "SETTLED-WS-NAME" in brief and "SETTLED-LEGACY" not in brief, brief[-600:])
    w3 = World(tmp / "answers")
    w3.pin_base()
    w3.put("questions.md", "No open questions.\n\n## Answers\nFIRST-ROUND\n\n"
                           "## Notes\nA-NOTE\n\n## Answers (6d hold)\nSECOND-ROUND\n")
    w3.report(1, 1, [w3.commit("work")])
    w3.verifier(1, 1)
    w3.mutation(1, 1)
    w3.step()
    brief = w3.read("briefs/review-r1-code.md")
    check("without a settled file, every round of answers reaches the reviewer",
          "FIRST-ROUND" in brief and "SECOND-ROUND" in brief
          and "A-NOTE" not in brief, brief[-600:])


def case_implementer_and_reviewer_prompts_have_no_run(tmp: Path) -> None:
    w = World(tmp, securityReview="on")
    w.pin_base()
    c = w.commit("work")
    w.report(1, 1, [c])
    w.verifier(1, 1)
    w.mutation(1, 1)
    r = w.step()
    briefs = sorted((w.run / "briefs").glob("review-r1-*.md"))
    texts = [p.read_text() for p in briefs]
    ok = (len(briefs) >= 2 and all("--run" not in t and "red_freeze" not in t
                                   for t in texts)
          and all("--run" not in p for _, p in r.spawns()))
    check("reviewer prompts and briefs name no `--run` (the verifier's RED run)", ok,
          r.detail())
    w2 = World(tmp / "impl")
    w2.pin_base()
    w2.finished_round(1, 1, "NEEDS_REWORK")
    r = w2.step()
    check("a rework implementer's prompt names no `--run` either",
          r.kinds() == ["teamlead:implementer"] and "--run" not in r.out,
          r.detail())


# ------------------------------------------------------------- verifier outcomes

def case_review_after_a_verifier_fail_covers_the_unreviewed_round(tmp: Path) -> None:
    w = World(tmp)
    w.pin_base()
    c1 = w.commit("work")
    w.report(1, 1, [c1])
    w.verifier(1, 1, "FAIL")
    w.mutation(1, 1, ok=False)
    w.step()  # writes the rework brief
    c2 = w.commit("rework")
    w.report(1, 2, [c2])
    w.verifier(1, 2)
    w.mutation(1, 2)
    r = w.step()
    brief = w.read("briefs/review-r2-code.md")
    commits = next((ln for ln in brief.splitlines() if "Commits:" in ln), "")
    check("round 2 after a round-1 verifier FAIL → reviewers get both rounds' commits",
          bool(r.kinds()) and set(r.kinds()) == {"code-review"}
          and git(w.repo, "rev-parse", c1) in commits
          and git(w.repo, "rev-parse", c2) in commits
          and "triage-r1.md" not in brief, brief)
    w.reviews(1, 2)
    r = w.step()
    p = (r.prompts("teamlead:triage") or [""])[0]
    check("its triage prompt names no previous triage",
          "Previous triage: none (no earlier round was reviewed)." in p, r.detail())


def case_accepted_equivalent_mutant_reverifies_the_same_round(tmp: Path) -> None:
    w = World(tmp)
    w.pin_base()
    w.report(1, 1, [w.commit("work")])
    w.verifier(1, 1, "FAIL")
    verified = w.head()
    with (w.run / "verifier-r1.md").open("a") as f:
        f.write(f"head: `{verified}`\n")
    w.mutation(1, 1, ok=False)
    r = w.step()
    check("setup: a survivor sends round 1 to rework",
          r.kinds() == ["teamlead:implementer"]
          and (w.run / "briefs/impl-ws1-r2.md").exists()
          and any(e["id"] == "ws1-r2" for e in run_metrics.read(w.run)["events"]),
          r.detail())
    before = run_metrics.read(w.run)["phases"]
    rework_phase = json.loads((w.run / "next-state.json").read_text())[
        "dispatch"]["metricPhase"]
    waived = [{"file": "app.py", "op": "delete-line", "line_text": "x = 1",
               "mutated": "", "reason": "dead store", "decision": "D-7 accept"}]
    eq = w.put("equivalents-ws1.json", json.dumps(waived))
    mut = w.run / "mutation-r1.md"
    os.utime(eq, ns=(mut.stat().st_mtime_ns - 10**9,) * 2)
    r = w.step("--redo")
    check("a waiver older than the failed report changes nothing",
          r.kinds() == ["teamlead:implementer"], r.detail())
    os.utime(eq, ns=(mut.stat().st_mtime_ns + 10**9,) * 2)
    r = w.step("--redo")
    check("a waiver whose decision is not in decisions-log.md halts",
          r.code == 1 and "decisions-log.md" in r.out and not r.kinds(), r.detail())
    w.put("decisions-log.md", "# Decisions log\n\n- D-7 accept: user, 2026-11-30\n")
    w.put("equivalents-ws1.json", json.dumps([dict(waived[0], reason=" ")]))
    os.utime(eq, ns=(mut.stat().st_mtime_ns + 10**9,) * 2)
    r = w.step("--redo")
    check("a waiver entry mutate.py would reject halts before anything is archived",
          r.code == 1 and "reason" in r.out and not r.kinds()
          and not (w.run / "report-history").exists(), r.detail())
    w.put("equivalents-ws1.json", json.dumps(waived))
    os.utime(eq, ns=(mut.stat().st_mtime_ns + 10**9,) * 2)
    (w.repo / "scratch.py").write_text("y = 1\n")
    r = w.step("--redo")
    check("a dirty tree means the rework writer started: no re-verify",
          r.kinds() == ["teamlead:implementer"]
          and not (w.run / "report-history").exists(), r.detail())
    (w.repo / "scratch.py").unlink()
    w.commit("rework in progress")
    r = w.step("--redo")
    check("a HEAD past the verified head means the writer started: no re-verify",
          r.kinds() == ["teamlead:implementer"]
          and not (w.run / "report-history").exists(), r.detail())
    subprocess.run(["git", "-C", str(w.repo), "reset", "-q", "--hard", verified],
                   check=True)
    w.report(1, 2, [])
    r = w.step("--redo")
    check("a rework report means the writer ran: no re-verify",
          not (w.run / "report-history").exists(), r.detail())
    (w.run / "implementer-ws1-r2.md").unlink()
    r = w.step("--redo")
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mutate = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    events = run_metrics.read(w.run)["events"]
    archived = sorted(x.name for x in (w.run / "report-history").rglob("*.md"))
    check("an accepted survivor re-verifies round 1 with --equivalents",
          r.kinds() == ["teamlead:verifier"]
          and f"--equivalents {w.run}/equivalents-ws1.json" in mutate
          and "verifier-r1.md" in r.out
          and not (w.run / "briefs/impl-ws1-r2.md").exists()
          and archived == ["current-ws1-r2.md", "impl-ws1-r2.md",
                           "mutation-r1.md", "verifier-r1.md"]
          and not any(e.get("kind") == "rework" for e in events),
          r.detail() + f" archived={archived} events={events}")
    phases = run_metrics.read(w.run)["phases"]
    check("the retired rework's open phases are taken back with its event",
          rework_phase in before and not any(
              k.startswith("implementer — WS-1 round 2") for k in phases),
          f"rework_phase={rework_phase} phases={list(phases)}")



def case_accepted_equivalent_mutant_reverifies_at_the_cap(tmp: Path) -> None:
    w = World(tmp, cap=1)
    w.pin_base()
    w.report(1, 1, [w.commit("work")])
    w.verifier(1, 1, "FAIL")
    w.mutation(1, 1, ok=False)
    w.step()
    w.report(1, 2, [w.commit("rework")])
    w.verifier(1, 2, "FAIL")
    verified = w.head()
    with (w.run / "verifier-r2.md").open("a") as f:
        f.write(f"head: {verified}\n")
    w.mutation(1, 2, ok=False)
    r = w.step()
    check("setup: a survivor at the cap halts with no next brief",
          r.code == 1 and "cap" in r.out
          and not (w.run / "briefs/impl-ws1-r3.md").exists(), r.detail())
    w.put("decisions-log.md", "# Decisions log\n\n- D-7 accept: user, 2026-11-30\n")
    eq = w.put("equivalents-ws1.json", json.dumps([
        {"file": "app.py", "op": "delete-line", "line_text": "x = 2", "mutated": "",
         "reason": "dead store", "decision": "D-7 accept"}]))
    mut = w.run / "mutation-r2.md"
    os.utime(eq, ns=(mut.stat().st_mtime_ns + 10**9,) * 2)
    w.commit("more work after the cap halt")
    r = w.step("--redo")
    check("at the cap, a HEAD past the verified head still blocks the re-verify",
          not r.kinds() and not (w.run / "report-history").exists(), r.detail())
    subprocess.run(["git", "-C", str(w.repo), "reset", "-q", "--hard", verified],
                   check=True)
    r = w.step("--redo")
    p = (r.prompts("teamlead:verifier") or [""])[0]
    check("an accepted survivor at the cap re-verifies that round instead of halting",
          r.code == 0 and r.kinds() == ["teamlead:verifier"]
          and "--equivalents" in p and "verifier-r2.md" in r.out, r.detail())

def case_mutation_fail_routes_to_rework(tmp: Path) -> None:
    w = World(tmp / "survivor")
    w.pin_base()
    c = w.commit("work")
    w.report(1, 1, [c])
    w.verifier(1, 1, "FAIL")
    w.mutation(1, 1, ok=False)
    r = w.step()
    brief = w.read("briefs/impl-ws1-r2.md")
    ok = (r.code == 0 and r.kinds() == ["teamlead:implementer"]
          and "briefs/impl-ws1-r2.md" in r.spawns()[0][1]
          and "verifier-r1.md" in brief and "mutation-r1.md" in brief
          and "impl-ws1-r1.md" in brief and "implementer-ws1-r1.md" in brief
          and not list((w.run / "briefs").glob("review-*")))
    check("verifier FAIL with a survivor → rework brief + implementer, no reviewers",
          ok, r.detail())

    w = World(tmp / "silent")
    w.pin_base()
    c = w.commit("work")
    w.report(1, 1, [c])
    w.verifier(1, 1, "PASS")
    w.mutation(1, 1, ok=False)
    r = w.step()
    check("a verifier PASS over a MUTATION: FAIL report is still a rework",
          r.kinds() == ["teamlead:implementer"]
          and not list((w.run / "briefs").glob("review-*")), r.detail())

    w = World(tmp / "preexisting")
    w.pin_base()
    c = w.commit("work")
    w.report(1, 1, [c])
    w.verifier(1, 1, "FAIL", touched="no")
    w.mutation(1, 1)
    r = w.step()
    check("a FAIL where every failure is touched=no is pre-existing → reviewers",
          r.code == 0 and "teamlead:implementer" not in r.kinds()
          and r.prompts("code-review"), r.detail())

    w = World(tmp / "unclassified")
    w.pin_base()
    w.report(1, 1, [w.commit("work")])
    w.verifier(1, 1, "FAIL")
    w.mutation(1, 1)
    r = w.step()
    check("a FAIL nobody classified as pre-existing is a rework, not reviewers",
          r.kinds() == ["teamlead:implementer"]
          and (w.run / "briefs" / "impl-ws1-r2.md").exists()
          and not list((w.run / "briefs").glob("review-*")), r.detail())

    w = World(tmp / "nomutation")
    w.pin_base()
    c = w.commit("work")
    w.report(1, 1, [c])
    w.verifier(1, 1, "PASS")
    r = w.step()
    check("a PASS with no mutation report is not a pass → halt",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())

    w = World(tmp / "cannot")
    w.pin_base()
    w.report(1, 1, [w.commit("work")])
    w.verifier(1, 1, "CANNOT_RUN")
    r = w.step()
    check("CANNOT_RUN is an environment problem → halt, never a rework",
          r.code == 1 and "halt:" in r.out and not (w.run / "briefs" /
                                                    "impl-ws1-r2.md").exists(),
          r.detail())


def case_pass_routes_to_reviewers(tmp: Path) -> None:
    w = World(tmp, securityReview="on", perfReview="when-needed")
    w.pin_base()
    c = w.commit("work")
    w.report(1, 1, [c])
    w.verifier(1, 1)
    w.mutation(1, 1)
    r = w.step()
    spawns = r.spawns()
    code = next((p for k, p in spawns if k == "code-review"), "")
    ok = (r.code == 0 and [k for k, _ in spawns].count("code-review") == 1
          and len(spawns) == 2 and "performance-engineer" not in r.kinds()
          and f"Read and follow {w.run}/briefs/review-r1-code.md." in code
          and f"expect: {w.run}/review-r1-code.md" in r.out
          and f"expect: {w.run}/review-r1-security.md" in r.out
          and "model=opus" in r.out and "model=sonnet" in r.out)
    check("verifier + mutation PASS → the review_briefs spawns, in one batch", ok,
          r.detail())
    brief = w.read("briefs/review-r1-code.md")
    check("the reviewer brief names the commits and the mutation report",
          c in brief and "mutation-r1.md" in brief, brief)

    w2 = World(tmp / "partial", securityReview="on")
    w2.pin_base()
    w2.report(1, 1, [w2.commit("work")])
    w2.verifier(1, 1)
    w2.mutation(1, 1)
    w2.step()
    w2.reviews(1, 1, ("code",))
    r = w2.step("--redo")
    check("a required axis still missing → no triage spawn", "teamlead:triage"
          not in r.kinds(), r.detail())
    check("a review already written is not spawned again, only the missing axis",
          len(r.spawns()) == 1 and "code-review" not in r.kinds()
          and "review-r1-security.md" in r.spawns()[0][1], r.detail())

    w.reviews(1, 1, ("code", "security"))
    r = w.step()
    triage = r.prompts("teamlead:triage")
    ok = (r.code == 0 and len(triage) == 1 and "review-r1-code.md" in triage[0]
          and "Rework count before this round: 0" in triage[0]
          and "reworkCap: 3" in triage[0] and f"{w.run}/triage-r1.md" in triage[0])
    check("all reviews in → the triage spawn with the rework count and cap", ok,
          r.detail())


def case_tags_default_to_yes_and_validator_upgrades(tmp: Path) -> None:
    def reviewed(w: World) -> Result:
        w.pin_base()
        w.report(1, 1, [w.commit("work")])
        w.verifier(1, 1)
        w.mutation(1, 1)
        return w.step()

    when = {"securityReview": "when-needed", "perfReview": "when-needed"}
    w = World(tmp / "silent", **when)
    w.put("questions.md", "No open questions.\n\n## Routing\nPLAN_WRITTEN ws=1 "
          "complex=no questions=0 decisions=0 adr_conflict=no\n")
    r = reviewed(w)
    check("no routing line for the stream → every tag is yes: the specialists run",
          "security-review" in r.kinds() and "performance-engineer" in r.kinds(),
          r.detail())

    w = World(tmp / "no", **when)
    r = reviewed(w)
    check("routing tags input: no, hot: no skip the when-needed specialists",
          r.kinds() == ["code-review"], r.detail())

    w = World(tmp / "upgraded", **when)
    text = w.read("questions.md").replace("public: yes", "public: no")
    w.put("questions.md", text)
    w.put("plan-validation.md", "# Plan validation\n\nVerdict: PLAN_VALID\n\n"
          "WS-1 stream 1 input: no — the CLI reads a file; requires input: yes\n"
          "WS-1 stream 1 public: no — exported; requires public: yes\n\n"
          "Smaller: none\n")
    r = reviewed(w)
    code = w.read("briefs/review-r1-code.md")
    check("the validator upgrades input: no → the security axis runs, and "
          "public: no → the code brief says public=yes",
          "security-review" in r.kinds() and "Tag: public=yes" in code,
          r.detail() + code)


def case_barrier_orders_stages(tmp: Path) -> None:
    w = World(tmp, streams=2)
    w.pin_base()
    for ws in (1, 2):
        w.put(f"baseline-ws{ws}.md", "# b\n\nOUTCOME: PASS\n")
    a = w.commit("one")
    w.report(1, 1, [a])
    r = w.step()
    check("a stream that reported waits for its sibling's implementer",
          r.kinds() == ["teamlead:implementer"]
          and "briefs/impl-ws2-r1.md" in r.spawns()[0][1], r.detail())

    b = w.commit("two")
    w.report(2, 1, [b])
    r = w.step()
    prompts = r.prompts("teamlead:verifier")
    ok = (r.kinds() == ["teamlead:verifier"]
          and f"Expected HEAD: {w.head()}" in prompts[0]
          and "verifier-ws1-r1.md" in prompts[0]
          and f"--commits {a}" in prompts[0] and f"--commits {a} {b}" not in r.out)
    check("every writer done → ONE verifier (WS-1's), at HEAD, mutating only its "
          "own commits: in-place gates move HEAD, so they never run side by side",
          ok, r.detail())

    w.verifier(1, 1)
    w.mutation(1, 1)
    r = w.step()
    prompts = r.prompts("teamlead:verifier")
    ok = (r.kinds() == ["teamlead:verifier"]
          and f"Expected HEAD: {w.head()}" in prompts[0]
          and "verifier-ws2-r1.md" in prompts[0]
          and f"--commits {b}" in prompts[0] and f"--commits {a} {b}" not in r.out)
    check("WS-1's gate landed → the next call prints WS-2's verifier alone", ok,
          r.detail())

    for ws in (1, 2):
        w.verifier(ws, 1)
        w.mutation(ws, 1)
    w.verifier(2, 1, "FAIL")
    w.mutation(2, 1, ok=False)
    r = w.step()
    check("one stream's verifier FAIL → its rework spawn before anyone's reviewers",
          r.kinds() == ["teamlead:implementer"]
          and "briefs/impl-ws2-r2.md" in r.spawns()[0][1], r.detail())


# ------------------------------------------------------------- the brief's cwd

def case_brief_cwd_reaches_red_and_mutation_commands(tmp: Path) -> None:
    w = World(tmp / "pkg")
    add_files(w, {"pkg/check.py": IN_PKG})
    w.put("briefs/impl-ws1-r1.md", VERIFICATION + f"cwd: {w.repo}/pkg\n"
          "- `python3 check.py`\n")
    run_cmd, mut_cmd = red_and_cmd(reported(w))
    check("a brief cwd reaches the red_freeze --run command: it passes from the "
          "repo root only because it runs in pkg/",
          bool(run_cmd) and sh_code(run_cmd, w.repo) == 0
          and sh_code("python3 check.py", w.repo) != 0, run_cmd)
    check("…and the mutate.py --cmd command",
          bool(mut_cmd) and sh_code(mut_cmd, w.repo) == 0, mut_cmd)

    w = World(tmp / "space")
    add_files(w, {"sp ace/check.py": IN_SPACE})
    w.put("briefs/impl-ws1-r1.md", VERIFICATION + f"cwd: {w.repo}/sp ace\n"
          "- `python3 check.py`\n")
    run_cmd, mut_cmd = red_and_cmd(reported(w))
    check("a cwd with a space is quoted for the shell in both commands",
          bool(run_cmd) and sh_code(run_cmd, w.repo) == 0
          and bool(mut_cmd) and sh_code(mut_cmd, w.repo) == 0,
          f"{run_cmd!r} {mut_cmd!r}")


def case_cwd_applies_until_the_next_cwd_line(tmp: Path) -> None:
    w = World(tmp)
    add_files(w, {"where.py": AT_ROOT, "pkg/where.py": IN_PKG})
    w.put("briefs/impl-ws1-r1.md", VERIFICATION + "- `python3 where.py`\n"
          "cwd: pkg\n- `python3 where.py`\n"
          f"cwd: `{w.repo}`\n- `python3 where.py`\n")
    run_cmd, mut_cmd = red_and_cmd(reported(w))
    check("bullets before any cwd run at the root, each later bullet in its own "
          "cwd, a root cwd line after pkg returns to the root (both commands)",
          bool(run_cmd) and sh_code(run_cmd, w.repo) == 0
          and bool(mut_cmd) and sh_code(mut_cmd, w.repo) == 0
          and run_cmd.count("pkg") == 1, f"{run_cmd!r} {mut_cmd!r}")

    w = World(tmp / "noted")
    add_files(w, {"pkg/check.py": IN_PKG})
    w.put("briefs/impl-ws1-r1.md", VERIFICATION
          + f"cwd: `{w.repo}/pkg` (run from here)\n- `python3 check.py`\n")
    run_cmd, mut_cmd = red_and_cmd(reported(w))
    check("a backticked cwd followed by a note runs both commands from pkg/",
          bool(run_cmd) and sh_code(run_cmd, w.repo) == 0
          and bool(mut_cmd) and sh_code(mut_cmd, w.repo) == 0,
          f"{run_cmd!r} {mut_cmd!r}")


def case_bullet_keeps_its_command_before_a_note(tmp: Path) -> None:
    w = World(tmp)
    add_files(w, {"ok.py": AT_ROOT, "noted.py": AT_ROOT, "first.py": AT_ROOT})
    w.put("briefs/impl-ws1-r1.md", VERIFICATION
          + "- `python3 ok.py`\n"
          "- `python3 noted.py` (catches the `x` pins)\n"
          "- `python3 first.py` or `python3 second.py`\n"
          "- python3 bare.py\n")
    run_cmd, mut_cmd = red_and_cmd(reported(w))
    check("a plain bullet, a bullet with a trailing note and the first span of a "
          "two-span bullet all reach the RED and mutation commands; the note, the "
          "second span and an unbackticked bullet do not",
          all(c.count("ok.py") == 1 and "noted.py" in c and "first.py" in c
              and "second.py" not in c and "catches" not in c
              and "bare.py" not in c and sh_code(c, w.repo) == 0
              for c in (run_cmd, mut_cmd)), f"{run_cmd!r} {mut_cmd!r}")


def case_bad_cwd_halts(tmp: Path) -> None:
    outside = tmp / "outside"
    outside.mkdir(parents=True)
    for label, text in (("missing", "{repo}/nope"), ("outside", f"{outside}"),
                        ("escape", "escape"), ("file", "pkg/check.py"),
                        ("prose", "the `pkg` dir")):
        w = World(tmp / label)
        add_files(w, {"pkg/check.py": IN_PKG})
        (w.repo / "escape").symlink_to(outside)
        text = text.format(repo=w.repo)
        w.put("briefs/impl-ws1-r1.md", VERIFICATION + f"cwd: {text}\n"
              "- `python3 check.py`\n")
        r = reported(w)
        check(f"a {label} cwd halts, naming the brief, the line and the cwd, and "
              "the planner Fix; no verifier spawn", halted_on(r, cwd_line(w), text),
              r.detail())

    w = World(tmp / "linked")
    add_files(w, {"pkg/check.py": IN_PKG})
    link = tmp / "repolink"
    link.symlink_to(w.repo)
    w.put("briefs/impl-ws1-r1.md", VERIFICATION + f"cwd: {link}/pkg\n"
          "- `python3 check.py`\n")
    r = reported(w)
    run_cmd, _ = red_and_cmd(r)
    check("a cwd reached through a symlink to the repo is inside it",
          r.code == 0 and r.kinds() == ["teamlead:verifier"]
          and sh_code(run_cmd, w.repo) == 0, r.detail())


def case_cwd_created_by_the_stream(tmp: Path) -> None:
    w = World(tmp)
    w.put("briefs/impl-ws1-r1.md", VERIFICATION + "cwd: pkg\n"
          "- `python3 check.py`\n")
    r = w.step()
    prompt = (r.prompts("teamlead:verifier") or [""])[0]
    check("a cwd the stream will create does not halt the baseline spawn",
          r.code == 0 and "baseline-ws1.md" in prompt
          and f"(cd {shlex.quote(str(w.repo / 'pkg'))} && python3 check.py)"
          in prompt, r.detail())
    w.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: PASS\n")
    r = w.step()
    check("…and the implementer follows", r.kinds() == ["teamlead:implementer"],
          r.detail())
    first = w.commit("work without pkg")
    w.report(1, 1, [first], reds=[first])
    r = w.step()
    check("the round's verifier does halt while pkg/ is still missing",
          halted_on(r, cwd_line(w), "pkg"), r.detail())
    (w.repo / "pkg").mkdir()
    (w.repo / "pkg" / "check.py").write_text(IN_PKG)
    git(w.repo, "add", "pkg/check.py")
    git(w.repo, "commit", "-q", "-m", "create pkg")
    second = w.head()
    w.report(1, 1, [first, second], reds=[first])
    r = w.step()
    run_cmd, mut_cmd = red_and_cmd(r)
    check("once the implementer's commit created pkg/, the verifier spawn runs "
          "both commands from it", r.code == 0 and bool(run_cmd)
          and sh_code(run_cmd, w.repo) == 0 and bool(mut_cmd)
          and sh_code(mut_cmd, w.repo) == 0, r.detail())


def case_coordinator_fix_carries_cwd(tmp: Path) -> None:
    w = World(tmp / "ok")
    add_files(w, {"pkg/check.py": IN_PKG})
    w.put("briefs/impl-ws1-r1.md", VERIFICATION + f"cwd: {w.repo}/pkg\n"
          "- `python3 check.py`\n")
    all_approved(w)
    w.commit("coordinator-fix: rename")
    r = w.step()
    _, mut_cmd = red_and_cmd(r)
    check("a coordinator-fix verification runs the brief's command from its cwd",
          r.kinds() == ["teamlead:verifier"] and bool(mut_cmd)
          and sh_code(mut_cmd, w.repo) == 0
          and sh_code("python3 check.py", w.repo) != 0, r.detail())
    prompt = (r.prompts("teamlead:verifier") or [""])[0]
    check("…and its verifier prompt carries the cd-quoted row label",
          f"\n- (cd {shlex.quote(str(w.repo / 'pkg'))} && python3 check.py)\n"
          in prompt, prompt)

    w2 = World(tmp / "bad")
    w2.put("briefs/impl-ws1-r1.md", VERIFICATION + f"cwd: {w2.repo}/nope\n"
           "- `python3 check.py`\n")
    all_approved(w2)
    w2.commit("coordinator-fix: rename")
    r = w2.step()
    check("a bad cwd halts a coordinator-fix verification too",
          halted_on(r, cwd_line(w2), "nope"), r.detail())


def case_baseline_filter_keys_on_cwd(tmp: Path) -> None:
    def world(label: str, rows: str) -> tuple[World, str, str]:
        w = World(tmp / label)
        add_files(w, {"t.py": "pass\n", "pkg/t.py": "pass\n"})
        w.put("briefs/impl-ws1-r1.md", VERIFICATION + "- `python3 t.py`\n"
              f"cwd: {w.repo}/pkg\n- `python3 t.py`\n")
        pkg = f"(cd {shlex.quote(str(w.repo / 'pkg'))} && python3 t.py)"
        w.pin_base()
        w.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: FAIL\n\n"
              "## Commands\n\n" + rows.replace("PKG", pkg))
        w.report(1, 1, [w.commit("work")])
        return w, "python3 t.py", pkg

    w, root, pkg = world("root-fails", "python3 t.py → exit 1\nPKG → exit 0\n")
    _, cmd = red_and_cmd(w.step())
    check("root fails, pkg passes → only the pkg command stays", cmd == pkg, cmd)
    w, root, pkg = world("pkg-fails", "python3 t.py → exit 0\nPKG → exit 1\n")
    _, cmd = red_and_cmd(w.step())
    check("root passes, pkg fails → only the root command stays", cmd == root, cmd)
    w, root, pkg = world("raw-only", "python3 t.py → exit 1\n")
    _, cmd = red_and_cmd(w.step())
    check("a failing raw-text row alone does not drop the pkg command",
          cmd == pkg, cmd)

    w = World(tmp / "labels")
    add_files(w, {"pkg/t.py": "pass\n"})
    w.put("briefs/impl-ws1-r1.md", VERIFICATION + "- `python3 t.py`\n"
          f"cwd: {w.repo}/pkg\n- `python3 t.py`\n")
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    pkg = f"(cd {shlex.quote(str(w.repo / 'pkg'))} && python3 t.py)"
    check("the baseline prompt lists both effective commands as the row labels",
          "\n- python3 t.py\n" in p and f"\n- {pkg}\n" in p and "## Commands" in p,
          p)
    w.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: PASS\n")
    w.report(1, 1, [w.commit("work")])
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    check("the stream verifier prompt lists them too",
          "\n- python3 t.py\n" in p and f"\n- {pkg}\n" in p, p)

    w = World(tmp / "plain")
    r = w.step()
    expected = "\n".join([
        f"$RUN = {w.run}. Repo: {w.repo}.",
        "Workstream: WS-1. Baseline check before any implementer has started: "
        f"the base SHA is {w.base}.",
        f"Expected HEAD: {w.base}.",
        f"Inputs: {w.run}/briefs/impl-ws1-r1.md (## Verification commands), "
        f"{w.run}/repo.txt.",
        "Run the brief's verification commands exactly as your role file says. "
        "Run no RED run and no mutation gate: nothing is implemented yet. A "
        "failure here is pre-existing; it is the baseline later rounds are "
        "compared against. A command that cannot run only because a directory "
        "or file the run's workstreams will create is absent at the base gets "
        "the row `<command> → CANNOT_RUN(absent at base: <repo-relative path>)`; "
        "next.py checks that path against the base.",
        f"Output: write {w.run}/baseline-ws1.md in the verifier report shape "
        "(OUTCOME: PASS | FAIL | CANNOT_RUN), return the OUTCOME block + file "
        "line."])
    check("a brief with no cwd line gets today's baseline prompt, byte for byte",
          (r.prompts("teamlead:verifier") or [""])[0] == expected, r.detail())


def case_rework_recommendations_logged(tmp: Path) -> None:
    w = World(tmp / "stream")
    w.pin_base()
    w.finished_round(1, 1, "NEEDS_REWORK")
    w.put("triage-r1.md", "# Triage\n\nrecommended: use half-even\n\n"
          "VERDICT: NEEDS_REWORK decisions=1\n")
    r = w.step()
    check("a NEEDS_REWORK triage's recommended row is logged and the implementer "
          "runs", r.kinds() == ["teamlead:implementer"]
          and "use half-even" in w.read("decisions-log.md"),
          r.detail() + w.read("decisions-log.md"))
    w.step("--redo")
    w.step("--redo")
    check("…once however often next.py runs",
          w.read("decisions-log.md").count("use half-even") == 1,
          w.read("decisions-log.md"))

    w2 = World(tmp / "docs")
    w2.pin_base()
    w2.finished_round(1, 1, "NEEDS_REWORK")
    (w2.run / "briefs" / "impl-ws1-r2.md").unlink()
    w2.put("triage-r1.md", "# Triage\n\nrecommended: reword the README row\n\n"
           "VERDICT: NEEDS_REWORK docs_only=yes decisions=1\n")
    w2.put("briefs/docs-ws1-r1.md", "# Docs fix\n")
    r = w2.step()
    check("a docs-only NEEDS_REWORK at the current round is logged before the "
          "writer", r.kinds() == ["teamlead:writer"]
          and "reword the README row" in w2.read("decisions-log.md"),
          r.detail() + w2.read("decisions-log.md"))

    w3 = World(tmp / "gate")
    all_approved(w3)
    w3.step()
    w3.codex_review(1)
    w3.step()
    w3.gate_triage(1, "NEEDS_REWORK", "recommended: tighten the cap")
    w3.rework_brief(1, 2)
    r = w3.step()
    w3.step("--redo")
    check("a gate NEEDS_REWORK triage's recommended row is logged once",
          r.kinds() == ["teamlead:implementer"]
          and w3.read("decisions-log.md").count("tighten the cap") == 1,
          r.detail() + w3.read("decisions-log.md"))

    w4 = World(tmp / "approved")
    w4.pin_base()
    w4.finished_round(1, 1, "APPROVED")
    w4.put("triage-r1.md", "# Triage\n\nrecommended: ignore me\n\n"
           "VERDICT: APPROVED\n")
    w4.step()
    check("an APPROVED triage is not scanned", not w4.read("decisions-log.md"),
          w4.read("decisions-log.md"))


# ------------------------------------------------------------------- triage

def case_halts_only_where_the_user_is_needed(tmp: Path) -> None:
    w = World(tmp / "stop")
    w.pin_base()
    w.finished_round(1, 1, "STOP")
    r = w.step()
    check("triage STOP → halt", r.code == 1 and "halt:" in r.out and not r.kinds(),
          r.detail())

    w = World(tmp / "unreadable")
    w.pin_base()
    w.finished_round(1, 1, "APPROVED")
    w.put("triage-r1.md", "# Triage\n\nthe code looks fine to me\n")
    r = w.step()
    check("a triage with no VERDICT line → halt, nothing to route on",
          r.code == 1 and "halt:" in r.out, r.detail())

    w = World(tmp / "partial")
    w.pin_base()
    w.report(1, 1, [w.commit("w")], status="partial")
    r = w.step()
    check("a partial implementer → halt", r.code == 1 and "halt:" in r.out, r.detail())

    w = World(tmp / "noroute")
    w.pin_base()
    w.put("implementer-r1.md", "# Report\n\nI did the thing.\n")
    r = w.step()
    check("a report with no routing line → halt", r.code == 1 and "halt:" in r.out,
          r.detail())


def case_needs_decision_logged(tmp: Path) -> None:
    w = World(tmp)
    w.pin_base()
    w.finished_round(1, 1, "NEEDS_DECISION")
    w.put("triage-r1.md", "# Triage — round 1\n\n| # | row |\n"
          "| 1 | rounding | recommended: keep half-up |\n"
          "recommended: log the choice in the changelog\n\n"
          "VERDICT: NEEDS_DECISION rows=2 decisions=2 docs_only=no\n")
    (w.run / "briefs" / "impl-ws1-r2.md").unlink(missing_ok=True)
    r = w.step()
    log = w.read("decisions-log.md")
    ok = (r.code == 0 and "keep half-up" in log
          and "log the choice in the changelog" in log
          and "teamlead:implementer" not in r.kinds()
          and any("review_package.py" in c for c in r.commands()))
    check("NEEDS_DECISION with no rework brief → logged, then routed as approved",
          ok, r.detail() + log)
    w.step()
    check("the decision is logged once however often next.py runs",
          w.read("decisions-log.md").count("keep half-up") == 1,
          w.read("decisions-log.md"))
    w.step("--redo")
    check("…and when it is re-routed without waiting",
          w.read("decisions-log.md").count("keep half-up") == 1,
          w.read("decisions-log.md"))

    w2 = World(tmp / "rework")
    w2.pin_base()
    w2.finished_round(1, 1, "NEEDS_DECISION")
    w2.put("triage-r1.md", "# Triage\n\nrecommended: use half-even\n\n"
           "VERDICT: NEEDS_DECISION decisions=1\n")
    w2.rework_brief(1, 2)
    r = w2.step()
    check("NEEDS_DECISION beside a rework brief → routed as NEEDS_REWORK",
          r.code == 0 and r.kinds() == ["teamlead:implementer"]
          and "use half-even" in w2.read("decisions-log.md"), r.detail())

    w3 = World(tmp / "docs")
    w3.pin_base()
    w3.finished_round(1, 1, "NEEDS_DECISION")
    w3.put("triage-r1.md", "# Triage\n\nrecommended: reword the README row\n\n"
           "VERDICT: NEEDS_DECISION decisions=1 docs_only=yes\n")
    w3.put("briefs/docs-ws1-r1.md", "# Docs fix\n")
    r = w3.step()
    check("NEEDS_DECISION beside a docs brief → the writer, decision logged",
          r.code == 0 and r.kinds() == ["teamlead:writer"]
          and "reword the README row" in w3.read("decisions-log.md"), r.detail())


def case_docs_only_routes_to_writer(tmp: Path) -> None:
    w = World(tmp)
    w.pin_base()
    w.finished_round(1, 1, "NEEDS_REWORK")
    (w.run / "briefs" / "impl-ws1-r2.md").unlink()
    w.put("triage-r1.md", "# Triage — round 1\n\nVERDICT: NEEDS_REWORK rows=2 "
          "docs_only=yes decisions=0\n")
    w.put("briefs/docs-ws1-r1.md", "# Docs fix — fix two README rows\n")
    r = w.step()
    writers = r.prompts("teamlead:writer")
    ok = (r.code == 0 and r.kinds() == ["teamlead:writer"]
          and "briefs/docs-ws1-r1.md" in writers[0]
          and f"{w.run}/docs-fix-ws1-r1.md" in writers[0]
          and "docs-fix:" in writers[0] and "DOCS_FIXED" in writers[0]
          and not list((w.run / "briefs").glob("review-*")))
    check("docs_only=yes → one writer spawn, no implementer, no re-review", ok,
          r.detail())

    fix = w.commit("docs-fix: README rows", "README.md")
    w.put("docs-fix-ws1-r1.md", f"# Docs fix\n\nDOCS_FIXED rows=2 commit={fix}\n")
    r = w.step()
    check("the writer's commit is checked, then the next phase is the Codex gate",
          r.code == 0 and any("review_package.py" in c for c in r.commands())
          and not r.kinds(), r.detail())

    w2 = World(tmp / "bad")
    w2.pin_base()
    w2.finished_round(1, 1, "NEEDS_REWORK")
    (w2.run / "briefs" / "impl-ws1-r2.md").unlink()
    w2.put("triage-r1.md", "# Triage\n\nVERDICT: NEEDS_REWORK docs_only=yes\n")
    w2.put("briefs/docs-ws1-r1.md", "# Docs fix\n")
    wrong = w2.commit("tweak code", "app.py")
    w2.put("docs-fix-ws1-r1.md", f"DOCS_FIXED rows=1 commit={wrong}\n")
    r = w2.step()
    check("a writer commit without the docs-fix: subject is refused → halt",
          r.code == 1 and "halt:" in r.out and not r.commands(), r.detail())



def docs_round(w: "World") -> None:
    w.pin_base()
    w.finished_round(1, 1, "NEEDS_REWORK")
    (w.run / "briefs" / "impl-ws1-r2.md").unlink()
    w.put("triage-r1.md", "# Triage\n\nVERDICT: NEEDS_REWORK docs_only=yes\n")
    w.put("briefs/docs-ws1-r1.md", "# Docs fix — `$RUN/pr-body.md:3` only\n")


def case_docs_fix_commit_none(tmp: Path) -> None:
    w = World(tmp / "ok")
    docs_round(w)
    r = w.step()
    check("a docs round → the writer, told commit=none fits run-dir targets",
          r.kinds() == ["teamlead:writer"]
          and "commit=none" in r.prompts("teamlead:writer")[0], r.detail())
    w.put("pr-body.md", "fixed summary\n")
    w.put("docs-fix-ws1-r1.md", "Repository untouched.\n\n"
          "DOCS_FIXED rows=1 commit=none\n")
    r = w.step()
    check("commit=none at the dispatch HEAD with a clean tree → the Codex gate",
          r.code == 0 and any("review_package.py" in c for c in r.commands())
          and "halt:" not in r.out, r.detail())
    w.commit("coordinator-fix: later work", "app.py")
    w.codex_review(1)
    r = w.step()
    check("…and stays accepted after a later commit moves HEAD",
          r.code == 0 and "halt:" not in r.out, r.detail())

    w2 = World(tmp / "moved")
    docs_round(w2)
    w2.step()
    w2.commit("tweak code", "app.py")
    w2.put("docs-fix-ws1-r1.md", "DOCS_FIXED rows=1 commit=none\n")
    r = w2.step()
    check("commit=none after HEAD moved since the dispatch → halt",
          r.code == 1 and "HEAD moved" in r.out and not r.commands(), r.detail())

    w3 = World(tmp / "dirty")
    docs_round(w3)
    w3.step()
    (w3.repo / "app.py").write_text("x = 1\n")
    w3.put("docs-fix-ws1-r1.md", "DOCS_FIXED rows=1 commit=none\n")
    r = w3.step()
    check("commit=none with an uncommitted repo edit → halt",
          r.code == 1 and "uncommitted" in r.out and not r.commands(), r.detail())

    w4 = World(tmp / "undispatched")
    docs_round(w4)
    w4.put("docs-fix-ws1-r1.md", "DOCS_FIXED rows=1 commit=none\n")
    r = w4.step()
    check("commit=none for a writer next.py never dispatched → halt",
          r.code == 1 and "did not dispatch" in r.out, r.detail())

    w5 = World(tmp / "rewritten")
    docs_round(w5)
    w5.step()
    w5.put("docs-fix-ws1-r1.md", "DOCS_FIXED rows=1 commit=none\n")
    w5.step()
    w5.codex_review(1)
    w5.step()
    w5.gate_triage(1, "NEEDS_REWORK", "docs_only=yes")
    w5.put("briefs/docs-ws1-r1.md", "# Docs fix — gate row, `$RUN/pr-body.md`\n")
    r = w5.step()
    check("a gate rewrites an accepted commit=none round's brief → a new writer, "
          "not a halt", r.code == 0 and r.kinds() == ["teamlead:writer"],
          r.detail())
    r = w5.step(timeout=1)
    check("…and the old report does not satisfy the wait: no duplicate writer",
          r.code == 3 and "docs-fix-ws1-r1.md" in r.out and not r.kinds(),
          r.detail())


def case_docs_writers_run_one_at_a_time(tmp: Path) -> None:
    w = World(tmp, streams=2)
    w.pin_base()
    for ws in (1, 2):
        w.finished_round(ws, 1, "NEEDS_REWORK")
        (w.run / "briefs" / f"impl-ws{ws}-r2.md").unlink()
        w.put(f"briefs/docs-ws{ws}-r1.md", f"# Docs fix WS-{ws}\n")
    r = w.step()
    check("two docs rounds → one writer at a time, so a sibling's docs-fix: commit "
          "cannot move HEAD under a commit=none writer",
          r.code == 0 and r.kinds() == ["teamlead:writer"]
          and "WS-1." in r.prompts("teamlead:writer")[0], r.detail())
    fix = w.commit("docs-fix: WS-1 rows", "README.md")
    w.put("docs-fix-ws1-r1.md", f"DOCS_FIXED rows=1 commit={fix}\n")
    r = w.step()
    check("…then the second writer, dispatched at the new HEAD",
          r.kinds() == ["teamlead:writer"]
          and "WS-2." in r.prompts("teamlead:writer")[0], r.detail())
    w.put("docs-fix-ws2-r1.md", "DOCS_FIXED rows=1 commit=none\n")
    r = w.step()
    check("…whose commit=none is accepted → the Codex gate",
          r.code == 0 and any("review_package.py" in c for c in r.commands())
          and "halt:" not in r.out, r.detail())


def case_gate_docs_writers_run_one_at_a_time(tmp: Path) -> None:
    w = World(tmp, streams=2)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK", "docs_only=yes")
    for ws in (1, 2):
        w.put(f"briefs/docs-ws{ws}-r1.md", f"# Docs fix WS-{ws}\n")
    r = w.step()
    heads = json.loads(w.read("next-state.json")).get("docsFixHeads", {})
    check("two gate docs briefs → one writer, and only its HEAD is recorded",
          r.kinds() == ["teamlead:writer"]
          and "WS-1." in r.prompts("teamlead:writer")[0]
          and list(heads) == [k for k in heads if k.startswith("docs-ws1-")]
          and len(heads) == 1, r.detail())
    fix = w.commit("docs-fix: WS-1 gate rows", "README.md")
    w.put("docs-fix-ws1-r1.md", f"DOCS_FIXED rows=1 commit={fix}\n")
    r = w.step()
    check("…then WS-2's writer at the new HEAD", r.kinds() == ["teamlead:writer"]
          and "WS-2." in r.prompts("teamlead:writer")[0], r.detail())
    w.put("docs-fix-ws2-r1.md", "DOCS_FIXED rows=1 commit=none\n")
    r = w.step()
    gates = json.loads(w.read("next-state.json")).get("gates", {})
    check("…whose commit=none is accepted → gate 2",
          r.code == 0 and "halt:" not in r.out and "2" in gates
          and gates["2"].get("head") == fix, r.detail())


def case_gate_docs_fix_commit_none_reruns_the_gate(tmp: Path) -> None:
    w = World(tmp)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK", "docs_only=yes")
    w.put("briefs/docs-ws1-r1.md", "# Docs fix — `$RUN/pr-body.md` only\n")
    r = w.step()
    check("a gate docs brief → the writer", r.kinds() == ["teamlead:writer"],
          r.detail())
    head = w.head()
    w.put("docs-fix-ws1-r1.md", "DOCS_FIXED rows=1 commit=none\n")
    r = w.step()
    gates = json.loads(w.read("next-state.json")).get("gates", {})
    check("a gate commit=none fix → a fresh gate 2 at the same HEAD, no close",
          r.code == 0 and any("review_package.py" in c for c in r.commands())
          and "final-report.md" not in r.out and "2" in gates
          and gates["2"].get("head") == head, r.detail())

    w.codex_review(2)
    w.step()
    w.gate_triage(2, "NEEDS_REWORK", "docs_only=yes")
    w.put("briefs/docs-ws1-r1.md", "# Docs fix — `$RUN/pr-body.md` again\n")
    r = w.step()
    check("gate 2 rewrites the brief → a new writer", r.kinds() == ["teamlead:writer"],
          r.detail())
    r = w.step("--retry-gate")
    check("a retry is refused while that writer is out", r.code == 1, r.detail())
    r = w.step(timeout=1)
    check("the refused retry keeps the wait on the rewrite: no duplicate writer",
          r.code == 3 and "RETRY:" in r.out and not r.kinds(), r.detail())

# ------------------------------------------------------------------ the gate

def case_approved_routes_to_codex_gate(tmp: Path) -> None:
    w = World(tmp / "codex", streams=2)
    all_approved(w)
    r = w.step()
    cmds = r.commands()
    pkg = (f"python3 {PLUGIN}/scripts/review_package.py {w.run} --final-gate "
           f"--verification-base {w.base} "
           f"--out {w.pkg}")
    runner = (f"python3 {PLUGIN}/scripts/run_codex_review.py {w.pkg}/PROMPT.md "
              "--artifact-stem codex-gate")
    ok = (r.code == 0 and pkg in cmds and runner in cmds
          and cmds.index(pkg) < cmds.index(runner)
          and f"run-background: {runner}" in r.out and not r.kinds())
    check("every stream approved → the package and background runner for the "
          "whole diff", ok, r.detail())
    r = w.step(timeout=1)
    check("the Codex run is awaited, not assumed", r.code == 3 and "RETRY:" in r.out,
          r.detail())
    w.attempt("started")
    r = w.step(timeout=1)
    check("a started, unfinished run is still awaited", r.code == 3, r.detail())

    w.attempt("failed: no saved Codex login")
    r = w.step()
    p = (r.prompts("teamlead:code-reviewer") or [""])[0]
    ok = (r.code == 0 and f"PROMPT.md: {w.pkg}/PROMPT.md" in p
          and f"Repo: {w.repo}" in p
          and f"Answer: {w.pkg}/opus-review-r1.md" in p
          and "Codex could not run (no saved Codex login), so this is the only "
          "review of this change." in p)
    check("a recorded Codex failure → the teamlead:code-reviewer fallback", ok,
          r.detail())

    (w.pkg / "opus-review-r1.md").write_text(
        "| # | finding |\nVerification: COMPLETE\n")
    r = w.step()
    gate = (r.prompts("teamlead:triage") or [""])[0]
    check("the fallback's review in → the gate triage",
          f"{w.run}/triage-gate-r1.md" in gate and "opus-review-r1.md" in gate,
          r.detail())

    w2 = World(tmp / "off", opusCodeReview="off")
    all_approved(w2)
    w2.step()
    w2.attempt("failed: no saved Codex login")
    r = w2.step()
    check("opusCodeReview=off: a Codex failure halts instead of falling back",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())

    w3 = World(tmp / "skipped", codexCodeReview="off")
    all_approved(w3)
    r = w3.step()
    check("codexCodeReview=off skips the gate and closes",
          r.code == 0 and not r.commands() and "final-report.md" in r.out,
          r.detail())

    w4 = World(tmp / "done")
    all_approved(w4)
    w4.step()
    w4.codex_review(1)
    r = w4.step()
    gate = (r.prompts("teamlead:triage") or [""])[0]
    check("Codex's review in → the gate triage, which writes the rework briefs",
          f"{w4.pkg}/codex-gate-r1.md" in gate
          and f"{w4.run}/triage-gate-r1.md" in gate
          and "briefs/impl-ws1-r2.md" in gate, r.detail())


def gate_loop(tmp: Path, fallback: bool) -> None:
    label = "opus fallback" if fallback else "codex"
    w = World(tmp)
    all_approved(w)
    r = w.step()
    check(f"[{label}] gate 1 starts", any("review_package.py" in c
                                          for c in r.commands()), r.detail())

    def review(k: int) -> None:
        if fallback:
            w.attempt("failed: codex is down")
            (w.pkg / f"opus-review-r{k}.md").write_text(
                "| # | finding |\nVerification: COMPLETE\n")
        else:
            w.codex_review(k)

    review(1)
    w.step()  # the gate triage spawn
    w.gate_triage(1, "NEEDS_REWORK")
    w.rework_brief(1, 2)
    r = w.step()
    check(f"[{label}] a blocking gate triage → the round-2 implementer",
          r.kinds() == ["teamlead:implementer"]
          and "briefs/impl-ws1-r2.md" in r.spawns()[0][1], r.detail())

    red, green = w.commit("tests: gate fix red"), w.commit("gate fix")
    w.report(1, 2, [red, green], reds=[red])
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    check(f"[{label}] its report → a verifier with the mutation gate",
          "mutate.py" in p and f"--commits {red} {green}" in p
          and f"{w.run}/verifier-r2.md" in p and not r.commands(), r.detail())

    w.verifier(1, 2)
    w.mutation(1, 2)
    r = w.step()
    cmds = r.commands()
    ok = (r.code == 0 and any("review_package.py" in c for c in cmds)
          and not r.kinds() and not list((w.run / "briefs").glob("review-r2*")))
    check(f"[{label}] a passing verifier → a FRESH gate at the new HEAD, with no "
          "stream reviewers or triage in between", ok, r.detail())
    check(f"[{label}] no close before a clean gate", "final-report" not in r.out,
          r.detail())

    review(2)
    w.step()
    w.gate_triage(2, "APPROVED_WITH_NOTES")
    r = w.step()
    check(f"[{label}] a clean gate triage at that HEAD closes the run",
          r.code == 0 and "final-report.md" in r.out
          and not any("review_package.py" in c for c in r.commands()),
          r.detail())


def case_gate_loops_until_clean(tmp: Path) -> None:
    gate_loop(tmp / "codex", fallback=False)
    gate_loop(tmp / "opus", fallback=True)


def case_gate_triage_is_stale_after_new_commits(tmp: Path) -> None:
    w = World(tmp)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "APPROVED")
    w.commit("coordinator-fix: touch up")
    r = w.step()
    check("a gate approved at an older HEAD does not close past a new fix commit: "
          "the fix is verified first", r.kinds() == ["teamlead:verifier"]
          and "final-report" not in r.out, r.detail())


def case_gate_rework_shares_cap(tmp: Path) -> None:
    # Ordinary rework: round 3 may still ask for a round 4, round 4 may not ask
    # for a round 5.
    w = World(tmp / "ordinary", cap=3)
    w.pin_base()
    w.finished_round(1, 1, "NEEDS_REWORK")
    w.finished_round(1, 2, "NEEDS_REWORK")
    w.finished_round(1, 3, "NEEDS_REWORK")
    (w.run / "briefs" / "impl-ws1-r4.md").unlink()
    r = w.step()
    check("cap 3, NEEDS_REWORK after round 3 → triage is re-dispatched for round 4",
          r.code == 0 and r.kinds() == ["teamlead:triage"]
          and "briefs/impl-ws1-r4.md" in r.spawns()[0][1], r.detail())
    w.rework_brief(1, 4)
    w.finished_round(1, 4, "NEEDS_REWORK")
    (w.run / "briefs" / "impl-ws1-r5.md").unlink()
    r = w.step()
    check("…and a NEEDS_REWORK after round 4 halts for the user, no round 5",
          r.code == 1 and "halt:" in r.out and "cap" in r.out and not r.kinds(),
          r.detail())

    # Gate rework: same two edges.
    w = World(tmp / "gate", cap=3)
    w.pin_base()
    for rnd in (1, 2, 3):
        w.finished_round(1, rnd, "NEEDS_REWORK" if rnd < 3 else "APPROVED")
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK")
    w.rework_brief(1, 4)
    r = w.step()
    check("cap 3, a gate NEEDS_REWORK after round 3 still spawns round 4",
          r.kinds() == ["teamlead:implementer"]
          and "briefs/impl-ws1-r4.md" in r.spawns()[0][1], r.detail())
    w.gate_round(1, 4)
    w.step()
    w.codex_review(2)
    w.step()
    w.gate_triage(2, "NEEDS_REWORK")
    w.rework_brief(1, 5)
    r = w.step()
    check("…and a gate NEEDS_REWORK after round 4 halts instead of spawning round 5",
          r.code == 1 and "halt:" in r.out and "cap" in r.out and not r.kinds(),
          r.detail())

    # A gate NEEDS_REWORK after round 4 that wrote no brief: the re-dispatch of
    # that triage is where the cap has to stop it, before any brief is asked for.
    w = World(tmp / "gate-redo", cap=3)
    w.pin_base()
    for rnd in (1, 2, 3):
        w.finished_round(1, rnd, "NEEDS_REWORK" if rnd < 3 else "APPROVED")
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK")
    w.rework_brief(1, 4)
    w.step()
    w.gate_round(1, 4)
    w.step()
    w.codex_review(2)
    w.step()
    w.gate_triage(2, "NEEDS_REWORK")
    r = w.step()
    check("a gate NEEDS_REWORK after round 4 with no brief halts at the cap, "
          "without re-dispatching the triage",
          r.code == 1 and "halt:" in r.out and "cap" in r.out
          and "teamlead:triage" not in r.kinds(), r.detail())

    # One count: ordinary rework r1 -> r2, then gate reworks r2 -> r3 -> r4 use it up.
    w = World(tmp / "shared", cap=3)
    w.pin_base()
    w.finished_round(1, 1, "NEEDS_REWORK")
    w.finished_round(1, 2, "APPROVED")
    for k, rnd in ((1, 3), (2, 4)):
        w.step()
        w.codex_review(k)
        w.step()
        w.gate_triage(k, "NEEDS_REWORK")
        w.rework_brief(1, rnd)
        r = w.step()
        check(f"shared count: gate {k} rework to round {rnd} is still allowed",
              r.kinds() == ["teamlead:implementer"], r.detail())
        w.gate_round(1, rnd)
    w.step()
    w.codex_review(3)
    w.step()
    w.gate_triage(3, "NEEDS_REWORK")
    w.rework_brief(1, 5)
    r = w.step()
    check("shared count: ordinary + two gate reworks use the cap up → halt",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())

    # A verifier FAIL is a rework too.
    w = World(tmp / "verifier", cap=3)
    w.pin_base()
    for rnd in (1, 2, 3):
        w.finished_round(1, rnd, "NEEDS_REWORK")
    w.report(1, 4, [w.commit("round 4")])
    w.verifier(1, 4, "FAIL")
    w.mutation(1, 4, ok=False)
    r = w.step()
    check("a verifier FAIL after round 4 hits the same cap → halt",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())
    check("…naming the cap, with no round-5 brief written for the implementer",
          "cap" in r.out and "teamlead:implementer" not in r.kinds()
          and not (w.run / "briefs" / "impl-ws1-r5.md").exists(), r.detail())


def gate_reworks(w: World, first: int, last: int) -> list[Result]:
    """Gates `first`..`last` each ask for code rework; the step after each triage.

    The rework of every gate but the last is finished too.
    """
    out = []
    for k in range(first, last + 1):
        w.step()
        w.codex_review(k)
        w.step()
        w.gate_triage(k, "NEEDS_REWORK")
        w.rework_brief(1, k + 1)
        out.append(w.step())
        if k < last:
            w.gate_round(1, k + 1)
    return out


def case_every_fourth_gate_is_replanned_once(tmp: Path) -> None:
    w = World(tmp / "loop", cap=75)
    all_approved(w)
    steps = gate_reworks(w, 1, 4)
    check("gates 1-3 go straight to the implementer, gate 4 to the planner",
          [r.kinds() for r in steps] == [["teamlead:implementer"]] * 3
          + [["teamlead:planner"]]
          and "Gate re-plan mode" in steps[3].spawns()[0][1]
          and "gate-replan-r4.md" in steps[3].out, steps[3].detail())
    r = w.step("--redo")
    check("a resume before the re-plan is written asks for it again",
          r.kinds() == ["teamlead:planner"], r.detail())
    w.put("gate-replan-r4.md", "# Causes\n\nSCOPE_CHANGE: no\n")
    r = w.step()
    check("the written re-plan leads to the implementer, in the same round 5",
          r.kinds() == ["teamlead:implementer"]
          and "briefs/impl-ws1-r5.md" in r.spawns()[0][1], r.detail())
    w.gate_round(1, 5)
    steps = gate_reworks(w, 5, 8)
    check("gates 5-7 are not re-planned, gate 8 is",
          [r.kinds() for r in steps] == [["teamlead:implementer"]] * 3
          + [["teamlead:planner"]], steps[-1].detail())


def case_a_replan_asks_only_about_agreed_scope(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    w.put("gate-replan-r4.md", "# Causes\n\nwhich one?\n")
    r = w.step()
    check("a re-plan without its routing line halts",
          r.code == 1 and "SCOPE_CHANGE" in r.out and not r.kinds(), r.detail())
    replan = w.put("gate-replan-r4.md", "Drop X?\n\nSCOPE_CHANGE: yes\n")
    r = w.step()
    check("a scope change halts for the user and dispatches nobody",
          r.code == 1 and "replan 4:" in r.out and not r.kinds(), r.detail())
    w.put("questions.md", w.read("questions.md") + "\n## Answers\nreplan 4: drop X\n")
    r = w.step()
    check("the answer goes back to the planner, not to the implementer",
          r.kinds() == ["teamlead:planner"]
          and "including `replan 4:`" in r.spawns()[0][1]
          and f"the question in {w.run}/gate-replan-r4.md" in r.spawns()[0][1],
          r.detail())
    replan.write_text("Drop Y too?\n\nSCOPE_CHANGE: yes\n")
    r = w.step()
    check("a second question is not taken as answered by the first answer",
          r.code == 1 and "replan 4:" in r.out and not r.kinds(), r.detail())
    w.put("questions.md", w.read("questions.md") + "replan 4: drop Y too\n")
    w.put("report-history/gate-r3-redo-1/triage-gate-r3.md", "```decision-records\n"
          '[{"id": "keep-x", "revision": 1, "action": "fix", "reason": "agreed", '
          '"evidence": "spec"}]\n```\n')
    r = w.step()
    check("...the second answer goes back to the planner, with every live decision",
          r.kinds() == ["teamlead:planner"]
          and f"Current decisions: {w.run}/current-decisions.md" in r.out
          and "keep-x r1: fix" in w.read("current-decisions.md"), r.detail())
    replan.write_text("Dropped both.\n\nSCOPE_CHANGE: no\n")
    r = w.step()
    check("the settled re-plan continues to the implementer, who gets both answers",
          r.kinds() == ["teamlead:implementer"]
          and "- replan 4: drop X\n- replan 4: drop Y too\n"
          in w.read("briefs/current-ws1-r5.md"), r.detail())


def case_a_stray_commit_skips_no_replan(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    w.commit("coordinator-fix: a typo")
    r = w.step("--redo")
    check("a commit after the triage does not count as the rework",
          r.kinds() == ["teamlead:planner"], r.detail())
    w.put("gate-replan-r4.md", "Drop X?\n\nSCOPE_CHANGE: yes\n")
    w.commit("coordinator-fix: another typo")
    r = w.step()
    check("nor does it answer the scope question",
          r.code == 1 and "replan 4:" in r.out and not r.kinds(), r.detail())
    events = json.loads(w.read("metrics.json") or "{}").get("events", [])
    check("a rework nobody was sent to code is not counted as one",
          not any(e["id"] == "ws1-r5" for e in events), str(events)[-400:])


def case_a_half_done_sibling_needs_no_replan(tmp: Path) -> None:
    w = World(tmp, streams=2, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    names = w.step("--redo").spawns()[0][1]
    check("the planner is told the pending brief and the one it may add",
          f"rewrite: {w.run}/briefs/impl-ws1-r5.md." in names
          and f"WS-2: {w.run}/briefs/impl-ws2-r2.md" in names, names)
    w.rework_brief(2, 2)
    w.report(2, 2, [w.commit("round 2 of WS-2")])
    r = w.step("--redo")
    check("once one stream coded its rework, the other is not sent back to planning",
          r.kinds() == ["teamlead:implementer"], r.detail())


def case_a_decision_that_needs_code_is_replanned(tmp: Path) -> None:
    for name, brief, kinds in (
            ("a code brief", "impl-ws1-r5.md", ["teamlead:planner"]),
            ("a docs brief", "docs-ws1-r4.md", ["teamlead:writer"]),
            ("no brief", "", [])):
        w = World(tmp / name.replace(" ", "-"), cap=75)
        all_approved(w)
        gate_reworks(w, 1, 3)
        w.gate_round(1, 4)
        w.step()
        w.codex_review(4)
        w.step()
        w.gate_triage(4, "NEEDS_DECISION")
        if brief:
            w.put(f"briefs/{brief}", "# the recommended choice\n")
        r = w.step()
        gap = run_state.replan_gap(run_state.Run(w.run))
        check(f"gate 4 NEEDS_DECISION with {name} → {kinds or 'close'}",
              r.kinds() == kinds and bool(gap) == (kinds == ["teamlead:planner"]),
              f"{gap} {r.detail()}")


def case_a_retry_restores_the_triage_of_an_unfinished_redo(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK", "## Notes for the user\n\n- keep me\n")
    w.step()
    r = w.step("--retry-gate")
    check("retrying past an unfinished redo keeps the triage it had moved away",
          "Codex gate 2" in r.out and "keep me" in w.read("triage-gate-r1.md"),
          r.detail())


def case_no_gate_retry_over_unverified_rework(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 3)
    w.report(1, 4, [w.commit("round 4")])
    r = w.step("--retry-gate")
    check("a gate is not retried over rework nobody verified",
          r.code == 1 and "has not passed verification" in r.out, r.detail())
    w.verifier(1, 4, "FAIL")
    w.mutation(1, 4)
    r = w.step("--retry-gate")
    check("nor over rework that failed verification",
          r.code == 1 and "has not passed verification" in r.out, r.detail())
    w.verifier(1, 4)
    w.put("mutation-r4.md", "cut off\n")
    r = w.step("--retry-gate")
    check("nor without a mutation result",
          r.code == 1 and "has not passed verification" in r.out, r.detail())
    w.mutation(1, 4)
    r = w.step("--retry-gate")
    check("once verified it is", "Codex gate 4" in r.out, r.detail())
    w.codex_review(4)
    w.step()
    w.gate_triage(4, "NEEDS_REWORK")
    w.rework_brief(1, 5)
    r = w.step()
    check("...and that gate's rework is re-planned",
          r.kinds() == ["teamlead:planner"], r.detail())


def case_a_refused_retry_forgets_no_running_implementer(tmp: Path) -> None:
    w = World(tmp, streams=2, cap=75)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.rework_brief(1, 2)
    w.rework_brief(2, 2)
    w.gate_triage(1, "NEEDS_REWORK")
    r = w.step()
    both = r.kinds() == ["teamlead:implementer"] * 2
    w.report(1, 2, [w.commit("round 2 of WS-1")])
    r = w.step("--retry-gate")
    check("a retry is refused while a sibling is still coding",
          both and r.code == 1 and "Cannot retry gate" in r.out, r.detail())
    r = w.step(timeout=1)
    check("...and the next call still waits for that sibling",
          not r.kinds() and "implementer-ws2-r2.md" in r.out, r.detail())


def case_an_answer_can_leave_nothing_to_code(tmp: Path) -> None:
    question, settled = "Drop X?\n\nSCOPE_CHANGE: yes\n", "None.\n\nSCOPE_CHANGE: no\n"
    for verdict in ("NEEDS_REWORK", "NEEDS_DECISION"):
        w = World(tmp / verdict, cap=75)
        all_approved(w)
        gate_reworks(w, 1, 4)
        w.gate_triage(4, verdict)
        w.put("gate-replan-r4.md", question)
        w.put("questions.md", w.read("questions.md")
              + "\n## Answers\nreplan 4: X is dropped\n")
        w.step()
        (w.run / "briefs" / "impl-ws1-r5.md").unlink()
        r = w.step("--redo")
        check(f"{verdict}: a planner that died after deleting the brief runs again",
              r.kinds() == ["teamlead:planner"] and "none left" in r.out, r.detail())
        r = w.step("--retry-gate")
        check(f"{verdict}: --retry-gate does not skip that planner",
              "Codex gate 5" not in r.out, r.detail())
        w.put("gate-replan-r4.md", "Half a rep")
        r = w.step("--redo")
        check(f"{verdict}: nor does a report without its line lead to the next gate",
              "Codex gate 5" not in r.out and "SCOPE_CHANGE" in r.out, r.detail())
        w.put("gate-replan-r4.md", settled)
        r = w.step()
        check(f"{verdict}: an answer that settles every finding leads to the next gate",
              not r.kinds() and "Codex gate 5" in r.out, r.detail())
        w.codex_review(5)
        r = w.step()
        check("...whose triage follows as usual and hears of the answer",
              r.kinds() == ["teamlead:triage"] and "Gate: 5." in r.out
              and "`replan 4:`" in r.out, r.detail())
        w.gate_triage(5, "NEEDS_REWORK")
        w.rework_brief(1, 5)
        r = w.step()
        view = w.read("briefs/current-ws1-r5.md")
        check("...and the next rework of that stream still carries it",
              r.kinds() == ["teamlead:implementer"]
              and "- replan 4: X is dropped" in view, r.detail() + view)

        w = World(tmp / f"{verdict}-unanswered", cap=75)
        all_approved(w)
        gate_reworks(w, 1, 4)
        w.gate_triage(4, verdict)
        (w.run / "briefs" / "impl-ws1-r5.md").unlink()
        w.put("gate-replan-r4.md", settled)
        r = w.step()
        check(f"{verdict}: a planner that loses the briefs without an answer skips "
              "nothing", r.kinds() == ["teamlead:triage"] and "gate 4" in r.out,
              r.detail())
        moved = next((w.run / "report-history").glob("gate-r4-redo-*"))
        (moved / "gate-replan-r4.md").rename(w.run / "gate-replan-r4.md")
        r = w.step("--redo")
        check(f"{verdict}: a redo that died before moving the re-plan is resumed",
              r.kinds() == ["teamlead:triage"] and "gate 4" in r.out
              and not (w.run / "gate-replan-r4.md").exists(), r.detail())
        w.gate_triage(4, verdict)
        w.rework_brief(1, 5)
        r = w.step()
        check("...and the brief triage writes again gets its own re-plan",
              r.kinds() == ["teamlead:planner"], r.detail())


def case_an_interrupted_state_write_keeps_the_scope_question(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    w.put("gate-replan-r4.md", "Drop X?\n\nSCOPE_CHANGE: yes\n")
    router = next_step.Router(w.run, argparse.Namespace())
    whole = Path.write_text

    def dies(path: Path, text: str) -> int:
        whole(path, text[:len(text) // 2])
        raise KeyboardInterrupt

    Path.write_text = dies
    try:
        router.save_state()
    except KeyboardInterrupt:
        pass
    finally:
        Path.write_text = whole
    r = w.step("--redo")
    check("a state write cut off halfway does not release the rework",
          not r.kinds() and "replan 4:" in r.out, r.detail())


def case_a_workstream_can_hand_all_its_findings_over(tmp: Path) -> None:
    w = World(tmp, streams=2, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    w.rework_brief(2, 2)
    (w.run / "briefs" / "impl-ws1-r5.md").unlink()
    w.put("gate-replan-r4.md", "All in WS-2 now.\n\nSCOPE_CHANGE: no\n")
    r = w.step()
    check("only the workstream that received the findings is coded",
          r.kinds() == ["teamlead:implementer"] and "impl-ws2-r2" in r.out, r.detail())
    w.gate_round(2, 2)
    r = w.step()
    check("...and the next gate follows", "Codex gate 5" in r.out, r.detail())


def case_a_failed_verification_is_no_gate_rework(tmp: Path) -> None:
    # Gate 1 without its triage; gate 4 with a decision that needs no code.
    for gate in (1, 4):
        w = World(tmp / str(gate), cap=75)
        all_approved(w)
        rnd = 1
        if gate == 4:
            gate_reworks(w, 1, 3)
            w.gate_round(1, 4)
            rnd = 4
        w.step()
        if gate == 4:
            w.codex_review(4)
            w.step()
            w.gate_triage(4, "NEEDS_DECISION", "recommended: keep half-up")
        else:  # an adaptive run has no stream triage, so its verifier decides
            (w.run / "triage-r1.md").unlink()
        w.verifier(1, rnd, "FAIL")
        for _ in range(2):
            r = w.step("--redo")
            check(f"gate {gate}: a brief next.py wrote goes to its implementer",
                  r.kinds() == ["teamlead:implementer"]
                  and (w.run / "briefs" / f"impl-ws1-r{rnd + 1}.md").exists(),
                  r.detail())
        check(f"gate {gate}: and the spawn gate lets that implementer start",
              run_state.replan_gap(run_state.Run(w.run)) is None, "")
        w.gate_round(1, rnd + 1)
        r = w.step()
        # Standard mode reviews gate 1's fixture as a stream round first.
        check(f"gate {gate}: once it is verified, its review follows",
              ("reviewers — WS-1 round 2" if gate == 1 else "Codex gate 5") in r.out,
              r.detail())


def case_stream_rework_outlives_a_missing_gate_triage(tmp: Path) -> None:
    agents = {"impl": "teamlead:implementer", "docs": "teamlead:writer"}
    for n, (kind, said) in enumerate(
            (kind, said) for kind in agents for said in (
                "NEEDS_REWORK", "NEEDS_REWORK — fix the tests", "NEEDS_DECISION")):
        agent = agents[kind]
        w = World(tmp / str(n), cap=75)
        all_approved(w)
        w.step()
        (w.run / "triage-r1.md").unlink()
        w.verifier(1, 1, "FAIL")
        w.step("--redo")
        w.gate_round(1, 2)
        w.step()
        w.reviews(1, 2)
        w.triage(1, 2, said)
        name = "impl-ws1-r3.md" if kind == "impl" else "docs-ws1-r2.md"
        w.put(f"briefs/{name}", "# rework\n")
        for _ in range(2):
            r = w.step("--redo")
            check(f"a stream's {said}: its {kind} brief is worked on, not archived",
                  r.kinds() == [agent] and (w.run / "briefs" / name).exists(),
                  r.detail())
        if kind == "impl":
            check("...and the spawn gate lets its implementer start",
                  run_state.replan_gap(run_state.Run(w.run)) is None, "")


def case_a_gate_brief_after_an_older_stream_decision_is_the_gates(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    w.triage(1, 1, "NEEDS_DECISION", "recommended: keep half-up")
    w.step()
    w.codex_review(1)
    w.step()
    w.rework_brief(1, 2)
    r = w.step("--redo")
    check("a dead gate triage's brief is not taken for an older stream decision's",
          r.kinds() == ["teamlead:triage"]
          and not (w.run / "briefs" / "impl-ws1-r2.md").exists(), r.detail())


def case_a_docs_only_gate_is_not_replanned_for_a_failed_verification(
        tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 3)
    w.gate_round(1, 4)
    w.step()
    w.codex_review(4)
    w.step()
    w.gate_triage(4, "NEEDS_REWORK")
    w.put("briefs/docs-ws1-r4.md", "# docs\n")
    w.verifier(1, 4, "FAIL")
    r = w.step("--redo")
    check("docs-only gate 4: the failed verification goes to its implementer",
          r.kinds() == ["teamlead:implementer"]
          and run_state.replan_gap(run_state.Run(w.run)) is None, r.detail())


def case_verifier_rework_does_not_stand_in_for_the_gates(tmp: Path) -> None:
    for name in ("triaged", "interrupted"):
        w = World(tmp / name, cap=75)
        all_approved(w)
        gate_reworks(w, 1, 3)
        w.gate_round(1, 4)
        w.step()
        w.codex_review(4)
        w.step()
        w.verifier(1, 4, "FAIL")
        w.step("--redo")
        w.gate_round(1, 5)
        # A finding may quote the words that open next.py's own briefs.
        w.put("briefs/impl-ws1-r6.md", "# rework — round 6\n\n> Rework after the "
              "verification gate of round 4. Written by next.py; follow\n")
        if name == "triaged":
            w.gate_triage(4, "NEEDS_REWORK")
        r = w.step("--redo")
        want = "teamlead:planner" if name == "triaged" else "teamlead:triage"
        check(f"{name} gate 4 after a coded verifier rework: {want} comes first",
              r.kinds() == [want], r.detail())
        check(f"{name}: and the spawn gate still holds the implementer",
              run_state.replan_gap(run_state.Run(w.run)) is not None, "")


def case_a_blank_rework_cause_is_still_dispatched(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    brief = w.run / "briefs" / "impl-ws1-r5.md"
    brief.write_text(brief.read_text() + "\nrework cause:   \n")
    w.put("gate-replan-r4.md", "Causes.\n\nSCOPE_CHANGE: no\n")
    r = w.step()
    sent = json.loads(w.read("next-state.json")).get("dispatch", {})
    check("a rework brief with a blank cause is dispatched and remembered",
          r.kinds() == ["teamlead:implementer"] and "Traceback" not in r.detail()
          and any("implementer-ws1-r5" in p for p in sent.get("expects", [])),
          r.detail())


def case_a_brief_the_planner_added_is_coded_too(tmp: Path) -> None:
    w = World(tmp, streams=2, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    w.step("--redo")
    w.rework_brief(2, 2)
    w.put("gate-replan-r4.md", "Causes.\n\nSCOPE_CHANGE: no\n")
    r = w.step()
    check("both the pending and the added brief go to implementers",
          r.kinds() == ["teamlead:implementer"] * 2, r.detail())
    w.gate_round(2, 2)
    r = w.step("--redo")
    check("one stream done, the other is still coded, without a second re-plan",
          r.kinds() == ["teamlead:implementer"], r.detail())
    w.gate_round(1, 5)
    r = w.step()
    check("both done, the next gate runs", "Codex gate 5" in r.out, r.detail())


def case_a_dead_gate_triage_reopens_no_docs_fix(tmp: Path) -> None:
    w = World(tmp, cap=1)
    all_approved(w)
    w.put("triage-r1.md", "VERDICT: NEEDS_REWORK\n")
    w.put("briefs/docs-ws1-r1.md", "# Docs fix\n")
    w.step()
    fix = w.commit("docs-fix: README row", "README.md")
    w.put("docs-fix-ws1-r1.md", f"DOCS_FIXED rows=1 commit={fix}\n")
    w.step()
    w.codex_review(1)
    w.step()
    w.put("briefs/docs-ws1-r1.md", "# Docs fix of a gate triage that died\n")
    r = w.step("--redo")
    check("a dead gate triage's docs brief is archived and only the gate triage "
          "reruns", r.kinds() == ["teamlead:triage"] and "gate 1" in r.out
          and not (w.run / "briefs" / "docs-ws1-r1.md").exists(), r.detail())


def case_the_replan_line_must_be_the_last(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    for name, text in (
            ("a quoted line", "SCOPE_CHANGE: no\n\nBut should X go?\n"),
            ("a hedged line", "SCOPE_CHANGE: no — pending confirmation\n"),
            ("an inline quotation", "Answer with:\n`SCOPE_CHANGE: no`\n"),
            ("a fenced line", "Done.\n\n```\nSCOPE_CHANGE: no\n```\n"),
            ("a line under a rule", "SCOPE_CHANGE: no\n***\n")):
        w.put("gate-replan-r4.md", text)
        r = w.step()
        check(f"{name} does not authorize the rework",
              r.code == 1 and "SCOPE_CHANGE" in r.out and not r.kinds(), r.detail())
    w.put("gate-replan-r4.md", "Done.\n\nSCOPE_CHANGE: no\n\n")
    r = w.step()
    check("a bare last line does", r.kinds() == ["teamlead:implementer"], r.detail())


def case_a_dead_gate_triage_is_rerun(tmp: Path) -> None:
    """Triage writes its briefs first, so a brief without a verdict is half a triage."""
    w = World(tmp, streams=2, cap=75)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.rework_brief(1, 2)
    r = w.step("--redo")
    prompt = (r.prompts("teamlead:triage") or [""])[0]
    check("a brief of an unfinished gate triage is not coded; the triage runs again",
          r.kinds() == ["teamlead:triage"]
          and "WS-1: briefs/impl-ws1-r2.md" in prompt
          and "WS-2: briefs/impl-ws2-r2.md" in prompt, r.detail())


def case_a_half_written_gate_triage_authorizes_nothing(tmp: Path) -> None:
    def interrupted(name: str) -> World:
        w = World(tmp / name, cap=75)
        all_approved(w)
        gate_reworks(w, 1, 3)
        w.gate_round(1, 4)
        w.step()
        w.codex_review(4)
        w.step()
        w.rework_brief(1, 5)
        return w

    def gap(w: World) -> str:
        return str(run_state.spawn_gap(run_state.Run(w.run), "implementer"))

    w = interrupted("partial")
    w.put("triage-gate-r4.md", "# Triage — gate 4\n\n| 1 | HIGH |\n")
    check("the spawn gate holds an implementer under a triage without a verdict",
          "triage unfinished" in gap(w), gap(w))
    r = w.step("--redo")
    check("a gate triage without a verdict halts before its brief is coded",
          r.code == 1 and "no valid `VERDICT:` line" in r.out and not r.kinds(),
          r.detail())
    for cut in ("VERDICT: NEEDS_RE\n", "status: pending\n", "status: APPROVED\n",
                "Verdict: APPROVED | APPROVED_WITH_NOTES | NEEDS_REWORK | STOP\n",
                "Verdict: NEEDS_REWORK\n\nVERDICT: APPROVED\n",
                "> Verdict: APPROVED\n", "Verdict: **APPROVED** | STOP\n",
                "Verdict:\nAPPROVED\n", "Verdict: APPROVED / NEEDS_REWORK\n",
                "Verdict: APPROVED or STOP\n", "Verdict: APPROVED |\n",
                "Verdict: APPROVED | NEEDS_RE\n", "Verdict: APPROVED2\n",
                "Verdict: APPROVED (or STOP)\n", "Verdict: APPROVED (or stop)\n",
                "Verdict: APPROVED (or _STOP_)\n",
                "Verdict: APPROVED (or __NEEDS_REWORK__)\n",
                "Verdict: APPROVED\nVERDICT: NEEDS_REWORK | STOP\n",
                "recommended: ship it\nVerdict: APPROVED\nVERDICT: NEEDS_REWORK\n"):
        w.put("triage-gate-r4.md", cut)
        r = w.step("--redo")
        check(f"{cut.strip()!r} is not a gate verdict",
              r.code == 1 and not r.kinds() and "triage unfinished" in gap(w)
              and "replace every `VERDICT:` line" in r.out, r.detail())
    check("an invalid gate triage logs no decision",
          "ship it" not in w.read("decisions-log.md"), w.read("decisions-log.md"))
    path = w.put("triage-gate-r4.md", "VERDICT: NEEDS_REWORK rows=1 "
                 "rework_brief=/tmp/stop-loop/briefs/impl-ws1-r5.md\n")
    check("a path in the metadata is no second verdict",
          run_state.triage_verdict(path) == "NEEDS_REWORK", path.read_text())
    w = interrupted("moved")
    reviewed = w.head()
    w.commit("coordinator: a note")
    check("the spawn gate holds an implementer when the triage file is missing",
          "triage unfinished" in gap(w), gap(w))
    r = w.step("--redo")
    check("a missing gate triage is rerun although HEAD moved, and told what was "
          "reviewed", r.kinds() == ["teamlead:triage"]
          and f"Reviewed HEAD: {reviewed}." in r.out, r.detail())
    w.rework_brief(1, 5)
    w.gate_triage(4, "NEEDS_REWORK")
    r = w.step()
    check("...and its rework is then re-planned", r.kinds() == ["teamlead:planner"],
          r.detail())


def case_a_rerun_gate_triage_starts_without_old_briefs(tmp: Path) -> None:
    w = World(tmp / "approved", streams=2, cap=75)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.rework_brief(1, 2)
    w.step("--redo")
    check("the brief of a dead gate triage is archived, not left to be coded",
          not (w.run / "briefs" / "impl-ws1-r2.md").exists()
          and len(list(w.run.glob("archive/gate-r1-*/impl-ws1-r2.md"))) == 1,
          str(list(w.run.glob("archive/**/*"))))
    w.gate_triage(1, "APPROVED")
    r = w.step()
    check("...so an approving rerun closes the run", r.kinds() == []
          and "step: 11" in r.out, r.detail())

    w = World(tmp / "redo", streams=2, cap=75)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK", "```decision-records\n"
                  '[{"id": "D9", "revision": 1, "action": "decline", '
                  '"reason": "kept on purpose", "evidence": "a.py:1"}]\n```\n')
    r = w.step()
    old = list(w.run.glob("report-history/gate-r1-*/triage-gate-r1.md"))
    check("a gate triage that wrote no brief is asked again, with its old text",
          r.kinds() == ["teamlead:triage"] and "no rework brief is left" in r.out
          and len(old) == 1 and str(old[0]) in r.out, r.detail())
    check("...and the decisions it recorded stay current",
          "D9 r1: decline" in w.read("current-decisions.md"),
          w.read("current-decisions.md"))
    w.rework_brief(1, 2)
    r = w.step("--redo")
    check("when that dies between two briefs, neither is coded and it runs again",
          r.kinds() == ["teamlead:triage"]
          and str(old[0]) in r.out and "carry over every demoted row" in r.out
          and "D9 r1: decline" in w.read("current-decisions.md"), r.detail())
    w.rework_brief(1, 2)
    w.rework_brief(2, 2)
    w.gate_triage(1, "NEEDS_REWORK")
    r = w.step()
    check("...and once finished, both streams are coded",
          r.kinds() == ["teamlead:implementer"] * 2, r.detail())


def case_the_cap_counts_no_unfinished_gate_work(tmp: Path) -> None:
    w = World(tmp / "triage", cap=1)
    all_approved(w)
    gate_reworks(w, 1, 1)
    w.gate_round(1, 2)
    w.step()
    w.codex_review(2)
    w.step()
    w.rework_brief(1, 3)
    r = w.step("--redo")
    check("a dead gate triage at the cap is rerun, not halted on",
          r.kinds() == ["teamlead:triage"], r.detail())
    w = World(tmp / "planner", streams=2, cap=4)
    all_approved(w)
    for rnd in range(2, 6):
        w.rework_brief(2, rnd)
        w.finished_round(2, rnd, "APPROVED")
    offer = gate_reworks(w, 1, 4)[-1]
    check("the planner is not offered a stream that is already at the cap",
          offer.kinds() == ["teamlead:planner"]
          and "one per other workstream: none." in offer.out, offer.detail())


def case_no_gate_retry_past_an_open_scope_question(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    brief = w.run / "briefs" / "impl-ws1-r5.md"

    def refused(state: str) -> None:
        r = w.step("--retry-gate")
        check(f"no gate retry {state}",
              r.code == 1 and "is not coded" in r.out and brief.exists(), r.detail())

    w.put("gate-replan-r4.md", "Which one?\n")
    refused("while the re-plan has no routing line")
    w.put("gate-replan-r4.md", "Drop X?\n\nSCOPE_CHANGE: yes\n")
    refused("while the scope question is open")
    w.put("questions.md", w.read("questions.md") + "\n## Answers\nreplan 4: drop X\n")
    refused("before the planner has applied the answer")
    r = w.step()
    check("the refusals lose nothing: the planner still gets the answer",
          r.kinds() == ["teamlead:planner"], r.detail())


def case_no_gate_retry_under_a_replan(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)
    gate_reworks(w, 1, 4)
    r = w.step("--retry-gate")
    brief = w.run / "briefs" / "impl-ws1-r5.md"
    check("a gate retry waits for the planner that rewrites the briefs",
          r.code == 1 and "gate-replan-r4.md is pending" in r.out and brief.exists(),
          r.detail())
    replan = w.put("gate-replan-r4.md", "Drop X?\n\nSCOPE_CHANGE: yes\n")
    w.step()
    w.put("questions.md", w.read("questions.md") + "\n## Answers\nreplan 4: drop X\n")
    w.step()
    r = w.step("--retry-gate")
    check("...also when it replans after an answer",
          r.code == 1 and "gate-replan-r4.md is pending" in r.out and brief.exists(),
          r.detail())
    replan.write_text("Dropped X.\n\nSCOPE_CHANGE: no\n")
    r = w.step("--retry-gate")
    check("...and until the corrected brief is coded, which no triage would rewrite",
          r.code == 1 and "is not coded" in r.out and brief.exists(), r.detail())
    w.gate_round(1, 5)
    r = w.step("--retry-gate")
    check("...then it goes ahead", r.code == 0 and "Codex gate 5" in r.out, r.detail())


def case_a_replan_owes_no_second_validation(tmp: Path) -> None:
    w = World(tmp, cap=75)
    w.put("plan.md", w.read("plan.md")
          + "\n## Fix log\n- x\n\nPLAN_FIXED fixed=1 new_paths=yes\n")
    w.put("plan-validation.md", w.read("plan-validation.md"))
    all_approved(w)
    gate_reworks(w, 1, 4)
    w.put("plan.md", w.read("plan.md") + "\n## Gate re-plan 4\n")
    w.put("gate-replan-r4.md", "Done.\n\nSCOPE_CHANGE: no\n")
    r = w.step()
    check("the planner's edit of plan.md does not reopen the validator's second pass",
          r.kinds() == ["teamlead:implementer"], r.detail())


def case_a_resume_in_the_gate_loop_goes_through_next(tmp: Path) -> None:
    w = World(tmp, cap=75)
    all_approved(w)

    def resume() -> str:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "run_state.py"), str(w.run)],
            capture_output=True, text=True, env=w.env, check=False).stdout

    gate_reworks(w, 1, 4)
    out = resume()
    check("run_state.py sends a resume before the re-plan to next.py",
          "run next.py" in out and "implementer (brief I" not in out, out)
    gap = run_state.spawn_gap(run_state.Run(w.run), "implementer")
    check("an implementer cannot start before the re-plan",
          gap is not None and "re-plan" in gap[1]
          and run_state.spawn_gap(run_state.Run(w.run), "planner") is None, str(gap))
    w.put("gate-replan-r4.md", "Done.\n\nSCOPE_CHANGE: no\n")
    gap = run_state.spawn_gap(run_state.Run(w.run), "implementer")
    check("...and can after it", gap is None, str(gap))


def case_no_replan_without_code_rework(tmp: Path) -> None:
    w = World(tmp / "docs", cap=75)
    all_approved(w)
    gate_reworks(w, 1, 3)
    w.gate_round(1, 4)
    w.step()
    w.codex_review(4)
    w.step()
    w.gate_triage(4, "NEEDS_REWORK")
    w.put("briefs/docs-ws1-r4.md", "# docs\n")
    r = w.step()
    check("a docs-only gate 4 goes to the writer, not the planner",
          r.kinds() == ["teamlead:writer"], r.detail())
    w = World(tmp / "cap", cap=3)
    all_approved(w)
    r = gate_reworks(w, 1, 4)[-1]
    check("at reworkCap the run halts without paying for a re-plan",
          r.code == 1 and "cap" in r.out and not r.kinds(), r.detail())


def case_gate_triage_unreadable_or_stop_halts(tmp: Path) -> None:
    w = World(tmp / "stop")
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "STOP")
    r = w.step()
    check("a STOP from the gate triage → halt", r.code == 1 and "halt:" in r.out,
          r.detail())
    w = World(tmp / "nothing")
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK")
    r = w.step()
    check("a gate NEEDS_REWORK that wrote no brief → the triage is re-dispatched",
          r.kinds() == ["teamlead:triage"], r.detail())


def case_gate_docs_fix_reruns_the_gate(tmp: Path) -> None:
    w = World(tmp)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK", "docs_only=yes")
    w.put("briefs/docs-ws1-r1.md", "# Docs fix\n")
    r = w.step()
    check("a gate NEEDS_REWORK with only a docs brief → the writer",
          r.kinds() == ["teamlead:writer"], r.detail())
    fix = w.commit("docs-fix: gate rows", "README.md")
    w.put("docs-fix-ws1-r1.md", f"DOCS_FIXED rows=1 commit={fix}\n")
    r = w.step()
    gates = json.loads(w.read("next-state.json")).get("gates", {})
    check("the docs-fix commit is checked at a fresh gate 2, not closed over",
          r.code == 0 and any("review_package.py" in c for c in r.commands())
          and any("run_codex_review.py" in c for c in r.commands())
          and "final-report.md" not in r.out
          and gates.get("2", {}).get("head") == fix, r.detail())
    w.codex_review(2)
    r = w.step()
    check("gate 2's review in → its triage", r.kinds() == ["teamlead:triage"]
          and f"{w.run}/triage-gate-r2.md" in r.spawns()[0][1], r.detail())
    w.gate_triage(2, "APPROVED")
    r = w.step()
    check("a clean gate 2 triage at that HEAD closes the run",
          r.code == 0 and "final-report.md" in r.out
          and not any("review_package.py" in c for c in r.commands()), r.detail())


def case_gate_decision_with_docs_brief_runs_the_writer(tmp: Path) -> None:
    w = World(tmp / "docs")
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_DECISION", "recommended: keep half-up")
    w.put("briefs/docs-ws1-r1.md", "# Docs fix\n")
    r = w.step()
    check("a gate NEEDS_DECISION with a docs brief → the writer, no close",
          r.kinds() == ["teamlead:writer"] and "final-report.md" not in r.out,
          r.detail())
    check("…and its recommended row is logged",
          "keep half-up" in w.read("decisions-log.md"), w.read("decisions-log.md"))
    fix = w.commit("docs-fix: gate decision rows", "README.md")
    w.put("docs-fix-ws1-r1.md", f"DOCS_FIXED rows=1 commit={fix}\n")
    r = w.step()
    gates = json.loads(w.read("next-state.json")).get("gates", {})
    check("the writer's docs-fix commit → gate 2 at the new HEAD, no close",
          any("review_package.py" in c for c in r.commands())
          and "final-report.md" not in r.out
          and gates.get("2", {}).get("head") == fix, r.detail())
    w.codex_review(2)
    w.step()
    w.gate_triage(2, "APPROVED")
    r = w.step()
    check("an approved gate 2 closes", r.code == 0 and "final-report.md" in r.out
          and not any("review_package.py" in c for c in r.commands()), r.detail())
    check("the decision row is still logged once",
          w.read("decisions-log.md").count("keep half-up") == 1,
          w.read("decisions-log.md"))

    w2 = World(tmp / "nodocs")
    all_approved(w2)
    w2.step()
    w2.codex_review(1)
    w2.step()
    w2.gate_triage(1, "NEEDS_DECISION", "recommended: keep half-up")
    r = w2.step()
    check("a gate NEEDS_DECISION with no docs brief still closes as approved",
          r.code == 0 and "final-report.md" in r.out and not r.kinds()
          and "keep half-up" in w2.read("decisions-log.md"), r.detail())


def case_gate_docs_brief_must_postdate_the_gate(tmp: Path) -> None:
    w = World(tmp)
    w.pin_base()
    w.finished_round(1, 1, "APPROVED")
    old = w.commit("docs-fix: before the gate", "README.md")
    w.put("briefs/docs-ws1-r1.md", "# Docs fix\n")
    w.put("docs-fix-ws1-r1.md", f"DOCS_FIXED rows=1 commit={old}\n")
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK", "docs_only=yes")
    r = w.step()
    check("a docs brief and fix from before the gate are not the gate's: no close, "
          "the triage is asked for the brief", "final-report" not in r.out
          and r.kinds() == ["teamlead:triage"], r.detail())


def case_gate_is_fresh_only_at_a_new_head(tmp: Path) -> None:
    w = World(tmp)
    all_approved(w)
    w.step()
    state = w.read("next-state.json")
    w.attempt("started")
    r = w.step("--redo")
    check("a started Codex run with no verdict yet is not restarted at the same HEAD",
          r.code == 0 and w.read("next-state.json") == state
          and json.loads(state)["gates"]["1"]["started_ns"], r.detail())


# ------------------------------------------------------- coordinator edits, close

def case_coordinator_fix_reverified(tmp: Path) -> None:
    w = World(tmp)
    all_approved(w)
    fix = w.commit("coordinator-fix: user asked for a rename")
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    ok = (r.code == 0 and r.kinds() == ["teamlead:verifier"] and not r.commands()
          and f"Expected HEAD: {w.head()}" in p and "mutate.py" in p
          and f"--commits {fix}" in p and f"{w.run}/verifier-fix-1.md" in p
          and f"--out {w.run}/mutation-fix-1.md" in p)
    check("a coordinator-fix commit → a verifier with the mutation gate, before "
          "the Codex gate", bool(ok), r.detail())
    check("…and it compares against the streams' baselines, not a WS-0 one",
          f"{w.run}/baseline-ws1.md" in p and "baseline-ws0" not in p, r.detail())

    two = World(tmp / "two", streams=2)
    all_approved(two)
    two.commit("coordinator-fix: user asked for a rename")
    r = two.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    check("…every stream's, when there are several", f"{two.run}/baseline-ws1.md" in p
          and f"{two.run}/baseline-ws2.md" in p, r.detail())

    w.put("verifier-fix-1.md", "# Verifier\n\nOUTCOME: PASS\n")
    w.put("mutation-fix-1.md", "MUTATION: PASS killed=1 survived=0 invalid=0 "
          "unclassified=0 not_run=0 not_applied=0\n")
    r = w.step()
    check("verified → the Codex gate sees it", r.code == 0
          and any("review_package.py" in c for c in r.commands()), r.detail())

    w4 = World(tmp / "baseline")
    all_approved(w4)
    w4.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: FAIL\n\n## Commands"
           "\n\npython3 -m unittest discover → exit 1\nruff check . → exit 0\n")
    w4.commit("coordinator-fix: rename")
    r = w4.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mutate = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    check("a coordinator-fix verification leaves baseline-failing commands out of "
          "the mutation gate too", "--cmd 'ruff check .'" in mutate, r.detail())

    w2 = World(tmp / "ordinary")
    all_approved(w2)
    w2.commit("an ordinary stream commit")
    r = w2.step()
    check("a commit without the coordinator-fix: subject is not re-verified here",
          not r.kinds() and any("review_package.py" in c for c in r.commands()),
          r.detail())

    w3 = World(tmp / "fails")
    all_approved(w3)
    w3.commit("coordinator-fix: one")
    w3.step()
    w3.put("verifier-fix-1.md", "# Verifier\n\nOUTCOME: FAIL\n")
    w3.put("mutation-fix-1.md", "MUTATION: PASS killed=1 survived=0 invalid=0 "
           "unclassified=0 not_run=0 not_applied=0\n")
    r = w3.step()
    check("a failing fix verification with HEAD unchanged → halt for the "
          "coordinator", r.code == 1 and "halt:" in r.out, r.detail())
    w3.commit("coordinator-fix: two")
    r = w3.step()
    check("…and once the coordinator fixed it, the new HEAD is verified again",
          r.kinds() == ["teamlead:verifier"]
          and f"{w3.run}/verifier-fix-2.md" in r.spawns()[0][1], r.detail())


def case_close_applies_ledger(tmp: Path) -> None:
    w = World(tmp, codexCodeReview="off")
    all_approved(w)
    w.put("deferred-rows.md", "| 2026-10-14 | run | item | why | src |\n")
    r = w.step()
    ledger = (f"python3 {PLUGIN}/scripts/ledger.py apply {w.run} --ledger "
              f"{w.repo}/docs/deferred-work.md")
    check("close with deferred rows → the ledger.py apply command, then the report",
          r.code == 0 and ledger in r.commands()
          and r.out.index("ledger.py") < r.out.index("final-report.md")
          and "decisions-log.md" in r.out, r.detail())

    w2 = World(tmp / "none", codexCodeReview="off")
    all_approved(w2)
    r = w2.step()
    check("no deferred rows → no ledger command", "ledger.py" not in r.out,
          r.detail())

    w2.put("final-report.md", "# Final\n")
    r = w2.step()
    check("a written final report → the loop is complete",
          r.code == 0 and "complete" in r.out and not r.kinds(), r.detail())


def case_base_flag_and_baseline_expectation(tmp: Path) -> None:
    w = World(tmp)
    r = w.step()
    check("the baseline verifier is dispatched with a pointer to its output",
          f"expect: {w.run}/baseline-ws1.md" in r.out, r.detail())
    r = w.step("--base", w.base, "--redo")
    check("--base is accepted and the dispatch repeats", r.code == 0 and r.kinds(),
          r.detail())

    w2 = World(tmp / "unpinned")
    w2.report(1, 1, [w2.commit("work")])
    r = w2.step()
    check("reports but no base pin → halt naming --base, nothing pinned or spawned",
          r.code == 1 and "halt:" in r.out and "--base" in r.out and not r.kinds()
          and not (w2.run / "base-sha.txt").exists(), r.detail())


def case_spaced_paths_stay_whole(tmp: Path) -> None:
    w = World(tmp / "sp ace")
    w.pin_base()
    w.report(1, 1, [w.commit("work")])
    w.put("probes-r1.json", "[]\n")
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mut = next((ln.strip() for ln in p.splitlines() if "mutate.py" in ln), "")
    words = shlex.split(mut) if mut else []
    check("a run path with a space → mutate.py's script, --probes and --out are "
          "one word each",
          words[1:2] == [f"{PLUGIN}/scripts/mutate.py"]
          and flag_value(mut, "--probes") == f"{w.run}/probes-r1.json"
          and flag_value(mut, "--out") == f"{w.run}/mutation-r1.md", r.detail())

    w2 = World(tmp / "gate sp", streams=2)
    all_approved(w2)
    cmds = [shlex.split(c) for c in w2.step().commands()]
    pkg = next((c for c in cmds if "review_package.py" in c[1]), [])
    runner = next((c for c in cmds if "run_codex_review.py" in c[1]), [])
    check("…the gate's package and runner commands keep the run path whole",
          pkg[2:3] == [str(w2.run)] and flag_value(shlex.join(pkg), "--out")
          == str(w2.pkg) and runner[2:3] == [f"{w2.pkg}/PROMPT.md"],
          repr(cmds))

    w3 = World(tmp / "close sp", codexCodeReview="off")
    all_approved(w3)
    w3.put("deferred-rows.md", "| 2026-10-14 | run | item | why | src |\n")
    cmds = [shlex.split(c) for c in w3.step().commands()]
    led = next((c for c in cmds if "ledger.py" in c[1]), [])
    check("…and so does the ledger command",
          led[2:4] == ["apply", str(w3.run)]
          and flag_value(shlex.join(led), "--ledger")
          == f"{w3.repo}/docs/deferred-work.md", repr(cmds))


def case_tag_upgrades_outlive_the_validation_report(tmp: Path) -> None:
    w = World(tmp, securityReview="when-needed", perfReview="when-needed")
    w.put("plan-validation.md", "# Plan validation\n\nVerdict: PLAN_VALID\n\n"
          "WS-1 stream 1 input: no — the CLI reads a file; requires input: yes\n\n"
          "Smaller: none\n")
    w.step()
    w.put("baseline-ws1.md", "# b\n\nOUTCOME: PASS\n")
    w.put("plan-validation.md", "# Plan validation — pass 2\n\n"
          "Verdict: PLAN_VALID\n\nSmaller: none\n")
    w.pin_base()
    w.report(1, 1, [w.commit("work")])
    w.verifier(1, 1)
    w.mutation(1, 1)
    r = w.step()
    check("an upgrade pass 1 made survives pass 2 replacing the report → the "
          "security axis still runs", "security-review" in r.kinds(), r.detail())


def verified_at(w: World, ws: int, rnd: int, head: str) -> None:
    w.put(f"verifier-{w.tag(ws, rnd)}.md",
          f"# Verifier — round {rnd}\n\nOUTCOME: PASS\n\n## Snapshot\n\n"
          f"head: {head}\ntree: CLEAN\n\nOUTCOME: PASS\n")


def case_sibling_rework_reverifies_a_passed_stream(tmp: Path) -> None:
    w = World(tmp, streams=2)
    w.pin_base()
    for ws in (1, 2):
        w.put(f"baseline-ws{ws}.md", "# b\n\nOUTCOME: PASS\n")
    a, b = w.commit("one"), w.commit("two")
    w.report(1, 1, [a])
    w.report(2, 1, [b])
    verified_at(w, 1, 1, w.head())
    w.mutation(1, 1)
    w.verifier(2, 1, "FAIL", touched="yes")
    w.mutation(2, 1)
    r = w.step()
    check("WS-2 failed its gate → its rework implementer goes first",
          r.kinds() == ["teamlead:implementer"], r.detail())
    w.report(2, 2, [w.commit("rework")])
    verified_at(w, 2, 2, w.head())
    w.mutation(2, 2)
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    check("the rework moved HEAD past WS-1's verified head → WS-1 is verified "
          "again, no reviewer reads the stale report",
          r.kinds() == ["teamlead:verifier"] and "verifier-ws1-r1.md" in p
          and f"Expected HEAD: {w.head()}" in p
          and not (w.run / "verifier-ws1-r1.md").exists(), r.detail())
    verified_at(w, 1, 1, w.head())
    r = w.step()
    check("…and once it names the current HEAD, both streams go to review",
          r.kinds().count("code-review") == 2, r.detail())


def case_commitless_rework_takes_the_coordinator_fix(tmp: Path) -> None:
    def failed_then_empty(w: World) -> str:
        """Round 1 failed its mutation gate; round 2 made no commit."""
        w.pin_base()
        work = w.commit("work")
        w.report(1, 1, [work])
        w.put("verifier-r1.md", f"# Verifier\n\nOUTCOME: PASS\n\nhead: {w.head()}\n")
        w.mutation(1, 1, ok=False)
        w.step()  # writes the rework brief impl-ws1-r2.md
        w.put("implementer-ws1-r2.md",
              "# Implementer report — WS-1 — round 2\n\n## Commits\n\nnone\n\n"
              "```\nstatus: done\nconfidence: high — killed elsewhere\n"
              "commits: none\n```\n")
        return work

    w = World(tmp / "nofix")
    failed_then_empty(w)
    r = w.step()
    check("a rework round with no commits and no coordinator fix still halts",
          r.code == 1 and "lists no commits" in r.out and not r.kinds(), r.detail())

    w = World(tmp / "fix")
    work = failed_then_empty(w)
    fix = w.commit("coordinator-fix: test the survivor")
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mut = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    words = shlex.split(mut) if mut else []
    commits = words[words.index("--commits") + 1:][:2] if "--commits" in words else []
    check("a commit-less rework round followed by a coordinator-fix → that round's "
          "verifier re-runs round 1's mutants with the fix in place",
          r.code == 0 and r.kinds() == ["teamlead:verifier"]
          and commits == [work, fix]
          and f"{w.run}/verifier-r2.md" in r.out, r.detail())
    w.put("verifier-r2.md", f"# Verifier\n\nOUTCOME: PASS\n\nhead: {w.head()}\n")
    w.mutation(1, 2)
    r = w.step()
    check("…and its reviewers see the fix commit",
          bool(r.prompts("code-review"))
          and fix in w.read("briefs/review-r2-code.md"), r.detail())

    w = World(tmp / "recheck")
    work = failed_then_empty(w)
    w.put("briefs/impl-ws1-r2.md", VERIFICATION + "- `true`\n- `test -f app.py`\n")
    r = w.step()
    p = (r.prompts("teamlead:verifier") or [""])[0]
    mut = next((ln for ln in p.splitlines() if "mutate.py" in ln), "")
    words = shlex.split(mut) if mut else []
    commits = words[words.index("--commits") + 1:][:2] if "--commits" in words else []
    check("a `commits: none` round whose brief changed the verification commands "
          "→ its verifier re-runs round 1's commits under the new commands",
          r.code == 0 and r.kinds() == ["teamlead:verifier"]
          and commits[:1] == [work] and "test -f app.py" in mut
          and f"{w.run}/verifier-r2.md" in r.out, r.detail())

    w = World(tmp / "forgot")
    failed_then_empty(w)
    w.put("briefs/impl-ws1-r2.md", VERIFICATION + "- `true`\n- `test -f app.py`\n")
    w.put("implementer-ws1-r2.md",
          "# Implementer report — WS-1 — round 2\n\n## Commits\n\n\n"
          "```\nstatus: done\nconfidence: high — x\ncommits:\n```\n")
    r = w.step()
    check("an empty commit list (not `none`) still halts, even with new commands",
          r.code == 1 and "lists no commits" in r.out and not r.kinds(), r.detail())

    w = World(tmp / "section-none")
    work = failed_then_empty(w)
    w.put("briefs/impl-ws1-r2.md", VERIFICATION + "- `true`\n- `test -f app.py`\n")
    w.put("implementer-ws1-r2.md",
          "# Implementer report — WS-1 — round 2\n\n## Commits\nnone (no new "
          "commits this round)\n\n```\nstatus: done\nconfidence: high — x\n"
          "commits: \n```\n")
    r = w.step()
    check("`none` under ## Commits with an empty routing `commits:` line counts as "
          "an explicit none → verifier",
          r.code == 0 and r.kinds() == ["teamlead:verifier"], r.detail())

    w = World(tmp / "after-blocked")
    w.pin_base()
    w.put("implementer-ws1-r1.md",
          "# Implementer report — WS-1 — round 1\n\n## Commits\n\nnone\n\n"
          "```\nstatus: blocked\nconfidence: high — x\ncommits: none\n"
          "question: may the fence grow?\n```\n")
    w.put("briefs/impl-ws1-r2.md", VERIFICATION + "- `true`\n- `test -f app.py`\n")
    w.put("implementer-ws1-r2.md",
          "# Implementer report — WS-1 — round 2\n\n## Commits\n\nnone\n\n"
          "```\nstatus: done\nconfidence: high — x\ncommits: none\n```\n")
    r = w.step()
    check("`commits: none` after a blocked round with no commits halts: there is "
          "nothing to re-verify",
          r.code == 1 and "lists no commits" in r.out and not r.kinds(), r.detail())

    w = World(tmp / "gate")
    w.pin_base()
    w.finished_round(1, 1, "APPROVED")
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK")
    w.put("briefs/impl-ws1-r2.md", VERIFICATION + "- `true`\n- `test -f app.py`\n")
    w.put("implementer-ws1-r2.md",
          "# Implementer report — WS-1 — round 2\n\n## Commits\n\nnone\n\n"
          "```\nstatus: done\nconfidence: high — x\ncommits: none\n```\n")
    r = w.step()
    check("a gate-driven `commits: none` round still halts, new commands or not: "
          "an unchanged HEAD would only repeat the gate's triage",
          r.code == 1 and "lists no commits" in r.out and not r.kinds(), r.detail())

    w = World(tmp / "bounded")
    work = failed_then_empty(w)
    fix = w.commit("coordinator-fix: a")
    w.put("verifier-r2.md", f"# Verifier\n\nOUTCOME: PASS\n\nhead: {w.head()}\n")
    w.mutation(1, 2, ok=False)
    w.step()  # writes the rework brief impl-ws1-r3.md
    later = w.commit("coordinator-fix: b, after round 2 was verified")
    ordinary = w.commit("round 3")
    w.report(1, 3, [ordinary])
    w.put("verifier-r3.md", f"# Verifier\n\nOUTCOME: PASS\n\nhead: {w.head()}\n")
    w.mutation(1, 3)
    r = w.step()
    brief = w.read("briefs/review-r3-code.md")
    check("an adopted range ends at its round's verified head: a later fix is not "
          "credited to that round",
          bool(r.prompts("code-review"))
          and all(c in brief for c in (work, fix, ordinary)) and later not in brief,
          r.detail())

    w = World(tmp / "divergent")
    failed_then_empty(w)
    git(w.repo, "checkout", "-q", "-b", "sibling", w.base)
    w.commit("coordinator-fix: on another history")
    r = w.step()
    check("a previous verified head off HEAD's history adopts nothing → halt",
          r.code == 1 and "implementer-ws1-r2.md lists no commits" in r.out
          and not r.kinds(), r.detail())


def case_blocked_round_without_commits_is_not_reviewed(tmp: Path) -> None:
    blocked = ("# Implementer report — WS-1 — round 1\n\n## Commits\n\nnone\n\n"
               "```\nstatus: blocked\nconfidence: high — x\ncommits: none\n"
               "question: may the fence grow?\n```\n")

    w = World(tmp / "current")
    w.pin_base()
    w.put("implementer-ws1-r1.md", blocked)
    r = w.step()
    check("a blocked round with no commits halts on its question, not on commits",
          r.code == 1 and "is blocked" in r.out and "lists no commits" not in r.out
          and not r.kinds(), r.detail())

    w = World(tmp / "answered")
    w.pin_base()
    w.put("implementer-ws1-r1.md", blocked)
    w.put("briefs/impl-ws1-r2.md", w.brief_text(1))
    work = w.commit("work")
    w.report(1, 2, [work])
    w.put("verifier-r2.md", f"# Verifier\n\nOUTCOME: PASS\n\nhead: {w.head()}\n")
    w.mutation(1, 2)
    r = w.step()
    check("an answered blocked round with no commits → the next round's reviewers "
          "see only its commits, no halt",
          r.code == 0 and bool(r.prompts("code-review"))
          and work in w.read("briefs/review-r2-code.md"), r.detail())


def case_baseline_absent_at_base_does_not_halt(tmp: Path) -> None:
    def baseline(w: World, row: str) -> Result:
        w.put("briefs/impl-ws1-r1.md", VERIFICATION + "cwd: pkg\n"
              "- `python3 check.py`\n")
        r = w.step()
        w.put("baseline-ws1.md", "# Verifier — baseline\n\nOUTCOME: CANNOT_RUN\n\n"
              f"## Snapshot\n\nhead: {w.base}\ntree: CLEAN\n\n## Commands\n\n"
              f"(cd {shlex.quote(str(w.repo / 'pkg'))} && python3 check.py) → "
              f"{row}\n\nOUTCOME: CANNOT_RUN\n")
        return r

    w = World(tmp / "new")
    first = baseline(w, "CANNOT_RUN(absent at base: pkg)")
    p = (first.prompts("teamlead:verifier") or [""])[0]
    check("the baseline prompt names the absent-at-base row form",
          "absent at base:" in p, first.detail())
    r = w.step()
    check("a CANNOT_RUN baseline only for a directory the stream creates → the "
          "implementer, no halt", r.code == 0
          and r.kinds() == ["teamlead:implementer"], r.detail())

    w2 = World(tmp / "exists")
    baseline(w2, "CANNOT_RUN(absent at base: app.py)")
    r = w2.step()
    check("…but a path that is there at the base is an environment problem → halt",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())

    w3 = World(tmp / "other")
    baseline(w3, "CANNOT_RUN(command not found)")
    r = w3.step()
    check("…and so is any other CANNOT_RUN row → halt",
          r.code == 1 and "halt:" in r.out and not r.kinds(), r.detail())


def case_incomplete_gate_retry(tmp: Path) -> None:
    for fallback in (False, True):
        w = World(tmp / str(fallback))
        all_approved(w)
        w.step()
        name = "opus-review-r1.md" if fallback else "codex-gate-r1.md"
        report = w.pkg / name
        w.pkg.mkdir(exist_ok=True)
        report.write_text("Verification: CANNOT_RUN\n"
                          "Unresolved check: multi-step caller probe needs "
                          "dependencies\n")
        w.attempt("failed: no login" if fallback else f"done: {report}")
        r = w.step()
        check(f"incomplete gate ({fallback}) blocks triage and closure",
              r.code == 1 and "multi-step caller" in r.out
              and not r.kinds() and "final-report.md" not in r.out, r.detail())
        for status in ("", "Verification: COMPLETE\nVerification: CANNOT_RUN\n",
                       "Verification: COMPLETE\nVerification: COMPLETE\n"):
            report.write_text(status)
            r = w.step()
            check(f"missing or conflicting status ({fallback}) blocks routing",
                  r.code == 1 and not r.kinds(), r.detail())
        report.write_text("Verification: CANNOT_RUN\n"
                          "Unresolved check: caller probe needs dependencies\n")
        # A forged approval cannot bypass completion checking.
        w.gate_triage(1, "APPROVED")
        r = w.step()
        check(f"incomplete gate ({fallback}) cannot approve via triage",
              r.code == 1 and "final-report.md" not in r.out, r.detail())
        w.gate_triage(1, "NEEDS_REWORK")
        w.rework_brief(1, 2)
        r = w.step()
        check(f"incomplete gate ({fallback}) cannot consume a code-rework round",
              r.code == 1 and not r.kinds(), r.detail())
        stale = w.read("briefs/impl-ws1-r2.md")
        w.put("briefs/docs-ws1-r1.md", "superseded docs fix")
        before = w.read("base-sha.txt")
        r = w.step("--retry-gate")
        check(f"retry ({fallback}) preserves verifier base and rounds",
              any("review_package.py" in c for c in r.commands())
              and w.read("base-sha.txt") == before
              and not (w.run / "briefs/impl-ws1-r2.md").exists(), r.detail())
        archived = list((w.run / "archive").glob("gate-r1-retry-*/impl-ws1-r2.md"))
        check(f"retry ({fallback}) archives superseded brief without losing evidence",
              len(archived) == 1 and archived[0].read_text() == stale, r.detail())
        archived_docs = list((w.run / "archive").glob(
            "gate-r1-retry-*/docs-ws1-r1.md"))
        check(f"retry ({fallback}) also retires superseded docs work",
              len(archived_docs) == 1
              and archived_docs[0].read_text() == "superseded docs fix"
              and not (w.run / "briefs/docs-ws1-r1.md").exists(), r.detail())
        w.codex_review(2)
        r = w.step()
        check(f"successful retry ({fallback}) permits normal triage",
              r.kinds() == ["teamlead:triage"]
              and "triage-gate-r2.md" in r.out, r.detail())
        w.gate_triage(2, "APPROVED")
        r = w.step()
        check(f"successful retry ({fallback}) permits closure",
              r.code == 0 and "final-report.md" in r.out, r.detail())


def case_gate_retry_waits_for_a_legacy_named_dispatch(tmp: Path) -> None:
    w = World(tmp)
    all_approved(w)
    w.step()
    w.codex_review(1)
    w.step()
    w.gate_triage(1, "NEEDS_REWORK")
    w.rework_brief(1, 2)
    w.step()  # dispatch the rework implementer
    # A dispatch recorded before the rename expects the tag spelling.
    state = w.run / "next-state.json"
    state.write_text(state.read_text().replace("implementer-ws1-r2.md",
                                               "implementer-r2.md"))
    r = w.step("--retry-gate")
    check("retry waits for a writer dispatched under the legacy report name",
          r.code == 1 and "wait for the dispatched writer" in r.out
          and (w.run / "briefs/impl-ws1-r2.md").exists(), r.detail())


def case_gate_retry_preserves_started_work(tmp: Path) -> None:
    for reported in (False, True):
        w = World(tmp / str(reported))
        all_approved(w)
        w.step()
        w.codex_review(1)
        w.step()
        w.gate_triage(1, "NEEDS_REWORK")
        w.rework_brief(1, 2)
        w.step()  # dispatch the rework implementer
        if reported:
            w.gate_round(1, 2)
        before = w.read("briefs/impl-ws1-r2.md")
        r = w.step("--retry-gate")
        check(f"retry preserves started work ({reported})",
              w.read("briefs/impl-ws1-r2.md") == before, r.detail())
        check("retry waits for a pending writer" if not reported else
              "retry keeps the completed implementation round",
              (r.code == 1 and "wait for the dispatched writer" in r.out)
              if not reported else any("review_package.py" in c for c in r.commands()),
              r.detail())
        if not reported:
            r = w.step("--retry-gate")
            check("repeated retry still preserves the pending writer and brief",
                  r.code == 1 and "wait for the dispatched writer" in r.out
                  and w.read("briefs/impl-ws1-r2.md") == before, r.detail())


CASES = [
    case_commitless_rework_takes_the_coordinator_fix,
    case_blocked_round_without_commits_is_not_reviewed,
    case_gate_retry_waits_for_a_legacy_named_dispatch,
    case_gate_retry_preserves_started_work,
    case_incomplete_gate_retry,
    case_exit_codes,
    case_kickoff_prints_baseline_verifier,
    case_dependent_stream_waits,
    case_commits_checked_before_verifier,
    case_verifier_spawn_carries_red_run,
    case_probes_file_reaches_the_mutation_gate,
    case_review_after_a_verifier_fail_covers_the_unreviewed_round,
    case_accepted_equivalent_mutant_reverifies_the_same_round,
    case_accepted_equivalent_mutant_reverifies_at_the_cap,
    case_implementer_files_use_the_ws_name,
    case_tags_default_to_yes_and_validator_upgrades,
    case_baseline_failures_leave_the_mutation_gate,
    case_implementer_and_reviewer_prompts_have_no_run,
    case_mutation_fail_routes_to_rework,
    case_pass_routes_to_reviewers,
    case_barrier_orders_stages,
    case_brief_cwd_reaches_red_and_mutation_commands,
    case_cwd_applies_until_the_next_cwd_line,
    case_bullet_keeps_its_command_before_a_note,
    case_bad_cwd_halts,
    case_cwd_created_by_the_stream,
    case_coordinator_fix_carries_cwd,
    case_baseline_filter_keys_on_cwd,
    case_rework_recommendations_logged,
    case_halts_only_where_the_user_is_needed,
    case_needs_decision_logged,
    case_docs_only_routes_to_writer,
    case_docs_fix_commit_none,
    case_docs_writers_run_one_at_a_time,
    case_approved_routes_to_codex_gate,
    case_gate_loops_until_clean,
    case_gate_triage_is_stale_after_new_commits,
    case_gate_rework_shares_cap,
    case_every_fourth_gate_is_replanned_once,
    case_a_replan_asks_only_about_agreed_scope,
    case_a_stray_commit_skips_no_replan,
    case_a_half_done_sibling_needs_no_replan,
    case_a_decision_that_needs_code_is_replanned,
    case_a_retry_restores_the_triage_of_an_unfinished_redo,
    case_no_gate_retry_over_unverified_rework,
    case_a_refused_retry_forgets_no_running_implementer,
    case_an_answer_can_leave_nothing_to_code,
    case_an_interrupted_state_write_keeps_the_scope_question,
    case_a_workstream_can_hand_all_its_findings_over,
    case_a_failed_verification_is_no_gate_rework,
    case_stream_rework_outlives_a_missing_gate_triage,
    case_a_gate_brief_after_an_older_stream_decision_is_the_gates,
    case_a_docs_only_gate_is_not_replanned_for_a_failed_verification,
    case_verifier_rework_does_not_stand_in_for_the_gates,
    case_a_blank_rework_cause_is_still_dispatched,
    case_a_brief_the_planner_added_is_coded_too,
    case_a_dead_gate_triage_reopens_no_docs_fix,
    case_the_replan_line_must_be_the_last,
    case_a_dead_gate_triage_is_rerun,
    case_a_half_written_gate_triage_authorizes_nothing,
    case_a_rerun_gate_triage_starts_without_old_briefs,
    case_the_cap_counts_no_unfinished_gate_work,
    case_no_gate_retry_past_an_open_scope_question,
    case_no_gate_retry_under_a_replan,
    case_a_replan_owes_no_second_validation,
    case_a_resume_in_the_gate_loop_goes_through_next,
    case_no_replan_without_code_rework,
    case_gate_triage_unreadable_or_stop_halts,
    case_gate_docs_fix_reruns_the_gate,
    case_gate_docs_fix_commit_none_reruns_the_gate,
    case_gate_docs_writers_run_one_at_a_time,
    case_gate_decision_with_docs_brief_runs_the_writer,
    case_gate_docs_brief_must_postdate_the_gate,
    case_gate_is_fresh_only_at_a_new_head,
    case_coordinator_fix_reverified,
    case_close_applies_ledger,
    case_base_flag_and_baseline_expectation,
    case_spaced_paths_stay_whole,
    case_tag_upgrades_outlive_the_validation_report,
    case_sibling_rework_reverifies_a_passed_stream,
    case_baseline_absent_at_base_does_not_halt,
]


def main() -> int:
    for case in CASES:
        with tempfile.TemporaryDirectory() as d:
            try:
                case(Path(d).resolve())
            except (OSError, subprocess.CalledProcessError) as exc:
                check(f"{case.__name__} ran", False, repr(exc))
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
        if not ok:
            print(f"      {detail}")
    failed = sum(1 for _, ok, _ in results if not ok)
    print(f"\n=== {len(results) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
