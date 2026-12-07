"""The git guard's reading of git's own words: `parse_git_actions`, configured aliases, and the
scan of substitution bodies for a git commit or push (`has_unsafe_git_substitution`)."""

from __future__ import annotations

import bisect
import functools
import itertools
import math
import os
import re
import shlex
import subprocess
from typing import Iterator

import shell_tokens
from guard_base import SEPARATORS, block, config_pair, git_output, is_git_executable
from gh_text import quoted_split
import shell_dirs
import shell_lex
import shell_payloads
import shell_values
from git_rules import BRACES_UNREADABLE, ENV_CLEARED, FOREIGN_TEXT_UNREADABLE, GIT_UNREADABLE_MAYBE, HOOK_SKIP_ENV, LATER_GIT_UNREADABLE, SUBCOMMAND_UNREADABLE, UNREAD_CONFIG_ENV, UNSET, VALUES_UNREADABLE, unread_config_source


SHELL_KEYWORDS = {"if", "then", "do", "else", "elif", "while", "until", "for", "select", "case", "!", "{"}
# Wrappers that run the rest of the line as a command, after their own options.
RUNNING_WRAPPERS = {"timeout", "nohup", "xargs", "nice", "ionice", "stdbuf", "exec"}
LATER_GIT_LIMIT = 16  # later words of one command read as the command it may run
VALUE_READING_LIMIT = 32  # readings one command's assigned values may make (`shell_values`)
MAYBE_GIT_LIMIT = 16  # expansions in one text read as git (`parse_git_actions`' maybe-git reading)
GIT_GLOBAL_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--attr-source"}
STARTS_COMMANDS = {"env", "sudo", "doas", "eval", "command", "builtin", "nohup", "timeout", "nice", "xargs", "exec"}
GIT_COMMANDS = shell_tokens.GIT_ENTRY_POINTS | {"stage", "send-pack"}
# A plain assignment exports these: the session's environment always has them, so `HOME=/x; git
# commit` changes git's HOME (`HUSKY=0; git commit` does not reach git). `ALLEXPORT`, an env marker
# no query takes, is `set -a` (`set -o allexport`): every later plain assignment is exported.
EXPORTED_NAMES = frozenset(UNREAD_CONFIG_ENV)
ALLEXPORT = "\x00allexport"
EXPORT_MARK = "\x00export:"  # `export NAME` before NAME has a value: a later `NAME=v` is exported
DECLARING = {"declare", "typeset", "local", "readonly"}
STDIN_WORD = "{}"  # the words xargs appends or puts where its replace string stands, read as `find -exec`'s
PLACING_RUNNERS = {"parallel", "fd", "fdfind"}  # run a command with words they add (`fd -x git add`)
# xargs' short options (GNU's and BSD's): the ones that take a value, and the ones that take one only
# glued on (`-i{}`, `-e`, `-l`); `-I` and `-J` give the replace string, `-i` and `--replace` `{}` by default
XARGS_VALUE_LETTERS = set("IJLnPsdEaRS")
XARGS_GLUED_LETTERS = set("iel")


def xargs_replace(words: list[str]) -> tuple[str | None, bool, bool]:
    """The replace string xargs' options give (`-I %`, `-IX`, `-J %`, `-i`, `-iR`, `--replace=R`;
    the last one wins), or None; whether xargs may append the words it reads as well: without a
    replace string it does, and so may GNU's with a count option beside it (`-n`, `-L`, `-s`); and
    whether only a word that is the string is replaced (BSD's `-J`: `-m 'fix 100%'` keeps its `%`)."""
    replace: str | None = None
    whole = False
    counted = False
    for index, word in enumerate(words):
        if word == "--replace" or word.startswith("--replace="):
            replace, whole = word.partition("=")[2] or "{}", False
            continue
        if word.startswith(("--max-args", "--max-lines", "--max-chars")):
            counted = True
            continue
        if not word.startswith("-") or word.startswith("--") or word == "-":
            continue
        for position, letter in enumerate(word[1:], 1):
            glued = word[position + 1 :]
            if letter in "IJ":
                replace = glued or (words[index + 1] if index + 1 < len(words) else "") or None
                whole = letter == "J"
                break
            if letter == "i":
                replace, whole = glued or "{}", False
                break
            if letter in "nLls":
                counted = True
            if letter in XARGS_VALUE_LETTERS or letter in XARGS_GLUED_LETTERS:
                break  # the rest of the word (or the next one) is its value
    return replace, replace is None or counted, whole


# the variables that tell a hook manager to skip hooks, or move git's config: set where the walker
# does not carry them to git (`env_write_doubt`), a commit or push may skip its hooks
# a command word that runs text or the words after it, read as the command when a variable holds it
REREAD_HEADS = (
    shell_tokens.SHELLS | shell_payloads.PWSH | shell_tokens.WRAPPERS | {"eval", "env", "trap", "source", ".", "builtin", "fish"}
)
FOREIGN_GIT_VERB = re.compile(r"\b(push|commit)\b")
FISH_EXPORT = re.compile(r"(?:^|[;&|\s])set\s+(?:-\w+\s+)*(?:-\w*x\w*|--export)\b")
FOREIGN_GH_VERB = re.compile(r"\b(ready|merge|create|new|revert)\b")
SENSITIVE_ENV = frozenset(name for name, _skips in HOOK_SKIP_ENV) | frozenset(UNREAD_CONFIG_ENV)
DOUBTED_SUBCOMMANDS = {"commit", "push", "merge", "am", "rebase", "pull", "cherry-pick", "revert"}
HEAD_RESETS = {"{", "}", "()", "!", "then", "do", "else", "elif", "if", "while", "until", "time"}  # a command word follows
MODELED_WRITERS = {"unset", "declare", "typeset", "local", "readonly"}  # read by the walker at the top level
BUILT_NAME = re.compile(r"\b(?:export|declare|typeset|local|readonly|env)\s[^;&|\n]*[$`]")
ENV_VALUE_WORDS = {"-u", "-C", "-S", "-P", "-a", "--unset", "--chdir", "--split-string", "--argv0"}


def assignment_places(tokens: list[str]) -> dict[str, list[int]]:
    """Each assigned name's token indexes, kept on a `Tokens` list (read once per assignment)."""
    cached = getattr(tokens, "assignment_places", None)
    if cached is not None and cached[0] == len(tokens):
        return cached[1]
    places: dict[str, list[int]] = {}
    for index, token in enumerate(tokens):
        found = shell_values.ASSIGNMENT.match(token)
        if found:
            places.setdefault(found.group(1), []).append(index)
    try:
        tokens.assignment_places = (len(tokens), places)  # type: ignore[attr-defined]
    except AttributeError:
        pass  # a plain list: read again on the next call
    return places


def assignment_is_statement(tokens: list[str], index: int, after: int, name: str, value: str) -> bool:
    """Whether the assignment at token `index` (`after`: the token past it and the assignments
    beside it) is a statement, which lasts, rather than a prefix of a command. The tokens keep no
    spaces, so where the command's text is known it is read there (`shell_lex.assignment_readings`:
    `HOME=$(pwd)/.home; git commit` is a statement, `HOME=$(mktemp -d) npm test` a prefix, as is
    the same inside an `if`), a statement if any reading of the name is one. Without the text, a
    value whose `$(` or backtick span the lexer cut is a prefix only when a word other than an
    assignment follows its merged form."""
    count = len(tokens)
    text = getattr(tokens, "cleaned", "")
    if text:
        readings = shell_lex.assignment_readings(text, name)
        if readings:
            # the readings in order, one per assignment of the name; else a statement if any is one
            places = assignment_places(tokens).get(name, [])
            if len(places) == len(readings) and index in places:
                return not readings[places.index(index)]
            return not all(readings)
    statement = after >= count or tokens[after] in SEPARATORS
    if (statement and after < count and shell_lex.opens_substitution(tokens, after)) or value.count("`") % 2:
        words = shell_lex.join_backtick_words(shell_tokens.command_words(tokens, index, merge=True)[0])
        return all(ASSIGNMENT.match(word) for word in words)
    return statement


def env_write_doubt(tokens: list[str], values: dict) -> str | None:
    """How the command may set a hook or config variable (`SENSITIVE_ENV`) where the walker does not
    carry it to git, or None: an operand of a builtin that assigns (`read -r HOME`, `printf -v
    HOME`), a `for` name, an append, an assignment that is neither a top-level statement nor a prefix
    (`f() { HOME=/x; }; f`, a branch, a group), an assignment or export in `eval` or `trap` text, or a
    name built by an expansion behind `export` or `declare` (`export $A=0`), or behind `env` a variable
    the command sets to an assignment or to what the guard cannot read (`E=HUSKY=0; env $E git`)."""
    text = " ".join(tokens)
    if not any(name in text for name in SENSITIVE_ENV) and not BUILT_NAME.search(text):
        return None  # no such variable named, and no name an expansion builds
    names = set(SENSITIVE_ENV)
    top = shell_values.top_level_flags(tokens)
    functions = shell_values.defined_functions(tokens)  # `f() { ... }`, `function f { ... }`
    # set in the command: by an assignment or a default (`: ${E:=HUSKY=0}`)
    assigned_here = {match.group(1) for match in map(shell_values.ASSIGNMENT.match, tokens) if match}
    assigned_here |= shell_values.default_writes(text)
    count = len(tokens)
    # the builtins the walker reads where they stand at the top level (`unset HOME`, `declare -x
    # HOME=/x`): their segments are left out of the builtin scan
    # (not one with an operand the walker cannot read: `declare -x $N`, `N=HUSKY=0`)
    scanned: list[str] = []
    head: str | None = None
    segment: list[int] = []
    for index, token in enumerate(tokens):
        if token in SEPARATORS or token in HEAD_RESETS:
            head, segment = None, []
        elif head is None and not shell_values.ASSIGNMENT.match(token):
            head = token
        modeled = head in MODELED_WRITERS and top[index] and token not in SEPARATORS
        if modeled and ("$" in token or "`" in token) and not shell_values.ASSIGNMENT.match(token):
            for k in segment:
                scanned[k] = tokens[k]  # the segment as it stands
            segment, head = [], "?"
            scanned.append(token)
            continue
        scanned.append(";" if modeled else token)
        if modeled:
            segment.append(index)
    held = {name: (set(value.candidates), value.unknown) for name, value in values.items()}
    written = shell_values.token_writes(scanned, names, nested=False, held=held)
    if written:
        return f"`{sorted(written)[0]}` written by a builtin such as `read` or `printf -v`, or below the top level"
    head = None
    for index, token in enumerate(tokens):
        if token in SEPARATORS or token in HEAD_RESETS:
            head = None
            continue
        match = shell_values.ASSIGNMENT.match(token)
        if match and match.group(1) in names:
            if match.group(2):
                return f"an append to `{match.group(1)}`"
            if shell_values.command_position(tokens, index) and ("$" in match.group(3) or "`" in match.group(3)):
                # `HUSKY=$(echo 0) git commit`: the lexer cuts the prefix from its command at the `(`;
                # a prefix of a command that runs no git it can see (`HOME=$PWD/x npm ci`) is no doubt
                words = shell_lex.join_backtick_words(shell_tokens.command_words(tokens, index, merge=True)[0])
                command = list(itertools.dropwhile(lambda word: bool(shell_values.ASSIGNMENT.match(word)), words))
                if prefix_runs_text(command, tokens, functions) or any(
                    is_git_executable(word) or "$" in word or "`" in word or shell_tokens.WORD_GIT.search(word) for word in command
                ):
                    # (a shell, `eval`, a wrapper or a function the command defines may run git too)
                    return f"`{match.group(1)}` set to a value the guard cannot read on a command that may run git"
            if shell_values.command_position(tokens, index):
                after = index + 1
                while after < count and tokens[after] not in SEPARATORS and shell_values.ASSIGNMENT.match(tokens[after]):
                    after += 1
                prefix = not assignment_is_statement(tokens, index, after, match.group(1), match.group(3))
                if not prefix and not top[index]:
                    return f"`{match.group(1)}` set in a function, group, branch or subshell"
            elif head in MODELED_WRITERS | {"export"} and not top[index]:
                return f"`{match.group(1)}` exported in a function, group, branch or subshell"
        if head is None and not shell_values.ASSIGNMENT.match(token) and token not in SEPARATORS:
            head = token
        if token == "for" and index + 1 < count and tokens[index + 1] in names:
            return f"`{tokens[index + 1]}` set by `for`"
        if not shell_values.command_position(tokens, index):
            continue
        end = segment_end_index(tokens, index + 1)
        if token in {"eval", "trap"}:
            for word in tokens[index + 1 : end]:
                sub = shell_tokens_or_empty(word)
                if shell_values.token_writes(sub, names) or any(
                    (shell_values.ASSIGNMENT.match(t) and shell_values.ASSIGNMENT.match(t).group(1) in names) or (t in names and k and sub[k - 1] == "export")
                    for k, t in enumerate(sub)
                ):
                    return f"a hook or config variable set in `{token}` text"
        if token in {"export", "declare", "typeset", "local", "readonly", "env"}:
            words = tokens[index + 1 : end]
            for k, word in enumerate(words):
                name = word.split("=", 1)[0]
                glued = "=" in word and ("$" in name or "`" in name)
                name = shell_values.plain_variable(word) or ""
                held = values.get(name)
                bare = (
                    token == "env" and "=" not in word and held is not None and (not k or words[k - 1] not in ENV_VALUE_WORDS)
                    and (held.unknown or any("=" in candidate for candidate in held.candidates))
                    # (set here: `E=HUSKY=0`, `read E`; not only made unknown by an `eval` around this text)
                    and (name in assigned_here or name in shell_values.token_writes(tokens, {name}, nested=False))
                )
                if glued or bare:
                    return f"a variable name built by an expansion after `{token}` (`{word}`)"
                if token == "env" and not word.startswith("-") and "=" not in word:
                    break  # the command env runs
    return None


TEXT_RUNNERS = REREAD_HEADS | RUNNING_WRAPPERS | STARTS_COMMANDS


def prefix_runs_text(command: list[str], tokens: list[str], functions: set[str]) -> bool:
    """Whether the command a prefix stands on may run git the guard reads as text: past `env`,
    `timeout`, `nice` and the like, a shell reading `-c` text or stdin, `eval`, `trap`, `source`,
    pwsh, fish, or a function the command defines whose body may run git (`function_runs_git`). A
    plain command (`env CI=1 npm test`) or a shell's script file (`bash scripts/test.sh`, read by
    neither) is none."""
    if not command:
        return False
    argv, effects = shell_tokens.strip_prefixes(command)
    if effects.split is not None:
        return True  # `env -S '...'`
    if not argv:
        return False
    name = shell_tokens.head_name(argv[0])
    if argv[0] in functions:
        return function_runs_git(tokens, argv[0], functions)
    if name in shell_lex.SHELLS:
        operands = [word for word in argv[1:] if not word.startswith(("-", "+"))]
        if any(shell_tokens.is_shell_command_flag(word) for word in argv[1:]):
            # a plain `-c` text that runs nothing that may run git (`bash -c 'npm test'`) is none
            return not operands or not plain_text_runs_nothing(operands[0], functions)
        return not operands or bool(shell_tokens.STDIN_SCRIPT.fullmatch(operands[0]))
    return name in TEXT_RUNNERS


def plain_text_runs_nothing(text: str, functions: set[str]) -> bool:
    """Whether a shell's text holds no quote, escape or expansion, and no word that may run git."""
    if any(mark in text for mark in "'\"\\$`"):
        return False
    return not any(
        word in functions or shell_tokens.head_name(word) in TEXT_RUNNERS or is_git_executable(word)
        or shell_tokens.WORD_GIT.search(word)
        for word in shell_tokens_or_empty(text)
    )


def function_runs_git(tokens: list[str], name: str, functions: set[str]) -> bool:
    """Whether a `{ ... }` body the command gives function `name` holds a word that may run git:
    git, an expansion, a command that runs text, or a function (another, or itself). A body of any
    other form (`f() ( ... )`) is read as one that may."""
    count = len(tokens)
    for k in range(count - 1):
        if tokens[k] == "function" and tokens[k + 1] == name:
            start = k + 2 + (tokens[k + 2 : k + 3] == ["()"])
        elif tokens[k] == name and tokens[k + 1] == "()" and (not k or tokens[k - 1] != "function"):
            start = k + 2
        else:
            continue
        if tokens[start : start + 1] != ["{"]:
            return True
        depth, j = 1, start + 1
        while j < count and depth:
            word = tokens[j]
            if word == "{":
                depth += 1
            elif word == "}":
                depth -= 1
            elif (
                word in functions or shell_tokens.head_name(word) in TEXT_RUNNERS or is_git_executable(word)
                or "$" in word or "`" in word or shell_tokens.WORD_GIT.search(word)
            ):
                return True
            j += 1
        if depth:
            return True
    return False


def subcommand_readings(word: str, shell_vars: dict, values: dict | None = None) -> list[str]:
    """The git subcommands a word may be: itself, a variable set in the same command (`P=push; git
    $P`), what an expansion may come out as (`${S:-push}`), or, for an expansion the guard cannot
    read, both `push` and `commit`, so either check runs. A variable that may still hold the
    environment's value (`(P=status); git $P`, `shell_values.Value.bare`) is read both ways."""
    name = shell_var_name(word)
    held: list[str] = []
    if name is not None and name in shell_vars:
        held = [shell_vars[name]]
        value = (values or {}).get(name)
        if value is None or not value.bare:
            return held
    if "$" not in word and "`" not in word:
        return [word]
    known = sorted(shell_tokens.may_be(word, {"push", "commit", "add", "stage", "send-pack"}))
    return held + [subcommand for subcommand in known or ["push", "commit"] if subcommand not in held]


def git_word_after(tokens: list[str], k: int, end: int) -> int:
    """The index of the first word from `k` on that is not one of git's options or a redirection
    (`git -C d 2>/dev/null push`, `$GIT 2>/dev/null commit`: the subcommand)."""
    while k < end and not ("$" in tokens[k] or "`" in tokens[k]):
        if shell_lex.opens_substitution(tokens, k):
            # an option's value with a `$(...)` in it (`-c x=$(echo y)`, `-C $(pwd)`): one word
            close = substitution_close(tokens, k - 1, end)
            if close is None:
                return end
            k = close + 1
        elif tokens[k] in shell_tokens.REDIRECTIONS:
            k += 2  # the operator and its target
        elif isinstance(tokens[k], shell_tokens.FdWord) and k + 1 < end:
            k += 1
        elif tokens[k].startswith("-"):
            k += 2 if tokens[k] in GIT_GLOBAL_VALUE else 1
        else:
            break
    return k


def substitution_close(tokens: list[str], start: int, end: int) -> int | None:
    """The index of the `)` that closes the `$(` at token `start` (`$`, `(`, ..., `)`)."""
    depth = 0
    for index in range(start + 1, end):
        if tokens[index] == "(":
            depth += 1
        elif tokens[index] == ")":
            depth -= 1
            if depth == 0:
                return index
    return None


def may_run_git(tokens: list[str], j: int, end: int, aliases: frozenset = frozenset(), git_names: frozenset = frozenset()) -> bool:
    """Whether the word at token `j`, behind a command the guard does not know, may start a
    command that runs git: git followed by a git command or a configured alias (`setsid git push`,
    `setsid git ci`; `pytest -k git tests` names none), a dashed entry point (`git-push`), an
    expansion a git command follows (`$GIT`, an unquoted `$(which git)`), a shell with a `-c` text,
    or a command that runs the rest of its words (`env`, `sudo`, `eval`), with git among them."""
    word = tokens[j]
    name = shell_tokens.head_name(word)
    if word == "$" and j + 1 < end and tokens[j + 1] == "(":
        # `setsid $(which git) commit`: the lexer splits the substitution into its own tokens
        close = substitution_close(tokens, j, end)
        k = git_word_after(tokens, close + 1, end) if close is not None else end
        return k < end and tokens[k] in (git_command_names() or GIT_COMMANDS)
    known = shell_values.plain_variable(word) in git_names  # `G=git; setsid $G $P ...`: git
    if known or is_git_executable(word) or (("$" in word or "`" in word) and "git" in shell_tokens.may_be(word, {"git"})):
        k = git_word_after(tokens, j + 1, end)
        defines_alias = any("alias." in t.lower() for t in tokens[j + 1 : k])  # `-c alias.x=`, `--config-env=alias.x=V`
        expanded = k < end and ("$" in tokens[k] or "`" in tokens[k] or ("{" in tokens[k] and "," in tokens[k]))
        return k < end and (tokens[k] in GIT_COMMANDS or tokens[k] in aliases or defines_alias or expanded)
    if name.startswith("git-") and name[4:] in GIT_COMMANDS:
        return True
    if "$" in word or "`" in word:
        # `setsid $GIT push`, `svn --username "$U" commit`: an expansion a git command name follows
        # may be git (read by git's own rules: `parse_git_actions`' maybe-git reading)
        k = git_word_after(tokens, j + 1, end)
        names = git_command_names() or GIT_COMMANDS
        return k < end and tokens[k] in names
    rest = tokens[j + 1 : end]
    if name in shell_tokens.SHELLS or shell_tokens.SHELL_NAME.fullmatch(name):
        return any(shell_tokens.is_shell_command_flag(t) for t in rest) and any(shell_tokens.WORD_GIT.search(t) for t in rest)
    if name in STARTS_COMMANDS:
        return any(is_git_executable(t) or shell_tokens.WORD_GIT.search(t) for t in rest)
    return False
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")


def resolve_path(base: str, path: str) -> str:
    if os.path.isabs(path):
        return path
    return os.path.abspath(os.path.join(base, path))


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
    """A `-c KEY=VALUE` (or `--config-env`) of the action; a key with an expansion is registered in
    each form it may come out as too (`-c core.hooks${X}Path=/dev/null`)."""
    key, value = config_pair(raw_config)
    forms = [key] + (sorted(shell_lex.residues(key) - {key}) if "$" in key or "`" in key else [])
    for form in forms:
        action["configs"].append(f"{form}={value}" if "=" in raw_config else form)
        if form.lower().startswith("alias."):
            action["aliases"][form.split(".", 1)[1]] = "commit --no-verify" if value == "<config-env>" else value


def shell_tokens_or_empty(command_text: str) -> list[str]:
    try:
        return shell_tokens.tokenize(command_text)
    except ValueError:
        return []


def single_quotes_left_out(text: str) -> str | None:
    """fish's or pwsh's text with each single-quoted string emptied (they are literal in both), or
    None where an apostrophe may be no quote: one in a comment (`# don't`, pwsh's `<# ... #>`)."""
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "'":
            close = text.find("'", index + 1)
            if close < 0:
                return None
            out.append("''")
            index = close + 1
            continue
        if char == "#" and (index == 0 or text[index - 1] in " \t\n;|&(<"):
            return None  # a comment
        out.append(char)
        index += 1
    return "".join(out)


def shell_payload_readings(command_text: str, positional: list[str]) -> list[list[str]]:
    """A shell's text with the call's words put in (`expand_shell_payload`); where the text gives
    `$1` another meaning (a function's body, `set --`, `shift`), read twice: with the words left
    out there, and with them put in as main does (`bash -c 'f() { git push origin "$1"; }; f "$1"'
    _ +main`). A word with a space may be another shell's text, whose `$1` is its own where quotes
    the lexer drops kept it from this shell: it is read both ways too. Either reading can only add;
    the second is read only where it differs, since each reading's commands come before the next's."""
    readings = [expand_shell_payload(command_text, positional)]
    nested = shell_tokens_or_empty(command_text)
    if positional[1:] and nested and (
        payload_rebinds(nested) or any("$" in token and SPACE_IN_WORD.search(token) for token in nested)
    ):
        filled = expand_shell_payload(command_text, positional, fill=True)
        if filled != readings[0]:
            readings.append(filled)
    return readings


def payload_rebinds(nested: list[str]) -> bool:
    return bool(shell_values.defined_functions(nested)) or moves_positional(nested)


def moves_positional(tokens: list[str], known: dict | None = None) -> bool:
    """`set -- x`, `shift`, or a command word that may be one (`s=shift; $s`): the text's `$1` is not
    the word it was given where it stands."""
    return shell_values.sets_positional(tokens) or "shift" in tokens or hidden_positional_move(tokens, known or {})


# what a command word may be that moves the positional parameters, or runs a word that does
MOVING_COMMANDS = {"shift", "set", "eval", "builtin", "command", "source", "."}


def hidden_positional_move(tokens: list[str], known: dict) -> bool:
    """Whether a command word is an expansion that may be `shift` or `set --` (`s=shift; $s`,
    `$(echo shift)`): any but the positional parameters themselves (`"$@"`), a name whose value,
    set in `tokens` or `known`, is a literal command other than those (`G=git; $G push`), and a
    name neither sets, the session environment's (`$GIT push`; not read, as elsewhere)."""
    values = dict(known)
    for index, token in enumerate(tokens):
        found = shell_values.ASSIGNMENT.match(token)
        if found:
            values[found.group(1)] = found.group(3)
            continue
        if ("$" not in token and "`" not in token) or token in POSITIONAL_ALL or POSITIONAL_REF.match(token):
            continue
        if not shell_values.command_position(tokens, index):
            continue
        name = shell_values.plain_variable(token)
        if name and name not in values:
            continue
        word = token
        if token.startswith("`") and token.count("`") % 2:
            # a backtick span the tokens split (`` `echo shift` ``): the whole span is the word
            end = index + 1
            while end < len(tokens) and tokens[end].count("`") % 2 == 0:
                end += 1
            word = " ".join(tokens[index : end + 1])
        if not name and not may_be_moving_word(word):
            continue
        value = values.get(name) if name else None
        words = value.split() if isinstance(value, str) and not shell_values.UNREADABLE_VALUE.search(value) else []
        if words and words[0] not in MOVING_COMMANDS:
            continue
        return True
    return False


EXPANSION_PART = re.compile(r"\$\((?:[^()]|\([^()]*\))*\)|`[^`]*`|\$\{[^}]*\}|\$\w+")
SUBSTITUTION_BODY = re.compile(r"[\"']?(?:\$\(((?:[^()]|\([^()]*\))*)\)|`([^`]*)`)[\"']?")


def may_be_moving_word(token: str) -> bool:
    """Whether a word with an expansion may come out as a `MOVING_COMMANDS` word: each literal
    piece glued to it fits in one (`s${X}ft`; not `"$(dirname "$0")/build.sh"`), and it is not a
    lookup of another command, which prints a path (`$(which git)`)."""
    pieces = [piece.strip("\"'") for piece in EXPANSION_PART.split(token)]
    if any(piece and not any(piece in word for word in MOVING_COMMANDS) for piece in pieces):
        return False
    whole = SUBSTITUTION_BODY.fullmatch(token)
    body = whole and (whole.group(1) if whole.group(1) is not None else whole.group(2))
    lookup = shell_tokens.LOOKUP_BODY.fullmatch(body) if body else None
    return not (lookup and lookup.group(1) not in MOVING_COMMANDS)


def function_body_indexes(tokens: list[str]) -> set[int]:
    """The indexes of the tokens in a function's body, read as the walk reads one: to the first `}`
    (`f() { ...; }`, `function f { ...; }`, `function f() { ...; }`)."""
    inside: set[int] = set()
    for index, token in enumerate(tokens):
        if token == "()" and index:
            brace = index + 1
        elif token == "function" and index + 1 < len(tokens):
            brace = index + 2 + (tokens[index + 2 : index + 3] == ["()"])
        else:
            continue
        if tokens[brace : brace + 1] == ["{"]:
            end = brace + 1
            while end < len(tokens) and tokens[end] != "}":
                end += 1
            inside.update(range(brace + 1, end))
    return inside


def expand_shell_payload(command_text: str, positional: list[str], fill: bool = False) -> list[str]:
    nested = shell_tokens_or_empty(command_text)
    if not nested:
        return []
    expanded = shell_tokens.Tokens()
    expanded.quoted_operators = getattr(nested, "quoted_operators", False)
    expanded.cleaned = getattr(nested, "cleaned", "")  # (the spaces the tokens lose: `assignment_is_statement`)
    positional_zero = positional[0] if positional else ""
    positional_args = positional[1:] if positional else []
    # where `set --` or `shift` moves `$1`, the call's words are not put in: what stands there is
    # read as unreadable; in a function's body, `$1` is its call's (`f() { git add "$1"; }; f "$1"`),
    # read by the walk where the function is called (with `fill`, they are put in everywhere, but
    # no default: `shell_payload_readings`)
    moves = moves_positional(nested)
    bodies = function_body_indexes(nested)
    if moves and not fill:
        positional_args = []
    for index, token in enumerate(nested):
        args = [] if index in bodies and not fill else positional_args
        if token in {"$@", "${@}", "\\$@", "\\${@}"}:
            if args:
                expanded.extend(args)
            else:
                expanded.append(token)
        elif token in {"$*", "${*}", "\\$*", "\\${*}"}:
            # unquoted, `$*` splits into words as `$@` does; the quotes are gone by here
            if args:
                expanded.extend(args)
            else:
                expanded.append(token)
        else:
            # `${1:-x}`, `\${1-x}`: the word the call gives, or the literal default (`POSITIONAL_DEFAULT`);
            # not where `$1` moves or is a function's, nor in a word with a space, another shell's
            # text (`bash -c "bash -c 'git push \${1:-+main}'"`: the inner shell has no words)
            replaced = POSITIONAL_DEFAULT.sub(
                lambda match: defaulted_word(match, positional_args), token.replace("\\${", "${")
            ) if (
                "${" in token and not moves and index not in bodies and not SPACE_IN_WORD.search(token)
            ) else token
            if positional_zero:
                replaced = replaced.replace("\\${0}", positional_zero).replace("${0}", positional_zero)
                replaced = replaced.replace("\\$0", positional_zero).replace("$0", positional_zero)
            # (a word with a space may be another shell's text, its `$1` its own: with `fill` only)
            given = args if fill or not SPACE_IN_WORD.search(token) else []
            for number, value in enumerate(given, start=1):
                replaced = replaced.replace(f"\\${{{number}}}", value).replace(f"${{{number}}}", value)
                replaced = replaced.replace(f"\\${number}", value).replace(f"${number}", value)
            expanded.append(replaced)
    return expanded


POSITIONAL_USE = re.compile(r"\$\{([1-9][0-9]*)\}|\$([1-9])")
SPACE_IN_WORD = re.compile(r"\s")


def defaulted_word(match: re.Match, positional: list[str]) -> str:
    """A `POSITIONAL_DEFAULT` match filled in: the call's word, or the default when the call gives
    none (or, with `:`, an empty one)."""
    number = int(match.group(1))
    word = positional[number - 1] if number <= len(positional) else None
    return match.group(3) if word is None or (match.group(2) and not word) else word


def expand_positional_tokens(
    tokens: list[str], positional: list[str], every: bool = False, split_star: bool = False, split_values: bool = False,
    plain: bool = False,
) -> list[str]:
    """A function body with the call's words for its positional parameters: `$@` as the words and
    `$*` as one word (`split_star`: as the words, which bash does unquoted); with `every`, also each
    `$N` or `${N}` the call gives, wherever it stands in a word (`git push $1 origin main`, `--$1`),
    and with `plain`, only in a word with no space (`git add "$1"`). The lexer has dropped the
    quotes, so a `$1` in a nested shell's text, a word with a space, is filled in too with `every`:
    the callers read every form, which can only add."""
    expanded: list[str] = []

    def given(match: re.Match) -> str:
        number = int(match.group(1) or match.group(2))
        return positional[number - 1] if number <= len(positional) else match.group(0)

    def defaulted(match: re.Match) -> str:
        return defaulted_word(match, positional)

    for token in tokens:
        reference = POSITIONAL_REF.match(token) if split_values else None
        if token in {"$@", "${@}"} or (split_star and token in {"$*", "${*}"}):
            expanded.extend(positional)
        elif token in {"$*", "${*}"}:
            expanded.append(" ".join(positional))
        elif reference and int(reference.group(1) or reference.group(2)) <= len(positional):
            # an unquoted `$1` the call gives words with spaces (`f '--force origin main'`): split
            expanded.extend(positional[int(reference.group(1) or reference.group(2)) - 1].split())
        else:
            fills = every or (plain and not SPACE_IN_WORD.search(token))
            filled = POSITIONAL_DEFAULT.sub(defaulted, token) if fills and "${" in token else token
            expanded.append(POSITIONAL_USE.sub(given, filled) if fills and "$" in filled else filled)
    return expanded


# what makes a body's positional parameters other than the call's words where they stand: `shift`,
# an operator form (`${1:-x}`, `${@:2}`, `${@: -1}`), an indirect one (`${!#}`), `set --` (read apart)
POSITIONAL_DOUBT = re.compile(
    r"(?:^|[\s;&|({])shift(?:$|[\s;&|)}])|\$\{(?:[1-9][0-9]*(?!:?-[^}$`]*\})|[@*])[:\-=+?#%/^,]|\$\{!"
)
# `${1:-feature}`, `${2-x}`: the call's word, or a literal default when the call gives none (or, with
# `:`, an empty one): read as one or the other (`expand_positional_tokens`)
POSITIONAL_DEFAULT = re.compile(r"\$\{([1-9][0-9]*)(:?)-([^}$`]*)\}")


POSITIONAL_REF = re.compile(r"^\\?\$(?:([1-9])|\{([1-9][0-9]*)\})$")
POSITIONAL_ALL = {"$*", "${*}", "$@", "${@}", "\\$*", "\\${*}", "\\$@", "\\${@}"}


def value_slot(tokens: list[str], index: int) -> bool:
    """Whether token `index` stands where a word with a space could run nothing: the command word,
    or git's subcommand (past git's options and their values)."""
    if index == 0 or tokens[index - 1] in SEPARATORS or tokens[index - 1] in SHELL_KEYWORDS:
        return True
    j = index - 1
    while j >= 0:
        if j >= 1 and tokens[j - 1] in GIT_GLOBAL_VALUE:
            j -= 2
        elif tokens[j].startswith("-"):
            j -= 1
        else:
            break
    return j >= 0 and is_git_executable(tokens[j])


def positional_split(tokens: list[str], args: list[str]) -> list[str] | None:
    """`tokens` (a function body, a `sh -c` text) with the positional parameters split into words
    where they stand in a command word or git's subcommand (`f() { git $*; }; f push --force`,
    `sh -c 'git $@' _ 'push --force origin main'`), or None when that changes nothing. Elsewhere
    they stay as `expand_positional_tokens` reads them (`git commit -m "$*"`)."""
    out: list[str] = []
    changed = False
    for index, token in enumerate(tokens):
        if value_slot(tokens, index):
            if token in POSITIONAL_ALL:
                out.extend(word for arg in args for word in arg.split())
                changed = True
                continue
            match = POSITIONAL_REF.match(token)
            if match:
                number = int(match.group(1) or match.group(2))
                if number <= len(args) and args[number - 1].split() != [args[number - 1]]:
                    out.extend(args[number - 1].split())
                    changed = True
                    continue
        out.append(token)
    return out if changed else None


PLAIN_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
PUSHES = {"push", "send-pack"}


def value_word_readings(readings: list, values: dict) -> list | None:
    """More readings of git's words, as (words, positions, for a push only):
    - each `$N` or `${N}` the command gives literal values, wherever it stands in a word, by each
      of them, one value per name in a reading (`F=--force; git push origin main $F`, `F=force;
      git push --$F origin main`); for a push, a value with a space split as well (`F="origin
      +main"; git push $F`: unquoted, bash splits it, and the lexer has dropped the quotes);
    - for a push, each word whose expansions may come out empty or as their default as each option
      or forcing or deleting refspec it may then be (`git push origin main ${X}--force`,
      `--for${X}ce`, `${X:-+main}`): a variable the command never touches is the session's.
    None past `VALUE_READING_LIMIT` readings (the caller blocks)."""
    extra = []
    known = {name for name, value in values.items() if value.candidates}
    for words, positions in readings:
        names = sorted(
            {match.group(1) or match.group(2) for word in words[1:] for match in PLAIN_REFERENCE.finditer(word)} & known
        )
        options = [sorted(values[name].candidates) for name in names]
        slots = [
            (k, sorted(option for option in shell_lex.residues(word) if option[:1] in {"-", "+", ":"}))
            for k, word in enumerate(words)
            if k and ("$" in word or "`" in word)
        ]
        slots = [(k, choices) for k, choices in slots if choices]
        valued = math.prod(len(choices) for choices in options) if names else 0
        emptied = math.prod(len(choices) for _k, choices in slots) if slots else 0
        if valued > VALUE_READING_LIMIT or emptied > VALUE_READING_LIMIT:
            return None
        for combination in itertools.product(*options) if names else ():
            table = dict(zip(names, combination))
            replaced = [words[0]] + [
                PLAIN_REFERENCE.sub(lambda match: table.get(match.group(1) or match.group(2), match.group(0)), word)
                for word in words[1:]
            ]
            extra.append((replaced, positions, False))
            if any(WHITESPACE.search(value) for value in combination):
                split: list[str] = []
                split_positions: list[int] = []
                for k, word in enumerate(replaced):
                    pieces = word.split() if k and word != words[k] and WHITESPACE.search(word) else [word]
                    split.extend(pieces)
                    split_positions.extend([positions[k]] * len(pieces))
                extra.append((split, split_positions, True))
        for combination in itertools.product(*(choices for _k, choices in slots)) if slots else ():
            replaced = list(words)
            for (k, _choices), value in zip(slots, combination):
                replaced[k] = value
            extra.append((replaced, positions, True))
    return extra


def shell_var_name(token: str) -> str | None:
    if token.startswith("${") and token.endswith("}"):
        return token[2:-1]
    if token.startswith("$") and len(token) > 1:
        return token[1:]
    return None


SUBSTITUTION_START = re.compile(r"`|\$\(|<\(")
GIT_WORD_START = re.compile(r"\bgit(?=[\s\-$])", re.I)
WHITESPACE = re.compile(r"\s")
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


def has_unsafe_git_substitution(command_text: str) -> bool:
    return any(body_runs_git_commit_or_push(body) for body in substitution_bodies(command_text))


def segment_end_index(tokens: list[str], start: int) -> int:
    end = start
    while end < len(tokens) and tokens[end] not in SEPARATORS:
        end += 1
    return end


def command_end_index(tokens: list[str], start: int) -> int:
    """`segment_end_index`, stepping over each `$( ... )` as one word (`setsid $(which git) commit`
    is one command; the lexer gives the substitution's parentheses tokens of their own), a word
    glued before it too (`-c x=$(echo y)`)."""
    end = start
    while end < len(tokens) and tokens[end] not in SEPARATORS:
        if end + 1 < len(tokens) and shell_lex.opens_substitution(tokens, end + 1):
            close = substitution_close(tokens, end, len(tokens))
            if close is None:
                return len(tokens)
            end = close
        end += 1
    return end


def git_words(tokens: list[str], start: int, untrusted: bool) -> tuple[list[str], list[int], int, bool]:
    """The words of the git command at `start`: its substitutions are one word each and its
    redirections are gone, so globals, subcommand and arguments are read from git's own words."""
    return shell_tokens.command_words(tokens, start, merge=not untrusted)


def git_readings(tokens: list[str], start: int, untrusted: bool) -> list[tuple[list[str], list[int]]]:
    """Every way the shell may hand git its words (`git_words`): also as they stand when a quoted
    operator is about (`git push -o '>' --force origin main`: the `>` is a word, not a
    redirection), and without the words that may expand to nothing (`git $X push --force`).
    A wrong guess can only block more, so every reading is checked."""
    words, positions, _end, _cut = git_words(tokens, start, untrusted)
    readings = [(words, positions)]
    if untrusted:
        raw, raw_positions, _end, _cut = shell_tokens.command_words(tokens, start, merge=False, keep_redirections=True)
        if raw != words:
            readings.append((raw, raw_positions))
    for reading_words, reading_positions in list(readings):
        kept = vanish_kept(reading_words)
        if len(kept) != len(reading_words):
            readings.append(([reading_words[k] for k in kept], [reading_positions[k] for k in kept]))
    return readings


def vanish_kept(words: list[str]) -> list[int]:
    """The indexes of git's words with those that may expand to nothing dropped where the
    subcommand would stand (`git $X push`): an option's value (`-C $(...)`) and the words after
    the subcommand stay, since dropping them reads a different command, not the one bash runs."""
    kept = [0]
    index = 1
    while index < len(words):
        word = words[index]
        if word in GIT_GLOBAL_VALUE:
            kept += [index, index + 1][: len(words) - index]
            index += 2
        elif word.startswith("-"):
            kept.append(index)
            index += 1
        elif shell_tokens.may_vanish(word):
            index += 1
        else:
            kept += list(range(index, len(words)))
            break
    return kept


SAME = object()  # `shell_workdir`: the shell is where this token list starts


def new_action(
    workdir: str | None, aliases: dict, env: dict, untrusted: bool = False, shell_dir: str | None = None
) -> dict:
    action = {
        "untrusted": untrusted,
        "shell_dir": shell_dir,  # where the shell expands `$(...)` words, whatever `-C` says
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


def set_git_path(action: dict, key: str, value: str) -> None:
    """Record a `--git-dir`/`--work-tree` value; one the shell expands makes the directory unknown."""
    if shell_tokens.UNKNOWN_CD_TARGET.search(value) or value.startswith("~") or action["workdir"] is None:
        action[key] = None
        action["workdir"] = None
    else:
        action[key] = resolve_path(action["workdir"], value)


def parse_git_actions(
    tokens: list[str],
    base_workdir: str | None,
    depth: int = 0,
    inherited_env: dict | None = None,
    inherited_vars: dict | None = None,
    inherited_functions: dict | None = None,
    inherited_aliases: dict | None = None,
    parens_untrusted: bool = False,
    shell_workdir: object = SAME,
    _pieces: bool = False,
    _aliases_open: tuple[str, ...] = (),
    inherited_values: dict | None = None,
    _braced: bool = False,
) -> list[dict]:
    """Every git invocation in `tokens`, in order, with its effective context.

    The directory of each command is `shell_tokens.DirectoryModel`'s; None is unknown. With a
    quoted operator about, each piece the shell really separates is also read with the
    separators the lexer made of quoted words kept as words (`git commit -m ';' --no-verify`).
    Past the nesting limit, git in the text is one unreadable action, which blocks.
    """
    actions: list[dict] = []
    if depth > 8:
        if shell_tokens.WORD_GIT.search(" ".join(tokens)):
            return [{**new_action(None, {}, {}, True), "subcommand": "push", "unreadable": True}]
        return actions
    tokens = shell_tokens.join_toplevel(tokens)  # `cd $(git rev-parse --show-toplevel)` is one word
    # what the variables this text assigns may hold, an enclosing text's included (`shell_values`)
    values = shell_values.assigned_values(tokens, getattr(tokens, "cleaned", "") or " ".join(tokens), inherited_values)
    model = shell_tokens.DirectoryModel(tokens, base_workdir, parens_untrusted)
    parens_untrusted = model.untrusted
    current_workdir = base_workdir
    exported_env = dict(inherited_env or {})
    env_assignments = dict(exported_env)
    shell_vars = dict(inherited_vars or {})
    shell_functions = dict(inherited_functions or {})
    inherited_alias_map = dict(inherited_aliases or {})
    command_start = True
    wrapped = False  # the command word was reached through a wrapper (`exec`, `sudo`, `nohup`, ...)
    stdin_words = [False]  # `xargs git add`: xargs ends git's words with its stdin's (`with_stdin`)
    stdin_replace: list[str | None] = [None]  # `xargs -I %`: xargs puts them where `%` stands
    stdin_append = [True]  # and appends them too (`xargs_replace`)
    stdin_whole = [False]  # and replaces only a word that is the string (`-J`)
    count = len(tokens)
    i = 0
    # the end of the segment each token is in, found once (the readings below ask for it often)
    ends = [count] * (count + 1)
    for back in range(count - 1, -1, -1):
        ends[back] = back if tokens[back] in SEPARATORS else ends[back + 1]
    flagged = [False]  # a segment's later `-c` strings were read (once per segment)

    def seg_end(start: int) -> int:
        return ends[start] if start < count else count

    def exported(name: str) -> bool:
        """Whether a plain assignment of `name` reaches the commands after it: a name the session
        exports (`EXPORTED_NAMES`), one this command exported, or any under `set -a`."""
        return name in EXPORTED_NAMES or name in exported_env or EXPORT_MARK + name in exported_env or ALLEXPORT in exported_env

    def shell_dir() -> str | None:
        return current_workdir if shell_workdir is SAME else shell_workdir  # type: ignore[return-value]

    def recurse(
        sub_tokens: list[str], workdir: str | None, env: dict, shell: object = SAME, positional_unknown: bool = False
    ) -> list[dict]:
        """`sub_tokens` walked as a command of this one; with `positional_unknown`, its positional
        parameters hold what the guard cannot read (`shift` in a body: `POSITIONAL_DOUBT`)."""
        unknown_positional = {shell_values.POSITIONAL: shell_values.Value(frozenset(), True)}
        return parse_git_actions(
            sub_tokens,
            workdir,
            depth + 1,
            env,
            dict(shell_vars),
            dict(shell_functions),
            dict(inherited_alias_map),
            parens_untrusted,
            shell_workdir if shell is SAME else shell,
            inherited_values={**values, **unknown_positional} if positional_unknown else values,
        )

    def later_git(start: int) -> list[dict]:
        """The git actions of every later word of the command at token `start` that may start
        what it runs (`may_run_git`), each read as the command from there to the end of the
        command. Past `LATER_GIT_LIMIT` of them, the command is one unreadable action, which
        blocks."""
        end = command_end_index(tokens, start + 1)
        aliases = configured_aliases(new_action(current_workdir, inherited_alias_map, env_assignments, parens_untrusted, shell_dir()))
        git_names = frozenset(
            name for name, value in values.items()
            if value.candidates and not value.unknown and all(map(is_git_executable, value.candidates))
        )
        starts = [j for j in range(start + 1, end) if may_run_git(tokens, j, end, aliases, git_names)]
        if len(starts) > LATER_GIT_LIMIT:
            return [unreadable_action(LATER_GIT_UNREADABLE)]
        found: list[dict] = []
        placing = shell_tokens.head_name(tokens[start]) in PLACING_RUNNERS
        for j in starts:
            for action in recurse(tokens[j:end], current_workdir, dict(env_assignments)):
                if placing and action.get("subcommand") and not action.get("unreadable"):
                    action = {**action, "args": list(action.get("args", [])) + [STDIN_WORD]}
                found.append(action)
        return found

    maybe_starts = [0]

    def with_stdin(args: list[str]) -> list[str]:
        """git's words behind `xargs`, with the words it reads from stdin, which the guard cannot see,
        as a placeholder (`{}`, as `find -exec` has): where its replace string stands (`-I %`), or
        else after git's own."""
        if not stdin_words[0]:
            return args
        if stdin_replace[0]:
            string = stdin_replace[0]
            if stdin_whole[0]:
                replaced = [STDIN_WORD if word == string else word for word in args]  # `-J`: a whole word
                holds = string in args
            else:
                replaced = [word.replace(string, STDIN_WORD) for word in args]
                holds = any(string in word for word in args)
            # (no word holds it: `xargs -J % git push origin main` appends, as BSD's does)
            if stdin_append[0] or not holds:
                replaced.append(STDIN_WORD)
            return replaced
        return args + [STDIN_WORD]

    def maybe_git(start: int) -> list[dict]:
        """The command at token `start`, whose command word is an expansion the guard cannot
        resolve (`$GIT`, a variable set to what it cannot read), read as git (`maybe_git_words`)."""
        if maybe_starts[0] >= MAYBE_GIT_LIMIT:
            return maybe_git_words([], tokens[start])  # past the cap: counted, nothing read
        # git's words as a literal git's are read: each `$(...)` one word (`$GIT commit -m $(cat m) -n`)
        return maybe_git_words(with_stdin(git_words(tokens, start, parens_untrusted)[0][1:]), tokens[start])

    def substitution_head(start: int) -> list[dict]:
        """`$(which git) push ...`: the lexer splits a `$(...)` in command position into its own
        tokens, so the words after its `)` are read as git's (`maybe_git_words`)."""
        depth_count, close = 0, None
        for index in range(start + 1, count):
            if tokens[index] == "(":
                depth_count += 1
            elif tokens[index] == ")":
                depth_count -= 1
                if depth_count == 0:
                    close = index
                    break
        if close is None or close + 1 >= count or tokens[close + 1] in SEPARATORS:
            return []
        words = shell_tokens.command_words(tokens, close + 1, merge=not parens_untrusted)[0]
        return maybe_git_words(words, "$(" + " ".join(tokens[start + 2 : close]) + ")")

    def maybe_git_words(words: list[str], head: str) -> list[dict]:
        """`words`, the words after a command word the guard cannot resolve (`head`), read as
        git's: its actions are git's own, in command order and with this command's environment, so
        they block only what a literal `git` would. A reading whose subcommand is no git command,
        that runs in a known directory outside any repository (git fails there), or whose
        subcommand it cannot read is dropped. Past `MAYBE_GIT_LIMIT` of them, one unreadable action."""
        maybe_starts[0] += 1
        if maybe_starts[0] > MAYBE_GIT_LIMIT:
            return [unreadable_action(GIT_UNREADABLE_MAYBE)] if maybe_starts[0] == MAYBE_GIT_LIMIT + 1 else []
        words = shell_lex.drop_redirections(words)  # `$GIT 2>/dev/null commit -n`: git reads none of them
        if not words:
            return []
        found = parse_git_actions(
            ["git"] + words, current_workdir, depth + 1, dict(env_assignments), dict(shell_vars),
            dict(shell_functions), dict(inherited_alias_map), parens_untrusted, shell_dir(), inherited_values=values,
        )
        names = git_command_names()
        kept = []
        for action in found:
            if action.get("unreadable") or (names is not None and action.get("subcommand") not in names):
                continue
            workdir = action.get("workdir")
            located = action.get("git_dir") or "GIT_DIR" in action.get("env", {})
            # (`git init -q && $GIT commit ...`: an earlier `git init` or `clone` may make one)
            created = any(earlier.get("subcommand") in {"init", "clone"} for earlier in actions)
            if workdir is not None and not located and not created and shell_dirs.git_toplevel(workdir) is None:
                continue
            kept.append({**action, "maybe_git": action.get("maybe_git") or head})
        return kept

    def braced_segment(start: int) -> list[dict]:
        """The git actions of the segment at token `start` with its brace words expanded in bash's
        order (`git {push,origin} --force main`, `{git,push} --force origin main`), read as a
        command of its own as well; past the expansion limit, one unreadable action when git is
        in it."""
        if not getattr(tokens, "braces", True):
            return []  # every brace is quoted (`-f query='{ a, b }'`): bash expands none
        end = segment_end_index(tokens, start)
        segment = tokens[start:end]
        if not any(shell_lex.has_brace(word) for word in segment):
            return []
        expanded = shell_lex.expand_words(segment)
        if expanded is None:
            if shell_tokens.WORD_GIT.search(" ".join(segment)):
                return [unreadable_action(BRACES_UNREADABLE)]
            return []
        if expanded == segment:
            return []
        return parse_git_actions(
            expanded, current_workdir, depth + 1, dict(env_assignments), dict(shell_vars), dict(shell_functions),
            dict(inherited_alias_map), parens_untrusted, shell_dir(), inherited_values=values, _braced=True,
        )

    def unreadable_action(why: str) -> dict:
        return {**new_action(None, {}, {}, True), "subcommand": "push", "unreadable": True, "unreadable_why": why}

    def subcommand_value_readings(word: str, rest_words: list[str], action: dict) -> list[dict]:
        """The subcommands a word holding an expansion may be, by what the command assigns
        (`shell_values`): a variable the command never touches is the environment's and keeps the
        readings of `subcommand_readings`; one with literal values is each value, as one word and
        split (`P="push --force origin main"; git $P`); anything else may be a push or a commit
        with any flags, which the guard cannot read: an unreadable action, which blocks."""
        if "$" not in word and "`" not in word:
            return []
        if shell_values.is_positional_word(word):
            # empty at the top level unless a `set` gave them values (in a body they are expanded)
            return [unreadable_action(SUBCOMMAND_UNREADABLE.format(word=word))] if shell_values.POSITIONAL in values else []
        name = shell_values.plain_variable(word)
        if name is not None and name not in values:
            return []
        value = values.get(name or "")
        if value is None or value.unknown or not value.candidates or len(value.candidates) > VALUE_READING_LIMIT:
            return [unreadable_action(SUBCOMMAND_UNREADABLE.format(word=word))]
        found = []
        for candidate in sorted(value.candidates):
            for split in shell_values.split_readings(candidate):
                found.append({**action, "subcommand": split[0], "args": split[1:] + rest_words})
        return found

    def flag_payloads(start: int) -> list[dict]:
        """The git actions of the strings a later `-c` cluster or `--command` word hands to a shell,
        in the command at token `start` (`shell_payloads.flag_payloads`)."""
        if flagged[0]:
            return []  # this segment's strings were read from its first word
        flagged[0] = True
        texts = shell_payloads.flag_payloads(shell_tokens.drop_redirections(tokens[start + 1 : seg_end(start + 1)]))
        if texts is None:  # past the cap, with git or gh in the rest: one unreadable action, which blocks
            return [{**new_action(None, {}, {}, True), "subcommand": "push", "unreadable": True}]
        found: list[dict] = []
        for text in texts:
            found.extend(recurse(shell_tokens_or_empty(text), current_workdir, dict(env_assignments), None))
        return found

    def span_tail(start: int) -> list[dict]:
        """The git actions of the words after the backtick span that opens at token `start`."""
        closing = next((j for j in range(start + 1, count) if tokens[j].count("`") % 2), None)
        if closing is None or not tokens[closing].endswith("`") or closing + 1 >= count:
            return []
        tail_end = segment_end_index(tokens, closing + 1)
        if tail_end <= closing + 1:
            return []
        tail = list(tokens[closing + 1 : tail_end])
        found = recurse(tail, current_workdir, dict(env_assignments))
        if tokens[start].startswith("`"):
            # `` `which git` push ...``: the span stands where the command word does, so it may be git
            words = shell_tokens.command_words(tokens, closing + 1, merge=not parens_untrusted)[0]
            found += maybe_git_words(words, " ".join(tokens[start : closing + 1]))
        return found

    while i < count:
        token = tokens[i]
        current_workdir = model.at(i)
        if not _braced and token not in SEPARATORS and (i == 0 or tokens[i - 1] in SEPARATORS):
            actions.extend(braced_segment(i))
        if token in SEPARATORS:
            command_start = True
            wrapped = False
            stdin_words[0] = False
            stdin_replace[0], stdin_whole[0] = None, False
            flagged[0] = False
            env_assignments = dict(exported_env)
            i += 1
            continue
        if command_start and ASSIGNMENT.match(token):
            key, value = token.split("=", 1)
            shell_vars[key] = value
            env_assignments[key] = value
            after = i + 1
            while after < count and tokens[after] not in SEPARATORS and ASSIGNMENT.match(tokens[after]):
                after += 1
            statement = after >= count or tokens[after] in SEPARATORS
            if exported(key):
                statement = assignment_is_statement(tokens, i, after, key, value)
            if statement and exported(key):
                exported_env[key] = value  # a statement, not a prefix: it lasts (`HOME=/x; git commit`)
            if value.count("`") % 2:
                # `` a=`b c` git push``: the value's backtick span runs on past this word; the
                # words after it are the command, read as one of their own as well
                actions.extend(span_tail(i))
            i += 1
            continue
        if command_start and token in shell_tokens.REDIRECTIONS:
            # `>/dev/null git push ...`: a redirection ahead of the command is not the command
            # (when a quoted operator may be this word, keep a git head that follows)
            keep = parens_untrusted and i + 1 < count and is_git_executable(tokens[i + 1])
            i += 1 if keep else 2
            continue
        if (
            command_start
            and i + 1 < count
            and tokens[i + 1] in shell_tokens.REDIRECTIONS
            and shell_tokens.REDIRECTION_FD.fullmatch(token)
        ):
            i += 1  # `2>&1 git push`: the fd; the operator follows
            continue
        if command_start and token == "unset":
            # `unset HOME; git commit`: git then reads no HOME config (`unread_config_source`)
            segment_end = segment_end_index(tokens, i + 1)
            for name in tokens[i + 1 : segment_end]:
                if not name.startswith("-"):
                    exported_env[UNSET + name] = "1"
            env_assignments = dict(exported_env)
            command_start = False
            i = segment_end
            continue
        if command_start and token == "set":
            # `set -a`, `set -euao pipefail`, `set -o allexport`: later plain assignments are exported
            words = tokens[i + 1 : seg_end(i + 1)]
            for index, word in enumerate(words):
                letters = word[1:] if len(word) > 1 and word[0] in "-+" and not word.startswith("--") else ""
                if "a" in letters or (letters == "o" and words[index + 1 : index + 2] == ["allexport"]):
                    for env in (exported_env, env_assignments):
                        if word[0] == "-":
                            env[ALLEXPORT] = "1"
                        else:
                            env.pop(ALLEXPORT, None)
        if command_start and token in DECLARING:
            # `declare -x HOME=/x`, `typeset -gx`: an export; any other `declare NAME=value` is an
            # assignment, which exports what `exported` says
            segment_end = segment_end_index(tokens, i + 1)
            words = tokens[i + 1 : segment_end]
            exporting = any(len(word) > 1 and word[0] == "-" and "x" in word[1:] for word in words)
            for word in words:
                if ASSIGNMENT.match(word):
                    key, value = word.split("=", 1)
                    shell_vars[key] = value
                    if exporting or exported(key):
                        exported_env[key] = value
                elif exporting and word in shell_vars:
                    exported_env[word] = shell_vars[word]
                elif exporting and shell_values.NAME_WORD.fullmatch(word):
                    exported_env[EXPORT_MARK + word] = "1"  # `declare -x HUSKY; HUSKY=0`
            env_assignments = dict(exported_env)
            command_start = False
            i = segment_end
            continue
        if command_start and token == "export":
            segment_end = segment_end_index(tokens, i + 1)
            unexport = "-n" in tokens[i + 1 : segment_end]
            for export_token in tokens[i + 1 : segment_end]:
                if unexport and not export_token.startswith("-"):
                    exported_env[UNSET + export_token.split("=", 1)[0]] = "1"
                if ASSIGNMENT.match(export_token):
                    key, value = export_token.split("=", 1)
                    shell_vars[key] = value
                    exported_env[key] = value
                elif export_token in shell_vars:
                    exported_env[export_token] = shell_vars[export_token]
                elif not unexport and shell_values.NAME_WORD.fullmatch(export_token):
                    exported_env[EXPORT_MARK + export_token] = "1"  # `export HUSKY; HUSKY=0`
            env_assignments = dict(exported_env)
            command_start = False
            i = segment_end
            continue
        if command_start and token in SHELL_KEYWORDS:
            i += 1
            continue
        if command_start and token in {"time", "noglob"}:
            i += 1
            wrapped = True
            continue
        if command_start and os.path.basename(token) in RUNNING_WRAPPERS:
            wrapped = True
            # `timeout 60 git ...`, `nohup git ...`, `xargs git ...`, `nice -n 5 git ...`:
            # skip the wrapper and its own options; the rest is the command.
            segment_end = segment_end_index(tokens, i + 1)
            rest = shell_tokens.skip_options(
                os.path.basename(token), tokens[i + 1 : segment_end], shell_tokens.Effects()
            )
            if os.path.basename(token) == "xargs":
                # the words read from stdin go where the replace string stands (`-I %`, `-IX`,
                # `--replace=R`), or else last: either way words the guard cannot read
                stdin_replace[0], stdin_append[0], stdin_whole[0] = xargs_replace(tokens[i + 1 : segment_end - len(rest)])
                stdin_words[0] = True
            i = segment_end - len(rest)
            continue
        if command_start and token in {"cd", "pushd", "popd"}:  # the directory model follows it
            segment_end = segment_end_index(tokens, i + 1)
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
        if command_start and (
            shell_tokens.head_name(token) in shell_tokens.SHELLS
            or shell_tokens.SHELL_NAME.fullmatch(shell_tokens.head_name(token))
            or shell_tokens.head_name(token) in shell_payloads.PWSH
        ):  # `bash`, `/bin/sh`, `dash`, `fish`, `pwsh` (not `ssh`: its words are a remote command, read as words)
            segment_end = segment_end_index(tokens, i + 1)
            picked = None  # the payload this loop reads; the helper's reading is added when it differs
            shell_start = len(actions)
            shell_env = dict(env_assignments)
            for k in range(i + 1, segment_end):  # `bash -a -c`, `sh -ac`, `bash -o allexport -c`: exported
                flag = tokens[k]
                if not flag.startswith("-") or flag.startswith("--") or flag == "-":
                    break
                if "a" in flag[1:] or (flag == "-o" and tokens[k + 1 : k + 2] == ["allexport"]):
                    shell_env[ALLEXPORT] = "1"
                if "c" in flag[1:]:
                    break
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
                        picked = tokens[command_index]
                        positional = tokens[command_index + 1 : segment_end]
                        split = positional_split(shell_tokens_or_empty(picked), positional[1:])
                        if split is not None:
                            actions.extend(recurse(split, current_workdir, dict(shell_env), None))
                        for reading in shell_payload_readings(tokens[command_index], positional):
                            # (`None`: the outer shell may have expanded a `$(...)` in the payload)
                            actions.extend(recurse(reading, current_workdir, dict(shell_env), None))
                        if POSITIONAL_DOUBT.search(picked) or hidden_positional_move(shell_tokens_or_empty(picked), {}):
                            # `sh -c 'shift; git push $1 origin main' _ x --force`, `s=shift; $s`
                            actions.extend(
                                recurse(shell_tokens_or_empty(picked), current_workdir, dict(shell_env), None, positional_unknown=True)
                            )
                    break
                j += 1
            script = shell_payloads.shell_script(shell_tokens.drop_redirections(tokens[i:segment_end]))
            if script is not None and script[0] != picked:
                # bash's own reading of its options (`bash -c -x 'cmd'`), and fish's and pwsh's text
                for reading in shell_payload_readings(script[0], script[1]):
                    actions.extend(recurse(reading, current_workdir, dict(shell_env), None))
                split = positional_split(shell_tokens_or_empty(script[0]), script[1][1:])
                if split is not None:
                    actions.extend(recurse(split, current_workdir, dict(shell_env), None))
            shell_name = shell_tokens.head_name(token)
            foreign = script[0] if script is not None and (shell_name == "fish" or shell_name in shell_payloads.PWSH) else ""
            # (a single-quoted string is literal in both: `git commit -m 'fix (scope): x'`)
            # (only where no double quote or escape may hold an apostrophe: `"it's"`, `don\\'t`)
            plain = '"' not in foreign and "\\" not in foreign and "`" not in foreign
            unquoted = (single_quotes_left_out(foreign) if plain else None) or foreign
            fish_export = shell_name == "fish" and FISH_EXPORT.search(unquoted)  # `set -x HUSKY 0`: exported
            if ("(" in unquoted or "$" in unquoted or fish_export) and (
                shell_tokens.words_in_order(foreign, shell_tokens.WORD_GIT, FOREIGN_GIT_VERB)
                or shell_tokens.words_in_order(foreign, shell_tokens.WORD_GH, shell_tokens.WORD_PR, FOREIGN_GH_VERB)
            ):
                # `fish -c 'git push --force origin (echo main)'`, `pwsh -c "... ('ma'+'in')"`
                actions.append(unreadable_action(FOREIGN_TEXT_UNREADABLE.format(shell=shell_name)))
            if stdin_words[0]:
                # behind xargs, its replace string may stand in the text too (`xargs -I % sh -c 'git add %'`)
                actions[shell_start:] = [
                    {**action, "args": with_stdin(list(action.get("args", [])))}
                    if action.get("subcommand") and not action.get("unreadable") else action
                    for action in actions[shell_start:]
                ]
            command_start = False
            i = segment_end
            continue
        if command_start and token == "eval":
            segment_end = segment_end_index(tokens, i + 1)
            eval_parts = tokens[i + 1 : segment_end]
            payload = eval_parts[0] if len(eval_parts) == 1 else " ".join(shlex.quote(part) for part in eval_parts)
            actions.extend(recurse(shell_tokens_or_empty(payload), current_workdir, dict(env_assignments), None))
            command_start = False
            i = segment_end
            continue
        if command_start and shell_tokens.head_name(token) in {"sudo", "doas"}:
            wrapped = True
            i += 1
            while i < count and tokens[i] not in SEPARATORS:
                wrapper_token = tokens[i]
                if wrapper_token in {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T", "--prompt", "--user", "--group", "--host", "--chdir", "--role", "--type", "--other-user", "--close-from", "--command-timeout"}:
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
            wrapped = True
            i += 1
            while i < count and tokens[i].startswith("-") and tokens[i] not in SEPARATORS:
                i += 1
            continue
        if command_start and shell_tokens.head_name(token) == "env":
            segment_end = command_end_index(tokens, i + 1)  # (`env X=1 $(which git) commit`: one command)
            env_start = len(actions)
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
                read = shell_payloads.env_word(tokens[j:segment_end], 0)  # `-iS 'cmd'`, `-uHOME`, `--un=HOME`
                if read is None:
                    break
                options, used = read
                split = None
                for letter, value in options:
                    if letter == "i":
                        child_env = {ENV_CLEARED: "1"}  # git then reads no HOME config
                    elif letter == "u":
                        child_env.pop(value, None)
                        child_env[UNSET + value] = "1"
                    elif letter == "C":
                        env_workdir = shell_tokens.hop_dir(env_workdir, value, model.variables_at(i))
                    elif letter == "S":
                        split = value
                        break
                if split is not None:
                    # `env -S 'git push --force origin main'`: the string is split into env's words
                    # (more options, assignments, then the command)
                    words = [shlex.quote(word) for word in tokens[j + used : segment_end]]
                    text = " ".join(["env", split.replace("\\_", " ")] + words)
                    actions.extend(recurse(shell_tokens_or_empty(text), env_workdir, child_env, shell_dir()))
                    j = segment_end
                    break
                j += used
            if j < segment_end:
                actions.extend(recurse(tokens[j:segment_end], env_workdir, child_env, shell_dir()))
            if stdin_words[0]:
                # behind xargs, its stdin's words are git's too (`xargs -I X env git push X origin main`)
                actions[env_start:] = [
                    {**action, "args": with_stdin(list(action.get("args", [])))}
                    if action.get("subcommand") and not action.get("unreadable") else action
                    for action in actions[env_start:]
                ]
            command_start = False
            i = segment_end
            continue
        head_value = values.get(shell_values.plain_variable(token) or "") if command_start else None
        if head_value is not None:
            # `CMD="git push --force origin main"; $CMD`, `G=git-push; $G`, `F=f; $F`: each value the
            # command gives the word, split, with the words after it, is read as the command too
            if len(head_value.candidates) > VALUE_READING_LIMIT:
                actions.append(unreadable_action(VALUES_UNREADABLE))
            else:
                held = shell_vars.get(shell_values.plain_variable(token) or "")
                # one word, the one `shell_vars` holds, is read by the readings below
                read = [
                    value for value in sorted(head_value.candidates)
                    # (a command that runs text or words is read as one too: `X=eval; $X '...'`)
                    if value != held or WHITESPACE.search(value) or shell_tokens.head_name(value) in REREAD_HEADS
                ]
                if read:
                    rest = [shlex.quote(word) for word in tokens[i + 1 : seg_end(i + 1)]]
                for candidate in read:
                    actions.extend(recurse(shell_tokens_or_empty(" ".join([candidate] + rest)), current_workdir, dict(env_assignments)))
            if head_value.unknown:
                # set to a value the guard cannot read (`read -r C`, `C=$(...)`): it may be git
                for subcommand in ("push", "commit"):
                    action = new_action(current_workdir, inherited_alias_map, env_assignments, parens_untrusted, shell_dir())
                    action.update(subcommand=subcommand, index=i, speculative=token, args=git_words(tokens, i, parens_untrusted)[0][1:])
                    actions.append(action)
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
            action = new_action(current_workdir, inherited_alias_map, env_assignments, parens_untrusted, shell_dir())
            action["values"] = values
            action["subcommand"] = dashed[1]
            action["index"] = i
            action["args"] = with_stdin(git_words(tokens, i, parens_untrusted)[0][1:])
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
            args = git_words(tokens, i, parens_untrusted)[0][1:]
            if subcommand is None and args:
                subcommand = args[0]
                args = args[1:]
            action = new_action(current_workdir, inherited_alias_map, env_assignments, parens_untrusted, shell_dir())
            action["values"] = values
            action["subcommand"] = subcommand
            action["index"] = i
            action["args"] = with_stdin(args)
            actions.append(action)
            command_start = False
            i += 1
            continue

        var_name = shell_var_name(token) if command_start else None
        variable_git = var_name and is_git_executable(shell_vars.get(var_name, ""))
        # `${X}git push`, `${GIT:-git} push`: a word that may come out as git is read as git
        variable_git = variable_git or (command_start and "git" in shell_tokens.may_be(token, {"git"}))

        if command_start and var_name and shell_vars.get(var_name) in shell_functions:
            token = shell_vars[var_name]  # `F=f; $F`: the variable names a function
        if command_start and token == "trap" and i + 1 < count and tokens[i + 1] not in SEPARATORS:
            # `trap f EXIT`, `trap 'git push --force' EXIT`: the first word is a command run later
            actions.extend(recurse(shell_tokens_or_empty(tokens[i + 1]), current_workdir, dict(exported_env)))
            trapped = shell_payloads.trap_action(tokens[i : segment_end_index(tokens, i + 1)])
            if trapped is not None and trapped != tokens[i + 1]:
                actions.extend(recurse(shell_tokens_or_empty(trapped), current_workdir, dict(exported_env)))  # `trap -- 'cmd'`
        if "`" in token and not command_start:
            # `: `f``: a backtick span among the words runs its body, functions included
            for body in shell_tokens.BACKTICK.findall(token):
                actions.extend(recurse(shell_tokens_or_empty(body), current_workdir, dict(exported_env)))
        if command_start and token in shell_functions:
            segment_end = segment_end_index(tokens, i + 1)
            # the call's words, each substitution one word (`f $(echo --force)` gives `$1` one)
            positional = git_words(tokens, i, parens_untrusted)[0][1:]
            body = shell_functions[token]
            if POSITIONAL_DOUBT.search(" ".join(body)) or hidden_positional_move(body, shell_vars):
                # `f() { shift; git push $1 origin main; }`, `s=shift; $s`: the guard cannot say which word `$1` is
                actions.extend(recurse(body, current_workdir, dict(env_assignments), positional_unknown=True))
            # (a word with no space is the call's word where it stands, unless `set --` or `shift`
            # moves it: `f() { git add "$1"; git commit -m x; }; f README.md`)
            function_tokens = expand_positional_tokens(body, positional, plain=not moves_positional(body, shell_vars))
            # (a prefix assignment is in the function's environment: `HUSKY=0 f`)
            actions.extend(recurse(function_tokens, current_workdir, dict(env_assignments)))
            given = expand_positional_tokens(shell_functions[token], positional, every=True)
            if given != function_tokens:
                # `f() { git push $1 origin main; }; f --force`: each `$N` the call gives, where it stands
                actions.extend(recurse(given, current_workdir, dict(env_assignments)))
            split = expand_positional_tokens(shell_functions[token], positional, every=True, split_star=True, split_values=True)
            if split != given:
                # `f() { git push $*; }; f --force origin main`: `$*` split, for a push only (a quoted
                # `"$*"` is a commit message: `git commit -m "$*"`)
                actions.extend(
                    found for found in recurse(split, current_workdir, dict(env_assignments))
                    if found.get("subcommand") in PUSHES or found.get("unreadable")
                )
            split = positional_split(shell_functions[token], positional)
            if split is not None:
                actions.extend(recurse(split, current_workdir, dict(env_assignments)))
            command_start = False
            i = segment_end
            continue

        if not (command_start and (is_git_executable(token) or variable_git)):
            if command_start and token == "$" and i + 1 < count and tokens[i + 1] == "(":
                actions.extend(substitution_head(i))  # `$(which git) send-pack ...`: it may be git
            elif (
                command_start
                and ("$" in token or "`" in token)
                and not (token.startswith("`") and token.count("`") % 2)  # a span `span_tail` reads past
                # (a name set to literal words that may still hold the environment's is read as one)
                and not (head_value is not None and head_value.candidates and not head_value.unknown and not head_value.bare)
            ):
                actions.extend(maybe_git(i))  # `$GIT push`, `"$(command -v git)" push`: it may be git
            if command_start and shell_tokens.may_vanish(token) and i + 1 < count and tokens[i + 1] not in SEPARATORS:
                # `$X git push`, `` `true` git push``: a word that expands to nothing leaves the
                # next one the command. Read so, which only adds: as a command of its own the
                # word runs no git the guard could read (`$SHELL -c '...'` hands it a string)
                actions.extend(flag_payloads(i))
                i += 1
                continue
            if command_start and token.startswith("`") and token.count("`") % 2:
                # `` `echo x` git push``: the span is walked as it was, and the words after it
                # are read as a command of their own as well
                actions.extend(span_tail(i))
            if command_start and (wrapped or shell_tokens.head_name(token) not in shell_tokens.INERT_HEADS):
                # (after a wrapper the word may be an option's value: `exec -a echo git push`)
                # `setsid git push`, `caffeinate git push`, `flock /tmp/x git push`: behind a
                # command the guard does not know, a later `git` word may be the command it runs.
                # Each is read as one too; a printing command (`echo git push`) runs none
                actions.extend(later_git(i))
            if command_start and shell_tokens.head_name(token) not in shell_tokens.NO_RESCAN_HEADS:
                # `flock /tmp/x -c '...'`, `su -c '...'`, `script -c '...'`: a later -c or --command
                # word hands its string to a shell (not behind a printing head, `grep -c`)
                actions.extend(flag_payloads(i))
            command_start = False
            i += 1
            continue

        base_readings = git_readings(tokens, i, parens_untrusted)
        valued = value_word_readings(base_readings, values)
        if valued is None:
            actions.append(unreadable_action(VALUES_UNREADABLE))
            valued = []
        for words, positions, push_only in [(words, positions, False) for words, positions in base_readings] + valued:
            kept_before = len(actions)
            action = new_action(current_workdir, inherited_alias_map, env_assignments, parens_untrusted, shell_dir())
            action["values"] = values  # `check_push` reads a word the command sets by it (`unread_reference`)
            count_words = len(words)
            j = 1
            while j < count_words:
                opt = words[j]
                if opt == "-C":
                    if j + 1 >= count_words:
                        break
                    action["workdir"] = shell_tokens.hop_dir(action["workdir"], words[j + 1], model.variables_at(i))
                    j += 2
                    continue
                if opt == "--git-dir" or opt.startswith("--git-dir="):
                    if opt == "--git-dir" and j + 1 >= count_words:
                        break
                    value = words[j + 1] if opt == "--git-dir" else opt.split("=", 1)[1]
                    set_git_path(action, "git_dir", value)
                    j += 2 if opt == "--git-dir" else 1
                    continue
                if opt == "--work-tree" or opt.startswith("--work-tree="):
                    if opt == "--work-tree" and j + 1 >= count_words:
                        break
                    value = words[j + 1] if opt == "--work-tree" else opt.split("=", 1)[1]
                    set_git_path(action, "work_tree", value)
                    action["workdir"] = action["work_tree"]
                    j += 2 if opt == "--work-tree" else 1
                    continue
                if opt == "-c":
                    if j + 1 >= count_words:
                        break
                    register_config(action, words[j + 1])
                    j += 2
                    continue
                if opt == "--config-env":
                    if j + 1 >= count_words:
                        break
                    key, env_name = config_pair(words[j + 1])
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
                        if not shell_alias and opt in _aliases_open:
                            break  # `alias.x=y`, `alias.y=x`: git reports the loop and runs nothing
                        nested_actions = parse_git_actions(
                            alias_tokens + words[j + 1 :],
                            action["workdir"],
                            depth + 1,
                            dict(exported_env),
                            dict(shell_vars),
                            dict(shell_functions),
                            dict(action.get("aliases", {})),
                            parens_untrusted,
                            action["shell_dir"],
                            # a shell alias starts a new git, which expands afresh
                            _aliases_open=() if shell_alias else _aliases_open + (opt,),
                        )
                        for nested_action in nested_actions:
                            nested_action["configs"] = action["configs"] + nested_action.get("configs", [])
                            nested_action["env"] = dict(action.get("env", {}), **nested_action.get("env", {}))
                        actions.extend(nested_actions)
                    break

                action["index"] = positions[j]
                action["args"] = with_stdin(words[j + 1 :])
                actions.extend(subcommand_value_readings(opt, words[j + 1 :], action))
                held = shell_vars.get(shell_var_name(opt) or "")
                for subcommand in subcommand_readings(opt, shell_vars, values):
                    # (`guessed`: an expansion read as push or commit, so either check runs)
                    guessed = ("$" in opt or "`" in opt) and subcommand != held
                    actions.append({**action, "subcommand": subcommand, "guessed": guessed})
                break
            if push_only:
                # (a split value or an empty expansion is read for a push only: elsewhere it is a
                # message or a path, `git commit -m "$M"`, whose quotes the lexer dropped)
                actions[kept_before:] = [
                    found for found in actions[kept_before:] if found.get("subcommand") in PUSHES or found.get("unreadable")
                ]

        command_start = False
        i += 1

    source = getattr(tokens, "cleaned", "")
    if parens_untrusted and source and not _pieces:
        # a quoted `;`, `|`, `&` or parenthesis came out bare and cut git's words: read each
        # real piece once more with those as words. Its directory is the start's when nothing
        # moves it, else unknown; what the variables hold is the whole command's (`G=gh; $G ...`).
        # A piece with an expansion may run git too (`G=git; $G push $(echo --force) origin main`).
        # A piece is read as well with each `$(...)` that closes as one word, as an unquoted
        # command's are (`git -c x=$(echo y) push --force origin main; echo '|'`)
        workdir = base_workdir if len(set(model.dirs)) == 1 else None
        for piece in quoted_split(source):
            if not shell_tokens.WORD_GIT.search(piece) and "$" not in piece and "`" not in piece:
                continue
            try:
                # (the current branch's and the top level's substitutions read as the command's are)
                piece_tokens = shell_tokens.join_toplevel(shell_tokens.tokenize(piece))
            except ValueError:
                continue
            pieces = [piece_tokens]
            merged = merged_substitutions(piece_tokens)
            if merged is not None:
                pieces.append(merged)
            for words in pieces:
                neutral = [PIECE_WORD if token in SEPARATORS else token for token in words]
                actions.extend(
                    parse_git_actions(
                        neutral, workdir, depth + 1, dict(exported_env), dict(shell_vars), dict(shell_functions),
                        dict(inherited_alias_map), True, shell_workdir, _pieces=True, inherited_values=values,
                    )
                )
    if not _pieces:
        # (at every depth: a shell's or `eval`'s text is read as a command of its own here)
        doubt = env_write_doubt(tokens, values)
        if doubt:
            for action in actions:
                if action.get("subcommand") in DOUBTED_SUBCOMMANDS:
                    action["env_doubt"] = doubt
    return actions


PIECE_WORD = "\ue000"  # a separator the lexer made of a quoted word, read back as a word


def merged_substitutions(tokens: list[str]) -> list[str] | None:
    """`tokens` with each `$(...)`, `<(...)` or `>(...)` that closes as one word
    (`shell_lex.substitution_word`), or None when there is none."""
    out: list[str] = []
    index = 0
    changed = False
    while index < len(tokens):
        if out and shell_lex.opens_substitution(tokens, index):
            depth, end = 1, index + 1
            while end < len(tokens) and depth:
                depth += (tokens[end] == "(") - (tokens[end] == ")")
                end += 1
            if depth == 0:
                out[-1] = shell_lex.substitution_word(out[-1])
                index, changed = end, True
                continue
        out.append(tokens[index])
        index += 1
    return out if changed else None


@functools.lru_cache(maxsize=1)
def git_command_names() -> frozenset[str] | None:
    """The names `git help` knows, read outside any repository (so no alias is in it); None if unreadable."""
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "--list-cmds=builtins,main,others"],
            cwd="/",
            text=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    names = frozenset(result.stdout.split())
    return names if result.returncode == 0 and names else None


def configured_aliases(action: dict) -> frozenset:
    """The alias names the configuration of the action's directory defines (one query, cached), so
    a configured alias behind a command the guard does not know is read as git (`setsid git ci`).
    Unreadable configuration defines none here; the alias itself is then unread, as a literal
    `git ci` would be."""
    listed = git_output(action, ["config", "--name-only", "--list"])
    if not listed:
        return frozenset()
    return frozenset(line[6:] for line in listed.splitlines() if line.lower().startswith("alias."))


def expand_configured_alias(action: dict) -> list[dict]:
    subcommand = action.get("subcommand")
    if not subcommand:
        return []
    alias_value = action.get("aliases", {}).get(subcommand)
    config_source = unread_config_source(action) if alias_value is None else None
    if config_source:
        names = git_command_names()
        if names is None or subcommand not in names:
            raise block(
                f"this command points git at configuration the guard cannot read ({config_source}), "
                f"so it cannot tell whether `git {subcommand}` is an alias for a push or a commit. "
                "Run git without it, or spell out the git command."
            )
        return []
    if alias_value is None and action.get("workdir") is None:
        names = git_command_names()
        if names is None or subcommand not in names:
            raise block(
                f"the guard cannot read the repository this command runs in, so it cannot tell "
                f"whether `git {subcommand}` is an alias for a push or a commit. Run it from "
                "the repository, or spell out the git command."
            )
        return []
    if alias_value is None:
        alias_value = git_output(action, ["config", "--get", f"alias.{subcommand}"])
        if alias_value is not None:
            alias_value = alias_value.strip()
    if not alias_value:
        return []

    alias_tokens = shell_tokens_or_empty(alias_value)
    action["_alias"] = "git"  # (read by `git_guard.check_actions`: the alias's own name has no effects)
    if not alias_tokens:
        return []
    shell_alias = False
    if alias_tokens[0].startswith("!"):
        alias_tokens[0] = alias_tokens[0][1:]
        shell_alias = True
        action["_alias"] = "shell"  # a shell runs it: anything may change
    if alias_tokens and not shell_alias and not is_git_executable(alias_tokens[0]):
        alias_tokens = ["git"] + alias_tokens

    nested = parse_git_actions(
        alias_tokens + action.get("args", []),
        action.get("workdir"),
        1,
        action.get("env", {}),
        inherited_aliases=action.get("aliases", {}),
        parens_untrusted=action.get("untrusted", False),
        shell_workdir=action.get("shell_dir"),
    )
    for nested_action in nested:
        nested_action["configs"] = action.get("configs", []) + nested_action.get("configs", [])
        nested_action["env"] = dict(action.get("env", {}), **nested_action.get("env", {}))
    return nested
