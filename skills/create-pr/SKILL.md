---
name: create-pr
description: Push the current feature branch and open a draft GitHub PR with a human-readable title and body written from the commits, the diff and the repo's template. Use when the work is done and the user wants a PR. Do NOT use for marking a PR ready, requesting reviewers or merging (those need the user's own words), or for reviewing a PR (use review).
---

# Create a PR

Invoking this skill authorizes pushing the current feature branch and opening
one **draft** PR for it, never from `main`. If the branch already has an open
PR (`gh pr view --json number,url,isDraft,author`), reuse it. When it is the
user's own draft, correct with `gh pr edit` what the new commits made wrong in
its title and body, and keep what a person added; any other PR's text stays as
it is. Marking a PR ready, reviewers and merging are the user's to do: the git
guard allows them only when the user started the session with
`AITK_PR_READY=1`, and blocks a command that sets it.

## Before opening

The git guard blocks `gh pr create` until `<toolkit-root>/scripts/verify.py`
has recorded a passing check on the exact tree being opened. Run the change's
failing or acceptance command through it, `verify.py -- <command>` (strong),
or, when only related checks can run here, `verify.py --partial "<what CI still
runs>" -- <command>` (partial). A compound command goes in as one quoted
argument (`verify.py -- "cd frontend && npm test"`); pipes, setup and cleanup
go around it (`verify.py -- pytest 2>&1 | tail -20`). A run before the commit
counts once the commit holds exactly what it tested; `verify.py --status`
checks HEAD. A failure the change didn't cause stops blocking once the same
command has failed on `origin/main` in this checkout too (the block message
says how) and another check passed; the test plan then names the tests that
fail on both, and any that fail only here are the change's to fix. Commit in an
earlier command than `gh pr create`: the guard blocks the two together.

The evidence has to hold up, whichever model did the work:
- the checks ran on this tree and, when behavior changes, at least one of them
  fails without the change;
- for a bug fix, the test reproduced the reported bug, failed before the fix for
  that reason, and passed after without being edited;
- for a UI change, there are before and after screenshots of the same state, plus
  a video with screenshots of its key steps when something moves or the flow
  takes several steps;
- you read the output and looked at the pictures, and they show what the PR
  claims. An exit code or a file name shows neither.

Decide whether the change is risky, as the `review` skill defines it, and get
the review that calls for. Capture UI evidence with the `test-pr` skill. `gh`
cannot upload images, so list the media files under the test plan and tell the
user to drag them in, unless the repository has another convention.

## Title

Follow the repository's convention (`gh pr list --state merged --limit 5
--json title`). Lead with the most user-visible outcome for the affected area
rather than the mechanism. When the PR adds an entry point, name the one a
caller would search for. Keep it near 70 characters so PR lists show it whole.

## Body

Fill the repository's PR template when there is one
(`.github/pull_request_template.md` or a sibling path). Otherwise use:

- **Summary**: what changed and why, for a reader who doesn't know the
  codebase;
- **Changes**: grouped by area, not a file list;
- **Test plan**: what ran and its level (strong, or partial with what CI still
  runs), what did not run, plus the UI media, and one line saying whether the
  change is risky or normal and why;
- **Related**.

For a bug fix with a confirmed root cause, replace Changes with **Incident
Root Cause** (saying whether it was reproduced, and how), **Latent Bugs /
Hardening** (omit when there are none) and **Fix**. That keeps the blocking
cause apart from opportunistic hardening.

Describe the PR as it stands, not how it was built, and make the body as long
as the change needs. Use only terms a reader can find in the code, the commits
or the docs. A label coined while planning ("Tier A", "channel-3", "skeleton
commit") means nothing on a public PR, so say what it stood for.

## Scrub, then open

Re-read the title and body for PII:
- Shortcut `sc-XXXXX`, Linear or Jira IDs;
- tracker links, internal dashboards, staging workspaces and customer
  instances;
- customer or workspace names;
- reporter identity;
- credentials, including in repro snippets.

The rule holds in private repositories too. Take out what you find, open the
draft, and tell the user what you removed. Commits are different: a credential
or customer name in one is published by the push, and editing the PR text does
not take it back, so stop before pushing and tell the user.

```bash
git push -u origin HEAD
gh pr create --draft --title "<title>" --body-file <file> [--base <branch>]
```

Report the PR number, URL, base and draft state.

With `--watch`, go straight into `watch-pr` on the new PR; the flag is the
user's grant for that skill's standing pushes. Without it, if the PR has CI
checks, end with one line suggesting `watch-pr`. Never start watching on your
own initiative.
