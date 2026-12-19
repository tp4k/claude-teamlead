#!/usr/bin/env python3
"""Exercise routing, decision propagation, metrics and manifest regressions."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import current_brief
import mutate
import review_briefs
import run_config
import run_metrics
import workflow_profile
from test_next import World, all_approved, git


class Outcomes(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def eligible(self) -> World:
        w = World(self.root / "world", workflowProfile="adaptive")
        config = json.loads(w.read("config.json"))
        config["scopeFence"] = True
        w.put("config.json", json.dumps(config))
        w.put("questions.md", w.read("questions.md").replace(
            "public: yes", "public: no"))
        w.put("briefs/impl-ws1-r1.md", w.read("briefs/impl-ws1-r1.md")
              + "\n## Scope\n```scope\napp.py\n```\n")
        self.assess(w)
        return w

    def assess(self, w: World) -> None:
        w.put("workflow-assessment.json", json.dumps({
            "fingerprint": workflow_profile.fingerprint(w.run), "bounded": True,
            "risks": dict.fromkeys(workflow_profile.RISKS, False),
            "evidence": dict.fromkeys(workflow_profile.EVIDENCE,
                                      "app.py:1; local check"),
        }))

    def test_flag_opt_in_and_default(self) -> None:
        flags, _ = run_config.parse_flags("fix typo --workflow-profile=adaptive")
        self.assertEqual(flags["workflowProfile"], "adaptive")
        with self.assertRaises(run_config.Fail):
            run_config.parse_flags("--workflow-profile=fast")
        w = World(self.root / "default")
        self.assertEqual(workflow_profile.selection(w.run)[0], "standard")

    def test_adaptive_keeps_verification_and_final_gate(self) -> None:
        w = self.eligible()
        self.assertEqual(workflow_profile.selection(w.run)[0], "adaptive")
        first = w.step()
        self.assertIn("baseline-ws1.md", first.out)
        w.put("baseline-ws1.md", "OUTCOME: PASS\n")
        self.assertEqual(w.step().kinds(), ["teamlead:implementer"])
        sha = w.commit("implement")
        w.report(1, 1, [sha])
        self.assertEqual(w.step().kinds(), ["teamlead:verifier"])
        w.verifier(1, 1)
        w.put("verifier-r1.md", f"head: {sha}\n" + w.read("verifier-r1.md"))
        w.mutation(1, 1)
        gate = w.step()
        self.assertIn("--final-gate", gate.out)
        self.assertNotIn("review-r1-code", gate.out)
        self.assertNotIn("final-report.md", gate.out)
        w.codex_review(1)
        self.assertEqual(w.step().kinds(), ["teamlead:triage"])
        decision = {"id": "final-cleanup", "revision": 1, "action": "defer",
                    "reason": "optional cleanup", "evidence": "caller checks pass"}
        w.gate_triage(1, "APPROVED_WITH_NOTES", "```decision-records\n"
                      + json.dumps([decision]) + "\n```\n")
        self.assertIn("final-report.md", w.step().out)
        self.assertIn("final-cleanup r1: defer", w.read("current-decisions.md"))
        phases = run_metrics.read(w.run)["phases"]
        self.assertTrue(any(p["durationSeconds"] is not None for p in phases.values()))
        self.assertTrue(all(p["tokens"]["cached"] is None for p in phases.values()))

    def test_final_assessment_after_relay_and_same_path_fix(self) -> None:
        w = self.eligible()
        # Step 6a can record an answer without causing a planner Fix round.
        w.put("questions.md", w.read("questions.md")
              + "\n## Answers\n1. recommendation accepted.\n")
        self.assertIn("stale", workflow_profile.selection(w.run)[1])
        self.assertIsNone(workflow_profile.preflight(w.run))
        # A correction within existing paths also need not cause pass 2.
        w.put("briefs/impl-ws1-r1.md", w.read("briefs/impl-ws1-r1.md")
              + "\n## Observable acceptance\nPreserve the internal caller.\n")
        validation = w.read("plan-validation.md")
        self.assess(w)  # Separate final assessment after all planning edits.
        self.assertEqual(w.read("plan-validation.md"), validation)
        self.assertEqual(workflow_profile.selection(w.run)[0], "adaptive")
        self.assertIn("baseline-ws1.md", w.step().out)
        w.put("baseline-ws1.md", "OUTCOME: PASS\n")
        self.assertEqual(w.step().kinds(), ["teamlead:implementer"])
        sha = w.commit("implement final plan")
        w.report(1, 1, [sha])
        self.assertEqual(w.step().kinds(), ["teamlead:verifier"])
        w.verifier(1, 1)
        w.put("verifier-r1.md", f"head: {sha}\n" + w.read("verifier-r1.md"))
        w.mutation(1, 1)
        gate = w.step()
        self.assertIn("--final-gate", gate.out)
        self.assertNotIn("review-r1-code", gate.out)
        # A later answer edit still invalidates the assessment.
        w.put("questions.md", w.read("questions.md") + "design: changed requirement\n")
        self.assertIn("stale", workflow_profile.selection(w.run)[1])

    def test_preflight_explains_exclusions_without_an_assessment(self) -> None:
        w = self.eligible()
        (w.run / "workflow-assessment.json").unlink()
        self.assertIn("missing", workflow_profile.selection(w.run)[1])
        check = subprocess.run([sys.executable, str(Path(__file__).with_name(
            "workflow_profile.py")), str(w.run), "--preflight"],
            capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(check.stdout), {"candidate": True, "reason": None})
        original = w.read("plan.md")
        w.put("plan.md", original + "\n## WS-2: Another stream\n")
        self.assertEqual(workflow_profile.selection(w.run),
                         ("standard", "pilot requires one consolidated workstream"))
        w.put("plan.md", original)
        questions = w.read("questions.md")
        w.put("questions.md", questions.replace("public: no", "public: yes"))
        self.assertIn("review axis", workflow_profile.selection(w.run)[1])
        w.put("questions.md", questions)
        w.put("plan-validation.md", "Verdict: PLAN_NEEDS_FIX\n")
        self.assertIn("PLAN_VALID", workflow_profile.selection(w.run)[1])
        (w.run / "plan-validation.md").unlink()
        self.assertIn("incomplete", workflow_profile.selection(w.run)[1])

    def test_final_assessment_can_reject_an_earlier_candidate(self) -> None:
        w = self.eligible()
        w.put("workflow-assessment.json", json.dumps({
            "fingerprint": workflow_profile.fingerprint(w.run),
            "bounded": False, "reason": "caller behavior could not be established",
        }))
        self.assertEqual(workflow_profile.selection(w.run),
                         ("standard", "caller behavior could not be established"))

    def test_risks_staleness_explicit_reviews_and_rework_keep_standard(self) -> None:
        w = self.eligible()
        original = w.read("workflow-assessment.json")
        for risk in workflow_profile.RISKS:
            assessment = json.loads(original)
            assessment["risks"][risk] = True
            w.put("workflow-assessment.json", json.dumps(assessment))
            self.assertEqual(workflow_profile.selection(w.run)[0], "standard", risk)
        w.put("workflow-assessment.json", original)
        w.put("plan.md", w.read("plan.md") + "new behavior\n")
        self.assertEqual(workflow_profile.selection(w.run)[0], "standard")
        self.assess(w)
        config = json.loads(w.read("config.json"))
        config["options"]["securityReview"] = "on"
        w.put("config.json", json.dumps(config))
        self.assertEqual(workflow_profile.selection(w.run)[0], "standard")
        config["options"]["securityReview"] = "off"
        config["options"]["codexCodeReview"] = "off"
        w.put("config.json", json.dumps(config))
        self.assertEqual(workflow_profile.selection(w.run)[0], "standard")
        config["options"]["codexCodeReview"] = "on"
        w.put("config.json", json.dumps(config))
        w.rework_brief(1, 2)
        self.assertEqual(workflow_profile.selection(w.run)[0], "standard")

    def test_gate_retry_records_completed_attempt(self) -> None:
        for failed in (False, True):
            with self.subTest(failed=failed):
                w = World(self.root / str(failed))
                all_approved(w)
                self.assertIn("--final-gate", w.step().out)
                phase = next(iter(run_metrics.read(w.run)["phases"]))
                if failed:
                    w.attempt("failed: no login")
                else:
                    w.pkg.mkdir(exist_ok=True)
                    report = w.pkg / "codex-gate-r1.md"
                    report.write_text("Verification: CANNOT_RUN\n"
                                      "Unresolved check: dependencies unavailable\n")
                    report.with_suffix(".jsonl").write_text(json.dumps({
                        "type": "turn.completed", "usage": {
                            "input_tokens": 100, "cached_input_tokens": 40,
                            "output_tokens": 20,
                        },
                    }) + "\n")
                    w.attempt(f"done: {report}")
                retry = w.step("--retry-gate")
                self.assertEqual(retry.code, 0, retry.detail())
                self.assertIn("Codex gate 2", retry.out)
                phases = run_metrics.read(w.run)["phases"]
                self.assertIsNotNone(phases[phase]["durationSeconds"])
                self.assertEqual(phases[phase]["tokens"],
                                 {"cached": None, "uncached": None, "output": None}
                                 if failed else
                                 {"cached": 40, "uncached": 60, "output": 20})
                self.assertEqual(len(phases), 2)
                w.codex_review(2)
                self.assertEqual(w.step().kinds(), ["teamlead:triage"])
                w.gate_triage(2, "APPROVED")
                self.assertIn("final-report.md", w.step().out)
                self.assertIsNotNone(run_metrics.totals(w.run)["seconds"])

    def test_missing_mutation_and_stale_verifier_cannot_skip_to_gate(self) -> None:
        w = self.eligible()
        w.pin_base()
        sha = w.commit("implement")
        w.report(1, 1, [sha])
        w.verifier(1, 1)
        halted = w.step()
        self.assertEqual(halted.code, 1)
        self.assertNotIn("--final-gate", halted.out)
        w.mutation(1, 1)
        w.put("verifier-r1.md", f"head: {sha}\nOUTCOME: PASS\n")
        w.commit("later change")
        w.put("briefs/review-r1-code.md", "Previously dispatched review.\n")
        self.assertEqual(w.step().kinds(), ["teamlead:verifier"])

    def test_shared_database_baselines_serialize(self) -> None:
        w = World(self.root / "db", streams=2)
        for ws in (1, 2):
            name = f"briefs/impl-ws{ws}-r1.md"
            w.put(name, w.read(name) + "\nverification resource: shared-database\n")
        first = w.step()
        self.assertEqual(len(first.spawns()), 1)
        self.assertIn("baseline-ws1.md", first.out)
        w.put("baseline-ws1.md", "OUTCOME: PASS\n")
        second = w.step()
        self.assertEqual(len(second.spawns()), 1)
        self.assertIn("baseline-ws2.md", second.out)
        self.assertNotIn("teamlead:implementer", second.out)

    def test_current_brief_takes_noted_commands_as_the_current_section(self) -> None:
        w = World(self.root / "noted")
        w.put("briefs/impl-ws1-r1.md", "## Verification commands\n- `old check`\n")
        w.put("briefs/impl-ws1-r2.md", "## Verification commands\n"
              "- `new check` (catches the `x` pins)\n")
        view = current_brief.write(w.run, 1, 2).read_text()
        self.assertIn("new check", view)
        self.assertNotIn("old check", view)

    def test_current_brief_keeps_latest_scope_and_prior_decisions(self) -> None:
        w = World(self.root / "brief")
        w.put("briefs/impl-ws1-r1.md", "## Scope\n```scope\nold.py\n```\n"
              "## Spec\nCaller must keep working.\n"
              "## Verification commands\n- `check`\n")
        w.put("briefs/impl-ws1-r2.md", "## Scope\n```scope\nold.py\nnew.py\n```\n"
              "## Findings to fix\nFix F1 only.\n")
        record = {"id": "F2", "revision": 1, "action": "defer",
                  "reason": "optional cleanup", "evidence": "owner scope decision"}
        w.put("triage-r1.md", "```decision-records\n"
              + json.dumps([record]) + "\n```\n")
        w.put("triage-r2.md", "VERDICT: APPROVED\n")
        view = current_brief.write(w.run, 1, 2).read_text()
        self.assertIn("old.py\nnew.py", view)
        self.assertEqual(view.count("```scope"), 1)
        self.assertIn("Caller must keep working.", view)
        self.assertIn("F2 r1: defer", view)
        archived = w.run / "report-history" / "retry" / "triage-r1.md"
        archived.parent.mkdir(parents=True)
        (w.run / "triage-r1.md").rename(archived)
        self.assertIn("F2 r1: defer", current_brief.decision_text(w.run))
        briefs = review_briefs.write_briefs(w.run, 1, 2,
                                           dict(input="no", hot="no", public="no"),
                                           w.base, current_brief.decision_text(w.run))
        self.assertTrue(briefs)
        review = w.read("briefs/review-r2-code.md")
        self.assertIn("F2 r1: defer", review)
        record.update(revision=2, action="fix",
                      reason="new caller reproduction")
        w.put("triage-gate-r1.md", "```decision-records\n"
              + json.dumps([record]) + "\n```\n")
        self.assertEqual(current_brief.decisions(w.run)[0]["action"], "fix")
        # Same revision, action and reason with new evidence is a restatement.
        restated = dict(record, evidence="codex-gate-r2 row 3 is the same limit")
        w.put("triage-gate-r2.md", "```decision-records\n"
              + json.dumps([restated]) + "\n```\n")
        line = next(ln for ln in current_brief.decision_text(w.run).splitlines()
                    if ln.startswith("- F2 r2"))
        self.assertIn("Evidence: owner scope decision (triage-gate-r1.md); "
                      "codex-gate-r2 row 3 is the same limit (triage-gate-r2.md).",
                      line)
        self.assertEqual(line.count("new caller reproduction"), 1)
        # A changed reason at the same revision still conflicts.
        w.put("triage-gate-r3.md", "```decision-records\n"
              + json.dumps([dict(record, reason="different reason")]) + "\n```\n")
        with self.assertRaises(ValueError):
            current_brief.decisions(w.run)
        (w.run / "triage-gate-r3.md").unlink()
        # Same revision with a different action is an error, not a silent overwrite.
        record["action"] = "decline"
        w.put("triage-r3.md", "```decision-records\n"
              + json.dumps([record]) + "\n```\n")
        with self.assertRaises(ValueError):
            current_brief.write(w.run, 1, 2)

    def test_gate_triage_restatements_do_not_halt(self) -> None:
        # The three re-emissions from iap-obs-retry-claim, before the coordinator
        # bumped their revision by hand: same action and reason, new evidence.
        w = World(self.root / "restate")
        rows = {
            "triage-gate-r1.md": [
                ("gate1-aba-identical-restoration", "decline", "D1 known limit",
                 "codex-gate-r1 row 2 reproduced only for non-OBS create_kubernetes"),
                ("gate1-lost-claim-cache-evict", "defer",
                 "Kept demoted from triage-r2", "codex-gate-r1 row 4; replicaCount 1")],
            "triage-gate-r2.md": [
                ("gate1-aba-identical-restoration", "decline", "D1 known limit",
                 "codex-gate-r1 row 2; codex-gate-r2 plan defect 3 is the same limit"),
                ("gate1-lost-claim-cache-evict", "defer",
                 "Kept demoted from triage-r2", "unchanged; replicaCount 1")],
            "triage-gate-r3.md": [
                ("gate3-stranded-executing-marker", "defer", "Pre-existing",
                 "codex-gate-r3 row 3")],
            "triage-gate-r4.md": [
                ("gate3-stranded-executing-marker", "defer", "Pre-existing",
                 "codex-gate-r3 row 3; codex-gate-r4 row 2 restates it. Unchanged.")],
        }
        for name, found in rows.items():
            records = [{"id": i, "revision": 1, "action": a, "reason": r,
                        "evidence": e} for i, a, r, e in found]
            if name == "triage-gate-r2.md":
                # An extra field is not part of the decision's identity.
                records[0]["review_axis"] = "code"
            w.put(name, "```decision-records\n" + json.dumps(records) + "\n```\n")
        decided = {d["id"]: d for d in current_brief.decisions(w.run)}
        self.assertEqual(len(decided), 3)
        for row in decided.values():
            self.assertEqual(len(row["evidence_by_source"]), 2)
            self.assertEqual(len(row["sources"]), 2)
        text = current_brief.decision_text(w.run)
        self.assertIn("unchanged; replicaCount 1 (triage-gate-r2.md)", text)

    def test_final_review_package_receives_declines(self) -> None:
        w = World(self.root / "package")
        w.commit("change")
        record = {"id": "cleanup", "revision": 1, "action": "decline",
                  "reason": "owner excluded it", "evidence": "task scope"}
        w.put("plan.md", w.read("plan.md") + "\n```decision-records\n"
              + json.dumps([record]) + "\n```\n")
        package = self.root / "review-package"
        result = subprocess.run([sys.executable, str(Path(__file__).with_name(
            "review_package.py")), str(w.run), "--base", w.base, "--out", str(package),
            "--final-gate"], env=w.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cleanup r1: decline",
                      (package / "current-decisions.md").read_text())
        self.assertIn("current-decisions.md", (package / "PROMPT.md").read_text())

    def test_current_brief_keeps_fenced_spec_and_constraints(self) -> None:
        w = World(self.root / "quoted")
        spec = "```markdown\n## Contract\nKeep the original caller behavior.\n```\n"
        w.put("briefs/impl-ws1-r1.md", "## Spec\n" + spec
              + "\n## Scope\n```scope\napp.py\n```\n"
              "\n## Verification commands\n- `python3 verify.py`\n")
        w.put("briefs/impl-ws1-r2.md", "## Findings to fix\nRepair one bug.\n"
              "## Scope\nSame scope as before.\n## Verification commands\nInherited.\n")
        view = current_brief.write(w.run, 1, 2).read_text()
        self.assertIn(spec, view)
        self.assertIn("```scope\napp.py\n```", view)
        self.assertIn("- `python3 verify.py`", view)
        self.assertEqual(view.count("```"), 4)

    def test_requirement_provenance_survives_rework_and_packaging(self) -> None:
        w = World(self.root / "provenance")
        spec = (
            '> Return unique labels in first-seen order. — task.md\n'
            'Authority: explicit user request, applies to labels().\n'
            'Assumption: case-sensitive labels; product decision unresolved.\n'
        )
        reuse = (
            'reuse: dict.fromkeys — recommended for stable order.\n'
            'Alternative mechanisms are discretionary.\n'
            'keep because: the task requires unique labels.\n'
        )
        w.put("briefs/impl-ws1-r1.md", "## Spec\n" + spec
              + "\n## Reuse and scope\n" + reuse
              + "\n## Scope\n```scope\napp.py\n```\n")
        w.put("briefs/impl-ws1-r2.md", "## Findings to fix\nRepair ordering.\n")
        view = current_brief.write(w.run, 1, 2).read_text()
        parts = dict(current_brief.sections(view))
        self.assertIn(spec, parts["Spec"])
        self.assertNotIn("dict.fromkeys", parts["Spec"])
        self.assertIn(reuse, parts["Reuse and scope"])
        amended = spec.replace('case-sensitive labels; product decision unresolved.',
                               'case-sensitive labels; adopted via questions.md #1.')
        w.put("briefs/impl-ws1-r3.md", "## Spec\n" + amended)
        parts = dict(current_brief.sections(
            current_brief.write(w.run, 1, 3).read_text()))
        self.assertEqual(parts["Spec"].strip(), amended.strip())
        self.assertIn(reuse, parts["Reuse and scope"])
        plan = "# Plan\n## WS-1 — labels\n### Spec excerpt\n" + amended
        plan += "\n### Reuse and scope\n" + reuse
        w.put("plan.md", plan)
        package = self.root / "provenance-package"
        result = subprocess.run([sys.executable, str(Path(__file__).with_name(
            "review_package.py")), str(w.run), "--base", w.base, "--out", str(package)],
            env=w.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((package / "plan.md").read_text(), plan)

    def test_measurements_distinguish_missing_zero_and_confirmed(self) -> None:
        run = self.root / "run"
        run.mkdir()
        run_metrics.start(run, "verify", now=10)
        run_metrics.start(run, "verify", now=20)  # retry preserves initial time
        run_metrics.finish(run, "verify", now=25)
        run_metrics.finish(run, "verify", now=30)
        self.assertEqual(run_metrics.totals(run)["seconds"], 15)
        self.assertIsNone(run_metrics.totals(run)["cached"])
        run_metrics.usage(run, "verify", {"cached": 0, "uncached": 20, "output": 5},
                          "provider response")
        run_metrics.event(run, "rework", "ws1-r2", "weak test", "verifier-r1.md")
        run_metrics.event(run, "rework", "ws1-r2", "weak test", "verifier-r1.md")
        self.assertEqual(run_metrics.totals(run)["rework"], 1)
        self.assertIsNone(run_metrics.totals(run)["confirmedFindings"])
        data = run_metrics.read(run)
        data["outcomeObservation"] = "post-run review inspected on day 7"
        run_metrics.save(run, data)
        self.assertEqual(run_metrics.totals(run)["confirmedFindings"], 0)
        run_metrics.event(run, "confirmed-pr-finding", "F1", "incomplete fix",
                          "reproduction")
        self.assertEqual(run_metrics.totals(run)["confirmedFindings"], 1)
        comparison = run_metrics.compare([(run, self.root / "missing"), (run, run)])
        self.assertEqual(comparison["metrics"]["cached"]["availablePairs"], 1)
        self.assertEqual(comparison["metrics"]["cached"]["medianCandidate"], 0)

    def test_codex_usage_records_available_fields_without_guessing(self) -> None:
        run = self.root / "usage"
        run.mkdir()
        run_metrics.start(run, "gate", now=1)
        events = run / "gate-r1.jsonl"
        events.write_text(json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 5,
        }}) + "\n")
        run_metrics.codex_usage(run, "gate", [events])
        tokens = run_metrics.read(run)["phases"]["gate"]["tokens"]
        self.assertEqual(tokens, {"cached": 60, "uncached": 40, "output": 5})
        events.write_text(json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 100, "output_tokens": 7,
        }}) + "\n")
        run_metrics.codex_usage(run, "gate", [events])
        tokens = run_metrics.read(run)["phases"]["gate"]["tokens"]
        self.assertEqual(tokens, {"cached": None, "uncached": None, "output": 7})

    def test_manifest_script_names_and_close_open_lines_stay_mutable(self) -> None:
        w = World(self.root / "manifest")
        manifest = '''{
  "dependencies": {
    "example": "2"
  }, "scripts": {
    "dependencies": "node check.js",
    "engines": "node engine.js"
  },
  "pnpm": {"overrides": {"other": "3"}}
}
'''
        (w.repo / "package.json").write_text(manifest)
        git(w.repo, "add", "package.json")
        git(w.repo, "commit", "-qm", "manifest")
        candidates = mutate.generic_mutants(str(w.repo),
                                             {"package.json": set(range(1, 10))}, 100)
        lines = {m.line for m in candidates}
        self.assertTrue({5, 6} <= lines)
        self.assertNotIn(3, lines)
        # A mixed dependency/script line cannot safely be exempted wholesale.
        compact = ('{"dependencies":{"x":"2"},'
                   '"scripts":{"test":"run"}}')
        self.assertEqual(mutate.manifest_data_lines(compact), set())
        self.assertEqual(mutate.manifest_data_lines('{"dependencies":'), set())


if __name__ == "__main__":
    unittest.main()
