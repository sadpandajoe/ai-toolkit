"""skills/review/scripts/second-opinion.py: the cross-family, read-only review wrapper.

Only command construction is tested here; a real run needs a provider login.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "review" / "scripts" / "second-opinion.py"
spec = importlib.util.spec_from_file_location("second_opinion", SCRIPT)
second_opinion = importlib.util.module_from_spec(spec)
spec.loader.exec_module(second_opinion)


class CommandTests(unittest.TestCase):
    def test_claude_code_asks_codex_and_anything_else_asks_claude(self) -> None:
        self.assertEqual("codex", second_opinion.default_provider({"CLAUDECODE": "1"}))
        self.assertEqual("claude", second_opinion.default_provider({}))

    def test_codex_runs_read_only_on_the_pinned_model(self) -> None:
        contract = 'say "hi"'
        command = second_opinion.build_command("codex", "standard", Path("/repo"), contract)
        self.assertEqual(["codex", "exec"], command[:2])
        self.assertEqual("read-only", command[command.index("--sandbox") + 1])
        self.assertEqual("gpt-6.1-sol", command[command.index("--model") + 1])
        self.assertIn('model_reasoning_effort="high"', command)
        # The contract is one TOML basic string, quotes escaped.
        self.assertIn("developer_instructions=" + json.dumps(contract), command)
        self.assertEqual("-", command[-1])

    def test_claude_cannot_write_and_runs_only_read_only_git(self) -> None:
        command = second_opinion.build_command("claude", "deep", Path("/repo"), "contract")
        self.assertEqual("plan", command[command.index("--permission-mode") + 1])
        self.assertEqual("claude-fable-5-2", command[command.index("--model") + 1])
        self.assertEqual("xhigh", command[command.index("--effort") + 1])
        disallowed = command[command.index("--disallowedTools") + 1 : command.index("--tools")]
        self.assertEqual(["Write", "Edit", "NotebookEdit"], disallowed)
        allowed = command[command.index("--allowedTools") + 1 :]
        self.assertTrue(allowed)
        for rule in allowed:
            self.assertRegex(rule, r"^Bash\(git (log|show|diff|blame) \*\)$")
        self.assertIn("--restricted", command)

    def test_a_risky_change_gets_the_standard_model_at_xhigh_with_room_to_finish(self) -> None:
        for provider in ("claude", "codex"):
            command = second_opinion.build_command(provider, "standard", Path("/repo"), "contract", "xhigh")
            self.assertEqual(second_opinion.MODELS[provider]["standard"], command[command.index("--model") + 1])
            self.assertIn("xhigh" if provider == "claude" else 'model_reasoning_effort="xhigh"', command)
            if provider == "claude":
                self.assertEqual("15", command[command.index("--max-budget-usd") + 1])

    def test_the_contract_is_the_reviewer_body_without_frontmatter(self) -> None:
        body = second_opinion.contract_body(second_opinion.CONTRACT.read_text())
        self.assertFalse(body.startswith("---"))
        self.assertNotIn("permissionMode:", body)
        self.assertIn("[major]", body)

    def test_prompt_carries_the_brief_and_the_diff(self) -> None:
        prompt = second_opinion.build_prompt("+x\n", "main", "Fixes the race in save().")
        self.assertIn("against main", prompt)
        self.assertIn("Fixes the race in save().", prompt)
        self.assertIn("```diff\n+x\n```", prompt)


class CliTests(unittest.TestCase):
    def run_script(self, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=cwd,
            text=True,
            capture_output=True,
            check=False,
        )

    def repo(self) -> Path:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        git = ["git", "-C", str(tmp), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git[:3], "init", "-q", "-b", "main"], check=True)
        (tmp / "a.txt").write_text("one\n")
        subprocess.run([*git, "add", "a.txt"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
        return tmp

    def test_dry_run_shows_the_command_without_the_contract(self) -> None:
        repo = self.repo()
        (repo / "a.txt").write_text("two\n")
        result = self.run_script(repo, "--dry-run", "--via", "claude")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("<reviewer contract>", result.stdout)
        self.assertIn("diff against main", result.stdout)

    def test_new_files_reach_the_reviewer_and_git_is_left_alone(self) -> None:
        repo = self.repo()
        (repo / ".gitignore").write_text("*.log\n")
        (repo / "noise.log").write_text("ignored text\n")
        (repo / "sub dir").mkdir()
        (repo / "sub dir" / "né*w.py").write_text("print('new file')\n")
        (repo / "link").symlink_to("sub dir")
        (repo / "latin1.txt").write_bytes("café\n".encode("latin-1"))
        subprocess.run(["git", "init", "-q", str(repo / "nested")], check=True)
        (repo / "nested" / "inner.py").write_text("nested text\n")
        fake = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(fake)])
        (fake / "claude").write_text("#!/bin/sh\ncat\n")
        (fake / "claude").chmod(0o755)
        hook = repo / ".git" / "hooks" / "post-index-change"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch '{fake}/hook-ran'\n")
        hook.chmod(0o755)
        before = (repo / ".git" / "index").read_bytes()
        env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}

        def review(*args: str) -> subprocess.CompletedProcess[str]:
            command = [sys.executable, str(SCRIPT), "--via", "claude", *args]
            return subprocess.run(command, cwd=repo, env=env, text=True, capture_output=True, check=False)

        result = review()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("+print('new file')", result.stdout)
        self.assertIn("+++ b/link", result.stdout)
        self.assertIn("+caf\N{REPLACEMENT CHARACTER}", result.stdout)
        self.assertNotIn("ignored text", result.stdout)
        self.assertNotIn("nested text", result.stdout)
        self.assertIn("sub dir/né*w.py", result.stderr)
        self.assertEqual(before, (repo / ".git" / "index").read_bytes())
        self.assertFalse((fake / "hook-ran").exists())

        limited = review("sub dir")
        self.assertIn("+print('new file')", limited.stdout)
        self.assertNotIn("+++ b/link", limited.stdout)
        self.assertNotIn("link", limited.stderr)

    def test_file_mode_reviews_a_file_instead_of_a_diff(self) -> None:
        repo = self.repo()
        (repo / "PLAN.md").write_text("1. Do the thing.\n")
        result = self.run_script(repo, "--dry-run", "--via", "claude", "--file", "PLAN.md")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("characters on stdin, PLAN.md", result.stdout)
        prompt = second_opinion.build_file_prompt("PLAN.md", "1. Do the thing.\n", "the request")
        self.assertIn("before any code is written", prompt)
        self.assertIn("the request", prompt)
        self.assertIn("1. Do the thing.", prompt)

    def test_a_review_that_was_cut_off_does_not_count(self) -> None:
        repo = self.repo()
        (repo / "a.txt").write_text("two\n")
        fake = repo / "bin" / "claude"
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\ncat > /dev/null\necho 'Error: Exceeded USD budget (5)'\nexit 1\n")
        fake.chmod(0o755)
        env = {**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}"}
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--via", "claude"], cwd=repo, env=env, text=True, capture_output=True, check=False
        )
        self.assertEqual(1, result.returncode)
        self.assertIn("does not count as one", result.stderr)

    def test_effort_and_budget_reach_the_command(self) -> None:
        repo = self.repo()
        (repo / "a.txt").write_text("two\n")
        models = second_opinion.MODELS["claude"]
        for flags, model, effort, budget in (
            ([], models["standard"], "high", "5"),
            (["--effort", "xhigh"], models["standard"], "xhigh", "15"),
            (["--deep"], models["deep"], "xhigh", "15"),
        ):
            with self.subTest(flags=flags):
                result = self.run_script(repo, "--dry-run", "--via", "claude", *flags)
                self.assertIn(f"--model {model} --effort {effort} ", result.stdout)
                self.assertIn(f"--max-budget-usd {budget} ", result.stdout)
        refused = self.run_script(repo, "--dry-run", "--via", "claude", "--deep", "--effort", "high")
        self.assertEqual(2, refused.returncode)
        self.assertIn("always runs at xhigh", refused.stderr)

    def test_the_effort_reaches_a_real_run(self) -> None:
        repo = self.repo()
        (repo / "a.txt").write_text("two\n")
        fake = repo / "bin" / "claude"
        fake.parent.mkdir()
        fake.write_text('#!/bin/sh\ncat > /dev/null\necho "$@"\n')
        fake.chmod(0o755)
        env = {**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}"}
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--via", "claude", "--effort", "xhigh"],
            cwd=repo, env=env, text=True, capture_output=True, check=False,
        )
        self.assertIn("--effort xhigh", result.stdout)

    def test_file_mode_takes_no_paths(self) -> None:
        repo = self.repo()
        (repo / "PLAN.md").write_text("x\n")
        result = self.run_script(repo, "--dry-run", "--file", "PLAN.md", "a.txt")
        self.assertEqual(2, result.returncode)

    def test_no_changes_is_a_usage_error(self) -> None:
        result = self.run_script(self.repo(), "--dry-run")
        self.assertEqual(2, result.returncode)
        self.assertIn("no changes against main", result.stderr)

    def test_outside_a_repository_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_script(Path(tmp), "--dry-run")
        self.assertEqual(2, result.returncode)


class ModelPinTests(unittest.TestCase):
    """A model release changes the pins in two places; these keep them in step."""

    def test_codex_agents_run_the_standard_codex_review_model_and_effort(self) -> None:
        import tomllib

        for path in sorted((ROOT / "agents" / "codex").glob("*.toml")):
            with self.subTest(agent=path.name):
                agent = tomllib.loads(path.read_text())
                self.assertEqual(second_opinion.MODELS["codex"]["standard"], agent["model"])
                self.assertEqual(second_opinion.EFFORT["standard"], agent["model_reasoning_effort"])

    def test_the_claude_reviewer_alias_names_the_standard_claude_model_family(self) -> None:
        text = (ROOT / "agents" / "claude" / "reviewer.md").read_text()
        alias = next(line.split(":", 1)[1].strip() for line in text.splitlines() if line.startswith("model:"))
        self.assertIn(f"-{alias}-", second_opinion.MODELS["claude"]["standard"])


if __name__ == "__main__":
    unittest.main()
