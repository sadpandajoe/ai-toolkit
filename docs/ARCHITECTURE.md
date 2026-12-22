# Architecture

The toolkit is facts and boundaries. It has no workflow engine. Up to v0.3,
a Python runtime classified work by complexity, size and shape, ran
PASS/RETRY/ESCALATE gates with retry budgets, planned review lanes, and bound
prose paragraphs to a model-routing manifest. That machinery made up for
models that needed rails. Current models plan, verify and escalate on their
own, and every such rule went out of date with the next release. v0.4 keeps
only what doesn't decay.

## The admission rule

A line, file or module exists only if it is one of these:

1. **A fact the model can't infer.** Preset and Superset hosts and
   credentials, the external CI that `gh run list` doesn't show, cherry-pick
   incidents, browser-recording traps, the user's thresholds and preferences.
2. **A boundary a hook or script enforces.** The git guard and its verify
   gate, the production refusals in the Preset scripts, the PGM preflight.
3. **A format surviving code parses.** For example, the host table that
   `scripts/preset/hosts.mjs` and its test hold in step.
4. **A Claude Code ↔ Codex portability shim.**

A regression on a newer model is fixed by adding a fact or a boundary, never
by putting procedure back.

## Layers

| Layer | Where | Loaded |
|---|---|---|
| Rules | `rules/universal.md` | Every session, by `hooks/session-start.sh` |
| Skills | `skills/*/SKILL.md`, `extensions/pgm/skills/pgm/` | When a description matches the request |
| Agents | `agents/claude/*.md`, `agents/codex/*.toml` | When a skill hands work to a fresh context |
| Hooks | `hooks/hooks.json`, `hooks/*.sh`, `hooks/lib/` | On every Bash tool call and session start |
| Scripts | `skills/*/scripts/`, `scripts/` | When a skill runs them |

## Agents: when a fresh context pays

A subagent is justified only by context isolation, independence, or a
different tool or model set. Being "a simple task" isn't enough, because the
parent does simple work inline.

- `reviewer`: independence. It hasn't seen how the change was made. It is
  also the contract `second-opinion.py` sends to the other model family.
- `ci-investigator`: isolation. CI logs stay out of the parent's context.
- `qa-runner`: isolation. Browser runs and their artifacts stay out too.

Each agent is one body in two files. A Codex plugin can't ship agents, so
`install.sh` links the TOML files. `tests/test_plugin.py` holds the two
bodies equal.

## Cross-family review

`skills/review/scripts/second-opinion.py` runs `codex exec` from Claude Code
and `claude -p` from anywhere else. The run is read-only: Codex gets
`--sandbox read-only`; Claude gets plan mode, no write tools, and git
read-only commands only. The reviewer contract goes in as system or developer
instructions, and the diff (or a file such as `PLAN.md`) on stdin, so the
worker needs no file pointers.

## The PR gate

A draft PR opens only for a tree a check passed on. `scripts/verify.py -- <command>`
runs the check and records, in `.ai-toolkit/verify.json`, the commit it
started from and the blob id of every path the working tree changed
(`hooks/lib/verify_record.py`). Before `gh pr create`, the git guard compares
that with `git diff --raw <base> <commit>`, where the commit is HEAD or the
`--head` branch: a run before the commit counts once the commit holds exactly
what was tested, and any edit in between does not. The newest run of each
command on that tree must have passed, so a failed run blocks the tree until
that same command passes there or the tree changes. A command whose first
word is no program on PATH and no builtin or keyword of `sh` (exit 126 or 127,
no expansion in the word, no leading `PATH=`) records nothing; one that ran and
then exited 126 or 127 is a failure. Untracked files
a check creates are its outputs, remembered apart from the records, left out
of later runs, and forgotten once deleted.
`--partial` marks a
run of related checks only and names what CI still runs; the PR's test plan
carries the level. The record and the fingerprint stay outside `.git`, which
Codex keeps read-only; adding `.ai-toolkit/` to `info/exclude` is best effort.

The gate has no off switch. A session-wide one is easy to leave on, and v0.3
told users to start sessions with `SKIP_PR_GATE=1`, so an old name would have
switched the new gate off unseen (the session-start hook now warns when it is
still set). When nothing meaningful can run, the user's agreement goes into a
`--partial` record the PR discloses; a misfire is escaped by opening the PR
from the user's own terminal, where the hook does not run.

The gate checks that tests ran, not that the change was reviewed: a recorded
command run is something a hook can check, while whether a review was good
enough is a judgment, so review stays in the `review` skill. The record is a
tripwire against forgetting, not proof: it shows what ran, so a command that
checks nothing is visible in the record. Its known limits:

- it keeps the last 200 runs from the newest 20 commits they started from, so
  200 further runs, or runs on 20 newer commits, drop a failure;
- it is a plain file: deleting it or writing it by hand goes unseen;
- the guard reads the command's text. `gh` behind a variable or an escape
  (`"$GH" pr ready 12`) and a verb a variable hides (`gh pr $V 12`) are gated,
  and flags are read as gh's pflag does, from gh 2.103.0's tables
  (`hooks/lib/gh_args.py`; a flag a newer gh adds grants no draft or help),
  and `gh pr revert` is gated like `create`. A positional word with an expansion
  grants no draft, help or undo (accepted over-block: `gh pr ready --undo
  "$PR"`). Not seen: an unquoted expansion in a flag's value that splits
  into a flag (`-b $V` holding `x --draft=false`) or vanishes so the next
  word becomes the value (`-t $X --draft` with `X` unset); the guard cannot
  tell `$V` from `"$V"`. A `$(...)` is one word of the command it sits in, so
  `gh -R $(echo o/r) pr merge 12` is read and a substitution where the verb
  stands is unknown. What a substitution where the command word stands prints
  is run as the command with the words after it, so that text is read like
  text the guard cannot parse (`$(echo gh pr) merge 12` and `$X $(echo gh pr
  merge 12)` block), with `printf` and `echo -e` escapes decoded. A lookup
  (`$(command -v gh) pr view 12`) is read as the name it looks up, and an
  `echo` of literal words as the command it makes (`$(echo gh) pr merge 12
  --help` is help). Not seen: other encodings of the printed text
  (`$(base64 -d <<< ...)`); a
  command with an unquoted substitution or a backtick span among its words
  grants no draft, help or undo (`-t $(x)--draft`; accepted over-block:
  `gh pr create --draft -t $(git log -1 --format=%s)`). A backtick opens a span
  only outside quotes (`'a`b'` opens none); a command with one is read folded
  and as it is. Text
  the guard cannot parse is searched for `gh`, `pr`, then `ready`, `merge`,
  `create`, `new` or `revert` in order over the whole text as well as piece by
  piece. A function wrapper (`g() { gh "$@"; }; g pr merge 12`), a name from
  the session environment or one the command sets to what the guard cannot
  read behind an unknown wrapper (`setsid "$GH" pr merge 12`, `X=$(echo gh);
  setsid $X pr merge 12`), `gh` aliases and extensions and connector tools
  open a PR unseen. A
  variable the command sets is read by its values, so `g=gh; setsid $g pr
  merge 12` and `c='gh pr'; $c merge 12` block;
- `gh api` PR create, merge and ready are gated: a PUT to `pulls/<n>/merge` (also
  `repositories/<id>/...`) or a GraphQL `mergePullRequest`,
  `markPullRequestReadyForReview`, `enablePullRequestAutoMerge` or
  `enqueuePullRequest` needs `AITK_PR_READY=1`; a POST to `pulls`, a
  `createPullRequest` or `revertPullRequest`, and a GraphQL query the guard
  cannot read (`--input`, `-F query=@file`, a shell expansion or backtick in
  `query=`; a `$name` counts as a GraphQL variable only when an operation's
  definition list declares it and it stands where GraphQL allows a variable,
  inside parentheses: `x: $M(input: ...)` is a field, not a variable) block
  with no override, like an unchecked `gh pr create`. An
  expansion in the endpoint, the method or a `-H` value, or an unclosed `$(`,
  blocks when it could be one of these. Not seen: `gh api $ARGS` (the whole call in a
  variable), a whole path segment that is an expansion standing alone for
  `pulls` or `merge`, and `curl`. Other API writes (refs, contents, merges
  into a branch, `gh repo sync --force`) are not modelled either: for those,
  GitHub's branch protection is the boundary, not this hook. A literal query
  holding a backtick blocks with no override (an accepted over-block), and so
  does one with a `$5` inside a string literal;
- a quoted or escaped operator character standing alone as a word (`'>'`, `\;`,
  a `;` inside a `${...}`, or inside the quotes of a `$(...)` within double
  quotes) reads like the operator and cuts the command. The guard then reads
  the text as well as the words, which stay read with no draft, help or undo
  credit, also as they stand, since a redirection may be a quoted word
  (`G=gh; $G pr -t '>' merge 12`, `git push -o '>' --force origin main`).
  git's words are also read in each real piece with the separators the lexer
  made of quoted words kept as words (`git commit -m ';' --no-verify`), and
  again with each `$(...)` that closes as one word, as an unquoted command's
  are (`git -c x=$(echo y) push --force origin main; echo '|'`). A piece keeps
  what the command's variables hold, and one with an expansion is read as
  well as one that names git (`G=git; $G push $(echo --force) origin main;
  echo '|'`). In the text, a command word that holds an expansion is read as
  gh, as the words are (`G=gh; $G -R $(echo o/r) pr merge 12; echo '|'`). What
  a substitution in command position prints and a shell fed a stdin script
  are read in the merged words too (`$(printf 'gh pr ready 12'); echo '|'`). The
  text is read
  in each piece cut where the shell really separates commands, without
  the quoted words that hold whitespace and without the words of an
  `echo`-like command (its substitutions are read: `echo $(gh pr -t ';' merge 12)`), a
  `gh ... pr ... ready|merge|create|new|revert` or a `gh api` pull request
  mention blocks, and `gh pr create` must run as a command of its own. A
  separator in the inner double quotes of a `$(...)` within double quotes
  triggers it (`"$(echo "a;b")"`), one in single quotes does not. Over-block
  that remains: a verb word as an argument in the same piece as `gh pr`
  (`gh pr list --search merge | cut -d '|' -f1`);
- a shell that runs a script the guard never reads as commands has that
  script read like text that did not parse:
  - when its stdin carries text and it has no script, or `-s`, `-` or
    `/dev/stdin` (a here-document, a here-string, a process substitution or a
    pipe on fd 0; a file there is a script file),
    or the script is a `/dev/fd/N`, the whole command text is read,
    here-document bodies included. The stdin may be the command's anywhere,
    reaching a shell in a group, a subshell, a body or a payload (`{ bash; }
    <<< ...`, `... | (cd x && bash)`, `bash -c 'exec sh' <<EOF`), or an fd
    dup (`<&3`). A shell is any name ending in `sh` (`ash`, `bash5`, `ssh`,
    whose remote shell reads it too), and a command name that is an
    expansion with such a stdin (`$SHELL <<< ...`) counts as one;
  - when the script or a startup file is a process substitution (`bash
    <(...)`, `. <(...)`, `--rcfile <(...)`) or a `-c` or `eval` text holds a
    substitution, the substitutions' text is read.
  A gated `gh`, a `gh pr create`, a `gh api` pull request call, a `git push`
  with a force or delete flag, or a `git commit` in that text blocks, even
  one aimed at a feature branch (an accepted over-block). Line
  continuations are joined, `$'...'` is decoded and `#` comments are left
  out first. `curl ... | bash`
  with none of those stays allowed, and a shell's name as an argument reads
  no script (`docker exec -it app bash`, `ps aux | grep sh`) unless a wrapper
  that runs its words hands it the stdin (`... | docker exec -i app bash`).
  Not read: a script file (`bash x.sh`, also one the same command writes
  first), a payload in a variable (`bash -c "$X"`, `eval "$X"`), words from
  stdin (`... | xargs gh`; git's words behind `xargs` end with a placeholder,
  so `... | xargs git add` stages unknown paths), other interpreters
  (`python3 -`, `perl -e`, `node -e`) and a `<<-` whose delimiter follows a
  space;
- a digit word or `{name}` glued to `<` or `>` after a word boundary is a file
  descriptor (`2>&1`, `{fd}>x`) and is no word; a digit apart from the operator
  (`-o 5 >x`) is an argument, and `gh` reads the command both ways;
- git's words are read without redirections and with each `$(...)` as one word,
  push options as git 2.39's parse-options does, and the words after a `$(...)`
  continue its command for the directory too (`X=$(x) cd D` is a `cd`, `echo
  $(x) cd D` moves nothing, and a prefix's options keep it a prefix: `command
  -p $(x) cd D`). A word is read by what it may come out as when its
  expansions are empty or take their default: a word that may come out as
  nothing (a `$(...)` whatever its body, `$X`, `${X:-${Y}}`, `{,}`, a backtick
  word) leaves the next word the command as well, and one that may come out
  as `cd` or `git` may be that command (`${X}cd D`, `$X'cd' D`, `{c,}d D`,
  `${GIT:-git} push`). So the directory after `$X cd D` is unknown, `$X git
  push` and `git $X push` are read as git, and a quoted `"$X"` reads the same
  (an accepted over-block).
- variables are read by every value the command gives them (`shell_values`):
  a literal value assigned anywhere counts, whatever runs last (`P=push;
  P=status true; git $P` may push), and a value with several words is split
  where a word with a space could run nothing, the command word and git's
  subcommand (`P="push --force origin main"; git $P`, `CMD="git push"; $CMD
  --force origin main`). A variable the command never touches is the session
  environment's, set by the user, and keeps the readings above (`git $X
  status`). So does, as the command word and git's subcommand, one that no
  top-level statement assigns before its use, which may still hold the
  session's value there: a prefix (`G=ls true; $G commit -n`), a subshell,
  a branch, a body, or a list after `&&`, `||`, `|` or `&`. git's subcommand as an expansion the guard cannot read (a
  substitution, an operator form, an array, `$@` after `set`, a variable set
  by `read`, `printf -v` or another builtin that assigns, or to a value that is
  not literal; a name that is only a word of another command, `git tag
  "$tag"`, is no write) blocks: write it
  literally. A command word the command sets to a value the guard cannot read
  is read as `git push`/`git commit` for an explicit main destination, a
  ref-wide flag or a long `--no-verify`, and the text that can be its value
  (the segments that write it, here-strings, here-document bodies) is read as
  text. Positional parameters are split in the same two places. A value is
  read wherever it stands in a word (`F=force; git push --$F origin main`), a
  function's positional parameters by the call's words (`f() { git push $1
  origin main; }; f --force`, in a shell's text too; a literal default is
  the call's word or the default, `${1:-feature}`; in a shell's text, a
  function's body has its call's words and the text outside it the shell's,
  left out where `set --`, `shift` or a command word that may be one
  (`s=shift; $s`, `$(echo shift)`; not a name only the session environment
  sets) moves `$1`; where the text defines a
  function, moves `$1` or holds another shell's text, it is also read with
  the shell's words put in everywhere, as main reads it, with no default
  filled in a body or after a move; after `shift`, in another operator form such as `${@:2}`, or
  behind `${!#}` they are unread), and, in a push, a value with a space split too
  (`F="origin +main"; git push $F`) and a word whose expansions are empty or
  take their default as each option or refspec it may then be (`git push
  origin main ${X}--force`, `--for${X}ce`). A push word the guard cannot read
  blocks: a command substitution (`$(echo --force)`) other than one printing
  the current branch (`$(git branch --show-current)`, `$(git rev-parse
  --abbrev-ref HEAD)`, `$(git symbolic-ref --short HEAD)`, glued to a word
  too, `HEAD:$(git branch --show-current)`, or a variable set only to one), a
  placeholder another program fills in (`find -exec`'s `{}`; behind `xargs`
  a word that holds its replace string, the last `-I`, `-J`, `-i` or
  `--replace` given (for BSD's `-J`, only a word that is the string), `xargs
  -I % git push % origin main`, and words appended
  after git's when it has none, when no word holds it, or with `-n`, `-L` or
  `-s` beside it; behind `parallel` or `fd -x` words appended), and a variable the command sets in a
  way the guard cannot follow (`G=$F`, an array, `read`, `${F,,}`, `${!F}`,
  `$@` after `set`). So a tag pushed through a substitution (`git push origin
  "v$(cat VERSION)"`) and an unforced push to a placeholder (`xargs -I{} git
  push origin {}`) block, accepted over-blocks: push it by name. Not seen: a
  whole option or refspec word from the session environment (`git push origin main $F`, `git push origin "$X"`,
  `git merge $V x`, `git -c "$K" commit`), the unreadable words of a push guessed twice (above), and a variable
  set for later commands through a file the shell sources at start;
- brace words are expanded in bash's order, sequences included, for the whole
  segment in both walkers (`git {push,origin} --force main`, `{gh,pr} merge 12`,
  `ma{i..i}n`); past 1,024 words a segment that names git or gh blocks. A
  command whose every brace is quoted is not expanded (`gh api graphql -f
  query='{ a, b }'`); when one stands outside quotes or in a substitution, a
  quoted brace in another word is expanded too (an accepted over-block);
- an expansion the guard cannot resolve, as the command name (`$GIT`, `$(which
  git)`, a backtick span) or behind a command that is not a printing one with a
  git command name after it (`setsid $GIT push`, `setsid $(which git) 2>/dev/null
  commit`, `svn --username "$U" commit`),
  is read as git by git's own rules, in command order and with the command's
  environment, each `$(...)` one of its words as a literal git's is (`$GIT
  commit -m $(cat msg) -n`, `$GIT -c x=$(echo y) commit -n`): it blocks what a
  literal `git` there would. A push guessed twice, git behind an expansion and
  its subcommand from one (`$X $(command -v gh) pr edit -b "$(cat b)"`), is
  read by its literal words only: a push word it cannot read does not block it. A reading whose
  subcommand is no git command, that runs outside any repository, or whose
  subcommand cannot be read is dropped; past 16 the command blocks. Such a
  reading, or git's subcommand guessed from an expansion (`git $X`), with an
  option git 2.39 does not know is probably not git: it has no effects and no
  unknown-option rule, but a commit's known options and literal paths are
  still read (`$(which git) commit -a --bogus` stages a tracked state file).
  The words after it also block when they push with a force, delete or
  no-verify flag or define an alias; a variable the command sets only to git
  is git, read by git's rules (`G=git; $G push --force origin feature` is
  allowed, as `git push --force origin feature` is), behind a command the
  guard does not know too (`G=git; setsid $G $P --force origin main`). A
  variable that holds a command which runs text or words is read as that
  command (`X=eval; $X 'git push -f origin main'`, `env`, `trap`, a shell).
  Behind a command the
  guard does not know (`setsid`, `caffeinate`, `flock x`, or an option's
  value it takes for the command: `exec -a echo`), a later word that may start git (git with a git
  command or an alias the repository configures, `setsid git ci`) is read as
  the command too; past 16 of them the command blocks. A push with a
  placeholder another program fills (`find ... -exec git push origin {}`,
  `xargs -I{}`, `... | xargs git push`) blocks. A printing command (`echo git push`) runs
  none. Accepted over-blocks: a word list or a remote command that holds a
  forced push (`for w in git push --force ...`, `ssh host git push --force
  origin main`, `docker exec app git push ...`). git nested more than 8 levels
  deep blocks. The text handed to a shell is read the same way in both walkers
  (`shell_payloads`): bash's option grammar (`bash -c -x 'cmd'`), env's getopt
  clusters (`env -iS 'cmd'`, `-uHOME`, `--sp=cmd`), fish's getopt (`-c'cmd'`,
  `-ic`, `--comm`, `-C`), pwsh's parameters case-insensitively and by prefix
  (`-Command`, `-Com`, `-c` with every later word joined, `-cwa`,
  `-EncodedCommand` decoded, and Windows PowerShell's first plain word),
  `trap -- 'cmd'`, and a later `-c` or `--command`, or a later fish or pwsh with
  its own words, behind a command that is not a printing one, git or gh (`flock
  -c`, `su -c`, `script -c`, `$SHELL -c`, `x pwsh -Command`); past 8 such
  strings, one that names git or gh blocks. pwsh's `-Command` is read wherever
  it stands, so no switch before it is taken for a value (`-Interactive
  -Command`). fish's and pwsh's text is read by bash's grammar, so text with
  `(`, `$` or fish's exporting `set` that pushes, commits or runs a gated `gh
  pr` blocks (`fish -c 'git push --force origin (echo main)'`, `pwsh -c
  "git push --force origin ('ma'+'in')"`); a single-quoted string is literal
  in both and is left out, where the text has no double quote, backslash,
  backtick or comment (`# don't`, `<# ... #>`) that could hold an apostrophe
  (`git commit -m 'fix (scope): x'`);
- what git changes on the way to a later push or commit is read from one table
  of what is neutral (`git_effects`, with git 2.39's options in `git_options`):
  each subcommand's effect on the branch, the index, where a push with no
  refspec goes, and whether it commits the index itself. A reader is neutral
  only when every option is one it knows. So `git branch -M main`, `symbolic-ref
  HEAD`, `rebase X main`, `bisect` or a third-party git command before a forced
  push of HEAD makes the branch unknown; `cherry-pick -n`, `merge --squash`,
  `stash pop` or an unlisted command before a commit blocks it (run the commit
  as a command of its own); `git mv`, a tree read into the index (`checkout X --
  f`, `reset X -- f`, `restore --source`, and `checkout -p X`/`reset -p X`,
  whose every hunk may be taken, read by git's own pathspec rules, so `'*.md'`
  and `:(icase)` count, and every path of the tree for
  `--pathspec-from-file`), `submodule add`, `reset --soft`, `commit -a` and
  `commit -p` (the tracked changes) and a commit's own pathspecs name what they
  stage; `git checkout main --`, with nothing after the `--`, is a branch
  switch; `add --pathspec-from-file`, `update-index --stdin`, `commit
  --interactive` and a path another program fills in (`find -exec git add {}
  +`, and `xargs git add`, whose words the guard ends with such a placeholder)
  stage unknown paths; and
  `merge`/`rebase`/`cherry-pick`/`revert --continue`, `am --continue` and
  `write-tree` get the state-file rule. `branch -u`, `remote rename`, `push
  -u` and `pull`/`fetch --set-upstream` make the destination of a later forced
  push with no refspec unknown. A `git config` write or unset of
  `core.hooksPath` (a removed or renamed `core` section and `--edit` too), an
  include (`include.path`, `includeIf.*.path`), `commit.gpgSign` turned off (or
  the `commit` section removed), and `core.hooksPath` inline on any git command
  block, read in git 2.39's grammar (a long option by a unique prefix,
  `--unset-a`, `--fil`, `-t` and short clusters, `-zf FILE`; an ambiguous one
  is skipped) and a newer git's subcommands (`git config set`, whose
  abbreviated options are its own: `set --g`, `unset --a`), a key with an expansion in each
  form it may come out as (`core.hooks${X}Path`, inline `-c` keys too): a
  verb counts only first (`git config core.hooksPath get` stores
  `get`), and one operand alone is a read; so do `pull
  --no-verify`, `am -n`, and `HUSKY=0` or `SKIP=...` on a commit, a push, or a
  merge, `am`, rebase, pull, cherry-pick or revert. A
  push is forced by its configuration too: `-c remote.<r>.push=...main` (`+`
  or, on a forced push, not), `-c remote.<r>.mirror=true`, `push.default=
  matching`, an inline push key with a value the guard cannot read, or a `git
  config` of a push-destination key (`remote.*.push`, `remote.*.mirror`,
  `push.*`, `remote.pushDefault`, `branch.*.merge|remote|pushRemote`, dotted
  remote names too, or a renamed or removed `remote.*` or `branch.*` section)
  earlier in the command. `git send-pack` is read like a
  push, `--prune` with a glob refspec like a delete, and a destination with
  a glob character that may match main/master as main (`+mai?`, which the
  shell expands to `+main` beside a file of that name). Not modelled: a plain,
  unforced push to main (`gh pr checkout 12 && git push origin HEAD:main`),
  which GitHub's branch protection refuses, and programs that run git
  themselves (`./switch.sh && git push -f origin HEAD`);
- the guard's own git queries take from the command only the variables that
  choose the repository and index, run git's absolute path from the hook's own
  PATH, and never run fsmonitor or write the index or a file, since they run
  before the command is approved:
  - the add dry run takes only options that cannot write. `-p`, `-e`, `-i`,
    `--refresh`, `--no-dry-run` or an unknown option makes the add's paths
    unknown without running git;
  - a revision that starts with `-` is never passed (`--source=--output=f`
    would make `git diff` write `f`);
  - a worktree is compared with plumbing (`diff-files`, `diff-index`), since
    `git diff` refreshes the index and writes it. A file touched but unchanged
    is listed then: a commit counts it, and the verify gate drops it by
    content.
  They list paths raw (`-z`:
  `core.quotePath` would quote `.ai-toolkit/café.md`) and from the top of the
  repository (`diff.relative=false`), and a dry-run line they cannot read (a
  newline in a path) makes the add unknown. What they then cannot see
  is unknown: a commit or push with `HOME=`, `XDG_CONFIG_HOME=`,
  `GIT_CONFIG_GLOBAL=`/`SYSTEM`/`NOSYSTEM`/`PARAMETERS`, `env -i` or an unset
  HOME blocks; an add under one, or with an inline key that may change what it
  lists (`-c core.excludesFile=`), stages unknown paths. An assignment reaches
  git as bash passes it on: a prefix on a shell, `eval` or a function call is
  in what they run (`HUSKY=0 sh -c 'git commit'`), `export`, `declare -x`,
  `typeset -x` and `set -a` export it (before its value too: `export HUSKY;
  HUSKY=0`; and in a shell started with `-a`), and a plain assignment of a
  name the session always exports (`HOME` and the other variables above)
  holds for every later command (`HOME=/x; git commit`, with a redirection
  too: `HOME=/x >/dev/null; git commit`; whether an assignment is a prefix or
  a statement is read from the command's text, a value's glued text with it:
  `HOME=$(pwd)/.home; git commit`); `HUSKY=0; git commit`
  does not reach git. A hook-skip value the guard cannot read
  (`HUSKY=$(echo 0)`) counts as a skip, and a commit or push in a command that
  sets one of these variables where the guard cannot follow it to git blocks,
  wherever in the command it is set: by a builtin (`read`, `printf -v`), `for`,
  an append, a value it cannot read on a command that may run git (one that
  names git or holds an expansion, or, past `env`, `timeout` and the like, a
  shell reading `-c` text or stdin, `eval`, `trap`, `source`, or a function the
  command defines, `f() {` or `function f {`, whose body may; not
  `HOME=$(mktemp -d) npm test`, `env CI=1 npm test`, `bash scripts/test.sh`,
  `bash -c 'npm test'` or `t` with `t() { npm test; }`, at any depth: `if
  HOME=$(mktemp -d) npm test; then ...`), in a
  function body, group or branch, in `eval` or `trap` text, as a name an expansion builds
  (`export $A=0`, `env HUSKY${X}=0`), or behind `env` as a variable the
  command sets to an assignment, by a default too (`E=HUSKY=0; env $E git
  commit`, `: ${E:=HUSKY=0}; env $E git commit`). An alias the
  command writes with `git config` and then runs is expanded (`git config
  alias.ci 'commit -n' && git ci`); one it unsets or cannot read blocks. A repository's own filter drivers still run in the guard's `git add
  --dry-run`, as in the add itself. A dry run git refuses (an ignored path
  without `-f`, or the index locked by another git process, such as an
  editor's) leaves only the add's literal pathspecs, so `git add -A && git
  commit -m x` run while another git holds `index.lock` stages a state file
  unseen;
- the model misses element and nameref assignments: `S[0]=x A=M` as one
  segment, `declare -n R=S; R=M`, `S[a[0]]=M` and `declare 'S[0]=M'`;
- the directory a `gh pr create` runs in comes from `shell_dirs`' static
  model: a subshell's `cd` is restored, and a `cd` that may not have run (after
  `||`, after `&&` once the list ends, in a pipeline, in a list ended by `&`, in
  an if/while/until/for/select/case body, in an `eval`, or in text with a quoted
  or escaped operator character, `find -exec ... \;` included, an accepted
  over-block) leaves the directory unknown until an absolute `cd`, and so does
  everything after a function definition that a `cd` follows;
  `cd -`, `popd` and a bare `pushd` leave it unknown too, which blocks the
  decisions that need it. A directory the same command creates, `GIT_DIR`,
  `GIT_WORK_TREE`, a variable that is not a literal path set earlier in the same
  command (`S=/repo; cd $S` is read, `$PWD`, `${S:-x}` and `$S$T` are not),
  a sourced file's `cd`, `CDPATH`, `pushd +N`, `cd ~-`,
  `C=cd; $C X`, `trap 'cd X' DEBUG` and `eval "$X"` are not
  followed;
- spellings the guard does not read, holes main has too, named rather than
  read one by one (a static tripwire cannot close every bash spelling; the
  PR's bar since its tenth review is regressions, over-blocks and crashes):
  - variables the shell sets itself, read as the session's: `$REPLY` after
    `read`, `$_`, `$OPTARG`, `$MAPFILE`, `$BASH_REMATCH`;
  - a default that holds a space, read as one word (`git push ${X:---force
    origin main}`), and a function called with words inside backticks (``echo
    `f +main` ``);
  - xargs' placeholder where no push word or commit path stands (`xargs -I %
    git % --force origin main`, `git config % ...`), `parallel "git push ...
    {}" ::: main`, and `gxargs`;
  - positional parameters split inside `sh -c` text (`sh -c 'git push $1' _
    '--force origin main'`), `$0`'s default (`bash -c '... ${0:-x}' --force`),
    `"${@:2}"` as the command, `${1@E}`, and a word after `shift` that is not a
    push word;
  - a function whose `{` is on the next line, or whose body is `( ... )`, `if`
    or `for`, read as no function;
  - `eval` with several words, one holding a space (`eval 'git push' --force
    origin main`);
  - git through a second variable or a value with more words (`H=$G`,
    `G='git -c x=y'`, `${G}t`), and `X=eval; Y=$X; $Y`, `X=ev; ${X}al`;
  - a lookup with a redirection after it as a shell text's first word
    (`bash -c '$(which git) 2>/dev/null commit -n -m x'`);
  - a hook or config variable set outside a shell's text and used inside
    it (`E=HUSKY=0; bash -c "env $E git commit"`), or through a command or
    name an expansion holds (`N=HUSKY; export $N`, `/usr/bin/env $E`,
    `X=export; $X HUSKY=0`; one set inside a shell's text is read there, as
    `command export $A=0` is), allexport turned on
    another way (`set -eo allexport`, `bash -c -a`, `SHELLOPTS=allexport`), and
    arithmetic or default writes (`((HUSKY--))`, `${HUSKY:=0}`); the doubt
    rule applies to every commit or push in the command, before the write too;
  - a prefix on a special builtin, which POSIX `sh` keeps after it (`sh -c
    'HOME=/tmp/h :; git commit -m x'`; bash outside POSIX mode and zsh do not);
  - an empty expansion glued to a word that is no push word or config key
    (`git merge ${X}--no-verify x`, `git pull ${X}--no-verify`, `git am
    ${X}-n`, `git -c${X} core.hooksPath=...`), and a key built by a
    substitution (`core.hooks$(echo P)ath`);
  - an alias the command writes and then runs behind a wrapper (`setsid git
    ci`), runs before it writes it in a loop's next pass (`for i in 1 2; do
    git ci -m x; git config alias.ci 'commit -n'; done`), or writes into a
    config file directly;
  - fish's and pwsh's grammar beyond `(`, `$` and fish's exporting `set`
    (escapes, `set --global --export`, `iex`, `Start-Process`, `origin,main`,
    an en dash for `-`), and pwsh fed its command on stdin (`... | pwsh`);
- it checks the local commit, while the PR shows the pushed branch;
- the could-not-start rule reads only the first word, so a check that goes on to
  run more after a missing first program (`"no-such-tool; exit 127"`), a leading
  redirection (`"2>err.log ./run-tests.sh"`) or a function it defines
  (`"f() { exit 127; }; f"`) records nothing; and the other way, a typo behind
  `exec` or an expansion (`"exec pytets"`, `"$HOME/bin/pytets"`) records a
  failure only the user can get past.

## Local notes

`PROJECT.md`, `PROJECT_ARCHIVE.md`, `PLAN.md`, `WATCH.md`, `CHERRY_PICK.md`
and `CI_FIX.md` are freeform working notes with no schema. The git guard
refuses to commit them, and anything under `.ai-toolkit/`. The `handoff`
skill describes how to keep them.

## Install

Both CLIs install the repository root as a plugin from the one-plugin
marketplace in `.claude-plugin/marketplace.json`. Claude Code discovers
`skills/` and `hooks/hooks.json` by convention, and its manifest adds the PGM
skill and the agents. The Codex manifest names the skills and hooks. Codex
runs plugin hooks only after the user trusts them in `/hooks`; until then
neither the rules nor the git guard reach a session, so `install.sh` adds a
marked block to `${CODEX_HOME:-~/.codex}/AGENTS.md` that tells the model to
stop and ask for the trust when the rules are missing.
