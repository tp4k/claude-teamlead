#!/usr/bin/env python3
"""Regression suite for run_state.py:  python3 scripts/test_run_state.py

The script's whole claim is that the file set determines the step, so the cases
here are file sets — each one a point in the loop a resumed coordinator can
actually land on, plus the traps that make the mapping non-obvious:

  * the verifier, review and triage files carry a `ws<N>-` segment only when the
    run has more than one workstream, so both spellings have to resolve;
  * which reviewers are *expected* comes from `task.md`'s `flags:` line — with
    `--no-security-review` a missing security review is not an outstanding one;
  * the routing token has to survive its own line's tail (`VERDICT: APPROVED
    rows=3 demoted=1 …`) and the plan-validator's new scope selection, whose
    `Recommend:`/`Smaller:` lines sit *below* the real verdict;
  * an absent file means "spawn it again", not "wait" — a subagent does not
    outlive the session, which is the reason this script exists at all.

No pytest dependency — the skill's scripts run with bare python3, and a suite
that needs an install is a suite nobody runs.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from run_state import Run, plan_next, spawn_gap

RUN_STATE = Path(__file__).resolve().parent / "run_state.py"

TASK = "Apply stacked coupons in a fixed order.\n\nflags: none\n"
PLAN = """# Plan — coupon application

## WS-1 — resolve order
reuse: pricing.discount.apply_percent
keep because: the spec's Acceptance section names this deliverable

PLAN_WRITTEN ws=1 complex=no questions=2 decisions=1 adr_conflict=no
"""
PLAN_2WS = PLAN.replace("## WS-1 — resolve order",
                        "## WS-1 — resolve order\n\n## WS-2 — serialise output")
QUESTIONS = "1. Round half-up? Recommend yes.\n\n## Routing\nPLAN_WRITTEN ws=1\n"
ANSWERED = QUESTIONS + "\n## Answers\n1. recommendation accepted\n"
OPTIONED = ("1. How are cents rounded?\n   options:\n     a) round half-up\n"
            "     b) round half-even\n   recommended: a\n\n## Routing\n"
            "PLAN_WRITTEN ws=1\n")
VALID = ("# Plan validation\n\nVerdict: PLAN_VALID\n\n## Smaller / none\n\n"
         "Smaller: none\n")
NEEDS_FIX = ("# Plan validation\n\n"
             "Verdict: PLAN_NEEDS_FIX blockers=1 majors=0 minors=0\n")
DONE_REPORT = ("# Implementer report — WS-1 — round 1\n\n## Summary\nAdded it.\n\n"
               "```\nstatus: done\nconfidence: high — did not exercise the CLI\n"
               "commits: a1b2c3d\n```\n")
BRIEF = "# Brief — WS-1 r1\n\n## Reuse and scope\nreuse: apply_percent\n"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str) -> None:
    results.append((name, ok, detail))


def config(**options: str) -> str:
    """A `config.json` as run_config.py writes it; every optional review off.

    Off is the default here, not a realistic setting, so that every case written
    before step 3a existed keeps asserting what it always asserted: a run that
    resolved its options and asked for no plan review. The cases that are about
    the plan review turn it on by name.
    """
    opts = {"codexPlanReview": "off", "opusPlanReview": "off",
            "humanReadablePlan": "off", "securityReview": "on",
            "perfReview": "on", "codexCodeReview": "off", "adr": "off"}
    opts.update(options)
    return json.dumps({"options": opts,
                       "sources": {k: "default" for k in opts},
                       "autopilot": False, "optionsCard": "shown"})


def mkrun(tmp: Path, files: dict[str, str | None]) -> Path:
    """A run directory holding `files`, plus a default config.json.

    Pass `"config.json": None` for a run whose step 3a never happened.
    """
    run = tmp / "2026-09-04-1200-coupons"
    (run / "briefs").mkdir(parents=True)
    (run / "repo.txt").write_text("/repo/pricing\n")
    files = {"config.json": config(), **files}
    for name, body in files.items():
        if body is None:
            continue
        p = run / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return run


def rewrite_after(later: Path, earlier: Path) -> None:
    """Give `later` an mtime one second past `earlier`'s, as a later write would.

    mkrun writes its files in dict order within the same instant, so any case
    that turns on which file was written last says so explicitly.
    """
    t = earlier.stat().st_mtime_ns + 1_000_000_000
    os.utime(later, ns=(t, t))


def state(run: Path, home: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run run_state.py against `run`, with $TEAMLEAD_HOME pointed somewhere empty.

    Hermetic by default and deliberately so: `rework_cap` consults the global
    config, so without the override a real `~/.teamlead/config.json` on whoever's
    machine runs this would silently change what the cap cases assert. Pass
    `home` to exercise that tier on purpose.
    """
    env = dict(os.environ, TEAMLEAD_HOME=str(home or run.parent / "empty-home"))
    argv = [sys.executable, str(RUN_STATE), str(run)]
    return subprocess.run(argv, capture_output=True, text=True, check=False, env=env)


def expect(name: str, run: Path, step: str, needle: str, code: int,
           home: Path | None = None) -> None:
    r = state(run, home)
    ok = (r.returncode == code and f"step: {step}" in r.stdout
          and needle in r.stdout)
    check(name, ok, f"exit={r.returncode} (want {code})\n      out={r.stdout.strip()!r}"
                    f"\n      err={r.stderr.strip()[:300]!r}")


def case_not_a_run_directory(tmp: Path) -> None:
    """Guard first: pointed at the wrong path, say so rather than inventing a step."""
    r = state(tmp)
    ok = r.returncode == 2 and "not a run directory" in r.stdout
    check("a directory with no repo.txt exits 2", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_kickoff_without_task(tmp: Path) -> None:
    expect("bare run dir → step 3, write task.md", mkrun(tmp, {}),
           "3", "task.md", 0)


def case_plan_without_questions(tmp: Path) -> None:
    """questions.md is written LAST, so plan.md alone means the planner is unfinished
    — and on resume the planner is also gone, so the action is to spawn it again."""
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN})
    expect("plan.md but no questions.md → step 4, respawn the planner", run,
           "4", "PLANNER", 0)


def case_questions_without_validation(tmp: Path) -> None:
    """The validator's first pass runs at 4a, beside the design review and before
    the relay, so its `Smaller:` scope card can join the one relay batch."""
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS})
    expect("plan complete, nothing validated → step 4a, the validator, not the "
           "relay", run, "4a", "VALIDATOR", 0)


def case_answered_without_validation(tmp: Path) -> None:
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED})
    expect("answers in, unvalidated → step 4a, spawn the validator", run,
           "4a", "VALIDATOR", 0)


def case_human_plan_comes_last(tmp: Path) -> None:
    """The first plan a user reads must already hold their answers, so its
    writer is owed only after validation, the relay and the Fix round."""
    files: dict[str, str | None] = {
             "config.json": config(humanReadablePlan="pause"), "task.md": TASK,
             "plan.md": PLAN,
             "questions.md": "# Open questions\n\nNo open questions.\n"}
    expect("no plan-human.md yet → the validator first", mkrun(tmp / "a", files),
           "4a", "VALIDATOR", 0)
    expect("no plan-human.md yet → questions first", mkrun(tmp / "b", files | {
        "questions.md": QUESTIONS, "plan-validation.md": VALID}), "6", "relay", 1)
    expect("no plan-human.md yet → the Fix round first", mkrun(tmp / "c", files | {
        "plan-validation.md": VALID,
        "plan-triage.md": "CONFIRMED 1 · WRONG 0 · SETTLED 0 · OPEN 0\n"}),
        "6b", "CONFIRMED", 0)
    expect("everything settled → step 6d, writer — or wait if running",
           mkrun(tmp / "d", files | {"plan-validation.md": VALID}),
           "6d", "already running", 0)
    done = files | {"plan-validation.md": VALID, "plan-human.md": "# The plan\n"}
    expect("pause: written but not approved → still the user's turn",
           mkrun(tmp / "e", done), "6d", "approval outstanding", 1)
    r = state(mkrun(tmp / "f", done | {
        "questions.md": "No open questions.\n\n## Answers\nplan: approved\n"}))
    check("pause: approved → planning is over", "step: 6d" not in r.stdout, r.stdout)
    r = state(mkrun(tmp / "g", done | {"config.json": config(
        humanReadablePlan="generate")}))
    check("generate: written → planning is over", "step: 6d" not in r.stdout, r.stdout)


def case_late_decisions(tmp: Path) -> None:
    """A question found at 6d comes after answers and a Fix log already exist, so
    neither may hide that it is unanswered, or answered and not in the plan."""
    late = "plan-human-questions.md"
    batch = "1. Keep old rows?\n   a) yes\n   b) no\n   recommended: a\n"
    files: dict[str, str | None] = {
        "config.json": config(humanReadablePlan="pause"), "task.md": TASK,
        "plan.md": PLAN + "\n## Fix log\nx → y\nPLAN_FIXED fixed=1 new_paths=no\n",
        "questions.md": ANSWERED, "plan-validation.md": VALID, late: batch}
    run = mkrun(tmp / "a", files)
    expect("unanswered → ask", run, "6d", "undecided questions", 1)
    expect("…but only what has no `late:` line yet", run, "6d", "skip any", 1)
    (run / late).write_text(batch + "state: answered\n")
    expect("answered → a second Fix round despite the Fix log", run, "6b",
           "late decisions", 0)
    # The planner died after its first edit: plan.md is newer, nothing is finished.
    rewrite_after(run / "plan.md", run / late)
    expect("…and still owed after an interrupted one", run, "6b", "late decisions", 0)
    # The round finished and added a path, but `state: folded` was never recorded.
    done = (run / "plan.md").read_text()
    (run / "plan.md").write_text(done.replace("new_paths=no", "new_paths=yes"))
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("…whose rerun must keep the unchecked paths", run, "6b",
           "must say new_paths=yes", 0)
    (run / "plan.md").write_text(done)
    (run / late).write_text(batch + "state: answered\nstate: folded\n")
    expect("folded → the writer again", run, "6d", "writer", 0)
    (run / "plan-human.md").write_text("# The plan\n")
    expect("…even when an earlier plan-human.md exists", run, "6d", "outdated", 0)
    (run / late).write_text(batch + "state: folded\nstate: done\n")
    rewrite_after(run / late, run / "plan-human.md")
    expect("done → approval, though plan-human.md did not have to change", run,
           "6d", "approval outstanding", 1)
    (run / late).write_text("Drop the CSV export.\nstate: answered\n")
    expect("a change asked for at the hold → Fix round", run, "6b", "late", 0)
    auto = json.loads(config()) | {"autopilot": True}
    expect("autopilot settles them itself", mkrun(tmp / "b", files | {
        "config.json": json.dumps(auto)}), "6d", "take the recommendations", 0)
    off = mkrun(tmp / "c", files | {"config.json": config(),
                                    late: batch + "state: folded\n",
                                    "briefs/impl-ws1-r1.md": BRIEF})
    expect("human plan off: folded is enough", off, "7", "implementer", 0)


def case_pass_two_findings_come_before_the_human_plan(tmp: Path) -> None:
    fixed = PLAN + "\n## Fix log\nx → y\nPLAN_FIXED fixed=1 new_paths=yes\n"
    files: dict[str, str | None] = {
        "config.json": config(humanReadablePlan="pause"), "task.md": TASK,
        "plan.md": fixed, "questions.md": ANSWERED, "plan-validation.md": NEEDS_FIX}
    run = mkrun(tmp / "a", files)
    rewrite_after(run / "plan-validation.md", run / "plan.md")
    expect("pass 2 found errors → Fix round before the writer", run, "6c",
           "Fix mode", 0)
    # That round is cut off halfway: plan.md is newer and has a Fix log already.
    (run / "plan.md").write_text(PLAN + "\n## Fix log\nx → y\nPLAN_FIXING\n")
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("…and still owed, new paths included, once interrupted", run, "6c",
           "must say new_paths=yes", 0)
    (run / "plan.md").write_text(fixed)
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("…and its new paths are validated before the writer", run, "6c",
           "PLAN VALIDATOR", 0)
    # The user took a cut, reversed it at the hold, and a later round is cut off.
    reversed_ = ANSWERED + "scope: B — drop CSV\nlate: keep CSV; replaces scope B\n"
    (run / "questions.md").write_text(reversed_)
    (run / "plan.md").write_text(PLAN + "\n## Fix log\nscope: chose B → dropped\n"
                                 "PLAN_FIXING\n")
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("a replayed scope choice brings the decision that replaced it", run, "6b",
           "`late:` lines", 0)
    # The planner's own spawn logs the cut, with no resume in between.
    run = mkrun(tmp / "spawn", files | {"plan-validation.md": SCOPE_CUT})
    rewrite_after(run / "plan-validation.md", run / "plan.md")
    spawn_gap(Run(run), "planner")
    (run / "plan.md").write_text(fixed.replace("new_paths=yes", "new_paths=no"))
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("a cut is logged before the next planner starts", run, "6d", "writer", 0)
    # Pass 2 named a cut, which is logged; a late Fix round then touches plan.md.
    run = mkrun(tmp / "b", files | {"plan-validation.md": SCOPE_CUT})
    rewrite_after(run / "plan-validation.md", run / "plan.md")
    expect("a cut pass 2 named → the writer, not the relay", run, "6d", "writer", 0)
    (run / "plan.md").write_text(fixed.replace("new_paths=yes", "new_paths=no"))
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("…and a later Fix round does not reopen it", run, "6d", "writer", 0)


def case_open_design_rows_are_asked(tmp: Path) -> None:
    files: dict[str, str | None] = {
        "config.json": config(), "task.md": TASK, "plan.md": PLAN,
        "plan-validation.md": VALID,
        "plan-triage.md": "CONFIRMED 0 · WRONG 0 · SETTLED 0 · OPEN 2\n",
        "questions.md": "# Open questions\n\nNo open questions.\n"}
    expect("OPEN design rows → step 6, even with no planner question",
           mkrun(tmp / "a", files), "6", "OPEN row", 1)
    expect("their `design:` answer is folded into the plan", mkrun(
        tmp / "b", files | {"questions.md": "No open questions.\n\n## Answers\n"
                                            "design: OPEN 1 — keep one queue\n"
                                            "design: OPEN C2 — cap it at 50\n"}),
        "6b", "design: OPEN C2 — cap it at 50", 0)
    expect("one card may settle several rows", mkrun(
        tmp / "d", files | {"questions.md": "No open questions.\n\n## Answers\n"
                                            "design: OPEN 1, C2 — keep one queue\n"}),
        "6b", "design: OPEN 1, C2", 0)
    expect("a first batch of cards leaves the other OPEN row owed", mkrun(
        tmp / "e", files | {"questions.md": "No open questions.\n\n## Answers\n"
                                            "design: OPEN 1 — keep one queue\n"
                                            "design: OPEN 1 — keep one queue\n"}),
        "6", "still unanswered (1)", 1)
    expect("…and so does one that never reached the numbered questions", mkrun(
        tmp / "i", files | {"questions.md": "# Open questions\n\n1. Round up?\n"
                                            "2. Keep it?\n\n## Answers\n"
                                            "design: OPEN 1, C2 — keep one queue\n"
                                            "1. recommendation accepted\n"}),
        "6", "four cards at most, the rest on the next turn) — one card per question "
             "of questions.md still unanswered (2)", 1)
    asked = "# Open questions\n\n1. Round up?\n2. Keep it?\n\n## Answers\n"
    expect("a blank answer, or one outside ## Answers, settles nothing", mkrun(
        tmp / "j", files | {"questions.md": asked + "1. \n2.\n\n## Notes\n1. see spec\n"
                                            "design: OPEN 1, C2 — an example\n"}),
        "6", "still unanswered (1, 2); and one card per OPEN row of plan-triage.md "
             "still unanswered (2)", 1)
    expect("a second ## Answers block counts too", mkrun(
        tmp / "k", files | {"questions.md": asked + "1. up\n\n## Notes\nx\n\n"
                                            "## Answers\n2. keep\n"
                                            "design: OPEN 1, C2 — one queue\n"}),
        "6b", "design: OPEN 1, C2", 0)
    expect("a section merely named like ## Answers settles nothing", mkrun(
        tmp / "l", files | {"questions.md": asked.replace(
            "## Answers", "## Answers pending") + "1. up\n2. keep\n"
            "design: OPEN 1, C2 — one queue\n"}),
        "6", "then one per question in questions.md; and one card per OPEN row", 1)
    expect("a heading noting its round counts", mkrun(
        tmp / "m", files | {"questions.md": asked + "1. up\n\n"
                                            "## Answers (6d hold)\n2. keep\n\n"
                                            "## Answers — round 3\n"
                                            "design: OPEN 1, C2 — one queue\n"}),
        "6b", "design: OPEN 1, C2", 0)
    noted = mkrun(tmp / "n", files | {
        "questions.md": asked + "1. up\n2. keep\ndesign: OPEN 1, C2 — one queue\n\n"
                                "## Notes\n3. an example\ndesign: a stale idea\n"})
    action = str((plan_next(Run(noted)) or ("", "", ""))[2])
    check("the Fix round is given the answers and not the notes after them",
          "2. keep" in action and "example" not in action and "stale" not in action,
          action)
    expect("a CONFIRMED finding's answer settles no OPEN row", mkrun(
        tmp / "f", files | {"questions.md": "No open questions.\n\n## Answers\n"
                                            "design: open the queue lazily\n"
                                            "design: OPEN the queue lazily\n"
                                            "design: finding 4, keep it\n"}),
        "6", "still unanswered (2)", 1)
    expect("an answer cut off before its choice settles nothing", mkrun(
        tmp / "g", files | {"questions.md": "No open questions.\n\n## Answers\n"
                                            "design: OPEN 1\n"
                                            "design: OPEN 1, C2 —\n"
                                            "design: OPEN 1 C2 — no comma\n"
                                            "design: OPEN 1, C2 - a hyphen\n"
                                            "design: keep one queue\n"}),
        "6", "still unanswered (2)", 1)
    expect("a run already implementing is not sent back for old wording", mkrun(
        tmp / "h", files | {
            "plan.md": PLAN + "\n## Fix log\n- folded\n",
            "implementer-ws1-r1.md": "DONE\n",
            "questions.md": asked + "Round up, keep it.\ndesign: keep one queue\n"}),
        "10", "brief missing", 0)
    auto = json.loads(config()) | {"autopilot": True}
    expect("autopilot decides them itself, and says so", mkrun(
        tmp / "c", files | {"config.json": json.dumps(auto)}),
        "6", "take the one you recommend", 0)


def case_design_fold_before_validation(tmp: Path) -> None:
    """Step 6b: a CONFIRMED design row is always folded, and an answer other than
    an accepted recommendation changes the plan. The first validator pass already
    ran at 4a, so what is left to decide here is only whether a Fix round is owed
    before the plan is dispatched — and until `## Fix log` exists it is."""
    none_asked = "# Open questions\n\nNo open questions.\n"
    picked = QUESTIONS + "\n## Answers\n1. no — keep rounding half-even\n"
    rows: list[tuple[str, dict[str, str | None], str, str, int]] = [
        ("CONFIRMED rows, nothing asked, no Fix log → 6b Fix round",
         {"questions.md": none_asked, "plan-triage.md": "CONFIRMED 2 · WRONG 0 · "
          "SETTLED 0 · OPEN 0\n"}, "6b", "2 CONFIRMED design row(s)", 0),
        ("an accepted recommendation folds nothing → dispatch",
         {"questions.md": ANSWERED}, "7", "FRESH sonnet implementer", 0),
        ("a non-recommended answer, no Fix log → 6b Fix round",
         {"questions.md": picked}, "6b", "keep rounding half-even", 0),
        # The reported block: the coordinator echoed the option after the phrase.
        ("an accepted recommendation with its label and a note → dispatch",
         {"questions.md": OPTIONED + "\n## Answers\n1. recommendation accepted — "
          "round half-up (after the user weighed half-even)\n"},
         "7", "FRESH sonnet implementer", 0),
        ("the recommended option repeated verbatim → dispatch",
         {"questions.md": OPTIONED + "\n## Answers\n1. round half-up\n"},
         "7", "FRESH sonnet implementer", 0),
        ("the other option repeated verbatim → 6b Fix round",
         {"questions.md": OPTIONED + "\n## Answers\n1. round half-even\n"},
         "6b", "1. round half-even", 0),
        ("an option differing from the recommendation only in case → 6b Fix round",
         {"questions.md": OPTIONED.replace("round half-even", "Round Half-Up")
          + "\n## Answers\n1. Round Half-Up\n"}, "6b", "1. Round Half-Up", 0),
        ("an option differing only by a trailing period → 6b Fix round",
         {"questions.md": OPTIONED.replace("round half-even", "round half-up.")
          + "\n## Answers\n1. round half-up.\n"}, "6b", "1. round half-up.", 0),
        ("the phrase inside a longer answer is not an acceptance → 6b Fix round",
         {"questions.md": OPTIONED + "\n## Answers\n1. no recommendation accepted, "
          "round half-even\n"}, "6b", "no recommendation accepted", 0),
        ("CONFIRMED rows with a Fix log → dispatch",
         {"questions.md": none_asked, "plan.md": PLAN + "\n## Fix log\nx → y\n"
          "PLAN_FIXED fixed=1 new_paths=no\n",
          "plan-triage.md": "CONFIRMED 1 · WRONG 0 · SETTLED 0 · OPEN 0\n"},
         "7", "FRESH sonnet implementer", 0),
    ]
    rows.append(("CONFIRMED rows, Fix round cut off → 6b again",
                 {"questions.md": none_asked, "plan.md": PLAN + "\n## Fix log\n"
                  "PLAN_FIXING\n", "plan-triage.md": "CONFIRMED 1 · WRONG 0 · "
                  "SETTLED 0 · OPEN 0\n"}, "6b", "1 CONFIRMED design row(s)", 0))
    for i, (name, files, step, needle, code) in enumerate(rows):
        run = mkrun(tmp / str(i), {"task.md": TASK, "plan.md": PLAN,
                                   "plan-validation.md": VALID,
                                   "briefs/impl-ws1-r1.md": BRIEF, **files})
        expect(name, run, step, needle, code)


def case_autopilot_skips_user_stops_on_resume(tmp: Path) -> None:
    """`--autopilot` skips the relay and the scope card. The spawn gate reads
    plan_next, so a resume that still parked on them would tell the coordinator
    to ask what the gate lets it skip."""
    auto = json.loads(config())
    auto["autopilot"] = True
    expect("autopilot: validator due at 4a, before the relay it would skip",
           mkrun(tmp / "a", {"config.json": json.dumps(auto), "task.md": TASK,
                             "plan.md": PLAN, "questions.md": QUESTIONS}),
           "4a", "VALIDATOR", 0)
    expect("autopilot: unanswered relay, validated → dispatch",
           mkrun(tmp / "c", {"config.json": json.dumps(auto), "task.md": TASK,
                             "plan.md": PLAN, "questions.md": QUESTIONS,
                             "plan-validation.md": VALID,
                             "briefs/impl-ws1-r1.md": BRIEF}),
           "7", "FRESH sonnet implementer", 0)
    expect("autopilot: unanswered scope cut → dispatch",
           mkrun(tmp / "b", {"config.json": json.dumps(auto), "task.md": TASK,
                             "plan.md": PLAN, "questions.md": ANSWERED,
                             "plan-validation.md": SCOPE_CUT,
                             "briefs/impl-ws1-r1.md": BRIEF}),
           "7", "FRESH sonnet implementer", 0)


def case_needs_fix_without_fix_log(tmp: Path) -> None:
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": NEEDS_FIX})
    expect("PLAN_NEEDS_FIX and no Fix log → step 6c, Fix mode", run,
           "6c", "Fix mode", 0)


def case_fix_log_present_moves_on(tmp: Path) -> None:
    """A `## Fix log` in plan.md is what distinguishes "needs fixing" from "was
    fixed"; without it the resume would loop on a fix that already happened."""
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN + "\n## Fix log\nclaim → fix\n",
                      "questions.md": ANSWERED, "plan-validation.md": NEEDS_FIX,
                      "briefs/impl-ws1-r1.md": BRIEF})
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("PLAN_NEEDS_FIX with a Fix log → step 7, dispatch", run,
           "7", "FRESH sonnet implementer", 0)


def case_design_fix_log_does_not_answer_the_validator(tmp: Path) -> None:
    """The 6b design round writes `## Fix log` before the validator runs. A
    PLAN_NEEDS_FIX after it is still owed its own round: only a plan rewritten
    after the validation can have answered it — and once it is, the run moves on."""
    plan = PLAN + "\n## Fix log\ndesign 1 → split WS-1\nPLAN_FIXED fixed=1\n"
    files: dict[str, str | None] = {
        "task.md": TASK, "plan.md": plan, "questions.md": ANSWERED,
        "plan-triage.md": "CONFIRMED 1 · WRONG 0 · SETTLED 0 · OPEN 0\n",
        "plan-validation.md": NEEDS_FIX, "briefs/impl-ws1-r1.md": BRIEF}
    run = mkrun(tmp, files)
    rewrite_after(run / "plan-validation.md", run / "plan.md")
    expect("6b Fix log, then PLAN_NEEDS_FIX → step 6c, Fix mode", run,
           "6c", "Fix mode", 0)
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("…and once plan.md is rewritten after it → step 7, dispatch", run,
           "7", "FRESH sonnet implementer", 0)


def case_fix_round_with_new_paths_revalidates(tmp: Path) -> None:
    """Pass 2 (6c) exists to check the paths a Fix round introduced, so it is owed
    only when that round said `new_paths=yes`; once it has rewritten the
    validation, the run moves on. `new_paths=no` goes straight to dispatch."""
    fixed = PLAN + "\n## Fix log\nclaim → fix\nPLAN_FIXED fixed=1 new_paths=yes\n"
    files: dict[str, str | None] = {
        "task.md": TASK, "plan.md": fixed, "questions.md": ANSWERED,
        "plan-validation.md": NEEDS_FIX, "briefs/impl-ws1-r1.md": BRIEF}
    run = mkrun(tmp / "yes", files)
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("a Fix round that added paths → step 6c, validator pass 2", run,
           "6c", "VALIDATOR", 0)
    rewrite_after(run / "plan-validation.md", run / "plan.md")
    (run / "plan-validation.md").write_text(VALID)
    rewrite_after(run / "plan-validation.md", run / "plan.md")
    expect("…and once pass 2 rewrote the validation → dispatch", run,
           "7", "FRESH sonnet implementer", 0)
    none = mkrun(tmp / "no", dict(files, **{"plan.md": fixed.replace(
        "new_paths=yes", "new_paths=no")}))
    rewrite_after(none / "plan.md", none / "plan-validation.md")
    expect("a Fix round with new_paths=no needs no second pass → dispatch", none,
           "7", "FRESH sonnet implementer", 0)


def case_pass_two_cut_is_logged_not_asked(tmp: Path) -> None:
    """Pass 2 asks nothing: a `Smaller:` cut it names first is logged to
    decisions-log.md and the run goes on to dispatch, never back to the relay."""
    fixed = PLAN + "\n## Fix log\nclaim → fix\nPLAN_FIXED fixed=1 new_paths=yes\n"
    run = mkrun(tmp, {"task.md": TASK, "plan.md": fixed, "questions.md": ANSWERED,
                      "plan-validation.md": SCOPE_CUT,
                      "briefs/impl-ws1-r1.md": BRIEF})
    rewrite_after(run / "plan-validation.md", run / "plan.md")
    expect("a cut first named by validator pass 2 → dispatch, not the relay", run,
           "7", "FRESH sonnet implementer", 0)
    log = run / "decisions-log.md"
    text = log.read_text() if log.exists() else ""
    check("…and the cut is in decisions-log.md", "fold WS-2 into WS-1" in text, text)
    state(run)
    again = log.read_text() if log.exists() else ""
    check("…once however often the state is read",
          again.count("fold WS-2 into WS-1") == 1, again)


def case_pass_two_reads_the_last_plan_fixed_line(tmp: Path) -> None:
    """Only the newest Fix round says whether paths are unchecked: an earlier
    `new_paths=yes` that a later round superseded owes no second pass."""
    fixed = (PLAN + "\n## Fix log\nclaim → fix\nPLAN_FIXED fixed=1 new_paths=yes\n"
             "second round\nPLAN_FIXED fixed=1 new_paths=no\n")
    run = mkrun(tmp, {"task.md": TASK, "plan.md": fixed, "questions.md": ANSWERED,
                      "plan-validation.md": NEEDS_FIX,
                      "briefs/impl-ws1-r1.md": BRIEF})
    rewrite_after(run / "plan.md", run / "plan-validation.md")
    expect("yes then a later no → the last line rules: dispatch, no pass 2", run,
           "7", "FRESH sonnet implementer", 0)


def case_pass_two_cut_logging_has_two_guards(tmp: Path) -> None:
    """The pass-2 shortcut must not swallow a cut that still needs the user: one
    the validation named BEFORE the Fix round (older than plan.md), and one the
    user already answered. A new cut is logged even after an earlier answer."""
    fixed = PLAN + "\n## Fix log\nclaim → fix\nPLAN_FIXED fixed=1 new_paths=yes\n"
    old = mkrun(tmp / "old", {"task.md": TASK, "plan.md": fixed,
                              "questions.md": ANSWERED,
                              "plan-validation.md": SCOPE_CUT,
                              "briefs/impl-ws1-r1.md": BRIEF})
    rewrite_after(old / "plan.md", old / "plan-validation.md")
    expect("a cut from a validation older than the Fix round is still asked", old,
           "6", "scope selection (fold WS-2 into WS-1)", 1)
    chosen = mkrun(tmp / "chosen", {
        "task.md": TASK, "plan.md": fixed,
        "questions.md": ANSWERED + "scope: A — ship as planned\n",
        "plan-validation.md": SCOPE_CUT, "briefs/impl-ws1-r1.md": BRIEF})
    rewrite_after(chosen / "plan-validation.md", chosen / "plan.md")
    expect("a cut pass 2 adds after a scope answer dispatches, unasked", chosen, "7",
           "FRESH sonnet implementer", 0)
    log = (chosen / "decisions-log.md").read_text()
    check("…and the new cut is still logged", "fold WS-2 into WS-1" in log, log)


def case_validator_findings_fold_into_the_one_round(tmp: Path) -> None:
    """The validator's PLAN_NEEDS_FIX and the user's changed answer are one Fix
    round, not two: the round the answer owes names the findings too."""
    picked = QUESTIONS + "\n## Answers\n1. no — keep rounding half-even\n"
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": picked,
                      "plan-validation.md": NEEDS_FIX})
    r = state(run)
    ok = (r.returncode == 0 and "Fix mode" in r.stdout
          and "keep rounding half-even" in r.stdout
          and "plan-validation.md" in r.stdout)
    check("a changed answer and PLAN_NEEDS_FIX → one Fix round naming both", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


SCOPE_CUT = ("# Plan validation\n\nVerdict: PLAN_VALID\n\n## Smaller / none\n\n"
             "WS-2 exists for symmetry; nothing imports it today.\n\n"
             "A) ship as planned — 2 streams, 6 agents\n"
             "B) fold WS-2 into WS-1 — drops the separate CLI flag — one Fix round\n\n"
             "Recommend: B — same file, sole consumer, already serialised\n\n"
             "Smaller: fold WS-2 into WS-1\n")


def case_scope_cut_gets_its_own_card(tmp: Path) -> None:
    """A named cut has to reach the user as something to answer — inside the one
    step-6 relay batch, since the validator that names it ran at 4a, before the
    relay. It is never a second batch at 6d. The paired `Smaller: none` case below
    is what makes this row mean anything: identical files, one word apart, and
    only this one may stop."""
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": SCOPE_CUT, "briefs/impl-ws1-r1.md": BRIEF})
    r = state(run)
    ok = (r.returncode == 1 and "step: 6 " in r.stdout
          and "step: 6d" not in r.stdout
          and "scope selection (fold WS-2 into WS-1)" in r.stdout)
    check("a `Smaller:` cut is asked inside the step-6 relay, named", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_scope_line_outside_answers_is_not_a_choice(tmp: Path) -> None:
    """Only `## Answers` holds what the user chose. A note that quotes a scope line
    must neither hide the scope card nor start a Fix round nobody picked."""
    noted = ANSWERED + "\n## Notes\n\nscope: B — fold WS-2 into WS-1\n"
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN_2WS, "questions.md": noted,
                      "plan-validation.md": SCOPE_CUT,
                      "briefs/impl-ws1-r1.md": BRIEF, "briefs/impl-ws2-r1.md": BRIEF})
    r = state(run)
    ok = (r.returncode == 1 and "step: 6 " in r.stdout
          and "scope selection (fold WS-2 into WS-1)" in r.stdout
          and "Scope decision:" not in r.stdout)
    check("a `scope:` line outside `## Answers` still asks the scope card", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")
    (run / "plan-validation.md").write_text(VALID)
    r = state(run)
    check("... and with no cut proposed it starts no Fix round",
          r.returncode == 0 and "step: 7" in r.stdout, r.stdout.strip())


def case_smaller_none_is_not_a_decision(tmp: Path) -> None:
    """`none — already minimal` is the common answer. Turning it into a choice
    would make every run ask the user a question with one real option."""
    pv = SCOPE_CUT.replace("Smaller: fold WS-2 into WS-1",
                           "Smaller: none — already minimal, both streams are named")
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": pv, "briefs/impl-ws1-r1.md": BRIEF})
    r = state(run)
    ok = (r.returncode == 0 and "step: 7" in r.stdout
          and "scope selection" not in r.stdout)
    check("`Smaller: none` asks nothing and dispatches", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_accepted_cut_that_was_never_applied(tmp: Path) -> None:
    """The failure the whole selection exists to prevent, one step later: the user
    said B, the session died, and the plan still has two streams. Fix mode logs
    `scope: chose …` into plan.md, so its absence is the evidence."""
    answered = ANSWERED + "scope: B — fold WS-2 into WS-1\n"
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN_2WS, "questions.md": answered,
                      "plan-validation.md": SCOPE_CUT,
                      "briefs/impl-ws1-r1.md": BRIEF, "briefs/impl-ws2-r1.md": BRIEF})
    expect("an accepted cut with no Fix-log entry routes to the 6b Fix round, not "
           "dispatch", run, "6b", "Scope decision: B — fold WS-2 into WS-1", 0)


def case_applied_cut_dispatches(tmp: Path) -> None:
    """The discriminating half: once the Fix log records the choice, the same
    answered questions must dispatch instead of re-fixing forever."""
    answered = ANSWERED + "scope: B — fold WS-2 into WS-1\n"
    plan = PLAN + "\n## Fix log\nscope: chose B → folded WS-2 into WS-1\n"
    run = mkrun(tmp, {"task.md": TASK, "plan.md": plan, "questions.md": answered,
                      "plan-validation.md": SCOPE_CUT, "briefs/impl-ws1-r1.md": BRIEF})
    expect("a logged cut dispatches the surviving stream", run,
           "7", "FRESH sonnet implementer", 0)


def case_ship_as_planned_dispatches(tmp: Path) -> None:
    """Answering A is a real answer and must not be mistaken for an unapplied cut
    — there is nothing to apply, so no Fix round and no `scope: chose` line."""
    answered = ANSWERED + "scope: A — ship as planned\n"
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": answered,
                      "plan-validation.md": SCOPE_CUT, "briefs/impl-ws1-r1.md": BRIEF})
    expect("choosing A dispatches without a Fix round", run,
           "7", "FRESH sonnet implementer", 0)


def case_no_open_questions_needs_no_answers_section(tmp: Path) -> None:
    """Taken from real runs: 3 of 10 have no `## Answers` at all, every one of them a
    `No open questions.` plan. Step 6 sends the go line and continues in the same
    turn, so there is nothing to append — and reading that as "the user has not
    replied" parks the resume on a decision point that never existed."""
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN,
                      "questions.md": "# Open questions\n\nNo open questions.\n",
                      "plan-validation.md": VALID, "briefs/impl-ws1-r1.md": BRIEF})
    expect("`No open questions.` and no ## Answers still dispatches", run,
           "7", "FRESH sonnet implementer", 0)


def case_a_cut_holds_even_with_no_questions(tmp: Path) -> None:
    """The discriminating half: the shortcut above must key on there being nothing
    to decide, not on the questions list alone. A named cut is something to decide."""
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN,
                      "questions.md": "# Open questions\n\nNo open questions.\n",
                      "plan-validation.md": SCOPE_CUT, "briefs/impl-ws1-r1.md": BRIEF})
    expect("a scope cut still blocks a run with no questions, inside the relay", run,
           "6", "scope selection (fold WS-2 into WS-1)", 1)


def case_answers_then_no_report(tmp: Path) -> None:
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": VALID, "briefs/impl-ws1-r1.md": BRIEF})
    expect("answers in, brief written, no report → step 7, fresh implementer", run,
           "7", "FRESH sonnet implementer", 0)


def case_blocked_implementer_needs_the_user(tmp: Path) -> None:
    blocked = ("# Report\n\n```\nstatus: blocked\nconfidence: low — nothing ran\n"
               "question: which rounding mode?\n```\n")
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": VALID, "briefs/impl-ws1-r1.md": BRIEF,
                      "implementer-ws1-r1.md": blocked})
    expect("a blocked implementer exits 1 — its question is not the coordinator's",
           run, "8", "implementer blocked", 1)


def case_done_then_verifier(tmp: Path) -> None:
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": VALID, "briefs/impl-ws1-r1.md": BRIEF,
                      "implementer-ws1-r1.md": DONE_REPORT})
    expect("status: done and no verifier → step 8, spawn the verifier", run,
           "8", "VERIFIER", 0)


def case_cannot_run_needs_the_user(tmp: Path) -> None:
    """CANNOT_RUN is an environment fault. Sending it to an implementer as "your
    tests failed" is the specific mistake SKILL.md step 8a names, so it exits 1."""
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": VALID, "briefs/impl-ws1-r1.md": BRIEF,
                      "implementer-ws1-r1.md": DONE_REPORT,
                      "verifier-r1.md": "OUTCOME: CANNOT_RUN\n\npytest: not found\n"})
    expect("CANNOT_RUN exits 1 and is not called a code failure", run,
           "8", "not a code failure", 1)


def case_missing_reviewer_is_named(tmp: Path) -> None:
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": VALID, "briefs/impl-ws1-r1.md": BRIEF,
                      "implementer-ws1-r1.md": DONE_REPORT,
                      "verifier-r1.md": "OUTCOME: PASS\n\npytest -q → exit 0\n",
                      "review-r1-code.md": "VERDICT: APPROVE\n"})
    r = state(run)
    ok = (r.returncode == 0 and "step: 9" in r.stdout
          and "security" in r.stdout and "perf" in r.stdout)
    check("outstanding reviewers are named, not just counted", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_flags_remove_a_reviewer_from_the_expected_set(tmp: Path) -> None:
    """The discriminating half of the previous case: with the flag set, the same
    file set is *complete*, so the next action is triage rather than a respawn.

    config.json carries the flags as run_config.py resolves them: the options,
    not task.md, decide, since the options card can turn a flagged-off review
    back on (test_review_briefs covers that and the no-option fallback)."""
    flags = "Apply stacked coupons.\n\nflags: --no-security-review, --no-perf-review\n"
    run = mkrun(tmp, {"config.json": config(securityReview="off", perfReview="off"),
                      "task.md": flags, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": VALID, "briefs/impl-ws1-r1.md": BRIEF,
                      "implementer-ws1-r1.md": DONE_REPORT,
                      "verifier-r1.md": "OUTCOME: PASS\n\npytest -q → exit 0\n",
                      "review-r1-code.md": "VERDICT: APPROVE\n"})
    r = state(run)
    ok = (r.returncode == 0 and "step: 10" in r.stdout
          and "triage" in r.stdout and "security" not in r.stdout)
    check("--no-security-review makes a missing security review not outstanding",
          ok, f"exit={r.returncode} out={r.stdout.strip()!r}")


def approved_run(tmp: Path, tri: str) -> Path:
    return mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                       "plan-validation.md": VALID, "briefs/impl-ws1-r1.md": BRIEF,
                       "implementer-ws1-r1.md": DONE_REPORT,
                       "verifier-r1.md": "OUTCOME: PASS\n\npytest -q → exit 0\n",
                       "review-r1-code.md": "VERDICT: APPROVE\n",
                       "review-r1-security.md": "VERDICT: APPROVE\n",
                       "review-r1-perf.md": "VERDICT: APPROVE\n",
                       "triage-r1.md": tri})


def case_approved_reaches_the_ledger(tmp: Path) -> None:
    """`VERDICT: APPROVED rows=3 demoted=1 …` — the token has to survive its own
    tail. Asserted on the printed stream line ending exactly at `APPROVED`, because
    the *routing* decision here would come out the same either way: anything that
    is neither NEEDS_REWORK nor STOP falls through to approved."""
    run = approved_run(tmp, "# Triage\n\nVERDICT: APPROVED rows=3 demoted=1 notes=0\n")
    r = state(run)
    ok = (r.returncode == 0 and "step: 11" in r.stdout
          and "LEDGER WRITER" in r.stdout and "triage APPROVED\n" in r.stdout)
    check("APPROVED with a routing tail → step 11, ledger then final report", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_needs_rework_writes_the_next_brief(tmp: Path) -> None:
    run = approved_run(tmp, "# Triage\n\nVERDICT: NEEDS_REWORK rows=2 rework_brief=x\n")
    expect("NEEDS_REWORK at r1 → step 10, write impl-ws1-r2.md", run,
           "10", "impl-ws1-r2.md", 0)


def rework_rounds(run: Path, upto: int) -> None:
    """Add fully-reviewed NEEDS_REWORK rounds 2..upto to an approved run."""
    for rnd in range(2, upto + 1):
        (run / "briefs" / f"impl-ws1-r{rnd}.md").write_text(BRIEF)
        (run / f"implementer-ws1-r{rnd}.md").write_text(DONE_REPORT)
        (run / f"verifier-r{rnd}.md").write_text("OUTCOME: PASS\n")
        for axis in ("code", "security", "perf"):
            (run / f"review-r{rnd}-{axis}.md").write_text("VERDICT: APPROVE\n")
        (run / f"triage-r{rnd}.md").write_text("VERDICT: NEEDS_REWORK rows=1\n")


def case_rework_cap_stops(tmp: Path) -> None:
    """Three reworks is the default cap; a fourth NEEDS_REWORK means the plan or
    the spec is wrong, and that is the user's call, not another round. Both edges
    are asserted — a case that checked only the STOP would pass just as happily
    with a cap of ten, and would not notice the cap moving again."""
    run = approved_run(tmp, "# Triage\n\nVERDICT: APPROVED rows=0\n")
    rework_rounds(run, 3)
    expect("a third NEEDS_REWORK is still a rework round", run,
           "10", "impl-ws1-r4.md", 0)
    rework_rounds(run, 4)
    expect("a fourth NEEDS_REWORK exits 1 and says STOP", run, "10", "STOP", 1)


def case_rework_cap_is_configurable(tmp: Path) -> None:
    """The repo's `.teamlead.json` wins over the default, the same precedence
    adrPath uses. Asserted as a counterfactual on one unchanged file set: it is a
    rework round, then the config alone turns it into a STOP."""
    run = approved_run(tmp, "# Triage\n\nVERDICT: APPROVED rows=0\n")
    rework_rounds(run, 2)
    expect("round 2 is a rework round under the default cap", run,
           "10", "impl-ws1-r3.md", 0)
    repo = tmp / "repo"
    repo.mkdir()
    (repo / ".teamlead.json").write_text('{"reworkCap": 1}\n')
    (run / "repo.txt").write_text(f"{repo}\n")
    expect("the same file set STOPs once .teamlead.json sets reworkCap=1", run,
           "10", "STOP", 1)


def case_bad_rework_cap_falls_back(tmp: Path) -> None:
    """A stopping rule that raises is worse than one that is merely not the number
    you configured, so every unusable value falls back to the default. `true` is in
    the list because bool is an int in Python and would otherwise cap at 1."""
    run = approved_run(tmp, "# Triage\n\nVERDICT: APPROVED rows=0\n")
    rework_rounds(run, 2)
    repo = tmp / "repo"
    repo.mkdir()
    (run / "repo.txt").write_text(f"{repo}\n")
    for body in ('{"reworkCap": 0}', '{"reworkCap": true}', '{"reworkCap": "3"}',
                 '{"reworkCap": -1}', '{not json', '{}'):
        (repo / ".teamlead.json").write_text(body)
        expect(f"reworkCap {body} falls back to the default", run,
               "10", "impl-ws1-r3.md", 0)


def case_global_config_sets_the_cap(tmp: Path) -> None:
    """The global tier — $TEAMLEAD_HOME/config.json — is a cap source in its own
    right, and had no coverage while it was the plugin's own file with no way to
    point it elsewhere. Three assertions on one unchanged file set, so each one
    discriminates: the global config alone turns a rework round into a STOP; a
    repo `.teamlead.json` outranks it in the other direction; and a repo value
    that is not a usable cap falls through to the global one rather than
    shadowing it with the built-in default. That last edge is the whole reason
    `paths.setting` keeps searching past an invalid value."""
    run = approved_run(tmp, "# Triage\n\nVERDICT: APPROVED rows=0\n")
    rework_rounds(run, 2)
    home = tmp / "home"
    home.mkdir()
    (home / "config.json").write_text('{"reworkCap": 1}\n')
    expect("the global config alone STOPs a round the default would allow", run,
           "10", "STOP", 1, home=home)

    repo = tmp / "repo"
    repo.mkdir()
    (repo / ".teamlead.json").write_text('{"reworkCap": 9}\n')
    (run / "repo.txt").write_text(f"{repo}\n")
    expect("the repo's .teamlead.json outranks the global config", run,
           "10", "impl-ws1-r3.md", 0, home=home)

    (repo / ".teamlead.json").write_text('{"reworkCap": "nine"}\n')
    expect("an unusable repo value falls through to the global config, not the "
           "default", run, "10", "STOP", 1, home=home)


def case_two_workstreams_report_the_blocked_one(tmp: Path) -> None:
    """With two streams the phase files carry `ws<N>-`; WS-1 is finished and WS-2
    has only its brief, so the next action has to be WS-2's."""
    run = mkrun(tmp, {
        "task.md": TASK, "plan.md": PLAN_2WS, "questions.md": ANSWERED,
        "plan-validation.md": VALID,
        "briefs/impl-ws1-r1.md": BRIEF, "briefs/impl-ws2-r1.md": BRIEF,
        "implementer-ws1-r1.md": DONE_REPORT,
        "verifier-ws1-r1.md": "OUTCOME: PASS\n",
        "review-ws1-r1-code.md": "VERDICT: APPROVE\n",
        "review-ws1-r1-security.md": "VERDICT: APPROVE\n",
        "review-ws1-r1-perf.md": "VERDICT: APPROVE\n",
        "triage-ws1-r1.md": "VERDICT: APPROVED rows=0\n"})
    r = state(run)
    ok = (r.returncode == 0 and "step: 7" in r.stdout and "WS-2" in r.stdout
          and "WS-1 r1: impl DONE" in r.stdout and "triage APPROVED" in r.stdout)
    check("ws-qualified names resolve; the unfinished stream sets the next action",
          ok, f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_missing_status_block_is_not_a_verdict(tmp: Path) -> None:
    """Straight from a real run: 3 of 4 round-1 reports ship with no fenced `status:`
    block, and `routing_line` then falls back to the first prose line. Its first word
    read as the status, so a report saying nothing routable printed `impl added`. The
    honest rendering is "(no routing line)", and the round still moves to the
    verifier — an unroutable report is not a blocked one."""
    prose = ("# Implementer report — WS-1 — round 1\n\n## Summary\nadded the lookup "
             "table and a test for it.\n\n## Refactor requests\nnone\n")
    run = mkrun(tmp, {"task.md": TASK, "plan.md": PLAN, "questions.md": ANSWERED,
                      "plan-validation.md": VALID, "briefs/impl-ws1-r1.md": BRIEF,
                      "implementer-ws1-r1.md": prose})
    r = state(run)
    ok = (r.returncode == 0 and "step: 8" in r.stdout
          and "impl (no routing line)" in r.stdout and "impl ADDED" not in r.stdout)
    check("a report with no status block is not routed on its prose", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_unreadable_triage_is_not_approval(tmp: Path) -> None:
    """The same gap one phase later, where it is dangerous rather than untidy: real
    triage files exist with no `VERDICT:` line, and falling through to "not
    NEEDS_REWORK, therefore approved" would ship an unreviewed stream."""
    run = approved_run(tmp, "# Triage\n\nAll three reviewers approved the diff.\n\n"
                            "## Rework count\n1\n")
    r = state(run)
    ok = (r.returncode == 0 and "step: 10 — triage verdict unreadable" in r.stdout
          and "LEDGER WRITER" not in r.stdout)
    check("a triage with no VERDICT line is not read as approval", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


# The on-disk shape from roles/triage.md:70 — and the shape all ten recorded runs
# actually use. The `rereview=` field belongs to triage's spoken return line, which
# a resumed coordinator no longer has, so nothing here may depend on it.
REWORK_TRIAGE = ("# Triage — round 1\n\nVerdict: NEEDS_REWORK\n\n"
                 "## Re-review set\n"
                 "code: re-run — always\n"
                 "security: re-run — the rework edits the validation phase\n"
                 "perf: carried — APPROVED (carried from round 1), no loop added\n\n"
                 "## Rework count\n1\n")


def rework_round(run: Path, axes: tuple[str, ...]) -> None:
    """Give WS-1 a round 2 whose reviews are exactly `axes`."""
    (run / "briefs" / "impl-ws1-r2.md").write_text(BRIEF)
    (run / "implementer-ws1-r2.md").write_text(DONE_REPORT)
    (run / "verifier-r2.md").write_text("OUTCOME: PASS\n")
    for axis in axes:
        (run / f"review-r2-{axis}.md").write_text("VERDICT: APPROVE\n")


def case_carried_axis_is_not_outstanding(tmp: Path) -> None:
    """A rework round is deliberately reviewed by a narrower set — code plus the
    specialists triage said to re-run. `perf: carried` is a recorded verdict, not a
    gap, so demanding it back leaves a finished stream stuck at step 9 forever."""
    run = approved_run(tmp, REWORK_TRIAGE)
    rework_round(run, ("code", "security"))
    r = state(run)
    ok = (r.returncode == 0 and "step: 10" in r.stdout
          and "triage-r2.md" in r.stdout and "perf" not in r.stdout)
    check("a `carried` axis is not an outstanding review", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_rerun_axis_is_still_required(tmp: Path) -> None:
    """The discriminating half: narrowing the set must not empty it. The same
    section says security re-runs, so its absence is genuinely outstanding — and
    reading the set from triage's *return* line instead of this section would have
    hidden it, that line never being written to disk."""
    run = approved_run(tmp, REWORK_TRIAGE)
    rework_round(run, ("code",))
    r = state(run)
    ok = (r.returncode == 0 and "step: 9" in r.stdout
          and "security" in r.stdout and "perf" not in r.stdout)
    check("a `re-run` axis is still required when absent", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_no_rereview_section_keeps_every_axis(tmp: Path) -> None:
    """A triage file with no such section says nothing about the next round, and
    `triage.md:45` settles which way to guess: unsure means re-run, because a wrong
    "carried" costs a missed defect and a wrong "re-run" costs a few minutes. So a
    malformed triage leaves all three expected rather than quietly excusing two."""
    run = approved_run(tmp, "# Triage — round 1\n\nVerdict: NEEDS_REWORK\n\n"
                            "## Rework count\n1\n")
    rework_round(run, ("code",))
    r = state(run)
    ok = (r.returncode == 0 and "step: 9" in r.stdout
          and "security" in r.stdout and "perf" in r.stdout)
    check("no `## Re-review set` section → every axis stays expected", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_code_axis_never_carries(tmp: Path) -> None:
    """`triage.md:41` makes code re-run unconditionally — it owns conformance and the
    TDD discipline, and a rework's commits are exactly what nobody has checked. A
    triage that carries it anyway is malformed, and template drift is not
    hypothetical here: a recorded run already writes a basis line the template does
    not describe. So the one gate that must never be skipped is not left to the
    file's wording."""
    tri = ("# Triage — round 1\n\nVerdict: NEEDS_REWORK\n\n## Re-review set\n"
           "code: carried — APPROVED (carried from round 1)\n"
           "security: carried — APPROVED (carried from round 1)\n"
           "perf: carried — APPROVED (carried from round 1)\n\n"
           "## Rework count\n1\n")
    run = approved_run(tmp, tri)
    rework_round(run, ())
    r = state(run)
    ok = (r.returncode == 0 and "step: 9" in r.stdout
          and "(code)" in r.stdout and "security" not in r.stdout)
    check("`code: carried` is ignored — code review is never skipped", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_unparseable_basis_still_means_re_run(tmp: Path) -> None:
    """Verbatim from a recorded run: `perf: sanity pass again for WS-2 — …`. It means
    re-run and matches neither template keyword, so a parser keyed on `re-run` drops
    a reviewer the coordinator is about to spawn. Only `carried` may narrow."""
    tri = ("# Triage — round 1\n\nVerdict: NEEDS_REWORK\n\n## Re-review set\n"
           "code: re-run — always\n"
           "security: carried — APPROVED (carried from round 1)\n"
           "perf: sanity pass again for WS-2 — it loops over `codes`\n\n"
           "## Rework count\n1\n")
    run = approved_run(tmp, tri)
    rework_round(run, ("code",))
    r = state(run)
    ok = (r.returncode == 0 and "step: 9" in r.stdout
          and "perf" in r.stdout and "security" not in r.stdout)
    check("a basis line the template did not anticipate still means re-run", ok,
          f"exit={r.returncode} out={r.stdout.strip()!r}")


def case_adjudicated_verifier_fail_stays_adjudicated(tmp: Path) -> None:
    """From a real run: `OUTCOME: FAIL` whose only failing test the commits never
    touched, correctly reviewed anyway and triaged APPROVED_WITH_NOTES. Re-reading
    the FAIL on resume sends the coordinator back to re-decide `touched=no` — a
    judgement already made, recorded, and built on."""
    run = approved_run(tmp, "# Triage\n\nVerdict: APPROVED_WITH_NOTES\n")
    (run / "verifier-r1.md").write_text(
        "OUTCOME: FAIL\n\ntests/legacy/test_old_export.py, touched: no\n")
    expect("a FAIL that triage already ruled on does not reopen step 8", run,
           "11", "LEDGER WRITER", 0)


def case_unadjudicated_verifier_fail_still_stops(tmp: Path) -> None:
    """The discriminating half: with no triage for the round the FAIL is genuinely
    undecided, and `touched=yes|no` is the coordinator's call to make."""
    run = approved_run(tmp, "# Triage\n\nVerdict: APPROVED\n")
    (run / "triage-r1.md").unlink()
    (run / "verifier-r1.md").write_text(
        "OUTCOME: FAIL\n\ntests/legacy/test_old_export.py, touched: no\n")
    expect("an untriaged FAIL is still the coordinator's to adjudicate", run,
           "8", "touched=no", 0)


def case_triage_closes_the_review_phase(tmp: Path) -> None:
    """A triage file is written after reading the reviews, so it settles the phase
    even when a review file is missing — the alternative re-spawns reviewers whose
    findings are already consolidated."""
    run = approved_run(tmp, "# Triage\n\nVERDICT: APPROVED rows=0\n")
    (run / "review-r1-perf.md").unlink()
    expect("triage settles the review phase even with a review file absent", run,
           "11", "LEDGER WRITER", 0)


def case_final_report_ends_the_loop(tmp: Path) -> None:
    run = approved_run(tmp, "# Triage\n\nVERDICT: APPROVED rows=0\n")
    (run / "final-report.md").write_text("# Done\n\nDelivered WS-1.\n")
    expect("final-report.md → the loop is complete", run, "11", "complete", 0)


FOLLOWUP_TASK = ("<!-- teamlead:review-followup -->\nReviewer: Codex\n\n"
                 "flags: none\nfollowup-of: /wt/.teamlead/runs/x/review-followup.md\n"
                 "followup-reviewer: {reviewer}\n")


def followup_done_run(tmp: Path, reviewer: str = "Codex") -> Path:
    run = approved_run(tmp, "# Triage\n\nVERDICT: APPROVED rows=0\n")
    (run / "task.md").write_text(FOLLOWUP_TASK.format(reviewer=reviewer))
    (run / "final-report.md").write_text("# Done\n\nFixed row 1.\n")
    return run


def case_followup_report_owes_the_rereview(tmp: Path) -> None:
    """A review-followup run is not finished by its report: step 11 reruns the
    review it closes, and a resume that called it complete would skip that."""
    run = followup_done_run(tmp)
    expect("follow-up run with a report but no re-review → re-review owed", run,
           "11", f"invoke /teamlead:codex-review {run} (Skill tool)", 0)
    r = state(run)
    check("a Codex-origin follow-up does not add the fallback flag",
          "--opus-code-review" not in r.stdout and "complete" not in r.stdout,
          r.stdout.strip())


def case_followup_opus_origin_keeps_the_fallback(tmp: Path) -> None:
    run = followup_done_run(tmp, "Opus fallback")
    expect("an Opus-fallback follow-up reruns with the fallback kept", run,
           "11", f"{run} --opus-code-review=fallback", 0)


def case_followup_rereview_started_ends_the_loop(tmp: Path) -> None:
    """Only starting the re-review is owed: the runner's attempts log is written
    before Codex is resolved, so even a failed Codex settles it."""
    run = followup_done_run(tmp)
    (run / "review-package").mkdir()
    (run / "review-package" / "codex-review-attempts.log").write_text(
        "2026-10-05T10:00:00Z started\n")
    expect("follow-up run whose re-review started → complete", run,
           "11", "the loop is complete", 0)


def case_followup_review_before_report_is_not_the_rerun(tmp: Path) -> None:
    """A review of this run that ran mid-loop leaves the same files, but earlier
    than the report — it is not step 11's rerun, so the rerun is still owed."""
    run = followup_done_run(tmp)
    (run / "review-package").mkdir()
    log = run / "review-package" / "codex-review-attempts.log"
    log.write_text("2026-10-05T09:00:00Z started\n")
    report = (run / "final-report.md").stat().st_mtime
    os.utime(log, (report - 60, report - 60))
    expect("a review package older than the report → re-review still owed", run,
           "11", "re-review is still owed", 0)


def case_followup_opus_answer_ends_the_loop(tmp: Path) -> None:
    run = followup_done_run(tmp, "Opus fallback")
    (run / "review-package").mkdir()
    (run / "review-package" / "opus-review-r1.md").write_text("| severity |\n")
    expect("follow-up run with an Opus re-review answer → complete", run,
           "11", "the loop is complete", 0)


# --- step 3a, 4a and 5: the steps a stale skill copy silently did not have ---

COMPLEX_Q = QUESTIONS.replace("PLAN_WRITTEN ws=1",
                              "PLAN_WRITTEN ws=1 complex=yes questions=1")
# What run_codex_review.py leaves behind when Codex could not even be started.
ATTEMPT_FAILED = ("2026-09-24T10:30:00 started\n"
                  "2026-09-24T10:30:01 failed: codex not found on PATH\n")


def case_no_config_is_step_3a(tmp: Path) -> None:
    """The m0c-grammar run verbatim in shape: task, plan, questions and a PLAN_VALID
    validation all on disk, and no config.json — the options card never ran, so
    nothing downstream knows whether a plan review was wanted."""
    run = mkrun(tmp, {"config.json": None, "task.md": TASK, "plan.md": PLAN,
                      "questions.md": QUESTIONS, "plan-validation.md": VALID,
                      "briefs/impl-ws1-r1.md": BRIEF})
    expect("no config.json → step 3a, however far the files got", run,
           "3a", "run_config.py", 0)


def case_codex_wanted_but_never_started(tmp: Path) -> None:
    run = mkrun(tmp, {"config.json": config(codexPlanReview="always"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS})
    expect("codexPlanReview=always and no package → step 4, start the Codex review",
           run, "4", "plan_review_package.py", 0)


def case_codex_hard_on_a_simple_plan(tmp: Path) -> None:
    """`hard` means complex=yes only; a simple plan owes no review."""
    run = mkrun(tmp, {"config.json": config(codexPlanReview="hard"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS,
                      "plan-validation.md": VALID})
    expect("codexPlanReview=hard, complex=no → no review owed, on to the relay", run,
           "6", "relay", 1)


def case_codex_hard_on_a_complex_plan(tmp: Path) -> None:
    run = mkrun(tmp, {"config.json": config(codexPlanReview="hard"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": COMPLEX_Q})
    expect("codexPlanReview=hard, complex=yes → the Codex review is owed", run,
           "4", "plan_review_package.py", 0)


def case_package_built_but_never_launched(tmp: Path) -> None:
    """plan_review_package.py writes PROMPT.md before the runner starts, so the
    prompt alone proves only the first of the two commands ran."""
    run = mkrun(tmp, {"config.json": config(codexPlanReview="always"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS,
                      "plan-review-package/PROMPT.md": "review this plan\n"})
    expect("PROMPT.md with no runner attempt → step 4, launch run_codex_review.py",
           run, "4", "run_codex_review.py", 0)


def case_codex_failure_does_not_block(tmp: Path) -> None:
    """The skill is explicit that a Codex failure never blocks dispatch. Having
    *started* it — the runner's attempt record — is the obligation; an answer
    is not. A Codex missing from PATH fails before any events file exists, so
    the attempt record is what proves the try."""
    run = mkrun(tmp, {"config.json": config(codexPlanReview="always"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS,
                      "plan-review-package/PROMPT.md": "review this plan\n",
                      "plan-review-package/plan-review-attempts.log": ATTEMPT_FAILED,
                      "plan-validation.md": VALID})
    expect("a started Codex review with no answer (opus off) → on to the relay", run,
           "6", "relay", 1)


def case_codex_failed_fallback_owed(tmp: Path) -> None:
    run = mkrun(tmp, {"config.json": config(codexPlanReview="always",
                                            opusPlanReview="fallback"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS,
                      "plan-review-package/PROMPT.md": "review this plan\n",
                      "plan-review-package/plan-review-attempts.log": ATTEMPT_FAILED})
    expect("Codex gave no answer and opus=fallback → the fallback is owed", run,
           "5", "plan-reviewer", 0)


def case_answered_review_needs_triage(tmp: Path) -> None:
    run = mkrun(tmp, {"config.json": config(codexPlanReview="always"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS,
                      "plan-review-package/PROMPT.md": "review this plan\n",
                      "plan-review-package/plan-review-r1.md": "1. WS-1 too big\n"})
    expect("a Codex answer with no plan-triage.md → step 5, triage it", run,
           "5", "plan-triage.md", 0)


def case_triaged_review_moves_on(tmp: Path) -> None:
    run = mkrun(tmp, {"config.json": config(codexPlanReview="always"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS,
                      "plan-review-package/PROMPT.md": "review this plan\n",
                      "plan-review-package/plan-review-r1.md": "1. WS-1 too big\n",
                      "plan-triage.md": "CONFIRMED 0 · WRONG 1 · SETTLED 0 · OPEN 0\n",
                      "plan-validation.md": VALID})
    expect("reviewed and triaged → on to the relay", run, "6", "relay", 1)


def case_opus_always_is_owed(tmp: Path) -> None:
    run = mkrun(tmp, {"config.json": config(opusPlanReview="always"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS})
    expect("opusPlanReview=always and no plan-design-review.md → step 4", run,
           "4", "plan-reviewer", 0)


def case_human_plan_is_owed(tmp: Path) -> None:
    run = mkrun(tmp, {"config.json": config(humanReadablePlan="generate"),
                      "task.md": TASK, "plan.md": PLAN, "questions.md": QUESTIONS})
    expect("humanReadablePlan=generate, unvalidated → the plan is not owed yet",
           run, "4a", "VALIDATOR", 0)


# --- a /teamlead:cycle run whose own options never reached run_config.py ---

def cycle_home(tmp: Path, flags: str) -> Path:
    home = tmp / "home"
    (home / "tasks").mkdir(parents=True)
    (home / "tasks" / "coupons.md").write_text(
        "slug: coupons\nrepo: /repo\nworktree: /repo/pricing\n"
        f"branch: feat/coupons\nbase: main@abc1234\nflags: {flags}\n\n"
        "# Task\nApply stacked coupons in a fixed order.\n")
    return home


CYCLE_FLAGS = "--codex-plan-review=always --with-human-readable-plan=generate"


def case_cycle_task_file_lost_its_flags(tmp: Path) -> None:
    """The cycle writes its own two options into the task file; `flags: none` there
    is exactly what the stale copy wrote, and it is visible before any planning."""
    run = mkrun(tmp, {"task.md": TASK})
    expect("a cycle task file with `flags: none` → step 3a, the cycle's flags",
           run, "3a", "--codex-plan-review", 0, home=cycle_home(tmp, "none"))


def case_cycle_flags_not_in_config(tmp: Path) -> None:
    """The task file is right but run_config.py was given other text, so the
    cycle's `always` never reached config.json."""
    run = mkrun(tmp, {"task.md": TASK})
    expect("cycle flags present but config.json says otherwise → step 3a", run,
           "3a", "codexPlanReview", 0, home=cycle_home(tmp, CYCLE_FLAGS))


def case_cycle_flags_carried(tmp: Path) -> None:
    run = mkrun(tmp, {"config.json": config(codexPlanReview="always",
                                            humanReadablePlan="generate"),
                      "task.md": TASK})
    expect("cycle flags carried into config.json → planning proceeds", run,
           "4", "PLANNER", 0, home=cycle_home(tmp, CYCLE_FLAGS))


def case_cycle_card_overrides_its_flags(tmp: Path) -> None:
    """The options card is the user's later word; a cycle run where they turned
    the Codex review off on the card is not a lost flag."""
    cfg = json.loads(config(codexPlanReview="off", humanReadablePlan="generate"))
    cfg["sources"]["codexPlanReview"] = "options card"
    run = mkrun(tmp, {"config.json": json.dumps(cfg), "task.md": TASK})
    expect("a card answer beats the cycle's flag without tripping the check", run,
           "4", "PLANNER", 0, home=cycle_home(tmp, CYCLE_FLAGS))


def card_config(**answered: str) -> str:
    cfg = json.loads(config(**answered))
    for k in answered:
        cfg["sources"][k] = "options card"
    return json.dumps(cfg)


def case_cycle_card_answered_a_lost_flags_line(tmp: Path) -> None:
    """A real run: `flags: none` in the task file, but the user answered both
    cycle options on the card. The card is the later word, so
    there is nothing left for the flags line to decide."""
    run = mkrun(tmp, {"config.json": card_config(codexPlanReview="hard",
                                                 humanReadablePlan="generate"),
                      "task.md": TASK})
    expect("`flags: none` but both cycle options answered on the card → step 4",
           run, "4", "PLANNER", 0, home=cycle_home(tmp, "none"))


def case_cycle_card_answered_only_one(tmp: Path) -> None:
    run = mkrun(tmp, {"config.json": card_config(codexPlanReview="hard"),
                      "task.md": TASK})
    expect("`flags: none` and only one cycle option on the card → still 3a", run,
           "3a", "--with-human-readable-plan", 0, home=cycle_home(tmp, "none"))


def case_non_cycle_run_ignores_task_files(tmp: Path) -> None:
    """A task file for a *different* worktree says nothing about this run."""
    home = cycle_home(tmp, "none")
    text = (home / "tasks" / "coupons.md").read_text()
    (home / "tasks" / "coupons.md").write_text(
        text.replace("worktree: /repo/pricing", "worktree: /repo/elsewhere"))
    run = mkrun(tmp, {"task.md": TASK})
    expect("another worktree's task file is not this run's", run,
           "4", "PLANNER", 0, home=home)


def case_follow_up_run_in_a_cycle_worktree(tmp: Path) -> None:
    """A real run: the cycle's own last step hands over `/teamlead:delegate
    <run>/review-followup.md`, which runs in the *same* worktree. That
    run's task is not the cycle's, so the cycle's flags are not owed to it."""
    run = mkrun(tmp, {"task.md": "Fix the review findings.\n\nflags: none\n"})
    expect("a follow-up run in a cycle's worktree is not the cycle's run", run,
           "4", "PLANNER", 0, home=cycle_home(tmp, CYCLE_FLAGS))


def case_rounds_past_eleven_are_seen(tmp: Path) -> None:
    briefs = {f"briefs/impl-ws1-r{n}.md": BRIEF for n in (1, 2, 11, 12, 23)}
    run = Run(mkrun(tmp, briefs | {"briefs/impl-ws11-r40.md": BRIEF}))
    check("round_of reads the highest brief, past round 11 and per stream",
          (run.round_of(1), run.round_of(11), run.round_of(2)) == (23, 40, 1),
          f"{run.round_of(1)}, {run.round_of(11)}, {run.round_of(2)}")
    odd = Run(mkrun(tmp / "odd", {"briefs/impl-ws0-r0.md": BRIEF,
                                  "briefs/impl-ws0-r060.md": BRIEF,
                                  "briefs/impl-ws0-r6\u0660.md": BRIEF}))
    check("round 0 and zero-padded rounds are not rounds", odd.round_of(0) == 1,
          str(odd.round_of(0)))
    check("…and add no workstream to the roster", odd.roster == [1], str(odd.roster))
    linked = mkrun(tmp / "linked", {"briefs/impl-ws1-r1.md": BRIEF})
    for name in ("impl-ws1-r2.md", "impl-ws3-r1.md"):
        (linked / "briefs" / name).symlink_to(linked / "gone.md")
    dangling = Run(linked)
    check("a dangling brief symlink is no round and no workstream",
          (dangling.round_of(1), dangling.roster) == (1, [1]),
          f"{dangling.round_of(1)}, {dangling.roster}")


def case_workstream_zero_is_a_stream(tmp: Path) -> None:
    run = Run(mkrun(tmp, {"config.json": config(securityReview="when-needed"),
                          "briefs/impl-ws0-r1.md": BRIEF}))
    before = run.axes(0, 1)
    run.skip_record(0, 1, "security").write_text("skipped\n")
    check("a specialist skipped for WS-0 is not expected of it",
          "security" in before and "security" not in run.axes(0, 1)
          and "security" in run.axes(), f"{before} {run.axes(0, 1)} {run.axes()}")
    again = Run(mkrun(tmp / "carried", {
        "briefs/impl-ws0-r2.md": BRIEF,
        "triage-ws0-r1.md": "VERDICT: NEEDS_REWORK rows=1\n\n## Re-review set\n"
                            "security: carried — APPROVED (carried from round 1)\n"}))
    check("a specialist carried for WS-0 is not expected of its rework round",
          "security" not in again.axes(0, 2) and "security" in again.axes(0, 1),
          f"{again.axes(0, 1)} {again.axes(0, 2)}")


CASES = [
    case_rounds_past_eleven_are_seen,
    case_workstream_zero_is_a_stream,
    case_no_config_is_step_3a,
    case_codex_wanted_but_never_started,
    case_codex_hard_on_a_simple_plan,
    case_codex_hard_on_a_complex_plan,
    case_package_built_but_never_launched,
    case_codex_failure_does_not_block,
    case_codex_failed_fallback_owed,
    case_answered_review_needs_triage,
    case_triaged_review_moves_on,
    case_opus_always_is_owed,
    case_human_plan_is_owed,
    case_cycle_task_file_lost_its_flags,
    case_cycle_flags_not_in_config,
    case_cycle_flags_carried,
    case_cycle_card_overrides_its_flags,
    case_cycle_card_answered_a_lost_flags_line,
    case_cycle_card_answered_only_one,
    case_non_cycle_run_ignores_task_files,
    case_follow_up_run_in_a_cycle_worktree,
    case_not_a_run_directory,
    case_kickoff_without_task,
    case_plan_without_questions,
    case_questions_without_validation,
    case_answered_without_validation,
    case_human_plan_comes_last,
    case_open_design_rows_are_asked,
    case_late_decisions,
    case_pass_two_findings_come_before_the_human_plan,
    case_design_fold_before_validation,
    case_autopilot_skips_user_stops_on_resume,
    case_needs_fix_without_fix_log,
    case_fix_log_present_moves_on,
    case_design_fix_log_does_not_answer_the_validator,
    case_fix_round_with_new_paths_revalidates,
    case_pass_two_cut_is_logged_not_asked,
    case_pass_two_reads_the_last_plan_fixed_line,
    case_pass_two_cut_logging_has_two_guards,
    case_validator_findings_fold_into_the_one_round,
    case_scope_cut_gets_its_own_card,
    case_scope_line_outside_answers_is_not_a_choice,
    case_smaller_none_is_not_a_decision,
    case_accepted_cut_that_was_never_applied,
    case_applied_cut_dispatches,
    case_ship_as_planned_dispatches,
    case_no_open_questions_needs_no_answers_section,
    case_a_cut_holds_even_with_no_questions,
    case_answers_then_no_report,
    case_blocked_implementer_needs_the_user,
    case_done_then_verifier,
    case_cannot_run_needs_the_user,
    case_missing_reviewer_is_named,
    case_flags_remove_a_reviewer_from_the_expected_set,
    case_approved_reaches_the_ledger,
    case_needs_rework_writes_the_next_brief,
    case_rework_cap_stops,
    case_rework_cap_is_configurable,
    case_global_config_sets_the_cap,
    case_bad_rework_cap_falls_back,
    case_two_workstreams_report_the_blocked_one,
    case_missing_status_block_is_not_a_verdict,
    case_unreadable_triage_is_not_approval,
    case_carried_axis_is_not_outstanding,
    case_rerun_axis_is_still_required,
    case_no_rereview_section_keeps_every_axis,
    case_code_axis_never_carries,
    case_unparseable_basis_still_means_re_run,
    case_adjudicated_verifier_fail_stays_adjudicated,
    case_unadjudicated_verifier_fail_still_stops,
    case_triage_closes_the_review_phase,
    case_final_report_ends_the_loop,
    case_followup_report_owes_the_rereview,
    case_followup_opus_origin_keeps_the_fallback,
    case_followup_rereview_started_ends_the_loop,
    case_followup_review_before_report_is_not_the_rerun,
    case_followup_opus_answer_ends_the_loop,
]


def main() -> int:
    for case in CASES:
        with tempfile.TemporaryDirectory() as d:
            case(Path(d))
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
        if not ok:
            print(f"      {detail}")
    failed = sum(1 for _, ok, _ in results if not ok)
    print(f"\n=== {len(results) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
