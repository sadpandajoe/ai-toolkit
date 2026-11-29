"""The text a command hands to a shell, read the same way by both walkers (`shell_tokens.commands`
and `git_walk.parse_git_actions`), each in addition to what it reads itself:

- `shell_script`: the script a shell takes from its own words, by bash's option grammar (`bash -c
  -x 'cmd'` runs `cmd`: `-c` makes the first word that is no option the script), fish's getopt
  (`-c 'cmd'`, `-c'cmd'`, `-ic`, `--comm=cmd`, `-C`/`--init-command`) and pwsh's parameters
  (case-insensitive and by prefix: `-Command`, `-Com`, `-c`, every later word joined as the
  command; `-CommandWithArgs`/`-cwa`; `-EncodedCommand`/`-e`/`-ec`, decoded; Windows PowerShell's
  first plain word is a command too);
- `env_word`: the options in one of env's words by its getopt grammar (`-iS 'cmd'`, `-uHOME`,
  `--unset=HOME`, `--sp=cmd`);
- `trap_action`: the command a `trap` runs later (`trap -- 'cmd' EXIT`);
- `flag_payloads`: behind a command the guard does not know, the string after a later `-c`
  cluster or `--command` (`flock /tmp/x -c 'cmd'`, `su -c 'cmd'`, `script -c 'cmd'`), and the text
  a later shell's own words give it (`x pwsh -Command 'cmd'`, `x fish -c'cmd'`).

It imports only `shell_lex`, so `shell_tokens` and `git_walk` can both import it.
"""

from __future__ import annotations

import base64
import binascii

from shell_lex import SHELL_NAME, SHELLS, WORD_GH, WORD_GIT, head_name

SHELL_VALUE_LONG = {"--rcfile", "--init-file"}  # bash's long options that take a value
PWSH = {"pwsh", "powershell", "pwsh.exe", "powershell.exe"}
WINDOWS_POWERSHELL = {"powershell", "powershell.exe"}  # a first plain word is `-Command`'s (pwsh's is a `-File`)
FLAG_PAYLOAD_LIMIT = 8  # later `-c`/`--command` words read per command

# fish 3's getopt: short options that take a value (`c` and `C` a command), and its long options
# (a unique prefix is enough, as getopt_long reads them): "text" names a command, "value" takes one.
FISH_SHORT_VALUE = frozenset("cCpdfDo")
FISH_LONG = {
    "command": "text", "init-command": "text", "debug": "value", "debug-output": "value",
    "debug-stack-frames": "value", "features": "value", "profile": "value", "profile-startup": "value",
    "help": "flag", "interactive": "flag", "login": "flag", "no-config": "flag", "no-execute": "flag",
    "print-rusage-self": "flag", "print-debug-categories": "flag", "private": "flag", "version": "flag",
}
# pwsh's parameters that take a value, as the shortest prefixes it accepts (`-wd`, `-ex`)
PWSH_VALUE = ("configurationfile", "config", "custompipename", "ex", "ep", "in", "if", "o", "of", "settings", "w", "wd", "wo", "encodeda", "ea")

# env's getopt (GNU and BSD): letters that take a value (the rest of the word, else the next word);
# every other letter is a flag (`-0`, `-i`, `-v`). Long options by unique prefix (getopt_long).
ENV_VALUE = frozenset("uCSPa")
ENV_LONG = {
    "ignore-environment": "i", "null": "0", "debug": "v", "unset": "u", "chdir": "C", "split-string": "S",
    "argv0": "a", "block-signal": "", "default-signal": "", "ignore-signal": "", "list-signal-handling": "",
    "help": "", "version": "",
}


def unique_long(name: str, longs) -> str | None:
    """The long option `name` is, exactly or as the one option it is a prefix of (getopt_long)."""
    if name in longs:
        return name
    found = [option for option in longs if option.startswith(name)]
    return found[0] if len(found) == 1 else None


def env_word(words: list[str], index: int) -> tuple[list[tuple[str, str]], int] | None:
    """The options env reads in `words[index]`, as (letter, value) pairs in order, and how many words
    they take; None for a word that is no option. `-iS 'cmd'` is `[("i", ""), ("S", "cmd")]`, 2;
    `-uHOME` is `[("u", "HOME")]`, 1; `-` is `-i`; `--unset=HOME` and `--un HOME` are `-u`. A `--`
    or a long option env does not have takes its word and reads as nothing."""
    word = words[index]
    following = words[index + 1] if index + 1 < len(words) else ""
    if word == "-":
        return [("i", "")], 1
    if word == "--":
        return [], 1
    if word.startswith("--"):
        name, equals, value = word[2:].partition("=")
        option = unique_long(name, ENV_LONG)
        if option is None:
            return [], 1
        letter = ENV_LONG[option]
        if letter in ENV_VALUE and letter and not equals:
            return [(letter, following)], 2
        return ([(letter, value)] if letter else []), 1
    if not word.startswith("-") or len(word) < 2:
        return None
    found: list[tuple[str, str]] = []
    for position, letter in enumerate(word[1:], 1):
        if letter in ENV_VALUE:
            rest = word[position + 1 :]
            return found + [(letter, rest or following)], 1 if rest else 2
        found.append((letter, ""))
    return found, 1


def fish_text(rest: list[str]) -> str | None:
    """The commands fish's own words give it (`-c`, `-C`, each one, in order), or None."""
    texts: list[str] = []
    index = 0
    while index < len(rest):
        word = rest[index]
        index += 1
        if word == "--" or not word.startswith("-") or word == "-":
            break  # a script file and its arguments
        if word.startswith("--"):
            name, equals, value = word[2:].partition("=")
            option = unique_long(name, FISH_LONG)
            kind = FISH_LONG.get(option or "", "flag")
            if kind != "flag" and not equals:
                value = rest[index] if index < len(rest) else ""
                index += 1
            if kind == "text":
                texts.append(value)
            continue
        for position, letter in enumerate(word[1:], 1):
            if letter in FISH_SHORT_VALUE:
                value = word[position + 1 :]
                if not value:
                    value = rest[index] if index < len(rest) else ""
                    index += 1
                if letter in "cC":
                    texts.append(value)
                break
    return "\n".join(texts) if texts else None


def decoded_command(text: str) -> str:
    """pwsh's `-EncodedCommand` text: base64 of UTF-16LE; the text itself when it does not decode."""
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), validate=False).decode("utf-16-le")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return text


def pwsh_text(name: str, rest: list[str]) -> str | None:
    """The command pwsh's own words give it, or None (a `-File` script, or none). Parameters are
    read case-insensitively and by prefix, so anything that may be `-Command` is, wherever it
    stands: no earlier word is taken for a value that would swallow it (`-Interactive -Command`,
    a switch read as `-InputFormat`), which can only read more."""
    for index, word in enumerate(rest):
        parameter = word.lstrip("-").lower() if word.startswith("-") and word != "-" else ""
        if not parameter:
            continue
        if "command".startswith(parameter):
            return " ".join(rest[index + 1 :])  # every later word is the command
        if "commandwithargs".startswith(parameter) or parameter == "cwa":
            return rest[index + 1] if index + 1 < len(rest) else None
        if "encodedcommand".startswith(parameter) or parameter == "ec":
            return decoded_command(rest[index + 1]) if index + 1 < len(rest) else None
    if name not in WINDOWS_POWERSHELL:
        return None  # pwsh: a plain word is a script file, as `-File`'s is
    index = 0
    while index < len(rest):
        word = rest[index]
        index += 1
        if not word.startswith("-") or word == "-":
            return " ".join(rest[index - 1 :])  # Windows PowerShell: the words are `-Command`'s
        parameter = word.lstrip("-").lower()
        if parameter and "file".startswith(parameter):
            return None
        if parameter and any(full.startswith(parameter) or parameter.startswith(full) for full in PWSH_VALUE):
            index += 1
    return None


def is_posix_shell(word: str) -> bool:
    name = head_name(word)
    return name in SHELLS or bool(SHELL_NAME.fullmatch(name))


def shell_script(argv: list[str]) -> tuple[str, list[str]] | None:
    """(the text, the words after it) that the shell `argv[0]` runs from its own words, or None.

    bash, sh, zsh, dash, ksh and their kin: options come first in any order (`-x`, `-euo pipefail`,
    `+o posix`, `--norc`, `--rcfile FILE`); with a `c` among the short ones, the first word that is
    not an option is the script and the words after it are `$0`, `$1`, ... fish and pwsh name their
    text with a flag of their own."""
    if not argv:
        return None
    name = head_name(argv[0])
    rest = argv[1:]
    if name == "fish":
        text = fish_text(rest)
        return (text, []) if text is not None else None
    if name in PWSH:
        text = pwsh_text(name, rest)
        return (text, []) if text is not None else None
    if not is_posix_shell(argv[0]):
        return None
    command_flag = False
    index = 0
    while index < len(rest):
        word = rest[index]
        if word == "--":
            index += 1
            break
        if word in SHELL_VALUE_LONG:
            index += 2
            continue
        if word.startswith("--"):
            index += 1
            continue
        if len(word) > 1 and word[0] in "-+":
            letters = word[1:]
            command_flag = command_flag or (word[0] == "-" and "c" in letters)
            index += 2 if ("o" in letters or "O" in letters) else 1  # `-o pipefail`, `-euo pipefail`
            continue
        break
    if not command_flag or index >= len(rest):
        return None
    return rest[index], rest[index + 1 :]


def trap_action(argv: list[str]) -> str | None:
    """The text `trap` runs later (its first operand past `--`), or None when it only prints
    (`-p`, `-l`), resets (`-`) or has none."""
    if not argv or head_name(argv[0]) != "trap":
        return None
    rest = argv[1:]
    while rest and rest[0].startswith("-") and rest[0] not in {"-", "--"}:
        if any(letter in rest[0][1:] for letter in "lp"):
            return None
        rest = rest[1:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    if not rest or rest[0] in {"-", ""}:
        return None
    return rest[0]


def is_command_flag(word: str) -> bool:
    """A word that hands the next one to a shell: a short cluster with `c` (`-c`, `-lc`) or
    `--command` (also `--command=TEXT`, whose text is in the word)."""
    return (word.startswith("-") and not word.startswith("--") and "c" in word[1:]) or word == "--command"


def flag_payloads(words: list[str]) -> list[str] | None:
    """The strings after each later `-c` cluster or `--command` among `words` (the words after a
    head the guard does not know), and the text a later shell's own words give it (`x pwsh
    -Command 'cmd'`, `x fish -c'cmd'`). Past `FLAG_PAYLOAD_LIMIT` of them, None (the command is
    unreadable) when one of the rest mentions git or gh, else the first ones."""
    found: list[str] = []
    for index, word in enumerate(words):
        if word.startswith("--command="):
            found.append(word[len("--command=") :])
        elif is_command_flag(word):
            following = words[index + 1 :]
            following = following[1:] if following[:1] == ["--"] else following
            if following:
                found.append(following[0])
        if head_name(word) == "fish" or head_name(word) in PWSH:
            script = shell_script(words[index:])
            if script is not None and script[0] not in found:
                found.append(script[0])
    if len(found) > FLAG_PAYLOAD_LIMIT:
        if any(WORD_GIT.search(text) or WORD_GH.search(text) for text in found[FLAG_PAYLOAD_LIMIT:]):
            return None
        return found[:FLAG_PAYLOAD_LIMIT]
    return found
