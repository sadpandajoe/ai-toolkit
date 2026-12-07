"""What the variables a command assigns may hold: `assigned_values`.

A variable the command never touches comes from the session environment, which the user set:
Claude Code's Bash tool (and, as assumed for Codex, its shell) runs each command in a fresh shell,
so nothing an earlier command assigned carries over. Such a name is absent from the table and the
callers keep their readings of it.

A name the command touches gets a `Value`: every literal value assigned to it anywhere in the
command (a union, so last-write order, subshells, conditionals and prefix assignments cannot hide
one: `P=push; P=status true; git $P` may be `push`), and `unknown` when it may also hold something
else: a value that is not literal, an append, an array, a write the table does not read (an
operand of a builtin that assigns, `token_writes`, a variable's value too: `read P`, `printf -v $V`,
`unset P`, `declare -n` (`declare -n R=P[0]` too), `R=read; $R P`;
`${P:=x}`, `${!N:=x}` with `N=P`, arithmetic that assigns, a `{P}` redirection), an assignment inside nested text, a
`source`, `.` or `eval` in command position, or any mention of `IFS`. `for NAME in words` gives the
words. A name that is only a word of another command (`git tag "$tag"`) writes nothing.
A name no top-level statement assigns before its use (`(G=ls); $G`, `G=ls true; $G`) is `bare`:
the environment's value may stand there too, and the command word and git's subcommand are read
as they are for a name the command never touches.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from shell_lex import CURRENT_BRANCH_SUBSTITUTIONS, KEYWORDS, REDIRECTIONS, SEPARATORS, tokenize

NAME = r"[A-Za-z_][A-Za-z0-9_]*"
NAME_WORD = re.compile(NAME)
ASSIGNMENT = re.compile(rf"^({NAME})(\+?)=(.*)$", re.S)
PLAIN_VARIABLE = re.compile(rf"^\$(?:({NAME})|\{{({NAME})\}})$")
POSITIONAL_WORD = re.compile(r"^\$(?:[@*#]|[1-9])$|^\$\{(?:[@*#]|[1-9][0-9]*)\}$")
UNREADABLE_VALUE = re.compile(r"[$`;&|<>()*?\[\\\n'\"]")
VARIABLE_USE = re.compile(rf"\$\{{?({NAME})")
IDENTIFIER = re.compile(rf"(?<![A-Za-z0-9_]){NAME}")
ASSIGNMENT_START = set(" \t\n;&|(`'\"")  # what may stand before `NAME=` that starts a word
CLEARING_HEADS = {"source", ".", "eval"}  # may assign anything
POSITIONAL = "@"  # the table's key for the positional parameters (`set -- ...`)
# `NAME=$(git branch --show-current)` (quoted or not, any spelling `check_push` reads as the branch)
BRANCH_WRITE = re.compile(
    rf"(?<![A-Za-z0-9_])({NAME})=(\"?)(?:{'|'.join(re.escape(form) for form in CURRENT_BRANCH_SUBSTITUTIONS)})\2(?=$|[\s;&|)])"
)
# a parameter expansion: `${!N}`/`${#N}` (1), its name (2), what follows it in the braces (3), or `$N` (4)
REFERENCE = re.compile(rf"\$\{{([!#]?)({NAME})([^}}]*)\}}|\$({NAME})")
POSITIONAL_REFERENCE = re.compile(r"\$(?:[1-9@*#]|\{[!#]?(?:[1-9][0-9]*|[@*#])[^}]*\})")


@dataclass(frozen=True)
class Value:
    candidates: frozenset
    unknown: bool
    branch: bool = False  # unknown only as the current branch: each write is `BRANCH_WRITE`
    bare: bool = False  # may still hold the environment's value where it is used (`certain_names`)


def defined_functions(tokens: list[str]) -> set[str]:
    """The functions the command defines: `f() { ... }`, `function f { ... }`, `function f() ...`."""
    found = {tokens[k] for k in range(len(tokens) - 1) if tokens[k + 1] == "()"}
    found |= {tokens[k + 1] for k in range(len(tokens) - 1) if tokens[k] == "function"}
    return found


DEFAULT_WRITE = re.compile(rf"\$\{{({NAME}):?=")  # `${E:=x}`, `${E=x}`: assigns E when unset


def default_writes(text: str) -> set[str]:
    """The names a default assigns (`DEFAULT_WRITE`)."""
    return set(DEFAULT_WRITE.findall(text))


def plain_variable(word: str) -> str | None:
    """N for a word that is exactly `$N` or `${N}`, else None."""
    match = PLAIN_VARIABLE.match(word)
    return (match.group(1) or match.group(2)) if match else None


def is_positional_word(word: str) -> bool:
    return bool(POSITIONAL_WORD.match(word))


def command_position(tokens: list[str], index: int) -> bool:
    """Whether token `index` starts a command (after a separator, a keyword or assignments)."""
    back = index - 1
    while back >= 0 and ASSIGNMENT.match(tokens[back]) and tokens[back] not in SEPARATORS:
        back -= 1
    return back < 0 or tokens[back] in SEPARATORS or tokens[back] in KEYWORDS or tokens[back] in {"then", "do", "else"}


def sets_positional(tokens: list[str]) -> bool:
    """Whether a `set` in command position has `--` or an operand (`set -- a b`, `set a b`;
    `set -euo pipefail` does not)."""
    for index, token in enumerate(tokens):
        if token != "set" or not command_position(tokens, index):
            continue
        position = index + 1
        while position < len(tokens) and tokens[position] not in SEPARATORS:
            word = tokens[position]
            if word == "--":
                return True
            if word[:1] in "-+" and len(word) > 1:
                position += 2 if word[-1] == "o" else 1  # `-o pipefail`, `-euo pipefail`
                continue
            return True
        continue
    return False


# the builtins that write the variables they name, from bash's manual: `read`, `printf -v`,
# `mapfile`/`readarray`, `getopts`, `declare`/`typeset`/`local` (and `-n`, a name for another), `unset`,
# `let`, `wait -p`, `select` and `coproc`. `export` and `readonly` keep the value; `for` is read above
WRITING_HEADS = {
    "read", "printf", "mapfile", "readarray", "getopts", "declare", "typeset", "local", "unset", "let", "wait",
    "select", "coproc",
}
NAMEREF_HEADS = {"declare", "typeset", "local"}
ARITHMETIC = re.compile(r"\(\((.*?)\)\)", re.S)
ARITHMETIC_WRITE = re.compile(r"(?<![=!<>])=(?!=)|\+\+|--|[-+*/%&|^]=|<<=|>>=")
DECLARING_WRITERS = {"declare", "typeset", "local", "readonly"}  # their `NAME=value` writes NAME
EXPORTING = {"export", "readonly"}  # they keep a value; only an operand that comes out as `NAME=x` writes
WRAPPING_BUILTINS = {"builtin", "command"}
VALUE_WORDS_LIMIT = 32
READ_VALUE_OPTIONS = {"-d", "-p", "-t", "-u", "-n", "-N", "-i"}  # `read`'s options that take a value
FD_NAME = re.compile(rf"^\{{({NAME})\}}")  # `{N}>file`: bash puts the descriptor in N
NESTED_WRITES_DEPTH = 3
SPACE = re.compile(r"\s")


def token_writes(
    tokens: list[str], names: set[str], depth: int = 0, nested: bool = True, held: dict | None = None
) -> set[str]:
    """The names in `names` these words write: an operand of a builtin that assigns, in its segment
    (`read -r N`, `printf -vN`, `unset N`, `getopts f N`, the name of `local N=$1`), any name in a
    nameref declaration (`declare -n N=X`) and the names it refers to, a name in `let`'s arguments,
    and a `{N}` redirection; not a redirection's target, a declaration's value or `getopts`' option
    string. `held` (name: (literal values, unknown)) is what the command's variables may hold: a
    builtin one holds is a writer (`R=read; $R N`, `R="builtin read"`, `R=rea; ${R}d N`); an operand
    one holds in a name's place writes the names it may hold, every name when the guard cannot read
    it (`printf -v $V`, `read "$V"`); a value with more words or an option is read as the builtin's
    own words (`N="F G"; read $N`, `O='-v F'; printf $O`). A word with whitespace is read as text the
    same way (`trap 'read N' DEBUG`); one that does not tokenize writes every name it mentions. A
    name that is only a word of another command (`git tag "$tag"`) writes nothing, nor does a session
    variable as the command word (`$GIT tag "$tag"`)."""
    held = held or {}
    written: set[str] = set()
    writer: str | None = None
    nameref = False
    operands = 0
    raw: dict[str, set[str]] = {}  # each name's values as the command writes them (`W="read $N"`)
    for token in tokens:
        assignment = ASSIGNMENT.match(token)
        if assignment and not assignment.group(2):
            raw.setdefault(assignment.group(1), set()).add(assignment.group(3))

    def raw_values(word: str) -> set[str]:
        """What a plain variable the command sets may hold, as written, when the table cannot
        read it (`O=-v$N`: `-v$N`)."""
        return raw.get(plain_variable(word) or "", set()) if raw else set()

    def program(words: list[str]) -> list[str]:
        """The words past `builtin` and `command` and their options (`command -p read`)."""
        while words and words[0] in WRAPPING_BUILTINS:
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[1:]
        return words

    def resolve(word: str) -> tuple[set[str] | None, bool]:
        """(the literal words `word` may come out as, or None when the guard cannot read it;
        whether a session variable is among its expansions)."""
        if "$" not in word and "`" not in word:
            return {word}, False
        if "`" in word or "$(" in word:
            return None, False
        results, position, session = {""}, 0, False
        for match in REFERENCE.finditer(word):
            if match.group(1) or match.group(3):
                return None, False  # `${!N}`, `${#N}`, an operator form
            name = match.group(2) or match.group(4)
            if name not in held:
                return None, name not in written  # (written earlier in this scan: `read R; $R N`)
            values, unknown = held[name]
            if unknown or not values:
                return None, False
            literal = word[position : match.start()]
            results = {head + literal + value for head in results for value in values}
            if len(results) > VALUE_WORDS_LIMIT or "$" in literal:
                return None, False
            position = match.end()
        if "$" in word[position:]:
            return None, False
        return {head + word[position:] for head in results}, session

    for index, token in enumerate(tokens):
        if token in SEPARATORS:
            writer, nameref, operands = None, False, 0
            continue
        fd = FD_NAME.match(token) if token[:1] == "{" else None
        if fd and fd.group(1) in names and (
            token[fd.end() : fd.end() + 1] in {"<", ">"} or (index + 1 < len(tokens) and tokens[index + 1] in REDIRECTIONS)
        ):
            written.add(fd.group(1))
        if SPACE.search(token):
            if not nested:
                continue  # (the caller reads the texts it knows run here)
            if depth >= NESTED_WRITES_DEPTH:
                written |= {name for name in IDENTIFIER.findall(token) if name in names}
                continue
            try:
                written |= token_writes(tokenize(token), names, depth + 1, held=held)
            except ValueError:
                written |= {name for name in IDENTIFIER.findall(token) if name in names}
            continue
        previous = tokens[index - 1] if index else ""
        if token in REDIRECTIONS or previous in REDIRECTIONS:
            continue  # `read -r v < "$FILE"`: a redirection and its target
        if writer is None:
            if token in WRITING_HEADS or token in EXPORTING:
                writer = token
            elif ("$" in token or "`" in token) and not ASSIGNMENT.match(token):
                values, session = resolve(token)
                if values is None and not session:
                    writer = "?"  # a command word the command sets to what the guard cannot read
                for value in (values if values is not None else raw_values(token)):
                    words = program(value.split())  # `R="builtin read"`, `R="command -p read"`
                    if words and words[0] in WRITING_HEADS:
                        writer = words[0]  # `R=read; $R N`
                        written |= token_writes(words, names, depth + 1, held=held)  # `R="read N"; $R`
            continue
        if writer in NAMEREF_HEADS and token[:1] == "-" and token[1:2] != "-" and "n" in token[1:]:
            nameref = True
        assignment = ASSIGNMENT.match(token)
        if nameref and token[:1] != "-":
            # `declare -n R=F`, `declare -n R; R=F`, `local -n R=$1`: R and what it refers to
            reference = assignment.group(1) if assignment else token
            if assignment:
                targets = resolve(assignment.group(3))[0]
            elif NAME_WORD.fullmatch(token):
                values, unknown = held.get(token, (set(), True))
                targets = None if unknown else set(values)
            else:
                targets = None
            if targets is not None:
                targets = {target.split("[", 1)[0] for target in targets}  # `declare -n R=F[0]`: F's element
            written |= set(names) if targets is None else targets & names
            if reference in names:
                written.add(reference)
            continue
        if nameref:
            continue  # an option of the declaration
        if assignment and writer in DECLARING_WRITERS | EXPORTING:
            continue  # `local msg=$1`, `declare G=git`: the assignment scan reads the value; `$1` is no name
        if writer in DECLARING_WRITERS | EXPORTING and "=" in token and ("$" in token.split("=", 1)[0] or "`" in token.split("=", 1)[0]):
            # `declare $N=--force`: the name an expansion builds
            built = resolve(token.split("=", 1)[0])[0]
            written |= set(names) if built is None else built & names
            continue
        if writer == "let":
            written |= {name for name in IDENTIFIER.findall(token) if name in names}
            continue
        if writer in EXPORTING:
            if ("$" in token or "`" in token) and not token.startswith("-"):
                values = resolve(token)[0] or set()  # `N=F=--force; export $N`
                written |= {value.split("=", 1)[0] for value in values if "=" in value} & names
            continue
        if not token.startswith("-"):
            operands += 1
            if writer == "getopts" and operands != 2:
                continue  # its option string, and the words it parses: only its second word is a name
            if writer == "wait" and previous != "-p":
                continue  # a process id or job; only `wait -p NAME` names a variable
        if "$" in token or "`" in token:
            if writer == "?":
                # the builtin is not known: a name the command's own variables hold (`R=$(echo
                # read); $R $N`), not a session variable or what the guard cannot read (`"$T"`)
                values, _session = resolve(token)
                written |= {value.split("[", 1)[0] for value in values or ()} & names
                continue
            previous_values = resolve(previous)[0] if writer == "printf" and ("$" in previous or "`" in previous) else None
            word, slot = token, (writer != "printf" or previous == "-v" or "-v" in (previous_values or ())) and not (
                writer == "read" and previous in READ_VALUE_OPTIONS
            )
            glued = re.match(r"-([A-Za-z]+)(.*)$", token)
            if glued:
                # `printf -v$N`, `read -a$N`, `wait -p$N`: the value glued to an option
                word = glued.group(2)
                slot = (
                    (writer == "printf" and glued.group(1).endswith("v"))
                    or (writer == "read" and glued.group(1).endswith("a"))
                    or (writer == "wait" and glued.group(1).endswith("p"))
                )
                if not slot:
                    continue
            values, _session = resolve(word)
            if values is None:
                if slot:
                    written |= set(names)
                else:
                    for value in raw_values(word):
                        words = value.split()
                        if len(words) > 1 or words[:1] and words[0].startswith("-"):
                            written |= token_writes([writer] + words, names, depth + 1, held=held)  # `O=-v$N`
                continue
            for value in values:
                words = value.split()
                if len(words) > 1 or words[:1] and words[0].startswith("-"):
                    # `N="F G"; read $N`, `O='-v F'; printf $O`: the builtin's own words
                    if slot or any(part.startswith("-") for part in words):
                        written |= token_writes([writer] + words, names, depth + 1, held=held)
                elif slot:
                    # `declare $N` with `N=F=--force`: the name before its `=`
                    written |= {word.split("=", 1)[0].split("[", 1)[0] for word in words} & names
            continue
        word = token.split("[", 1)[0]  # `unset 'a[0]'`, `read -a N`
        if word in names:
            written.add(word)
        elif word[:1] == "-":
            written |= {word[cut:] for cut in range(2, len(word)) if word[cut:] in names}  # `printf -vN`
    return written


OPENING = {"if", "while", "until", "for", "case", "select", "{"}
CLOSING = {"fi", "done", "esac", "}"}
STATEMENT_AFTER = {";", "&&", "||"}  # what may follow a statement that runs in this shell


def certain_names(tokens: list[str]) -> set[str]:
    """The names a top-level statement assigns before any word uses them (`G=git; $G ...`):
    only there has the value surely replaced the environment's. One assigned as a prefix (`G=git
    true`), in a subshell, group, body or branch, after `&&`, `||`, `|` or `&`, or before a `|`
    or `&`, may still be the environment's where it is used. A `{` or `}` word anywhere in a
    segment opens or closes a block (`f() { G=ls; }`, `function f {`); a `for` at the top level
    gives its name a value."""
    certain: set[str] = set()
    used: set[str] = set()
    blocks = parens = 0
    start, count = 0, len(tokens)
    while start <= count:
        end = start
        while end < count and tokens[end] not in SEPARATORS:
            end += 1
        segment = tokens[start:end]
        before = tokens[start - 1] if start else ";"
        after = tokens[end] if end < count else ";"
        if (
            segment and not blocks and not parens and before == ";" and after in STATEMENT_AFTER
            and all(ASSIGNMENT.match(word) for word in segment)
        ):
            for word in segment:
                used.update(VARIABLE_USE.findall(word))  # `G=$G:x` reads it first
                name = ASSIGNMENT.match(word).group(1)
                if name not in used:
                    certain.add(name)
        else:
            if (
                segment[:1] == ["for"] and len(segment) > 1 and not blocks and not parens and before == ";"
                and NAME_WORD.fullmatch(segment[1]) and segment[1] not in used
            ):
                certain.add(segment[1])  # `for c in status log; do git $c; done`
            for word in segment:
                used.update(VARIABLE_USE.findall(word))
        if segment and segment[0] in OPENING - {"{"}:
            blocks += 1
        elif segment and segment[0] in CLOSING - {"}"}:
            blocks = max(0, blocks - 1)
        blocks += segment.count("{")
        blocks = max(0, blocks - segment.count("}"))
        if end < count and tokens[end] == "(":
            parens += 1
        elif end < count and tokens[end] == ")":
            parens = max(0, parens - 1)
        start = end + 1
    return certain


def top_level_flags(tokens: list[str]) -> list[bool]:
    """For each token, whether it stands outside every subshell, group, body and branch (`(...)`,
    `{ ...; }`, `f() { ...; }`, if/while/until/for/case): the commands the walker reads in order."""
    flags: list[bool] = []
    blocks = parens = 0
    command_word = True
    for token in tokens:
        if token in SEPARATORS:
            flags.append(not blocks and not parens)
            if token == "(":
                parens += 1
            elif token == ")":
                parens = max(0, parens - 1)
            command_word = True
            continue
        if command_word and token in OPENING - {"{"}:
            blocks += 1
        elif command_word and token in CLOSING - {"}"}:
            blocks = max(0, blocks - 1)
        if token == "{":
            blocks += 1
        elif token == "}":
            blocks = max(0, blocks - 1)
        flags.append(not blocks and not parens)
        command_word = False
    return flags


def assigned_values(tokens: list[str], text: str, inherited: dict | None = None) -> dict[str, Value]:
    """Every name the command touches, with what it may hold (see the module docstring).
    `inherited` is an enclosing command's table (a function body, an `eval`), merged in."""
    candidates: dict[str, set] = {}
    unknown: set[str] = set()
    token_assignments: dict[str, int] = {}

    def touch(name: str) -> None:
        candidates.setdefault(name, set())

    for index, token in enumerate(tokens):
        match = ASSIGNMENT.match(token)
        if match:
            name, plus, value = match.groups()
            touch(name)
            token_assignments[name] = token_assignments.get(name, 0) + 1
            array = not value and index + 1 < len(tokens) and tokens[index + 1] == "("  # `F=(--force)`
            if plus or array or value.startswith("(") or UNREADABLE_VALUE.search(value):
                unknown.add(name)
            else:
                candidates[name].add(value)
        if token == "for" and index + 2 < len(tokens) and NAME_WORD.fullmatch(tokens[index + 1]):
            name = tokens[index + 1]
            touch(name)
            if tokens[index + 2] != "in":
                unknown.add(name)  # `for NAME; do`: the positional parameters
                continue
            position = index + 3
            while position < len(tokens) and tokens[position] not in SEPARATORS and tokens[position] != "do":
                word = tokens[position]
                if UNREADABLE_VALUE.search(word):
                    unknown.add(name)
                else:
                    candidates[name].add(word)
                position += 1

    used = set(VARIABLE_USE.findall(text)) | set(candidates)
    text_assignments: dict[str, int] = {}
    written: set[str] = token_writes(tokens, used, held={name: (values, name in unknown) for name, values in candidates.items()})
    for match in ARITHMETIC.finditer(text):
        if ARITHMETIC_WRITE.search(match.group(1)):
            written |= {name for name in IDENTIFIER.findall(match.group(1)) if name in used}  # `((N=1))`
    certain: set[str] | None = None  # (`certain_names`, read once where needed)
    for match in IDENTIFIER.finditer(text):  # one pass over every name in the text
        name = match.group(0)
        start, end = match.span()
        if text[start - 3 : start] == "${!" and (text[end : end + 2] == ":=" or text[end : end + 1] == "="):
            # `${!N:=x}`: the name N holds (N set by `read` too, which no use names); not one a
            # top-level statement sets only to words that are not empty, which `:=` leaves
            # (`B=feature; : ${!N:=x}`; in a branch it may be unset: `if c; then B=feature; fi`)
            targets = candidates[name] & used if name in candidates and name not in unknown else used
            if certain is None:
                certain = certain_names(tokens)
            written |= {
                target for target in targets
                if target not in certain or target in unknown or not all(candidates.get(target, {""}))
            }
            continue
        if name not in used:
            continue
        before = text[start - 1] if start else ""
        if before == "$":
            continue  # `$N`
        if text[start - 2 : start] == "${":
            if text[end : end + 2] == ":=" or text[end : end + 1] == "=":
                written.add(name)  # `${N:=x}`
            continue  # `${N}`, `${N:-x}`, `${N#x}`
        if (text[end : end + 1] == "=" or text[end : end + 2] == "+=") and (not before or before in ASSIGNMENT_START):
            text_assignments[name] = text_assignments.get(name, 0) + 1
    for name in used:
        if name not in candidates and name not in written:
            continue  # only ever expanded: the environment's (the user's)
        touch(name)
        if name in written or text_assignments.get(name, 0) != token_assignments.get(name, 0):
            unknown.add(name)

    clearing = not CLEARING_HEADS.isdisjoint(tokens) and any(
        token in CLEARING_HEADS and command_position(tokens, index) for index, token in enumerate(tokens)
    )
    ifs = bool(re.search(r"(?<![A-Za-z0-9_])IFS(?![A-Za-z0-9_])", text))
    if clearing or ifs:
        for name in used:
            touch(name)
            unknown.add(name)
    branch_writes: dict[str, int] = {}
    for match in BRANCH_WRITE.finditer(text):
        branch_writes[match.group(1)] = branch_writes.get(match.group(1), 0) + 1

    def branch_only(name: str) -> bool:
        return (
            not candidates[name] and not clearing and name not in written
            and 0 < branch_writes.get(name, 0) == text_assignments.get(name, 0)
            and not ifs
        )

    if certain is None:
        certain = certain_names(tokens)
    table = {
        name: Value(
            frozenset(values), name in unknown, name in unknown and branch_only(name),
            name not in certain,
        )
        for name, values in candidates.items()
    }
    if sets_positional(tokens):
        table[POSITIONAL] = Value(frozenset(), True)
    for name, value in (inherited or {}).items():
        if name in table:
            mine = table[name]
            branch = (mine.branch or not mine.unknown) and (value.branch or not value.unknown)
            unknown_either = mine.unknown or value.unknown
            table[name] = Value(
                mine.candidates | value.candidates, unknown_either, unknown_either and branch, mine.bare or value.bare
            )
        else:
            table[name] = value
    return table


def unread_reference(word: str, table: dict) -> str | None:
    """Why `word` holds a value the command makes that the guard cannot read, or None: a variable
    the command sets to what it cannot read (`read`, an array, a substitution, another variable;
    not one set only to the current branch), one transformed by the shell (`${F,,}`, `${F:-x}`), an
    indirect expansion (`${!F}`), or a positional parameter `set` or `shift` moves. A variable the
    command never touches is the session environment's, and reads as the callers read it."""
    for match in REFERENCE.finditer(word):
        if match.group(1) == "!":
            return "an indirect expansion"
        if match.group(1) == "#":
            continue  # `${#F}`, a length: a number
        name = match.group(2) or match.group(4)
        value = table.get(name)
        if value is None:
            continue
        if match.group(2) and match.group(3):
            return f"`{name}`, which the command sets, changed by the shell"
        if value.unknown and not value.branch:
            return f"`{name}`, which the command sets to a value the guard cannot read"
    if POSITIONAL in table and POSITIONAL_REFERENCE.search(word):
        return "a positional parameter the guard cannot follow, after `set` or `shift` or in an operator form"
    return None


def split_readings(value: str) -> list[list[str]]:
    """A value read where a word with a space could not run anything (a command word, git's
    subcommand): as one word, and split on whitespace."""
    words = value.split()
    readings = [[value]]
    if words != [value]:
        readings.append(words)
    return readings
