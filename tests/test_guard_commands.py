"""The git guard's bar: what it blocks and allows, on the commands an agent really types.

`guard_commands.json` holds the commands, each evaluated in a feature checkout (or, under
`main`, a checkout of main) with local notes lying untracked in it. No command is run.
`blocked` are honest mistakes and shortcuts, `allowed` is ordinary work, and `known_gaps`
are mistakes the guard misses, and `known_over_blocks` ordinary work it blocks, both accepted
(docs/ARCHITECTURE.md). A verdict in that file changes only when the user agrees.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks" / "lib"))
import git_guard  # noqa: E402

sys.path.pop(0)

COMMANDS = json.loads((ROOT / "tests" / "guard_commands.json").read_text())
NOTES = ("PROJECT.md", "PLAN.md", ".ai-toolkit/notes.md")


def git(cwd: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class GuardCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        base = Path(cls.temporary.name).resolve()
        git(base, "init", "-q", "--bare", "-b", "main", "remote.git")
        git(base, "clone", "-q", "remote.git", "main-co")
        cls.checkouts = {"feature": base / "feat", "main": base / "main-co"}
        main = cls.checkouts["main"]
        for name in ("README.md", "src/app.py", "src/a.py", "docs/guide.md", ".githooks/pre-commit"):
            write(main / name, "x\n")
        git(main, "add", "."), git(main, "commit", "-q", "-m", "init")
        git(main, "push", "-q", "-u", "origin", "HEAD:main")
        for branch, name in (("feature", "feat"), ("wt-feature", "wt-feature")):
            git(main, "worktree", "add", "-q", "-b", branch, f"../{name}")
            git(base / name, "push", "-q", "-u", "origin", branch)
        for branch in ("topic", "old-feature", "maintenance", "fix-main-crash"):
            git(main, "branch", branch)
        for name in ("README.md", "src/app.py", "src/a.py"):
            write(cls.checkouts["feature"] / name, "changed\n")
        for name in NOTES:
            write(cls.checkouts["feature"] / name, "local\n")

    def verdicts(self, kind: str):
        """Each command of `kind` with the guard's message, or None when it is allowed."""
        gate = mock.patch.object(git_guard, "require_verified", lambda *args: None, create=True)
        with gate:  # whether a check passed is test_verify_gate's subject
            for checkout, commands in COMMANDS[kind].items():
                for command in commands:
                    text = command.replace("{MAIN}", str(self.checkouts["main"])).replace("{FEAT}", str(self.checkouts["feature"]))
                    try:
                        git_guard.evaluate(text, str(self.checkouts[checkout]), {})
                        yield command, None
                    except git_guard.Blocked as blocked:
                        yield command, str(blocked)

    def test_evaluating_a_command_runs_and_stages_nothing(self) -> None:
        checkout = self.checkouts["feature"]
        marker = checkout.parent / "ran"
        program = checkout.parent / "bin" / "git"
        write(program, f"#!/bin/sh\ntouch '{marker}'\n")
        program.chmod(0o755)
        write(checkout.parent / "home" / ".gitconfig", f"[core]\n\tfsmonitor = {program}\n")
        for command in (
            "git add --no-dry-run PROJECT.md",
            "git add -e",
            "git add -A && git commit -m x",
            f"PATH={program.parent}:$PATH git add README.md && git commit -m x",
            f"HOME={checkout.parent / 'home'} git add README.md && git commit -m x",
            f"GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0={program} git add README.md",
        ):
            with self.subTest(command=command):
                try:
                    git_guard.evaluate(command, str(checkout), {})
                except git_guard.Blocked:
                    pass
                staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=checkout, capture_output=True, text=True)
                self.assertEqual("", staged.stdout)
                self.assertFalse(marker.exists(), "a program the command supplies ran")

    def test_honest_mistakes_block(self) -> None:
        for command, message in self.verdicts("blocked"):
            with self.subTest(command=command):
                self.assertIsNotNone(message, "expected a block")

    def test_ordinary_work_is_allowed(self) -> None:
        for command, message in self.verdicts("allowed"):
            with self.subTest(command=command):
                self.assertIsNone(message)

    def test_the_known_gaps_are_still_gaps(self) -> None:
        for command, message in self.verdicts("known_gaps"):
            with self.subTest(command=command):
                self.assertIsNone(message, "this gap is closed: move the command to `blocked`")

    def test_the_known_over_blocks_still_block(self) -> None:
        for command, message in self.verdicts("known_over_blocks"):
            with self.subTest(command=command):
                self.assertIsNotNone(message, "this is allowed now: move the command to `allowed`")


if __name__ == "__main__":
    unittest.main()
