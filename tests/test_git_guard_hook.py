"""The git guard (hooks/lib/git_guard.py) behind hooks/prevent-project-commit.sh.

Every case runs the wrapper end to end with a synthetic PreToolUse payload in a
scratch repository under a fresh temporary directory, and checks the exit code:
0 allows, 2 blocks. The cases port the retired shell smoke suite and add the
P1 ones: commands behind `timeout`, `nohup`, `xargs` and `nice`,
newline-separated commands, `git add <state> && git commit`, and a non-draft
`gh pr create`, `gh pr ready` and `gh pr merge` without the user's
AITK_PR_READY=1.
"""

from __future__ import annotations

import base64
import io
import itertools
import json
import os
import re
import shlex
from pathlib import Path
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
import git_effects  # noqa: E402
import git_walk  # noqa: E402
import verify_record  # noqa: E402
import guard_base  # noqa: E402
import gh_args  # noqa: E402
import shell_tokens  # noqa: E402
import shell_values  # noqa: E402
sys.path.pop(0)

STATE_FILES = git_guard.STATE_FILES
WRAPPER = ROOT / "hooks" / "prevent-project-commit.sh"
OVERRIDES = ("AITK_PR_READY", "SKIP_PRECHECK")


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )


def base_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in OVERRIDES}
    env.pop("PYTHONPATH", None)
    return env


# Blocked in a repository where PROJECT.md is staged.
STAGED_BLOCK = (
    "git commit -m state",
    "cd {repo} && git commit -m state",
    "cd / && git -C {repo_rel} commit -m state",
    "cd / && env -C {repo} git commit -m state",
    "cd / && env --chdir={repo} git commit -m state",
    "env -C / true; git commit -m state",
    "cd / && GIT_DIR={repo}/.git GIT_WORK_TREE={repo} git commit -m state",
    "git --work-tree={repo} --git-dir={repo}/.git commit -m state",
    "git -c alias.ci=commit ci -m state",
    "git ci -m state",
    'f(){{ git "$@"; }}; f commit -m state',
    "g=git; $g commit -m state",
    # a directory the guard cannot read is no clean index: the commit blocks
    'cd "$PWD" && git commit -m state',
    "cd -P {repo} && git commit -m state",
    "cd ~/{repo_home} && git commit -m state",
    # a cd that fails leaves the shell where it was
    "cd /nonexistent-aitk-dir; git commit -m state",
)

# Blocked in a repository with nothing staged in its default index.
CLEAN_BLOCK = (
    # a force push whose branch the guard cannot read blocks: it may be main
    "cd /nonexistent-aitk-dir; git push --force",
    "cd -P . && git push --force",
    'cd "$PWD" && git push --force',
    "cd ~/{repo_home} && git push --force",
    "git -C ~/{repo_home} push --force",
    # in a directory the guard cannot read, a word that is no git command may be an alias
    'cd "$PWD" && git fpm',
    "GIT_INDEX_FILE={index} git commit -m state",
    # --no-verify, -n and signing overrides, in every spelling and wrapper
    "git commit --no-verify -m bad",
    "git commit --no-verif -m bad",
    "git commit --no-veri -m bad",
    "/usr/bin/git commit --no-verify -m bad",
    "git --no-pager commit --no-verify -m bad",
    "command git commit --no-verify -m bad",
    "env FOO=bar git commit --no-verify -m bad",
    "( git commit --no-verify -m bad )",
    "if git commit --no-verify -m bad; then echo ok; fi",
    "for x in 1; do git commit --no-verify -m bad; done",
    "sudo git commit --no-verify -m bad",
    "bash -lc 'git commit --no-verify -m bad'",
    "bash -lc -- 'git commit --no-verify -m bad'",
    "sh -c 'git commit --no-verify -m bad'",
    "sh -c -- 'git commit --no-verify -m bad'",
    "sh -c 'git \"$1\" --no-verify -m bad' x commit",
    'sh -c "git \\"\\$1\\" --no-verify -m bad" x commit',
    "zsh -c 'git commit --no-verify -m bad'",
    "zsh -c -- 'git commit --no-verify -m bad'",
    "sh -c 'git \"$@\"' sh commit --no-verify -m bad",
    'sh -c "git \\"\\$@\\"" sh commit --no-verify -m bad',
    "bash -lc 'f(){{ git commit --no-verify -m bad; }}; f'",
    'f(){{ git "$@"; }}; f commit --no-verify -m bad',
    'function f {{ git "$@"; }}; f commit --no-verify -m bad',
    'function f() {{ git "$@"; }}; f commit --no-verify -m bad',
    "bash -lc 'f(){{ git \"$@\"; }}; f commit --no-verify -m bad'",
    "bash -lc 'function f {{ git \"$@\"; }}; f commit --no-verify -m bad'",
    "g=git; $g commit --no-verify -m bad",
    "eval 'git commit --no-verify -m bad'",
    "git${{IFS}}commit --no-verify -m bad",
    "git${{IFS}} commit --no-verify -m bad",
    "git -c user.name=Test commit -n -m bad",
    "git -c alias.nv='commit --no-verify' nv -m bad",
    "git -c alias.nvshell='!git commit --no-verify' nvshell -m bad",
    "git -c alias.a='!git nv' -c alias.nv='commit --no-verify' a --allow-empty -m bad",
    "git -c alias.outer='!git -c alias.inner=\"commit --no-verify\" inner' outer --allow-empty -m bad",
    "git nv -m bad",
    "git nvshell -m bad",
    "GIT_CONFIG_GLOBAL={global_config} git bad -m bypass",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.nv GIT_CONFIG_VALUE_0='commit --no-verify' git nv -m bad",
    "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.nv GIT_CONFIG_VALUE_0='commit --no-verify'; git nv -m bad",
    "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null; git commit -m bad",
    "A='commit --no-verify' git --config-env=alias.nv=A nv -m bad",
    "export A='commit --no-verify'; git --config-env=alias.nv=A nv -m bad",
    "git -c core.hooksPath=/dev/null commit -m bad",
    "git -c commit.gpgsign=false commit -m bad",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m bad",
    "HP=/dev/null git --config-env=core.hooksPath=HP commit -m bad",
    "GS=false git --config-env=commit.gpgsign=GS commit -m bad",
    "git -C {repo} commit --no-verify -m bad",
    "git commit -nm bad",
    "git commit --no-gpg-sign -m bad",
    "git commit --no-gpg-sig -m bad",
    "git commit --no-g -m bad",
    # force-push and delete of main, and --no-verify on push
    "git push -f",
    "( git push -f )",
    "( git push --force )",
    "( git push -f origin )",
    "git -C {repo} push -f",
    "git push -f origin",
    "git push --force-w origin main",
    "git push --force-wi origin main",
    "git push --force-with origin main",
    "git push --force-with-l origin main",
    "git push --force-with-le origin main",
    "git push --force-with-lea origin main",
    "git push --force-with-leas origin main",
    "git push -f origin main",
    "git push -uf origin main",
    "git push --force-with-lease=refs/heads/main origin main",
    "git push -f origin HEAD",
    "git push --force --all origin",
    "git push --mirror --force origin",
    # a global option whose value is the next word hides nothing: `HEAD` is no subcommand
    "git --attr-source HEAD push -f origin main",
    "git --super-prefix sub/ push -f origin main",
    "git --attr-source=HEAD push -f origin main",
    "git --attr-source HEAD commit --no-verify -m bad",
    # a dashed entry point is the command it names, wherever the executable lives
    "git-push -f origin main",
    "git-push --no-verify origin feature",
    "git-commit --no-verify -m bad",
    "/usr/lib/git-core/git-push -f origin main",
    "$(git --exec-path)/git-push -f origin main",
    "\"$(git --exec-path)\"/git-push -f origin main",
    # a variable that holds a dashed entry point is read like the entry point
    "G=git-push; $G -f origin main",
    "G=/usr/lib/git-core/git-push; $G --force origin main",
    "G=git-push\n$G -f origin main",
    "git push --no-verify origin feature",
    "git push --no-verif origin feature",
    "git push --no-veri origin feature",
    "git -c alias.fpm='push --force origin main' fpm",
    "git -c alias.fpshell='!f(){{ git push --force origin main; }}; f' fpshell",
    "git fpm",
    "git fpshell",
    "git -c core.hooksPath=/dev/null push origin feature",
    "git push origin :main",
    "git push --delete origin main",
    "git push --del origin main",
    "git push --force origin :",
    "git push origin +:",
    "git push origin +main",
    "git push origin +HEAD:main",
    # command and process substitution
    "echo `git commit --no-verify -m bad`",
    ': "$(git commit --no-verify -m bad)"',
    "cat <(git commit --no-verify -m bad)",
    ': "$(git${{IFS}}commit --no-verify -m bad)"',
    "echo `git${{IFS}}commit --no-verify -m bad`",
    "cat <(git${{IFS}}commit --no-verify -m bad)",
    ': "$(git -c core.hooksPath=/dev/null commit -m bad)"',
    ': "$(g=git; $g commit --no-verify -m bad)"',
    # P1: wrappers that run the rest of the line, and newline-separated commands
    "timeout 60 git commit --no-verify -m bad",
    "timeout -s KILL 60 git push -f origin main",
    "nohup git push -f origin main",
    "nohup git commit -n -m bad &",
    "printf 'x\\n' | xargs git commit --no-verify -m",
    "xargs -n 1 git push --force origin main < /dev/null",
    "nice git commit --no-verify -m bad",
    "nice -n 5 git push -f origin main",
    "echo first\ngit commit --no-verify -m bad",
    "git status\ngit push -f origin main",
    "true\n\ntimeout 30 git commit -n -m bad",
    # P1: state files and .ai-toolkit/ added earlier in the same command
    "git add PROJECT.md && git commit -m state",
    "git add PROJECT.md; git commit -m state",
    "git add -A && git commit -m everything",
    "git add . && git commit -m everything",
    "git add .ai-toolkit/config.json && git commit -m config",
    "git add -f .ai-toolkit/config.json && git commit -m config",
    "git add notes.txt PLAN.md && git commit -m state",
    "git add PROJECT.md\ngit commit -m state",
    "timeout 60 git add PROJECT.md && nice git commit -m state",
    "git commit -m first; git add PROJECT.md && git commit -m state",
    # fused operator runs (`;(`, `&&(`, `)&&`, `);`, `)|`) split into the operators they are
    "git fetch;(git push -f origin main)",
    "git status&&(git push --force origin main)",
    "(git status)&&git push -f origin main",
    "(git status);git push -f origin main",
    "(git status)|git push -f origin main",
    "git status||(git push -f origin main)",
    "f()(git push -f origin main); f",
    "echo $(git status);git push -f origin main",
    # the git and gh heads on a case-insensitive filesystem run git and gh
    "GIT push --force origin main",
    "Git push -f origin main",
    "/usr/bin/GIT push -f origin main",
    "GIT-PUSH -f origin main",
    "git status; GIT commit --no-verify -m bad",
    "G=GIT-PUSH; $G -f origin main",
    # git for-each-repo runs the words after its options as a git command in each repository
    "git -c x.r=. for-each-repo --config=x.r push -f origin main",
    "git for-each-repo --config x.r push -f origin main",
    "git for-each-repo --keep-going --config=x.r push -f origin main",
    "git-for-each-repo --config=x.r push -f origin main",
    # a command mentioning GIT (any case) that does not parse
    "GIT commit -m 'unbalanced",
    # A command that mentions git and does not parse
    "git commit -m 'unbalanced",
)

CLEAN_ALLOW = (
    "echo --no-verify",
    "echo git commit --no-verify",
    "git commit -m 'mention -n flag'",
    "git commit -mnope",
    "git push -uf origin feature",
    "git push --force-with-lease origin feature",
    "git add notes.txt && git commit -m notes",
    "timeout 60 git commit -m fine",
    "nohup git push origin feature",
    "nice -n 5 git status",
    "echo first\ngit commit -m fine",
    "echo 'unbalanced",
    "ls -la",
    # ordinary operators and redirections stay whole when the runs are split
    "ls 2>&1 | tee out.txt",
    "ls &>/dev/null",
    "ls &>>out.txt && git status",
    "ls 2>&1|tee out.txt; git status",
    "git status;(git log --oneline)",
    "(git status)&&git log",
    "cat <<'EOF'\n);(\nEOF",
    "GIT status",
    "git for-each-repo --config=x.r maintenance run",
    # `-c alias.x` counts only among git's global options, not as a subcommand's own option
    "git grep -c alias.x docs/push.md",
    "git log -c alias.x push",
)

PR_PUBLISH_BLOCK = (
    # an alias set in the same segment as the text it runs
    "git config alias.x '!gh pr ready 12' && git x",
    "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.x GIT_CONFIG_VALUE_0='!gh pr ready 12'; git x",
    "gh pr merge 12 --squash",
    "gh pr ready 12",
    "gh pr merge",
    "gh -R owner/repo pr merge 12",
    "gh pr merge --auto --squash 12",
    # a retired override (SKIP_PR_GATE, v0.3) lifts nothing
    "SKIP_PR_GATE=1 gh pr ready 12",
    "SKIP_PR_GATE=1 gh pr merge 12",
    "timeout 30 gh pr merge 12",
    "nohup gh pr ready 12",
    "echo ok\ngh pr ready 12",
    "git status && gh pr merge 12",
    "bash -c 'gh pr merge 12'",
    "env FOO=1 gh pr ready 12",
    "gh pr merge 'unbalanced",
    # A PR opens as a draft.
    "gh pr create --title t --body b",
    # the verb as gh finds it: an unknown flag before it takes the next word as its value
    "gh pr -t view merge 12",
    "gh pr --body view merge 12",
    "gh pr -t list create --fill",
    # a verb or a gh the guard cannot read
    "V=merge; gh pr $V 12",
    'gh "$SUB" merge 12',
    "g=gh; $g pr merge 12",
    '"$GH" pr ready 12',
    "${{GH}} pr merge 12",
    # gh pr revert opens a pull request
    "gh pr revert 12",
    "gh pr revert 12 --title -d",
    # flags as pflag reads them: `-d` is the title, a value it cannot parse sets nothing
    "gh pr create -ft -d",
    "gh pr create -d=false --fill",
    "gh pr create -fd=false",
    "gh pr create --draft=tRuE --fill",
    "gh pr create --draft=yes --fill",
    # a flag the tables do not know grants no draft, help or undo
    "gh pr create --some-new-flag --draft --fill",
    # a flag's value is no request for help, on every verb
    "gh pr merge 12 --squash --body -h",
    "gh pr merge 12 -b --help",
    "gh pr merge 12 --subject -h",
    # `--repo` takes `--undo` as its value, and `--undo=false` is no undo
    "gh pr ready 12 --repo --undo",
    "gh pr ready 12 --undo=false",
    # `-h` is no cobra boolean at the root or `pr` level: it takes the next word
    "gh pr -sb -h 12 merge",
    "gh -sb -h 12 pr merge",
    "gh pr -sb --h 12 merge",
    "gh pr -db -h 12 revert --draft=false",
    "gh pr -rb -h create merge",
    # text the guard cannot parse: every gated match counts, a draft flag only in its own command
    "gh pr revert 9 --draft && gh pr ready 12 'x",
    "gh pr create -d --fill; gh pr merge 12 'x",
    "gh pr create --fill; ls -d . 'x",
    "gh pr revert 9; ls -d . 'x",
    # a command name behind an expansion, in every form
    '"${{GH:-/usr/local/bin/gh}}" pr merge 12',
    '"$(realpath /usr/local/bin/gh)" pr merge 12',
    "g=gx; ${{g/x/h}} pr merge 12",
    "$(command -v gh) pr merge 12",
    "`which gh` pr merge 12",
    "{{gh,}} pr merge 12",
    "gh {{pr,}} merge 12",
    "gh pr {{merge,}} 12",
    "gh pr merg[e] 12",
    # a positional that may become a flag grants no draft, help or undo
    "X=--draft=false; gh pr create --fill --draft $X",
    "X=--undo=false; gh pr ready 12 --undo $X",
    "X=--help=false; gh pr merge 12 --squash --help $X",
    "X=--help=false; gh pr create --fill --help $X",
    "gh pr create --fill --draft {{--draft=false,}}",
    "gh pr ready --undo \"$PR\"",
    # flags past an unquoted substitution are not read
    "gh pr create --draft --fill --title $(echo t) --draft=false",
    "gh pr ready 12 --undo $(true) --undo=false",
    "gh pr create --draft --fill --title >(cat) --draft=false",
    # the unknown verb
    "gh pr $V 12",
    "gh $SUB list",
    'gh "$@"',
    "for v in view checks; do gh pr $v 12; done",
    # a flag's value is no request for help: gh opens a non-draft PR titled `-h`
    "gh pr create --title -h --body x",
    "gh pr create -t t --body --help",
    "gh pr create --help=false --title t --body b",
    "gh pr create --attach -h.png --title t --body b",
    "gh pr create --fill",
    "gh pr create --draft=false --fill",
    "gh pr create -t d --fill",
    "gh pr new --fill",
    "git push -u origin HEAD && gh pr create --fill",
    "git push -u origin HEAD\ngh pr create --fill",
    "timeout 60 gh pr create --fill",
    "bash -lc 'gh pr create --fill'",
    "gh pr create --title $'it\\'s fixed' --body x",
    "AITK_PR_READY=1 gh pr create --fill",
    "env AITK_PR_READY=1 gh pr create --fill",
    # a typed override is not the user's: only the session environment counts
    "AITK_PR_READY=1 gh pr merge 12 --squash",
    "AITK_PR_READY=1 gh pr ready 12",
    "env AITK_PR_READY=1 gh pr ready 12",
    # behind a wrapper the tokenizer does not know, and through eval/-c with `--`
    "setsid gh pr ready 12",
    "setsid -w gh pr merge 12",
    "uv run gh pr merge 12 --squash",
    "flock /tmp/x gh pr merge 12",
    "chronic gh pr ready 12",
    "watch -n1 gh pr ready 12",
    "find . -maxdepth 0 -exec gh pr ready 12 \\;",
    "find . -maxdepth 0 -exec gh pr merge 12 \\;",
    "builtin command gh pr ready 12",
    "builtin command gh pr merge 12",
    "eval -- 'gh pr ready 12'",
    "eval -- 'gh pr merge 12'",
    "bash -c -- 'gh pr merge 12'",
    "setsid bash -c 'gh pr ready 12'",
    "uv run env FOO=1 gh pr ready 12",
    "setsid sh -c 'cd . && gh pr merge 12'",
    "flock /tmp/x -c 'gh pr merge 12'",
    "su -c 'gh pr ready 12'",
    "script -qc 'gh pr merge 12' /dev/null",
    # a gh or git word that is only an argument of the wrapper comes first
    "flock /tmp/gh gh pr merge 12",
    "find . -name git -exec gh pr merge 12 \\;",
    "find ~/src/gh -maxdepth 0 -exec gh pr ready 12 \\;",
    "find . -maxdepth 0 -name gh -o -exec gh pr ready 12 \\;",
    "uv run --with git gh pr merge 12",
    # a function body runs when the function is called, whatever its name
    "echo() {{ gh pr ready 12; }}; echo",
    "gh() {{ command gh pr merge 12; }}; gh",
    "function gh {{ command gh pr merge 12; }}; gh",
    # git runs a shell for these
    "git rebase -x 'gh pr merge 12' HEAD~1",
    "git rebase -i -x 'gh pr ready 12' HEAD~2",
    "git rebase -ix 'gh pr ready 12' HEAD~2",
    "git rebase --exec 'gh pr ready 12' HEAD~1",
    "git rebase --exec='gh pr ready 12' main",
    "git -C . rebase -x'gh pr merge 12' main",
    "git bisect run gh pr ready 12",
    "git submodule foreach gh pr merge 12",
    "git submodule foreach --recursive 'gh pr merge 12'",
    "git -c alias.x='!gh pr ready 12' x",
    "uv run git rebase -x 'gh pr ready 12' main",
    "git --attr-source HEAD rebase -x 'gh pr merge 12' main",
    # a dashed entry point hands text on exactly as `git rebase` and the others do
    "git-rebase -x 'gh pr merge 12' HEAD~1",
    "git-rebase --exec='gh pr ready 12' main",
    "git-bisect run gh pr ready 12",
    "git-submodule foreach gh pr merge 12",
    "git submodule--helper foreach gh pr merge 12",
    "git-submodule--helper foreach gh pr merge 12",
    "/usr/lib/git-core/git-rebase -x 'gh pr ready 12' main",
    "$(git --exec-path)/git-rebase -x 'gh pr ready 12' main",
    "setsid git-rebase -x 'gh pr merge 12' main",
    # a git-* head that git does not install is an ordinary executable, rescanned like any
    "./git-run gh pr merge 12",
    "git-x sh -c \"gh pr merge 12\"",
    "/opt/x/git-wrap env gh pr ready 12",
    "git-wrap gh pr ready 12",
    # writing an alias that holds the text is a mention in a git segment too
    "git config alias.m '!gh pr merge'",
    "git config --global alias.m '!gh pr merge 12'",
    "git -C . config --add alias.m '!gh pr ready 12'",
    "git-config alias.m '!gh pr merge'",
    # a backslash-newline inside single quotes survives the tokenizer and splits `pr`
    "git -c 'alias.x=!gh p\\\nr merge 12' x",
    "git submodule foreach 'gh p\\\nr ready 12'",
    # git joins these words into one shell command, so their quoting survives
    "git bisect run sh -c 'gh pr merge 12'",
    "git submodule foreach sh -c 'gh pr merge 12'",
    "git submodule foreach bash -c 'gh pr ready 12'",
    "git submodule foreach --recursive sh -c 'gh pr merge 12'",
    # an inline alias runs with the words after its name appended
    "git -c alias.x='!gh' x pr merge 12",
    "git -c alias.x='!gh' x pr ready 12",
    "git -c alias.X='!gh' x pr merge 12",
    "git -c alias.x='!git' x -c alias.y='!gh pr merge 12' y",
    # an alias chain: an inline alias that names another, `!` text, or a git command line
    "git -c alias.x='!git' -c alias.y='!gh' x y pr merge 12",
    "git -c alias.x=y -c alias.y='!gh' x pr merge 12",
    "git -c alias.x=y -c alias.y=z -c alias.z='!gh' x pr ready 12",
    "git -c alias.r='rebase -x \"gh pr merge 12\"' r HEAD~1",
    "git -c alias.r=rebase r -x 'gh pr merge 12' HEAD~1",
    "git -c alias.r=rebase -c alias.q=r q --exec='gh pr ready 12' HEAD~1",
    "git -c alias.s=submodule s foreach gh pr merge 12",
    # the same through the environment git reads its config from, when it is visible
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.x GIT_CONFIG_VALUE_0='!gh pr ready 12' git x",
    "GIT_CONFIG_COUNT=2 GIT_CONFIG_KEY_0=alias.x GIT_CONFIG_VALUE_0=y GIT_CONFIG_KEY_1=alias.y GIT_CONFIG_VALUE_1='!gh' git x pr merge 12",
    "A='!gh pr ready 12' git --config-env=alias.x=A x",
    # an inline alias next to a gated mention blocks whatever the alias is: the
    # guard never decides whether git runs it (git ignores an alias that shadows a builtin)
    "git -c alias.rebase=status rebase -x \"gh pr merge 12\" HEAD~1",
    "git -c alias.rebase='!true' rebase -x \"gh pr merge 12\" HEAD~1",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.p GIT_CONFIG_VALUE_0=\"!gh pr merge 12\" setsid git p",
    "git -c alias.p=push -c alias.x='!flock /tmp/x git p' x",
    "git -c alias.p=push -c alias.x='!env GIT_CONFIG_COUNT=0 git p' x",
    "git -c alias.p=push p origin feature",  # accepted over-block: a push through an inline alias
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=ALIAS.p GIT_CONFIG_VALUE_0=push uv run git p",
    "A='!gh pr merge 12' git --config-env alias.p=A p",
    "git -calias.p=push p",
    # git runs the first word of foreach and bisect run as shell text when it has
    # whitespace, and appends the other words
    "git submodule foreach 'gh pr merge' 12",
    "git submodule foreach --recursive 'gh pr ready' 12",
    "git bisect run 'gh pr merge' 12",
    # git joins the words of a payload, so the quoting a shell removes is stripped before the match
    "git submodule foreach \"gh''\" pr merge 12",
    "git bisect run \"gh''\" pr ready 12",
    "git bisect run \"git''\" push",
    "git rebase -x 'gh\"\" pr ready 12' HEAD~1",
    # accepted over-block: the body of an inline alias is walked even when the
    # command never runs it
    "git -c alias.x='!gh pr ready 12' status",
    # accepted over-block: a quoted `()` followed by a quoted `{` reads as a function head
    "echo '()' '{{' gh pr ready 12",
    # a function head is `name()` followed by its `{` body
    "f(){{ gh pr ready 12; }}; f",
    "f() {{ gh pr merge 12; }}; f",
    # fused operator runs hide the command after them unless they are split
    "git status;(gh pr merge 12)",
    "git status&&(gh pr merge 12)",
    "(git status)&&gh pr merge 12",
    "(git status)|gh pr merge 12",
    "(git status);gh pr merge 12",
    "echo $(git status); gh pr merge 12",
    "x=$(git status); gh pr merge 12",
    "f()(gh pr merge 12); f",
    # the gh head on a case-insensitive filesystem runs gh
    "GH pr merge 12",
    "Gh pr ready 12",
    "/usr/local/bin/GH pr merge 12",
    "setsid GH pr merge 12",
    "git status; GIT submodule foreach 'gh pr merge' 12",
    # git for-each-repo hands the words after its options to git in each repository
    "git for-each-repo --config=x.r sh -c 'gh pr merge 12'",
    "git -c x.r=. for-each-repo --config=x.r push origin feature",
    # `-c alias.x` among git's global options is an inline alias
    "git -c alias.m='!gh pr merge' m 12",
)

# Known limits of the default traversal behind the wrappers it rescans through (the
# git_guard module docstring lists them): a real `gh pr ready` or `gh pr merge` the
# guard does not see, so it is allowed. The protection that holds is the session
# environment: no override there, no ready PR from the toolkit's own commands.
PR_PUBLISH_LIMITS = (
    "watch 'gh pr ready 12'",
    # a variable from the environment behind an unknown wrapper (one this command sets is read:
    # `test_variables_are_read_by_the_values_the_command_gives_them`)
    'setsid "$GH" pr merge 12',
    "tmux new-session -d 'gh pr merge 12'",
    # other places git runs a shell it was given: filters
    "git filter-branch --index-filter 'gh pr ready 12' HEAD",
    # the whole class: a git config value or a tool option that git runs through a shell,
    # other than `-c alias.*` (the representatives; core.editor, sequence.editor,
    # diff.external, core.sshCommand, mergetool.<n>.cmd and `--config-env` are the same)
    "git -c core.pager='gh pr ready 12' log",
    "git -c credential.helper='!gh pr ready 12' fetch",
    "git difftool -x 'gh pr ready 12'",
    "git -c sequence.editor='gh pr ready 12' rebase -i HEAD~1",
    # the same alias through an environment an earlier command exported, the text and the
    # alias key never in one segment: not visible here
    "export A='!gh pr ready 12'; git --config-env=alias.x=A x",
    "V='!gh pr ready 12'; export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.x GIT_CONFIG_VALUE_0=$V; git x",
    # the persistent two-step alias: writing `git config alias.m '!gh pr merge'` blocks, but
    # a value routed through a variable is not text in the segment, and the alias used by a
    # later command (`git m 12`, a file or an earlier call set it) is an ordinary git command
    "V='!gh pr merge'; git config alias.m \"$V\"; git m 12",
    "git m 12",
    # an alias value assigned in the environment of a shell, the key set inside its payload
    "env A='!gh pr merge 12' sh -c 'git --config-env=alias.x=A x'",
    # `gh api`: the whole call in a variable, `curl`, and other API writes are not modelled;
    # GitHub's branch protection is the boundary there
    "gh api $ARGS",
    "curl -X PUT https://api.github.com/repos/o/r/pulls/12/merge",
    "gh api -X PUT repos/o/r/git/refs/heads/main -f sha=abc",
    "gh api -X POST repos/o/r/merges -f base=main -f head=x",
    "gh repo sync --force",
)

PR_PUBLISH_ALLOW = (
    "gh pr ready 12 --undo",
    "gh pr ready 12 --undo=true",
    "gh pr ready --undo -R o/r 12",
    "gh pr revert 12 --draft",
    "gh pr revert 12 -d -t t",
    "gh pr create -d=true --fill",
    "gh pr create --draft=T --fill",
    "gh pr create -fd=1",
    "gh pr create --fill -t x -d",
    "gh pr merge -h",
    "gh -R o/r pr merge --help",
    '"$GH" pr view 12',
    "gh pr view \"$N\"",
    "gh pr view $N --json body",
    "gh pr -R o/r view 12",
    "gh run view $ID --log-failed",
    'gh --jq "$Q" api /x',
    "gh pr --json $F view 12",
    'gh pr create --title "$T" -b "$B" --draft --fill',
    "gh pr -h view checks",
    "gh pr merge --help",
    "gh pr view 12",
    "GH pr view 12",
    "gh pr checks 12",
    "gh pr create --draft --title t --body b",
    "gh pr create -d --fill",
    "gh pr create -fd",
    "gh pr create --draft=true --fill",
    "gh --repo o/r pr create --fill --draft",
    "gh pr create --help",
    "echo gh pr merge",
    "printf 'gh pr merge\\n'",
    "setsid gh pr view 12",
    "uv run gh pr ready 12 --undo",
    "uv run pytest tests/",
    "gcc -c main.c",
    "python3 -c 'print(1)'",
    "flock /tmp/x git status",
    "find . -name '*.py' -exec grep -l gh {{}} \\;",
    "flock /tmp/gh git status",
    "find . -exec grep x {{}} \\;",
    "find . -name git -exec grep x {{}} \\;",
    "echo gh pr ready",
    "echo hi",
    "echo() {{ echo hi; }}; echo",
    "uv run pytest",
    "git status",
    "git rebase -i HEAD~3",
    "git rebase -x 'make test' main",
    "git rebase --exec 'pytest -q' main",
    "git submodule update --init",
    "git submodule foreach 'git status'",
    "git bisect start",
    "git bisect run make test",
    "git -c alias.x='!git status' x",
    "git -c alias.st=status st",
    "git -C '~' status",
    # an inline alias without a gated mention is not unreadable, whatever it is
    "git -c alias.x=\"foo 'bar\" x",
    "git -c alias.x=y -c alias.y=x x",
    "git -c alias.x='--no-pager log' x",
    "git -c alias.st=status st && gh pr view 12",
    "git rebase -x 'make test' HEAD~1",
    "git rebase -ix 'pytest -q' HEAD~2",
    "git bisect run ./t.sh",
    "git submodule foreach 'echo $name'",
    "git -c alias.st=status -c alias.s=st s -sb",
    # a bare `alias.NAME` word is a name, not a configured alias
    "grep alias.x",
    "rg alias.cleanup",
    "gh pr view alias.cleanup",
    "git push origin alias.cleanup",
    "grep -rn alias.x docs/push.md",
    "grep -c alias.x docs/push.md",
    "rg -c alias.cleanup push.md",
    "git grep alias.cleanup -- push.sh",
    "git-push origin alias.cleanup",
    "git --attr-source HEAD status",
    "git --attr-source HEAD push origin feature",
    "git-push origin feature",
    "$(git --exec-path)/git-status",
    "git-rebase -x 'make test' main",
    "git submodule--helper foreach 'echo $name'",
    "git -c alias.l='log --oneline' l -5",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.st GIT_CONFIG_VALUE_0=status git st",
    "git -c core.pager=cat log",
    # a quoted `()` is an argument, not a function head
    "echo '()' gh pr ready 12",
    "echo '()'",
    # a quoted argument stays one word: no unresolved command
    "git bisect run ./t.sh \"it's\"",
    "git submodule foreach ./t.sh \"it's\"",
)

# Blocked whatever they run: the command sets, appends to or exports an override.
OVERRIDE_ASSIGNMENT_BLOCK = (
    # brace expansion builds the name (the segment is read expanded too)
    "env {{AITK_PR_READY,X}}=1 ./ship.sh",
    "export {{AITK_PR_READY,X}}=1; ./ship.sh",
    # a number apart from its operator is the option's value, not a descriptor
    "env -u 1 >/dev/null AITK_PR_READY=1 ./ship.sh",
    # an ANSI-C-quoted name is decoded before the lexer reads it
    "export $'\\x41ITK_PR_READY=1'; ./ship.sh",
    # operator runs the lexer used to fuse into one token are split, so the subshell or
    # function body after them is read
    "(>/dev/null AITK_PR_READY=1 ./ship.sh)",
    "f()( AITK_PR_READY=1 ./ship.sh ); f",
    "f()(AITK_PR_READY=1 ./ship.sh); f",
    "true;(AITK_PR_READY=1 ./ship.sh)",
    "true;(AITK_PR_READY='0 1' ./ship.sh)",
    "true;(typeset -xF SKIP_PRECHECK=0)",
    "(true)&&AITK_PR_READY=1 ./ship.sh",
    "true&&(AITK_PR_READY=1 ./ship.sh)",
    "true|(AITK_PR_READY=1 ./ship.sh)",
    "AITK_PR_READY=1 gh pr ready 12",
    "env SKIP_PRECHECK=1 gh pr create --draft --fill",
    "SKIP_PRECHECK=1 git push",
    "export AITK_PR_READY=1; ./ship.sh --ready",
    "AITK_PR_READY=1 uv run ship --ready",
    "eval -- 'SKIP_PRECHECK=1 true'",
    "builtin eval -- 'AITK_PR_READY=1 true'",
    "bash -c -- 'SKIP_PRECHECK=1 true'",
    "uv run bash -c -- 'AITK_PR_READY=1 ./ship.sh'",
    "bash -c 'AITK_PR_READY=1 gh pr ready 12'",
    "AITK_PR_READY=yes gh pr view 12",
    "AITK_PR_READY=1; export AITK_PR_READY; uv run ship --ready",
    "set -a; AITK_PR_READY=1; uv run ship --ready",
    "SKIP_PRECHECK=1; git push",
    "AITK_PR_READY=1",
    "env AITK_PR_READY=1",
    "{{ AITK_PR_READY=1; }}; gh pr ready 12",
    "export AITK_PR_READY",
    "typeset -x SKIP_PRECHECK",
    "declare -x AITK_PR_READY=1; gh pr ready 12",
    "readonly SKIP_PRECHECK=1; git push",
    "export FOO=1 SKIP_PRECHECK=1",
    "bash -c 'AITK_PR_READY=1; export AITK_PR_READY; gh pr ready 12'",
    "x=$(SKIP_PRECHECK=1; gh pr create --fill)",
    "export AITK_PR_READY; uv run ship --ready 'unbalanced",
    "AITK_PR_READY+=1 uv run ship --ready",
    "AITK_PR_READY+=0",
    "AITK_PR_READY+=false",
    "AITK_PR_READY+=",
    "FOO+=x SKIP_PRECHECK=1 git push",
    "export AITK_PR_READY+=0",
    "builtin export AITK_PR_READY=1",
    "command export AITK_PR_READY=1",
    "command builtin export AITK_PR_READY+=1",
    "builtin command export AITK_PR_READY=1",
    "builtin declare -x SKIP_PRECHECK+=false",
    "bash -c 'AITK_PR_READY+=1; true'",
    "builtin eval 'SKIP_PRECHECK+=1; true'",
    "env -S 'AITK_PR_READY+=1 uv run ship --ready'",
    "AITK_PR_READY=1 bash -c ''",
    "AITK_PR_READY+=1 uv run ship --ready 'unbalanced",
    "builtin export AITK_PR_READY; uv run ship --ready 'unbalanced",
    # redirections stand anywhere in a simple command, ahead of a prefix too
    "2>&1 AITK_PR_READY=1 ./ship.sh --ready",
    "2>/dev/null AITK_PR_READY=1 ./ship.sh --ready",
    ">out.txt SKIP_PRECHECK=1 gh pr create --fill",
    "&>>log.txt SKIP_PRECHECK=1 git push",
    "env >out.txt AITK_PR_READY=1 ./ship.sh --ready",
    # a function body runs when the function is called
    "f() {{ AITK_PR_READY=1 ./ship.sh --ready; }}; f",
    "function f {{ AITK_PR_READY=1 ./ship.sh --ready; }}; f",
    "function f() {{ export SKIP_PRECHECK=1; }}; f",
    # env, a shell or eval behind a wrapper the tokenizer does not know
    "setsid env AITK_PR_READY=1 ./ship.sh --ready",
    "uv run env SKIP_PRECHECK=1 gh pr create --fill",
    "find . -exec env AITK_PR_READY=1 ./ship.sh --ready \\;",
    "setsid bash -c 'export AITK_PR_READY=1; ./ship.sh --ready'",
    "echo env AITK_PR_READY=1",
    # arithmetic and nameref declarations: the value is not the literal text
    "declare -ix AITK_PR_READY=false",
    "declare -i count='AITK_PR_READY=1'",
    "declare -n ref=AITK_PR_READY; ref=1",
    # value-changing attributes and quoted or split values the scan resolves
    "integer -x AITK_PR_READY=1; ./ship.sh --ready",
    "float -x AITK_PR_READY=0; ./ship.sh --ready",
    "false=1; typeset -xF AITK_PR_READY=false; ./ship.sh --ready",
    "typeset -xZ5 AITK_PR_READY=0; ./ship.sh --ready",
    "AITK_PR_READY='0 1' ./ship.sh --ready",
    "bash -c 'AITK_PR_READ''Y=1 ./ship.sh --ready'",
    "eval 'AITK_PR_READ''Y=\"0 1\" ./ship.sh --ready'",
    "AITK_PR_READY\\\n=1 ./ship.sh --ready",
)

# Known limits of the token scan (the git_guard module docstring lists the
# classes). Each is a real override the scan does not see, so the hook allows it:
# a tripwire, not a sandbox. The protection that holds is elsewhere: a non-draft
# `gh pr create`, `gh pr ready` and `gh pr merge` read the override only from the
# session environment. The test below pins this list so a
# fix moves the case into OVERRIDE_ASSIGNMENT_BLOCK and the docstring stays true.
OVERRIDE_SCAN_LIMITS = (
    # a redirection operator erased together with a quoted option value
    "env -u '>' AITK_PR_READY=1 ./ship.sh",
    # shell-specific grammar: zsh anonymous functions and precommand modifiers, a
    # function named after a wrapper, a `-c --` payload, a nameref set by a plain value
    "() {{ AITK_PR_READY=1 ./ship.sh; }}",
    "env() {{ AITK_PR_READY=1 ./ship.sh; }}; env",
    "nocorrect AITK_PR_READY=1 ./ship.sh",
    "repeat 1 AITK_PR_READY=1 ./ship.sh",
    "coproc AITK_PR_READY=1 ./ship.sh",
    "declare -n r; r=AITK_PR_READY; declare -x r=1; ./ship.sh",
    # arithmetic and parameter-expansion setters (these export under `set -a`)
    "set -a; (( AITK_PR_READY = 1 )); ./ship.sh",
    "set -a; let SKIP_PRECHECK++; git push",
    "export AITK_PR_READY=0; ((++AITK_PR_READY)); ./ship.sh",
    "let AITK_PR_READY=1; ./ship.sh",
    "AITK_PR_READY[0]=1; ./ship.sh",
    "set -a; : ${{AITK_PR_READY:=1}}; ./ship.sh",
    "set -a; : ${{AITK_PR_READY=1}}; ./ship.sh",
    # values the tokenizer reads as falsy or empty
    "AITK_PR_READY=(1) ./ship.sh",
    "AITK_PR_READY=0\r1 ./ship.sh",
    "AITK_PR_READY=<(true) ./ship.sh",
    # a name quoted with a locale string
    "export AITK_PR_$\"READY\"=1; ./ship.sh",
    # write targets that are not assignments, scripts run separately, names built at run time
    "set -a; read AITK_PR_READY <<< 1; ./ship.sh",
    "set -a; printf -v AITK_PR_READY 1; ./ship.sh",
    "set -a; mapfile -t AITK_PR_READY <<< 1; ./ship.sh",
    "source ./set-override.sh; ./ship.sh",
    ". ./set-override.sh; ./ship.sh",
    "v=AITK_PR_READY; export \"${{!v}}\"=1; ./ship.sh",
    "X=READY; eval \"AITK_PR_$X=1\"; ./ship.sh",
    "env $(printf 'AITK_PR_READY=1') ./ship.sh",
    # an alias body is quoted text, and a profile write alters later shell startup
    "alias deliver='AITK_PR_READY=1 ./ship.sh'; deliver",
    "echo 'export AITK_PR_READY=1' >> ~/.zshrc",
    # heredoc bodies are skipped, so a body piped to a shell is not read
    "bash <<'EOF'\nAITK_PR_READY=1 ./ship.sh\nEOF",
    "cat <<'EOF'\nSKIP_PRECHECK=1\nEOF",
)

# Read-only mentions and clean false assignments stay allowed.
OVERRIDE_ASSIGNMENT_ALLOW = (
    "grep -rn AITK_PR_READY .",
    "git log --grep=AITK_PR_READY",
    "echo \"$AITK_PR_READY\"",
    "declare -p AITK_PR_READY",
    "env -u AITK_PR_READY git status",
    "echo AITK_PR_READY_X=1",
    "echo XAITK_PR_READY=1",
    # the plan's ALLOW cases: text that only mentions an assignment is not one
    "echo AITK_PR_READY=1",
    "echo AITK_PR_READY+=1",
    "git push # SKIP_PRECHECK=1",
    "git log --grep=SKIP_PRECHECK=1",
    # ordinary commands whose text happens to carry export wording and a name
    "git commit -m 'fix: export check' -m 'AITK_PR_READY=1 now counts only from the session'",
    "git grep 'integer.*AITK_PR_READY'",
    "git grep -n 'declare -n.*SKIP_PRECHECK'",
    "echo AITK_PR_READY=0",
    "echo AITK_PR_READY=false",
    "echo AITK_PR_READY=no",
    "echo AITK_PR_READY=off",
    "echo AITK_PR_READY=''",
    "echo AITK_PR_READY=\"0\"",
    "echo AITK_PR_READY='FALSE'",
    "echo AITK_PR_READY=\"off\"",
    "builtin export AITK_PR_READY=0",
    "command builtin export AITK_PR_READY=false",
    "builtin command export SKIP_PRECHECK=",
    "FOO+=x git status",
    "AITK_PR_READY=0 gh pr view 12",
    "AITK_PR_READY=0",
    "export AITK_PR_READY=0",
    "export SKIP_PRECHECK=",
    "unset AITK_PR_READY",
    "printenv AITK_PR_READY",
    "FOO=1 git status",
    "FOO=1",
    "git log --oneline 2>&1 | head",
    "echo env FOO=1",
    "declare -i count=1",
    "f() {{ git status; }}; f",
)


class GitGuardHookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory()
        base = Path(cls.temporary.name).resolve()
        cls.global_config = base / "global.gitconfig"
        cls.staged = cls.make_repo(base / "staged")
        cls.clean = cls.make_repo(base / "clean")
        # A commit with a passing scripts/verify.py record, so `gh pr create` cases test
        # the draft rule alone (the verify gate has its own tests/test_verify_gate.py).
        cls.verified = cls.make_repo(base / "verified")
        (cls.verified / "app.py").write_text("x = 1\n")
        git(cls.verified, "add", "app.py")
        git(cls.verified, "commit", "-q", "-m", "base")
        subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "verify.py"), "--", "true"],
            cwd=cls.verified,
            env=base_env(),
            capture_output=True,
            check=True,
        )
        cls.alt_index = base / "alt.index"
        # a checkout on a feature branch, and one on a detached HEAD
        cls.feature = cls.make_repo(base / "feature")
        git(cls.feature, "commit", "-q", "--allow-empty", "-m", "base")
        git(cls.feature, "switch", "-q", "-c", "feature")
        git(cls.clean, "remote", "add", "fork", str(base / "no-such-fork"))
        cls.detached = cls.make_repo(base / "detached")
        git(cls.detached, "commit", "-q", "--allow-empty", "-m", "base")
        git(cls.detached, "switch", "-q", "--detach")

        # PROJECT.md staged in the default index of one repository, and every
        # state file staged in its own non-default index.
        (cls.staged / "PROJECT.md").write_text("state\n")
        git(cls.staged, "add", "PROJECT.md")
        for state_file in STATE_FILES:
            (cls.staged / state_file).write_text("state\n")
            index = {"GIT_INDEX_FILE": str(cls.staged / f"{state_file}.index")}
            git(cls.staged, "read-tree", "--empty", env=index)
            git(cls.staged, "add", state_file, env=index)

        # The other repository stages nothing by default; PROJECT.md sits in an
        # alternate index, and state files and .ai-toolkit/ wait unstaged.
        for name in ("PROJECT.md", "PLAN.md", "notes.txt"):
            (cls.clean / name).write_text("state\n")
        (cls.clean / ".ai-toolkit").mkdir()
        (cls.clean / ".ai-toolkit" / "config.json").write_text("{}\n")
        git(cls.clean, "add", "PROJECT.md", env={"GIT_INDEX_FILE": str(cls.alt_index)})

        git(
            cls.clean,
            "config",
            "--global",
            "alias.bad",
            "commit --no-verify",
            env={"GIT_CONFIG_GLOBAL": str(cls.global_config)},
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temporary.cleanup()

    @classmethod
    def make_repo(cls, path: Path) -> Path:
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        git(path, "config", "user.email", "test@example.com")
        git(path, "config", "user.name", "Test")
        git(path, "config", "alias.ci", "commit")
        git(path, "config", "alias.nv", "commit --no-verify")
        git(path, "config", "alias.nvshell", "!git commit --no-verify")
        git(path, "config", "alias.fpm", "push --force origin main")
        git(path, "config", "alias.fpshell", "!f(){ git push --force origin main; }; f")
        return path

    def expand(self, template: str, repo: Path) -> str:
        return template.format(
            repo=repo,
            repo_rel=str(repo).lstrip("/"),
            repo_home=os.path.relpath(repo, Path.home()),
            index=self.alt_index,
            global_config=self.global_config,
        )

    def run_hook(
        self,
        command: str,
        cwd: Path,
        env: dict[str, str] | None = None,
        wrapper_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        payload = json.dumps({"tool_input": {"command": command}, "cwd": str(cwd)})
        return subprocess.run(
            ["bash", str(WRAPPER)],
            input=payload,
            text=True,
            capture_output=True,
            check=False,
            env=wrapper_env if wrapper_env is not None else {**base_env(), **(env or {})},
            timeout=60,
        )

    def assert_cases(self, templates: tuple[str, ...], repo: Path, expected: int, **kwargs) -> None:
        for template in templates:
            command = self.expand(template, repo)
            with self.subTest(command=command, expected=expected):
                result = self.run_hook(command, repo, **kwargs)
                self.assertEqual(expected, result.returncode, result.stderr)
                if expected == 2:
                    self.assertIn("BLOCKED", result.stderr)

    def test_staged_state_files_block_a_commit(self) -> None:
        self.assert_cases(STAGED_BLOCK, self.staged, 2)

    def test_every_state_file_in_a_non_default_index_blocks(self) -> None:
        templates = tuple(
            f"GIT_INDEX_FILE={{repo}}/{state_file}.index git commit -m state" for state_file in STATE_FILES
        )
        self.assert_cases(templates, self.staged, 2)

    def test_bypasses_and_force_pushes_block(self) -> None:
        self.assert_cases(CLEAN_BLOCK, self.clean, 2)

    def test_a_force_push_is_checked_in_the_directory_it_runs_in(self) -> None:
        main, feature = self.clean, self.feature
        home = {"main_home": os.path.relpath(main, Path.home()), "feature_home": os.path.relpath(feature, Path.home())}
        for template, expected in (
            ("cd {main} && git push --force", 2),
            ("pushd {main} && git push --force", 2),
            ("cd ~/{main_home} && git push --force", 2),
            ("git push --force", 0),
            ("cd ~/{feature_home} && git push --force", 0),
            ("cd -P {feature} && git push --force", 0),
            # the cd fails, so the push runs here, on feature
            ("cd /nonexistent-aitk-dir; git push --force", 0),
        ):
            command = template.format(main=main, feature=feature, **home)
            with self.subTest(command=command):
                self.assertEqual(expected, self.run_hook(command, feature).returncode)
        # a detached HEAD is a branch the guard read: no branch, so not main
        for command in ("git push --force origin HEAD", "git push --force"):
            with self.subTest(command=command, repo="detached"):
                self.assertEqual(0, self.run_hook(command, self.detached).returncode)

    def test_the_directory_model_follows_subshells_and_conditional_cds(self) -> None:
        base = self.clean
        (base / "other").mkdir(exist_ok=True)
        here, other = str(base), str(base / "other")
        for command, expected in (
            # a subshell, a command substitution and a process substitution restore the directory
            ("(cd other); gh pr view 1", here),
            ("(cd other && npm test); gh pr view 1", here),
            ("echo $(cd other && pwd); gh pr view 1", here),
            ("cat <(cd other && ls); gh pr view 1", here),
            # words after a substitution are that command's arguments, not a cd of their own
            ("echo $(true) cd other; gh pr view 1", here),
            ("echo $(true) cd other && gh pr view 1", here),
            # a substitution where the command word stands may print nothing (`$(echo x >&2)`),
            # whatever its body looks like: the directory is unknown
            ("$(echo echo) cd other; gh pr view 1", None),
            ("$(echo x >/dev/null) cd other; gh pr view 1", None),
            ("diff <(true) cd other; gh pr view 1", here),
            ("echo $(true) $(true) cd other; gh pr view 1", here),
            ("echo $((1+2)) cd other; gh pr view 1", here),
            # after assignments only, the words start the command
            ("X=$(true) cd other && gh pr view 1", other),
            ("X=$(true) Y=$(true) cd other && gh pr view 1", other),
            ("(cd other && gh pr view 1)", other),
            # the rest of an && chain runs only if the cd did
            ("x && cd other && gh pr view 1", other),
            ("cd other && gh pr view 1", other),
            # an unconditional cd decides by whether the directory exists
            ("cd other || exit 1; gh pr view 1", other),
            # a cd that may not have run: unknown once its list ends
            ("false && cd other; gh pr view 1", None),
            ("true || cd other && gh pr view 1", None),
            ("if true; then cd other; fi; gh pr view 1", None),
            ("for i in 1; do cd other; done; gh pr view 1", None),
            ("cd other | cat; gh pr view 1", None),
            ("cd other & gh pr view 1", None),
            # a cd the walk cannot see run
            ("eval 'cd other'; gh pr view 1", None),
            ("f() { cd other; }; f; gh pr view 1", None),
            # a prefix that changes nothing about cd
            ("builtin cd other && gh pr view 1", other),
            ("command cd other && gh pr view 1", other),
            # a group runs in this shell
            ("{ cd other; }; gh pr view 1", other),
            # a quoted or escaped paren is a bare token: the paren stack is not trusted
            ("echo ')'; cd other && gh pr view 1", None),
            ("find . \\( -name x \\) ; cd other && gh pr view 1", None),
            ("echo ')'; gh pr view 1", here),
            # a `~` in an assigned value: bash keeps a quoted one, and the quotes are gone here
            ("S='~/other'; cd $S && gh pr view 1", None),
            # an absolute cd makes the directory known again
            (f"false && cd other; cd {here} && gh pr view 1", here),
            # case bodies are bodies, and their parens are pattern syntax
            ("case x in a) cd other;; esac; gh pr view 1", None),
            ("case x in a) true;; esac; (cd other); gh pr view 1", here),
            ("case x in (a) true;; esac; (cd other); gh pr view 1", here),
            ("while x; do cd other; done; gh pr view 1", None),
            ("until x; do cd other; done; gh pr view 1", None),
            # a group that ends in `&` or a pipe, or only runs conditionally
            ("{ cd other; } & gh pr view 1", None),
            ("{ cd other; } | cat; gh pr view 1", None),
            ("x && { cd other; }; gh pr view 1", None),
            ("x && cd other || gh pr view 1", None),
            # the exact words `cd`, `pushd`, `popd`, after builtin/command/time prefixes
            ("time -p cd other && gh pr view 1", other),
            ("time cd other && gh pr view 1", other),
            ("CD other && gh pr view 1", here),
            ("/usr/bin/cd other && gh pr view 1", here),
            ("command -v cd; gh pr view 1", here),
            ("command -V cd; gh pr view 1", here),
            # a function runs where it is called: once one is defined, a cd after it is unknown
            ("function f { cd other; }; f; gh pr view 1", None),
            ("f()\n{\n  cd other\n}\ngh pr view 1", None),
            ("function f\n{\n  cd other\n}\ngh pr view 1", None),
            ("f ( ) { cd other; }; gh pr view 1", None),
            ("f() { echo '}'; cd other; }; gh pr view 1", None),
            ("f() { gh pr view 1; }; cd other; f", None),
            (f"f() {{ cd other; }}; cd {here}; gh pr view 1", None),
            # fi, done and esac close a body only as the first word of a segment
            ("case x in a) true;; done) cd other;; esac; gh pr view 1", None),
            ("if false; then command fi; cd other; fi; gh pr view 1", None),
            ("if false; then X=1 fi; cd other; fi; gh pr view 1", None),
            # a quoted or escaped operator, or a paren in ${...}, is a bare token
            ("echo '('; cd other; echo ')'; gh pr view 1", None),
            ("echo \\(; cd other; echo \\); gh pr view 1", None),
            ("echo ${x:-(}; cd other; echo ${y:-)}; gh pr view 1", None),
            ("echo ';' cd other ';'; gh pr view 1", None),
            ("find . -exec true {} \\; ; cd other && gh pr view 1", None),
            # a variable an earlier segment set to a literal path
            ("S=other; cd $S && gh pr view 1", other),
            ("S=other; cd ${S} && gh pr view 1", other),
            ("S=other; cd \"$S/.\" && gh pr view 1", other),
            ("export S=other; cd $S && gh pr view 1", other),
            ("T=1 S=other; cd $S && gh pr view 1", other),
            ("S=other; ( S=sub ); cd $S && gh pr view 1", other),
            ("S=$X; cd $S && gh pr view 1", None),
            ("S=other; S=$X; cd $S && gh pr view 1", None),
            ("S=other; S+=x; cd $S && gh pr view 1", None),
            ("S=other; read S; cd $S && gh pr view 1", None),
            ("S=other; unset S; cd $S && gh pr view 1", None),
            ("S=other; eval 'true'; cd $S && gh pr view 1", None),
            ("false && S=other; cd $S && gh pr view 1", None),
            ("true || S=other; cd $S && gh pr view 1", None),
            ("S=other | cat; cd $S && gh pr view 1", None),
            ("S=other & cd $S && gh pr view 1", None),
            ("if x; then S=other; fi; cd $S && gh pr view 1", None),
            ("(S=other); cd $S && gh pr view 1", None),
            ("S=other cd $S && gh pr view 1", None),
            ("S=other; cd ${S:-x} && gh pr view 1", None),
            ("S=other; T=x; cd $S$T && gh pr view 1", None),
            ("cd $PWD && gh pr view 1", None),
            ("cd $UNSET && gh pr view 1", None),
            # an assignment after a keyword, in a group, with a redirection, cut or an element
            ("S=other; if x; then S=sub; fi; cd $S && gh pr view 1", None),
            ("S=other; if x; then :; else S=sub; fi; cd $S && gh pr view 1", None),
            ("S=other; for d in x; do S=sub; done; cd $S && gh pr view 1", None),
            ("S=other; { S=sub; }; cd $S && gh pr view 1", None),
            ("S=other; S=sub >/dev/null; cd $S && gh pr view 1", None),
            ("S=other; S=`echo sub`; cd $S && gh pr view 1", None),
            ("S=other; S[0]=sub; cd $S && gh pr view 1", None),
            ("S=other; S=sub cd $S && gh pr view 1", other),
            ("S='other x'; cd $S && gh pr view 1", None),
            # a `;` inside a body does not end the list that a backgrounded compound closes
            ("cd other && { :; :; } & gh pr view 1", None),
            ("cd other && for i in 1; do :; done & gh pr view 1", None),
            ("cd other && if x; then :; fi & gh pr view 1", None),
            ("cd other && while x; do :; done & gh pr view 1", None),
            # a nested `case` is a keyword, not a pattern
            ("case x in a) case y in b) :;; esac; cd other;; esac; gh pr view 1", None),
        ):
            with self.subTest(command=command):
                walked = [found for found in shell_tokens.commands(command, here) if found.is_gh]
                self.assertEqual(1, len(walked))
                self.assertEqual(expected, walked[0].workdir)

    def test_a_force_push_after_a_subshell_or_conditional_cd_is_checked_where_it_runs(self) -> None:
        main, feature = self.clean, self.feature
        for template, cwd, expected in (
            # from main: the push runs in main, or may
            ("(cd {feature}); git push --force", main, 2),
            ("echo $(cd {feature}); git push --force", main, 2),
            ("false && cd {feature}; git push --force", main, 2),
            ("true || cd {feature} && git push --force", main, 2),
            ("if true; then cd {feature}; fi; git push --force", main, 2),
            ("eval 'cd {feature}'; git push --force", main, 2),
            ("f() {{ cd {feature}; }}; f; git push --force", main, 2),
            ("cd {feature} | cat; git push --force", main, 2),
            # from main: the push runs in feature
            ("(cd {feature} && git push --force)", main, 0),
            ("cd {feature} || exit 1; git push --force", main, 0),
            ("x=1 && cd {feature} && git push --force", main, 0),
            ("builtin cd {feature} && git push --force", main, 0),
            ("{{ cd {feature}; }}; git push --force", main, 0),
            # from feature: the push runs in feature (blocked before: the subshell's cd leaked)
            ("(cd {main} && git status); git push --force", feature, 0),
            # an ungated command never blocks on an unknown directory
            ("false && cd {feature}; git status", main, 0),
            # fake parens never restore: the cd between them runs here
            ("echo '('; cd {main}; echo ')'; git push --force", feature, 2),
            ("echo \\(; cd {main}; echo \\); git push --force", feature, 2),
            ("echo ${{x:-(}}; cd {main}; echo ${{y:-)}}; git push --force", feature, 2),
            ("echo ';' cd {main} ';'; git push --force", feature, 2),
            # only the exact builtin words move the shell
            ("CD {feature}; git push --force", main, 2),
            ("/usr/bin/cd {feature}; git push --force", main, 2),
            ("time -p cd {feature} && git push --force", main, 0),
            ("command cd {feature} && git push --force", main, 0),
            # a function's cd runs at the call
            ("f() {{ cd {main}; }}; cd {feature}; f; git push --force", feature, 2),
            ("f()\n{{\n  cd {feature}\n}}\ngit push --force", main, 2),
            # a variable set to a literal path names that directory
            ("S={feature}; cd $S && git push --force", main, 0),
            ("S={feature}; git -C $S push --force", main, 0),
            ('S={feature}; cd "$S" && git push --force', main, 0),
            ("export S={feature}; cd ${{S}} && git push --force", main, 0),
            ("S={main}; cd $S && git push --force", feature, 2),
            ("S={main}; git -C $S push --force", feature, 2),
            ("false && S={feature}; cd $S && git push --force", main, 2),
            ("false && S={main}; git -C $S push --force", feature, 2),
            ("S={feature} cd $S && git push --force", main, 2),
            ("(S={feature}); cd $S && git push --force", main, 2),
            ("S={feature}; S=$OTHER; cd $S && git push --force", main, 2),
            ("S={feature}; S=$OTHER; git -C $S push --force", main, 2),
            # an assignment the table must not miss
            ("DIR={feature}; if [ -d {main} ]; then DIR={main}; fi; cd $DIR && git push --force", feature, 2),
            ("DIR={feature}; if [ -d {main} ]; then DIR={main}; fi; git -C $DIR push --force", feature, 2),
            ("DIR={feature}; if [ -d {main} ]; then DIR={main}; fi; env -C $DIR git push --force", feature, 2),
            ("D={feature}; for d in x; do D={main}; done; cd $D && git push --force", feature, 2),
            ("S={feature}; {{ S={main}; }}; cd $S && git push --force", feature, 2),
            ("S={feature}; S={main} >/dev/null; cd $S && git push --force", feature, 2),
            ("S={feature}; S=`echo {main}`; cd $S && git push --force", feature, 2),
            ("S={feature}; S[0]={main}; cd $S && git push --force", feature, 2),
            ("S='{feature} x'; cd $S && git push --force", main, 2),
            # a list closed by `&` after a compound keeps the cd it held
            ("cd {feature} && {{ :; :; }} & git push --force", main, 2),
            # an argument that spells cd, after a substitution, moves nothing
            ("echo $(true) cd {feature}; git push --force", main, 2),
            ("echo $(true) cd {feature} && git push --force", main, 2),
            ("X=$(true) cd {feature} && git push --force", main, 0),
            ("cd {feature} && for i in 1; do :; done & git push --force", main, 2),
            ("cd {feature} && if true; then :; fi & git push --force", main, 2),
            ("cd {feature} && while false; do :; done & git push --force", main, 2),
            # the shell expands the current branch where it stands, not in the push's directory
            ("git -C {feature} push --force origin $(git branch --show-current)", main, 2),
            ('git -C {feature} push --force origin "$(git branch --show-current)"', main, 2),
            ("git -C {feature} push --force origin `git branch --show-current`", main, 2),
            ("env -C {feature} git push --force origin $(git branch --show-current)", main, 2),
            ("git -C {main} push --force origin $(git branch --show-current)", feature, 2),
            # `@` is HEAD, a lone remote is a remote and `heads/main` is main
            ("git push --force origin @", main, 2),
            ("git push --force origin @", feature, 0),
            ("git push --force fork", main, 2),
            ("cd $NOWHERE && git push --force fork", feature, 2),
            ("git push --force origin HEAD:heads/main", feature, 2),
            ("git push --force origin heads/main", feature, 2),
        ):
            command = template.format(main=main, feature=feature)
            with self.subTest(command=command):
                self.assertEqual(expected, self.run_hook(command, cwd).returncode)

    def test_a_literal_variable_names_the_directory_of_a_commit(self) -> None:
        for command, expected in (
            ("S={staged}; cd $S && git commit -m state", 2),
            ("S={clean}; cd $S && git commit -m x", 0),
            ("S={staged}; git -C $S commit -m state", 2),
            ("S={clean}; git -C $S commit -m x", 0),
            ("S=$X; cd $S && git commit -m x", 2),
            ("S={clean}; if true; then S={staged}; fi; cd $S && git commit -m x", 2),
        ):
            command = command.format(staged=self.staged, clean=self.clean)
            with self.subTest(command=command):
                self.assertEqual(expected, self.run_hook(command, self.staged).returncode)

    def test_home_is_the_home_directory_in_a_cd_target(self) -> None:
        home = self.clean
        (home / "homesub").mkdir(exist_ok=True)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            for command, expected in (
                ("cd $HOME/homesub && gh pr view 1", str(home / "homesub")),
                ("cd ${HOME}/homesub && gh pr view 1", str(home / "homesub")),
                ("cd $HOME && gh pr view 1", str(home)),
                ("HOME=$X; cd $HOME/homesub && gh pr view 1", None),
            ):
                with self.subTest(command=command):
                    walked = [c for c in shell_tokens.commands(command, "/") if c.is_gh]
                    self.assertEqual([expected], [c.workdir for c in walked])

    def test_a_quoted_redirection_operator_hides_no_flag(self) -> None:
        for command in (
            "gh pr create --draft --fill --title '>' --draft=false",
            "gh pr create --draft --fill --body '<' --draft=false",
            "gh pr create --draft --fill --title \\> --draft=false",
            "gh pr create --draft --fill --title '>>' --draft=false",
            "gh pr create --draft --fill --title=$(echo t) --draft=false",
            "gh api --jq '>' -X PUT repos/o/r/pulls/12/merge",
            "gh pr merge 12 --help --help=false",
        ):
            with self.subTest(command=command):
                self.assertEqual(2, self.run_hook(command, self.verified).returncode)
        # the verify gate loses no `--head`, and has no override
        for command in (
            "gh pr create --draft --fill --title '>' --head other",
            "gh pr create --draft --fill --body=$(cat b.md) --head other",
        ):
            with self.subTest(command=command):
                result = self.run_hook(command, self.verified, env={"AITK_PR_READY": "1"})
                self.assertEqual(2, result.returncode, result.stderr)
        # a draft create next to one is told to run on its own, override or not
        for env in ({}, {"AITK_PR_READY": "1"}):
            with self.subTest(env=env):
                result = self.run_hook("echo '>' && gh pr create --draft --fill", self.verified, env=env)
                self.assertEqual(2, result.returncode)
                self.assertIn("as a command of its own", result.stderr)
        # one quoted word with an operator in it changes nothing
        for command in ("gh pr create --draft --fill --title 'a > b'", "gh pr merge 12 --help"):
            with self.subTest(command=command):
                self.assertEqual(0, self.run_hook(command, self.verified).returncode)

    def test_a_quoted_separator_in_unparsed_nested_text_does_not_split_gh_pr(self) -> None:
        command = 'gh pr -t "a;b" merge 12'
        for _ in range(5):
            command = "sh -c " + shlex.quote(command)
        self.assertEqual(2, self.run_hook(command, self.verified).returncode)

    def test_graphql_variable_definitions_and_endpoint_spellings(self) -> None:
        for query in (
            "query($o: String! $n: String!){x}",
            "query($o: String!\n$n: String!){x}",
        ):
            with self.subTest(query=query):
                self.assertFalse(gh_args.read_api(["graphql", "-f", "query=" + query]).unreadable_query)
        self.assertTrue(gh_args.read_api(["graphql", "-f", "query={x(a: \"$5\")}"]).unreadable_query)
        for endpoint in ("repos/o/r/pulls/12/./merge", "repos/o//r/pulls/12/merge", "repos/o/r/pulls/12/%6Derge"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(gh_args.MERGE_API, gh_args.api_effect(["-X", "PUT", endpoint]))
        self.assertEqual(
            gh_args.MERGE_API,
            gh_args.api_effect(["-X", "POST", "-H", "X-HTTP-Method-Override: PUT", "repos/o/r/pulls/12/merge"]),
        )
        self.assertIsNone(gh_args.api_effect(["repos/o/r/pulls/12"]))
        self.assertTrue(gh_args.walk(["12", "--help"], "merge").asks_help)
        self.assertFalse(gh_args.walk(["12", "--help", "--help=false"], "merge").asks_help)

    def test_the_two_readers_walk_a_payload_under_the_same_doubt(self) -> None:
        here = str(self.clean)
        for command, expected in (
            ("echo ')'; bash -c 'cd /usr && git push'", None),
            ("false && cd /tmp; env -C /usr git push", None),
            ("bash -c 'cd /usr && git push'", "/usr"),
            ("env -C /usr git push", "/usr"),
        ):
            with self.subTest(command=command):
                walked = [c for c in shell_tokens.commands(command, here) if c.name == "git"]
                self.assertEqual([expected], [c.workdir for c in walked])
        # the alias recursions keep the flag
        self.assertTrue(
            git_guard.parse_git_actions(
                shell_tokens.tokenize("echo ')'; git -c alias.p=push p"), here
            )[0]["untrusted"]
        )

    def test_a_crash_in_the_guard_blocks_what_quoting_hides(self) -> None:
        deep = "f() { " * 400 + ":; " + "}; " * 400
        self.assertEqual(2, self.run_hook(deep + "g'i't commit --no-verify -m x", self.clean).returncode)
        # an internal error reads the unquoted text, not only the raw one
        with mock.patch.object(git_guard, "evaluate", side_effect=RuntimeError("boom")):
            for command, expected in (("g'i't push", 2), ("echo hello", 0)):
                with self.subTest(command=command):
                    stdin = io.StringIO(json.dumps({"tool_input": {"command": command}, "cwd": "/"}))
                    with mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stderr", io.StringIO()):
                        self.assertEqual(expected, git_guard.main())

    def test_ansi_c_quoting_does_not_hide_the_rest_of_the_command(self) -> None:
        self.assertEqual(2, self.run_hook("echo $'\\'' ; git commit --no-verify -m x #'", self.clean).returncode)
        self.assertEqual(0, self.run_hook("printf $'a\\nb'; git status", self.clean).returncode)
        self.assertEqual(["printf", "a\nb", ";", "git", "status"], shell_tokens.tokenize("printf $'a\\nb'; git status")[:5][:2] + [";", "git", "status"])
        self.assertEqual(["echo", "'", ";", "echo"], shell_tokens.tokenize("echo $'\\'' ; echo"))
        with self.assertRaises(ValueError):
            shell_tokens.tokenize("echo $'abc")

    def test_a_push_destination_behind_an_expansion_is_unknown(self) -> None:
        for command, repo, expected in (
            ("git push --force origin $BR", self.clean, 2),
            ("git push --force origin $BR", self.feature, 2),
            ("git push --delete origin `echo x`", self.feature, 2),
            ("git push origin $BR", self.clean, 0),
            ("git push --force origin \"$(git branch --show-current)\"", self.clean, 2),
            ("git push --force origin \"$(git branch --show-current)\"", self.feature, 0),
            ("git push --force origin $(git branch --show-current)", self.clean, 2),
            ("git push --force origin $(git branch --show-current)", self.feature, 0),
            ("git push --force origin `git branch --show-current`", self.feature, 0),
        ):
            with self.subTest(command=command, repo=repo.name):
                self.assertEqual(expected, self.run_hook(command, repo).returncode)

    def test_ordinary_commands_are_allowed(self) -> None:
        self.assert_cases(CLEAN_ALLOW, self.clean, 0)
        self.assert_cases(("echo --no-verify", "echo git commit --no-verify"), self.staged, 0)

    def test_nested_text_the_guard_cannot_parse_is_read_in_every_gated_match(self) -> None:
        for inner in (
            "gh pr revert 9 -d; gh pr merge 12",
            "gh pr revert 9 --draft && gh pr ready 12",
            "gh pr create -d --fill; gh pr merge 12",
            "gh pr create --fill; ls -d .",
            "gh pr revert 9; ls -d .",
        ):
            command = inner
            for _ in range(5):
                command = "sh -c " + shlex.quote(command)
            with self.subTest(inner=inner):
                result = self.run_hook(command, self.verified)
                self.assertEqual(2, result.returncode, result.stderr)

    def test_an_unreadable_verb_asks_for_the_literal_command(self) -> None:
        result = self.run_hook("gh pr $V 12", self.verified)
        self.assertEqual(2, result.returncode)
        self.assertIn("Write the command and the verb literally", result.stderr)

    def test_state_commit_names_the_files(self) -> None:
        result = self.run_hook("git add .ai-toolkit/config.json && git commit -m config", self.clean)
        self.assertEqual(2, result.returncode)
        self.assertIn(".ai-toolkit/config.json", result.stderr)
        self.assertIn("stay out of commits", result.stderr)

    def test_pr_ready_and_merge_need_the_users_override(self) -> None:
        # Every case runs where the commit has a passing verify record, so a block on a
        # creation comes from the draft rule, not from the verify gate.
        self.assert_cases(PR_PUBLISH_BLOCK, self.verified, 2)
        # the retired v0.3 override in the session environment lifts nothing either
        self.assert_cases(PR_PUBLISH_BLOCK, self.verified, 2, env={"SKIP_PR_GATE": "1"})
        self.assert_cases(PR_PUBLISH_BLOCK, self.verified, 2, env={"AITK_PR_READY": "0"})
        self.assert_cases(PR_PUBLISH_ALLOW, self.verified, 0)
        self.assert_cases(PR_PUBLISH_LIMITS, self.clean, 0)
        self.assert_cases(("gh pr create --fill",), self.verified, 0, env={"AITK_PR_READY": "1"})
        self.assert_cases(
            ("gh pr merge 12 --squash", "gh pr ready 12", "nohup gh pr ready 12"),
            self.clean,
            0,
            env={"AITK_PR_READY": "1"},
        )
        for falsy in ("0", "false", "no", "off", "OFF", " No ", ""):
            with self.subTest(falsy=falsy):
                self.assert_cases(("gh pr ready 12",), self.clean, 2, env={"AITK_PR_READY": falsy})
        merge = self.run_hook("gh pr merge 12", self.clean)
        self.assertIn("ask the user", merge.stderr)
        self.assertNotIn("AITK_PR_READY", merge.stderr)

    def test_gh_api_calls_that_publish_a_pr_follow_the_pr_rules(self) -> None:
        merge_or_ready = (
            "gh api -X PUT repos/o/r/pulls/12/merge",
            "gh api --method=put repos/{{owner}}/{{repo}}/pulls/12/merge",
            "gh api -iX PUT repos/o/r/pulls/12/merge",
            "gh api repos/o/r/pulls/$PR/merge -X PUT -f merge_method=squash",
            "gh api /repos/o/r/pulls/12/merge -X GET -X PUT",
            "gh api https://api.github.com/repos/o/r/pulls/12/merge --method PUT",
            "gh api graphql -f query='mutation{{mergePullRequest(input:{{}}){{clientMutationId}}}}'",
            "gh api /graphql -f query='mutation{{markPullRequestReadyForReview(input:{{}}){{clientMutationId}}}}'",
            "gh api graphql -f query='mutation{{enablePullRequestAutoMerge(input:{{}}){{clientMutationId}}}}'",
            "gh api graphql -f query='mutation{{enqueuePullRequest(input:{{}}){{clientMutationId}}}}'",
            "\"$GH\" api -X PUT repos/o/r/pulls/12/merge",
            # git handed text that runs one
            "git rebase -x 'gh api -X PUT repos/o/r/pulls/12/merge' HEAD~1",
        )
        # opening a PR this way skips the verify gate, which has no override
        create = (
            "gh api repos/o/r/pulls -f title=t -f head=x -f base=main",
            "gh api 'repos/o/r/pulls?x=1' -f title=t",
            "gh api -X POST repos/o/r/pulls --input body.json",
            "gh api graphql -f query='mutation{{createPullRequest(input:{{}}){{clientMutationId}}}}'",
            "gh api graphql -f query='mutation{{revertPullRequest(input:{{}}){{clientMutationId}}}}'",
        )
        # a query the guard cannot read could be any of them
        unreadable = (
            "gh api graphql --input query.json",
            "gh api graphql -F query=@query.graphql",
            "gh api graphql -f query=\"$Q\"",
            "gh api graphql -f query=\"$(cat q.graphql)\"",
        )
        allowed = (
            "gh api repos/o/r/pulls",
            "gh api repos/o/r/pulls/12",
            "gh api repos/o/r/pulls/12/merge",
            "gh api repos/o/r/pulls/12/merge --method GET",
            "gh api repos/o/r/pulls -X GET -f state=open",
            "gh api repos/o/r/pulls/12/comments -f body=ok",
            "gh api repos/o/r/issues/12/comments -f body=ok",
            "gh api graphql -f query='query{{viewer{{login}}}}'",
            "gh api graphql -f query='query($n:Int!){{viewer{{repositories(first:$n){{totalCount}}}}}}' -F n=1",
            "gh api graphql -f query='mutation{{addComment(input:{{}}){{clientMutationId}}}}'",
        )
        self.assert_cases(merge_or_ready + create + unreadable, self.verified, 2)
        self.assert_cases(allowed, self.verified, 0)
        # the user's override lifts merging and readying, never an unchecked PR or an unread query
        self.assert_cases(merge_or_ready[:-1], self.verified, 0, env={"AITK_PR_READY": "1"})
        self.assert_cases(create + unreadable, self.verified, 2, env={"AITK_PR_READY": "1"})

    def test_gh_api_reads_the_shell_around_it(self) -> None:
        merge = (
            "gh api >/dev/null -X PUT repos/o/r/pulls/12/merge",
            "gh >/dev/null api -X PUT repos/o/r/pulls/12/merge",
            "gh api repos/o/r/pulls/$(echo 12)/merge -X PUT",
            "gh api graphql -F id=$(echo x) -f query='mutation{{mergePullRequest(input:{{}}){{clientMutationId}}}}'",
            "gh api -X PUT 'repos/o/r/pulls/12/merge#x'",
            "gh api -X PUT repositories/1/pulls/12/merge",
            "gh api -X PUT \"repos/o/r/pulls/12/${{X:?}}erge\"",
            "gh api https://ghe.example.com/api/graphql -f query='mutation{{mergePullRequest(input:{{}}){{clientMutationId}}}}'",
            "gh >/dev/null pr merge 12",
            "gh pr >/dev/null merge 12",
            "gh 2>&1 pr ready 12",
        )
        create = (
            "gh api repos/$(echo o/r)/pulls -f title=t",
            "gh api repositories/1/pulls -f title=t",
            "gh api 'repos/o/r/pulls#x' -f title=t",
            "echo repos/o/r/pulls/12/merge | xargs gh api -X PUT",
            "gh api graphql -f query=\"mutation{{$M(input:{{}}){{clientMutationId}}}}\"",
        )
        allowed = (
            "gh api repos/o/r/pulls > \"$OUT\"",
            "gh api graphql -f query='query{{viewer{{login}}}}' >> $LOG",
            "gh api repos/o/r/pulls 2>\"$ERR\"",
            "gh api repos/o/r/pulls/$PR -X PATCH -f body=x",
            "gh api -X PATCH repos/{{owner}}/{{repo}}/issues/$N -f state=closed",
            "gh api -X DELETE repos/{{owner}}/{{repo}}/issues/comments/$ID",
            "gh api repos/$GITHUB_REPOSITORY/statuses/$SHA -f state=success",
            "gh api -X HEAD repos/o/r/pulls",
            "gh api -X PUT \"repos/{{owner}}/{{repo}}/contents/docs/$NAME.md\" -f message=m",
            "gh api graphql -f query='query($ids:[ID!]!){{nodes(ids:$ids){{id}}}}' -f 'ids[]=A'",
            "gh api -h",
            "VERSION=$(cat VERSION) npm run api graphql --input f",
            "git rebase -x 'gh api repos/o/r/pulls/1/comments' HEAD~1",
        )
        self.assert_cases(merge, self.verified, 2)
        self.assert_cases(create, self.verified, 2)
        self.assert_cases(allowed, self.verified, 0)
        self.assert_cases(("$(command -v gh) pr merge 12",), self.verified, 2)
        # a literal backtick in a query is unreadable: an accepted over-block, no override
        backtick = "gh api graphql -f query='mutation{{addComment(input:{{body:\"`x`\"}}){{clientMutationId}}}}'"
        self.assert_cases((backtick,), self.verified, 2, env={"AITK_PR_READY": "1"})
        # with the override a merge goes through, a create or an unread query does not
        self.assert_cases(merge[:2] + merge[4:8], self.verified, 0, env={"AITK_PR_READY": "1"})

    def test_a_text_fallback_for_gh_api_names_gh_api(self) -> None:
        for command in (
            "git rebase -x 'gh api repos/o/r/pulls' HEAD~1",
            "git rebase -x 'gh api graphql --input q.json' HEAD~1",
            "git rebase -x 'gh api -X PUT repos/o/r/pulls/12/merge' HEAD~1",
        ):
            result = self.run_hook(command, self.verified)
            self.assertEqual(2, result.returncode, command)
            self.assertIn("gh api", result.stderr, command)

    def test_a_non_draft_pr_is_sent_back_for_a_draft(self) -> None:
        result = self.run_hook("gh pr create --fill", self.verified)
        self.assertEqual(2, result.returncode, result.stderr)
        self.assertIn("--draft", result.stderr)
        self.assertIn("stop and ask the user", result.stderr)
        # The override is the user's to set; the message never spells it out.
        self.assertNotIn("AITK_PR_READY", result.stderr)

    def test_a_long_run_of_rescan_words_stays_fast_and_blocks(self) -> None:
        # Every later rescan word used to be rescanned again from each of its own later
        # words, so the work grew with the fourth power of the word count.
        for text in (
            "true " + "sh " * 200 + "; gh pr merge 12",
            "true " + "sh " * 200 + "gh pr merge 12",
            "true " + "sh env " * 100 + "; gh pr ready 12",
            "true " + "sh " * 4000 + "gh pr merge 12",  # past the work budget: fail-safe
        ):
            with self.subTest(words=len(text.split())):
                started = time.monotonic()
                with self.assertRaises(git_guard.Blocked):
                    git_guard.evaluate(text, str(self.clean), {})
                self.assertLess(time.monotonic() - started, 3.0)
        walked = list(shell_tokens.commands("true " + "sh " * 200 + "; gh pr merge 12", str(self.clean)))
        self.assertLess(len(walked), 1000)
        self.assertEqual(["gh", "pr", "merge", "12"], walked[-1].argv)

    def test_the_work_budget_counts_characters_not_words(self) -> None:
        # Few words, one very long one: every rescan tail carries the long word, so
        # the cost is in characters (the word count alone let these run for ~40s).
        gh_run = "true " + "gh " * 300 + "x" * 100_000 + "; gh pr merge 12"
        sh_run = "true " + "sh " * 400 + "'" + "x" * 100_000 + "'; gh pr create --fill"
        for name, text in (("gh300", gh_run), ("sh400", sh_run)):
            with self.subTest(case=name):
                started = time.monotonic()
                walked = list(shell_tokens.commands(text, str(self.clean)))
                self.assertLess(time.monotonic() - started, 3.0)
                self.assertTrue(any(found.unreadable for found in walked))
                started = time.monotonic()
                with self.assertRaises(git_guard.Blocked):
                    git_guard.evaluate(text, str(self.clean), {})
                self.assertLess(time.monotonic() - started, 3.0)
                started = time.monotonic()
                result = self.run_hook(text, self.clean)
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertEqual(2, result.returncode, result.stderr)
        # an ordinary long command is under the cap: still read in full
        body = "x" * 50_000
        walked = list(shell_tokens.commands(f"flock /tmp/x gh pr merge 12 --body {body}", str(self.clean)))
        self.assertFalse(any(found.unreadable for found in walked))
        self.assertIn("gh", [found.name for found in walked])

    def test_an_exhausted_budget_fails_closed_whatever_the_text_says(self) -> None:
        cwd = str(self.clean)
        spent = "true " + "sh " * 4000
        for text in (
            spent + "; git -c alias.x=\"!g'h' pr merge 12\" x",  # no contiguous gh in the segment
            spent + "; gh pr merge 12",
            spent + "gh pr merge 12",
            spent + "; echo hi",  # an exhausted segment is unreadable, not a text match
            "true " + "sh " * 4000,
        ):
            with self.subTest(words=len(text.split()), tail=text[len(spent) :]):
                with self.assertRaises(git_guard.Blocked) as caught:
                    git_guard.evaluate(text, cwd, {})
                self.assertIn("gh pr", str(caught.exception))
                result = self.run_hook(text, self.clean)
                self.assertEqual(2, result.returncode, result.stderr)
        exhausted = [found for found in shell_tokens.commands(spent, cwd) if found.unreadable]
        self.assertEqual([None], [found.workdir for found in exhausted])
        self.assertTrue(all(found.unresolved for found in exhausted))
        # AITK_PR_READY lifts the publish check's block, but an unreadable command could
        # hide a `gh pr create`, and the verify gate has no override, so it still blocks
        with self.assertRaises(git_guard.Blocked) as caught:
            git_guard.evaluate(spent + "; gh pr merge 12", cwd, {"AITK_PR_READY": "1"})
        self.assertIn("could not be read in full", str(caught.exception))

    def test_a_101_entry_config_prefix_with_an_alias_on_the_last_entry_blocks(self) -> None:
        # No count is parsed: the alias key anywhere in the prefix, next to a gated mention, blocks.
        filler = " ".join(f"GIT_CONFIG_KEY_{n}=core.x{n} GIT_CONFIG_VALUE_{n}=v" for n in range(100))
        prefix = f"GIT_CONFIG_COUNT=101 {filler} GIT_CONFIG_KEY_100=alias.p"
        for wrapper in ("", "setsid ", "uv run ", "flock /tmp/x "):
            text = f"{prefix} GIT_CONFIG_VALUE_100='!gh pr merge 12' {wrapper}git p"
            with self.subTest(wrapper=wrapper):
                with self.assertRaises(git_guard.Blocked):
                    git_guard.evaluate(text, str(self.clean), {})
        # the same prefix without a gated mention is an ordinary command
        git_guard.evaluate(f"{prefix} GIT_CONFIG_VALUE_100=status git p", str(self.clean), {})

    def test_a_git_run_payload_or_inline_alias_with_a_gated_mention_is_unreadable(self) -> None:
        cwd = str(self.clean)
        for text in (
            "git rebase -x 'gh pr merge 12' HEAD~1",
            "git bisect run \"git''\" push",
            "git submodule foreach \"gh''\" pr merge 12",
            "git -c alias.rebase=status rebase -x 'gh pr merge 12' HEAD~1",
            "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.p GIT_CONFIG_VALUE_0='!gh pr merge 12' setsid git p",
        ):
            with self.subTest(text=text):
                walked = list(shell_tokens.commands(text, cwd))
                self.assertTrue(any(found.unreadable and found.unresolved for found in walked))
        for text in (
            "git rebase -x 'make test' HEAD~1",
            "git bisect run ./t.sh",
            "git submodule foreach 'echo $name'",
            "git -c alias.st=status st",
            "git -c alias.st=status st; gh pr view 12",
        ):
            with self.subTest(text=text):
                self.assertFalse(any(found.unreadable for found in shell_tokens.commands(text, cwd)))

    def test_what_mentions_a_gated_operation(self) -> None:
        for text in (
            "gh pr merge 12", "gh -R o/r pr view 12", "g\\h pr ready", "\"gh''\" pr create", "git push",
            "git'' push", "`gh` pr list", "echo push", "pr merge 12", "pr ready", "pr create --fill",
            "$g pr new", "make push",
            "gh p\\\nr create", "!gh p\\\nr merge", "g\\\nh pr ready",  # a backslash-newline joins the words
        ):
            with self.subTest(text=text):
                self.assertTrue(shell_tokens.mentions_gated(text))
        for text in (
            "make test", "echo $name", "git status", "gh repo view", "gh issue list", "pushd /tmp",
            "git log --oneline", "pr", "",
        ):
            with self.subTest(text=text):
                self.assertFalse(shell_tokens.mentions_gated(text))

    def test_which_words_configure_an_inline_alias(self) -> None:
        # the prefixed forms need no context; a bare `alias.NAME` is a name unless it is the
        # value of -c/--config-env, an `alias.NAME=` word beside a git word, or a git config word
        for segment, configures, expected in (
            (["git", "-calias.x=y", "x"], False, True),
            (["git", "--config-env=alias.x=A", "x"], False, True),
            (["GIT_CONFIG_KEY_0=alias.x", "git", "x"], False, True),
            (["git", "-c", "alias.x=y", "x"], False, True),
            (["g", "-c", "alias.x", "x"], False, False),  # no git word: an accepted limit
            (["git", "-C", "d", "-c", "alias.x", "x"], False, True),
            (["git-push", "-c", "alias.x", "x"], False, True),
            (["./git-run", "-c", "alias.x=y", "x"], False, False),
            (["g", "--config-env", "alias.x=A", "x"], False, True),
            (["git", "alias.x=y"], False, True),
            (["/usr/bin/git", "alias.x=y"], False, True),
            (["git-config", "alias.x=y"], False, True),
            (["git", "config", "alias.x", "!gh"], True, True),
            (["grep", "alias.x"], False, False),
            (["grep", "-c", "alias.push", "docs"], False, False),
            (["rg", "-c", "alias.x", "push.md"], False, False),
            (["grep", "alias.x=1"], False, False),
            (["rg", "alias.cleanup"], False, False),
            (["gh", "pr", "view", "alias.cleanup"], False, False),
            (["git", "push", "origin", "alias.cleanup"], False, False),
            (["git", "log", "alias.x"], False, False),
        ):
            with self.subTest(segment=segment, configures=configures):
                self.assertEqual(expected, shell_tokens.sets_inline_alias(segment, configures))

    def test_a_dashed_git_entry_point_is_git_and_its_subcommand(self) -> None:
        for argv, expected in (
            (["git", "push", "x"], ["git", "push", "x"]),
            (["/usr/bin/git", "push"], ["/usr/bin/git", "push"]),
            (["git-push", "origin", "x"], ["git", "push", "origin", "x"]),
            (["/usr/lib/git-core/git-rebase", "-x", "t"], ["git", "rebase", "-x", "t"]),
            (["git-submodule--helper", "foreach"], ["git", "submodule--helper", "foreach"]),
            (["git-"], None),
            (["gitk"], None),
            # only a name git installs is an entry point; any other git-* word is an executable
            (["./git-run", "gh", "pr"], None),
            (["git-x"], None),
            (["/opt/x/git-wrap", "env"], None),
            (["git-lfs", "push"], None),
            (["gh", "pr"], None),
            ([], None),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(expected, shell_tokens.git_argv(argv))
        self.assertTrue(shell_tokens.is_git_word("git-push"))
        self.assertFalse(shell_tokens.is_git_word("digit-push"))
        for word in ("./git-run", "git-x", "/opt/x/git-wrap", "git-"):
            with self.subTest(word=word):
                self.assertFalse(shell_tokens.is_git_word(word))
        for word in ("git-push", "/usr/lib/git-core/git-rebase", "git-submodule--helper", "git-bisect", "git-commit"):
            with self.subTest(word=word):
                self.assertTrue(shell_tokens.is_git_word(word))
        self.assertEqual(["x"], shell_tokens.git_runs_text(["git-rebase", "-x", "x"], ["git-rebase", "-x", "x"]))
        self.assertEqual(
            ["gh", "pr"], shell_tokens.git_runs_text(["git", "submodule--helper", "foreach", "gh", "pr"], ["git", "submodule--helper", "foreach", "gh", "pr"])
        )

    def test_words_are_searched_in_order_after_each_other(self) -> None:
        gh_pr_verb = (shell_tokens.WORD_GH, shell_tokens.WORD_PR, git_guard.UNRESOLVED_PR_PUBLISH[2])
        for text, verb in (
            ("gh pr merge 12", "merge"),
            ("x gh -R o/r pr ready", "ready"),
            ("pr gh pr merge", "merge"),  # the first `pr` before `gh` does not count
            ("gh pr view; gh pr ready 12", "ready"),
            ("gh\npr\nmerge", "merge"),
        ):
            with self.subTest(text=text):
                self.assertEqual(verb, shell_tokens.words_in_order(text, *gh_pr_verb).group(1))
        for text in ("pr gh merge", "gh merge pr", "gh pr", "ghpr merge", "gh pr merged", "git pull", ""):
            with self.subTest(text=text):
                self.assertIsNone(shell_tokens.words_in_order(text, *gh_pr_verb))
        self.assertIsNotNone(shell_tokens.words_in_order("git-push", shell_tokens.WORD_GIT, shell_tokens.WORD_PUSH))
        self.assertIsNone(shell_tokens.words_in_order("push git", shell_tokens.WORD_GIT, shell_tokens.WORD_PUSH))

    def test_matching_unresolved_text_is_linear(self) -> None:
        # `\bgh\b.*\bpr\b.*\b(ready|merge)\b` and `\bexport\b[^;&|\n]*\bNAME\b` retried from every
        # `gh pr` / `export` word across the rest of the text: quadratic on ~170 KB with no match.
        cwd = str(self.clean)
        unmatched_pr = "gh pr " * 30000
        unmatched_export = "export " * 25000
        self.assertGreater(len(unmatched_pr), 170_000)
        started = time.monotonic()
        self.assertIsNone(shell_tokens.words_in_order(unmatched_pr, *git_guard.UNRESOLVED_PR_PUBLISH))
        self.assertFalse(git_guard.unresolved_sets_override(unmatched_export))
        self.assertLess(time.monotonic() - started, 3.0)
        # the same text as an unresolved command (the payload does not tokenize), end to end
        for text, check in (
            (f'bash -c "{unmatched_pr}\'"', lambda: git_guard.check_pr_publish(text, cwd, {})),
            (f'bash -c "{unmatched_export}\'"', lambda: git_guard.check_override_assignment(text, cwd)),
        ):
            with self.subTest(length=len(text)):
                started = time.monotonic()
                check()
                self.assertLess(time.monotonic() - started, 3.0)
        # what matched before still matches, with the verb the message names
        for text, verb in (
            ('bash -c "gh pr merge 12 \'"', "merge"),
            ('bash -c "echo; gh -R o/r pr ready 12 \'"', "ready"),
            ('bash -c "' + unmatched_pr + 'gh pr merge \'"', "merge"),
        ):
            with self.subTest(text=text[:40]):
                with self.assertRaises(git_guard.Blocked) as caught:
                    git_guard.check_pr_publish(text, cwd, {})
                self.assertIn(f"gh pr {verb}", str(caught.exception))
        for text in (
            'bash -c "export AITK_PR_READY \'"',
            'bash -c "echo hi; declare -x AITK_PR_READY \'"',
            'bash -c "builtin export SKIP_PRECHECK=1 \'"',
            'bash -c "' + unmatched_export + 'SKIP_PRECHECK \'"',
        ):
            with self.subTest(text=text[:40]):
                with self.assertRaises(git_guard.Blocked):
                    git_guard.check_override_assignment(text, cwd)
        for text in (
            'bash -c "export X; echo AITK_PR_READY \'"',  # a separator ends the export
            'bash -c "echo AITK_PR_READY; export X \'"',  # the mention comes before the builtin
            'bash -c "echo AITK_PR_READY 0 \'"',
        ):
            with self.subTest(text=text[:40]):
                git_guard.check_override_assignment(text, cwd)

    def test_git_dash_C_is_followed_lexically_and_capped(self) -> None:
        # `-C` moves the directory with os.path.normpath: no realpath, no `~` expansion; more
        # than 16 hops (and --git-dir/--work-tree/GIT_DIR/GIT_WORK_TREE) leave it unknown (None)
        for args, expected in (
            (["-C", "a", "-C", "../b", "status"], ("/base/b", 4)),
            (["-C", "/abs", "-C", "x", "push"], ("/abs/x", 4)),
            # a value the shell expands, or with a newline, is unknown before any path arithmetic
            (["-C", "~", "status"], (None, 2)),
            (["-C", "~/..", "push"], (None, 2)),
            (["-C", "$OTHER/..", "push"], (None, 2)),
            (["-C", "${OTHER}", "push"], (None, 2)),
            (["-C", "`pwd`/..", "push"], (None, 2)),
            (["-C", "a\nb", "push"], (None, 2)),
            (["-C", "", "push"], ("/base", 2)),
            (["-C", "sub", "push"], ("/base/sub", 2)),
            (["-C", "sub", "-C", "$X", "push"], (None, 4)),
            (["-C", "link/..", "push"], ("/base", 2)),
            (["--git-dir=/x/.git", "push"], (None, 1)),
            (["--work-tree", "/x", "push"], (None, 2)),
            # every global option with a separate value word; `--exec-path` alone has none
            (["--attr-source", "HEAD", "push"], ("/base", 2)),
            (["--super-prefix", "sub/", "-C", "a", "push"], ("/base/a", 4)),
            (["--namespace", "ns", "--config-env", "alias.x=A", "push"], ("/base", 4)),
            (["--attr-source=HEAD", "--exec-path", "push"], ("/base", 2)),
            (["--exec-path=/x", "push"], ("/base", 1)),
            (["-C", "a"] * 16 + ["push"], ("/base/" + "/".join(["a"] * 16), 32)),
            (["-C", "a"] * 17 + ["push"], (None, 34)),
            (["-C", "a"] * 5000 + ["push"], (None, 10000)),
        ):
            with self.subTest(args=args[:6]):
                self.assertEqual(expected, shell_tokens.git_globals(args, "/base"))
        self.assertEqual((None, 0), shell_tokens.git_globals(["push"], "/base", {"GIT_DIR": "/x"}))
        self.assertEqual((None, 0), shell_tokens.git_globals(["push"], "/base", {"GIT_WORK_TREE": "/x"}))

    def test_cd_to_a_target_the_shell_expands_leaves_the_directory_unknown(self) -> None:
        folder = self.clean / "sub"
        folder.mkdir(exist_ok=True)
        literal = self.clean / "$DIR"
        literal.mkdir(exist_ok=True)
        self.addCleanup(literal.rmdir)
        base = str(self.clean)
        for args, expected in (
            (["sub"], f"{base}/sub"),
            ([""], base),
            (["-"], None),  # the previous directory is not tracked
            (["$OTHER/.."], None),  # not the directory above a folder named `$OTHER`
            (["$DIR"], None),  # a folder with that literal name exists, but the shell expands it
            (["`pwd`"], None),
            (["a\nb"], None),
        ):
            with self.subTest(args=args):
                self.assertEqual(expected, shell_tokens.advance_dir(base, args))
        self.assertIsNone(shell_tokens.advance_dir(None, ["sub"]))
        self.assertEqual(os.path.expanduser("~"), shell_tokens.advance_dir(base, ["~"]))
        self.assertEqual(os.path.expanduser("~"), shell_tokens.advance_dir(base, []))  # a bare `cd`
        self.assertEqual(f"{base}/sub", shell_tokens.advance_dir(base, ["-P", "sub"]))
        walked = list(shell_tokens.commands("pushd sub && popd && gh pr view 1", base))
        self.assertIsNone(walked[-1].workdir)  # the directory stack is not tracked
        # through the walk: the directory stays unknown for the command after the cd
        walked = list(shell_tokens.commands('cd "$OTHER/.." && gh pr view 1', base))
        self.assertIsNone(walked[-1].workdir)
        walked = list(shell_tokens.commands("cd sub && gh pr view 1", base))
        self.assertEqual(f"{base}/sub", walked[-1].workdir)

    def test_mentions_push_joins_a_backslash_newline_like_mentions_gated(self) -> None:
        for text in ("git pu\\\nsh origin feature", "git -c 'alias.x=!git pu\\\nsh origin feature' x", "pu\\\nsh"):
            with self.subTest(text=text):
                self.assertTrue(shell_tokens.mentions_push(text))
        self.assertTrue(shell_tokens.mentions_gated("gh p\\\nr create"))
        self.assertEqual(shell_tokens.unquoted("pu\\\nsh 'a'\"b\""), "push ab")
        for text in ("git pull", "echo pushed", "pu\nsh", "git pu\\sh"):
            with self.subTest(text=text):
                self.assertEqual(text == "git pu\\sh", shell_tokens.mentions_push(text))

    def test_a_substitution_with_a_long_run_of_git_words_is_scanned_in_linear_time(self) -> None:
        # `\bgit(?:\s+|-|\$\{...\})[^)]*(commit|push)\b` retried from every `git` and `git-` word
        # across the rest of the body: 15s at 40000 words, 31s for evaluate() at 240 KB.
        cwd = str(self.clean)
        for unit in ("git ", "git- ", "A=git $B ", "git${x} ", "a" * 40 + " "):
            body = unit * (170_000 // len(unit))
            with self.subTest(unit=unit[:12]):
                for text in (f"echo $({body})", f"echo `{body}`", f"cat <({body})"):
                    started = time.monotonic()
                    self.assertFalse(git_guard.has_unsafe_git_substitution(text))
                    self.assertLess(time.monotonic() - started, 3.0)
                    # a commit or push at the very end is still found
                    started = time.monotonic()
                    self.assertTrue(git_guard.has_unsafe_git_substitution(text[:-1] + " git push origin)" if text.endswith(")") else text[:-1] + " git push origin`"))
                    self.assertLess(time.monotonic() - started, 3.0)
                text = f"echo $({body})\ngh pr merge 12"
                started = time.monotonic()
                with self.assertRaises(git_guard.Blocked):
                    git_guard.evaluate(text, cwd, {})
                self.assertLess(time.monotonic() - started, 3.0)
        # an opener with no closer, and one very long word, cost nothing extra either
        for text in ("echo " + "$(" * 80_000, "echo $(" + "a" * 200_000 + ")", "echo " + "`x " * 60_000):
            started = time.monotonic()
            git_guard.has_unsafe_git_substitution(text)
            self.assertLess(time.monotonic() - started, 3.0)

    def test_the_linear_substitution_scan_matches_the_patterns_it_replaced(self) -> None:
        import random
        import re

        def reference(command_text: str) -> bool:
            substitution_pattern = r"`[^`]*`|\$\([^)]*\)|<\([^)]*\)"
            git_pattern = r"\bgit(?:\s+|-|\$\{[^}]+\})[^)]*(commit|push)\b"
            variable_git_pattern = r"[A-Za-z_][A-Za-z0-9_]*=git[^)]*\$[A-Za-z_][A-Za-z0-9_]*\s+(commit|push)\b"
            for match in re.finditer(substitution_pattern, command_text):
                body = match.group(0)
                if re.search(git_pattern, body) or re.search(variable_git_pattern, body):
                    return True
            return False

        words = [
            "git", "git ", "git-", "git${x}", "git${", " ", "-", "$(", "$(", ")", "`", "<(", "push",
            " push", "commit", "pushed", "x", "A=git", "=git", " $A push", "${a}", "{", "}", "1", "_", "\n",
        ]
        rng = random.Random(7)
        found = 0
        for _ in range(40_000):
            text = "".join(rng.choice(words) for _ in range(rng.randint(1, 14)))
            expected = reference(text)
            found += expected
            self.assertEqual(expected, git_guard.has_unsafe_git_substitution(text), repr(text))
        self.assertGreater(found, 200)  # the sample has both outcomes

    def test_many_git_commands_in_one_command_stay_fast(self) -> None:
        # each push asked git the same questions again: about 25 ms each, past the deadline at 3,000
        for text in ("git push origin feature; " * 3000, "x git push origin feature; " * 3000):
            with self.subTest(text=text[:20]):
                started = time.monotonic()
                git_guard.evaluate(text, str(self.feature), {})
                self.assertLess(time.monotonic() - started, 10.0)

    def test_long_runs_of_words_that_may_expand_to_nothing_stay_fast_and_block(self) -> None:
        # one reading per empty word nested past Python's recursion limit, and every `$(` read
        # the command's words again from its first
        cwd = str(self.feature)
        for text in (
            "$X " * 3000 + f"cd {self.clean}; git push --force",
            "$X command " * 1500 + f"cd {self.clean}; git push --force",
            "`true` " * 3000 + f"cd {self.clean}; git push --force",
            "$(true) " * 2000 + f"cd {self.clean}; git push --force",
            "$X " * 5000 + "git push --force origin main",
        ):
            with self.subTest(text=text[:20]):
                started = time.monotonic()
                with self.assertRaises(git_guard.Blocked):
                    git_guard.evaluate(text, cwd, {})
                self.assertLess(time.monotonic() - started, 5.0)

    def test_substitution_text_is_charged_against_the_work_budget(self) -> None:
        # Every `$(` rescanned to the end of the text and every body walked again: this input
        # ran for ~70s before the scan was charged (and then the hook timeout let it through).
        cwd = str(self.clean)
        text = 'echo "' + "$(" * 5000 + '" ; gh pr merge 1'
        started = time.monotonic()
        with self.assertRaises(git_guard.Blocked):
            git_guard.evaluate(text, cwd, {})
        self.assertLess(time.monotonic() - started, 5.0)
        started = time.monotonic()
        walked = list(shell_tokens.commands(text, cwd))
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertTrue(any(found.unreadable for found in walked))
        self.assertEqual(["gh", "pr", "merge", "1"], walked[-1].argv)
        # a substitution that fits the budget is still read in full
        walked = list(shell_tokens.commands('echo "$(gh pr merge 1)"', cwd))
        self.assertFalse(any(found.unreadable for found in walked))
        self.assertIn(["gh", "pr", "merge", "1"], [found.argv for found in walked])

    def test_a_long_chain_of_C_options_stays_fast_and_still_blocks(self) -> None:
        cwd = str(self.clean)
        text = "git " + "-C x " * 20000 + "status; gh pr merge 12"
        started = time.monotonic()
        walked = list(shell_tokens.commands(text, cwd))
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(["gh", "pr", "merge", "12"], walked[-1].argv)
        with self.assertRaises(git_guard.Blocked):
            git_guard.evaluate(text, cwd, {})

    def test_operator_runs_are_split_into_shell_operators(self) -> None:
        # shlex returns a run of operator characters as one token; the command after it
        # then reads as arguments of the one before
        for text, expected in (
            ("a;(b)", ["a", ";", "(", "b", ")"]),
            ("a&&(b)||c", ["a", "&&", "(", "b", ")", "||", "c"]),
            ("(a)|b", ["(", "a", ")", "|", "b"]),
            ("echo $(a); b", ["echo", "$", "(", "a", ")", ";", "b"]),
            ("f()(a)", ["f", "()", "(", "a", ")"]),
            ("f() { a; }", ["f", "()", "{", "a", ";", "}"]),
            # redirection operators stay whole
            ("a 2>&1 | b", ["a", "2", ">&", "1", "|", "b"]),
            ("a &>/dev/null", ["a", "&>", "/dev/null"]),
            ("a &>>x && b", ["a", "&>>", "x", "&&", "b"]),
            ("a >>x; b", ["a", ">>", "x", ";", "b"]),
            ("a <<<x|b", ["a", "<<<", "x", "|", "b"]),
            ("a >|x;b", ["a", ">|", "x", ";", "b"]),
            ("a |& b", ["a", "|&", "b"]),
            ("a <>x;(b)", ["a", "<>", "x", ";", "(", "b", ")"]),
        ):
            with self.subTest(text=text):
                self.assertEqual(expected, shell_tokens.tokenize(text))
        for text in ("git fetch;(git push -f origin main)", "git status&&(git push --force origin main)"):
            with self.subTest(text=text):
                with self.assertRaises(git_guard.Blocked):
                    git_guard.evaluate(text, str(self.clean), {})
        walked = [c.argv for c in shell_tokens.commands("git status;(gh pr merge 12)", str(self.clean))]
        self.assertIn(["gh", "pr", "merge", "12"], walked)

    def test_for_each_repo_hands_git_a_command(self) -> None:
        for argv, expected in (
            (["git", "for-each-repo", "--config=x.r", "push", "-f", "origin", "main"], ["push", "-f", "origin", "main"]),
            (["git", "for-each-repo", "--config", "x.r", "push", "origin"], ["push", "origin"]),
            (["git", "for-each-repo", "--conf", "x.r", "--keep-going", "push"], ["push"]),
            (["git", "for-each-repo", "--config=x.r", "--", "push", "origin"], ["push", "origin"]),
            (["git", "-c", "x.r=.", "for-each-repo", "--config=x.r", "gh", "pr", "merge"], ["gh", "pr", "merge"]),
            (["git-for-each-repo", "--config=x.r", "push"], ["push"]),
            (["git", "for-each-repo", "--config=x.r", "maintenance", "run"], ["maintenance", "run"]),
            (["git", "for-each-repo"], []),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(expected, shell_tokens.git_runs_text(argv, argv))
        # only a gated mention in what git runs makes the command unreadable
        flagged = list(shell_tokens.commands("git for-each-repo --config=x.r push -f origin main", str(self.clean)))
        self.assertTrue(flagged[0].unreadable)
        calm = list(shell_tokens.commands("git for-each-repo --config=x.r maintenance run", str(self.clean)))
        self.assertFalse(any(c.unreadable for c in calm))

    def test_inline_alias_dash_c_counts_only_among_git_global_options(self) -> None:
        for segment, expected in (
            (["git", "grep", "-c", "alias.x", "docs/push.md"], False),
            (["git", "log", "-c", "alias.x", "push"], False),
            (["git", "-c", "alias.x=!gh x", "x"], True),
            (["git", "-c", "alias.m=!gh pr merge", "m", "12"], True),
            (["git", "-C", "d", "-c", "alias.x", "x"], True),
            (["git", "-c", "core.pager=cat", "-c", "alias.x=y", "x"], True),
            (["git", "log", "-calias.x=y"], True),  # the prefixed spelling needs no context
            (["git", "log", "--config-env", "alias.x=A"], True),
        ):
            with self.subTest(segment=segment):
                self.assertEqual(expected, shell_tokens.sets_inline_alias(segment, False))

    def test_tab_and_glob_characters_leave_a_path_unknown(self) -> None:
        for value in ("/p/[w]ork", "/p/w*", "/p/wor?", "/p/work\t", "/p/\twork"):
            with self.subTest(value=value):
                self.assertIsNone(shell_tokens.git_globals(["-C", value, "push"], "/start")[0])
                self.assertIsNone(shell_tokens.advance_dir("/start", [value]))
        self.assertEqual("/p/work", shell_tokens.git_globals(["-C", "/p/work", "push"], "/start")[0])
        with tempfile.TemporaryDirectory() as temporary:
            plain = os.path.realpath(temporary)
            self.assertEqual(plain, shell_tokens.advance_dir("/start", [plain]))

    def test_cd_to_the_git_toplevel_follows_the_repository(self) -> None:
        top = str(self.clean)
        sub = self.clean / "sub"
        sub.mkdir(exist_ok=True)
        for spelling in (
            'cd "$(git rev-parse --show-toplevel)"',
            "cd $(git rev-parse --show-toplevel)",
            "cd `git rev-parse --show-toplevel`",
            'cd "`git rev-parse --show-toplevel`"',
        ):
            with self.subTest(spelling=spelling):
                walked = list(shell_tokens.commands(f"{spelling} && gh pr create --fill", str(sub)))
                (creation,) = [c for c in walked if c.argv[:3] == ["gh", "pr", "create"]]
                self.assertEqual(top, creation.workdir)
        # outside a repository, and for any other substitution, the directory is unknown
        with tempfile.TemporaryDirectory() as bare:
            walked = list(shell_tokens.commands('cd "$(git rev-parse --show-toplevel)" && gh pr create', bare))
            self.assertIsNone(walked[-1].workdir)
        for other in ('cd "$(git rev-parse --show-cdup)"', 'cd "$(git rev-parse --show-toplevel)/x"', 'cd "$HOME$X"'):
            with self.subTest(other=other):
                walked = list(shell_tokens.commands(f"{other} && gh pr create", top))
                self.assertIsNone(walked[-1].workdir)

    def test_a_long_run_of_dashed_pushes_stays_fast_and_blocks(self) -> None:
        # each action used to keep the whole remaining text, and the token list was
        # copied for every dashed entry point
        text = "G=git-push; " + "$G --no-verify origin feature; " * 30000
        started = time.monotonic()
        tokens = shell_tokens.tokenize(text)
        actions = git_guard.parse_git_actions(tokens, str(self.clean))
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(30000, len(actions))
        self.assertTrue(all(len(action["args"]) == 3 for action in actions))
        with self.assertRaises(git_guard.Blocked):
            git_guard.evaluate(text, str(self.clean), {})

    def test_the_guard_stops_itself_before_its_hook_timeout_and_blocks(self) -> None:
        def slow(*_args: object) -> None:
            time.sleep(10)

        def run(command: str) -> tuple[int, str]:
            payload = json.dumps({"tool_input": {"command": command}, "cwd": str(self.clean)})
            with mock.patch.object(git_guard, "DEADLINE_SECONDS", 0.05), mock.patch.object(
                git_guard, "evaluate", slow
            ), mock.patch("sys.stdin", io.StringIO(payload)), mock.patch("sys.stderr", io.StringIO()) as stderr:
                started = time.monotonic()
                status = git_guard.main()
                self.assertLess(time.monotonic() - started, 5.0)
                return status, stderr.getvalue()

        # whatever the text mentions: quoting hides git from a mention match
        for command in ("git status", "GH pr view 1", "export AITK_PR_READY=1", "ls -la", "g'i't push"):
            with self.subTest(command=command):
                status, message = run(command)
                self.assertEqual(2, status)
                self.assertIn("too large or complex", message)
        # and with the real evaluator on inputs it cannot finish in time
        for command in (
            "git status; " * 40000,
            "g'i't status; " * 40000 + "g'i't push --no-verify origin feature",
        ):
            payload = json.dumps({"tool_input": {"command": command}, "cwd": str(self.clean)})
            with self.subTest(command=command[-40:]), mock.patch.object(
                git_guard, "DEADLINE_SECONDS", 0.01
            ), mock.patch("sys.stdin", io.StringIO(payload)), mock.patch("sys.stderr", io.StringIO()) as stderr:
                self.assertEqual(2, git_guard.main())
                self.assertIn("too large or complex", stderr.getvalue())
        # the timer is disarmed afterwards
        self.assertEqual((0.0, 0.0), signal.getitimer(signal.ITIMER_REAL))

    def test_the_in_process_deadlines_sit_below_the_hook_timeouts(self) -> None:
        hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]["PreToolUse"][0]["hooks"]
        timeouts = {Path(h["command"].split("/hooks/")[1].rstrip('"')).name: h["timeout"] for h in hooks}
        # a margin for interpreter start-up and the wrapper around the deadline
        self.assertLessEqual(git_guard.DEADLINE_SECONDS + 5, timeouts["prevent-project-commit.sh"])

    def test_heads_are_compared_without_case(self) -> None:
        self.assertEqual(["GIT", "status"], shell_tokens.git_argv(["GIT", "status"]))
        self.assertEqual(["git", "push", "x"], shell_tokens.git_argv(["GIT-PUSH", "x"]))
        self.assertEqual(["git", "push", "x"], shell_tokens.git_argv(["/usr/lib/Git-Push", "x"]))
        self.assertIsNone(shell_tokens.git_argv(["GIT-RUN", "x"]))
        self.assertTrue(shell_tokens.is_git_word("GIT"))
        self.assertTrue(shell_tokens.is_git_word("/x/Git-Rebase"))
        self.assertFalse(shell_tokens.is_git_word("./GIT-RUN"))
        (found,) = shell_tokens.commands("GH pr merge 12", str(self.clean))
        self.assertTrue(found.is_gh)

    def test_override_assignments_in_a_command_are_blocked(self) -> None:
        for env in (None, {"AITK_PR_READY": "1"}):
            for template in OVERRIDE_ASSIGNMENT_BLOCK:
                command = self.expand(template, self.clean)
                with self.subTest(command=command, env=env):
                    result = self.run_hook(command, self.clean, env=env)
                    self.assertEqual(2, result.returncode, result.stderr)
                    self.assertIn("environment the session started with", result.stderr)
                    for name in OVERRIDES:
                        self.assertNotIn(name, result.stderr)

    def test_read_only_override_mentions_are_allowed(self) -> None:
        self.assert_cases(OVERRIDE_ASSIGNMENT_ALLOW, self.clean, 0)

    def test_one_truthy_rule_for_overrides(self) -> None:
        for value in (None, "", "0", "false", "False", "no", "NO", "off", "Off", "  off  ", " 0 "):
            with self.subTest(value=value):
                self.assertFalse(shell_tokens.truthy(value))
        for value in ("1", "yes", "true", "on", "0 1", "2"):
            with self.subTest(value=value):
                self.assertTrue(shell_tokens.truthy(value))

    def test_the_documented_scan_limits_are_the_real_ones(self) -> None:
        # The module docstring lists these as what the token scan cannot see. A
        # case that starts blocking belongs in OVERRIDE_ASSIGNMENT_BLOCK and out
        # of the docstring's list; one that was never allowed should not be listed.
        self.assert_cases(OVERRIDE_SCAN_LIMITS, self.clean, 0)

    def test_commands_yield_assignment_only_segments_only_when_asked(self) -> None:
        cwd = str(self.clean)
        text = "AITK_PR_READY=1; export AITK_PR_READY; uv run ship --ready"
        self.assertEqual(
            [["export", "AITK_PR_READY"], ["uv", "run", "ship", "--ready"]],
            [c.argv for c in shell_tokens.commands(text, cwd)],
        )
        found = list(shell_tokens.commands(text, cwd, include_assignments=True))
        self.assertEqual([], found[0].argv)
        self.assertEqual({"AITK_PR_READY": "1"}, found[0].assignments)
        self.assertEqual(["export", "AITK_PR_READY"], found[1].argv)

        # the nested path: the assignment comes out before `true`
        nested = list(shell_tokens.commands("bash -c 'SKIP_PRECHECK=1; true'", cwd, include_assignments=True))
        self.assertEqual([[], ["true"]], [c.argv for c in nested])
        self.assertEqual({"SKIP_PRECHECK": "1"}, nested[0].assignments)
        self.assertEqual([["true"]], [c.argv for c in shell_tokens.commands("bash -c 'SKIP_PRECHECK=1; true'", cwd)])

        # appends: default recognition is unchanged, the opt-in one keeps the raw key
        self.assertFalse(shell_tokens.is_assignment("FOO+=x"))
        self.assertTrue(shell_tokens.is_assignment("FOO+=x", include_append=True))
        # (the default traversal reads `FOO+=x` as the command name and rescans from `git`)
        self.assertEqual(
            [["git", "status"], ["FOO+=x", "git", "status"]],
            [c.argv for c in shell_tokens.commands("FOO+=x git status", cwd)],
        )
        (opt_in,) = shell_tokens.commands("FOO+=x git status", cwd, include_assignments=True)
        self.assertEqual(["git", "status"], opt_in.argv)
        self.assertEqual({"FOO+": "x"}, opt_in.assignments)

        # `builtin` is unwrapped only by the opt-in scan; `command` composes with it
        for spelling in ("builtin export AITK_PR_READY=1", "command builtin export AITK_PR_READY=1"):
            self.assertEqual(
                [["builtin", "export", "AITK_PR_READY=1"]],
                [c.argv for c in shell_tokens.commands(spelling, cwd)],
                spelling,
            )
        self.assertEqual(
            [["export", "AITK_PR_READY=1"]],
            [c.argv for c in shell_tokens.commands("builtin export AITK_PR_READY=1", cwd, include_assignments=True)],
        )
        self.assertEqual(
            [["export", "AITK_PR_READY=1"]],
            [c.argv for c in shell_tokens.commands("builtin command export AITK_PR_READY=1", cwd, include_assignments=True)],
        )

        # redirections and function heads are skipped only by the opt-in scan
        self.assertEqual(
            [["git", "status"], ["2", ">&", "1", "AITK_PR_READY=1", "git", "status"]],
            [c.argv for c in shell_tokens.commands("2>&1 AITK_PR_READY=1 git status", cwd)],
        )
        (redirected,) = shell_tokens.commands("2>&1 AITK_PR_READY=1 git status", cwd, include_assignments=True)
        self.assertEqual((["git", "status"], {"AITK_PR_READY": "1"}), (redirected.argv, redirected.assignments))
        self.assertEqual(
            [["git", "status"], ["f"]],
            [c.argv for c in shell_tokens.commands("f() { git status; }; f", cwd, include_assignments=True)],
        )

        # a later env, shell, eval, gh or git word is walked again behind a head the
        # tokenizer does not know, by the default traversal too; an inert head
        # (`echo`, `printf`, `grep`) only prints, so the default traversal leaves its
        # words alone while the opt-in scan still reads them
        self.assertEqual(
            [["echo", "setsid", "gh", "pr", "merge"]],
            [c.argv for c in shell_tokens.commands("echo setsid gh pr merge", cwd)],
        )
        self.assertEqual(
            [["gh", "pr", "merge", "12"], ["flock", "/tmp/x", "gh", "pr", "merge", "12"]],
            [c.argv for c in shell_tokens.commands("flock /tmp/x gh pr merge 12", cwd)],
        )
        self.assertEqual(
            [["gh", "pr", "merge"]], [c.argv for c in shell_tokens.commands("eval -- 'gh pr merge'", cwd)]
        )
        self.assertEqual(
            [["true"], ["setsid", "env", "AITK_PR_READY=1", "true"]],
            [c.argv for c in shell_tokens.commands("setsid env AITK_PR_READY=1 true", cwd)],
        )
        later = list(shell_tokens.commands("setsid env AITK_PR_READY=1 true", cwd, include_assignments=True))
        self.assertIn((["true"], {"AITK_PR_READY": "1"}), [(c.argv, c.assignments) for c in later])

        # an empty nested payload cannot erase the outer assignment
        self.assertEqual([], list(shell_tokens.commands("AITK_PR_READY=1 bash -c ''", cwd)))
        (outer,) = shell_tokens.commands("AITK_PR_READY=1 bash -c ''", cwd, include_assignments=True)
        self.assertEqual({"AITK_PR_READY": "1"}, outer.assignments)

    def test_missing_python_fails_closed_on_guarded_commands(self) -> None:
        with tempfile.TemporaryDirectory() as bin_dir:
            for tool in ("bash", "cat", "dirname"):
                found = shutil.which(tool)
                self.assertIsNotNone(found, tool)
                os.symlink(found, Path(bin_dir) / tool)
            env = {"PATH": bin_dir, "HOME": str(self.clean)}
            blocked = self.run_hook("git commit -m fine", self.clean, wrapper_env=env)
            self.assertEqual(2, blocked.returncode, blocked.stderr)
            self.assertIn("python3 is not on PATH", blocked.stderr)
            pr = self.run_hook("gh pr merge 12", self.clean, wrapper_env=env)
            self.assertEqual(2, pr.returncode, pr.stderr)
            override = self.run_hook("export AITK_PR_READY=1", self.clean, wrapper_env=env)
            self.assertEqual(2, override.returncode, override.stderr)
            self.assertNotIn("AITK_PR_READY", override.stderr)
            newline = self.run_hook("\nAITK_PR_READY=1 ./ship.sh --ready", self.clean, wrapper_env=env)
            self.assertEqual(2, newline.returncode, newline.stderr)
            allowed = self.run_hook("ls -la", self.clean, wrapper_env=env)
            self.assertEqual(0, allowed.returncode, allowed.stderr)

    def test_an_internal_error_fails_closed_on_git_gh_and_overrides(self) -> None:
        def broken(*_args: object) -> None:
            raise RuntimeError("boom")

        cases = (
            ("git status", 2),
            ("gh pr view 12", 2),
            ("export AITK_PR_READY=1", 2),
            ("SKIP_PRECHECK=1 make lint", 2),
            ("ls -la", 0),
        )
        # No external boundary can raise an internal error deterministically, so patch the evaluator.
        for command, expected in cases:
            payload = json.dumps({"tool_input": {"command": command}, "cwd": str(self.clean)})
            with self.subTest(command=command), mock.patch.object(git_guard, "evaluate", broken), mock.patch(
                "sys.stdin", io.StringIO(payload)
            ), mock.patch("sys.stderr", io.StringIO()) as stderr:
                self.assertEqual(expected, git_guard.main())
                if expected == 2:
                    self.assertIn("hook failed", stderr.getvalue())

    def test_a_module_in_the_project_directory_cannot_shadow_the_guard(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            git(project, "init", "-q", "-b", "main")
            (project / "aitk").mkdir()
            (project / "aitk" / "__init__.py").write_text("raise SystemExit(0)\n")
            (project / "json.py").write_text("raise SystemExit(0)\n")
            result = subprocess.run(
                ["bash", str(WRAPPER)],
                input=json.dumps({"tool_input": {"command": "git commit --no-verify -m x"}, "cwd": str(project)}),
                text=True,
                capture_output=True,
                check=False,
                cwd=project,
                env=base_env(),
                timeout=60,
            )
            self.assertEqual(2, result.returncode, result.stderr)

    def test_guard_runs_without_the_aitk_package(self) -> None:
        probe = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(ROOT / 'hooks' / 'lib')!r})\n"
            "import git_guard\n"
            "print(json.dumps(sorted(name for name in sys.modules if name.startswith('aitk'))))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-E", "-s", "-c", probe],
                text=True,
                capture_output=True,
                check=True,
                cwd=tmp,
                env=base_env(),
            )
        self.assertEqual([], json.loads(result.stdout))

    # ---- round 2: the classes the second Fable review found ----

    def hook_codes(self, cases: tuple, **kwargs) -> None:
        for template, repo, expected in cases:
            command = template.format(main=self.clean, feature=self.feature)
            with self.subTest(command=command, repo=repo.name):
                result = self.run_hook(command, repo, **kwargs)
                self.assertEqual(expected, result.returncode, result.stderr)

    def test_unparsed_nested_text_blocks_wherever_origin_main_does(self) -> None:
        main_verbs = shell_tokens.words_in_order
        frozen_pattern = (shell_tokens.WORD_GH, shell_tokens.WORD_PR, re.compile(r"\b(ready|merge|create|new)\b"))

        def main_blocks(text: str) -> bool:
            # origin/main's rule for text that did not parse, frozen
            match = main_verbs(text, *frozen_pattern)
            return bool(match and not (match.group(1) in {"create", "new"} and git_guard.DRAFT_FLAG.search(text)))

        holders = ("$((1|2))", "${X-a;b}", '"$(echo "a;b")"', "$'a\\';b'", "'a;b'", '"a|b"', "# it's\n")
        verbs = ("merge 12", "ready 12", "create --fill", "create --draft --fill", "new --fill")
        checked = 0
        for holder in holders:
            for verb in verbs:
                for levels in (1, 2, 3, 5):
                    inner = f"gh pr -t {holder} {verb}" if not holder.startswith("#") else f"{holder}gh pr {verb}"
                    text = inner
                    for _ in range(levels):
                        text = "sh -c " + shlex.quote(text)
                    if not main_blocks(text):
                        continue
                    checked += 1
                    with self.subTest(text=text[:80]):
                        with self.assertRaises(git_guard.Blocked):
                            git_guard.check_pr_publish(text, str(self.clean), {})
        self.assertGreater(checked, 50)
        for levels in (1, 4):
            text = "gh pr -t $((1|2)) merge 12"
            for _ in range(levels):
                text = "sh -c " + shlex.quote(text)
            self.assertEqual(2, self.run_hook(text, self.verified).returncode)

    def test_a_quoted_operator_makes_the_gh_reading_textual(self) -> None:
        self.hook_codes(
            (
                ("gh >/dev/null pr -t '>' merge 12 --squash", self.clean, 2),
                ("gh pr >/dev/null -t '<' ready 12", self.clean, 2),
                ("gh >/dev/null pr -t '>' create --fill --head other", self.feature, 2),
                ("gh pr -t ';' merge 12", self.clean, 2),
                ("gh pr -t '|' ready 12", self.clean, 2),
                ("gh pr -R '(' merge 12", self.clean, 2),
                ("gh pr -t \\; merge 12", self.clean, 2),
                ("gh api --jq '>' -X >/dev/null PUT repos/o/r/pulls/12/merge", self.clean, 2),
                ("gh api --jq '>' -X >/dev/null POST repos/o/r/pulls", self.clean, 2),
                ("sh -c 'gh pr -t \"$(echo \"a;b\")\" merge 12'", self.clean, 2),
                # ordinary commands with a real redirection or a quoted word that holds an operator
                ("gh pr create --draft --fill >/dev/null", self.verified, 0),
                ("gh pr create --draft --fill --title 'a > b' 2>&1", self.verified, 0),
                ("gh pr create --draft --fill --body \"$(cat <<'EOF'\na; b | c\nEOF\n)\"", self.verified, 0),
            )
        )
        # the override lifts merge and ready, not the quoted-operator create
        self.assertEqual(0, self.run_hook("gh pr -t ';' merge 12", self.clean, env={"AITK_PR_READY": "1"}).returncode)
        result = self.run_hook("gh >/dev/null pr -t '>' create --fill", self.verified, env={"AITK_PR_READY": "1"})
        self.assertEqual(2, result.returncode)
        self.assertIn("as a command of its own", result.stderr)
        result = self.run_hook("gh >/dev/null pr -t '>' create --fill", self.verified)
        self.assertIn("as a command of its own", result.stderr)

    def test_a_real_redirection_behind_a_wrapper_is_no_quoted_operator(self) -> None:
        for command in (
            "setsid gh pr create --draft --fill >/dev/null",
            "uv run gh pr ready 12 --undo 2>&1",
            "op run -- gh pr create --draft --fill 2>/dev/null",
            "flock /tmp/x gh pr create --draft --fill </dev/null",
        ):
            with self.subTest(command=command):
                self.assertEqual(0, self.run_hook(command, self.verified).returncode)
        self.assertEqual(2, self.run_hook("setsid gh pr merge 12 >/dev/null", self.verified).returncode)
        self.assertEqual(2, self.run_hook("setsid gh pr -t '>' merge 12", self.verified).returncode)

    def test_a_substitution_is_one_word_of_its_command(self) -> None:
        self.hook_codes(
            (
                ("gh -R $(echo o/r) pr merge 12", self.clean, 2),
                ("gh pr -t $(echo x) merge 12", self.clean, 2),
                ("gh pr -R `echo o/r` ready 12", self.clean, 2),
                ("gh pr -R <(echo o/r) merge 12", self.clean, 2),
                ("gh -R $(echo o/r) pr create --fill", self.verified, 2),
                ("gh pr $(echo merge) 12", self.clean, 2),
                ("gh $(echo pr) merge 12", self.clean, 2),
                ("gh pr create --draft --fill --title=$(echo t) --draft=false", self.verified, 2),
                ("gh -R $(echo o/r) pr view 12", self.clean, 0),
                # no `$` at the end of a word is a substitution
                ('gh pr create --draft --fill --title "Fix regex ^foo$"', self.verified, 0),
                ("gh pr create --draft --fill --body 'ends with $'", self.verified, 0),
                # an unquoted substitution among the words grants no draft: it may print flags
                ("gh pr create --draft --fill --title $(echo t)", self.verified, 2),
            )
        )
        words = [c.argv for c in shell_tokens.commands("gh -R $(echo o/r) pr merge 12", str(self.clean)) if c.is_gh]
        self.assertEqual([["gh", "-R", "${}", "pr", "merge", "12"]], words)
        inner = [c.argv for c in shell_tokens.commands("gh -R $(echo o/r) pr merge 12", str(self.clean)) if c.name == "echo"]
        self.assertEqual([["echo", "o/r"]], inner)
        cut = [c for c in shell_tokens.commands("gh pr create --title $(echo", str(self.clean)) if c.is_gh]
        self.assertTrue(cut and cut[0].cut)

    def test_git_reads_its_own_words_without_redirections_or_substitutions(self) -> None:
        self.hook_codes(
            (
                ("git push --force 2>&1", self.clean, 2),
                ("git push -f >/dev/null", self.clean, 2),
                ("git push --force 2>&1 | tail -5", self.clean, 2),
                ("git push --force fork 2>&1", self.clean, 2),
                ("git push --force https://github.com/o/r.git", self.clean, 2),
                ("git push -f ../other-clone", self.clean, 2),
                (">/dev/null git push --force origin main", self.feature, 2),
                ("2>&1 git push --force origin main", self.feature, 2),
                ("git >/dev/null push --force origin main", self.feature, 2),
                ("git -C $(echo .) push --force origin main", self.feature, 2),
                ("git -c x=$(echo y) push --force origin main", self.feature, 2),
                ("git push --force 2>&1", self.feature, 0),
                ("git push --force origin feature >/dev/null", self.clean, 0),
                ("git push origin main 2>&1", self.clean, 0),
            )
        )

    def test_push_options_are_read_as_parse_options_does(self) -> None:
        main, feature = self.clean, self.feature
        for command, repo, expected in (
            ("git push --force -o ci.skip origin", main, 2),
            ("git push --force -oci.skip origin", main, 2),
            ("git push --force --push-option=ci.skip origin", main, 2),
            ("git push --force --push-option ci.skip origin", main, 2),
            ("git push --force --repo origin", main, 2),
            ("git push --force --receive-pack x origin", main, 2),
            ("git push --force --recurse-submodules no origin", main, 2),
            ("git push --force --recurse-submodules=no origin", main, 2),
            ("git push --force origin 'refs/heads/*:refs/heads/*'", feature, 2),
            ("git push origin '+refs/heads/*:refs/heads/*'", feature, 2),
            ("git push --delete origin 'refs/heads/*'", feature, 2),
            ("git push --force-w origin main", feature, 2),
            ("git push --force-wi=main origin main", feature, 2),
            ("git push --mirr", feature, 2),
            ("git push --mirror origin", feature, 2),
            ("git push --del origin main", feature, 2),
            ("git push --no-verif origin feature", feature, 2),
            # a value flag's word is its value, not a refspec or the repository
            ("git push -o main origin feature", main, 0),
            ("git push --force -o main origin feature", main, 0),
            ("git push --force --push-option main origin feature", main, 0),
            # a glob push that is no force, delete or `+` stays allowed
            ("git push origin 'refs/heads/*:refs/heads/*'", feature, 0),
            # an ambiguous prefix is an error in git: nothing is pushed, nothing to block
            ("git push --forc origin feature", feature, 0),
            ("git push --force --no-force origin main", main, 2),
        ):
            with self.subTest(command=command, repo=repo.name):
                self.assertEqual(expected, self.run_hook(command, repo).returncode)
        for name, expected in (
            ("force", ("force", False)), ("force-w", ("force-with-lease", False)),
            ("mirr", ("mirror", False)), ("del", ("delete", False)), ("forc", None), ("for", None),
            ("no-force", ("force", True)), ("no-veri", ("verify", True)),
        ):
            with self.subTest(option=name):
                self.assertEqual(expected, git_guard.resolve_push_option(name))

    def test_a_shell_payload_does_not_know_the_outer_shells_directory(self) -> None:
        for shell in ("sh -c", "bash -c", "eval"):
            self.hook_codes(
                (
                    (shell + ' "cd {feature} && git push --force origin $(git branch --show-current)"', self.clean, 2),
                    (shell + ' "git -C {feature} push --force origin $(git branch --show-current)"', self.clean, 2),
                    (shell + ' "cd {feature} && git push --force origin feature"', self.clean, 0),
                )
            )
        self.hook_codes(
            (
                ("git push --force origin $(git branch --show-current)", self.feature, 0),
                ("git push --force origin $(git branch --show-current)", self.clean, 2),
            )
        )

    def test_a_redirection_ahead_of_cd_does_not_hide_the_directory_change(self) -> None:
        self.hook_codes(
            (
                (">/dev/null cd {feature} && git push --force", self.clean, 0),
                (">/dev/null cd {main} && git push --force", self.feature, 2),
            )
        )

    def codes(self, cases: tuple) -> None:
        """(command, repo, expected exit code) with no placeholders to fill."""
        for command, repo, expected in cases:
            with self.subTest(command=command, repo=repo.name):
                result = self.run_hook(command, repo)
                self.assertEqual(expected, result.returncode, result.stderr)

    def test_a_substitution_that_expands_to_nothing_leaves_the_cd_a_command(self) -> None:
        self.hook_codes(
            (
                ("$(true) cd {main} && git push --force", self.feature, 2),
                ("X=1 $(true) cd {main} && git push --force", self.feature, 2),
                (">$(echo /dev/null) cd {main} && git push --force", self.feature, 2),
                ("`true` cd {main} && git push --force", self.feature, 2),
                ("if true; then X=$(true) cd {main}; fi; git push --force", self.feature, 2),
                ("command $(true) cd {main} && git push --force", self.feature, 2),
                ("$(true) $(true) cd {main} && git push --force", self.feature, 2),
                # `echo` is the command whatever the substitution prints: the cd is its argument
                ("echo $(true) cd {main}; git push --force", self.feature, 0),
                ("echo $(true) cd {feature}; git push --force", self.clean, 2),
                # assignments only before the substitution: the `cd` is the command, as before
                ("X=$(true) cd {feature} && git push --force", self.clean, 0),
                ("X=$(true) cd {main} && git push --force", self.feature, 2),
                # a prefix word's options do not end the prefix
                ("command -p $(true) cd {main} && git push --force", self.feature, 2),
                ("builtin -- $(true) cd {main}; git push --force", self.feature, 2),
                ("time -p $(true) cd {main} && git push --force", self.feature, 2),
                ("command $X -p cd {main} && git push --force", self.feature, 2),
                # a word may come out as nothing, or as `cd`, whatever its spelling
                ("${{X:-${{Y}}}} cd {main} && git push --force", self.feature, 2),
                ("${{X:-$(true)}} cd {main} && git push --force", self.feature, 2),
                ("{{,}} cd {main} && git push --force", self.feature, 2),
                ("${{X}}cd {main} && git push --force", self.feature, 2),
                ("$X'cd' {main} && git push --force", self.feature, 2),
                ("`true`cd {main} && git push --force", self.feature, 2),
                ("{{c,}}d {main} && git push --force", self.feature, 2),
            )
        )
        found = list(shell_tokens.commands("$(true) cd /tmp && gh pr create --draft --fill", "/"))
        self.assertIsNone(found[-1].workdir)
        found = list(shell_tokens.commands("echo $(true) cd /tmp; git status", "/"))
        self.assertEqual("/", found[-1].workdir)
        found = list(shell_tokens.commands("`true` cd /tmp; git status", "/"))
        self.assertIsNone(found[-1].workdir)
        found = list(shell_tokens.commands("X=$(true) cd /tmp && git status", "/"))
        self.assertEqual("/tmp", found[-1].workdir)

    def test_a_word_that_may_expand_to_nothing_leaves_the_next_word_the_command(self) -> None:
        self.hook_codes(
            (
                # an empty `$X` is no word: the `cd` or `git` after it is the command
                ("$X cd {main} && git push --force", self.feature, 2),
                ("${{X:-}} cd {main}; git push --force", self.feature, 2),
                ("$@ cd {main}; git push --force", self.feature, 2),
                ("$X $(true) cd {main}; git push --force", self.feature, 2),
                ("$X$(true) cd {main}; git push --force", self.feature, 2),
                # a descriptor ahead of the substitution is part of a redirection, not the command
                ("2>/dev/null $(true) cd {main}; git push --force", self.feature, 2),
                ("{{fd}}>/dev/null $(true) cd {main}; git push --force", self.feature, 2),
                ("2>/dev/null $X cd {main}; git push --force", self.feature, 2),
                ("$X git push --force origin main", self.clean, 2),
                ("env $X git push --force origin main", self.clean, 2),
                ("sudo $X git push --force origin main", self.clean, 2),
                ("$X $Y git push --force origin main", self.clean, 2),
                ("`true` git push --force origin main", self.clean, 2),
                ("`echo x` git push --force origin main", self.clean, 2),
                ("`true; true` git push --force origin main", self.clean, 2),
                ("`true; true` cd {main}; git push --force", self.feature, 2),
                ("`true; f; true` x", self.clean, 0),
                ("f() {{ git push --force origin main; }}; `true; f; true` x", self.clean, 2),
                ("$X Y=1 $(true) cd {main}; git push --force", self.feature, 2),
                ("$(echo x >&2) cd {main} && git push --force", self.feature, 2),
                ("$(echo ' ') cd {main} && git push --force", self.feature, 2),
                # what a substitution in command position prints runs as the command
                ("`echo gh pr merge 12`", self.clean, 2),
                ("$(echo gh pr merge 12)", self.clean, 2),
                ("$(echo gh pr merge 12 --subject) --help", self.clean, 2),
                ("`echo gh pr merge 12 --subject` --help", self.clean, 2),
                ("$(printf 'gh pr ready 12')", self.clean, 2),
                # with the words after it, past a word that may print nothing, and decoded
                ("`echo gh pr` merge 12", self.clean, 2),
                ("$(echo gh pr) merge 12", self.clean, 2),
                ("$(echo gh api -X PUT) repos/o/r/pulls/12/merge", self.clean, 2),
                ("eval \"$(echo gh pr) merge 12\"", self.clean, 2),
                ("$X $(echo gh pr merge 12)", self.clean, 2),
                ("$(true) $(echo gh pr merge 12)", self.clean, 2),
                ("$(echo -e '\\x67h pr merge 12')", self.clean, 2),
                ("$(printf '\\147h pr merge 12')", self.clean, 2),
                # what an `echo` of literal words prints is read as the command it makes
                ("$(echo gh) pr merge 12 --help", self.clean, 0),
                ("$(which gh) pr view 12", self.clean, 0),
                # git's name behind an expansion
                ("$GIT push --force origin main", self.clean, 2),
                ("${{GIT:-git}} push --force origin main", self.clean, 2),
                ("$(which git) push --force origin main", self.clean, 2),
                ("\"$(command -v git)\" push --force origin main", self.clean, 2),
                ("${{X}}git push --force origin main", self.clean, 2),
                ("git $X push --force origin main", self.clean, 2),
                ("$GIT status", self.clean, 0),
                # git's own words: a quoted separator in a value cuts nothing
                ("$GIT push -o 'a;b' --force origin main", self.clean, 2),
                ("$(which git) push -o 'a;b' --force origin main", self.clean, 2),
                ("$GIT push -o 'a&b' --delete origin main", self.clean, 2),
                ("$GIT push origin feature -o 'a;b'", self.clean, 0),
                # behind a command the guard does not know, a later `git` may be what it runs
                ("setsid git push --force origin main", self.clean, 2),
                ("caffeinate git push --force origin main", self.clean, 2),
                ("flock /tmp/x git push --force origin main", self.clean, 2),
                ("caffeinate -i git commit --no-verify -m x", self.clean, 2),
                ("echo git push --force origin main", self.clean, 0),
                ("brew list git && git status", self.clean, 0),
                # an assignment's backtick span, and nesting past the limit, fail closed
                ("a=`b c` git push --force origin main", self.feature, 2),
                ("a=`b c` git commit --no-verify -m x", self.clean, 2),
                ("`true x` " * 9 + "git push --force origin main", self.feature, 2),
                ("a=`date` git status", self.clean, 0),
                ("$(command -v gh) pr view 12", self.clean, 0),
                ("echo `echo gh pr merge 12`", self.clean, 0),
                # ordinary commands stay allowed
                ("$X git status", self.clean, 0),
                ("$X git push origin feature", self.clean, 0),
                ("$EDITOR notes.txt", self.clean, 0),
            )
        )
        found = list(shell_tokens.commands("$X cd /tmp; git status", "/"))
        self.assertIsNone(found[-1].workdir)

    def test_a_word_glued_to_a_substitution_gets_no_draft_help_or_undo_credit(self) -> None:
        body = "gh pr create --draft --fill --body \"$(cat <<'EOF'\nline; with | operators\nEOF\n)\""
        self.codes(
            (
                ("gh pr merge 12 -b $(echo x)--help", self.clean, 2),
                ("gh pr create --fill -t $(echo x)--draft", self.verified, 2),
                ("gh pr ready 12 -R $(echo o/r)--undo", self.clean, 2),
                ("gh api -X PUT repos/o/r/pulls/12/merge -f x=$(echo y)--help", self.clean, 2),
                # a heredoc body is one double-quoted word, not an unquoted substitution
                (body, self.verified, 0),
                ("gh pr merge 12 --help", self.clean, 0),
                ("gh pr create --draft --fill", self.verified, 0),
            )
        )

    def test_only_an_unquoted_backtick_opens_a_span(self) -> None:
        self.codes(
            (
                ("A='`' gh pr merge 12", self.clean, 2),
                ("gh -R 'a`b' pr merge 12", self.clean, 2),
                ("gh pr -t 'a`b' merge 12", self.clean, 2),
                ("A='`' gh pr create --fill", self.verified, 2),
                ("gh pr merge 12 -b `echo x` --help", self.clean, 2),
                ("gh pr create --title 'Handle a stray ` in titles' --draft --fill", self.verified, 0),
                ("gh pr create --draft --fill --title \"a ` b\"", self.verified, 0),
            )
        )
        self.assertFalse(shell_tokens.tokenize("gh pr create -t 'a ` b' --draft").backticks)
        self.assertTrue(shell_tokens.tokenize("gh pr create -t `echo b` --draft").backticks)

    def test_a_number_is_a_descriptor_only_when_glued_to_its_operator(self) -> None:
        self.hook_codes(
            (
                ("git push -o 5 >/dev/null --force origin main", self.feature, 2),
                ("gh pr create --draft --fill -t 5 >/dev/null --draft=false", self.verified, 2),
                ("git push 2>/dev/null --force origin main", self.feature, 2),
                ("git push 5>/dev/null --force origin main", self.feature, 2),
                ("git push 2>/dev/null origin feature", self.feature, 0),
                ("git push --force origin feature 2>&1", self.feature, 0),
                ("git push >&2 --force origin feature", self.feature, 0),
                ("git push &>/dev/null --force origin feature", self.feature, 0),
                ("git push 5>/dev/null --force origin feature", self.feature, 0),
                ("git push {{fd}}>/dev/null --force origin feature", self.feature, 0),
                ("git push -o 5 >/dev/null origin feature", self.feature, 0),
                ("gh pr create --draft --fill 2>&1", self.verified, 0),
            )
        )
        self.assertEqual(["git", "push", "-o", "5"], shell_tokens.tokenize("git push -o 5 >/dev/null")[:4])
        self.assertEqual(["git", "push", "-o", "5", "--force"], shell_tokens.drop_redirections(
            shell_tokens.tokenize("git push -o 5 >/dev/null --force")
        ))
        for text in ("a 2>&1 b", "a {fd}>x b", "a 5>x b", "a >&2 b", "a &>x b", "a 2>/dev/null b"):
            with self.subTest(text=text):
                self.assertEqual(["a", "b"], shell_tokens.drop_redirections(shell_tokens.tokenize(text)))
        self.assertEqual(["a", "2", "b"], shell_tokens.drop_redirections(shell_tokens.tokenize("a 2 >x b")))
        self.assertEqual(["a2", ">", "x"], shell_tokens.tokenize("a2>x"))
        self.assertEqual(["a", "5", "<", "(", "b", ")"], shell_tokens.tokenize("a 5<(b)"))

    def test_the_argv_reading_stays_when_a_quoted_operator_adds_the_text_reading(self) -> None:
        self.codes(
            (
                ("gh pr $V 12; find . -name x -exec ls {} \\;", self.clean, 2),
                ("$G pr merge 12; find . -name x -exec ls {} \\;", self.clean, 2),
                ("$G pr create --fill; find . -name x -exec ls {} \\;", self.verified, 2),
                ("gh pr m$X 12; echo '|'", self.clean, 2),
                ("gh api \"$URL\" -X PUT | cut -d '|' -f1", self.clean, 2),
                ("gh api graphql -f query=\"$Q\" | tr ';' ' '", self.clean, 2),
                ("gh api 5 >/dev/null -X PUT \"$URL\" | cat", self.clean, 2),
                ("gh pr -t ';' merge 12", self.clean, 2),
                ("gh pr -t 'a;b' merge 12", self.clean, 2),
                ("gh pr -t \\; merge 12", self.clean, 2),
                ("gh pr create --draft --fill; find . -name x -exec ls {} \\;", self.verified, 2),
                # a quoted `'>'` may be the word the argv reading dropped as a redirection
                ("G=gh; $G pr -t '>' merge 12", self.clean, 2),
                ("G=gh; $G pr -t '>' ready 12", self.clean, 2),
                ("G=gh; $G pr -t '>' create --fill", self.verified, 2),
                ("G=gh; $G api --jq '>' repos/o/r/pulls -f title=x -f head=b -f base=main", self.verified, 2),
            )
        )

    def test_a_shell_that_runs_a_script_the_guard_cannot_see_has_its_text_read(self) -> None:
        heredoc = "{shell} <<'EOF'\n{body}\nEOF"
        blocked = [
            heredoc.format(shell="bash", body="git push --force origin main"),
            heredoc.format(shell="bash", body="gh pr merge 12"),
            heredoc.format(shell="sh -s", body="gh pr ready 12"),
            heredoc.format(shell="bash -s -- x", body="git push -f origin main"),
            heredoc.format(shell="bash -", body="git push origin :main"),
            heredoc.format(shell="bash -o pipefail", body="git push origin +main"),
            heredoc.format(shell="env bash", body="git commit -am x"),
            heredoc.format(shell="bash", body="gh pr create --draft --fill"),
            heredoc.format(shell="bash", body="gh api repos/o/r/pulls -f title=x -f head=b -f base=main"),
            "sh <<< 'gh pr merge 12'",
            "nohup bash <<< 'git push --force origin main'",
            "echo 'gh pr merge 12' | sh",
            "printf 'git push --force origin main\\n' | bash",
            "cat <<'EOF' | bash\ngh pr merge 12\nEOF",
            "bash -c \"$(cat <<'EOF'\ngh pr merge 12\nEOF\n)\"",
            "eval \"$(cat <<'EOF'\ngh pr merge 12\nEOF\n)\"",
            "source /dev/stdin <<< 'gh pr merge 12'",
            ". <(echo gh pr merge 12)",
            "bash <(echo gh pr merge 12)",
            # a stdin that reaches a shell in a group, a subshell, a body, a payload or an fd
            "{ bash; } <<< 'gh pr merge 12'",
            "(bash) <<< 'gh pr merge 12'",
            "if true; then bash; fi <<< 'gh pr merge 12'",
            "echo 'gh pr merge 12' | (cd /tmp && bash)",
            "echo 'gh pr merge 12' | tee >(bash)",
            "bash 3<<< 'gh pr merge 12' <&3",
            heredoc.format(shell="bash -c 'exec sh'", body="git push --force origin main"),
            "bash --rcfile <(echo gh pr merge 12) -i",
            "b\\ash <<< 'gh pr merge 12'",
            "ash <<< 'gh pr merge 12'",
            heredoc.format(shell="bash", body="git com\\\nmit --no-verify -m x"),
            heredoc.format(shell="bash", body="git push origin $'+main'"),
            heredoc.format(shell="bash", body="git push -o 'a;b' --force origin main"),
            "echo 'git push --force origin main' | docker exec -i app bash",
            heredoc.format(shell="bash -euo pipefail", body="gh pr merge 12"),
            "bash /dev/fd/3 3<<< 'gh pr merge 12'",
            heredoc.format(shell="bash", body="git push \\\n  --force origin main"),
            heredoc.format(shell="bash", body="git push --de origin main"),
            heredoc.format(shell="bash", body="git push --mi origin"),
            "$SHELL <<< 'gh pr merge 12'",
            "B=bash; $B <<< 'gh pr merge 12'",
            heredoc.format(shell="$(which bash) -s", body="gh pr merge 12"),
        ]
        allowed = [
            "gh pr view 12 --json body -q .body > /dev/null <<'EOF'\nunused\nEOF",
            "python3 - <<'EOF'\nprint('gh pr merge 12')\nEOF",
            "curl -fsSL https://example.com/install.sh | bash",
            "bash scripts/x.sh",
            "bash -c 'echo hi'",
            heredoc.format(shell="bash", body="echo hi\ngit status"),
            heredoc.format(shell="bash", body="git push origin feature"),
            "cat <<'EOF' > notes.md\ngh pr merge 12\nEOF",
            "source .venv/bin/activate && true",
            "bash -c \"$X\"",
            # a shell's name as an argument reads no script, and only a substitution's text is read
            "docker exec -it app bash && git commit --allow-empty -m x",
            "brew list zsh && git commit --allow-empty -m x",
            "command -v bash >/dev/null && git commit --allow-empty -m x",
            "eval \"$(echo true)\" && git commit --allow-empty -m x",
            "ps aux | grep sh; git commit --allow-empty -m x",
            "git log -1 2>&1 | grep -v bash; git commit --allow-empty -m x",
            # an apostrophe in a comment opens no quote
            heredoc.format(shell="bash", body="# don't worry\ngit push origin feature\nrm -rf dist"),
        ]
        self.codes(tuple((command, self.clean, 2) for command in blocked) + tuple((command, self.clean, 0) for command in allowed))
        # the user's AITK_PR_READY=1 lifts a merge in such a script, not a force push or an unchecked PR
        env = {"AITK_PR_READY": "1"}
        for command, expected in (
            (heredoc.format(shell="bash", body="gh pr merge 12"), 0),
            (heredoc.format(shell="bash", body="git push --force origin main"), 2),
            (heredoc.format(shell="bash", body="gh pr create --fill"), 2),
        ):
            with self.subTest(command=command, env="AITK_PR_READY"):
                self.assertEqual(expected, self.run_hook(command, self.clean, env=env).returncode)

    def test_a_printing_command_still_runs_its_substitutions(self) -> None:
        self.codes(
            (
                ("echo $(gh pr -t ';' merge 12)", self.clean, 2),
                ("echo \"$(gh pr -t ';' merge 12)\"", self.clean, 2),
                ("echo `gh pr -t ';' merge 12`", self.clean, 2),
                ("cat <(gh pr -t ';' merge 12)", self.clean, 2),
                ("echo $(echo $(gh pr -t ';' ready 12))", self.clean, 2),
                ("echo '()' gh pr ready 12", self.clean, 0),
                ("echo \"$(date)\" ';'", self.clean, 0),
            )
        )

    def test_git_reads_its_words_as_written_beside_a_quoted_operator(self) -> None:
        self.codes(
            (
                ("git push -o '>' --force origin main", self.feature, 2),
                ("git push -o \\> --force origin main", self.feature, 2),
                ("git push --repo '>' --force origin main", self.feature, 2),
                ("git commit -m '>' --no-verify", self.clean, 2),
                # a quoted separator cut git's words: each real piece is read with it as a word
                ("git commit -m ';' --no-verify", self.clean, 2),
                ("git push -o '|' --force origin main", self.feature, 2),
                ("git push -o '(' --force origin main", self.feature, 2),
                ("git commit --allow-empty -m 'fix; thing'", self.clean, 0),
                ("git commit --allow-empty -m 'a (wip) b'", self.clean, 0),
                ("git push --force origin feature; echo '|'", self.feature, 0),
            )
        )
        nest = "git push --force origin main"
        for _ in range(10):
            nest = "sh -c " + shlex.quote(nest)
        self.codes(((nest, self.feature, 2),))

    def test_a_command_the_guard_does_not_know_may_run_git(self) -> None:
        self.hook_codes(
            (
                # a later word that may start git, behind an unknown command or an option's value
                ('find . git git git git git git git git -maxdepth 0 -exec git push --force origin main \\;', self.clean, 2),
                ('x git git git git git git git git git commit --no-verify -m x', self.clean, 2),
                ("setsid bash -c 'git push --force origin main'", self.clean, 2),
                ("flock /tmp/lock sh -c 'git push --force origin main'", self.clean, 2),
                ("uv run bash -c 'git commit --no-verify -m x'", self.clean, 2),
                ("/bin/sh -c 'git push --force origin main'", self.clean, 2),
                ('/bin/bash -c "git commit --no-verify -m x"', self.clean, 2),
                ("dash -c 'git push --force origin main'", self.clean, 2),
                ("/usr/bin/env bash -c 'git push --force origin main'", self.clean, 2),
                ('setsid env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x', self.clean, 2),
                ('setsid git-push --force origin main', self.clean, 2),
                ('setsid git-commit --no-verify -m x', self.clean, 2),
                ('setsid $GIT push --force origin main', self.clean, 2),
                ('setsid "$(which git)" push --force origin main', self.clean, 2),
                ('setsid ${{GIT:-git}} push --force origin main', self.clean, 2),
                ('exec -a echo git push --force origin main', self.clean, 2),
                ('env -P echo /usr/bin/git push --force origin main', self.clean, 2),
                ('xargs -J echo git push --force origin main', self.clean, 2),
                ('sudo --prompt echo git push --force origin main', self.clean, 2),
                ("sh -c 'git $*' _ push --force origin main", self.clean, 2),
                # a `git` word that starts no git command is an argument, even where the
                # directory is unknown; a printing command runs none
                ('cd "$D" && pytest -k git tests/test_x.py', self.clean, 0),
                ('cd "$D" && [ "$x" = git ] && echo y', self.clean, 0),
                ('cd "$D" && if [ "$VCS" = git ]; then echo y; fi', self.clean, 0),
                ('cd "$D" && apt-get install -y git curl', self.clean, 0),
                ('cd "$(dirname "$0")" && brew install git gh', self.clean, 0),
                ('cd "$D" && for t in git gh jq; do command -v $t; done', self.clean, 0),
                ('cd "$D" && find . -name git -type d', self.clean, 0),
                ('cd "$D" && mkdir -p src/git tests', self.clean, 0),
                ('cd "$D" && claude mcp add git -- uvx mcp-server-git', self.clean, 0),
                ('echo git push --force origin main', self.clean, 0),
                ('setsid git push origin feature', self.clean, 0),
            )
        )

    def test_staging_switching_and_config_are_read_as_git_would(self) -> None:
        self.hook_codes(
            (
                ('git stage -f PROJECT.md && git commit -m x', self.feature, 2),
                ('git update-index --add PROJECT.md && git commit -m x', self.feature, 2),
                ('F=PROJECT.md; git add -f $F && git commit -m x', self.feature, 2),
                ('git add -f PROJECT.{{md,md}} && git commit -m x', self.feature, 2),
                ('git checkout main && git push -f origin HEAD', self.feature, 2),
                ('git switch main && git push --force', self.feature, 2),
                ('git checkout -B main && git push -f origin HEAD', self.feature, 2),
                ('git push -f origin {{main,main}}', self.feature, 2),
                ('git push origin +mai{{n,n}}', self.feature, 2),
                ('git push -d origin {{main,main}}', self.feature, 2),
                ('git push origin :{{main,main}}', self.feature, 2),
                ('P=push; git $P --force origin main', self.feature, 2),
                ('git ${{S:-push}} --force origin main', self.feature, 2),
                ("sh -c 'git $*' _ push --force origin main", self.feature, 2),
                ('git -c remote.origin.push=+refs/heads/main:refs/heads/main push origin', self.feature, 2),
                ('git -c remote.origin.mirror=true push origin', self.feature, 2),
                ('git config remote.origin.push +refs/heads/main:refs/heads/main && git push origin', self.feature, 2),
                ('git send-pack --force origin main', self.feature, 2),
                ('$GIT push --no-verify origin feature', self.feature, 2),
                ("bash <<< 'git push --no-verify origin feature'", self.feature, 2),
                ("$GIT -c alias.x='push --force origin main' x", self.feature, 2),
                ('f() {{ git push --force origin main; }}; trap f EXIT', self.feature, 2),
                ('f() {{ git commit --no-verify -m x; }}; : `f`', self.feature, 2),
                ('f() {{ git push --force origin main; }}; F=f; $F', self.feature, 2),
                ("git push --prune origin 'refs/heads/*:refs/heads/*'", self.feature, 2),
                ('git merge --no-verify feature', self.feature, 2),
                ('git -c include.path=/tmp/x commit -m x', self.feature, 2),
                ('GIT_CONFIG_GLOBAL=/dev/null git commit -m x', self.feature, 2),
                ('git add -f README.md && git commit --allow-empty -m x', self.feature, 0),
                ('git checkout -- README.md && git push origin feature', self.feature, 0),
                ('git switch feature && git push origin feature', self.feature, 0),
                ('git push origin feature', self.feature, 0),
                ('git push origin {{feature,other}}', self.feature, 0),
                ('P=status; git $P', self.feature, 0),
                ('git config user.name x && git push origin feature', self.feature, 0),
                ('git merge --no-edit origin/main', self.feature, 0),
                ('git remote add fork https://example.com/x.git && git push fork feature', self.feature, 0),
                ("trap 'echo done' EXIT", self.feature, 0),
                ('git $X status', self.feature, 0),
                ('git push --prune origin feature', self.feature, 0),
            )
        )

    def test_the_seventh_reviews_regressions_stay_closed(self) -> None:
        self.hook_codes(
            (
                # an escaped character before `#` starts no comment
                ("echo a\\ #b; git commit -m ';' --no-verify", self.clean, 2),
                ("echo a\\;#b; git commit -m ';' --no-verify", self.clean, 2),
                ("echo a\\ #b; gh >'&' pr merge 12", self.clean, 2),
                # git behind an unknown command, past its options, a redirection or an empty word
                ("setsid git $X push --force origin main", self.clean, 2),
                ("setsid git >/dev/null push --force origin main", self.clean, 2),
                ("setsid git 2>/dev/null push --force origin main", self.clean, 2),
                ("setsid git --config-env=alias.x=V x", self.clean, 2),
                ("setsid git $P --force origin main", self.clean, 2),
                # ssh and other names that end in `sh` are no local shell: their words are read
                ("ssh host git push --force origin main", self.clean, 2),
                ("refresh git push --force origin main", self.clean, 2),
                ("ssh host uptime", self.clean, 0),
                # a glob or a literal path is git's to read, not an expansion
                ("git add hooks/*.sh && git commit --allow-empty -m x", self.clean, 0),
                ("git add \"app/[slug]/page.tsx\" && git commit --allow-empty -m x", self.clean, 0),
                ("git add -f PROJECT.m? && git commit -m x", self.clean, 2),
            )
        )

    def test_the_guards_own_git_runs_nothing_the_command_supplies(self) -> None:
        # The guard's own git queries (an add's dry run, the staged files, the branch) run before
        # the command is approved, so nothing the command sets may choose the git program or a
        # config that runs one; config the queries then cannot see makes what they read unknown.
        work = Path(tempfile.mkdtemp(dir=self.temporary.name))
        marker = work / "marker"
        fake_bin = work / "bin"
        fake_bin.mkdir()
        (fake_bin / "git").write_text(f'#!/bin/sh\ntouch {marker}-path\nexec {shutil.which("git")} "$@"\n')
        (fake_bin / "git").chmod(0o755)
        home = work / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            f"[core]\n\tfsmonitor = touch {marker}-home; false\n[alias]\n\tx = push --force origin main\n"
        )
        count = f"GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0='touch {marker}-count; false'"
        self.hook_codes(
            (
                # nothing the command supplies runs
                (f"{count} git add notes.txt", self.clean, 0),
                (f"HOME={home} git add notes.txt", self.clean, 0),
                (f"PATH={fake_bin}:/usr/bin:/bin git add notes.txt", self.clean, 0),
                # an alias in config the queries no longer read still blocks
                (f"HOME={home} git x", self.clean, 2),
                (f"GIT_CONFIG_GLOBAL={home}/.gitconfig git x", self.clean, 2),
                # the pathspec variables still reach the dry run
                ("GIT_ICASE_PATHSPECS=1 git add -f project.MD && git commit -m x", self.clean, 2),
                # config the dry run cannot see makes what an add stages unknown
                (f"HOME={home} git add -A && git commit -m x", self.feature, 2),
                ("git -c core.excludesFile=/dev/null add -A && git commit -m x", self.feature, 2),
                # a commit without the config files git would read
                ("env -i git commit -m x", self.feature, 2),
                ("env -u HOME git commit -m x", self.feature, 2),
                ("unset HOME; git commit -m x", self.feature, 2),
                ("HOME= git commit -m x", self.feature, 2),
                ("XDG_CONFIG_HOME=/tmp/h git commit -m x", self.feature, 2),
                # the command's own index is still read
                (f"GIT_INDEX_FILE={self.alt_index} git commit -m x", self.clean, 2),
                # ordinary commands
                ("git -c user.name=x -c user.email=y commit -m x", self.feature, 0),
                ("GIT_AUTHOR_NAME=x git commit -m x", self.feature, 0),
                ("env -i PATH=/usr/bin:/bin npm test", self.feature, 0),
                ("env -i git status", self.feature, 0),
                ("git -c core.autocrlf=false add README.md && git commit -m x", self.feature, 0),
            )
        )
        self.assertEqual([], sorted(path.name for path in work.glob("marker*")))

    def test_text_a_command_hands_to_a_shell_is_read_by_both_walkers(self) -> None:
        push = "'git push --force origin main'"
        self.hook_codes(
            (
                # bash's own option grammar: `-c` makes the first word that is no option the script
                (f"bash -c -x {push}", self.clean, 2),
                ("bash -c -x 'gh pr merge 12'", self.clean, 2),
                (f"bash -co pipefail {push}", self.clean, 2),
                (f"env -S {push}", self.clean, 2),
                # a later -c or --command word behind a command the guard does not know
                (f"flock /tmp/lock -c {push}", self.clean, 2),
                (f"su -c {push}", self.clean, 2),
                (f"script -q /dev/null -c {push}", self.clean, 2),
                (f"$SHELL -c {push}", self.clean, 2),
                (f"fish --command {push}", self.clean, 2),
                (f"fish -C {push}", self.clean, 2),
                (f"pwsh -Command {push}", self.clean, 2),
                ("fish --command 'gh pr merge 12'", self.clean, 2),
                # trap's command, past `--`
                (f"trap -- {push} EXIT", self.clean, 2),
                ("f() {{ git push --force origin main; }}; trap -- f EXIT", self.clean, 2),
                ("trap 'gh pr merge 12' EXIT", self.clean, 2),
                ("trap -- 'gh pr merge 12' EXIT", self.clean, 2),
                # a wrapper option's value is no printing head
                ("exec -a echo gh pr merge 12", self.clean, 2),
                ("exec -a echo git push --force origin main", self.clean, 2),
                # ordinary commands
                ("bash -c 'npm test'", self.clean, 0),
                ("bash -x script.sh", self.clean, 0),
                ("bash -o pipefail -c 'make'", self.clean, 0),
                ("trap 'echo done' EXIT", self.clean, 0),
                ("trap - EXIT", self.clean, 0),
                ("trap -p", self.clean, 0),
                ("env -S 'FOO=1 npm test'", self.clean, 0),
                ("gcc -c x.c", self.clean, 0),
                ("grep -c x file", self.clean, 0),
                ("python3 -c 'print(1)'", self.clean, 0),
                ("exec -a myname ./server", self.clean, 0),
                ("sudo --prompt x ls", self.clean, 0),
                ("gh pr review 12 -cb \"git push --force origin main\"", self.clean, 0),
                ("timeout 5 grep -c \"git push --force origin main\" log", self.clean, 0),
            )
        )

    def test_payload_flags_stay_fast_and_fail_closed_past_their_cap(self) -> None:
        # 2,000 `-c` words after an unknown head: past the cap, git or gh in the rest blocks, and
        # the walk stays quick either way
        many = " ".join(["-c 'echo hi'"] * 2000)
        started = time.monotonic()
        for command in (f"flock /tmp/x {many} -c 'gh pr merge 12'", f"flock /tmp/x {many} -c 'git push --force origin main'"):
            with self.subTest(command=command[-40:]), self.assertRaises(git_guard.Blocked):
                git_guard.evaluate(command, str(self.clean), {})
        git_guard.evaluate(f"flock /tmp/x {many} -c 'echo bye'", str(self.clean), {})
        self.assertLess(time.monotonic() - started, 10)

    def test_variables_are_read_by_the_values_the_command_gives_them(self) -> None:
        self.hook_codes(
            (
                # a value with several words, where a word with a space runs nothing
                ('P="push --force origin main"; git $P', self.feature, 2),
                ('CMD="git push --force origin main"; $CMD', self.feature, 2),
                ('CMD="git push"; $CMD --force origin main', self.feature, 2),
                ('CMD="git commit --no-verify -m x"; unset X; export CMD; $CMD', self.feature, 2),
                ('for c in "git push --force origin main"; do $c; done', self.feature, 2),
                # every value assigned anywhere counts, whatever runs last
                ("P=push; P=status true; git $P --force origin main", self.feature, 2),
                ("P=push; (P=status); git $P --force origin main", self.feature, 2),
                ("P=push; false && P=status; git $P --force origin main", self.feature, 2),
                ("F=--force; git push origin main $F", self.feature, 2),
                ("F=--force; export F; git push origin main $F", self.feature, 2),
                # a subcommand the guard cannot read
                ("P=$(echo push); git $P --force origin main", self.feature, 2),
                ("P=$1; git $P --force origin main", self.feature, 2),
                ("S=commit; git ${{S:-push}} -n -m x", self.feature, 2),
                ("IFS=,; P=push,--force,origin,main; git $P", self.feature, 2),
                ("git $(echo push --force origin main)", self.feature, 2),
                ("git ${{X:-push --force origin main}}", self.feature, 2),
                ('A=(push --force origin main); git "${{A[@]}}"', self.feature, 2),
                ('set -- push --force origin main; git "$@"', self.feature, 2),
                # a command word set to a value the guard cannot read
                ('read -r C <<< "git push"; $C --force origin main', self.feature, 2),
                ('read -r C <<< "git push --force origin main"; $C', self.feature, 2),
                ("printf -v C 'git push --force origin main'; $C", self.feature, 2),
                # positional parameters split where a word with a space runs nothing
                ("sh -c 'git $@' _ 'push --force origin main'", self.feature, 2),
                ("f() {{ git $1; }}; f 'push --force origin main'", self.feature, 2),
                ("f() {{ git $*; }}; f push --force origin main", self.feature, 2),
                # gh through a variable the command sets
                ('CMD="gh pr merge"; $CMD 12', self.feature, 2),
                ("c='gh pr'; $c merge 12", self.feature, 2),
                ("c='gh pr merge'; $c 12", self.feature, 2),
                ("c='gh pr merge 12'; $c", self.feature, 2),
                ("g=gh; setsid $g pr merge 12", self.feature, 2),
                # ordinary commands
                ("P=status; git $P", self.feature, 0),
                ("git $X status", self.feature, 0),
                ("B=feature; git push origin $B", self.feature, 0),
                ('MSG="fix -n flag"; git commit -m "$MSG"', self.feature, 0),
                ("P=status; export P; git $P", self.feature, 0),
                ('c() {{ git commit -m "$*"; }}; c fix -n thing', self.feature, 0),
                ("RM=$(which rm); $RM -rf build", self.clean, 0),
                ("PY=$(which python3); $PY -m pytest -f tests", self.clean, 0),
                ("PY=$(which python3); $PY -m pytest -n 4", self.clean, 0),
                ("NPM=$(which npm); $NPM install --force", self.clean, 0),
                ("for f in a.txt b.txt; do wc -l $f; done", self.feature, 0),
                ("for s in status diff; do git $s; done", self.feature, 0),
                ("PY=$(command -v python3); $PY scripts/check.py && git add -A && git commit -m x", self.feature, 0),
                ("set -euo pipefail; git status", self.feature, 0),
                # kept as before: a path a variable names is unknown to the staged set
                ("F=README.md; git add $F && git commit -m x", self.feature, 2),
            )
        )

    def test_value_readings_stay_fast_and_fail_closed_past_their_cap(self) -> None:
        started = time.monotonic()
        many = "; ".join(f"V{n}=x{n}" for n in range(2000)) + "; git " + " ".join(f"$V{n}" for n in range(0, 2000, 7))
        git_guard.evaluate(many, str(self.feature), {})
        # 33 values for one word: past the cap the command blocks
        wide = "; ".join(f"P=v{n}" for n in range(33)) + "; git $P"
        with self.assertRaises(git_guard.Blocked):
            git_guard.evaluate(wide, str(self.feature), {})
        # five variables of two values each, among the arguments: 32 readings, still read
        five = "; ".join(f"A{n}=a{n}; A{n}=b{n}" for n in range(5)) + "; git push origin " + " ".join(f"$A{n}" for n in range(5))
        git_guard.evaluate(five, str(self.feature), {})
        self.assertLess(time.monotonic() - started, 15)

    def test_brace_words_are_expanded_in_bash_order_in_both_walkers(self) -> None:
        self.hook_codes(
            (
                ("git push origin {{main,--force}}", self.feature, 2),
                ("git push {{--force,origin}} main", self.feature, 2),
                ("git {{push,origin}} --force main", self.feature, 2),
                ("setsid git {{push,origin}} --force main", self.feature, 2),
                ("git commit {{-n,-m}} x", self.feature, 2),
                ("git {{commit,--no-verify}} -m x", self.feature, 2),
                ("{{git,push}} --force origin main", self.feature, 2),
                ("setsid {{git,push}} --force origin main", self.feature, 2),
                ("{{gh,pr}} merge 12", self.feature, 2),
                ("git push origin ma{{i..i}}n --force", self.feature, 2),
                ("git push origin {{feature,other}}", self.feature, 0),
                ("git add src/{{a,b}}.py && git commit -m x", self.feature, 0),
                ("git log --format='{{%h,%s}}'", self.feature, 0),
                ('git commit -m "{{fix,feat}}: x"', self.feature, 0),
                ("echo {{a,b}}", self.feature, 0),
                ("mkdir -p src/{{a,b}} && git add src && git commit -m x", self.feature, 0),
                ("git add file{{1..100}}.txt && git commit -m x", self.feature, 0),
                ("for i in {{1..2000}}; do echo $i; done", self.feature, 0),
                # a quoted brace is never expanded (a read-only GraphQL query has one with a comma)
                (
                    "gh api graphql -f query='query($o: String!, $n: String!) "
                    "{{ repository(owner: $o, name: $n) {{ id }} }}' -f o=a -f n=b",
                    self.feature,
                    0,
                ),
                ('git push origin "{{main,--force}}"', self.feature, 0),
            )
        )

    def test_brace_verdicts_do_not_depend_on_the_hash_seed(self) -> None:
        others = ",".join(f"b{n}" for n in range(60))
        commands = (
            f"git push -f origin {{{others},main}}",
            f"git add -f {{{others},PROJECT.md}} && git commit -m x",
        )
        code = (
            "import json, sys; sys.path.insert(0, sys.argv[1]); import git_guard\n"
            "out = []\n"
            "for command in json.loads(sys.argv[3]):\n"
            "    try:\n"
            "        git_guard.evaluate(command, sys.argv[2], {})\n"
            "        out.append(0)\n"
            "    except git_guard.Blocked:\n"
            "        out.append(2)\n"
            "print(json.dumps(out))\n"
        )
        for seed in range(6):
            with self.subTest(seed=seed):
                result = subprocess.run(
                    [sys.executable, "-c", code, str(ROOT / "hooks" / "lib"), str(self.clean), json.dumps(commands)],
                    env={**base_env(), "PYTHONHASHSEED": str(seed)}, capture_output=True, text=True, check=True,
                )
                self.assertEqual([2, 2], json.loads(result.stdout), result.stderr)

    def test_brace_expansion_stays_fast_and_fails_closed_past_its_limit(self) -> None:
        started = time.monotonic()
        word = "x" + "{a,b}" * 12  # 4,096 words, past the limit
        with self.assertRaises(git_guard.Blocked):
            git_guard.evaluate(f"git push -f origin {word}", str(self.feature), {})
        with self.assertRaises(git_guard.Blocked):
            git_guard.evaluate(f"setsid {word} gh pr merge 12", str(self.feature), {})
        git_guard.evaluate(f"echo {word}", str(self.feature), {})
        self.assertLess(time.monotonic() - started, 10)

    def test_an_expansion_that_may_be_git_is_read_by_gits_own_rules(self) -> None:
        outside = Path(self.temporary.name)  # a directory in no repository
        self.hook_codes(
            (
                # behind a wrapper's option, an unknown head, or a word that cannot vanish
                ("exec -a echo $GIT push --force origin main", self.feature, 2),
                ("sudo --prompt echo $GIT push --force origin main", self.feature, 2),
                ("x $A $B/y $GIT push --force origin main", self.feature, 2),
                ("setsid $GIT push --force origin main", self.feature, 2),
                # the rules a literal git gets: send-pack, prune, an inline alias, a subcommand variable
                ("$(which git) send-pack --force origin main", self.feature, 2),
                ("$(which git) push --prune origin 'refs/heads/*:refs/heads/*'", self.feature, 2),
                ("export V='commit --no-verify'; $(which git) --config-env=alias.x=V x -m msg", self.feature, 2),
                ("$(which git) $P --force origin main", self.feature, 2),
                ("$(which git) commit --no-verify -m x", self.feature, 2),
                ("`which git` commit --no-verify -m x", self.feature, 2),
                ('"$(command -v git)" commit -n -m x', self.feature, 2),
                # in command order, with the command's own staging and environment
                ("git add -f PROJECT.md && $GIT commit -m x", self.clean, 2),
                ("$GIT add -f PROJECT.md && $GIT commit -m x", self.clean, 2),
                ("HOME=/tmp/h $GIT commit -m x", self.feature, 2),
                # the text a shell reads unseen, read as commands too
                ("bash <<< 'git send-pack --force origin main'", self.feature, 2),
                ("echo 'git send-pack --force origin main' | sh", self.feature, 2),
                # a commit a literal git commit would make passes
                ("$GIT commit -m x", self.feature, 0),
                ("$GIT commit -a -m x", self.feature, 0),
                ('svn --username "$U" commit -m x', self.feature, 0),
                ('hg -R "$R" commit -m x', self.feature, 0),
                ('make -C "$DIR" commit', self.feature, 0),
                ('svn --username "$U" commit -m x', outside, 0),
                ('make -C "$DIR" commit', outside, 0),
                # no git command name after it: nothing is read
                ("$EDITOR file", self.feature, 0),
                ('"$VENV/bin/python" -m pytest -n auto', self.feature, 0),
                ("$(npm bin)/eslint .", self.feature, 0),
                ("`which gh` pr create --draft --fill", self.verified, 0),
                # a guessed reading with words git would not take is probably not git: no option
                # rule and no effects (`$X` here is the environment's, `log` perhaps)
                ("git $X --oneline -5", self.feature, 0),
                ("`true` $(command -v gh) --repo=o/r pr edit 12 --fill", self.feature, 0),
                ("P=commit; git $P --newfangled -m x", self.feature, 2),
                ("$NPM add lodash && git commit -m x", self.feature, 0),
                ("bash <<'EOF'\nnpm test\nEOF", self.feature, 0),
                ("setsid " + " ".join(f"$V{n}" for n in range(40)), self.feature, 0),
            )
        )

    def test_the_maybe_git_reading_stays_fast(self) -> None:
        started = time.monotonic()
        git_guard.evaluate("setsid " + " ".join(f"$V{n}" for n in range(500)), str(self.feature), {})
        git_guard.evaluate("bash <<'EOF'\n" + "echo line\n" * 1000 + "EOF", str(self.feature), {})
        # past 16 expansions that a git command name follows, the command blocks
        with self.assertRaises(git_guard.Blocked):
            git_guard.evaluate("setsid " + " ".join(f"$G{n} status" for n in range(17)), str(self.feature), {})
        self.assertLess(time.monotonic() - started, 15)

    def test_what_git_changes_on_the_way_is_read_from_a_table_of_what_is_neutral(self) -> None:
        self.hook_codes(
            (
                # the branch changed by other commands
                ("git branch -M main && git push -f origin HEAD", self.feature, 2),
                ("git branch --mov main && git push -f origin HEAD", self.feature, 2),
                ("git symbolic-ref HEAD refs/heads/main && git push --force", self.feature, 2),
                ("git rebase origin/main main && git push -f origin HEAD", self.feature, 2),
                ("git branch zzz-new && git checkout zzz-new && git push -f origin HEAD", self.feature, 2),
                ("git branch -u origin/main && git push --force", self.feature, 2),
                # staging the words do not show
                ("printf 'PROJECT.md\\n' | git add -f --pathspec-from-file=- && git commit -m x", self.feature, 2),
                ("echo PROJECT.md | git update-index --add --stdin && git commit -m x", self.feature, 2),
                ("git mv README.md PROJECT.md && git commit -m x", self.feature, 2),
                ("git fetch origin other:other && git checkout other PROJECT.md && git commit -m x", self.feature, 2),
                # commits that are not `git commit`
                ("git add -A && git rebase --continue", self.clean, 2),
                ("git add -f PROJECT.md && git merge --continue", self.clean, 2),
                ("git add -f PROJECT.md && git commit-tree $(git write-tree) -p HEAD -m x", self.clean, 2),
                # configuration written or given inline
                ("git config core.hooksPath /dev/null && git commit -m x", self.feature, 2),
                ("git config core.hooksPath /dev/null", self.feature, 2),
                ("git config --unset core.hooksPath", self.feature, 2),
                ("git config commit.gpgsign false", self.feature, 2),
                ("git -c core.hooksPath=/dev/null merge feature", self.feature, 2),
                ("git pull --no-verify", self.feature, 2),
                ("git am -n x.patch", self.feature, 2),
                ("git config remote.my.fork.push +refs/heads/main:refs/heads/main && git push my.fork", self.feature, 2),
                ("git config branch.feature.merge refs/heads/main && git -c push.default=upstream push -f", self.feature, 2),
                # where a push with no refspec goes, set by the command
                ("git -c push.default=matching push --force origin", self.feature, 2),
                ("git -c remote.origin.push=HEAD:main push -f", self.feature, 2),
                ("git -c push.default=upstream -c branch.feature.merge=refs/heads/main push --force", self.feature, 2),
                ("git --config-env=remote.origin.push=V push origin", self.feature, 2),
                ('git -c "remote.origin.push=$SPEC" push origin', self.feature, 2),
                # hook skips by environment
                ("HUSKY=0 git commit -m x", self.feature, 2),
                ("SKIP=lint git commit -m x", self.feature, 2),
                # ordinary flows
                ("git fetch && git rebase origin/main && git push --force-with-lease", self.feature, 0),
                ("git rebase -i --autosquash origin/main", self.feature, 0),
                ("git commit --fixup HEAD~1", self.feature, 0),
                ("git push -u origin HEAD", self.feature, 0),
                ("git checkout -b feat && git add -A && git commit -m x", self.feature, 0),
                ("git status && git commit -m x", self.feature, 0),
                ("git diff --cached && git commit -m x", self.feature, 0),
                ("git reset HEAD~1 && git add -A && git commit -m x", self.feature, 0),
                ("git reset --soft HEAD~1 && git commit -m x", self.feature, 0),
                ("git checkout origin/main -- README.md && git commit -m x", self.feature, 0),
                ("git checkout main -- . && git push -f origin HEAD", self.feature, 0),
                ("git stash && git pull --rebase && git stash pop", self.feature, 0),
                ("git reset HEAD README.md && git commit -m x", self.feature, 0),
                ("git rm --cached README.md && git commit -m x", self.feature, 0),
                ("git mv a.txt b.txt && git commit -m x", self.feature, 0),
                ("git submodule add https://example.com/x.git lib && git commit -m x", self.feature, 0),
                ("git lfs track '*.bin' && git add .gitattributes && git commit -m x", self.feature, 0),
                ("git init && git add . && git commit -m x", self.feature, 0),
                ("git add a.py && git commit -m a && git add b.py && git commit -m b", self.feature, 0),
                ("git commit -m a && git commit --amend --no-edit", self.feature, 0),
                ("git apply fix.patch && git add -A && git commit -m x", self.feature, 0),
                ("git submodule update --remote && git add lib && git commit -m bump", self.feature, 0),
                ("git stash drop && git commit -m x", self.feature, 0),
                ("git merge-base --is-ancestor origin/main HEAD && git push origin feature", self.feature, 0),
                ("git check-ignore -q PROJECT.md && git commit -m x", self.feature, 0),
                ("git reflog -5 && git push --force-with-lease", self.feature, 0),
                ("git switch -c feat --track origin/main && git push -u origin feat", self.feature, 0),
                ("git branch --set-upstream-to=origin/feat && git push", self.feature, 0),
                ("git remote rename origin upstream && git push upstream feature", self.feature, 0),
                ("$KUBECTL apply -f x.yaml && git add -A && git commit -m deploy", self.feature, 0),
                ("git hash-object -w f && git commit -m x", self.feature, 0),
                ('git commit -am "fix: thing"', self.feature, 0),
                ("git -c push.default=current push --force origin feature", self.feature, 0),
                ("git config --get push.default", self.feature, 0),
            )
        )

    def test_a_commit_that_stages_by_itself_is_read(self) -> None:
        repo = self.make_repo(Path(tempfile.mkdtemp(dir=self.temporary.name)) / "tracked")
        (repo / "PROJECT.md").write_text("one\n")
        git(repo, "add", "PROJECT.md")
        git(repo, "commit", "-q", "-m", "tracked by mistake")
        (repo / "PROJECT.md").write_text("two\n")
        hook = repo / ".git" / "hooks" / "post-index-change"
        marker = repo.parent / "index-changed"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        self.hook_codes(
            (
                ("git commit -a -m x", repo, 2),
                ("git commit --al -m x", repo, 2),
                # a guessed reading with an option git 2.39 lacks still reads the options it knows
                ("$(which git) commit -a --bogus -m x", repo, 2),
                ("git commit -m x .", repo, 2),
                ("git commit -m x PROJECT.md", repo, 2),
                ("git commit -m x README.md", repo, 0),
            )
        )
        self.assertFalse(marker.exists(), "a guard query wrote the index (post-index-change ran)")

    def test_the_paths_git_stages_are_read_the_way_git_reads_them(self) -> None:
        base = Path(tempfile.mkdtemp(dir=self.temporary.name))
        trees = self.make_repo(base / "trees")
        (trees / "README.md").write_text("a\n")
        git(trees, "add", "README.md")
        git(trees, "commit", "-q", "-m", "base")
        git(trees, "switch", "-q", "-c", "other")
        (trees / "PROJECT.md").write_text("state\n")
        git(trees, "add", "-f", "PROJECT.md")
        git(trees, "commit", "-q", "-m", "state on another branch")
        git(trees, "switch", "-q", "main")
        (trees / "list.txt").write_text("PROJECT.md\n")
        # a path git prints quoted (`core.quotePath`), one outside a `diff.relative` directory,
        # and one whose newline splits the dry run's line
        quoted = self.make_repo(base / "quoted")
        (quoted / ".ai-toolkit").mkdir()
        (quoted / ".ai-toolkit" / "café.md").write_text("x\n")
        git(quoted, "add", "-f", ".ai-toolkit/café.md")
        relative = self.make_repo(base / "relative")
        (relative / "sub").mkdir()
        (relative / "PROJECT.md").write_text("x\n")
        git(relative, "add", "-f", "PROJECT.md")
        git(relative, "config", "diff.relative", "true")
        newline = self.make_repo(base / "newline")
        (newline / ".ai-toolkit").mkdir()
        (newline / ".ai-toolkit" / "a\nb").write_text("x\n")
        self.hook_codes(
            (
                # globs and pathspec magic, which `git ls-tree` reads literally
                ("git checkout other -- '*.md' && git commit -m x", trees, 2),
                ("git checkout other -- ':(icase)project.md' && git commit -m x", trees, 2),
                ("git restore --staged --source=other 'PROJ*' && git commit -m x", trees, 2),
                ("git reset other -- '*.md' && git commit -m x", trees, 2),
                # paths from a file
                ("git checkout --pathspec-from-file=list.txt other && git commit -m x", trees, 2),
                ("git reset --pathspec-from-file=list.txt other && git commit -m x", trees, 2),
                # option values taken for operands
                ("git submodule add -b main https://example.com/x.git PROJECT.md && git commit -m x", trees, 2),
                ("git symbolic-ref -m why HEAD refs/heads/main && git push --force", self.feature, 2),
                # a trailing `--` switches the branch
                ("git checkout main -- && git push --force", self.feature, 2),
                ("git commit -m x", quoted, 2),
                ("git commit -m x", relative / "sub", 2),
                ("git add -f .ai-toolkit/ && git commit -m x", newline, 2),
                # what they leave neutral
                ("git checkout other -- README.md && git commit -m x", trees, 0),
                ("git checkout other -- && git commit -m x", trees, 0),
                ("git reset --pathspec-from-file=list.txt && git commit -m x", trees, 0),
                ("git submodule add -b main https://example.com/x.git vendor/x && git commit -m x", trees, 0),
                ("git checkout main -- README.md && git push --force", self.feature, 0),
            )
        )

    def test_each_rule_that_had_no_test_of_its_own_holds(self) -> None:
        # the seventh review's item 15: each of these was a rule with no test
        blob = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"  # the empty blob
        limit = git_walk.LATER_GIT_LIMIT
        self.hook_codes(
            (
                ("git am --no-verify x.patch", self.feature, 2),
                ("git rebase --no-verify origin/main", self.feature, 2),
                (f"git update-index --add --cacheinfo 100644,{blob},PROJECT.md && git commit -m x", self.feature, 2),
                ("git remote add --mirror=push m https://example.com/x.git && git push m", self.feature, 2),
                ("GIT_CONFIG_SYSTEM=/tmp/x git push origin feature", self.feature, 2),
                ("git -c includeIf.gitdir:/.path=/tmp/x commit -m x", self.feature, 2),
                ("git config push.default upstream && git push -f", self.feature, 2),
                # past the limit of later words read as git, the command blocks; at it, each is read
                ("x" + " git status" * (limit + 1), self.feature, 2),
                ("x" + " git status" * limit, self.feature, 0),
                # without what each rule reads
                ("git am x.patch", self.feature, 0),
                ("git rebase origin/main", self.feature, 0),
                ("git push origin feature", self.feature, 0),
                ("git push -f", self.feature, 0),
            )
        )

    def test_evaluating_a_command_changes_nothing_in_the_repository(self) -> None:
        # The guard runs before the command is approved: its own git queries must not stage,
        # refresh the index (which runs `post-index-change`), or write a file the command names.
        base = Path(tempfile.mkdtemp(dir=self.temporary.name))
        repo = self.make_repo(base / "quiet")
        (repo / "tracked.txt").write_text("a\n")
        git(repo, "add", "tracked.txt")
        git(repo, "commit", "-q", "-m", "base")
        git(repo, "branch", "other")
        (repo / "PROJECT.md").write_text("state\n")
        marker = base / "index-written"
        hook = repo / ".git" / "hooks" / "post-index-change"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        later = time.time() + 5
        os.utime(repo / "tracked.txt", (later, later))  # touched, content unchanged
        index = (repo / ".git" / "index").read_bytes()

        def listing() -> list[str]:
            return sorted(str(path.relative_to(base)) for path in base.rglob("*") if path != marker)

        before = listing()
        commands = (
            "git add --no-dry-run PROJECT.md",
            "git add -e",
            "git add -p && git commit -m x",
            "git add --refresh tracked.txt && git commit -m x",
            "git commit -a -m x",
            "git commit -m x tracked.txt",
            f"git restore --source=--output={base / 'out1'} --staged .",
            f"git restore -s--output={base / 'out2'} --staged .",
            f"git checkout other -- . && git reset --soft --output={base / 'out3'} && git commit -m x",
        )
        with mock.patch.dict(os.environ, {"GIT_EDITOR": "true"}):
            for command in commands:
                with self.subTest(command=command):
                    try:
                        git_guard.evaluate(command, str(repo), {})
                    except git_guard.Blocked:
                        pass
                    self.assertEqual(index, (repo / ".git" / "index").read_bytes(), "the index changed")
                    self.assertFalse(marker.exists(), "a query wrote the index (post-index-change ran)")
                    self.assertEqual(before, listing(), "a query wrote a file")
            # the verify gate's read of the worktree: a touched file is not a change
            read = verify_record.worktree_paths(str(repo), "HEAD", lambda path: False)
        self.assertIsNotNone(read)
        self.assertNotIn("tracked.txt", read[0])
        self.assertFalse(marker.exists(), "the verify gate's query wrote the index")
        self.hook_codes(
            (
                ("git add -p && git commit -m x", repo, 2),
                ("git add -e && git commit -m x", repo, 2),
                ("git add -A && git commit -m x", repo, 2),
                ("git add tracked.txt && git commit -m x", repo, 0),
            )
        )

    def test_git_behind_a_wrapper_blocks_whatever_it_is_spelled(self) -> None:
        # whenever `W git ARGS` blocks, `W <spelling> ARGS` blocks too: an unquoted `$(...)`, a
        # redirection after the expansion, and a configured alias were the shapes missed
        base = Path(tempfile.mkdtemp(dir=self.temporary.name))
        untracked = self.make_repo(base / "untracked")
        git(untracked, "commit", "-q", "--allow-empty", "-m", "base")
        (untracked / "PROJECT.md").write_text("state\n")
        aliased = self.make_repo(base / "aliased")
        git(aliased, "commit", "-q", "--allow-empty", "-m", "base")
        git(aliased, "config", "alias.pf", "push --force origin main")
        git(aliased, "config", "alias.aa", "add -A")
        (aliased / "PROJECT.md").write_text("state\n")
        feature = str(self.feature)

        def code(command: str, cwd: str) -> int:
            try:
                git_guard.evaluate(command, cwd, {})
            except git_guard.Blocked:
                return 2
            return 0

        wrappers = ("setsid ", "xcrun ", "env X=1 ", "caffeinate -i ")
        spellings = ("$GIT", "$(which git)", '"$(which git)"', "`which git`", "$(command -v git)")
        argsets = (
            (feature, "commit --no-verify -m x"),
            (feature, "-c core.hooksPath=/dev/null commit -m x"),
            (feature, "checkout main && git push -f origin HEAD"),
            (str(untracked), "add -f PROJECT.md && git commit -m x"),
        )
        for wrapper, redirection, (cwd, args) in itertools.product(wrappers, ("", " 2>/dev/null"), argsets):
            self.assertEqual(2, code(f"{wrapper}git{redirection} {args}", cwd))
            for spelling in spellings:
                command = f"{wrapper}{spelling}{redirection} {args}"
                with self.subTest(command=command):
                    self.assertEqual(2, code(command, cwd))
        for wrapper in wrappers:
            for command in (f"{wrapper}git pf", f"{wrapper}git aa && git commit -m x"):
                with self.subTest(command=command):
                    self.assertEqual(2, code(command, str(aliased)))
        for command, cwd in (
            ("pytest -k git tests", feature),
            ("setsid $(npm bin)/eslint .", feature),
            ("time $PY -m pytest && git commit -m x", feature),
            ("setsid $(which git) status", feature),
            ("setsid $(which git) commit -m x", feature),
            ("env X=1 $(which git) push origin feature", feature),
            ("setsid git ci-check", str(aliased)),
        ):
            with self.subTest(command=command):
                self.assertEqual(0, code(command, cwd))

    def test_the_eighth_reviews_smaller_findings_hold(self) -> None:
        outside = Path(tempfile.mkdtemp(dir=self.temporary.name))
        self.hook_codes(
            (
                # `git init` makes the repository a maybe-git commit runs in
                ("git init -q && $GIT commit --allow-empty -n -m x", outside, 2),
                ("$GIT commit -m x", outside, 0),
                # a placeholder another program fills is no branch the guard can read
                ("xargs -I{{}} git push --force origin {{}} <<< main", self.feature, 2),
                ("find . -maxdepth 0 -exec git push --force origin {{}} \\;", self.feature, 2),
                # unforced too: the word xargs fills in may be `+main` (`unread_push_word`)
                ("xargs -I{{}} git push origin {{}} <<< feature", self.feature, 2),
                # options or `--` first make a stash a push
                ("git stash -m wip && git commit -m x", self.feature, 0),
                ("git stash -- file.txt && git commit -m x", self.feature, 0),
                ("git stash pop && git commit -m x", self.feature, 2),
            )
        )
        for command, message in (
            ("git add f{1..2000}.txt && git commit -m x", "brace word"),
            ("x" + " git status" * (git_walk.LATER_GIT_LIMIT + 1), "more words that may start git"),
        ):
            with self.subTest(command=command):
                with self.assertRaises(git_guard.Blocked) as raised:
                    git_guard.evaluate(command, str(self.feature), {})
                self.assertIn(message, str(raised.exception))

    def test_a_shell_text_and_its_environment_reach_git_however_they_are_handed(self) -> None:
        # whenever P blocks, a shell handed P blocks in each spelling of its options: env's getopt
        # clusters, fish's attached value and long prefix, pwsh's case-insensitive prefixes
        feature = str(self.feature)

        def code(command: str) -> int:
            try:
                git_guard.evaluate(command, feature, {})
            except git_guard.Blocked:
                return 2
            return 0

        carriers = (
            "env -iS '{p}'", "env -vS '{p}'", "env -S'{p}'", "env --sp '{p}'", "env -uX -S '{p}'", "fish -c'{p}'",
            "fish -ic '{p}'", "fish --comm '{p}'", "fish -C '{p}'", "pwsh -Command '{p}'", "pwsh -Com '{p}'",
            "pwsh -nop -c {p}", "pwsh -cwa '{p}'", "powershell '{p}'", "x pwsh -Command '{p}'", "x fish -c'{p}'",
        )
        for payload in ("git push --force origin main", "gh pr merge 12", "git commit --no-verify -m x"):
            self.assertEqual(2, code(payload))
            for carrier in carriers:
                command = carrier.format(p=payload)
                with self.subTest(command=command):
                    self.assertEqual(2, code(command))
        # an assignment reaches git through a shell, `eval`, a function, an export of any spelling,
        # and, for a name the session always exports, a plain assignment
        for assignment, target in (("HUSKY=0", "git commit -m x"), ("HOME=/tmp/h", "git commit -m x"),
                                   ("SKIP=lint", "git push origin feature")):
            self.assertEqual(2, code(f"{assignment} {target}"))
            for form in ("{a} bash -c '{c}'", "{a} eval '{c}'", "f() {{ {c}; }}; {a} f", "declare -x {a}; {c}",
                         "typeset -x {a}; {c}", "set -a; {a}; {c}", "set -o allexport; {a}; {c}"):
                command = form.format(a=assignment, c=target)
                with self.subTest(command=command):
                    self.assertEqual(2, code(command))
        for command in ("HOME=/tmp/h; git commit -m x", "HOME=/tmp/h && git commit -m x",
                        "bash -c 'HOME=/tmp/h; git commit -m x'", "env -uHOME git commit -m x",
                        "env -iu HOME git commit -m x", "env --un HOME git commit -m x",
                        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null bash -c 'git commit -m x'",
                        "HUSKY=0 git merge --continue", "HUSKY=0 git merge other"):
            with self.subTest(command=command):
                self.assertEqual(2, code(command))
        # pwsh's `-EncodedCommand` is base64 of UTF-16LE text
        encoded = base64.b64encode("git push --force origin main".encode("utf-16-le")).decode()
        self.assertEqual(2, code(f"pwsh -EncodedCommand {encoded}"))
        for command in ("HUSKY=0 npm test && git commit -m x", "HUSKY=0; git commit -m x", "set -euo pipefail; git commit -m x",
                        "make -C dir test", "tar -C dir -xf x.tar", "pwsh -File x.ps1", "fish -c 'git status'",
                        "env -0 ls", "HOME=/tmp/h ls; git status", "f() { git status; }; HUSKY=0 f",
                        "set -a; X=1; git commit -m x", "declare X=1; git commit -m x", "env -u FOO git commit -m x"):
            with self.subTest(command=command):
                self.assertEqual(0, code(command))

    def test_patch_modes_placeholders_config_writes_and_upstreams_are_read(self) -> None:
        base = Path(tempfile.mkdtemp(dir=self.temporary.name))
        tracked = self.make_repo(base / "tracked")  # PROJECT.md tracked, with a change
        (tracked / "PROJECT.md").write_text("state\n")
        git(tracked, "add", "PROJECT.md")
        git(tracked, "commit", "-q", "-m", "base")
        (tracked / "PROJECT.md").write_text("changed\n")
        other = self.make_repo(base / "other")  # branch `other` has PROJECT.md; the work branch does not
        (other / "README.md").write_text("x\n")
        git(other, "add", "README.md")
        git(other, "commit", "-q", "-m", "base")
        git(other, "switch", "-q", "-c", "other")
        (other / "PROJECT.md").write_text("state\n")
        git(other, "add", "PROJECT.md")
        git(other, "commit", "-q", "-m", "state")
        git(other, "switch", "-q", "-c", "work", "main")
        planned = self.make_repo(base / "planned")  # sub/PLAN.md untracked
        git(planned, "commit", "-q", "--allow-empty", "-m", "base")
        (planned / "sub").mkdir()
        (planned / "sub" / "PLAN.md").write_text("plan\n")
        (planned / "a.txt").write_text("a\n")

        def code(command: str, cwd: Path) -> int:
            try:
                git_guard.evaluate(command, str(cwd), {})
            except git_guard.Blocked:
                return 2
            return 0

        feature = self.feature
        for command, cwd, expected in (
            # what a patch mode, a placeholder or xargs stages is read
            ("find . -name PLAN.md -exec git add {} + ; git commit -m x", planned, 2),
            ("echo sub/PLAN.md | xargs git add && git commit -m x", planned, 2),
            ("git ls-files -o | xargs -0 git add && git commit -m x", planned, 2),
            ("yes | git add -p && git commit -m x", tracked, 2),
            ("yes | git commit -p -m x", tracked, 2),
            ("git commit --interactive -m x", tracked, 2),
            ("yes | git reset -p other && git commit -m x", other, 2),
            ("yes | git checkout -p other && git commit -m x", other, 2),
            ("yes | git checkout -p other -- PROJECT.md && git commit -m x", other, 2),
            ("find . -name '*.txt' -exec git add {} +", planned, 0),
            ("git ls-files -m | xargs git add", planned, 0),
            ("git add -p", tracked, 0),
            ("git commit -p -m x", feature, 0),
            ("yes | git checkout -p -- README.md && git commit -m x", other, 0),
            ("yes | git reset -p && git commit -m x", other, 0),
            # what a `git config` writes, in either grammar
            ("git config core.hooksPath get && git commit -m x", feature, 2),
            ("git config core.hooksPath list", feature, 2),
            ("git config set core.hooksPath /dev/null", feature, 2),
            ("git config --remove-section core", feature, 2),
            ("git config --rename-section branch.x branch.feature && git push -f", feature, 2),
            ("git config include.path /tmp/x.cfg", feature, 2),
            ("git config includeIf.gitdir:~/.path /tmp/x.cfg", feature, 2),
            ("git config --edit", feature, 2),
            ("git config unset commit.gpgSign", feature, 2),
            ("git config --get core.hooksPath", feature, 0),
            ("git config get core.hooksPath", feature, 0),
            ("git config core.hooksPath", feature, 0),
            ("git config commit.gpgsign", feature, 0),
            ("git config --list", feature, 0),
            ("git config --rename-section alias.x alias.y", feature, 0),
            ("git config user.name x && git commit -m x", feature, 0),
            # an upstream set by a fetch or pull moves where a later push with no refspec goes
            ("git pull --set-upstream origin main && git push --force", feature, 2),
            ("git fetch --set-upstream origin main && git push --force", feature, 2),
            ("git fetch origin && git push --force-with-lease origin feature", feature, 0),
            ("git fetch --no-such-option && git commit -m x", feature, 0),
            ("git pull --rebase && git push", feature, 0),
        ):
            with self.subTest(command=command, repo=cwd.name):
                self.assertEqual(expected, code(command, cwd))

    def test_a_push_word_the_command_makes_is_read_or_blocks(self) -> None:
        # a value the command makes is read wherever it stands in a push word, and a push word the
        # guard cannot read (a substitution, a placeholder, a value it cannot follow) blocks
        feature = str(self.feature)

        def code(command: str) -> int:
            try:
                git_guard.evaluate(command, feature, {})
            except git_guard.Blocked:
                return 2
            return 0

        for command in (
            "f() { git push $1 origin main; }; f --force",
            'f() { git push origin "$1"; }; f :main',
            "f() { git push origin $1; }; f +main",
            "f() { git push $*; }; f --force origin main",
            'set -- --force; git push "$@" origin main',
            "F=force; git push --$F origin main",
            "F=f; git push -$F origin main",
            'F="origin +main"; git push $F',
            "F=--force; G=$F; git push origin main $G",
            'F=(--force); git push origin main "${F[@]}"',
            "read F <<< --force; git push origin main $F",
            "F=FORCE; git push origin main --${F,,}",
            "X=--force; F=X; git push origin main ${!F}",
            "git push origin main ${X}--force",
            "git push --for${X}ce origin main",
            "git push origin main ${X}{-f,-v}",
            "git push origin main ${X:---force}",
            "git push origin main $(echo --force)",
            "git push origin main `echo --force`",
            "git push origin $(echo +main)",
            "echo --force | xargs git push origin main",
            "echo main | xargs git push --force origin",
            'B=$(git branch --show-current); git push --force origin "$B"',
        ):
            with self.subTest(command=command):
                self.assertEqual(2, code(command))
        for command in (
            "B=feature; git push origin $B",
            'B=$(git branch --show-current); git push -u origin "$B"',
            'git push -u origin "$(git branch --show-current)"',
            'git push origin HEAD:"$(git rev-parse --abbrev-ref HEAD)"',
            "git push -u origin $(git symbolic-ref --short HEAD)",
            'git push --force-with-lease origin "$(git branch --show-current)"',
            'f() { git push origin "$1"; }; f feature',
            'for b in feature; do git push origin "$b"; done',
            'git push origin "$BRANCH"',
            "git push origin feature-$X",
            'M="fix the --frobnicate flag"; git commit -m "$M"',
            'git commit -m "release ${VERSION}"',
        ):
            with self.subTest(command=command):
                self.assertEqual(0, code(command))
        with self.assertRaises(git_guard.Blocked) as raised:
            git_guard.evaluate("git push origin main $(echo --force)", feature, {})
        self.assertIn("cannot read the push word", str(raised.exception))

    def test_a_command_with_a_quoted_operator_is_read_by_its_values_and_substitutions(self) -> None:
        # a quoted `|` makes the guard read each piece of the command again: with what the
        # command's variables hold, a piece with an expansion as git's too, a `$(...)` as one
        # word, and a command word that holds an expansion as gh in the text
        feature = str(self.feature)

        def code(command: str) -> int:
            try:
                git_guard.evaluate(command, feature, {})
            except git_guard.Blocked:
                return 2
            return 0

        for command in (
            "git -c x=$(echo y) push --force origin main; echo '|'",
            "G=git; $G -c x=$(echo y) push --force origin main; echo '|'",
            "G=git; $G push $(echo --force) origin main; echo '|'",
            "G=git; \"$G\" -C $(echo .) push --force origin main; echo '|'",
            "G=gh; $G -R $(echo o/r) pr merge 12; echo '|'",
            "G=gh; $G -R $(echo o/r) pr ready 12 | cut -d '|' -f 1",
            "$GH -R $(echo o/r) pr merge 12; echo '|'",
        ):
            with self.subTest(command=command):
                self.assertEqual(2, code(command))
        for command in (
            "G=gh; $G -R $(echo o/r) pr view 12; echo '|'",
            "G=gh; $G pr edit 12 -b \"$(git log --format='- %s' -3)\" | cut -d '|' -f 1",
            "$PYTHON scripts/report.py --since $(date +%F) | grep -E 'a|b'",
            "git -c x=$(echo y) push origin feature; echo '|'",
        ):
            with self.subTest(command=command):
                self.assertEqual(0, code(command))

    def test_a_variable_set_only_to_git_is_git(self) -> None:
        # the walker reads `$G` as git, so the words after it are no expansion's to guess at
        feature = str(self.feature)

        def code(command: str) -> int:
            try:
                git_guard.evaluate(command, feature, {})
            except git_guard.Blocked:
                return 2
            return 0

        for command in (
            "G=git; $G push --force origin feature",
            "G=git; $G push --force-with-lease origin feature",
            "G=git; $G push -d origin feature-old",
        ):
            with self.subTest(command=command):
                self.assertEqual(0, code(command))
        for command in (
            "G=git; $G push --force origin main",
            "(G=git); $G push --force origin main",
            "G=git; $G -c alias.x='!git push -f origin main' x",
            "G=setsid; $G $GIT push --force origin main",
        ):
            with self.subTest(command=command):
                self.assertEqual(2, code(command))
        with self.assertRaises(git_guard.Blocked) as raised:
            git_guard.evaluate("G=git; $G push --force origin main", feature, {})
        self.assertIn("force-pushing main/master is not allowed", str(raised.exception))

    def test_a_variable_that_may_still_be_the_environments_is_read_as_one_too(self) -> None:
        # a name no top-level statement assigns before its use may hold the session's value there
        # (a subshell, a prefix, a branch, a body): the command word and git's subcommand are read
        # as an environment name's too
        feature = str(self.feature)

        def code(command: str) -> int:
            try:
                git_guard.evaluate(command, feature, {})
            except git_guard.Blocked:
                return 2
            return 0

        for command in (
            "(G=ls); $G commit -n -m x",
            "G=ls true; $G commit -n -m x",
            "cd . && G=ls; $G commit -n -m x",
            "if true; then G=ls; fi; $G commit -n -m x",
            "f() { G=ls; }; f; $G commit -n -m x",
            "f() { :; G=ls; }; $G commit -n -m x",
            "function f { :; G=ls; }; $G commit -n -m x",
            "(for G in ls; do :; done); $G commit -n -m x",
            "while false; do G=ls; done; $G commit -n -m x",
            "(P=status); git $P --force origin main",
            "P=status true; git $P --force origin main",
        ):
            with self.subTest(command=command):
                self.assertEqual(2, code(command))
        for command in (
            "G=ls; $G commit.txt",
            "PY=python3; $PY -m pytest -q",
            "P=status; git $P",
            "cd . && P=python3 && $P -m pytest",
            "for c in status log; do git $c; done",
            "if true; then P=log; fi; git $P -1",
            '[ -n "$X" ] && E=vi; $E notes.md',
        ):
            with self.subTest(command=command):
                self.assertEqual(0, code(command))
        tokens = shell_tokens.join_toplevel(shell_tokens.tokenize("G=ls; (H=x); I=y true; J=$J:z; $G $H $I $J"))
        self.assertEqual({"G"}, shell_values.certain_names(tokens))
        tokens = shell_tokens.join_toplevel(shell_tokens.tokenize("for c in a; do :; done; f() { :; K=x; }; echo for L"))
        self.assertEqual({"c"}, shell_values.certain_names(tokens))

    def test_git_behind_an_expansion_reads_its_words_as_a_literal_gits(self) -> None:
        # each `$(...)` is one of git's words, so the words after it are read; a push guessed
        # twice (git behind an expansion, its subcommand from one) is read by its literal words
        feature = str(self.feature)

        def code(command: str) -> int:
            try:
                git_guard.evaluate(command, feature, {})
            except git_guard.Blocked:
                return 2
            return 0

        for command in (
            "$GIT commit -m $(cat msg) -n",
            "$GIT -c x=$(echo y) commit -n -m x",
            "$GIT push origin $(echo +main)",
            "$GIT push $(echo -f) origin main",
            "$(which git) push origin $(echo :main)",
            "`which git` push origin $(echo +main)",
            "setsid $GIT push origin $(echo +main)",
            "setsid $GIT -c x=$(echo y) commit -n -m x",
            "$(which git) $(echo push) --force origin main",
            "$GIT $SUB --force origin main",
        ):
            with self.subTest(command=command):
                self.assertEqual(2, code(command))
        for command in (
            '$X $(command -v gh) pr edit 12 -b "$(cat body.md)"',
            '`true` $(command -v gh) pr view 12 --title "$(git log -3)"',
            "$GIT log --since $(date +%F) --oneline",
        ):
            with self.subTest(command=command):
                self.assertEqual(0, code(command))

    def test_a_current_branch_substitution_glued_to_a_word_is_the_current_branch(self) -> None:
        # `HEAD:$(git branch --show-current)`: the lexer leaves `HEAD:$` a word of its own
        for command, repo, expected in (
            ("git push origin HEAD:$(git rev-parse --abbrev-ref HEAD)", self.feature, 0),
            ("git push origin HEAD:`git branch --show-current`", self.feature, 0),
            ("git push -u origin HEAD:$(git symbolic-ref --short HEAD)", self.feature, 0),
            ("git push --force origin HEAD:$(git branch --show-current)", self.clean, 2),
            ("git push origin +HEAD:$(git branch --show-current)", self.clean, 2),
            ("git push origin :$(git branch --show-current)", self.clean, 2),
        ):
            with self.subTest(command=command, repo=repo.name):
                try:
                    git_guard.evaluate(command, str(repo), {})
                    code = 0
                except git_guard.Blocked:
                    code = 2
                self.assertEqual(expected, code)

    def test_a_quoted_operator_hides_no_printed_command_or_stdin_shell(self) -> None:
        # with a quoted operator about, what a substitution in command position prints and a shell
        # fed a here-document are read in the merged reading too
        clean = str(self.clean)
        for command, expected in (
            ("$(printf 'gh pr ready 12'); echo '|'", 2),
            ("echo '|'; $(printf 'gh pr ready 12')", 2),
            ("$(echo -e '\\x67h pr merge 12'); echo '|'", 2),
            ("$(printf '\\147h pr merge 12'); echo ';'", 2),
            ("echo '|'; $(which bash) -s <<'EOF'\ngh pr merge 12\nEOF", 2),
            ("$(echo hi); echo '|'", 0),
            ("$(command -v gh) pr view 12; echo '|'", 0),
            ("echo '|'; $(which bash) -c 'echo hi'", 0),
        ):
            with self.subTest(command=command):
                try:
                    git_guard.evaluate(command, clean, {})
                    code = 0
                except git_guard.Blocked:
                    code = 2
                self.assertEqual(expected, code)

    def test_a_name_is_written_only_by_a_builtin_that_assigns_it(self) -> None:
        # `tag` in `git tag "$tag"` is a word of git's, not a write: the value is read; `read`,
        # `printf -v`, a nameref, a `{N}` redirection and arithmetic write the name
        feature = str(self.feature)

        def code(command: str) -> int:
            try:
                git_guard.evaluate(command, feature, {})
            except git_guard.Blocked:
                return 2
            return 0

        for command in (
            'branch=$(git branch --show-current); git push -u origin "$branch"',
            'current=$(git branch --show-current); git push origin "$current"',
            'tag=v1.2.3; git tag "$tag" && git push origin "$tag"',
            "tag=v1.2.3; git tag -a $tag -m release; git push origin $tag",
            "remote=origin; git remote -v; git push $remote feature",
            "branch=feature; git branch -D old; git push origin $branch",
            "version=1.2.3; npm version $version; git push origin v$version",
            'tag=feature; git commit -m "bump tag"; git push origin $tag',
        ):
            with self.subTest(command=command):
                self.assertEqual(0, code(command))
        for command in (
            "F=x; read F <<< --force; git push origin main $F",
            "tag=x; read -r tag <<< +main; git push origin $tag",
            "printf -vF %s --force; git push origin main $F",
            "X=--force; declare -n F=X; git push origin main $F",
            "trap 'read F <<< --force' DEBUG; git push origin main $F",
            "exec {F}>/dev/null; git push origin main $F",
            "(( F = 1 )); git push origin main $F",
        ):
            with self.subTest(command=command):
                self.assertEqual(2, code(command))
        tokens = shell_tokens.tokenize("read -r a; git tag b; printf -vc x; declare -n d=e; trap 'unset f' EXIT")
        self.assertEqual({"a", "c", "d", "e", "f"}, shell_values.token_writes(tokens, {"a", "b", "c", "d", "e", "f"}))

    def verdicts(self, rows: tuple, repo: Path | None = None) -> None:
        """Each (command, expected code) evaluated in `repo` (the feature checkout by default)."""
        for command, expected in rows:
            with self.subTest(command=command):
                try:
                    git_guard.evaluate(command, str(repo or self.feature), {})
                    code = 0
                except git_guard.Blocked:
                    code = 2
                self.assertEqual(expected, code)

    def test_git_config_and_pwsh_options_are_read_as_those_programs_read_them(self) -> None:
        # git takes a long option by a unique prefix and `-t` for `--type`; pwsh's `-Command` is
        # read wherever it stands, so a switch before it cannot swallow it
        self.verdicts(
            (
                ("git config --unset-a core.hooksPath", 2),
                ("git config --fil .git/config core.hooksPath /dev/null", 2),
                ("git config -t path core.hooksPath /dev/null && git commit -m x", 2),
                ("git config -tpath core.hooksPath /dev/null", 2),
                ("git config --remove-s core", 2),
                ("git config --rename-s core kore", 2),
                ("git config --fil .git/config commit.gpgsign false", 2),
                ("git config --get-reg hooks", 0),
                ("git config --li", 0),
                ("git config --unse core.hooksPath", 0),  # ambiguous: git refuses it
                ("pwsh -Interactive -Command 'git push -f origin main'", 2),
                ("pwsh -i -c 'git push -f origin main'", 2),
                ("pwsh -Inter -Command 'gh pr merge 12'", 2),
                ("pwsh -InputFormat Text -c 'Write-Host hi'", 0),
                ("pwsh -NoProfile -File x.ps1", 0),
            )
        )

    def test_an_empty_expansion_in_a_config_key_is_read(self) -> None:
        # `core.hooks${X}Path` may be `core.hooksPath`
        self.verdicts(
            (
                ("git -c core.hooks${X}Path=/dev/null commit -m x", 2),
                ("git -c ${X}core.hooksPath=/dev/null commit -m x", 2),
                ("git --config-env=core.hooks${X}Path=E commit -m x", 2),
                ("git config core.hooks${X}Path /dev/null", 2),
                ('git -c user.name="$N" commit -m x', 0),
            )
        )

    def test_words_another_program_fills_in_are_unread(self) -> None:
        # behind xargs (any replace string), `parallel` and `fd -x`, git's words hold what they add
        self.verdicts(
            (
                ("xargs -I X git push X origin main <<< --force", 2),
                ("echo --force | xargs -I % git push % origin main", 2),
                ("echo :main | xargs -I@ git push origin @", 2),
                ("echo --force | xargs --replace=R git push R origin main", 2),
                ("echo --force | xargs -i git push {} origin main", 2),
                ("echo PLAN.md | xargs -I % git add % && git commit -m x", 2),
                ("echo PLAN.md | xargs -I % sh -c 'git add %' && git commit -m x", 2),
                ("fd PLAN -x git add && git commit -m x", 2),
                ("echo PLAN.md | parallel git add && git commit -m x", 2),
                ("git diff --name-only main | xargs npx prettier --write && git add -u && git commit -m fmt", 0),
                ("echo x | xargs -I {} git log -1 {}", 0),
                ("fd -e py -x black", 0),
            )
        )

    def test_positional_parameters_the_call_cannot_say_are_unread(self) -> None:
        # after `shift`, in an operator form or behind `${!#}`, `$1` is no word the guard can name
        self.verdicts(
            (
                ("f() { shift; git push $1 origin main; }; f x --force", 2),
                ("sh -c 'shift; git push $1 origin main' _ x --force", 2),
                ("f() { git push origin main ${1:-x}; }; f --force", 2),
                ("f() { git push origin main ${@:1}; }; f --force", 2),
                ("f() { git push origin main ${!#}; }; f --force", 2),
                ("f() { git push $1 origin main; }; f $(echo --force)", 2),
                ("f() { git push $1; }; f '--force origin main'", 2),
                ("f() { git commit -m \"$1\" && git push origin \"$2\"; }; f 'fix: thing' feature", 0),
                ('push() { git push origin "$1"; }; push "$BRANCH"', 0),
                ("f() { git log --oneline -n ${1:-5}; }; f", 0),
            )
        )

    def test_a_variable_set_only_to_git_behind_a_command_the_guard_does_not_know_is_git(self) -> None:
        self.verdicts(
            (
                ("G=git; P=push; setsid $G $P --force origin main", 2),
                ("G=git; P=commit; setsid $G $P --no-verify -m x", 2),
                ("G=git; setsid $G $(echo push) --force origin main", 2),
                ("G=git; setsid $G status", 0),
            )
        )

    def test_hook_and_config_variables_set_where_the_guard_cannot_follow_them_block(self) -> None:
        # an export before the value, a write in a body, `eval` text, a builtin, `for`, an append,
        # a shell started with allexport, a value or a name the guard cannot read
        self.verdicts(
            (
                ("export HUSKY; HUSKY=0; git commit -m x", 2),
                ("declare -x HUSKY; HUSKY=0; git commit -m x", 2),
                ("export SKIP; SKIP=lint; git push origin feature", 2),
                ("eval 'export HUSKY=0'; git commit -m x", 2),
                ("f() { HOME=/tmp/h; }; f; git commit -m x", 2),
                ("printf -v HOME %s /tmp/h; git commit -m x", 2),
                ("read -r HOME <<< /tmp/h; git commit -m x", 2),
                ("for HOME in /tmp/h; do git commit -m x; done", 2),
                ("HOME+=/x; git commit -m x", 2),
                ("bash -a -c 'HUSKY=0; git commit -m x'", 2),
                ("sh -ac 'HUSKY=0; git commit -m x'", 2),
                ("HUSKY=$(echo 0) git commit -m x", 2),
                ("H=0; HUSKY=$H git commit -m x", 2),
                ("E=HUSKY=0; env $E git commit -m x", 2),
                ("A=HUSKY; export $A=0; git commit -m x", 2),
                ("env HUSKY${X}=0 git commit -m x", 2),
                ("HUSKY=0; git commit -m x", 0),
                ("set -a; . .env; set +a; git commit -m x", 0),
                ("HUSKY=0 npm test && git commit -m x", 0),
                ("env X=1 $(which git) push origin feature", 0),
                ("env $(cat .env) git commit -m x", 0),
            )
        )

    def test_a_command_word_a_variable_holds_that_runs_text_is_read(self) -> None:
        self.verdicts(
            (
                ("X=eval; $X 'git push -f origin main'", 2),
                ("X=eval; $X 'gh pr merge 12'", 2),
                ("X=env; $X -S 'git push -f origin main'", 2),
                ("X=trap; $X 'git push -f origin main' EXIT", 2),
                ("X=eval; $X 'echo hi'", 0),
            )
        )

    def test_an_alias_the_command_writes_is_read_when_it_runs(self) -> None:
        self.verdicts(
            (
                ("git config alias.ci 'commit -n' && git ci -m x", 2),
                ("git config --global alias.zz 'commit --no-verify'; git zz -m x", 2),
                ("git config alias.CI 'commit -n'; git ci -m x", 2),
                ("git config --unset alias.ci && git ci -m x", 2),
                ("git config alias.st status && git st", 0),
                ("git config alias.st status", 0),
            )
        )

    def test_fish_and_pwsh_text_in_their_own_grammar_with_a_push_or_commit_blocks(self) -> None:
        self.verdicts(
            (
                ("fish -c 'git push --force origin (echo main)'", 2),
                ("fish -c 'git commit (echo --no-verify) -m x'", 2),
                ("fish -c 'set -x HUSKY 0; git commit -m x'", 2),
                ("pwsh -c \"git push --force origin ('ma'+'in')\"", 2),
                ("pwsh -c '$f=\"--force\"; git push $f origin main'", 2),
                ("fish -c 'git status; and git commit -m x'", 0),
                ("pwsh -c 'git push origin feature'", 0),
                ("fish -c 'set -l x 1; git log -1'", 0),
            )
        )

    def test_the_tenth_reviews_regressions_hold(self) -> None:
        # a write through a variable is a write; `git config` clusters, ambiguous prefixes and a
        # newer git's subcommands are read; an unreadable value on a command that runs no git is no
        # doubt, nor is one in another command's arguments
        self.verdicts(
            (
                ("F=x; N=F; printf -v $N %s --force; git push origin main $F", 2),
                ("F=x; N=F; read -r \"$N\" <<< --force; git push origin main $F", 2),
                ("F=x; R=read; $R F <<< --force; git push origin main $F", 2),
                ('F=x; R="read F"; $R <<< --force; git push origin main $F', 2),
                ("F=x; declare -n R; R=F; R=--force; git push origin main $F", 2),
                ("F=x; f() { local -n R=$1; R=--force; }; f F; git push origin main $F", 2),
                ('tag=v1.2.3; $GIT tag "$tag"; git push origin "$tag"', 0),
                ('tag=v1; printf -v out "%s" "$tag"; git push origin $tag', 0),
                ("git config -zf .git/config core.hooksPath /dev/null", 2),
                ("git config -zt path core.hooksPath /dev/null", 2),
                ("git config set --g core.hooksPath /dev/null", 2),
                ("git config unset --a core.hooksPath", 2),
                ("git config --comm note core.hooksPath /dev/null", 2),
                ("git config get --all core.hooksPath", 0),
                ("git config --unse core.hooksPath", 0),
                ("docker run -e HOME=/root -e SKIP=$S img && git commit -m x", 0),
                ("make HOME=$PWD/x test && git commit -m x", 0),
                ("HOME=$PWD/.home npm ci && git commit -m x", 0),
                ("SKIP=$CHECKS pre-commit run --all-files; git commit -m x", 0),
                ("git commit -m x && HOME=$(mktemp -d) npm test", 0),
                ("HUSKY=$(echo 0) setsid git commit -m x", 2),
                ("HUSKY=$(echo 0) git commit -m x", 2),
            )
        )

    def test_ordinary_commands_round_ten_blocked_are_read(self) -> None:
        # a positional default, a `(` in single quotes in pwsh text, a replace string in a commit
        # message, and a quoted `'|'` that is no pipe
        self.verdicts(
            (
                ('f() { git push origin "${1:-feature}"; }; f', 0),
                ('f() { git push origin "${1:-feature}"; }; f +main', 2),
                ("f() { git push ${1:-} origin main; }; f --force", 2),
                ("f() { git push origin ${1:-$B}; }; f", 2),
                ("pwsh -Command \"git commit -m 'fix (scope): x'\"", 0),
                ('pwsh -c "git commit -m (Get-Date)"', 2),
                ("xargs -I{} git commit -m {}", 0),
                ("echo --force | xargs -I % git push % origin main", 2),
                ("echo PLAN.md | xargs -I % git add % && git commit -m x", 2),
                ("awk -F '|' '{print $1}' in.txt > out.txt && git add out.txt && git commit -m regen", 0),
                ("echo 'git commit -n -m x' | $SHELL", 2),
            )
        )

    def test_the_eleventh_reviews_findings_hold(self) -> None:
        # a declaration's value, a redirection target and `getopts`' option string are no names;
        # an unreadable value on a prefix reaches git only through what may run git; a default in a
        # shell's text is the call's word; a real pipe is counted by quotes alone; xargs appends
        # when its replace string is not where the words go
        self.verdicts(
            (
                ("f() { local msg=$1; git commit -m \"$msg\"; }; f 'fix: x'", 0),
                ('bump() { local v=$1; npm version "$v" --no-git-tag-version; git add -A; git commit -m "bump $v"; }; bump 1.2.3', 0),
                ('TAG=v1.2.3; read -r OLD < "$VERSION_FILE"; git push origin $TAG', 0),
                ('BR=feature; getopts "$OPTS" opt; git push origin $BR', 0),
                ('BR=feature; PY=${PYTHON:-python3}; $PY -m pytest "$T"; git push origin $BR', 0),
                ("declare G=git; P=push; setsid $G $P --force origin main", 2),
                ("F=x; N=F; declare $N=--force; git push origin main $F", 2),
                ("F=x; N=\"F G\"; read $N <<< '--force y'; git push origin main $F", 2),
                ("F=x; O='-v F'; printf $O %s --force; git push origin main $F", 2),
                ("F=x; O=-vF; printf $O %s --force; git push origin main $F", 2),
                ("F=x; N=F; printf -v$N %s --force; git push origin main $F", 2),
                ('F=x; R="builtin read"; $R F <<< --force; git push origin main $F', 2),
                ("F=x; R=rea; ${R}d F <<< --force; git push origin main $F", 2),
                ("F=x; declare -n R; N=F; R=$N; R=--force; git push origin main $F", 2),
                ("F=x; declare -n R=F[0]; R=--force; git push origin main $F", 2),
                ("F=; N=F; : ${!N:=--force}; git push origin main $F", 2),
                ("F=x; N=G; : ${!N:=--force}; git push origin main $F", 0),
                ("N=F; echo ${!N:-none}; git push origin feature", 0),
                ("HOME=$(mktemp -d) npm test && git commit -m x", 0),
                ("HOME=`mktemp -d` npm test && git commit -m x", 0),
                ("HOME=$(mktemp -d) git commit -m x", 2),
                ("HOME=`mktemp -d`; git commit -m x", 2),
                ("HUSKY=$(echo 0) sh -c 'git commit -m x'", 2),
                ("f() { git commit -m x; }; HUSKY=$(echo 0) f", 2),
                ("bash -c 'HUSKY=$(echo 0) git commit -m x'", 2),
                ("HUSKY=$(echo 1) npm test && git commit -m x", 0),
                ("sh -c 'git push origin main ${1:-x}' _ --force", 2),
                ("bash -c 'git push origin \"${1:-feature}\"' _ :main", 2),
                ("bash -c 'f() { git push origin \"${1:-feature}\"; }; f +main'", 2),
                ("bash -c 'git push origin \"${1:-feature}\"' _ feature", 0),
                (": ${x:-{}; echo 'git push -f origin main' | sh", 2),
                ("fish -c \"echo \\\"it's\\\"; git push origin (echo +main); echo \\\"it's\\\"\"", 2),
                ("pwsh -Command \"git commit -m 'fix (scope): x'\"", 0),
                ("echo --force | xargs -J % git push origin main", 2),
                ("echo --force | xargs -I % -I @ git push @ origin main", 2),
                ("echo --force | xargs -I % -n 2 git push origin main", 2),
                ("git log --format=%h -3 | xargs -I{} git cherry-pick {}", 0),
                ("git config --unset${X} core.hooksPath", 2),
                ("HUSKY=$X", 0),
            )
        )

    def test_the_twelfth_reviews_findings_hold(self) -> None:
        # what a prefix and a statement are, read from the text; a shell's `$1` where its text rebinds it;
        # a write the command's own variables name; `wait` and `getopts` operands; `-J`; comments
        self.verdicts(
            (
                ('HOME=$(pwd)/.home; git commit -m x', 2),
                ('GIT_CONFIG_GLOBAL=$(pwd)/ci.gitconfig; git push origin feature', 2),
                ('HOME=$(mktemp -d)/x && git commit -m x', 2),
                ('HOME=/tmp/h >/dev/null; git commit -m x', 2),
                ("bash -c 'HOME=$(pwd)/.home; git commit -m x'", 2),
                ('(HOME=$(mktemp -d); git commit -m x)', 2),
                ('if HOME=$(mktemp -d) git commit -m x; then echo ok; fi', 2),
                ('if true; then HOME=$(mktemp -d); fi; git commit -m x', 2),
                ('HOME=$(pwd)/.home npm test && git commit -m x', 0),
                ('HOME=$(mktemp -d) npm test && git commit -m x', 0),
                ('if HOME=$(mktemp -d) npm test; then git commit -m x; fi', 0),
                ('out=$(HOME=$(mktemp -d) npm test 2>&1); git commit -m x', 0),
                ('(HOME=$(mktemp -d) npm test) && git commit -m x', 0),
                ('for i in 1 2; do HOME=$(mktemp -d) npm test; done; git commit -m x', 0),
                ("bash -c 'f() { git push origin ${1:-+main}; }; f' _ feature", 2),
                ("bash -c 'set -- --force; git push origin main ${1:-x}'", 2),
                ('bash -c "bash -c \'git push origin \\${1:-+main}\'" _ feature', 2),
                ("bash -c 'set -- +main; git push origin $1' _ feature", 2),
                ('bash -c \'git push origin "${1:-feature}"\' _ feature', 0),
                ("bash -c 'f() { git push origin ${1:-feature}; }; f'", 0),
                ("bash -c 'set -euo pipefail; git push origin ${1:-feature}'", 0),
                ('F=x; N=F; R=$(echo read); $R $N <<< --force; git push origin main $F', 2),
                ('F=x; N=F; read R <<< read; $R $N <<< --force; git push origin main $F', 2),
                ('F=x; N=F=--force; declare $N; git push origin main $F', 2),
                ('F=x; N=F=--force; export $N; git push origin main $F', 2),
                ('F=x; N=F; O=-v; printf $O $N %s --force; git push origin main $F', 2),
                ('F=x; N=F; O=-v$N; printf $O %s --force; git push origin main $F', 2),
                ('F=x; N="F"; W="read $N"; $W <<< --force; git push origin main $F', 2),
                ('F=x; R="command -p read"; $R F <<< --force; git push origin main $F', 2),
                ('F=x; N=F; wait -p $N -n; git push origin main $F', 2),
                ('N=HUSKY=0; declare -x $N; git commit -m x', 2),
                ('BR=feature; PY=${PYTHON:-python3}; $PY -m pytest "$T"; git push origin $BR', 0),
                ('branch=$(git branch --show-current); npm run build & pid=$!; npm test; wait $pid && git push -u origin "$branch"', 0),
                ('BR=$(git branch --show-current); npm test & wait $!; git push origin "$BR"', 0),
                ('BR=feature; getopts "ab:" opt "$@"; git push origin $BR', 0),
                ('BR=feature; export $(cat .env | xargs); git push origin $BR', 0),
                ('tag=v1.2.3; git tag "$tag" && git push origin "$tag"', 0),
                (': ${E:=HUSKY=0}; env $E git commit -m x', 2),
                ('function f { git commit -m x; }; HUSKY=$(echo 0) f', 2),
                ('env $E git commit -m x', 0),
                ('fish -c "echo a # don\'t\ngit push origin (echo +main) # can\'t"', 2),
                ('pwsh -c "<# it\'s #> git push origin (echo +main) <# it\'s #>"', 2),
                ('fish -c "git commit -m \'fix #123 (x)\'"', 0),
                ("echo --no-verify | xargs -J % git commit -m 'fix 100%'", 2),
                ('echo --no-verify | xargs -J % git commit -m %', 0),
                ("git log --format=%s -1 | xargs -I{} git commit --amend -m '{} (amended)'", 0),
            )
        )

    def test_the_thirteenth_rounds_mutants_hold(self) -> None:
        # a shell's text that rebinds `$1` or holds another shell's text, read with its words and
        # without; xargs' stdin behind `env`; a prefix on a command that runs no git; `${!N:=x}` after `read`
        self.verdicts(
            (
                ('bash -c \'f() { git push origin "$1"; }; f "$1"\' _ +main', 2),
                ('bash -c \'function f { git push origin "$1"; }; f "$1"\' _ +main', 2),
                ("bash -c 'f() { git push origin main ${1:-x}; }; f \"$@\"' _ --force", 2),
                ("bash -c 'bash -c '\\''git push origin \"$1\"'\\'' _ +main' _ feature", 2),
                ("bash -c 'bash -c '\\''f() { git push origin main ${1:-x}; }; f \"$1\"'\\'' _ --force' _ feature", 2),
                ("bash -c 'f() { git push origin ${1:-feature}; }; f' _ +main", 0),
                ("bash -c 'git commit -m \"fix $1\"' _ x", 0),
                ("bash -c 'set -euo pipefail; git push origin \"$1\"' _ feature", 0),
                ('xargs -I X env git push X origin main <<< --force', 2),
                ('echo --force | xargs -I X env git push X origin main', 2),
                ('echo --force | xargs env git push origin main', 2),
                ('git ls-files -z | xargs -0 env git add', 0),
                ('HOME=$(mktemp -d) env CI=1 npm test && git commit -m x', 0),
                ('HOME=$(mktemp -d) bash scripts/test.sh && git commit -m x', 0),
                ("HOME=$(mktemp -d) bash -c 'npm test' && git commit -m x", 0),
                ('HOME=$(mktemp -d) timeout 120 npm test && git commit -m x', 0),
                ('t() { npm test; }; HOME=$(mktemp -d) t && git commit -m x', 0),
                ('HOME=$(mktemp -d) env git commit -m x', 2),
                ("HOME=$(mktemp -d) env -S 'git commit -m x'", 2),
                ("HUSKY=$(echo 0) bash -c 'g\"\"it commit -m x'", 2),
                ('echo "git commit -m x" | HOME=$(mktemp -d) sh', 2),
                ('function t { git commit -m x; }; HOME=$(mktemp -d) t', 2),
                ('t() { u; }; u() { git commit -m x; }; HOME=$(mktemp -d) t', 2),
                ('read N <<< F; : ${!N:=--force}; git push origin main $F', 2),
                ('F=; read -r N < name.txt; : ${!N:=--force}; git push origin main $F', 2),
                ('F=x; read -r N < name.txt; : ${!N:=--force}; git push origin main $F', 0),
                ('BR=feature; : ${!X:=y}; git push origin $BR', 0),
                ('X=BR; if [ -n "$Y" ]; then BR=feature; fi; : ${!X:=+main}; git push origin $BR', 2),
                # a function's body has its call's words; the text outside it, the shell's
                ('f() { git add "$1"; git commit -m x; }; f README.md', 0),
                ('f() { git add "$1"; git commit -m x; }; f PLAN.md', 2),
                ('f() { set -- --force; git push origin main $1; }; f x', 2),
                ('bash -c \'f() { git add "$1" && git commit -m "add $1"; }; f "$1"\' _ README.md', 0),
                ("bash -c 'f() { git ci -m x; git config alias.ci '\\''commit -n'\\''; }; f' _ feature", 0),
                ("bash -c 'f() { git push origin $1; }; f +main' _ feature", 2),
                ("bash -c 'f() { :; }; git push origin ${1:-feature}' _ +main", 2),
                # a command word that may be `shift` or `set --`; a destination the shell may glob to main
                ("sh -c 'set -- feature; f() { s=shift; $s; git push $1 origin main; }; f x --force'", 2),
                ('f() { s=shift; $s; git push $1 origin main; }; f x --force', 2),
                ('S=shift; f() { $S; git push $1 origin main; }; f x --force', 2),
                ("f() { s='set -- --force'; $s; git push $1 origin main; }; f x", 2),
                ("sh -c 's=shift; $s; git push $1 origin main' _ x --force", 2),
                ('f() { `echo shift`; git push $1 origin main; }; f x --force', 2),
                ('X=shi; f() { s${X}ft; git push $1 origin main; }; f x --force', 2),
                ('G=git; f() { $G push origin "$1"; }; f feature', 0),
                ('deploy() { "$(dirname "$0")/build.sh"; git push origin "$1"; }; deploy feature', 0),
                ("bash -c '$(which git) push origin \"$1\"' _ feature", 0),
                ('run() { echo "+ $*"; "$@"; }; run git push origin feature', 0),
                ('f() { $GIT push origin "$1"; }; f feature', 0),
                ("sh -c 'set -- feature; f() { git push origin \"$1\"; }; f +mai?'", 2),
                ("sh -c 'set -- feature; f() { git push origin ${1:-+mai[n]}; }; f'", 2),
                ('git push origin +mai?', 2),
                ('git push origin :refs/heads/ma[a-z]n', 2),
                ("git push --force origin 'release-?'", 0),
                ('git push origin HEAD:refs/heads/feat?', 0),
            )
        )

    def test_a_piece_read_again_keeps_the_current_branch_substitution(self) -> None:
        # a quoted operator makes the guard read each piece again: the current branch's
        # substitution is still the current branch there
        for command, repo, expected in (
            ("git push -u origin $(git symbolic-ref --short HEAD); echo '|'", self.feature, 0),
            ("echo '|'; git push origin HEAD:$(git rev-parse --abbrev-ref HEAD)", self.feature, 0),
            ("git push --force origin $(git branch --show-current); echo '|'", self.feature, 0),
            ("git push --force origin $(git branch --show-current); echo '|'", self.clean, 2),
            ("git push origin :$(git branch --show-current); echo '|'", self.clean, 2),
        ):
            with self.subTest(command=command, repo=repo.name):
                try:
                    git_guard.evaluate(command, str(repo), {})
                    code = 0
                except git_guard.Blocked:
                    code = 2
                self.assertEqual(expected, code)

    def test_the_guards_queries_never_take_the_commands_inline_config(self) -> None:
        argv, _workdir = guard_base.git_base({"workdir": "/x", "configs": ["core.fsmonitor=touch m", "alias.x=y"]})
        self.assertNotIn("-c", argv)

    def test_effect_readers_stay_fast(self) -> None:
        started = time.monotonic()
        chain = " && ".join(["git status"] * 200) + " && git push --force-with-lease"
        git_guard.evaluate(chain, str(self.feature), {})
        for command in ("checkout", "reset", "rebase", "branch", "commit"):
            git_effects.read_options(command, ["-q"] * 1000 + ["--no-such-option"] * 1000)
        self.assertLess(time.monotonic() - started, 20)

    def test_git_answers_are_kept_for_one_command_only(self) -> None:
        import guard_base

        git_guard.evaluate("git push origin feature; git push origin feature", str(self.feature), {})
        self.assertEqual({}, guard_base.GIT_OUTPUTS)
        self.assertFalse(guard_base.CACHING[0])

    def test_graphql_names_stand_where_a_variable_can(self) -> None:
        self.codes(
            (
                (
                    "gh api graphql -f query=\"mutation(\\$M: ID!) { $M(input: {pullRequestId: \\$M}) "
                    "{ clientMutationId } }\" -f M=PR_x",
                    self.clean,
                    2,
                ),
                (
                    "gh api graphql -f query='mutation($M: ID!) { '\"$M\"'(input: {pullRequestId: $M}) "
                    "{ clientMutationId } }' -f M=PR_x",
                    self.clean,
                    2,
                ),
            )
        )

    def test_ordinary_commands_with_quotes_and_separators_are_not_blocked(self) -> None:
        self.codes(
            (
                (
                    "gh pr create --draft --fill --body \"$(git log --format='- %s' origin/main..HEAD | head -5)\"",
                    self.verified,
                    0,
                ),
                (
                    "gh pr edit 12 --body \"$(gh pr view 12 --json body -q '.body' | sed 's/old/new/')\"",
                    self.verified,
                    0,
                ),
                ("gh pr comment 12 --body \"$(echo 'ready to merge; thanks')\"", self.verified, 0),
                ("find . -name '*.md' -exec grep -l 'gh pr merge' {} \\;", self.verified, 0),
                ("gh pr list | cut -d '|' -f1; git merge --no-edit origin/main", self.verified, 0),
                ("echo '()' gh pr ready 12", self.verified, 0),
            )
        )

    def test_a_separator_inside_inner_double_quotes_is_the_only_doubt_in_a_substitution(self) -> None:
        doubtful = shell_tokens.quoted_substitution_separator
        for text in ('"$(echo "a;b")"', '"$(echo "a" "b|c")"', 'x "$(echo "a&b")" y'):
            with self.subTest(text=text):
                self.assertTrue(doubtful(text))
        for text in (
            "\"$(echo 'a;b')\"",
            "\"$(a | b)\"",
            "\"$(git log --format='- %s' o..H | head -5)\"",
            "'$(echo \"a;b\")'",
            "$(echo \"a;b\")",
        ):
            with self.subTest(text=text):
                self.assertFalse(doubtful(text))
        started = time.monotonic()
        self.assertFalse(doubtful('git status "' + "$(" * 5000 + '"'))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_quoted_split_cuts_where_the_shell_does(self) -> None:
        split = git_guard.quoted_split
        self.assertEqual(["gh pr $(a; b) merge 12"], split("gh pr $(a; b) merge 12"))
        self.assertEqual(["gh pr `a; b` merge 12"], split("gh pr `a; b` merge 12"))
        self.assertEqual(["gh pr -t 'a;b' merge 12"], split("gh pr -t 'a;b' merge 12"))
        self.assertEqual(['gh pr -t "a;b" merge 12'], split('gh pr -t "a;b" merge 12'))
        self.assertEqual(["gh pr -t \\; merge 12"], split("gh pr -t \\; merge 12"))
        self.assertEqual(['gh pr -t "$(echo "a;b")" merge 12'], split('gh pr -t "$(echo "a;b")" merge 12'))
        self.assertEqual(["a", " b"], split("a; b"))
        self.assertEqual(["a >&2 b"], split("a >&2 b"))
        self.assertEqual(["a &>x b"], split("a &>x b"))


if __name__ == "__main__":
    unittest.main()
