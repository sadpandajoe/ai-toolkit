"""The git guard's bar: what it blocks and allows, on the commands an agent really types.

`guard_commands.json` holds the commands, each evaluated in one of these checkouts. No
command is run. `feature` is a branch one commit ahead of main, with local notes lying
untracked in it; `main` is a checkout of main with nothing to push; `ahead` has a commit on
main that no remote has; `fork` is a fork whose main is behind its upstream's; and `fresh`
is a new repository that has pushed nothing yet. `branched` is a branch made from main, and
`returned` a main checkout whose previous branch was `topic`. `master` is `ahead` where the
branch is called master, and `tracking` a branch whose plain push goes to main.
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
            git(base / name, "commit", "-q", "--allow-empty", "-m", "work")
            git(base / name, "push", "-q", "-u", "origin", branch)
        for branch in ("topic", "old-feature", "maintenance", "fix-main-crash"):
            git(main, "branch", branch)
        git(base, "clone", "-q", "--bare", "remote.git", "fork.git")
        git(main, "commit", "-q", "--allow-empty", "-m", "more"), git(main, "push", "-q")
        git(main, "config", "core.hooksPath", ".githooks")
        git(base, "clone", "-q", "remote.git", "ahead")
        git(base / "ahead", "commit", "-q", "--allow-empty", "-m", "unreviewed")
        git(base, "clone", "-q", "fork.git", "fork")
        git(base / "fork", "remote", "add", "-f", "upstream", "../remote.git")
        git(base / "fork", "merge", "-q", "--ff-only", "upstream/main")
        git(base, "init", "-q", "-b", "main", "fresh")
        git(base / "fresh", "commit", "-q", "--allow-empty", "-m", "init")
        git(base / "fresh", "remote", "add", "origin", "../fork.git")
        for name, switch in (("branched", ["-b", "mine"]), ("returned", ["-b", "topic"]), ("tracking", ["-b", "work", "origin/main"])):
            git(base, "clone", "-q", "remote.git", name)
            git(base / name, "checkout", "-q", *switch)
            git(base / name, "commit", "-q", "--allow-empty", "-m", "work")
        git(base / "branched", "push", "-q", "-u", "origin", "mine")
        git(base / "returned", "checkout", "-q", "main")
        git(base / "tracking", "config", "push.default", "upstream")
        git(base, "clone", "-q", "--bare", "fork.git", "master.git"), git(base / "master.git", "branch", "-m", "main", "master")
        git(base, "clone", "-q", "master.git", "master")
        git(base / "master", "commit", "-q", "--allow-empty", "-m", "unreviewed")
        for name in ("ahead", "fork", "fresh", "branched", "returned", "tracking", "master"):
            cls.checkouts[name] = base / name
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

    def test_the_session_override_lets_new_commits_reach_main_but_not_a_force_push(self) -> None:
        ahead, ready = str(self.checkouts["ahead"]), {"AITK_PR_READY": "1"}
        git_guard.evaluate("git push origin main", ahead, ready)
        with self.assertRaises(git_guard.Blocked):
            git_guard.evaluate("git push --force origin main", ahead, ready)

    def test_unsetting_a_hooks_path_that_is_gone_is_a_repair(self) -> None:
        checkout = self.checkouts["ahead"]
        git(checkout, "config", "core.hooksPath", ".husky-removed")
        self.addCleanup(git, checkout, "config", "--unset", "core.hooksPath")
        git_guard.evaluate("git config --unset core.hooksPath", str(checkout), {})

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
