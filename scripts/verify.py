#!/usr/bin/env python3
"""Run a check and record the tree it ran on, for the git guard's PR gate.

Usage:
  python3 <toolkit-root>/scripts/verify.py [--partial "<what CI still runs>"]
                                      [--also-fails-on-main "<tests>"] -- COMMAND [ARG ...]
  python3 <toolkit-root>/scripts/verify.py --status

Runs COMMAND in the current directory, streams its output, and appends a record
to `.ai-toolkit/verify.json` at the repository's top level: the commit it
started from, the exact uncommitted content it saw, the command, its exit code
and its level. Exits with the command's exit code.

COMMAND is the check alone: one program, or one quoted argument that is a
simple command or several joined by `&&` (`"cd frontend && npm test"`). Those
exit 0 only when everything that ran did, in every shell, so the exit code is
the check's. Any other shell syntax in it is refused, since it can turn a
failure into 0 in more ways than can be listed. It goes outside, where the
result is already recorded: `verify.py -- pytest 2>&1 | tail -20`.

A program that could not start (exit 126 or 127, and a first word that is no
program on PATH, no builtin or keyword of bash, with no expansion in it and no
leading `PATH=`) records nothing, so a typo blocks nothing; a check that ran
and then exited 126 or 127 (`exit 127`, `exec ...`) is a failure. A shell
builtin (`cd`, `umask`, ...) checks nothing as the whole command, so it is
refused: pass a compound as one quoted argument. Below the top level the record
names the directory (`cd frontend && npm test`), so the same command run in
another one does not replace it.

Levels:
  strong   (default) the change's own failing or acceptance command passed here;
  partial  only related checks can run here; `--partial` names what CI still runs.

The git guard opens a PR (`gh pr create`) only when the newest record of every
command on that exact tree passed (rules/universal.md). Run before or after
committing: an uncommitted run counts once the commit holds exactly what was
tested. `--status` says whether HEAD has a passing record.

A failure the change did not cause stops blocking once the same command failed
with the same exit code on the clean commit where the branch left main, and it
was then run here with `--also-fails-on-main "<tests>"`, which names the tests
that fail in both. Another check still has to pass. The guard's message gives
the commit; an exit of 124 or more is no test result and never counts.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time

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
# `&&`, `2>&1` and `>&`, which leave the exit code alone. `&>` is not one: dash reads it as `&`.
JOINS = re.compile(r"(?<!\\)(?:&&|[<>]&)")
# With those gone, every other operator, group, loop, `if`, function and substitution needs one of
# these characters or words. Quotes are not read, so a quoted one is refused as well.
SYNTAX = re.compile(r"[|;&()`\n]|(?<!\S)(?:!(?![^\s<>])|coproc\b)")
SHELL = re.compile(r"(?:.*/)?(?:ba|da|a|k|z)?sh")
# A shell with no script named, so it reads one from stdin (`docker compose exec -T app bash <<EOF`).
SHELL_ON_STDIN = re.compile(r"(?:^|[\s/])(?:ba|da|a|k|z)?sh(?:\s+(?:-\S*|pipefail))*$")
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
    if exit_code not in COULD_NOT_START:
        return False
    word, path_set = leading_words(command)
    if word is None or word in SHELL_ONLY or shutil.which(word) is not None:
        return False
    if path_set:
        return False
    if len(command) > 1:
        return True
    if word.startswith("-") or UNRESOLVED.intersection(word):
        return False
    return "/" in word or not shell_resolves(word)


def shell_texts(command: list[str]) -> list[str]:
    """What a shell will parse: a single argument, or the script after a shell's `-c`."""
    if len(command) == 1:
        return [command[0].strip()]
    texts = []
    for at, word in enumerate(command):
        if SHELL.fullmatch(word):
            rest = iter(command[at + 1:])
            if any(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", flag) for flag in rest):
                texts.append(next((word for word in rest if not word.startswith("-")), ""))
    return texts


def not_only_a_check(command: list[str]) -> str | None:
    """Why the exit code of the command might not be the check's, or None when it is."""
    for text in shell_texts(command):
        found = SYNTAX.search(JOINS.sub("  ", text))
        if found:
            shown = "a line break" if found[0] == "\n" else f"`{found[0]}`"
            return f"with {shown} in a shell command, a failed check could exit 0"
    if SHELL_ON_STDIN.search(command[0].strip() if len(command) == 1 else shlex.join(command)):
        return (
            "a shell that reads its script from stdin exits with the last line's code (if the last word only "
            "looks like a shell, as in `pytest -k bash`, put another argument after it)"
        )
    return None


REFUSAL = """verify: not run: {reason}.
Give verify.py only the check: one program, or programs joined by `&&`. The rest goes outside it,
since the check's own exit code is recorded whatever comes after:
  verify.py -- pytest 2>&1 | tail -20
  verify.py -- npm test > /tmp/test.log 2>&1; tail /tmp/test.log
  npm run dev & verify.py -- npx playwright test; kill $!
Keep logs out of the repository, where they count as a change to it.
Only a `&&` list is quoted as a whole; an argument keeps its own quotes: verify.py -- pytest -k "not (slow or db)"
In a container, name the program, not a shell: verify.py -- docker compose exec -T app pytest"""


def run_check(run: list[str]) -> int:
    """Run the check and return its exit code. When stdout is a pipe, keep reading after its
    reader has gone (`| head`, `| grep -q`), which would otherwise fail a check that passes."""
    if not stat.S_ISFIFO(os.fstat(1).st_mode):
        return subprocess.run(run, check=False).returncode
    together = os.path.sameopenfile(1, 2)
    process = subprocess.Popen(run, stdout=subprocess.PIPE, stderr=subprocess.STDOUT if together else None)
    source = process.stdout.fileno()
    reader_gone = False
    ended = None
    try:
        while True:
            if ended is None and process.poll() is not None:
                ended = time.monotonic()
            # a server the check left running may hold the pipe open, or keep writing to it
            if ended is not None and time.monotonic() - ended > 2:
                break
            if not select.select([source], [], [], 0.1 if ended is None else 0)[0]:
                if ended is not None:
                    break
                continue
            data = os.read(source, 65536)
            if not data:
                break
            while data and not reader_gone:
                try:
                    data = data[os.write(1, data):]
                except BlockingIOError:  # a parent such as Node may hand over a non-blocking pipe
                    select.select([], [1], [])
                except BrokenPipeError:
                    reader_gone = True
        return process.wait()
    except KeyboardInterrupt:
        process.kill()
        process.wait()
        raise


def hold_interrupts() -> None:
    """Leave Ctrl-C pending, here and in the git processes that read the tree."""
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})


def interrupt_check(_signum: int, _frame: object) -> None:
    hold_interrupts()  # the next one must not stop the recording
    raise KeyboardInterrupt


def release_interrupts(drop: bool) -> None:
    """Take Ctrl-C again. One that came while recording ends verify now, unless it only
    repeats the one that ended the check (`drop`)."""
    if drop:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    elif signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})


def say(message: str) -> None:
    try:
        print(message, file=sys.stderr, flush=True)
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), 2)  # `2>&1 | head`: the record is already written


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
        for run in verify_record.shared_failures(top, head, is_protected_path):
            print(f"verify: `{run['command']}` fails here and at the branch point: {run['also_fails']}")
        return 0
    print(f"verify: HEAD has no passing record: {reason}", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="verify.py",
        description="Run a check and record the tree it ran on, for the git guard's PR gate.",
    )
    parser.add_argument("--partial", metavar="WHAT_CI_RUNS", help="only related checks run here; name what CI still runs")
    parser.add_argument(
        "--also-fails-on-main", metavar="TESTS", help="this fails without the change too; name the tests that fail in both"
    )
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
    if args.also_fails_on_main is not None and not args.also_fails_on_main.strip():
        parser.error("--also-fails-on-main needs the names of the tests that fail in both")
    lone = len(command) == 1 and not SEPARATORS & set(command[0])
    if (len(command) > 1 or lone) and first_word(command) in SHELL_ONLY:
        parser.error(
            f"`{first_word(command)}` checks nothing as a program of its own; pass a compound command as "
            'one quoted argument: verify.py -- "cd frontend && npm test"'
        )

    reason = not_only_a_check(command)
    if reason:
        print(REFUSAL.format(reason=reason), file=sys.stderr)
        return 2

    base = verify_record.commit(top) or verify_record.EMPTY_TREE
    known_outputs = verify_record.known_outputs(top)
    read = verify_record.worktree_changes(top, base, is_protected_path, known_outputs)
    if read is None:
        print("verify: git could not read the working tree", file=sys.stderr)
        return 2
    before, untracked = read

    shown = command[0].strip() if len(command) == 1 else shlex.join(command)
    if len(command) == 1:
        run = ["bash", "-c", command[0]]
    else:
        run = ["env", *command] if ASSIGNMENT.match(command[0]) else command
    prefix = (verify_record.git(os.getcwd(), "rev-parse", "--show-prefix") or "").rstrip("\n").rstrip("/")
    if prefix:
        shown = f"cd {shlex.quote(prefix)} && {shown}"
    missing = codes_of_a_missing_script(command)
    if signal.getsignal(signal.SIGINT) != signal.SIG_IGN:
        signal.signal(signal.SIGINT, interrupt_check)
    interrupted = False
    try:
        exit_code = run_check(run)
        hold_interrupts()
    except OSError as error:
        say(f"verify: could not run {shown}: {error}; nothing recorded")
        return 127
    except KeyboardInterrupt:
        exit_code, interrupted = 130, True
    if exit_code in missing or could_not_start(command, exit_code):
        release_interrupts(drop=interrupted)
        # a typo is no failed check: recording it would block the tree until that typo passes
        say(f"verify: {shown} could not start (exit {exit_code}); nothing recorded")
        return exit_code

    after = (verify_record.worktree_changes(top, base, is_protected_path, known_outputs) or ({}, set()))[0]
    # A file the run itself created and git does not track (a cache, a report) is output,
    # not a change to the tree under test, and later runs leave it out too; an edit to
    # anything that was there is a change.
    created = set(after) - set(before)
    created_tracked = verify_record.tracked(top, created)
    # a path gone from `after` matches its base again: the run restored or reverted it
    changed = [path for path, blob in before.items() if path not in after or after[path] != blob] + list(created_tracked)
    level = "partial" if args.partial else "strong"
    record = verify_record.new_record(
        base, before, shown, exit_code, level, (args.partial or "").strip(), not changed,
        untracked=untracked, created=created - created_tracked,
        branch=verify_record.git(top, "symbolic-ref", "--quiet", "--short", "HEAD"),
        also_fails=(args.also_fails_on_main or "").strip(),
    )
    path = verify_record.append(top, record)
    exclude_record_directory(top)
    release_interrupts(drop=interrupted)

    result = "PASS" if exit_code == 0 else f"FAIL (exit {exit_code})"
    where = base[:12] if base != verify_record.EMPTY_TREE else "an empty repository"
    pending = f" + {len(before)} uncommitted change(s)" if before else ""
    say(f"verify: {result}, {level}: `{shown}` on {where}{pending}; recorded in {path}")
    if untracked and not changed and exit_code == 0:
        say(
            f"verify: this run included untracked file(s): {verify_record.listing(sorted(untracked))}. They are part "
            "of what was checked: commit them with the change, or remove a scratch file of your own and run this again."
        )
    if changed:
        say(
            f"verify: the command changed files while it ran ({verify_record.listing(sorted(changed))}), so this record "
            "does not count; run it again. If one is a log, delete it and write it outside the repository"
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
