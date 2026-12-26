#!/usr/bin/env python3
"""Run a check and record the tree it ran on, for the git guard's PR gate.

Usage:
  python3 <toolkit-root>/scripts/verify.py [--partial "<what CI still runs>"] -- COMMAND [ARG ...]
  python3 <toolkit-root>/scripts/verify.py --status

Runs COMMAND in the current directory, streams its output, and appends a record
to `.ai-toolkit/verify.json` at the repository's top level: the commit it
started from, the exact uncommitted content it saw, the command, its exit code
and its level. Exits with the command's exit code.

A single argument runs through `bash -eo pipefail -c`, as GitHub Actions runs a
`shell: bash` step, so a check that fails before a `|` or `;` fails the run. It
stops there too: clean up (a server it started) with `trap ... EXIT`. What those
options do not cover (`check || true`, `check & wait`, `sh -c "check | grep x"`)
is refused, and a run killed because `head` or `grep -q` closed its pipe records
nothing.

A program that could not start (exit 126 or 127, and a first word that is no
program on PATH, no builtin or keyword of bash, with no expansion in it and no
leading `PATH=`) records nothing, so a typo blocks nothing; a check that ran
and then exited 126 or 127 (`exit 127`, `exec ...`) is a failure. A shell
builtin (`cd`, `umask`, ...) checks nothing as the whole command, so it is
refused: pass a compound as one quoted argument.

Levels:
  strong   (default) the change's own failing or acceptance command passed here;
  partial  only related checks can run here; `--partial` names what CI still runs.

The git guard opens a PR (`gh pr create`) only when the newest record of every
command on that exact tree passed (rules/universal.md). Run before or after
committing: an uncommitted run counts once the commit holds exactly what was
tested. `--status` says whether HEAD has a passing record.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks" / "lib"))
import verify_record  # noqa: E402
from git_guard import is_protected_path  # noqa: E402

sys.path.pop(0)

# Words a shell runs itself. As the program to run they change nothing and exit 0 (macOS
# ships /usr/bin/cd, umask, ulimit and others), which is what an unquoted
# `verify.py -- cd frontend && npm test` does.
SHELL_ONLY = {
    "cd", "pushd", "popd", "source", ".", "export", "set", "unset", "alias",
    "ulimit", "umask", "type", "hash", "read", "wait",
}
# A shell's exit codes for a command it found but could not run, or did not find.
COULD_NOT_START = {126, 127}
# What ends one shell command and starts another in a single quoted argument.
SEPARATORS = set(";&|\n")
# A first word with one of these is expanded by the shell, so verify cannot say what it ran.
UNRESOLVED = set("$`~*?[{")
# How a single quoted argument runs: a failure before a `|` or `;` is the command's failure.
SHELL = ["bash", "-e", "-o", "pipefail", "-c"]
# Readers that stop early, which kills the check with SIGPIPE: under pipefail a passing check fails.
EARLY_READERS = {"head", "less", "more"}
SHELLS = {"sh", "bash", "dash", "zsh"}
# Commands that set a check up, test a condition or print. Only their failure may be dropped by
# `||`, or by `&&` with more to run; any other program might be the check.
MAY_FAIL = SHELL_ONLY | {
    "[", "[[", "test", "!", "command", "if", "elif", "while", "until",
    "rm", "mkdir", "kill", "pkill", "echo", "printf", "date", "sleep", "true", ":",
}
# What a check killed for writing to a closed pipe exits with (128 + SIGPIPE).
PIPE_CLOSED = 141
HEREDOC = re.compile(r"((?<!<)<<-?[ \t]*(['\"]?)(\w+)\2[^\n]*\n)(?:.*?\n)??[ \t]*\3[ \t]*(?=\n|$)", re.DOTALL)
# One comment, word (quoted parts included), redirection, operator or bracket of a shell command.
TOKEN = re.compile(
    r"""[ \t\r]*(
        \#[^\n]* | &>>? | \d*[<>]+[&|]? | \|\| | && | \|& | [;&|\n()]
      | (?: \\. | '[^']*' | "(?:\\.|[^"\\])*" | [^\s;&|()<>'"\\] )+
    )""",
    re.VERBOSE | re.DOTALL,
)
INTERPRETER = re.compile(r"python[\d.]*|node|ruby|perl|bash|sh|zsh")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def leading_words(command: list[str]) -> tuple[str | None, bool]:
    """The program a command starts with, past any leading `NAME=value`, with `;`, `&&` and
    `(` split off (`"pytest;exit 127"`), and whether a skipped assignment was `PATH=`. The
    program is None when a single argument does not split as shell words (a heredoc with an
    apostrophe), or starts with an operator."""
    operators = ""
    words = command
    if len(command) == 1:
        lexer = shlex.shlex(command[0], posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        operators = lexer.punctuation_chars
        try:
            words = list(lexer)
        except ValueError:
            return None, False
    path_set = False
    for word in words:
        if not ASSIGNMENT.match(word):
            return (None if not word or word[0] in operators else word), path_set
        path_set = path_set or word.startswith("PATH=")
    return None, path_set


def first_word(command: list[str]) -> str | None:
    """The program a command starts with; see `leading_words`."""
    return leading_words(command)[0]


def shell_resolves(word: str) -> bool:
    """Whether bash resolves the word (a program, builtin, keyword, function or alias).
    Only a clean `missing` answer is False."""
    script = 'if command -v "$1" >/dev/null 2>&1; then echo found; else echo missing; fi'
    try:
        done = subprocess.run(
            ["bash", "-c", script, "bash", word],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return not (done.returncode == 0 and done.stdout == b"missing\n")


def could_not_start(command: list[str], exit_code: int) -> bool:
    """Whether a 126/127 exit means the program was never there, rather than a check that
    ran and failed (`"echo r > report.txt; exit 127"`). Unknown counts as ran: a first word
    with an expansion or a leading `PATH=` is one verify cannot look up, and bash resolves
    a keyword or builtin (`exit 127`, `exec ...`) itself. A word with `/` is looked up
    with `which` alone, since `command -v` can find a file that is not executable."""
    if exit_code not in COULD_NOT_START and not (exit_code == 1 and len(command) == 1):
        return False
    word, path_set = leading_words(command)
    if word is None or word in SHELL_ONLY or shutil.which(word) is not None:
        return False
    if len(command) > 1:
        return True
    if path_set or word.startswith("-") or UNRESOLVED.intersection(word):
        return False
    # bash 3.2 (macOS) with `-e` exits 1, not 126 or 127, for a path it cannot run
    return "/" in word or (exit_code != 1 and not shell_resolves(word))


def tokens(text: str) -> list[str] | None:
    """The words, operators and brackets of a shell command, without comments, heredoc bodies
    and `$(...)`; None when a quote does not close. Quoted operators stay inside their word."""
    found: list[str] = []
    text = HEREDOC.sub(r"\1", text.strip())
    at = depth = 0  # depth: brackets open inside a `$(...)`
    while at < len(text):
        match = TOKEN.match(text, at)
        if match is None:
            return None
        at, token = match.end(), match[1]
        if depth or (token == "(" and found and found[-1].endswith("$")):
            depth += (token == "(") - (token == ")")
        elif not token.startswith("#"):
            found.append(token)
    return found


def split(words: list[str], separators: set[str]) -> list[list[str]]:
    parts: list[list[str]] = [[]]
    for word in words:
        if word in separators:
            parts.append([])
        else:
            parts[-1].append(word)
    return parts


def always_fails(words: list[str]) -> bool:
    return words[:1] == ["false"] or (words[:1] == ["exit"] and words[1:2] != ["0"])


def without_failing_groups(words: list[str]) -> list[str]:
    """`words` with `|| { cat log; exit 1; }` read as `|| false`, and no brackets."""
    result: list[str] = []
    at = 0
    while at < len(words):
        if words[at] in {"(", "{"} and result[-1:] == ["||"]:
            end, depth = at, 0
            while end < len(words):
                depth += (words[end] in {"(", "{"}) - (words[end] in {")", "}"})
                if depth == 0:
                    break
                end += 1
            inner = [part for part in split(words[at + 1:end], {";", "\n"}) if part]
            if inner and always_fails(inner[-1]):
                result.append("false")
                at = end + 1
                continue
        if words[at] not in {"(", ")", "{", "}"}:
            result.append(words[at])
        at += 1
    return result


def program_of(words: list[str]) -> str | None:
    """The program a simple command starts, past `then`, `do`, `else` and `NAME=value`."""
    return next((w for w in words if w not in {"then", "do", "else"} and not ASSIGNMENT.match(w)), None)


def unquoted(word: str) -> str:
    try:
        return "".join(shlex.split(word)) if word[:1] in {"'", '"'} else word
    except ValueError:
        return word


def hides_failure(command: list[str]) -> str | None:
    """Why the command could exit 0 after its check failed, or fail after it passed, in a way
    `bash -eo pipefail` does not prevent; None when nothing of the kind is seen."""
    words = tokens(command[0]) if len(command) == 1 else command
    if words is None:
        return None
    for at, program in enumerate(words):
        if os.path.basename(program) not in SHELLS:
            continue
        flags = []
        for flag in words[at + 1:]:
            if not flag.startswith("-") or (flags and re.fullmatch(r"-[a-z]*c", flags[-1])):
                break
            flags.append(flag)
        if not flags or not re.fullmatch(r"-[a-z]*c", flags[-1]) or at + 1 + len(flags) >= len(words):
            continue  # no `-c`, or options with a value such as `-eo pipefail`
        inner = words[at + 1 + len(flags)]
        inner = unquoted(inner) if len(command) == 1 else inner
        strict = re.match(r"\s*set\s+-\w*e", inner)
        if {"|", "|&", "||", ";", "&", "\n"} & set(tokens(inner) or []) and not strict:
            return f"`{program} {flags[-1]}` drops the exit code of a step that fails; use `bash -eo pipefail -c`"
    if len(command) > 1:
        return None

    words = without_failing_groups(words)
    # `a ||` and a newline is one statement
    words = [word for i, word in enumerate(words) if word != "\n" or i == 0 or words[i - 1] not in {"|", "|&", "||", "&&"}]
    while words and words[-1] in {";", "\n"}:
        words.pop()
    if words and words[-1] == "&":
        return "a check in the background has no exit code here"
    statements = split(words, {";", "&", "\n"})
    last = statements[-1]
    if last[:1] == ["wait"] and all(word.startswith("-") for word in last[1:]):
        return "`wait` without a process id says nothing about each check; `wait` for each id"
    for statement in statements:
        parts = split(statement, {"&&", "||"})
        operators = [word for word in statement if word in {"&&", "||"}]
        for i, operator in enumerate(operators):
            if operator == "||" and always_fails(parts[i + 1]):
                continue
            if operator == "&&" and statement is last:
                continue  # its failure is the command's
            # what `||` catches is any failure to its left; `&&` with more to run drops its own
            for part in parts[:i + 1] if operator == "||" else [parts[i]]:
                program = program_of(part)
                if program is not None and program not in MAY_FAIL:
                    return f"a failure of `{program}` is dropped by the `{operator}` after it"
        if statement is not last and statement[:1] == ["[["] and not operators:
            return "bash 3.2 (macOS) goes on after a `[[ ]]` that fails; use `[ ]`"
        for pipe, reader in zip(statement, statement[1:]):
            if pipe in {"|", "|&"} and reader in EARLY_READERS:
                return f"`{reader}` stops reading early, which can fail a check that passes"
    return None


def codes_of_a_missing_script(command: list[str]) -> frozenset[int]:
    """The exit codes that mean nothing was checked, because the command names a script that
    is not there (`python3 test_ap.py`): a typo, not a failed check. Asked before the run, which
    may remove files. Only a plain command is read, and only a name with a suffix, since `node
    build` finds `build.js`. pytest exits 4 for a missing file, and for a broken conftest too."""
    words = command
    if len(command) == 1:
        try:
            words = [] if SEPARATORS & set(command[0]) else shlex.split(command[0])
        except ValueError:
            return frozenset()
    while words and ASSIGNMENT.match(words[0]):
        words = words[1:]
    if len(words) < 2 or any(UNRESOLVED & set(word) for word in words[:2]):
        return frozenset()
    program, rest = os.path.basename(words[0]), words[1:]
    if INTERPRETER.fullmatch(program) and rest[:2] == ["-m", "pytest"]:
        program, rest = "pytest", rest[2:]
    if program == "pytest":
        for before, word in zip(["", *rest], rest):
            name = word.split("::")[0]
            if name.endswith(".py") and not name.startswith("-") and not before.startswith("--") and not os.path.exists(name):
                return frozenset({4})
    elif INTERPRETER.fullmatch(program) and not rest[0].startswith("-") and os.path.splitext(rest[0])[1]:
        if not os.path.exists(rest[0]) and shutil.which(rest[0]) is None:
            return frozenset({1, 2, 127})
    return frozenset()


def exclude_record_directory(top: str) -> None:
    """Keep `.ai-toolkit/` out of `git status`; best effort (`.git` may be read-only)."""
    out = verify_record.git(top, "rev-parse", "--git-path", "info/exclude")
    if not out:
        return
    exclude = Path(top, out.strip())
    try:
        text = exclude.read_text() if exclude.exists() else ""
        if ".ai-toolkit/" not in text.split():
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a") as handle:
                handle.write(("" if not text or text.endswith("\n") else "\n") + ".ai-toolkit/\n")
    except OSError:
        pass


def status(top: str) -> int:
    head = verify_record.commit(top)
    if head is None:
        print("verify: no commit yet", file=sys.stderr)
        return 1
    ok, reason, record = verify_record.verdict(top, head, is_protected_path)
    if ok:
        level = record.get("level", "strong")
        extra = f"; CI still runs: {record['left_to_ci']}" if record.get("left_to_ci") else ""
        print(f"verify: HEAD has a passing record ({level}): `{record['command']}`{extra}")
        return 0
    print(f"verify: HEAD has no passing record: {reason}", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="verify.py",
        description="Run a check and record the tree it ran on, for the git guard's PR gate.",
    )
    parser.add_argument("--partial", metavar="WHAT_CI_RUNS", help="only related checks run here; name what CI still runs")
    parser.add_argument("--status", action="store_true", help="say whether HEAD has a passing record")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARG ...]")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command

    top = verify_record.toplevel(os.getcwd())
    if top is None:
        print("verify: not inside a git repository", file=sys.stderr)
        return 2
    if args.status:
        return status(top)
    if not command:
        parser.error("give the command to run after --")
    if args.partial is not None and not args.partial.strip():
        parser.error("--partial needs the checks CI still runs")
    lone = len(command) == 1 and not SEPARATORS & set(command[0])
    if (len(command) > 1 or lone) and first_word(command) in SHELL_ONLY:
        parser.error(
            f"`{first_word(command)}` checks nothing as a program of its own; pass a compound command as "
            'one quoted argument: verify.py -- "cd frontend && npm test"'
        )

    hidden = hides_failure(command)
    if hidden:
        parser.error(
            f"the exit code would not be the check's: {hidden}. Run the check alone; to shorten its "
            "output, pipe this script's: verify.py -- pytest 2>&1 | tail -20"
        )

    base = verify_record.commit(top) or verify_record.EMPTY_TREE
    known_outputs = verify_record.known_outputs(top)
    read = verify_record.worktree_changes(top, base, is_protected_path, known_outputs)
    if read is None:
        print("verify: git could not read the working tree", file=sys.stderr)
        return 2
    before, untracked = read

    shown = command[0] if len(command) == 1 else shlex.join(command)
    run = [*SHELL, command[0]] if len(command) == 1 else command
    missing = codes_of_a_missing_script(command)
    try:
        exit_code = subprocess.run(run, check=False).returncode
    except OSError as error:
        print(f"verify: could not run {shown}: {error}; nothing recorded", file=sys.stderr)
        return 127
    except KeyboardInterrupt:
        exit_code = 130
    if exit_code in missing or could_not_start(command, exit_code):
        # a typo is no failed check: recording it would block the tree until that typo passes
        print(f"verify: {shown} could not start (exit {exit_code}); nothing recorded", file=sys.stderr)
        return exit_code

    if exit_code == PIPE_CLOSED and len(command) == 1 and "|" in command[0]:
        print(
            f"verify: a reader in {shown} (`head`, `grep -q`) closed its pipe early (exit {exit_code}), which "
            "is neither a pass nor a failure; nothing recorded. Use one that reads it all: `grep ... >/dev/null`",
            file=sys.stderr,
        )
        return exit_code

    after = (verify_record.worktree_changes(top, base, is_protected_path, known_outputs) or ({}, set()))[0]
    # A file the run itself created and git does not track (a cache, a report) is output,
    # not a change to the tree under test, and later runs leave it out too; an edit to
    # anything that was there is a change.
    created = set(after) - set(before)
    created_tracked = verify_record.tracked(top, created)
    # a path gone from `after` matches its base again: the run restored or reverted it
    stable = all(path in after and after[path] == blob for path, blob in before.items()) and not created_tracked
    level = "partial" if args.partial else "strong"
    record = verify_record.new_record(
        base, before, shown, exit_code, level, (args.partial or "").strip(), stable,
        untracked=untracked, created=created - created_tracked,
        branch=verify_record.git(top, "symbolic-ref", "--quiet", "--short", "HEAD"),
    )
    path = verify_record.append(top, record)
    exclude_record_directory(top)

    result = "PASS" if exit_code == 0 else f"FAIL (exit {exit_code})"
    where = base[:12] if base != verify_record.EMPTY_TREE else "an empty repository"
    pending = f" + {len(before)} uncommitted change(s)" if before else ""
    print(f"verify: {result}, {level}: `{shown}` on {where}{pending}; recorded in {path}", file=sys.stderr)
    if untracked and stable and exit_code == 0:
        print(
            f"verify: this run included untracked file(s): {verify_record.listing(sorted(untracked))}. They are part "
            "of what was checked: commit them with the change, or remove a scratch file of your own and run this again.",
            file=sys.stderr,
        )
    if not stable:
        print("verify: the command changed files while it ran, so this record does not count; run it again", file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
