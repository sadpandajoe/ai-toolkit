"""The verify gate: `gh pr create` needs a passing scripts/verify.py record on
the exact tree it opens (hooks/lib/verify_record.py, git_guard.check_pr_verified)."""

from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks" / "lib"))
import git_guard  # noqa: E402
import verify_record  # noqa: E402

sys.path[0] = str(ROOT / "scripts")
import verify  # noqa: E402

sys.path.pop(0)

VERIFY = ROOT / "scripts" / "verify.py"
WRAPPER = ROOT / "hooks" / "prevent-project-commit.sh"
CREATE = "gh pr create --draft --fill"
READY = {"AITK_PR_READY": "1"}  # past the draft rule, to reach the verify gate
OVERRIDES = ("AITK_PR_READY", "SKIP_PR_GATE", "SKIP_PRECHECK")


def clean_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in OVERRIDES}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return env


class VerifyGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.repo = Path(self.temporary.name).resolve() / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "feature")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.write("app.py", "print('one')\n")
        self.git("add", "app.py")
        self.git("commit", "-q", "-m", "base")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, env=clean_env(), check=True, capture_output=True, text=True
        ).stdout

    def write(self, name: str, text: str) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, *paths: str, message: str = "change") -> None:
        self.git("add", "--", *paths)
        self.git("commit", "-q", "-m", message)

    def verify(
        self, *command: str, partial: str | None = None, cwd: Path | None = None, env: dict[str, str] | None = None,
        also_fails: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        options = ["--partial", partial] if partial else []
        options += ["--also-fails-on-main", also_fails] if also_fails is not None else []
        args = [sys.executable, str(VERIFY), *options, "--", *command]
        return subprocess.run(
            args, cwd=cwd or self.repo, env={**clean_env(), **(env or {})}, capture_output=True, text=True, check=False
        )

    def verify_status(self) -> str:
        done = subprocess.run([sys.executable, str(VERIFY), "--status"], cwd=self.repo, env=clean_env(), capture_output=True, text=True)
        return done.stdout + done.stderr

    def gate(self, command: str = CREATE, env: dict[str, str] | None = None, cwd: Path | None = None) -> str | None:
        """The block message, or None when the guard allows the command."""
        try:
            git_guard.evaluate(command, str(cwd or self.repo), env or {})
        except git_guard.Blocked as blocked:
            return str(blocked)
        return None

    def assert_blocked(self, *needles: str, **kwargs) -> str:
        message = self.gate(**kwargs)
        self.assertIsNotNone(message, "expected the verify gate to block")
        for needle in needles:
            self.assertIn(needle, message)
        return message

    def test_no_record_blocks_and_names_the_script(self) -> None:
        message = self.assert_blocked("no check has been recorded", "scripts/verify.py", "--partial")
        self.assertIn("with their agreement, record the closest real check", message)

    def test_a_check_on_the_clean_commit_opens_the_pr(self) -> None:
        self.write("app.py", "print('two')\n")
        self.commit("app.py")
        self.assertEqual(0, self.verify("true").returncode)
        self.assertIsNone(self.gate())

    def test_a_check_before_the_commit_counts_once_the_commit_matches(self) -> None:
        self.write("app.py", "print('two')\n")
        self.write("new_module.py", "x = 1\n")  # untracked when the check ran
        result = self.verify("true")
        self.assertIn("2 uncommitted change(s)", result.stderr)
        # HEAD is still the base: what was tested is not committed yet
        self.assert_blocked("no recorded check ran on this tree", "tested but not in the commit")
        self.commit("app.py", "new_module.py")
        self.assertIsNone(self.gate())

    def test_a_commit_made_by_the_same_command_was_never_checked(self) -> None:
        self.verify("true")
        self.git("config", "alias.ci", "commit")
        self.write("app.py", "print('untested')\n")
        for before in (
            "git commit -am fix && git push -u origin HEAD",
            "git commit --amend --no-edit",
            "git ci -am fix",
            "cd . && git -c color.ui=false commit -am fix",
            "git fetch && git merge origin/main",
            "git rebase main",
            "git cherry-pick abc123",
            "git revert --no-edit HEAD",
            "git pull",
            "git reset --hard HEAD~1",
        ):
            for create in (CREATE, f"{CREATE} --head feature", "gh api repos/o/r/pulls -f title=t -f head=feature -f base=main -F draft=true"):
                with self.subTest(before=before, create=create):
                    self.assert_blocked("in the same command", "a command of its own", command=f"{before} && {create}")

    def test_git_commands_that_leave_the_commit_alone_do_not_block(self) -> None:
        self.verify("true")
        for command in (
            f"git push -u origin HEAD && {CREATE}",
            f"git status --short; git log -1; {CREATE}",
            f"git fetch origin && {CREATE}",
            f"git reset --hard && {CREATE}",
            f"git switch -c renamed && {CREATE}",
            f"{CREATE} && git commit --allow-empty -m later",
            f"{CREATE} --title 'fix: git commit hook'",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self.gate(command))

    def test_git_that_only_looks_like_it_moves_the_commit_does_not_block(self) -> None:
        self.write("web/b.py", "x = 1\n")
        self.commit("web/b.py")
        self.verify("true")
        other = self.repo.parent / "other"
        self.git("init", "-q", str(other))
        self.git("worktree", "add", "-q", "-b", "side", str(self.repo.parent / "side"))
        for before in (
            "git reset app.py",
            "git reset -- app.py",
            "git reset HEAD~1 app.py",
            "cd web && git reset b.py",
            "git commit --dry-run",
            "git pull --help",
            f"git -C {other} commit -m x",
            f"git -C {other} switch side",
            f"git -C {self.repo.parent / 'side'} switch -",
        ):
            with self.subTest(before=before):
                self.assertIsNone(self.gate(f"{before} && {CREATE}"))
        for before in (
            "git reset HEAD~1",
            "git reset --hard $BASE",
            "git rebase --abort",  # leaves the commit the rebase stopped at
            "git commit -m --dry-run",
            f"git -C {self.repo.parent / 'side'} commit -m x",  # the branch `--head` may name
            "git reset --soft $(git merge-base main HEAD)",
            "git reset $(git merge-base main HEAD)",
        ):
            with self.subTest(before=before):
                self.assert_blocked("in the same command", command=f"{before} && {CREATE}")

    def test_a_round_trip_ends_on_the_branch_it_started_from(self) -> None:
        for branch in ("unchecked", "other"):
            self.git("switch", "-q", "-c", branch)
            self.git("commit", "-q", "--allow-empty", "-m", branch)
            self.write(f"{branch}.py", "x = 1\n")
            self.commit(f"{branch}.py")
        self.git("switch", "-q", "unchecked")
        self.git("switch", "-q", "feature")
        self.verify("true")
        self.assertIsNone(self.gate(f"git switch other && git switch - && {CREATE}"))
        self.assert_blocked(command=f"git switch - && {CREATE}")

    def test_a_branch_the_same_command_switches_to_is_the_one_checked(self) -> None:
        self.git("switch", "-q", "-c", "other")
        self.write("app.py", "print('other')\n")
        self.commit("app.py")
        self.git("switch", "-q", "feature")
        self.verify("true")
        for switch in ("git switch other", "git checkout other", "git switch -"):
            with self.subTest(switch=switch):
                self.assert_blocked("checkout of", command=f"{switch} && {CREATE}")
                self.assertIsNone(self.gate(f"{switch} && {CREATE} --head feature"))
        self.assertIsNone(self.gate(f"git switch feature && {CREATE}"))

    def test_a_head_that_asks_git_for_the_current_branch_is_the_current_branch(self) -> None:
        self.git("switch", "-q", "-c", "other")
        self.write("app.py", "print('two')\n")
        self.commit("app.py")
        heads = ('"$(git branch --show-current)"', "$(git branch --show-current)", '"$(git rev-parse --abbrev-ref HEAD)"')
        for head in heads:
            with self.subTest(head=head):
                self.assert_blocked("no check has been recorded", command=f"{CREATE} --head {head}")
        self.verify("true")
        for head in heads:
            with self.subTest(head=head):
                self.assertIsNone(self.gate(f"{CREATE} --head {head}"))
                self.assert_blocked(command=f"git switch feature && {CREATE} --head {head}")

    def test_a_dry_run_and_an_aborted_merge_open_nothing_new(self) -> None:
        self.assertIsNone(self.gate("gh pr create --dry-run --fill"))
        self.assert_blocked(command=f"{CREATE} --title --dry-run")  # the title, not the flag
        self.assert_blocked("no check has been recorded", command=f"git merge --abort; {CREATE}")
        self.verify("true")
        self.assertIsNone(self.gate(f"git merge --abort; {CREATE}"))

    def test_many_new_files_are_read_in_one_go(self) -> None:
        names = ["plain.py", "with space.py", "naïve.py", '"quoted".py', "new\nline.py", "cr\r"]
        for name in names:
            self.write(name, f"{name}\n")
        (self.repo / "link").symlink_to("plain.py")
        top = str(self.repo)
        with mock.patch.object(verify_record, "git", wraps=verify_record.git) as run:
            found = verify_record.blob_ids(top, [*names, "link", "gone.py"])
        self.assertEqual({**{name: verify_record.blob_id(top, name) for name in [*names, "link"]}, "gone.py": None}, found)
        self.assertEqual(self.git("hash-object", "--", "plain.py").strip(), found["plain.py"])
        self.assertEqual(1, sum("--stdin-paths" in call.args for call in run.call_args_list))

    def test_a_file_git_cannot_read_does_not_spoil_the_others(self) -> None:
        self.write("a.txt", "a\n"), self.write("b.txt", "b\n")
        top, real = str(self.repo), verify_record.git
        with mock.patch.object(verify_record, "git", lambda cwd, *args, **kw: None if "--stdin-paths" in args else real(cwd, *args, **kw)):
            found = verify_record.blob_ids(top, ["a.txt", "b.txt"])
        self.assertEqual({name: verify_record.blob_id(top, name) for name in ("a.txt", "b.txt")}, found)

    def test_a_pass_names_the_untracked_files_it_included(self) -> None:
        said = "this run included untracked file(s): "
        self.write("PROJECT.md", "local\n")
        self.write("app.py", "print('two')\n")
        self.assertNotIn(said, self.verify("echo x > report.txt").stderr)  # notes, a tracked edit, an output
        self.write("scratch.txt", "x\n")
        self.write("new_module.py", "x = 1\n")
        self.assertIn(said + "new_module.py, scratch.txt.", self.verify("true").stderr)
        self.assertNotIn(said, self.verify("false").stderr)
        self.assertNotIn(said, self.verify("echo y >> app.py").stderr)  # its own message says run it again
        self.commit("app.py", "new_module.py", "scratch.txt")
        self.assertNotIn(said, self.verify("true").stderr)

    def test_a_mode_change_needs_a_run_after_its_commit(self) -> None:
        (self.repo / "app.py").chmod(0o755)
        self.verify("true")
        self.commit("app.py")
        self.assert_blocked("in the commit but not tested: app.py")
        self.verify("true")
        self.assertIsNone(self.gate())

    def test_a_deletion_is_part_of_the_tree(self) -> None:
        self.write("old.py", "x = 1\n")
        self.commit("old.py")
        (self.repo / "old.py").unlink()
        self.verify("true")
        self.git("rm", "-q", "old.py")
        self.git("commit", "-q", "-m", "drop old")
        self.assertIsNone(self.gate())

    def test_an_edit_after_the_check_blocks_and_says_which_file(self) -> None:
        self.write("app.py", "print('two')\n")
        self.verify("true")
        self.write("app.py", "print('three')\n")
        self.commit("app.py")
        self.assert_blocked("changed since the run: app.py")

    def test_a_tested_file_left_out_of_the_commit_blocks(self) -> None:
        self.write("app.py", "print('two')\n")
        self.write("scratch.py", "debug = True\n")
        self.verify("true")
        self.commit("app.py")
        self.assert_blocked("tested but not in the commit: scratch.py")
        # rerunning cannot clear it while the file is still here, so the message says what can
        self.verify("true")
        message = self.assert_blocked(
            "changes the commit doesn't (scratch.py)", "Commit them if they belong", "stop and tell the user"
        )
        self.assertNotIn("record the closest real check", message)

    def test_a_failing_check_blocks_until_that_command_passes_on_the_tree(self) -> None:
        self.assertEqual(3, self.verify("sh", "-c", "exit 3").returncode)
        self.assert_blocked("failed (exit 3)")
        # another command passing does not clear it, a partial one included: the failed one
        # has to pass again, and the message says so instead of offering `--partial`
        self.verify("true")
        self.verify("true", partial="the full suite")
        message = self.assert_blocked(
            "the newest run of `sh -c 'exit 3'` on this tree failed (exit 3)",
            "Only a pass of that same command",
            "a different command does not",
        )
        self.assertNotIn("record the closest real check", message)
        self.verify("sh", "-c", "exit 0")
        self.verify("sh -c 'exit 3' || true")
        self.assert_blocked("sh -c 'exit 3'")
        self.verify("false")
        self.assert_blocked("failed")

    def branch_off(self, remote_branch: str = "origin/main") -> str:
        """A feature commit on top of a remote's main; returns the branch point."""
        self.write("suite", "x is broken\n")
        self.git("add", "suite")
        for message in ("break the suite", "later on main", "on the branch"):
            if message == "on the branch":
                self.git("update-ref", f"refs/remotes/{remote_branch}", "HEAD")
                self.write("feature.txt", self.git("rev-parse", "HEAD"))  # unlike any tree before it
                self.git("add", "feature.txt")
            self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD~1").strip()

    def run_on(self, revision: str, *command: str) -> None:
        self.git("switch", "-q", "--detach", revision)
        self.verify(*command)
        self.git("switch", "-q", "feature")

    SUITE = "grep -q fixed suite"

    def test_a_failure_shared_with_the_branch_point_stops_blocking_once_its_tests_are_named(self) -> None:
        for remote_branch in ("origin/main", "upstream/master"):
            with self.subTest(remote_branch=remote_branch):
                point = self.branch_off(remote_branch)
                self.verify(self.SUITE)
                self.verify("true")
                message = self.assert_blocked("failed (exit 1)", "--also-fails-on-main")
                # the message's own steps, taken from it
                there = re.search(r"`git switch --detach (\w+)`", message).group(1)
                back = re.search(r"`git switch (feature)`", message).group(1)
                self.assertTrue(point.startswith(there))
                self.git("switch", "-q", "--detach", there)
                self.verify(self.SUITE)
                self.git("switch", "-q", back)
                # a failure on both sides may still be two different failures
                self.assert_blocked("failed (exit 1)")
                self.verify(self.SUITE, also_fails="test_x")
                self.assertIsNone(self.gate())
                self.assertIn(f"`{self.SUITE}` fails here and at the branch point: test_x", self.verify_status())
                # the names are a claim about that run only
                self.verify(self.SUITE)
                self.assert_blocked("failed (exit 1)")
                self.git("update-ref", "-d", f"refs/remotes/{remote_branch}")

    def test_a_shared_failure_alone_is_no_check_of_the_change(self) -> None:
        self.run_on(self.branch_off(), self.SUITE)
        self.verify(self.SUITE, also_fails="test_x")
        self.assert_blocked("the only runs on this tree fail on main too", "<command>")

    def test_naming_the_tests_excuses_nothing_without_the_same_failure_at_the_branch_point(self) -> None:
        point = self.branch_off()
        self.verify("true")
        self.verify(self.SUITE, also_fails="test_x")
        self.assert_blocked("failed (exit 1)")
        for revision, command in (
            (point, "false"),  # another command, same exit code
            (f"{point}~1", self.SUITE),  # older than the branch point
        ):
            with self.subTest(revision=revision, command=command):
                self.run_on(revision, command)
                self.assert_blocked("failed (exit 1)")
        # a run with something uncommitted
        self.git("switch", "-q", "--detach", point)
        self.write("suite", "broken by hand\n")
        self.verify(self.SUITE)
        self.git("checkout", "-q", "--", "suite")
        self.git("switch", "-q", "feature")
        self.assert_blocked("failed (exit 1)")
        self.run_on(point, self.SUITE)
        self.assertIsNone(self.gate())

    def test_the_same_command_failing_another_way_at_the_branch_point_excuses_nothing(self) -> None:
        check = "sh check.sh"
        self.write("check.sh", "exit 4\n")
        self.commit("check.sh")
        point = self.branch_off()
        self.write("check.sh", "exit 3\n")
        self.commit("check.sh")
        self.verify("true")
        self.verify(check, also_fails="test_x")
        self.run_on(point, check)
        self.assert_blocked("failed (exit 3)")

    def test_a_later_failure_of_main_does_not_undo_a_pass_at_the_branch_point(self) -> None:
        self.write("suite", "fixed\n")
        self.commit("suite")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.verify(self.SUITE)
        self.write("suite", "the change breaks it\n")
        self.commit("suite")
        self.git("switch", "-q", "--detach", "origin/main")
        self.write("suite", "main breaks it differently\n")
        self.commit("suite")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.verify(self.SUITE)
        self.git("switch", "-q", "feature")
        self.verify("true")
        self.verify(self.SUITE, also_fails="test_x")
        self.assert_blocked("failed (exit 1)")

    def test_the_branch_point_is_the_nearest_one(self) -> None:
        # a stale fork, or an old release's main, was broken; the main the branch left is not
        for stale, real in (("origin/main", "upstream/main"), ("origin/main", "origin/HEAD"), ("upstream/main", "origin/main")):
            with self.subTest(stale=stale, real=real):
                old = self.branch_off(stale)
                self.write("suite", "fixed\n")
                self.commit("suite")
                self.git("update-ref", f"refs/remotes/{real}", "HEAD")
                self.write("suite", "broken again\n")
                self.commit("suite")
                self.run_on(old, self.SUITE)
                self.verify("true")
                self.verify(self.SUITE, also_fails="test_x")
                self.assert_blocked("failed (exit 1)")
                for ref in (stale, real):
                    self.git("update-ref", "-d", f"refs/remotes/{ref}")

    def test_a_run_that_was_cut_short_is_never_a_shared_failure(self) -> None:
        point = self.branch_off()
        self.verify("true")
        for command in ("exit 124", "exit 130", "exit 137", ("sh", "-c", "kill -9 $$")):
            with self.subTest(command=command):
                command = (command,) if isinstance(command, str) else command
                self.run_on(point, *command)
                self.verify(*command, also_fails="test_x")
                self.assertNotIn("--also-fails-on-main", self.assert_blocked("failed (exit"))
                (self.repo / ".ai-toolkit" / "verify.json").unlink()
                self.verify("true")

    def test_the_way_out_is_offered_only_where_it_can_work(self) -> None:
        self.verify("false")
        self.assertNotIn("--also-fails-on-main", self.assert_blocked("failed (exit 1)"))  # no remote main
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertNotIn("--also-fails-on-main", self.assert_blocked("failed (exit 1)"))  # nothing on the branch
        self.assertEqual(2, self.verify("false", also_fails=" ").returncode)

    def test_a_pass_after_a_fail_of_the_same_command_opens_the_pr(self) -> None:
        self.write("flag", "fail\n")
        self.commit("flag")
        self.verify("grep -q pass flag")
        self.assert_blocked("failed (exit 1)")
        # a fix on a new tree: the old failure belongs to the old tree
        self.write("flag", "pass\n")
        self.commit("flag")
        self.verify("grep -q pass flag")
        self.assertIsNone(self.gate())

    def test_each_command_counts_by_its_newest_run(self) -> None:
        self.verify("sh -c 'exit 0'")
        self.verify("true")
        self.assertIsNone(self.gate())
        self.verify("sh -c 'exit 0' && false")
        self.assert_blocked("failed")

    def test_a_check_that_edits_tracked_files_does_not_count(self) -> None:
        result = self.verify("sh", "-c", "echo changed >> app.py")
        self.assertIn("changed files while it ran", result.stderr)
        self.assert_blocked("changed files while it ran, so it did not check this tree")

    def test_files_a_check_creates_are_output_not_changes(self) -> None:
        self.assertEqual(0, self.verify("sh", "-c", "echo report > report.txt").returncode)
        self.assertIsNone(self.gate())

    def test_a_file_an_earlier_check_left_behind_cannot_hide_a_newer_failure(self) -> None:
        check = "touch .coverage && [ -z \"$FAIL\" ]"
        self.assertEqual(0, self.verify(check).returncode)
        self.assertIsNone(self.gate())
        # the same command fails on the same commit, next to the file its first run left
        self.assertEqual(1, self.verify(check, env={"FAIL": "1"}).returncode)
        self.assert_blocked("the newest run of", "failed (exit 1)")
        # and passes again: the leftover is output, so the run still matches the commit
        self.verify(check)
        self.assertIsNone(self.gate())

    def test_an_untracked_leftover_from_outside_verify_cannot_hide_a_failure(self) -> None:
        self.verify("true")
        self.write(".coverage", "left by a plain test run\n")
        self.verify("false")
        self.verify("true")  # passes with the leftover present: does not match the commit
        self.assert_blocked("the newest run of `false` on this tree failed")

    def test_local_notes_never_count(self) -> None:
        self.write("PROJECT.md", "notes\n")
        self.write(".ai-toolkit/config.json", "{}\n")
        self.verify("true")
        self.write("PROJECT.md", "more notes\n")
        self.assertIsNone(self.gate())

    def test_partial_is_recorded_with_what_ci_still_runs(self) -> None:
        self.verify("true", partial="the integration suite")
        records = json.loads((self.repo / ".ai-toolkit" / "verify.json").read_text())["records"]
        self.assertEqual(("partial", "the integration suite"), (records[-1]["level"], records[-1]["left_to_ci"]))
        self.assertIsNone(self.gate())
        status = subprocess.run(
            [sys.executable, str(VERIFY), "--status"], cwd=self.repo, env=clean_env(), capture_output=True, text=True
        )
        self.assertEqual(0, status.returncode)
        self.assertIn("CI still runs: the integration suite", status.stdout)

    def test_the_record_stays_out_of_git_status(self) -> None:
        self.verify("true")
        self.assertNotIn(".ai-toolkit", self.git("status", "--porcelain"))

    def test_a_mismatch_says_which_run_and_branch_it_compares_with(self) -> None:
        self.verify("python3 app.py")
        self.git("switch", "-q", "-c", "second")
        self.write("other.py", "x = 1\n")
        self.commit("other.py")
        self.assert_blocked("the newest run, `python3 app.py` on branch `feature`, differs: in the commit but not tested: other.py")
        self.git("switch", "-q", "--detach")
        self.verify("true")
        self.write("other.py", "x = 2\n")
        self.commit("other.py")
        self.assert_blocked("the newest run, `true`, differs: ")

    def test_a_docs_only_change_has_a_check_that_needs_no_agreement(self) -> None:
        self.assert_blocked("For a change to docs alone", "`git diff --check <base>...HEAD`")

    def test_a_failure_survives_many_later_runs_of_other_commands(self) -> None:
        self.verify("false")
        base = verify_record.commit(str(self.repo))
        for number in range(25):
            record = verify_record.new_record(base, {}, f"check-{number}", 0, "strong", "", True)
            verify_record.append(str(self.repo), record)
        self.assert_blocked("failed (exit 1)")

    def test_records_come_from_a_bounded_number_of_bases(self) -> None:
        # the gate runs one git diff per distinct base, so the bases are capped too
        for number in range(verify_record.KEEP_BASES + 5):
            verify_record.append(str(self.repo), verify_record.new_record(f"base{number}", {}, "true", 0, "strong", "", True))
        bases = [record["base"] for record in verify_record.load(str(self.repo))]
        self.assertEqual(verify_record.KEEP_BASES, len(set(bases)))
        self.assertEqual(f"base{verify_record.KEEP_BASES + 4}", bases[-1])

    def test_records_are_capped(self) -> None:
        for _ in range(verify_record.KEEP + 3):
            verify_record.append(str(self.repo), verify_record.new_record("x", {}, "true", 0, "strong", "", True))
        self.assertEqual(verify_record.KEEP, len(verify_record.load(str(self.repo))))

    def test_no_override_lifts_the_gate(self) -> None:
        # v0.3's retired override and the ready-PR override both leave it on
        for env in ({"SKIP_PR_GATE": "1"}, {"AITK_PR_READY": "1"}, {"SKIP_PRECHECK": "1"}):
            with self.subTest(env=env):
                self.assert_blocked("no check has been recorded", env=env)
        self.assert_blocked("no check has been recorded", env={"AITK_PR_READY": "1"}, command="gh pr create --fill")
        self.assert_blocked("no check has been recorded", command=f"SKIP_PR_GATE=1 {CREATE}")
        # the way past it when nothing meaningful runs: a disclosed partial record
        self.verify("git diff --check", partial="nothing to test: docs only")
        self.assertIsNone(self.gate())

    def test_the_directory_the_command_runs_in_is_the_one_checked(self) -> None:
        other = Path(self.temporary.name).resolve() / "other"
        other.mkdir()
        self.assert_blocked(command=f"cd {self.repo} && {CREATE}", cwd=other)
        self.verify("true")
        self.assertIsNone(self.gate(command=f"cd {self.repo} && {CREATE}", cwd=other))
        self.assert_blocked("not inside a git checkout", command=CREATE, cwd=other)
        self.assert_blocked("cannot follow the directory", command=f'cd "$X" && {CREATE}')

    def test_a_head_branch_is_checked_instead_of_head(self) -> None:
        self.verify("true")
        self.git("switch", "-q", "-c", "other")
        self.write("app.py", "print('other')\n")
        self.commit("app.py")
        self.git("switch", "-q", "feature")
        self.assertIsNone(self.gate(command=f"{CREATE} --head feature"))
        self.assert_blocked(command=f"{CREATE} --head other")
        self.assert_blocked("not a local branch", command=f"{CREATE} -H someone:missing")

    def test_flags_are_read_the_way_gh_reads_them(self) -> None:
        # a flag's value is no flag: `-h` as a title or `--help` as a body asks for no help
        self.assert_blocked("no check has been recorded", command="gh pr create --draft --title -h --body x")
        self.assert_blocked("no check has been recorded", command="gh pr create --draft --title t --body --help")
        self.assert_blocked("no check has been recorded", command="gh pr new --draft --fill")
        # nor is `--help=false`, or a value of a flag gh has and the guard must know;
        # help is read only as a word of its own, never inside a bundle (`-fh`)
        for command in (
            "gh pr create --draft --help=false --fill",
            "gh pr create --draft --fill --attach -h.png",
            "gh pr create --draft --fill --recover -h",
            "gh pr create --draft -fh",
        ):
            with self.subTest(command=command):
                self.assert_blocked("no check has been recorded", command=command)
        self.verify("true")
        self.git("switch", "-q", "-c", "other")
        self.write("app.py", "print('other')\n")
        self.commit("app.py")
        self.git("switch", "-q", "feature")
        # `-H` bundled after another short flag still names the head branch
        for command in ("gh pr create -dH other --fill", "gh pr create --fill -dHother", f"{CREATE} -H=other"):
            with self.subTest(command=command):
                self.assert_blocked(command=command)
        # and a title that starts with `-H` names none
        self.assertIsNone(self.gate(command=f'{CREATE} --title "-Hotfix for login"'))
        # two different heads: which one gh opens is not the guard's guess to make
        self.assert_blocked("more than one `--head`", command=f"{CREATE} --head feature --head other")

    def test_a_head_inside_a_flag_value_is_not_the_head(self) -> None:
        self.verify("true")
        self.write("app.py", "print('untested')\n")
        self.commit("app.py")
        # HEAD~1 has the passing record; `--head=HEAD~1` here is the body, so HEAD is opened
        self.assert_blocked(command=f"{CREATE} --body --head=HEAD~1")
        self.assert_blocked(command="gh pr create --draft --fill -b -HHEAD~1")

    def test_a_head_given_as_another_flags_value_is_not_the_head(self) -> None:
        self.verify("true")
        self.git("switch", "-q", "-c", "other")
        self.write("app.py", "print('other')\n")
        self.commit("app.py")
        self.git("switch", "-q", "feature")
        # `--head=other` is the file to attach: gh opens the verified current branch
        self.assertIsNone(self.gate(command=f"{CREATE} --attach --head=other"))

    def test_a_head_branch_that_is_not_checked_out_says_where_to_run_the_check(self) -> None:
        self.verify("true")
        self.git("switch", "-q", "-c", "other")
        self.write("app.py", "print('other')\n")
        self.commit("app.py")
        self.git("switch", "-q", "feature")
        # a run here records this checkout, never `other`, however often it repeats
        self.verify("true")
        message = self.assert_blocked("checkout of `other`", command=f"{CREATE} --head other")
        self.assertNotIn("record the closest real check", message)
        message = self.assert_blocked("checkout of that branch", command=f"{CREATE} -H someone:missing")
        self.assertNotIn("record the closest real check", message)

    def test_outside_a_checkout_or_before_a_commit_the_block_says_so(self) -> None:
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        message = self.assert_blocked("not inside a git checkout", "from the repository", cwd=outside)
        self.assertNotIn("record the closest real check", message)
        empty = Path(self.temporary.name) / "empty"
        empty.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=empty, env=clean_env(), check=True)
        message = self.assert_blocked("no commit yet", "Commit the change", cwd=empty)
        self.assertNotIn("record the closest real check", message)

    def test_after_an_unstable_run_only_that_command_clears_the_tree(self) -> None:
        self.verify("echo x >> app.py")
        self.git("checkout", "--", "app.py")
        self.verify("true")
        message = self.assert_blocked("changed files while it ran", "that same command")
        self.assertNotIn("record the closest real check", message)

    def test_a_check_that_restores_a_deleted_file_does_not_count(self) -> None:
        (self.repo / "app.py").unlink()
        self.assertIn("changed files while it ran", self.verify("git checkout -- app.py").stderr)

    def test_check_outputs_stay_outputs_past_the_record_cap(self) -> None:
        self.verify("echo r > report.txt")
        base = verify_record.commit(str(self.repo))
        for _ in range(verify_record.KEEP):
            verify_record.append(str(self.repo), verify_record.new_record(base, {}, "true", 0, "strong", "", True))
        self.write("app.py", "print('two')\n")
        self.commit("app.py")
        self.verify("true")
        self.assertIsNone(self.gate())

    def test_an_unreadable_creation_blocks_even_as_a_draft(self) -> None:
        self.verify("true")
        message = self.assert_blocked(
            "could not be read in full", command="bash -c \"gh pr create --draft --title 'x\""
        )
        self.assertIn("cannot rule out", message)

    def test_a_command_that_cannot_start_records_nothing(self) -> None:
        result = self.verify("no-such-command-here --flag")
        self.assertEqual(127, result.returncode)
        self.assertIn("nothing recorded", result.stderr)
        self.assertEqual([], verify_record.load(str(self.repo)))
        self.assert_blocked("no check has been recorded")

    def test_a_program_that_is_not_there_records_nothing_in_either_form(self) -> None:
        result = self.verify("no-such-command-here", "--flag")
        self.assertEqual(127, result.returncode)
        self.assertIn("nothing recorded", result.stderr)
        self.assertEqual([], verify_record.load(str(self.repo)))

    def test_a_check_that_ran_and_exited_127_is_a_failure(self) -> None:
        # it ran (and wrote its report) before a later step was missing: that is a failure
        self.assertEqual(127, self.verify("echo r > report.txt && exit 127").returncode)
        self.verify("true")
        self.assert_blocked("failed (exit 127)")
        self.assertIn("report.txt", verify_record.known_outputs(str(self.repo)))

    def assert_recorded_failure(self, command: str, code: int, **kwargs) -> None:
        result = self.verify(command, **kwargs)
        self.assertEqual(code, result.returncode, result.stderr)
        self.assertNotIn("nothing recorded", result.stderr)
        records = verify_record.load(str(self.repo))
        self.assertTrue(records, "nothing was recorded")
        self.assertEqual((command, code), (records[-1]["command"], records[-1]["exit"]))

    def test_a_first_word_the_shell_resolves_is_a_check_that_ran(self) -> None:
        for command in (
            "exit 127",
            "exec sh -c 'exit 127'",
            "${AITK_UNSET_FOR_TEST:-sh} -c 'exit 127'",
        ):
            with self.subTest(command=command):
                self.assert_recorded_failure(command, 127)
        with self.subTest(command="exit 126"):
            self.assert_recorded_failure("exit 126", 126)

    def test_a_first_word_with_an_expansion_is_a_check_that_ran(self) -> None:
        home = Path(self.temporary.name).resolve() / "home"
        home.mkdir()
        tool = home / "tool"
        tool.write_text("#!/bin/sh\nexit 127\n")
        tool.chmod(0o755)
        self.assert_recorded_failure("~/tool", 127, env={"HOME": str(home)})

    def test_a_path_assignment_in_front_is_a_check_that_ran(self) -> None:
        self.write("bin/tool", "#!/bin/sh\nexit 127\n")
        (self.repo / "bin" / "tool").chmod(0o755)
        self.assert_recorded_failure("PATH=./bin:$PATH tool", 127)

    def test_the_argv_form_that_exits_127_is_a_failure(self) -> None:
        result = self.verify("sh", "-c", "exit 127")
        self.assertEqual(127, result.returncode)
        self.assertNotIn("nothing recorded", result.stderr)
        records = verify_record.load(str(self.repo))
        self.assertTrue(records, "nothing was recorded")
        self.assertEqual(127, records[-1]["exit"])

    def test_a_stale_pass_cannot_survive_a_127_of_the_same_command(self) -> None:
        check = "exit ${AITK_CODE:-0}"
        self.assertEqual(0, self.verify(check).returncode)
        self.assertIsNone(self.gate())
        self.assertEqual(127, self.verify(check, env={"AITK_CODE": "127"}).returncode)
        self.assert_blocked("failed (exit 127)")

    def test_a_script_that_is_missing_or_not_executable_records_nothing(self) -> None:
        self.write("check.sh", "#!/bin/sh\nexit 0\n")
        for command, code in (("./missing.sh", 127), ("./check.sh", 126)):
            with self.subTest(command=command):
                result = self.verify(command)
                self.assertEqual(code, result.returncode)
                self.assertIn("nothing recorded", result.stderr)
                self.assertEqual([], verify_record.load(str(self.repo)))

    def test_a_script_name_that_is_not_there_records_nothing(self) -> None:
        for command in ("python3 test_ap.py", "bash check_ap.sh --fast", "FLAG=1 python3 tests/test_ap.py -v"):
            with self.subTest(command=command):
                self.assertIn("nothing recorded", self.verify(command).stderr)
                self.assertEqual([], verify_record.load(str(self.repo)))
        self.assertIn("nothing recorded", self.verify("python3", "test_ap.py").stderr)
        self.verify("true")
        self.assertIsNone(self.gate())

    def test_a_script_that_was_there_and_failed_is_a_failure(self) -> None:
        self.write("bad.py", "import os, sys\nos.path.exists(__file__) and os.remove(__file__)\nsys.exit(2)\n")
        self.assert_recorded_failure("python3 bad.py", 2)  # it removed itself, but it ran
        self.assertEqual(2, self.verify("python3", "-c", "raise SystemExit(2)", "gone.py").returncode)
        self.assertEqual(2, len(verify_record.load(str(self.repo))))
        self.assert_recorded_failure("python3 app.py && python3 gone.py", 2)

    def test_pytest_given_a_file_that_is_not_there_records_nothing(self) -> None:
        self.write("bin/pytest", "#!/bin/sh\nexit ${PYTEST_EXIT:-4}\n")
        (self.repo / "bin" / "pytest").chmod(0o755)
        self.write("tests/test_app.py", "")
        path = f"{self.repo / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"
        for command in ("pytest tests/test_ap.py", "pytest -q tests/test_ap.py::test_one"):
            with self.subTest(command=command):
                self.assertIn("nothing recorded", self.verify(command, env={"PATH": path}).stderr)
        # a conftest that fails to import exits 4 too, and that is a failed check
        self.assert_recorded_failure("pytest tests/test_app.py", 4, env={"PATH": path})
        self.assert_recorded_failure("pytest --ignore tests/gone.py tests/test_app.py", 4, env={"PATH": path})
        self.assert_recorded_failure("pytest tests/test_ap.py", 1, env={"PATH": path, "PYTEST_EXIT": "1"})

    def test_an_unquoted_compound_command_is_refused(self) -> None:
        (self.repo / "sub").mkdir()
        for command in (("cd", "sub"), ("ulimit", "-n", "1024"), ("umask", "022"), ("cd",)):
            with self.subTest(command=command):
                result = self.verify(*command)
                self.assertEqual(2, result.returncode)
                self.assertIn("one quoted argument", result.stderr)
                self.assertEqual([], verify_record.load(str(self.repo)))
        # a quoted compound runs
        self.assertEqual(0, self.verify("cd sub && true").returncode)

    def test_a_command_whose_exit_code_may_not_be_the_checks_is_refused(self) -> None:
        for command in (
            # one per construct the rule names
            ["c | tail"], ["c; echo done"], ["c || true"], ["c &"], ["c &> log"], ["(c)"], ["echo `c`"],
            ["echo $(c)"], ["c\necho done"], ["! c"], ["true && ! c"], ["!<f c"], ["coproc c"], ["a \\&& b"], ["a \\>& b"],
            ["echo 'a | b'"],
            # what three earlier rules let through
            ["c 2>&1 | grep failed"], ["c > log 2>&1; grep failed log"], ["c; exit 0"], ["c || true; d"],
            ["{ c; } || true"], ["( c; ) || echo failed"], ["echo x | c || true"], ["out=$(c) || true; echo x"],
            ["c || { echo failed; exit $?; }"], ["bash -eo pipefail -c 'c || true; d'"],
            ["[[ -f a && -f b ]]; c"], ["c & d & wait"], ["c && d; echo done"],
            # a shell inside the arguments
            ["bash", "-lc", "c | tail"], ["bash", "-eo", "pipefail", "-c", "c || true"], ["bash", "-ceu", "c; d"],
            ["bash", "-c", "--", "c; d"], ["env", "/bin/sh", "-c", "c; d"],
            ["docker", "compose", "exec", "app", "bash", "-c", "c | tail"],
            # a shell that reads a script from stdin
            ["bash"], ["docker compose exec -T app bash"], ["cd x && sh -s"], ["ssh", "host", "bash", "-s"],
            ["sh", "-"], ["bash", "-euo", "pipefail"], ["stdbuf", "-oL", "bash"], ["exec bash"],
            ["c &&\n d"], ["c &&\r\n d"], ["c # x &&\nd"],
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(verify.not_only_a_check(command))
        result = self.verify("python3 app.py | tail -5")
        self.assertEqual((2, ""), (result.returncode, result.stdout))
        self.assertIn("verify.py -- pytest 2>&1 | tail -20", result.stderr)
        self.assertEqual([], verify_record.load(str(self.repo)))

    def test_a_check_alone_is_accepted(self) -> None:
        for command in (
            ["pytest"], ["cd frontend && npm test"], ["pytest && mypy && ruff check ."], ["FOO=1 pytest -k 'a or b'"],
            ["npm test > log 2>&1"], ["npm test >& log"], ["[[ -f a && -f b ]] && pytest"], ["test $CI != 1 && pytest"],
            ["pytest # all of it"], ["pytest", "-k", "bash", "tests"], ["bash check.sh"], ["bash -c 'cd x && pytest 2>&1'"],
            ["bash", "-lc", "cd x && pytest"], ["bash", "scripts/check.sh", "--fast"], ["pytest", "-k", "not (a or b)"],
            ["python3", "-c", "a; b"], ["grep", "-c", "a|b", "f"], ["docker", "compose", "exec", "-T", "app", "pytest"],
        ):
            with self.subTest(command=command):
                self.assertIsNone(verify.not_only_a_check(command))

    def test_a_list_passes_only_when_every_check_in_it_does(self) -> None:
        self.write("ok.sh", "exit 0\n")
        self.write("no.sh", "exit 3\n")
        for length in (1, 2, 3):
            for scripts in itertools.product(("ok.sh", "no.sh"), repeat=length):
                text = " && ".join(f"sh {script}" for script in scripts)
                for command in ([text], ["bash", "-c", text], ["sh", "-c", text]):
                    with self.subTest(command=command):
                        passed = "no.sh" not in scripts
                        self.assertEqual(0 if passed else 3, self.verify(*command).returncode)
                        self.assertEqual(0 if passed else 3, verify_record.load(str(self.repo))[-1]["exit"])

    def outside(self, script: str) -> dict:
        """The newest record after a shell runs `script`, with `VERIFY` for `verify.py --`."""
        script = script.replace("VERIFY", f"{shlex.quote(sys.executable)} {shlex.quote(str(VERIFY))} --")
        subprocess.run(["bash", "-c", script], cwd=self.repo, env=clean_env(), capture_output=True, timeout=60, check=False)
        return verify_record.load(str(self.repo))[-1]

    def test_shell_around_verify_cannot_change_what_it_records(self) -> None:
        self.write("bad.py", "print('1 failed')\nraise SystemExit(3)\n")
        for script in (
            "VERIFY python3 bad.py 2>&1 | tail -5",
            "VERIFY python3 bad.py | grep failed",
            "VERIFY python3 bad.py; echo done",
            "VERIFY python3 bad.py || true",
            "VERIFY python3 bad.py > out.log 2>&1; tail out.log",
            "sleep 30 & VERIFY python3 bad.py; kill $!",
        ):
            with self.subTest(script=script):
                (self.repo / ".ai-toolkit" / "verify.json").unlink(missing_ok=True)
                self.assertEqual(3, self.outside(script)["exit"])
                self.assert_blocked("failed (exit 3)")

    def test_every_form_the_refusal_suggests_opens_the_pr(self) -> None:
        # with programs that exist here, and a directory of this test for /tmp
        examples = re.findall(r"^  (.*verify\.py -- .*)$", verify.REFUSAL, re.MULTILINE)
        self.assertEqual(3, len(examples))
        for example in examples:
            with self.subTest(example=example):
                (self.repo / ".ai-toolkit" / "verify.json").unlink(missing_ok=True)
                self.assert_blocked("no check has been recorded")
                script = re.sub(r"pytest|npm test|npx playwright test", "python3 app.py", example)
                script = script.replace("npm run dev", "sleep 30").replace("verify.py --", "VERIFY")
                self.assertEqual(0, self.outside(script.replace("/tmp/", f"{self.temporary.name}/"))["exit"])
                self.assertIsNone(self.gate())

    def test_a_non_blocking_stdout_gets_the_whole_output(self) -> None:
        self.write("many.py", "for i in range(60000): print(i)\n")
        self.commit("many.py")
        reader, writer = os.pipe()
        os.set_blocking(writer, False)
        run = subprocess.Popen(
            [sys.executable, str(VERIFY), "--", "python3", "many.py"], cwd=self.repo, env=clean_env(),
            stdout=writer, stderr=subprocess.DEVNULL,
        )
        os.close(writer)
        time.sleep(1)  # the pipe fills up
        with os.fdopen(reader) as output:
            self.assertEqual([str(i) for i in range(60000)], output.read().splitlines())
        self.assertEqual(0, run.wait(timeout=20))
        self.assertIsNone(self.gate())

    def test_a_log_the_outer_shell_writes_is_named(self) -> None:
        script = f"{shlex.quote(sys.executable)} {shlex.quote(str(VERIFY))} -- python3 app.py 2>&1 | tee out.log"
        run = subprocess.run(["bash", "-c", script], cwd=self.repo, env=clean_env(), capture_output=True, text=True, check=False)
        self.assertIn("changed files while it ran (out.log), so this record does not count", run.stdout)

    def test_a_closed_stderr_does_not_change_the_exit_code(self) -> None:
        script = f"{shlex.quote(sys.executable)} {shlex.quote(str(VERIFY))} -- python3 app.py 2>&1 | true; exit ${{PIPESTATUS[0]}}"
        self.assertEqual(0, subprocess.run(["bash", "-c", script], cwd=self.repo, env=clean_env(), check=False).returncode)

    def test_more_interrupts_do_not_lose_the_record(self) -> None:
        started = self.repo.parent / "started"
        self.write("wait.py", f"import pathlib, time\npathlib.Path({str(started)!r}).touch()\ntime.sleep(20)\n")
        for stdout in (subprocess.PIPE, subprocess.DEVNULL):
            with self.subTest(stdout=stdout):
                (self.repo / ".ai-toolkit" / "verify.json").unlink(missing_ok=True)
                run = subprocess.Popen(
                    [sys.executable, str(VERIFY), "--", "python3", "wait.py"], cwd=self.repo, env=clean_env(),
                    stdout=stdout, stderr=subprocess.DEVNULL, start_new_session=True,
                )
                until = time.monotonic() + 15
                while not started.exists() and time.monotonic() < until:
                    time.sleep(0.01)
                while run.poll() is None and time.monotonic() < until:  # Ctrl-C held down
                    try:
                        os.killpg(run.pid, signal.SIGINT)
                    except PermissionError:  # macOS, once the run has exited
                        break
                    time.sleep(0.005)
                self.assertEqual(130, run.wait(timeout=5))
                if run.stdout:
                    run.stdout.close()
                started.unlink()
                self.assertEqual([130], [record["exit"] for record in verify_record.load(str(self.repo))])

    def interrupted_while_recording(self, script: str, stop_check: bool) -> tuple[int, list[int]]:
        """Run `script` around verify with a git that sends verify Ctrl-C once the check is over:
        its exit code and the recorded ones."""
        real, over = shutil.which("git"), self.repo.parent / "over"
        shim = self.repo.parent / "bin" / "git"
        shim.parent.mkdir(exist_ok=True)
        shim.write_text(f"#!/bin/sh\n[ ! -e {over} ] || kill -INT $PPID\nexec {real} \"$@\"\n")
        shim.chmod(0o755)
        self.write("check.py", (
            f"import os, pathlib, signal, time\npathlib.Path({str(over)!r}).touch()\n"
            + ("os.kill(os.getppid(), signal.SIGINT)\ntime.sleep(20)\n" if stop_check else "")
        ))
        verify = f"{shlex.quote(sys.executable)} {shlex.quote(str(VERIFY))} -- python3 check.py"
        env = {**clean_env(), "PATH": f"{shim.parent}:{os.environ['PATH']}"}
        run = subprocess.run(
            ["bash", "-c", script.replace("VERIFY", verify)], cwd=self.repo, env=env, capture_output=True, check=False, timeout=30
        )
        return run.returncode, [record["exit"] for record in verify_record.load(str(self.repo))]

    def test_an_interrupt_after_the_check_still_stops_what_follows(self) -> None:
        after = self.repo.parent / "after"
        code, recorded = self.interrupted_while_recording(f"VERIFY && touch {after}", stop_check=False)
        self.assertEqual([0], recorded)
        self.assertNotEqual(0, code)
        self.assertFalse(after.exists())

    def test_repeated_interrupts_keep_the_record_and_the_exit_code(self) -> None:
        self.assertEqual((130, [130]), self.interrupted_while_recording("VERIFY", stop_check=True))

    def test_an_interrupt_ends_the_check_and_records_a_failure(self) -> None:
        self.write("wait.py", "import os, time\nprint(os.getpid(), flush=True)\ntime.sleep(60)\n")
        run = subprocess.Popen(
            [sys.executable, str(VERIFY), "--", "python3", "wait.py"], cwd=self.repo, env=clean_env(),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        check = int(run.stdout.readline())
        run.send_signal(signal.SIGINT)
        self.assertEqual(130, run.wait(timeout=20))
        run.stdout.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(check, 0)
        self.assertEqual(130, verify_record.load(str(self.repo))[-1]["exit"])

    def test_a_path_assignment_in_the_argv_form_is_a_check_that_ran(self) -> None:
        self.assertEqual(127, self.verify("PATH=/nonexistent", "no-such-program").returncode)
        self.assertEqual([127], [record["exit"] for record in verify_record.load(str(self.repo))])

    def test_a_reader_that_stops_early_does_not_change_the_result(self) -> None:
        self.write("many.py", "import sys\nfor i in range(200000): print(i)\nsys.exit(int(sys.argv[1]))\n")
        for reader in ("| head -1", "2>&1 | head -1", "| grep -q 5", "2>&1 | tail -1"):
            for check, code in (("seq 1 200000", 0), ("python3 many.py 0", 0), ("python3 many.py 4", 4)):
                with self.subTest(check=check, reader=reader):
                    (self.repo / ".ai-toolkit" / "verify.json").unlink(missing_ok=True)
                    self.assertEqual(code, self.outside(f"VERIFY {check} {reader}")["exit"])

    def test_output_reaches_the_reader_whole_and_in_order(self) -> None:
        self.write("mix.py", "import sys\nfor i in range(20000): print(i, file=[sys.stdout, sys.stderr][i % 2], flush=True)\n")
        run = subprocess.run(
            [sys.executable, str(VERIFY), "--", "python3", "mix.py"], cwd=self.repo, env=clean_env(),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=True,
        )
        self.assertEqual([str(i) for i in range(20000)], run.stdout.splitlines()[:20000])

    def test_a_server_the_check_leaves_running_does_not_hang_it(self) -> None:
        self.write("serve.py", "import subprocess\nprint(subprocess.Popen(['sleep', '30']).pid)\n")
        started = time.monotonic()
        result = subprocess.run(  # one pipe for both: the server would hold this test's own stderr open
            [sys.executable, str(VERIFY), "--", "python3", "serve.py"], cwd=self.repo, env=clean_env(),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
        )
        self.addCleanup(os.kill, int(result.stdout.split()[0]), signal.SIGTERM)
        self.assertEqual(0, result.returncode)
        self.assertLess(time.monotonic() - started, 15)

    def test_the_same_command_in_another_directory_is_another_check(self) -> None:
        self.write("front/t.py", "raise SystemExit(1)\n")
        self.write("back/t.py", "print('ok')\n")
        self.commit("front", "back")
        self.verify("python3", "t.py", cwd=self.repo / "front")
        self.verify("python3", "t.py", cwd=self.repo / "back")
        self.assert_blocked("cd front && python3 t.py")
        # the quoted form from the top level is the same check
        self.verify("cd back && python3 t.py")
        self.assertEqual(2, len({r["command"] for r in verify_record.load(str(self.repo))}))

    def test_an_assignment_in_front_reaches_the_program_in_either_form(self) -> None:
        self.write("env.py", "import os\nraise SystemExit(int(os.environ['CODE']))\n")
        for command in (["CODE=5 python3 env.py"], ["CODE=5", "python3", "env.py"]):
            with self.subTest(command=command):
                self.assertEqual(5, self.verify(*command).returncode)

    def test_checks_that_run_in_parallel_keep_every_record(self) -> None:
        commands = [f"exit {code}" for code in range(12)]
        runs = [
            subprocess.Popen(
                [sys.executable, str(VERIFY), "--", command], cwd=self.repo, env=clean_env(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            for command in commands
        ]
        self.assertEqual(list(range(12)), [run.wait(timeout=60) for run in runs])
        self.assertEqual(sorted(commands), sorted(r["command"] for r in verify_record.load(str(self.repo))))

    def test_outputs_that_are_gone_are_forgotten(self) -> None:
        self.verify("echo r > report.txt")
        (self.repo / "report.txt").unlink()
        self.verify("true")
        self.assertNotIn("report.txt", verify_record.known_outputs(str(self.repo)))

    def test_outputs_that_are_not_a_list_are_ignored(self) -> None:
        record = {"base": "x", "changes": {}, "command": "true", "exit": 0, "outputs": 5}
        (self.repo / ".ai-toolkit").mkdir(exist_ok=True)
        (self.repo / ".ai-toolkit" / "verify.json").write_text(json.dumps({"records": [record], "outputs": "report.txt"}))
        self.assertEqual(frozenset(), verify_record.known_outputs(str(self.repo)))
        self.assertEqual(0, self.verify("true").returncode)

    def test_a_check_before_the_first_commit_counts_once_it_is_committed(self) -> None:
        fresh = Path(self.temporary.name) / "fresh"
        fresh.mkdir()
        run = lambda *a: subprocess.run(a, cwd=fresh, env=clean_env(), check=True, capture_output=True)
        run("git", "init", "-q", "-b", "feature")
        run("git", "config", "user.email", "test@example.com")
        run("git", "config", "user.name", "Test")
        (fresh / "app.py").write_text("print('one')\n")
        self.assertEqual(0, self.verify("true", cwd=fresh).returncode)
        run("git", "add", "app.py")
        run("git", "commit", "-q", "-m", "first")
        self.assertIsNone(self.gate(cwd=fresh))

    def test_status_without_a_record_exits_1(self) -> None:
        status = subprocess.run(
            [sys.executable, str(VERIFY), "--status"], cwd=self.repo, env=clean_env(), capture_output=True, text=True
        )
        self.assertEqual(1, status.returncode)
        self.assertIn("no check has been recorded", status.stderr)

    def test_a_pull_request_opened_through_the_api_needs_a_check_too(self) -> None:
        draft = "gh api repos/{owner}/{repo}/pulls -f title=x -f head=feature -f base=main -F draft=true"
        self.assert_blocked("no check has been recorded", command=draft)
        ready = "gh api graphql -f query='mutation { markPullRequestReadyForReview(input: {pullRequestId: \"x\"}) { clientMutationId } }'"
        self.assertIsNone(self.gate(command=ready, env=READY))  # the user's override; it opens nothing
        self.verify("true")
        self.assertIsNone(self.gate(command=draft))

    def test_other_gh_commands_and_help_pass(self) -> None:
        for command in ("gh pr view 12", "gh pr create --help", "gh pr list", "echo gh pr create"):
            with self.subTest(command=command):
                self.assertIsNone(self.gate(command=command))

    def test_the_wrapper_runs_the_gate(self) -> None:
        payload = json.dumps({"tool_input": {"command": CREATE}, "cwd": str(self.repo)})
        run = lambda: subprocess.run(  # noqa: E731
            ["bash", str(WRAPPER)], input=payload, text=True, capture_output=True, env=clean_env(), check=False
        )
        blocked = run()
        self.assertEqual(2, blocked.returncode, blocked.stderr)
        self.assertIn("scripts/verify.py", blocked.stderr)
        self.verify("true")
        self.assertEqual(0, run().returncode)


if __name__ == "__main__":
    unittest.main()
