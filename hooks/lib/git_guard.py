"""The git guard: block git and gh commands that bypass the toolkit's safety rules.

Run as `python3 -E -s hooks/lib/git_guard.py` with the PreToolUse payload on
stdin (`hooks/prevent-project-commit.sh` does this). It imports only the
standard library and its siblings `shell_tokens` and `verify_record`, so it runs
without the rest of the toolkit. Exit 0 allows, exit 2 blocks
with the reason on stderr, which the agent sees.

Blocked:
- `git commit --no-verify` / `-n`, `--no-gpg-sign`, and the `core.hooksPath`
  and `commit.gpgsign=false` overrides, also through `-c`, `--config-env`,
  `GIT_CONFIG_*`, aliases and `git config`; `--no-verify` and `--no-gpg-sign`
  on a merge, rebase, cherry-pick, revert, pull or am; and `HUSKY=0`,
  `LEFTHOOK=0` or `SKIP=...` on any of those, a commit or a push;
- `git push --no-verify`, force-pushing main or master, and deleting them. A
  push with no refspec goes to the current branch, or to the branch a `git
  switch`, `git checkout` or `git branch -M` earlier in the command leaves
  checked out;
- a push that puts commits on main or master that no remote's main or master
  has, unless the user set `AITK_PR_READY=1` in the environment the session
  started with. Syncing a fork and the first push of a new repository are fine;
- a commit that includes a local workflow state file (`STATE_FILES`) or any
  path under `.ai-toolkit/`, including files added
  earlier in the same command (`git add PROJECT.md && git commit`): the hook
  runs before the add, so the staged set is `git diff --cached` plus what those
  adds would stage, listed with `git ls-files`;
- `gh pr create` (or `gh pr new`) without `--draft`, and `gh pr ready` and
  `gh pr merge`, unless the user set `AITK_PR_READY=1` in the environment the
  session started with (set only when the user asked in words); the same for
  `gh pr revert` without `--draft` and for `gh api` calls that open, ready or
  merge a pull request;
- `gh pr create` (or `gh pr new`), and a `gh api` call that opens a draft, when
  no check has passed on the exact tree it opens: `scripts/verify.py` records
  the runs (`verify_record`), and no override lifts this. The tree is HEAD's in
  the directory the command runs in, or the `--head` branch's; a directory the
  guard cannot follow, or a creation it cannot read, blocks;
- a command that assigns or exports any toolkit override itself (a prefix, an
  assignment-only segment, `env`, `export`/`declare`/`typeset`/`readonly`/
  `local`, a literal `+=` append, inside `bash -c`, `eval`, `env -S`, a
  substitution or a function body, behind a redirection, or after an `env`,
  shell or `eval` word later in the argv), whatever it runs: overrides count
  only from the session environment, so the hook never reads them from the
  command.

Every command the shell would run is checked: newline- and `;`-separated
commands, and-lists and or-lists, subshells, `sh -c` and `eval` payloads,
command substitutions, shell functions, and commands behind `env`, `sudo`,
`command`, `timeout`, `nohup`, `xargs`, `nice`, `ionice`, `stdbuf` or `time`.
A command that mentions git or gh and cannot be parsed blocks; an internal
error blocks a command that mentions git, gh or an override, and the wrapper
fails closed on those when python3 is missing.

The guard is for a cooperating agent's mistakes and shortcuts, not for evasion
(docs/ARCHITECTURE.md). `tests/guard_commands.json` is its bar: what it blocks,
what it allows and the mistakes it misses.

Its own git queries only read, and take from the command only the variables that
choose the repository, so evaluating a command runs and stages nothing.

Known limits (a tripwire, not a shell sandbox): a git alias defined in a file
the hook cannot read, API calls other than the ones above, and programs that run
git themselves are not seen. A `$(...)` is scanned even in single quotes, so one
that only prints text blocks like a live one; quoted here-documents, and
single-quoted or escaped backticks, are read as text.

Override-assignment check: a tripwire, not a sandbox. It is the opt-in token
scan of `shell_tokens.commands(..., include_assignments=True)` and nothing more:
it reads the command the way the git checks do, through recognized wrappers,
`builtin`/`command` prefixes, redirections, function bodies, a later `env`,
shell or `eval` word, and `bash -c`, `eval`, `env -S` and substitution
payloads. It blocks a literal truthy assignment, every `+=` append and a bare
or valueless export of an override (`declare -p` only prints), and an
`integer`/`float` declaration or any attribute beyond x/g/r/p (`-i`, `-n`, `-F`,
`-E`, `-Z`, `-T`) that mentions an override, because those change the value the
literal text shows. Text that only mentions an assignment is allowed: `echo
NAME=1`, `git push # NAME=1`, `git log --grep=NAME=1`, a commit message or a
`git grep` pattern that carries export wording and a name.

What actually protects the PR boundary is elsewhere: a non-draft `gh pr create`,
`gh pr ready` and `gh pr merge` read `AITK_PR_READY` only from the session
environment. This check keeps the agent from shopping for an override it
cannot get.

Known limits of the scan, each a real override it does not see:
- brace expansion that builds a name (`env {NAME,X}=1 ...`);
- arithmetic setters, which export under `set -a`: `(( NAME = 1 ))`,
  `let NAME++`, `let NAME=1`, `((++NAME))` after a falsy export, an indexed
  write (`NAME[0]=1`) and a `${NAME:=1}` expansion;
- array-literal (`NAME=(1)`), process-substitution (`NAME=<(...)`) and
  carriage-return values, which read as falsy or empty;
- heredoc bodies, which the tokenizer skips, so a body piped to a shell is not
  read (the same property keeps prose in a heredoc commit message allowed);
- a name quoted with a locale string (`AITK_PR_$"READY"`);
- a redirection operator erased with a quoted or numeric option value
  (`env -u '>' NAME=1 ...`);
- shell-specific grammar: a zsh anonymous function (`() { ...; }`), a function
  named after a wrapper (`env() { ...; }`), `nocorrect`/`repeat N`/`coproc`
  before a prefix, and a nameref set by a plain value
  (`declare -n r; r=NAME; declare -x r=1`);
- `read`, `printf -v` and `mapfile` (write targets, not assignments),
  `source`/`.` and scripts run separately, dynamically built names (`${!v}`,
  `eval "AITK_PR_$X=1"`), ANSI-C-quoted names (`$'\\x41ITK_PR_READY=1'`),
  substitution-built assignments (`env $(printf '...') ...`), aliases (the body
  is quoted text) and profile writes, which alter later shell startup rather
  than this command.

`tests/test_git_guard_hook.py` pins every case above in `OVERRIDE_SCAN_LIMITS`;
a fix moves the case into the BLOCK list and out of this list. (Operator runs the shell
lexer returns as one token, `;(`, `)&&`, `&&(`, `|(`, `f()(`, are split into their
operators by `shell_tokens.tokenize`, so the subshell or function body after one is read;
that case moved to `OVERRIDE_ASSIGNMENT_BLOCK`. A quoted word made only of operator
characters is split too, an accepted over-block.)

Time limit: a PreToolUse hook that runs past its `timeout` in hooks/hooks.json (30 s
here) FAILS OPEN, the tool call runs. `main()` therefore parses under
`DEADLINE_SECONDS` (`shell_tokens.deadline`, a SIGALRM timer that raises a
BaseException no `except Exception` swallows): a command not finished in time blocks as
too large or complex to check, whatever it mentions, since quoting can hide git from a
text match. Heads are compared without case (`GIT`, `Gh`), and the fail-closed
mention patterns and the wrapper's prefilter ignore case too.
Over-blocks the scan accepts: `echo env NAME=1` (a later `env` word restarts
the scan) and a single-quoted `$(NAME=1)` (substitution bodies are scanned
wherever they are quoted).

`gh pr ready` / `gh pr merge` traversal: the default traversal of
`shell_tokens.commands` rescans from every later `gh`, `git`, shell, `env` or
`eval` word (and from the string after a later `-c`) behind any head that is
not `gh`, `git` or a command that only prints (`echo`, `printf`, `cat`, `grep`,
...), so `setsid`, `uv run`, `flock`, `chronic`, `watch -n1`, `find -exec ...
\\;`, `builtin command`, `su -c` and `eval -- '...'` payloads are seen, even
when an earlier argument is itself named `gh` (`flock /tmp/gh gh pr merge 12`).
Function-definition heads (`name() {`) are dropped (`echo() { gh pr ready 12; }; echo`).
Text git itself runs is never resolved (block on sight): the words after `git
rebase -x`/`--exec` (every spelling), `git bisect run`, `git submodule foreach` and
`git for-each-repo` (the git command after its options), and the whole segment of a command that carries an inline alias (`git -c
alias.NAME=...`, `-calias.NAME=...`, `--config-env=alias.NAME=VAR`, a
`GIT_CONFIG_KEY_n=alias.NAME` assignment, a bare `alias.NAME=...` word in a segment
with a `git` word, and `git config alias.NAME ...`; a bare `alias.NAME` word alone
(`grep alias.x`, `git push origin alias.cleanup`) is no alias; with or without a
wrapper in front), are only checked for a MENTION of a gated operation after the quote characters,
backslashes and backticks are removed (`shell_tokens.mentions_gated`: `gh` followed
later by `pr`, `git` followed later by `push`, a bare `push`, `pr ready`/`merge`/
`create`/`new`). A mention makes the command unreadable and it blocks. No alias is
looked up, so a builtin and an alias are not told apart. Plain `git rebase -x 'make
test'`, `git bisect run ./t.sh`, `git submodule foreach 'echo $name'` and `git -c
alias.st=status st` are not affected. Budget: the traversal charges the characters of
every tail it rescans, every string a later `-c` word hands to a shell and every `$(...)`/backtick body
it scans against `MAX_TAIL_CHARS` for the whole call (the first tokenize of the command
and the walk of an `sh -c`, `eval` or `env -S` payload are not charged; nesting is bounded by `DEPTH_LIMIT`); a segment past it, and every later segment that
would read more, is one unreadable command (`true sh sh ...` thousands of times, a few
words around one 100 KB word, or `$(` thousands of times) and blocks whatever its text
says, so a `gh pr merge 12` after the budget is spent blocks too. It accepts over-blocks
on commands that only carry such a word after an unknown head (`ssh host gh pr merge
12`), on any gated mention in a segment that also carries an inline alias or in the
words git runs (a commit message that says `gh pr merge` next to `-c alias.x=...`, an
alias that is never invoked, `git rebase -x 'echo push'`, a filename such as
`./push.sh`), and on a quoted `()` followed by a quoted `{`, which reads as a function
head (`echo '()' '{' gh pr ready 12`). Known limits, each a real `gh pr ready`/`merge`
it does not see (pinned in `PR_PUBLISH_LIMITS`): `gh` reached through a variable
(`g=gh; $g pr merge 12`), a quoted command string handed to a wrapper that runs it
through a shell without `-c` (`watch 'gh pr ready 12'`, `tmux new-session '...'`), every
git config value or tool option that runs a shell other than an inline alias (`git
filter-branch` filters, `git -c core.pager=...`, `-c credential.helper='!...'`, `git
difftool -x`, `sequence.editor`, `core.editor`, `diff.external`, `core.sshCommand` and
`mergetool.<n>.cmd` are the same class), `GIT_CONFIG_*` or an alias value exported by an
earlier command (the alias key and the text in different segments), an alias an earlier
call or a file already holds (`git config alias.m '!gh pr merge'` blocks, but the later
`git m 12` is an ordinary git command, as is a value routed through a variable), an
alias value assigned in the environment of a shell whose payload names the key (`env
A='!gh pr merge 12' sh -c 'git --config-env=alias.x=A x'`), and `GIT_DIR` on `gh`
itself.

Dashed git entry points are read as their subcommand wherever git is looked for
(`git-push`, `$(git --exec-path)/git-rebase -x ...`, `git-submodule foreach`, `git
submodule--helper foreach`), but only a name git installs (`shell_tokens.GIT_ENTRY_POINTS`)
counts: any other `git-*` head (`./git-run`, `git-x`, `/opt/x/git-wrap`) is an ordinary
executable and gets the wrapper rescan like `setsid`. A variable that holds an entry
point is read the same way (`G=git-push; $G -f origin main`). Accepted over-blocks: a later
argument word that names an entry point restarts the scan, so `chmod +x bin/git-push`
and `make git-push` read as a push, and so does an executable named `./git-push`. The
inline-alias `-c alias.x` word counts only among git's own global options, before its
subcommand (`git -C d -c alias.x x` counts; `grep -c alias.x`, `git grep -c alias.x docs`
and `git log -c alias.x push` do not; a `g -c alias.x x` wrapper is an accepted miss). A
`-C` or `cd` target that holds `$`, a backtick, a glob character (`*?[`), a tab, a newline (or
`~` for `-C`) leaves the working
directory unknown (`None`) before any path arithmetic, so the review gate blocks `cd
"$X" && gh pr create` with "cannot follow" (`cd "$(git rev-parse --show-toplevel)"`, exactly
that text, is read as the git top level instead), and the global options that take a separate value
(`--attr-source`, `--super-prefix`, `--namespace`, `-C`, `-c`, `--git-dir`,
`--work-tree`, `--config-env`) do not hide the subcommand. The patterns that scan
unresolved text are searched in order, once (`shell_tokens.words_in_order`), so a
long text that does not match is read in linear time, and so is the scan of
`$(...)`, backtick and `<(...)` bodies for a git commit or push (`has_unsafe_git_substitution`:
one pass over the openers, a position index for the git words).
"""

from __future__ import annotations

import bisect
import json
import os
import re
import shlex
import subprocess
import sys
from typing import Iterator

import shell_tokens
import verify_record


# Local workflow state that never belongs in a commit, matched by basename.
STATE_FILES = (
    "PROJECT.md",
    "PROJECT_ARCHIVE.md",
    "PLAN.md",
    "WATCH.md",
    "CHERRY_PICK.md",
    "CI_FIX.md",
)


SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "|&"}
SHELL_KEYWORDS = {"if", "then", "do", "else", "elif", "while", "until", "for", "select", "case", "!", "{"}
# Wrappers that run the rest of the line as a command, after their own options.
RUNNING_WRAPPERS = {"timeout", "nohup", "xargs", "nice", "ionice", "stdbuf", "exec"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
MENTIONS_GIT = re.compile(r"\bgit\b|\bgh\b", re.I)
# The in-process time limit of `main()`. A hook past its timeout in hooks/hooks.json (30 s)
# fails open, so the guard stops itself first and blocks what it could not finish reading.
DEADLINE_SECONDS = 20.0
GH_GLOBAL_VALUE_FLAGS = {"-R", "--repo", "--hostname"}
PROTECTED_DIRECTORY = ".ai-toolkit"


class Blocked(Exception):
    pass


def block(message: str) -> Blocked:
    return Blocked(f"BLOCKED: {message}")


def resolve_path(base: str, path: str) -> str:
    if os.path.isabs(path):
        return path
    return os.path.abspath(os.path.join(base, path))


def follow(base: str, path: str) -> str:
    """Where `cd <path>` or `git -C <path>` leads from `base`."""
    if path in shell_tokens.TOPLEVEL_SUBSTITUTIONS:
        return shell_tokens.git_toplevel(base) or base
    return resolve_path(base, path)


def is_git_executable(token: str) -> bool:
    """`git` or a path to it, whatever the case (`GIT` runs git on a case-insensitive filesystem)."""
    return token.lower() == "git" or ("/" in token and os.path.basename(token).lower() == "git")


def config_pair(raw: str) -> tuple[str, str]:
    if "=" not in raw:
        return raw, ""
    key, value = raw.split("=", 1)
    return key, value


def configs_from_env(env: dict[str, str]) -> list[str]:
    configs: list[str] = []
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        return configs
    for index in range(count):
        key = env.get(f"GIT_CONFIG_KEY_{index}")
        value = env.get(f"GIT_CONFIG_VALUE_{index}", "")
        if key:
            configs.append(f"{key}={value}")
    return configs


def register_config(action: dict, raw_config: str) -> None:
    action["configs"].append(raw_config)
    key, value = config_pair(raw_config)
    if key.lower().startswith("alias."):
        action["aliases"][key.split(".", 1)[1]] = "commit --no-verify" if value == "<config-env>" else value


def git_base(action: dict) -> tuple[list[str], str]:
    git_args = ["git"]
    if action.get("git_dir"):
        git_args.append(f"--git-dir={action['git_dir']}")
    if action.get("work_tree"):
        git_args.append(f"--work-tree={action['work_tree']}")
    return git_args, action["workdir"]


# What a query takes from the command's environment: which repository and index, nothing git runs.
REPOSITORY_VARIABLES = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}


def git_output(action: dict, args: list[str]) -> str | None:
    """The output of a read-only git query where `action` runs, or None when git refuses it."""
    git_args, workdir = git_base(action)
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    reads_config = args[0] == "config"  # looking a key up runs nothing the config names
    for name, value in action.get("env", {}).items():
        if name in REPOSITORY_VARIABLES or (reads_config and (name == "HOME" or name.startswith("GIT_CONFIG"))):
            env[name] = value
    try:
        result = subprocess.run(
            [*git_args, "-c", "core.fsmonitor=false", *args],
            cwd=workdir,
            env=env,
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def shell_tokens_or_empty(command_text: str) -> list[str]:
    try:
        return shell_tokens.tokenize(command_text)
    except ValueError:
        return []


def expand_shell_payload(command_text: str, positional: list[str]) -> list[str]:
    nested = shell_tokens_or_empty(command_text)
    if not nested:
        return []
    expanded: list[str] = []
    positional_zero = positional[0] if positional else ""
    positional_args = positional[1:] if positional else []
    for token in nested:
        if token in {"$@", "${@}", "\\$@", "\\${@}"}:
            if positional_args:
                expanded.extend(positional_args)
            else:
                expanded.append(token)
        elif token in {"$*", "${*}", "\\$*", "\\${*}"}:
            expanded.append(" ".join(positional_args) if positional_args else token)
        else:
            replaced = token
            if positional_zero:
                replaced = replaced.replace("\\${0}", positional_zero).replace("${0}", positional_zero)
                replaced = replaced.replace("\\$0", positional_zero).replace("$0", positional_zero)
            for index, value in enumerate(positional_args, start=1):
                replaced = replaced.replace(f"\\${{{index}}}", value).replace(f"${{{index}}}", value)
                replaced = replaced.replace(f"\\${index}", value).replace(f"${index}", value)
            expanded.append(replaced)
    return expanded


def expand_positional_tokens(tokens: list[str], positional: list[str]) -> list[str]:
    expanded: list[str] = []
    for token in tokens:
        if token in {"$@", "${@}"}:
            expanded.extend(positional)
        elif token in {"$*", "${*}"}:
            expanded.append(" ".join(positional))
        else:
            expanded.append(token)
    return expanded


def shell_var_name(token: str) -> str | None:
    if token.startswith("${") and token.endswith("}"):
        return token[2:-1]
    if token.startswith("$") and len(token) > 1:
        return token[1:]
    return None


SUBSTITUTION_START = re.compile(r"`|\$\(|<\(")
GIT_WORD_START = re.compile(r"\bgit(?=[\s\-$])", re.I)
COMMIT_OR_PUSH = re.compile(r"(?:commit|push)\b")
VARIABLE_GIT_ASSIGNMENT = re.compile(r"=git", re.I)
VARIABLE_GIT_ARGUMENT = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*\s+(?:commit|push)\b")


def substitution_bodies(text: str) -> Iterator[str]:
    """Each `` `...` ``, `$(...)` and `<(...)` span, left to right and without overlap.

    The spans `` `[^`]*`|\\$\\([^)]*\\)|<\\([^)]*\\) `` would find, in linear time: an opener
    with no closer after it ends the search for that kind, where the pattern retries it
    from every later opener across the rest of the text.
    """
    position = 0
    closed = {"`": True, ")": True}
    while True:
        start = SUBSTITUTION_START.search(text, position)
        if start is None:
            return
        closer = "`" if start.group(0) == "`" else ")"
        end = text.find(closer, start.end()) if closed[closer] else -1
        if end < 0:
            closed[closer] = False
            position = start.end()
            continue
        yield text[start.start() : end + 1]
        position = end + 1


def positions_of(pattern: re.Pattern[str], text: str) -> list[int]:
    return [match.start() for match in pattern.finditer(text)]


def first_from(positions: list[int], at: int) -> int | None:
    """The first of the sorted `positions` that is `at` or later."""
    index = bisect.bisect_left(positions, at)
    return positions[index] if index < len(positions) else None


def variable_name_before(text: str, end: int) -> bool:
    """Whether `text` ends, before `end`, in an identifier: `[A-Za-z_][A-Za-z0-9_]*`."""
    index = end
    while index > 0 and text[index - 1].isascii() and (text[index - 1].isalnum() or text[index - 1] == "_"):
        index -= 1
        if text[index].isalpha() or text[index] == "_":
            return True
    return False


def body_runs_git_commit_or_push(body: str) -> bool:
    """`git commit`/`git push` (a dashed or `${...}` spelling too, or `NAME=git ... $VAR push`).

    Equivalent to the patterns `\\bgit(?:\\s+|-|\\$\\{[^}]+\\})[^)]*(commit|push)\\b` and
    `[A-Za-z_]\\w*=git[^)]*\\$[A-Za-z_]\\w*\\s+(commit|push)\\b`, in linear time: the word
    positions are listed once and each `git` start looks up the next one by bisection, where
    the patterns retry the tail from every `git` word across the whole body.
    """
    pushes = positions_of(COMMIT_OR_PUSH, body)
    arguments = positions_of(VARIABLE_GIT_ARGUMENT, body)
    if not pushes and not arguments:
        return False
    parentheses = positions_of(re.compile(r"\)"), body)
    braces = positions_of(re.compile(r"\}"), body)

    def reaches(after: int, targets: list[int]) -> bool:
        # a target at or after `after` with no `)` between
        target = first_from(targets, after)
        if target is None:
            return False
        closing = first_from(parentheses, after)
        return closing is None or closing >= target

    if pushes:
        for start in GIT_WORD_START.finditer(body):
            after = start.end()
            if body[after] == "$":
                if body[after + 1 : after + 2] != "{":
                    continue
                close = first_from(braces, after + 2)
                if close is None or close == after + 2:
                    continue  # `${...}` needs a name and a closing brace
                after = close
            if reaches(after + 1, pushes):
                return True
    if arguments:
        for assignment in VARIABLE_GIT_ASSIGNMENT.finditer(body):
            if variable_name_before(body, assignment.start()) and reaches(assignment.end(), arguments):
                return True
    return False


QUOTED_HEREDOC = re.compile(r"<<-?\s*(['\"])(\w+)\1[^\n]*\n(?:.*?\n)??\s*\2(?=\s|$)", re.S)
# A shell, `eval` or `source` at the start of a command, or behind a wrapper such as `nice` or
# `sudo`: it may run the text it is given.
WRAPPER = r"(?:sudo|doas|env|time|command(?![ \t]+-[vV])|timeout|nohup|nice|ionice|stdbuf|exec)[ \t]+"
PLAIN_WORD = r"[^\s=;&|'\"`]+"
RUNS_TEXT = re.compile(
    r"(?:^|[;&|(]|\bxargs\b[^\n]*|\bthen\b|\bdo\b)[ \t]*"
    # the wrapper's own words are options, their values, assignments and numbers: a sentence
    # that starts with "time" or "command" has others
    rf"(?:{WRAPPER}(?:{WRAPPER}|(?:{PLAIN_WORD}=\S*|\d\S*)[ \t]+|-\S*[ \t]+(?:(?!{WRAPPER}|\d|-){PLAIN_WORD}[ \t]+)?)*(?:\S*/)?)?"
    r"(?:(?:ba|z|da|fi)?sh|eval|source)\b",
    re.M,
)


def without_inert_text(text: str) -> str:
    """`text` without what the shell never expands: quoted here-documents, single-quoted
    strings and escaped characters. Text a shell may still run is left as it is."""
    if RUNS_TEXT.search(text):
        return text
    text = QUOTED_HEREDOC.sub("\n", text)
    if "$(" in text or "<(" in text or "<<" in text:
        return text  # inside these, quotes may delimit a command that another program runs
    kept, quote, at = [], "", 0
    while at < len(text):
        char = text[at]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif char == "\\":
            at += 1
        elif char == "'" and not quote:
            quote = "'"
        else:
            if char == '"':
                quote = "" if quote else '"'
            kept.append(char)
        at += 1
    return "".join(kept)


def has_unsafe_git_substitution(command_text: str) -> bool:
    bodies = substitution_bodies(without_inert_text(command_text))
    return any(body_runs_git_commit_or_push(body) for body in bodies)


def segment_end_index(tokens: list[str], start: int) -> int:
    end = start
    while end < len(tokens) and tokens[end] not in SEPARATORS:
        end += 1
    return end


def new_action(workdir: str, aliases: dict, env: dict) -> dict:
    action = {
        "subcommand": None,
        "index": None,
        "args": [],
        "workdir": workdir,
        "git_dir": None,
        "work_tree": None,
        "configs": [],
        "aliases": dict(aliases),
        "env": dict(env),
    }
    for raw_config in configs_from_env(env):
        register_config(action, raw_config)
    return action


def parse_git_actions(
    tokens: list[str],
    base_workdir: str,
    depth: int = 0,
    inherited_env: dict | None = None,
    inherited_vars: dict | None = None,
    inherited_functions: dict | None = None,
    inherited_aliases: dict | None = None,
) -> list[dict]:
    """Every git invocation in `tokens`, in order, with its effective context."""
    actions: list[dict] = []
    if depth > 8:
        return actions
    current_workdir = base_workdir
    exported_env = dict(inherited_env or {})
    env_assignments = dict(exported_env)
    shell_vars = dict(inherited_vars or {})
    shell_functions = dict(inherited_functions or {})
    inherited_alias_map = dict(inherited_aliases or {})
    command_start = True
    count = len(tokens)
    i = 0

    def recurse(sub_tokens: list[str], workdir: str, env: dict) -> list[dict]:
        return parse_git_actions(
            sub_tokens,
            workdir,
            depth + 1,
            env,
            dict(shell_vars),
            dict(shell_functions),
            dict(inherited_alias_map),
        )

    while i < count:
        token = tokens[i]
        if token in SEPARATORS:
            command_start = True
            env_assignments = dict(exported_env)
            i += 1
            continue
        if command_start and ASSIGNMENT.match(token):
            key, value = token.split("=", 1)
            shell_vars[key] = value
            env_assignments[key] = value
            i += 1
            continue
        if command_start and token == "export":
            segment_end = segment_end_index(tokens, i + 1)
            for export_token in tokens[i + 1 : segment_end]:
                if ASSIGNMENT.match(export_token):
                    key, value = export_token.split("=", 1)
                    shell_vars[key] = value
                    exported_env[key] = value
                elif export_token in shell_vars:
                    exported_env[export_token] = shell_vars[export_token]
            env_assignments = dict(exported_env)
            command_start = False
            i = segment_end
            continue
        if command_start and token in SHELL_KEYWORDS:
            i += 1
            continue
        if command_start and token in {"time", "noglob"}:
            i += 1
            continue
        if command_start and os.path.basename(token) in RUNNING_WRAPPERS:
            # `timeout 60 git ...`, `nohup git ...`, `xargs git ...`, `nice -n 5 git ...`:
            # skip the wrapper and its own options; the rest is the command.
            segment_end = segment_end_index(tokens, i + 1)
            rest = shell_tokens.skip_options(
                os.path.basename(token), tokens[i + 1 : segment_end], shell_tokens.Effects()
            )
            i = segment_end - len(rest)
            continue
        if command_start and token == "cd":
            segment_end = segment_end_index(tokens, i + 1)
            if i + 1 < segment_end:
                current_workdir = follow(current_workdir, tokens[i + 1])
            command_start = False
            i = segment_end
            continue
        if command_start and token == "function" and i + 2 < count:
            fn_name = tokens[i + 1]
            brace_index = i + 2
            if brace_index < count and tokens[brace_index] == "()":
                brace_index += 1
            if brace_index < count and tokens[brace_index] == "{":
                body_start = brace_index + 1
                body_end = body_start
                while body_end < count and tokens[body_end] != "}":
                    body_end += 1
                if body_end < count:
                    shell_functions[fn_name] = tokens[body_start:body_end]
                    i = body_end + 1
                    command_start = False
                    continue
        if command_start and i + 2 < count and tokens[i + 1] == "()" and tokens[i + 2] == "{":
            body_start = i + 3
            body_end = body_start
            while body_end < count and tokens[body_end] != "}":
                body_end += 1
            if body_end < count:
                shell_functions[token] = tokens[body_start:body_end]
                i = body_end + 1
                command_start = False
                continue
            i += 3
            continue
        if command_start and token in {"bash", "sh", "zsh"}:
            segment_end = segment_end_index(tokens, i + 1)
            j = i + 1
            while j < segment_end:
                shell_arg = tokens[j]
                if shell_arg == "-c" or (
                    shell_arg.startswith("-") and not shell_arg.startswith("--") and "c" in shell_arg[1:]
                ):
                    command_index = j + 1
                    while command_index < segment_end and tokens[command_index] == "--":
                        command_index += 1
                    if command_index < segment_end:
                        positional = tokens[command_index + 1 : segment_end]
                        actions.extend(
                            recurse(
                                expand_shell_payload(tokens[command_index], positional),
                                current_workdir,
                                dict(exported_env),
                            )
                        )
                    break
                j += 1
            command_start = False
            i = segment_end
            continue
        if command_start and token == "eval":
            segment_end = segment_end_index(tokens, i + 1)
            eval_parts = tokens[i + 1 : segment_end]
            payload = eval_parts[0] if len(eval_parts) == 1 else " ".join(shlex.quote(part) for part in eval_parts)
            actions.extend(recurse(shell_tokens_or_empty(payload), current_workdir, dict(exported_env)))
            command_start = False
            i = segment_end
            continue
        if command_start and token in {"sudo", "doas"}:
            i += 1
            while i < count and tokens[i] not in SEPARATORS:
                wrapper_token = tokens[i]
                if wrapper_token in {"-u", "-g", "-h", "-p", "-C"}:
                    i += 2
                    continue
                if wrapper_token.startswith(("-u=", "-g=", "-h=", "-p=", "-C=")):
                    i += 1
                    continue
                if wrapper_token.startswith("-"):
                    i += 1
                    continue
                break
            continue
        if command_start and token in {"command", "builtin"}:
            i += 1
            while i < count and tokens[i].startswith("-") and tokens[i] not in SEPARATORS:
                i += 1
            continue
        if command_start and token == "env":
            segment_end = segment_end_index(tokens, i + 1)
            env_workdir = current_workdir
            child_env = dict(env_assignments)
            j = i + 1
            while j < segment_end:
                env_token = tokens[j]
                if ASSIGNMENT.match(env_token):
                    key, value = env_token.split("=", 1)
                    shell_vars[key] = value
                    child_env[key] = value
                    j += 1
                    continue
                if env_token in {"-i", "-0", "--ignore-environment", "--null"}:
                    child_env = {}
                    j += 1
                    continue
                if env_token in {"-u", "--unset", "-C", "--chdir"}:
                    if env_token in {"-C", "--chdir"} and j + 1 < segment_end:
                        env_workdir = resolve_path(current_workdir, tokens[j + 1])
                    elif j + 1 < segment_end:
                        child_env.pop(tokens[j + 1], None)
                    j += 2
                    continue
                if env_token.startswith("--chdir="):
                    env_workdir = resolve_path(current_workdir, env_token.split("=", 1)[1])
                    j += 1
                    continue
                if env_token.startswith("--unset="):
                    child_env.pop(env_token.split("=", 1)[1], None)
                    j += 1
                    continue
                if env_token.startswith("-"):
                    j += 1
                    continue
                break
            if j < segment_end:
                actions.extend(recurse(tokens[j:segment_end], env_workdir, child_env))
            command_start = False
            i = segment_end
            continue
        word = token
        if command_start and shell_var_name(token) is not None:
            word = shell_vars.get(shell_var_name(token) or "", token)  # `G=git-push; $G -f origin main`
        dashed = shell_tokens.git_argv([word]) if command_start else None
        if dashed and len(dashed) == 2:
            # a dashed entry point (`git-push -f origin main`, a path ending in `/git-push`,
            # or a variable that holds one) is `git push -f origin main`; any other
            # `git-*` word is an ordinary executable. The action is built here, from its own
            # segment: splicing the tokens, or keeping the rest of the line per action, would
            # cost the whole remaining text every time.
            action = new_action(current_workdir, inherited_alias_map, env_assignments)
            action["subcommand"] = dashed[1]
            action["index"] = i
            action["args"] = tokens[i + 1 : segment_end_index(tokens, i + 1)]
            actions.append(action)
            command_start = False
            i += 1
            continue
        dynamic_git = None
        if command_start:
            dynamic_git = re.fullmatch(
                r"git(?:\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*)(?:(commit|push))?", token, re.I
            )

        if command_start and dynamic_git:
            subcommand = dynamic_git.group(1)
            args = tokens[i + 1 : segment_end_index(tokens, i + 1)]
            if subcommand is None and args:
                subcommand = args[0]
                args = args[1:]
            action = new_action(current_workdir, inherited_alias_map, env_assignments)
            action["subcommand"] = subcommand
            action["index"] = i
            action["args"] = args
            actions.append(action)
            command_start = False
            i += 1
            continue

        var_name = shell_var_name(token) if command_start else None
        variable_git = var_name and is_git_executable(shell_vars.get(var_name, ""))

        if command_start and token in shell_functions:
            segment_end = segment_end_index(tokens, i + 1)
            positional = tokens[i + 1 : segment_end]
            function_tokens = expand_positional_tokens(shell_functions[token], positional)
            actions.extend(recurse(function_tokens, current_workdir, dict(exported_env)))
            command_start = False
            i = segment_end
            continue

        if not (command_start and (is_git_executable(token) or variable_git)):
            command_start = False
            i += 1
            continue

        action = new_action(current_workdir, inherited_alias_map, env_assignments)
        j = i + 1
        while j < count:
            opt = tokens[j]
            if opt in SEPARATORS:
                break
            if opt == "-C":
                if j + 1 >= count:
                    break
                action["workdir"] = follow(action["workdir"], tokens[j + 1])
                j += 2
                continue
            if opt == "--git-dir":
                if j + 1 >= count:
                    break
                action["git_dir"] = resolve_path(action["workdir"], tokens[j + 1])
                j += 2
                continue
            if opt.startswith("--git-dir="):
                action["git_dir"] = resolve_path(action["workdir"], opt.split("=", 1)[1])
                j += 1
                continue
            if opt == "--work-tree":
                if j + 1 >= count:
                    break
                action["work_tree"] = resolve_path(action["workdir"], tokens[j + 1])
                action["workdir"] = action["work_tree"]
                j += 2
                continue
            if opt.startswith("--work-tree="):
                action["work_tree"] = resolve_path(action["workdir"], opt.split("=", 1)[1])
                action["workdir"] = action["work_tree"]
                j += 1
                continue
            if opt == "-c":
                if j + 1 >= count:
                    break
                register_config(action, tokens[j + 1])
                j += 2
                continue
            if opt == "--config-env":
                if j + 1 >= count:
                    break
                key, env_name = config_pair(tokens[j + 1])
                register_config(action, f"{key}={env_assignments.get(env_name, '<config-env>')}")
                j += 2
                continue
            if opt.startswith("--config-env="):
                key, env_name = config_pair(opt.split("=", 1)[1])
                register_config(action, f"{key}={env_assignments.get(env_name, '<config-env>')}")
                j += 1
                continue
            if opt in {"--namespace", "--super-prefix", "--attr-source"}:  # `--exec-path` alone takes no value
                j += 2
                continue
            if opt.startswith(("--namespace=", "--exec-path=", "--super-prefix=", "--attr-source=")):
                j += 1
                continue
            if opt.startswith("-"):
                j += 1
                continue
            if opt in action["aliases"]:
                alias_tokens = shell_tokens_or_empty(action["aliases"][opt])
                if alias_tokens:
                    shell_alias = False
                    if alias_tokens[0].startswith("!"):
                        alias_tokens[0] = alias_tokens[0][1:]
                        shell_alias = True
                    if alias_tokens and not shell_alias and not is_git_executable(alias_tokens[0]):
                        alias_tokens = ["git"] + alias_tokens
                    nested_actions = parse_git_actions(
                        alias_tokens + tokens[j + 1 : segment_end_index(tokens, j + 1)],
                        action["workdir"],
                        depth + 1,
                        dict(exported_env),
                        dict(shell_vars),
                        dict(shell_functions),
                        dict(action.get("aliases", {})),
                    )
                    for nested_action in nested_actions:
                        nested_action["configs"] = action["configs"] + nested_action.get("configs", [])
                        nested_action["env"] = dict(action.get("env", {}), **nested_action.get("env", {}))
                    actions.extend(nested_actions)
                break

            action["subcommand"] = opt
            action["index"] = j
            action["args"] = tokens[j + 1 : segment_end_index(tokens, j + 1)]
            actions.append(action)
            break

        command_start = False
        i += 1

    return actions


def expand_configured_alias(action: dict) -> list[dict]:
    subcommand = action.get("subcommand")
    if not subcommand:
        return []
    alias_value = action.get("aliases", {}).get(subcommand)
    if alias_value is None:
        alias_value = git_output(action, ["config", "--get", f"alias.{subcommand}"])
        if alias_value is not None:
            alias_value = alias_value.strip()
    if not alias_value:
        return []

    alias_tokens = shell_tokens_or_empty(alias_value)
    if not alias_tokens:
        return []
    shell_alias = False
    if alias_tokens[0].startswith("!"):
        alias_tokens[0] = alias_tokens[0][1:]
        shell_alias = True
    if alias_tokens and not shell_alias and not is_git_executable(alias_tokens[0]):
        alias_tokens = ["git"] + alias_tokens

    nested = parse_git_actions(
        alias_tokens + action.get("args", []),
        action.get("workdir"),
        1,
        action.get("env", {}),
        inherited_aliases=action.get("aliases", {}),
    )
    for nested_action in nested:
        nested_action["configs"] = action.get("configs", []) + nested_action.get("configs", [])
        nested_action["env"] = dict(action.get("env", {}), **nested_action.get("env", {}))
    return nested


def short_commit_option_has_no_verify(arg: str) -> bool:
    if not arg.startswith("-") or arg.startswith("--"):
        return False
    # For options whose argument may be attached (`-mmsg`, `-Ffile`,
    # `-Ccommit`, `-ccommit`), Git treats the rest of the token as data.
    # Only an `n` before such a consuming option is the no-verify flag.
    for char in arg[1:]:
        if char == "n":
            return True
        if char in {"m", "F", "C", "c"}:
            return False
    return False


def config_value_false(value: str) -> bool:
    return value.strip().lower() in {"false", "no", "off", "0"}


def long_option_prefix(arg: str, option: str, min_prefix: str) -> bool:
    name = arg.split("=", 1)[0]
    return name.startswith("--") and len(name) >= len(min_prefix) and option.startswith(name)


def is_protected_path(path: str) -> bool:
    """A local workflow state file, or anything under `.ai-toolkit/`."""
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    return bool(parts) and (parts[-1] in STATE_FILES or PROTECTED_DIRECTORY in parts)


def own_args(args: list[str]) -> list[str]:
    """A git command's own arguments, without its redirections."""
    stop = next((at for at, token in enumerate(args) if token in SEPARATORS), len(args))
    return shell_tokens.drop_redirections(args[:stop])


# A pathspec that leaves paths out: `:!docs/PLAN.md`, `:^x`, `:/!x`, `:(top,exclude)x`.
EXCLUDES = re.compile(r":(?:/?[!^]|\([^)]*\bexclude\b)")


def paths_added(action: dict) -> list[str]:
    """What `git add <args>` may stage: the paths it names, and those git lists for it."""
    args = own_args(action.get("args", []))
    named = [arg for arg in args if not arg.startswith("-")]
    letters = {letter for arg in args if re.fullmatch(r"-[A-Za-z]+", arg) for letter in arg[1:]}
    tracked_only = "u" in letters or "--update" in args
    if not (named or tracked_only or "A" in letters or "--all" in args):
        return []
    listing = ["ls-files", "-z", "--full-name", "--modified"]
    if not tracked_only:
        listing.append("--others")
    if "f" not in letters and "--force" not in args:
        listing.append("--exclude-standard")
    listed = git_output(action, [*listing, "--", *(named or [":/"])]) or ""
    return [path for path in listed.split("\0") if path] + [arg for arg in named if not EXCLUDES.match(arg)]


def check_hook_variables(action: dict) -> None:
    for name, value in action.get("env", {}).items():
        if (name in {"HUSKY", "LEFTHOOK"} and value in {"0", "false"}) or (name == "SKIP" and value):
            raise block(f"git {action['subcommand']} with {name}={value} skips the repository's hooks")


CONFIG_READS = {"get", "list", "--list", "-l"}


def may_hold_hooks(action: dict, path: str) -> bool:
    """Whether `core.hooksPath` set to `path` keeps hooks running: a directory that exists
    (git reads a relative one from the top level), git's own default, or a path the shell expands."""
    if path.startswith("~") or re.search(r"[$`]", path) or path.rstrip("/").endswith(".git/hooks"):
        return True
    top = (git_output(action, ["rev-parse", "--show-toplevel"]) or "").rstrip("\n")
    return bool(path) and any(os.path.isdir(os.path.join(base, path)) for base in (action["workdir"] or "", top))


def check_config_write(action: dict) -> None:
    """`git config` that turns the repository's hooks or signing off for later commands."""
    args = own_args(action.get("args", []))
    if CONFIG_READS & set(args[:1]) or any(arg.startswith("--get") for arg in args):
        return
    words = [arg for arg in args if not arg.startswith("-")]
    if {"--unset", "--unset-all"} & set(args) or words[:1] == ["unset"]:
        held = (git_output(action, ["config", "--get", "core.hooksPath"]) or "").rstrip("\n")
        if words and words[-1].lower() == "core.hookspath" and held and may_hold_hooks(action, held):
            raise block("git config --unset core.hooksPath turns the repository's hooks off")
        return
    if len(words) < 2:
        return
    key, value = words[-2].lower(), words[-1]
    if key == "commit.gpgsign" and config_value_false(value):
        raise block("git config commit.gpgsign false turns commit signing off")
    if key == "core.hookspath" and not may_hold_hooks(action, value):
        raise block("git config core.hooksPath with no such directory turns the repository's hooks off")


def check_replayed_commits(action: dict) -> None:
    check_hook_variables(action)
    skipped = {"--no-verify", "--no-gpg-sign"} & set(own_args(action.get("args", [])))
    if skipped:
        raise block(f"git {action['subcommand']} {min(skipped)} skips the repository's hooks or signing")


NEW_BRANCH_FLAGS = {"-b", "-B", "-c", "-C", "--create", "--force-create", "--orphan"}


def branch_switched_to(action: dict, place: dict) -> tuple[str, str] | None:
    """The branch a checkout, switch or rename leaves checked out, and the revision it then
    points at. None when the branch stays (a file checkout); an empty name when the guard
    can't tell which one it is (`git checkout "$B"`, a tag)."""
    args = own_args(action.get("args", []))
    words = [arg for arg in args if arg == "-" or not arg.startswith("-")]
    if action["subcommand"] == "branch":
        if not {"-m", "-M", "--move"} & set(args) or len(words) not in {1, 2}:
            return None
        current = (git_output(action, ["branch", "--show-current"]) or "").strip()
        return (words[-1], "HEAD") if len(words) == 1 or words[0] == current else None
    if "--" in args:
        return None
    if words == ["-"]:
        previous = place.get("previous")  # the reflog knows no switch this command made
        if previous is None:
            previous = (git_output(action, ["rev-parse", "--abbrev-ref", "@{-1}"]) or "").strip()
        return previous, previous
    if NEW_BRANCH_FLAGS & set(args):
        return words[0] if words else "", words[1] if len(words) > 1 else "HEAD"
    if {"-t", "--track"} & set(args) and len(words) == 1:
        return words[0].split("/", 1)[-1], words[0]
    if len(words) != 1:
        return None
    if git_output(action, ["rev-parse", "--verify", "--quiet", f"refs/heads/{words[0]}"]):
        return words[0], f"refs/heads/{words[0]}"
    remote = git_output(action, ["for-each-ref", "--count=1", "--format=%(refname)", f"refs/remotes/*/{words[0]}"])
    if remote:
        return words[0], remote.strip()  # git makes a local branch of that name
    at_top = os.path.lexists(os.path.join(action["workdir"] or "", words[0]))
    return None if at_top and not re.search(r"[$`]", words[0]) else ("", "")


def follow_switch(action: dict, place: dict) -> tuple[str, str] | None:
    """`branch_switched_to`, noted in `place`, where the command's next `git checkout -` looks."""
    landed = branch_switched_to(action, place)
    if landed:
        if action["subcommand"] != "branch":
            current = git_output(action, ["branch", "--show-current"]) or ""
            place["previous"] = place.get("branch", current.strip())
        place["branch"] = landed[0]
    return landed


def check_commit(action: dict, added_before: list[str]) -> None:
    args = own_args(action.get("args", []))
    check_hook_variables(action)
    for raw_config in action.get("configs", []):
        key, value = config_pair(raw_config)
        key = key.lower()
        if key == "core.hookspath":
            raise block("git commit with core.hooksPath override bypasses pre-commit hooks")
        if key == "commit.gpgsign" and (value == "<config-env>" or config_value_false(value)):
            raise block("git commit with commit.gpgsign=false violates signing rules")

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if long_option_prefix(arg, "--no-verify", "--no-veri"):
            raise block("git commit --no-verify violates global pre-commit rules")
        if long_option_prefix(arg, "--no-gpg-sign", "--no-g"):
            raise block("git commit --no-gpg-sign violates global signing rules")
        if short_commit_option_has_no_verify(arg):
            raise block("git commit -n bypasses pre-commit hooks")
        if arg in {"-m", "-F", "-C", "-c", "--message", "--file", "--reuse-message", "--reedit-message"}:
            i += 2
            continue
        i += 1

    staged = git_output(action, ["diff", "--cached", "--name-only"])
    candidates = (staged.splitlines() if staged is not None else []) + added_before
    protected = []
    for path in candidates:
        if is_protected_path(path) and path not in protected:
            protected.append(path)
    if protected:
        listing = "\n".join(f"  - {path}" for path in protected)
        raise Blocked(
            "BLOCKED: local workflow state is part of this commit. PROJECT.md and the other "
            "workflow state files, and everything under .ai-toolkit/ (org config, memory, "
            "metrics), stay out of commits.\n"
            f"{listing}\n"
            "Unstage with: git reset HEAD <file>, and do not add these files."
        )


PUSH_TO_MAIN_MESSAGE = (
    "this push puts new commits straight on {branch}. Push a feature branch and open a draft PR "
    "instead. Do not bypass this on your own: if the user asked for this push, stop and tell "
    "them, who alone can override it."
)
MAIN_BRANCH = re.compile(r"(?:refs/heads/)?(main|master)")


def makes_commit(action: dict) -> bool:
    """Whether a git command adds commits of its own to the branch it runs on."""
    subcommand, args = action["subcommand"], own_args(action.get("args", []))
    if {"--abort", "--quit", "--dry-run", "-h", "--help"} & set(args):
        return False
    if subcommand == "merge":  # catching up with a remote main adds nothing of its own
        return not all(re.fullmatch(r"[^/\s]+/(main|master)", arg) for arg in args if not arg.startswith("-"))
    return subcommand in {"commit", "cherry-pick", "revert", "am"}


def is_new_work(action: dict, source: str) -> bool:
    """Whether `source` holds commits no remote's main or master has."""
    known = ["for-each-ref", "--count=1", "--contains", source, "refs/remotes/*/main", "refs/remotes/*/master"]
    return not git_output(action, known)


def check_push_to_main(action: dict, refspecs: list[str], current: str) -> None:
    """New commits reach main or master through a pull request, not a push."""
    args = own_args(action.get("args", []))
    if {"-n", "--dry-run"} & set(args) or (not refspecs and "--tags" in args):
        return
    if not git_output(action, ["for-each-ref", "--count=1", "refs/remotes"]):
        return  # a new repository, or one never fetched: there is no main to protect yet
    head = action.get("head") or "HEAD"
    if not refspecs:
        if action.get("branch") == "":
            return  # a branch the guard cannot name
        target = (git_output(action, ["rev-parse", "--abbrev-ref", f"{current}@{{push}}"]) or "").strip()
        refspecs = [f"HEAD:{target.split('/', 1)[-1] or current}"]
    for refspec in refspecs:
        source, _, dest = refspec.lstrip("+").rpartition(":")
        main = MAIN_BRANCH.fullmatch(dest)
        if not main or (not source and ":" in refspec):
            continue
        source = source or dest
        on_head = source in {"HEAD", "@", current, f"refs/heads/{current}"}
        if (on_head and action.get("new_commits")) or is_new_work(action, head if on_head else source):
            raise block(PUSH_TO_MAIN_MESSAGE.format(branch=main.group(1)))


def check_push(action: dict, may_publish: bool) -> None:
    args = own_args(action.get("args", []))
    check_hook_variables(action)
    for raw_config in action.get("configs", []):
        key, _value = config_pair(raw_config)
        if key.lower() == "core.hookspath":
            raise block("git push with core.hooksPath override bypasses pre-push hooks")

    current_branch = action.get("branch") or (git_output(action, ["branch", "--show-current"]) or "").strip()
    push_force = False
    dest_main = False
    ref_wide = False
    has_explicit_ref = False
    operands: list[str] = []
    refspecs: list[str] = []
    delete_push = False

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            operands.extend(args[i + 1 :])
            break
        if long_option_prefix(arg, "--no-verify", "--no-veri"):
            raise block("git push --no-verify bypasses pre-push hooks")
        if "=" in arg and (
            long_option_prefix(arg, "--force-with-lease", "--force-w")
            or long_option_prefix(arg, "--force-with-includes", "--force-w")
        ):
            push_force = True
            lease_ref = arg.split("=", 1)[1].split(":", 1)[0]
            if re.fullmatch(r"(refs/heads/)?(main|master)", lease_ref):
                dest_main = True
                has_explicit_ref = True
        if (
            arg in {"--force", "--force-with-lease", "-f"}
            or long_option_prefix(arg, "--force", "--forc")
            or long_option_prefix(arg, "--force-with-lease", "--force-w")
            or long_option_prefix(arg, "--force-with-includes", "--force-w")
        ):
            push_force = True
        elif arg in {"--delete", "-d"} or long_option_prefix(arg, "--delete", "--del"):
            delete_push = True
        elif arg.startswith("--force="):
            push_force = True
            lease_ref = arg.split("=", 1)[1].split(":", 1)[0]
            if re.fullmatch(r"(refs/heads/)?(main|master)", lease_ref):
                dest_main = True
                has_explicit_ref = True
        elif arg in {"--all", "--mirror"}:
            ref_wide = True
            push_force = push_force or arg == "--mirror"  # a mirror push overwrites every ref
        elif arg.startswith("-") and not arg.startswith("--"):
            if "f" in arg[1:]:
                push_force = True
        elif arg.startswith("--"):
            pass
        else:
            operands.append(arg)
        i += 1

    for index, operand in enumerate(operands):
        force_refspec = operand.startswith("+")
        refspec = operand[1:] if force_refspec else operand
        if force_refspec:
            push_force = True
        if refspec == ":":
            ref_wide = True
        if len(operands) >= 2 and index == 0:
            continue
        if len(operands) == 1 and operand in {"origin", "upstream"}:
            continue

        has_explicit_ref = True
        deleting_ref = refspec.startswith(":")
        source, _, dest = refspec.rpartition(":")
        if dest == "HEAD" or dest in shell_tokens.BRANCH_SUBSTITUTIONS:
            dest = current_branch
        elif shell_var_name(dest) in action.get("main_names", ()):
            dest = "main"
        if re.fullmatch(r"(refs/heads/)?(main|master)", dest or ""):
            dest_main = True
            if deleting_ref:
                delete_push = True
        refspecs.append(f"{source}:{dest}" if ":" in refspec else dest)

    if push_force and not has_explicit_ref and not dest_main:
        push_target = (
            git_output(action, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{action.get('branch') or ''}@{{push}}"]) or ""
        ).strip()
        if re.fullmatch(r"([^/]+/)?(main|master)", push_target or ""):
            dest_main = True
    if push_force and (ref_wide or dest_main or (not has_explicit_ref and current_branch in {"main", "master"})):
        raise block("force-pushing main/master is not allowed")
    if delete_push and dest_main:
        raise block("deleting main/master is not allowed")
    if not delete_push and not may_publish:
        check_push_to_main(action, refspecs, current_branch)


PR_PUBLISH_MESSAGE = (
    "`gh pr {verb}` {effect}, and only the user's explicit request in words "
    "authorizes that (rules/universal.md). Do not bypass this on your own: stop "
    "and ask the user, who alone can override it."
)
PR_PUBLISH_UNREADABLE = (
    "this command could not be read in full (too much text to scan, or git is handed text "
    "that mentions `gh pr` or a push: an inline alias, `rebase -x`, `bisect run`, "
    "`submodule foreach`, `for-each-repo`), so the guard cannot tell whether it runs `gh pr ready` or "
    "`gh pr merge`, which need the user's explicit request in words (rules/universal.md). "
    "Split it into plain commands. Do not bypass this on your own: stop and ask the user, "
    "who alone can override it."
)
PR_PUBLISH_EFFECT = {
    "ready": "takes a draft pull request out of draft",
    "merge": "merges a pull request",
    "create": "without `--draft` opens a pull request ready for review (add `--draft`)",
    "new": "without `--draft` opens a pull request ready for review (add `--draft`)",
}
# `gh`, then `pr`, then the verb, each searched after the one before it: linear in the text
UNRESOLVED_PR_PUBLISH = (shell_tokens.WORD_GH, shell_tokens.WORD_PR, re.compile(r"\b(ready|merge|create|new)\b"))
# gh pr create flags that take a value, so the draft scan skips their values.
CREATE_VALUE_FLAGS = {
    "-a", "--assignee", "-B", "--base", "-b", "--body", "-F", "--body-file",
    "-H", "--head", "-l", "--label", "-m", "--milestone", "-p", "--project",
    "-r", "--reviewer", "-T", "--template", "-t", "--title", "-R", "--repo",
    "--hostname", "--attach", "--recover",
}
CREATE_SHORT_VALUE = {"a", "B", "b", "F", "H", "l", "m", "p", "r", "T", "t", "R"}
DRAFT_FLAG = re.compile(r"(?<![\w-])(?:--draft(?:=(?:true|1|t))?|-[A-Za-z]*d[A-Za-z]*)(?![\w=-])")


def create_flags(args: list[str]) -> tuple[bool, list[str]]:
    """Whether a `gh pr create` argument list asks for help, and the `--head` branches it
    names; `--dry-run`, which opens nothing, counts as help. A flag's value is no flag:
    `--title -h` asks for no help."""
    asks_help, heads, at = False, [], 0
    while at < len(args) and args[at] != "--":
        arg, at = args[at], at + 1
        name, equals, value = arg.partition("=")
        if arg.startswith("-") and not arg.startswith("--"):
            # a bundle such as `-dH other`: letters up to the first that takes a value
            letters = arg[1:]
            taker = next((i for i, letter in enumerate(letters) if letter in CREATE_SHORT_VALUE), None)
            asks_help = asks_help or letters == "h"
            if taker is None:
                continue
            name, value = f"-{letters[taker]}", letters[taker + 1 :].removeprefix("=")
            equals = value
        elif arg in {"--help", "--dry-run"}:
            asks_help = True
        if name in CREATE_VALUE_FLAGS and not equals and at < len(args):
            value, at = args[at], at + 1
        if name in {"-H", "--head"}:
            heads.append(value)
    return asks_help, heads


def is_draft(args: list[str]) -> bool:
    """Whether a `gh pr create` argument list asks for a draft PR."""
    draft = False
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg == "--":
            break
        if arg in CREATE_VALUE_FLAGS:
            skip = True
        elif arg == "--draft":
            draft = True
        elif arg.startswith("--draft="):
            draft = arg.split("=", 1)[1].strip().lower() in {"true", "1", "t"}
        elif arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            for char in arg[1:]:
                if char == "d":
                    draft = True
                if char in CREATE_SHORT_VALUE:
                    break
    return draft


OVERRIDE_VARIABLES = ("AITK_PR_READY", "SKIP_PRECHECK")
EXPORTING_BUILTINS = {"export", "declare", "typeset", "readonly", "local", "integer", "float"}
# The fallback for command text that did not tokenize or nested too deep: a
# literal assignment or append, or an export-family builtin (also behind
# `builtin` or `command`) that mentions an override before the next separator.
# The builtin and the mention are searched in order within each separated command
# (`unresolved_sets_override`), never as one `builtin.*name` pattern, which
# backtracks across the whole text from every builtin word.
OVERRIDE_ASSIGNMENT = re.compile(r"\b(?:AITK_PR_READY|SKIP_PRECHECK)\+?=")
EXPORTING_BUILTIN = re.compile(r"\b(?:export|declare|typeset|readonly|local|integer|float)\b")
OVERRIDE_MENTION = re.compile(r"\b(?:AITK_PR_READY|SKIP_PRECHECK)\b")
COMMAND_SEPARATOR = re.compile(r"[;&|\n]")
# The message names no variable: hook output never spells an override out.
OVERRIDE_MESSAGE = (
    "BLOCKED: this command sets a toolkit override variable in its own environment. "
    "Overrides count only from the environment the session started with; the user "
    "sets one before launching the session. Stop and ask the user; do not work "
    "around the hook."
)


def unresolved_sets_override(text: str) -> bool:
    """The text-only form of `sets_override`, for a command that did not parse."""
    if OVERRIDE_ASSIGNMENT.search(text):
        return True
    return any(
        shell_tokens.words_in_order(command, EXPORTING_BUILTIN, OVERRIDE_MENTION) is not None
        for command in COMMAND_SEPARATOR.split(text)
    )


def sets_override(found: shell_tokens.Command) -> bool:
    """Whether one parsed command assigns, appends to or exports an override."""
    for key, value in found.assignments.items():
        if key.endswith("+"):
            if key[:-1] in OVERRIDE_VARIABLES:
                return True  # an append: the resulting value is unknown
        elif key in OVERRIDE_VARIABLES and shell_tokens.truthy(value):
            return True
    if found.name in EXPORTING_BUILTINS:
        flags = "".join(arg[1:] for arg in found.argv[1:] if arg[:1] in "-+" and "=" not in arg)
        if (found.name in {"integer", "float"} or any(c.isalpha() and c not in "xgrp" for c in flags)) and (
            OVERRIDE_MENTION.search(" ".join(found.argv[1:]))
        ):
            return True  # value-changing attributes make the literal unreliable
        printing = found.name in {"declare", "typeset"} and "p" in flags
        for arg in found.argv[1:]:
            name, sep, value = arg.partition("=")
            if sep and name.endswith("+"):
                if name[:-1] in OVERRIDE_VARIABLES:
                    return True
            elif name in OVERRIDE_VARIABLES and ((not sep and not printing) or shell_tokens.truthy(value)):
                return True  # a bare name exports a value the hook cannot see
    return found.unresolved and unresolved_sets_override(found.text)


def check_override_assignment(command: str, cwd: str) -> None:
    """Overrides count only from the session environment, never from the command."""
    for found in shell_tokens.commands(command, cwd, include_assignments=True):
        if sets_override(found):
            raise Blocked(OVERRIDE_MESSAGE)


API_PUBLISH_MESSAGE = (
    "this `gh api` call opens, readies or merges a pull request, and only the user's explicit "
    "request in words authorizes that. Open a draft with `gh pr create --draft` and leave the "
    "rest to the user."
)
API_MUTATION = re.compile(
    r"\b(?:(createPullRequest)|markPullRequestReadyForReview|mergePullRequest|enablePullRequestAutoMerge)\b"
)
API_CREATE_PATH = re.compile(r"(?:^|/)pulls/?$")
# The `ccr` routes are how a Claude Code cloud session does what `gh pr` does elsewhere.
API_PUBLISH_PATH = re.compile(r"(?:^|/)pulls/[^/]+/(?:merge|ccr/(?:ready_for_review|auto_merge))/?$")
API_WRITE_FLAG = re.compile(r"-[fFX]|--(?:method|field|raw-field|input)\b")
API_HARMLESS_METHOD = re.compile(r"(?:-X|--method)[ =]?(?:GET|DELETE)\b", re.I)  # DELETE turns auto-merge off
API_DRAFT_FIELD = re.compile(r"(?:-[fF]|--(?:raw-)?field=)?draft=true")


def api_effect(args: list[str]) -> str | None:
    """What a `gh api` call does to a pull request: "create", "draft" (creates a draft),
    "publish" (readies or merges it) or None."""
    if "graphql" in args:
        mutation = API_MUTATION.search(" ".join(args))
        return mutation and ("create" if mutation.group(1) else "publish")
    if API_HARMLESS_METHOD.search(" ".join(args)) or not any(API_WRITE_FLAG.match(arg) for arg in args):
        return None
    if any(API_PUBLISH_PATH.search(arg) for arg in args):
        return "publish"
    if any(API_CREATE_PATH.search(arg) for arg in args):
        return "draft" if any(API_DRAFT_FIELD.fullmatch(arg) for arg in args) else "create"
    return None


def check_pr_publish(command: str, cwd: str, environ: dict[str, str]) -> None:
    """A non-draft `gh pr create`, `gh pr ready` and `gh pr merge` need the
    user's AITK_PR_READY=1, read only from the session environment."""
    if shell_tokens.truthy(environ.get("AITK_PR_READY")):
        return
    for found in shell_tokens.commands(command, cwd):
        if found.unreadable:
            # the work budget is spent, or git is handed text that mentions a gated
            # operation: the text cannot show what runs, so a contiguous `gh` in it
            # proves nothing either way
            raise block(PR_PUBLISH_UNREADABLE)
        if found.unresolved:
            match = shell_tokens.words_in_order(found.text, *UNRESOLVED_PR_PUBLISH)
            # Unparseable: trust `--draft` on a creation only when the raw text carries it.
            if match and not (match.group(1) in {"create", "new"} and DRAFT_FLAG.search(found.text)):
                raise block(PR_PUBLISH_MESSAGE.format(verb=match.group(1), effect=PR_PUBLISH_EFFECT[match.group(1)]))
            continue
        if not found.is_gh:
            continue
        args = found.argv[1:]
        if create_flags(args)[0]:
            continue
        words = shell_tokens.positional(args, GH_GLOBAL_VALUE_FLAGS)
        if words[:1] == ["api"] and api_effect(args) in {"create", "publish"}:
            raise block(API_PUBLISH_MESSAGE)
        if words[:2] == ["pr", "revert"] and not is_draft(args):
            raise block(PR_PUBLISH_MESSAGE.format(verb="revert", effect=PR_PUBLISH_EFFECT["create"]))
        if words[:2] not in (["pr", "ready"], ["pr", "merge"], ["pr", "create"], ["pr", "new"]):
            continue
        if words[1] in {"create", "new"} and is_draft(args):
            continue
        if words[1] == "ready" and "--undo" in args:
            continue  # converting back to a draft publishes nothing
        raise block(PR_PUBLISH_MESSAGE.format(verb=words[1], effect=PR_PUBLISH_EFFECT[words[1]]))


PR_VERIFY_BLOCK = "`gh pr create` opens a PR only for a tree a check passed on, and {reason}. {remedy}"
VERIFY_REMEDY_RUN = (
    "Run the change's own test or acceptance command through `python3 {script} -- <command>`; "
    "when only related checks can run here, add `--partial \"<what CI still runs>\"`. A command "
    "that checks nothing is working around the hook. For a change to docs alone, a link, spelling "
    "or format check or `git diff --check <base>...HEAD`, recorded with `--partial`, is enough. If "
    "nothing meaningful can run for this "
    "change, stop and ask the user; with their agreement, record the closest real check with `--partial`."
)
VERIFY_REMEDY_FAILED = (
    "Only a pass of that same command on this tree clears it; a different command does not. Fix "
    "what fails and run it again through `python3 {script} -- <command>`; if the command itself "
    "is wrong, stop and tell the user, who can open the PR from their own terminal, where this "
    "hook does not run."
)
VERIFY_REMEDY_SHARED = (
    " If the same tests fail without your change, record that: with nothing uncommitted, `git switch "
    "--detach {point}`, run the same command through the script, and go back with `git switch {back}`; "
    "then run it here with `--also-fails-on-main \"<those tests>\"` and name them in the PR. Compare "
    "the two outputs first: a test that fails only here is yours to fix."
)
VERIFY_REMEDY_UNSTABLE = (
    "Only a run of that same command that leaves the files as they were clears this tree; a "
    "different command does not. Run it again through `python3 {script} -- <command>`; if it "
    "rewrites files every time, commit what it writes or stop and tell the user."
)
VERIFY_REMEDY_UNCOMMITTED = (
    "This checkout also holds changes the commit doesn't ({paths}); every check run here includes "
    "them, so a new run cannot match the commit. Commit them if they belong to the change (a run "
    "made before the commit counts once the commit holds exactly what it tested); otherwise stop "
    "and tell the user. Deleting, reverting or ignoring work you didn't make to get past this is "
    "working around the hook."
)
VERIFY_REMEDY_OTHER_BRANCH = (
    "`verify.py` records the checkout it runs in, so run the check in a checkout of `{branch}` "
    "and open the PR from there."
)
VERIFY_REMEDY_NO_BRANCH = "Open the PR from a checkout of that branch, after its check passed there."
VERIFY_REMEDY_NO_CHECKOUT = "Run `gh pr create` from the repository, after its check passed there."
VERIFY_REMEDY_COMMIT_FIRST = (
    "Commit first, run the check if none has passed on that commit, then run `gh pr create` as "
    "a command of its own."
)
VERIFY_REMEDY_NO_COMMIT = "Commit the change first, then run its check through `python3 {script} -- <command>`."
PR_VERIFY_UNREADABLE = (
    "this command could not be read in full, so the guard cannot rule out a `gh pr create` in it, "
    "and the PR gate has no override. Run `gh pr create` as a plain command from the repository "
    "and the rest as plain commands; if this one cannot be split, stop and tell the user."
)
VERIFY_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts", "verify.py")
CREATE_WORD = re.compile(r"\b(create|new)\b")
API_HEAD_FIELD = re.compile(r"(?:-[fF]|--(?:raw-)?field=)?head=(.+)")


def refuse(reason: str, remedy: str, **values: str) -> Blocked:
    return block(PR_VERIFY_BLOCK.format(reason=reason, remedy=remedy.format(script=VERIFY_SCRIPT, **values)))


def require_verified(workdir: str, heads: list[str]) -> None:
    top = verify_record.toplevel(workdir)
    if top is None:
        raise refuse(f"`{workdir}` is not inside a git checkout", VERIFY_REMEDY_NO_CHECKOUT)
    if len(set(heads)) > 1:
        named = ", ".join(f"`{head}`" for head in heads)
        raise refuse(f"it names more than one `--head` branch ({named})", "Give `--head` once.")
    current = verify_record.commit(top)
    branch = heads[0].split(":", 1)[-1] if heads else ""
    if heads:
        target = verify_record.commit(top, branch)
        if target is None:
            raise refuse(f"its `--head` branch `{heads[0]}` is not a local branch the guard can read", VERIFY_REMEDY_NO_BRANCH)
    else:
        target = current
        if target is None:
            raise refuse("this checkout has no commit yet", VERIFY_REMEDY_NO_COMMIT)
    ok, reason, record = verify_record.verdict(top, target, is_protected_path)
    if ok:
        return
    # Name a remedy that can lift this block, or the model loops on one that cannot.
    if target != current:
        raise refuse(reason, VERIFY_REMEDY_OTHER_BRANCH, branch=branch)
    pending = uncommitted(top, target)
    if pending:
        raise refuse(reason, VERIFY_REMEDY_UNCOMMITTED, paths=verify_record.listing(pending))
    if record is not None and record["exit"] == 0:
        raise refuse(reason, VERIFY_REMEDY_UNSTABLE)
    if record is not None:
        point = verify_record.branch_point(top, target) if verify_record.is_test_result(record["exit"]) else None
        back = (verify_record.git(top, "symbolic-ref", "--quiet", "--short", "HEAD") or f"--detach {target[:12]}").strip()
        shared = VERIFY_REMEDY_SHARED if point else ""
        raise refuse(reason, VERIFY_REMEDY_FAILED + shared, point=(point or "")[:12], back=back)
    raise refuse(reason, VERIFY_REMEDY_RUN)


def uncommitted(top: str, target: str) -> list[str]:
    """What a check run in this checkout would see that its commit `target` lacks."""
    read = verify_record.worktree_paths(top, target, is_protected_path, verify_record.known_outputs(top))
    return read[0] if read else []


MOVES_HEAD = {"commit", "merge", "rebase", "cherry-pick", "revert", "am", "pull"}
RESET_MODES = {"--hard", "--soft", "--mixed", "--keep", "--merge"}


def moves_head(action: dict) -> bool:
    """Whether a git command makes, or moves to, a commit the guard cannot see yet."""
    subcommand, args = action.get("subcommand"), own_args(action.get("args", []))
    if args[:1] in (["-h"], ["--help"]) or (subcommand, args[:1]) in (("commit", ["--dry-run"]), ("merge", ["--abort"])):
        return False
    if subcommand != "reset":
        return subcommand in MOVES_HEAD
    split = args.index("--") if "--" in args else len(args)
    words = [arg for arg in args[:split] if not arg.startswith("-")]
    if not words or args[split + 1 :]:
        return False  # to HEAD, or of the named files alone
    if any(re.search(r"[$`]", word) for word in words) or RESET_MODES & set(args):
        return words[0] not in {"HEAD", "@"}
    if len(words) > 1 or words[0] in {"HEAD", "@"}:
        return False
    is_path = os.path.lexists(os.path.join(action["workdir"] or "", words[0]))
    return not is_path or git_output(action, ["rev-parse", "--verify", "--quiet", f"{words[0]}^{{commit}}"]) is not None


def git_place(action: dict, query: str) -> str | None:
    """The repository (`--git-common-dir`) or checkout (`--show-toplevel`) an action works in."""
    out = git_output(action, ["rev-parse", query])
    return os.path.realpath(os.path.join(action["workdir"] or "", out.rstrip("\n"))) if out else None


def head_after(earlier: list[shell_tokens.Command], cwd: str, workdir: str) -> tuple[str | None, str | None]:
    """What the git commands before a `gh pr create` in `workdir` do to the commit it opens: the
    subcommand that changes it to one the guard cannot see, and the branch they switch to."""
    here = new_action(workdir, {}, {})
    moved = switched = None
    place: dict = {}
    for command in earlier:
        actions = parse_git_actions(command.argv, command.workdir or cwd)
        for action in [*actions, *(nested for action in actions for nested in expand_configured_alias(action))]:
            if moves_head(action):
                # any checkout of this repository: `--head` may name the branch it has out
                if git_place(action, "--git-common-dir") in {None, git_place(here, "--git-common-dir")}:
                    moved = moved or action["subcommand"]
            elif action.get("subcommand") in {"checkout", "switch"}:
                if git_place(action, "--show-toplevel") == git_place(here, "--show-toplevel"):
                    back = "-" in own_args(action.get("args", []))
                    before = place.get("previous", "@{-1}")
                    name, revision = follow_switch(action, place) or ("", "")
                    if back or revision == f"refs/heads/{name}":  # one that exists already
                        switched = before if back else name
    return moved, switched


def check_pr_verified(command: str, cwd: str) -> None:
    """`gh pr create` needs a passing `scripts/verify.py` record on the tree it opens."""
    earlier: list[shell_tokens.Command] = []
    for found in shell_tokens.commands(command, cwd):
        if found.name == "git" and not found.unresolved:
            earlier.append(found)
            continue
        if found.unreadable:
            raise block(PR_VERIFY_UNREADABLE)
        if found.unresolved:
            if shell_tokens.words_in_order(found.text, shell_tokens.WORD_GH, shell_tokens.WORD_PR, CREATE_WORD):
                raise block(PR_VERIFY_UNREADABLE)
            continue
        if not found.is_gh:
            continue
        args = found.argv[1:]
        words = shell_tokens.positional(args, GH_GLOBAL_VALUE_FLAGS)
        if words[:2] in (["pr", "create"], ["pr", "new"]):
            asks_help, heads = create_flags(args)
            if asks_help:
                continue
            heads = [head for head in heads if head not in shell_tokens.BRANCH_SUBSTITUTIONS]
        elif words[:1] == ["api"] and api_effect(args) in {"create", "draft"}:
            heads = [match.group(1) for match in map(API_HEAD_FIELD.fullmatch, args) if match]
        else:
            continue
        if found.workdir is None:
            raise block(
                "the guard cannot follow the directory this `gh pr create` runs in, so it "
                "cannot check which commit it opens. Run it as a plain command from the repository."
            )
        moved, switched = head_after(earlier, cwd, found.workdir)
        if moved:
            # the hook runs before the command, so the commit this opens does not exist yet
            raise refuse(f"`git {moved}` in the same command changes that tree after the guard looked", VERIFY_REMEDY_COMMIT_FIRST)
        require_verified(found.workdir, heads or ([switched] if switched else []))


# A variable the command sets to main or master (`BRANCH=main; git push -f origin "$BRANCH"`).
MAIN_ASSIGNMENT = re.compile(r"\b(\w+)=[\"']?(?:main|master)[\"']?(?=[\s;&]|$)")


def evaluate(command: str, cwd: str, environ: dict[str, str]) -> None:
    """Raise Blocked when `command`, run in `cwd`, breaks a guarded rule."""
    if not command or not cwd:
        return
    check_override_assignment(command, cwd)
    try:
        tokens = shell_tokens.join_known(shell_tokens.tokenize(command))
    except ValueError as error:
        if MENTIONS_GIT.search(command):
            raise block(
                f"this command could not be parsed ({error}), so the git guard cannot "
                "check it. Rewrite it with balanced quotes."
            )
        return
    if not tokens:
        return

    if has_unsafe_git_substitution(command):
        raise block("git commit/push inside command substitution or process substitution bypasses safety checks")

    check_pr_publish(command, cwd, environ)
    check_pr_verified(command, cwd)

    actions: list[dict] = []
    places: dict[str, dict] = {}  # what the command has done so far in each checkout
    tops: dict[str, str] = {}  # the checkout each directory is in, asked once
    main_names = set(MAIN_ASSIGNMENT.findall(command))
    for action in parse_git_actions(tokens, cwd):
        subcommand = action.get("subcommand")
        repository = [(name, value) for name, value in action.get("env", {}).items() if name in REPOSITORY_VARIABLES]
        where = str((git_base(action), repository))
        if where not in tops:
            tops[where] = (git_output(action, ["rev-parse", "--show-toplevel"]) or "").strip() or action["workdir"]
        place = places.setdefault(tops[where], {})
        if subcommand in {"checkout", "switch", "branch"}:
            landed = follow_switch(action, place)
            if landed:
                kept = landed[1] == "HEAD"  # a new or renamed branch starts at the commit checked out
                place["head"] = place.get("head") if kept else landed[1]
                place["new_commits"] = kept and place.get("new_commits", False)
        elif subcommand == "config":
            check_config_write(action)
        elif subcommand in {"merge", "rebase", "cherry-pick", "am", "revert", "pull"}:
            check_replayed_commits(action)
        elif subcommand == "stage":
            subcommand = action["subcommand"] = "add"
        action.update(place)
        place["new_commits"] = place.get("new_commits", False) or makes_commit(action)
        action["main_names"] = main_names
        if subcommand in {"commit", "push", "add"}:
            actions.append(action)
        else:
            actions.extend(expand_configured_alias(action))

    added: list[str] = []
    for action in actions:
        subcommand = action.get("subcommand")
        if subcommand == "add":
            added.extend(paths_added(action))
        elif subcommand == "commit":
            check_commit(action, added)
        elif subcommand == "push":
            check_push(action, shell_tokens.truthy(environ.get("AITK_PR_READY")))


def main() -> int:
    raw = sys.stdin.read()
    command = ""
    try:
        payload = json.loads(raw or "{}")
        tool_input = payload.get("tool_input") or {}
        command = tool_input.get("command") or ""
        cwd = payload.get("cwd") or ""
        if not isinstance(command, str) or not isinstance(cwd, str):
            return 0
        with shell_tokens.deadline(DEADLINE_SECONDS):
            evaluate(command, cwd, dict(os.environ))
    except Blocked as blocked:
        print(str(blocked), file=sys.stderr)
        return 2
    except shell_tokens.DeadlineExceeded:
        # A hook past its timeout fails open, so a command the guard could not finish
        # reading blocks: its raw text can hide git behind quotes (`g'i't`) a mention
        # match cannot see, and no ordinary command takes this long to read.
        print(
            "BLOCKED: this command is too large or complex for the git guard to check in "
            "time. Run it as a simpler command; do not work around the hook.",
            file=sys.stderr,
        )
        return 2
    except Exception as error:  # noqa: BLE001 - an internal error blocks git, gh and overrides
        text = command if isinstance(command, str) else raw
        if MENTIONS_GIT.search(text) or OVERRIDE_MENTION.search(text):
            print(
                f"BLOCKED: the git guard hook failed ({type(error).__name__}: {error}). "
                "Stop and ask the user; do not work around the hook.",
                file=sys.stderr,
            )
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
