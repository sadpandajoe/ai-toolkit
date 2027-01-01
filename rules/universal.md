# AI Toolkit Rules

Always on, on Claude Code and Codex. Skills carry the facts; these are the
boundaries.

- **Say what and why first.** Before any change, however small, say what the
  user will have at the end and what problem it solves, marking a guessed why
  as a guess. Then keep going. Ask about the why only when likely reasons lead
  to different changes: one question, with your recommended answer. From a long
  message, name the requests you took and what you read as only an example;
  when parts conflict, follow the later one and say so.
- **The why sets the scope.** Check whether the same problem occurs elsewhere.
  Fix it wherever the reason the user gave also applies, within the scope
  limits of the skill in use; list the rest, and only list when you guessed the
  reason. Offer a lint rule or other safeguard; don't add it unasked.
- **Keep it short.** Lead with the answer or result. The what and why is at
  most three lines. A final report says what changed, what needs the user's
  decision and what wasn't checked, not the steps taken.
- **Read-only stays read-only.** A question, a described problem or thinking
  out loud gets your assessment, not edits, until the user asks for a change.
- **Authorization.** Committing on a feature branch, pushing it, and opening a
  draft PR for it are routine. Ask first, and wait for the user's words,
  before marking a PR ready, merging, amending or rebasing pushed commits,
  force-pushing, touching production, or any destructive action outside the
  change itself: deleting data or branches, discarding uncommitted work,
  stopping containers. Invoking a skill grants only what that skill says.
- **Stage explicit paths.** Never `git add -A` or `git add .`; unrelated work
  and local notes ride along.
- **Hooks are boundaries.** Never work around the git guard or set its
  overrides: run the real check its message asks for, or stop and tell the
  user.
- **Fix the root cause, not the test.** Never change a test just to make it
  pass; when the test itself is wrong, say why in the PR.
- **No PII on public surfaces, private repositories included.** PR text and
  attachment names, review replies, comments and commit messages carry no
  customer or workspace names, ticket IDs (`sc-12345`), internal URLs,
  reporter identity or credentials. Local notes may keep the IDs.
- **Precedence.** These rules first, then the repository's own `AGENTS.md` or
  `CLAUDE.md`, then the toolkit's skills.
