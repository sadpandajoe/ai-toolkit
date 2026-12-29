---
name: review
description: Independent review of code changes. Covers a local diff or branch before a PR, someone else's GitHub PR (one or a batch), a second opinion from the other model family, and posting the review. Use when asked to review, red-team, deep-review or second-opinion a change or a plan, or to review or approve a PR. Do NOT use for replying to review comments on your own PR (use address-feedback) or root-cause investigation.
---

# Review

Never review your own change inline: the author's context hides the author's
mistakes. Review runs in a fresh context that sees only the change.

## Risky

**Risky** describes the work, not where the code lives. A change is risky when
it:
- changes an existing workflow behind the scenes: its steps, order, who can do
  it, or what system it relies on;
- affects security: sign-in, permissions, secrets or untrusted input;
- changes how data is stored, calculated, migrated or deleted;
- breaks or removes something others rely on;
- restructures shared code that many places depend on;
- affects timing or shared state, such as concurrency, caching or background
  jobs;
- upgrades a dependency where a breaking change affects our code, the runtime
  must change, or a package we rely on heavily has no usable release notes;
- weakens a safeguard, such as a permission, hook, check or CI gate.

If none fit, ask: if this is wrong, could it expose or lose data, break
something others depend on, or be hard to undo? If so, it's risky. Changes to
looks, text or styling, fixes that restore intended behavior, and mechanical
renames are normal unless they also do one of the above. A new look for the
login page is normal; moving login to OAuth2 is risky.

## Who reviews

| Change | Review |
|---|---|
| Typo, formatting, import order | None |
| Normal, written by Opus | None when its evidence holds up; otherwise one |
| Normal, written by any other model | One, by the `reviewer` agent |
| Risky | `reviewer` and a second opinion, without asking |
| The user asked for a review | What they asked for |

Evidence holds up when it meets the bar in the `create-pr` skill. Work that
looked normal and turns out risky, to you or to its reviewer, gets the second
opinion at that point, once.

- **The `reviewer` agent** can't run commands. Give it the diff, the changed
  files' paths, the check results and any acceptance criteria; for a bug fix,
  also the symptom, the root cause as a claim to test, and its evidence. Leave
  out your transcript, your notes and any "look for X" steering.
- **The second opinion** comes from the other model family:
  `<skill-dir>/scripts/second-opinion.py --effort xhigh [--base REF] [--brief
  TEXT] [PATH ...]` runs Codex from Claude Code and Claude otherwise, read-only,
  with the reviewer's instructions; `--file PLAN.md` reviews a plan instead of a
  diff. When the other CLI is missing or not logged in, run it with `--via` your
  own family and say so: never describe a same-family review as cross-family. A
  run that exits nonzero, as one cut off by its cost limit does, is not a review.
- **`--deep`** switches to the larger model, also at xhigh. Use it when the
  user says "deep review", "deep quality review" or "thermonuclear", or asks
  for an adversarial, security or architecture pass, and put the angle in
  `--brief`.
- **Code judo**, on an explicit ask or a `refactor:` title, is second-opinion
  `--deep` with this brief: propose behavior-preserving restructurings that
  delete complexity; for each, name what disappears (file:line), the smaller
  model that replaces it, and why behavior is unchanged with its weakest
  point; no severity tags; "no simplification found" is a valid answer.
  Proposals go in their own section, never among the findings.

## Acting on findings

Confirm every `[major]` before you report, post or fix it, by reproducing it or
tracing it in the code, and reject a wrong one with a line of evidence. Run the
check an unconfirmed one names; one you can't settle here is reported as
unconfirmed. Minor findings need no checking.

A user who asks for a review gets the findings and no edits; fixing them waits
for their word. When the review is of your own change, the reviewer reports
everything and the fixer holds the line:

- **Fix only a confirmed `[major]` this change causes.**
- **List everything else for the user**: minor, unconfirmed and older problems,
  in your report rather than the PR, even when the fix looks easy. Two easy
  extras fixed during one review each brought back the bug under review. No
  refactoring.
- **Re-review only risky work**, and only its fixes: `second-opinion.py --base
  <last reviewed commit>` at its default effort.
- **Three rounds of review and fix, then replan once.** Replan sooner when the
  same kind of finding comes back. A fresh agent gets the problem and what each
  attempt ran into, not your conclusions, and proposes a different approach,
  which gets three rounds of its own. In Claude Code that agent runs on Opus or
  a larger model. Keep the count in local notes (`handoff`). If those run out,
  stop and bring the user what was learned and the options. A plan that changes
  the scope or something the user approved goes to them first.

## Someone else's PR

```bash
gh pr view <ref> --json title,body,author,baseRefName,headRefName,files
gh pr diff <ref>
gh api repos/{owner}/{repo}/pulls/{number}/files --paginate   # diff positions for inline comments
```

For login, auth, payment, data-loss or contract changes, check the premise
first: read the linked issue and earlier comments. A wrong premise is the
primary finding.

Recommend **Approve** when there is no confirmed `[major]`, **Request changes**
for any confirmed `[major]`, and **Comment** when only `[minor]` findings need
attention.

Asking for a review does not authorize posting it. Show the findings with
severity and evidence, then post only what the user confirms; `--auto` skips
that confirmation and `--draft` never posts. Before posting, check the PR's
reviews for one already posted by the current `gh` user on the same head
commit, so a rerun does not post twice. Posting voice:
[references/posting.md](references/posting.md).

**Several PRs or `--all-open`:** you fetch each PR's diff and hand it to one
`reviewer` agent per PR (agents neither fetch nor post), at most three at a
time. You post. End with one table: PR, recommendation, key finding, posted.
