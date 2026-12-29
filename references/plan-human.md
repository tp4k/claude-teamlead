# `$RUN/plan-human.md` — the plan a person can actually read

The source `plan.md` contains detailed workstream specs, tests, reuse decisions, verification commands, and review tags. Agents require this material.

A person reading the plan needs its behavior and consequential decisions. Those can be difficult to find in hundreds of lines addressed to agents.

Create a human-readable view of the existing plan. Add no facts or decisions. Derive content from `plan.md`, `questions.md`, and `task.md`. If it conflicts with the authoritative `plan.md`, correct this view.

## Everything in it is already decided

This file is written once, at the end of planning: after the user's answers, the Fix round and validation. It asks the reader nothing. No section, bullet or closing line may hold a question, an option to pick, a "to be confirmed", or work still needed on the plan itself.

Before writing, look for anything `plan.md` leaves undecided that would change behavior or scope: a provisional assumption, a question in `questions.md` with no answer, an OPEN row in `$RUN/plan-triage.md` that no answer settles. A numbered, `design:` or `late:` line under `## Answers` settles what it names, and a `late:` line replaces the earlier answer it names. A technical detail the implementer resolves within the spec is not one of these.

If you find one, do not write or change this file. Write the questions to `$RUN/plan-human-questions.md` instead, replacing any earlier batch there (its answers are already in `questions.md` and `plan.md`), so the user decides them on a card. Then return `PLAN_HUMAN_BLOCKED questions=<n>`.

```
1. <the question, in plain words>
   a) <option>
   b) <option>
   recommended: <letter>
   rests on: <the evidence for it, in one line>
   otherwise: <what each other option would change>
```

## How it should read

Write it like a short spec handed to a colleague, not a report from a pipeline.

- **The user's perspective first.** Problem and solution say what someone *experiences*, before and after. Structure, modules, and layers come later, if at all.
- **The user's vocabulary.** Reuse the words from `task.md`. When the plan coined a term, either replace it with a plain one or define it in the same sentence the first time it appears.
- **No paths, commands, test names, spec quotations, or review tags.** These go stale fast and mean nothing to someone reading for behavior. Agents read them in `plan.md`.
- **Short beats complete.** Use a bullet when it can replace a sentence. Cut a bullet that adds nothing. About a page; never longer than the plan's own summary would justify.
- **No hedging and no throat-clearing.** Leave out "it's worth noting", "this plan aims to", and "comprehensive".

## Shape

````markdown
# <the task, in one line of the user's own words>

## Problem

<One to three sentences, from the user's side: what is broken, missing, or painful
today. Someone who has not read the task should recognise the problem.>

## Solution

<One to three sentences: what will be true when this lands that is not true now.
Behaviour, not structure.>

## What you'll be able to do

1. As a <who>, I can <behaviour>, so that <benefit>.
2. …

<One story per distinct behaviour the plan delivers — no more. A story the plan
does not deliver belongs under "Out of scope", not here.>

## The work

### 1 · <workstream name, as a short outcome: "Reject oversized uploads">

**Delivers:** <the end-to-end behaviour this workstream makes work, in one sentence.>
**Blocked by:** none — starts right away | 1 · <name>
**Size:** S | M | L

- [ ] <an acceptance check a person could perform: "Send 101 requests in 10 s — the
      last one gets a 429.">
- [ ] …

### 2 · <name>

…

## Decisions already made

- **<the decision>** — <the consequence that was accepted>. *(<source: "your answer
  to Q2" or "planner">)*

<From plan.md's `## Decisions taken` and questions.md's `## Answers`.>

## Out of scope

- <the anti-scope, in plain words, plus anything the plan deliberately leaves alone>

<A reader's most common objection to a plan is something it never claimed to do.>

## Known risks

- **<what could go wrong>** — <how the plan handles it: the check, the fallback, or
  the consequence already accepted>

<Only risks the plan itself names. Write "None." when there are none — an invented
risk costs the reader's trust in every other section.>
````

Number workstreams as `plan.md` numbers them, so a reader can cross-reference the source. "Blocked by" restates `plan.md`'s waves and dependencies. It does not decide them. Write each acceptance check as an action and the result a person would observe. A test name or a file path does not belong here.

Use only the sections above.

## Rewriting it after the user has read it

A first version has no change notice: the reader has nothing to compare it with. The same holds for a rewrite nobody has read yet.

Only when your prompt says `Shown to the user before:` did someone read an earlier version. Then rewrite the file and put this **first, above the title**:

```markdown
## Changes since you last read this

- <what changed, in one line, newest first> — <why: the answer, the finding, the validator row>
```

Put the latest change first. Preserve every earlier entry. If the plan did not change, do not regenerate the file or add a "none" notice.
