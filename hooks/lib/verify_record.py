"""What a passing check ran on: the record `scripts/verify.py` writes and the
git guard reads before `gh pr create`.

A record names the commit the check started from (`base`) and the exact
content that differed from it in the working tree (`changes`: path to blob id,
or `None` for a deletion). The guard accepts a PR when `git diff --raw base
HEAD` shows exactly those changes. So a check run before the commit counts once
the commit holds exactly what was tested, a check run after a clean commit
counts as is, and any edit in between does not. Local notes and `.ai-toolkit/`
(the caller's `skip`) never count on either side.

Nothing here writes inside `.git` (no objects, no index, no lock), because
Codex keeps `.git` read-only in its sandbox: blob ids come from `git
hash-object` without `-w`, git runs with `--no-optional-locks`, and records
live in `<top level>/.ai-toolkit/verify.json`, which the git guard keeps out of
commits. Standard library only: the guard runs it standalone.

Known limits (a tripwire, not proof): a mode-only change (`chmod +x`) is not
recorded, so it needs a run after its commit, and the record says what ran, not
that it was the right check.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time
from typing import Callable

RECORD = Path(".ai-toolkit") / "verify.json"
KEEP = 200  # runs; a failure ages out only after this many later runs
# Commits the kept runs may start from: `verdict` runs one `git diff` per distinct base, so
# this bounds its cost the way the old cap of 20 runs did. A run on an older base matches
# only a tree equal to the one it tested, so dropping it is what the cap always did.
KEEP_BASES = 20
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
TIMEOUT_SECONDS = 15

Skip = Callable[[str], bool]


def git(cwd: str, *args: str, data: bytes | None = None) -> str | None:
    """Run git in `cwd`; stdout, or None when it fails."""
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=cwd,
            input=data,
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
            **({} if data is not None else {"stdin": subprocess.DEVNULL}),
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "surrogateescape")


def toplevel(cwd: str) -> str | None:
    out = git(cwd, "rev-parse", "--show-toplevel")
    return out.strip() if out else None


def commit(top: str, ref: str = "HEAD") -> str | None:
    if ref.startswith("-"):
        return None  # a word git would take for an option is no branch
    out = git(top, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return out.strip() if out else None


def blob_id(top: str, path: str) -> str | None:
    """The id git would store for `path` as it is on disk; None if it is gone."""
    full = Path(top, path)
    if full.is_symlink():
        out = git(top, "hash-object", "--stdin", data=os.fsencode(os.readlink(full)))
    elif full.is_file():
        out = git(top, "hash-object", "--", path)
    elif full.is_dir():
        out = git(str(full), "rev-parse", "HEAD")  # a submodule: its checked-out commit
    else:
        return None
    return out.strip() if out else "unreadable"


def blob_ids(top: str, paths: list[str]) -> dict[str, str | None]:
    """`blob_id` of each path, with one git process for all the plain files."""
    # `--stdin-paths` takes one name a line, drops a trailing CR and unquotes a leading `"`
    plain = [
        path for path in paths
        if not path.startswith('"') and not {"\n", "\r"} & set(path)
        and not Path(top, path).is_symlink() and Path(top, path).is_file()
    ]
    out = git(top, "hash-object", "--stdin-paths", data=b"".join(os.fsencode(p) + b"\n" for p in plain)) if plain else ""
    found = dict(zip(plain, (out or "").split()))
    if len(found) != len(plain):
        found = {}  # git stops at the first file it cannot read
    return {path: found[path] if path in found else blob_id(top, path) for path in paths}


def _paths(out: str | None) -> list[str]:
    return [path for path in (out or "").split("\0") if path]


def unchanged(top: str, base: str, paths: list[str]) -> set[str]:
    """Which of `paths` hold `base`'s content on disk: a file touched but unchanged, which the
    plumbing `diff-index` lists because it does not refresh the index."""
    if not paths:
        return set()
    out = git(top, "--literal-pathspecs", "ls-tree", "-r", "-z", base, "--", *paths)
    entries = [entry.partition("\t") for entry in _paths(out)]
    stored = {path: meta.split()[2] for meta, _, path in entries if len(meta.split()) == 3}
    return {path for path, blob in blob_ids(top, list(stored)).items() if blob == stored[path]}


def worktree_paths(
    top: str, base: str, skip: Skip, outputs: frozenset[str] = frozenset()
) -> tuple[list[str], set[str]] | None:
    """Every path whose working-tree content differs from `base`, and which of those git
    does not track. Untracked `outputs` (files an earlier check created, such as
    `.coverage`) are left out: they are what a check wrote, not the tree under test."""
    # plumbing: `git diff` refreshes the index to compare the worktree, which writes it (and runs
    # `post-index-change`) while the command is only being evaluated
    tracked = git(top, "diff-index", "--name-only", "--no-renames", "-z", base, "--")
    untracked = git(top, "ls-files", "--others", "--exclude-standard", "-z")
    if tracked is None or untracked is None:
        return None
    changed = _paths(tracked)
    changed_set = set(changed) - unchanged(top, base, changed)
    # An untracked nested repository lists as `dir/`; only an explicit `git add` commits it.
    loose = {path for path in _paths(untracked) if not path.endswith("/") and path not in outputs}
    paths = [path for path in sorted(changed_set | loose) if not skip(path)]
    return paths, loose & set(paths)


def worktree_changes(
    top: str, base: str, skip: Skip, outputs: frozenset[str] = frozenset()
) -> tuple[dict[str, str | None], set[str]] | None:
    """`worktree_paths`, with each path's blob id."""
    read = worktree_paths(top, base, skip, outputs)
    if read is None:
        return None
    paths, untracked = read
    return blob_ids(top, paths), untracked


def tracked(top: str, paths: set[str]) -> set[str]:
    """The subset of `paths` git tracks."""
    if not paths:
        return set()
    out = git(top, "--literal-pathspecs", "ls-files", "-z", "--", *sorted(paths))
    return set(_paths(out)) & paths


def committed_changes(top: str, base: str, target: str, skip: Skip) -> dict[str, str | None] | None:
    """Every path that differs between `base` and `target`, with its blob id in `target`."""
    out = git(top, "diff", "--raw", "--no-renames", "--no-abbrev", "-z", base, target, "--")
    if out is None:
        return None
    fields = out.split("\0")
    changes: dict[str, str | None] = {}
    for header, path in zip(fields[0::2], fields[1::2]):
        parts = header.split()
        if len(parts) < 5 or not path or skip(path):
            continue
        changes[path] = None if parts[4].startswith("D") else parts[3]
    return changes


def _read(top: str) -> dict:
    try:
        data = json.loads((Path(top) / RECORD).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load(top: str) -> list[dict]:
    records = _read(top).get("records")
    if not isinstance(records, list):
        return []
    return [
        r for r in records
        if isinstance(r, dict)
        and isinstance(r.get("base"), str)
        and isinstance(r.get("changes"), dict)
        and isinstance(r.get("command"), str)
        and isinstance(r.get("exit"), int)
    ]


def known_outputs(top: str) -> frozenset[str]:
    """Untracked files earlier checks created. They are kept apart from the capped records:
    only the run that first creates a file records it, so dropping that record would turn
    a check's own output into a change to the tree."""
    data = _read(top)
    found = [*_listed(data)]
    for record in load(top):
        found.extend(_listed(record))
    return frozenset(found)


def _listed(data: dict) -> list[str]:
    outputs = data.get("outputs")
    return [p for p in outputs if isinstance(p, str)] if isinstance(outputs, list) else []


def append(top: str, record: dict) -> Path:
    """Add `record`, keep the newest KEEP runs from the newest KEEP_BASES distinct bases, and
    forget outputs no longer on disk: a path a later change creates under that name is part
    of the change, not a check's output. Checks run in parallel, so one writer at a time: a
    record lost to another run could be the failure that should block."""
    import fcntl  # only the writer needs it

    path = Path(top) / RECORD
    path.parent.mkdir(exist_ok=True)
    with path.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _append(top, path, record)
    return path


def _append(top: str, path: Path, record: dict) -> None:

    def present(paths: list[str]) -> list[str]:
        return sorted({p for p in paths if os.path.lexists(os.path.join(top, p))})

    outputs = present([*known_outputs(top), *_listed(record)])
    records = []
    bases: set[str] = set()
    for kept in reversed((load(top) + [record])[-KEEP:]):
        if kept["base"] not in bases and len(bases) >= KEEP_BASES:
            continue
        bases.add(kept["base"])
        if "outputs" in kept:
            kept = {**kept, "outputs": present(_listed(kept))}
        records.append(kept)
    records.reverse()
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"records": records, "outputs": outputs}, indent=1) + "\n")
    os.replace(temporary, path)


def new_record(
    base: str,
    changes: dict,
    command: str,
    exit_code: int,
    level: str,
    left_to_ci: str,
    stable: bool,
    untracked: set[str] | None = None,
    created: set[str] | None = None,
    branch: str | None = None,
    also_fails: str = "",
) -> dict:
    return {
        "base": base,
        "changes": changes,
        "untracked": sorted(untracked or ()),
        "outputs": sorted(created or ()),
        "command": command,
        "exit": exit_code,
        "level": level,
        "left_to_ci": left_to_ci,
        **({"also_fails": also_fails} if also_fails else {}),
        "stable": stable,
        "branch": (branch or "").strip(),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def listing(paths: list[str]) -> str:
    return ", ".join(paths[:5]) + (f" and {len(paths) - 5} more" if len(paths) > 5 else "")


def describe_mismatch(tested: dict, committed: dict | None) -> str:
    if committed is None:
        return "its starting commit is no longer in this repository"
    parts = []
    only_tested = sorted(set(tested) - set(committed))
    only_committed = sorted(set(committed) - set(tested))
    differ = sorted(p for p in set(tested) & set(committed) if tested[p] != committed[p])
    for label, paths in (
        ("tested but not in the commit", only_tested),
        ("in the commit but not tested", only_committed),
        ("changed since the run", differ),
    ):
        if paths:
            parts.append(f"{label}: {listing(paths)}")
    return "; ".join(parts)


def _covers_with_extras(record: dict, committed: dict) -> bool:
    """The record saw every committed change, plus only untracked files the commit left out."""
    changes = record["changes"]
    untracked = set(record.get("untracked", []))
    return all(changes.get(path, "missing") == blob for path, blob in committed.items()) and all(
        path in committed or path in untracked for path in changes
    )


def branch_point(top: str, target: str) -> str | None:
    """The commit where `target` left the remotes' main: the nearest one, when a fork's or an
    old release's main is further back. None when there is none, or `target` is on main."""
    mains = git(top, "for-each-ref", "--format=%(refname)", *(f"refs/remotes/*/{name}" for name in ("main", "master", "HEAD")))
    nearest = None
    for main in (mains or "").split():
        point = (git(top, "merge-base", target, main) or "").strip()
        if point and (nearest is None or git(top, "merge-base", "--is-ancestor", nearest, point) is not None):
            nearest = point
    return None if nearest == commit(top, target) else nearest


def is_test_result(exit_code: int) -> bool:
    """Whether a failing exit code is the check's own: not a timeout (124), a program that
    could not start, or one that was interrupted or killed."""
    return 0 < exit_code < 124


def failed_before(point: str | None, failed: dict, records: list[dict]) -> bool:
    """Whether the newest run of `failed`'s command on the clean branch point failed the same way."""
    for record in reversed(records):
        if record["command"] == failed["command"] and record["base"] == point and not record["changes"]:
            return record["exit"] == failed["exit"] and is_test_result(failed["exit"])
    return False


def runs_on(top: str, target: str, skip: Skip, records: list[dict]) -> tuple[dict[str, dict], dict[str, dict | None]]:
    """The newest run of each command on `target`'s tree, and what `target` changes from each
    base a record started from."""
    newest: dict[str, dict] = {}
    cache: dict[str, dict | None] = {}
    for record in records:
        base = record["base"]
        if base not in cache:
            cache[base] = committed_changes(top, base, target, skip)
        committed = cache[base]
        if committed is None:
            continue
        # A failure counts against this tree even when untracked files the commit
        # left out sat next to it: a leftover must not hide a newer failure.
        if committed == record["changes"] or (record["exit"] != 0 and _covers_with_extras(record, committed)):
            newest[record["command"]] = record
    return newest, cache


def shared_failures(top: str, target: str, skip: Skip) -> list[dict]:
    """The failed runs on `target`'s tree that `verdict` lets pass."""
    records = load(top)
    runs = [run for run in runs_on(top, target, skip, records)[0].values() if run["exit"] != 0 and run.get("also_fails")]
    point = branch_point(top, target) if runs else None
    return [run for run in runs if failed_before(point, run, records)]


def verdict(top: str, target: str, skip: Skip) -> tuple[bool, str, dict | None]:
    """Whether `target` has a passing record: (ok, reason when not, the passing record,
    or the failed or unstable one that blocks it). A failure blocks nothing when its run
    names the tests that also fail on main (`also_fails`) and the same command failed at the
    branch point, but some other check still has to pass."""
    records = load(top)
    if not records:
        return False, "no check has been recorded in this checkout", None
    runs, changes = runs_on(top, target, skip, records)
    if not runs:
        newest = records[-1]
        mismatch = describe_mismatch(newest["changes"], changes.get(newest["base"]))
        ran = f"`{newest['command']}`" + (f" on branch `{newest['branch']}`" if newest.get("branch") else "")
        return False, f"no recorded check ran on this tree (the newest run, {ran}, differs: {mismatch})", None
    shared = shared_failures(top, target, skip) if any(run.get("also_fails") for run in runs.values()) else []
    passed = []
    for record in runs.values():
        if record in shared:
            continue
        if record["exit"] != 0:
            return False, f"the newest run of `{record['command']}` on this tree failed (exit {record['exit']})", record
        if record.get("stable") is False:
            return False, f"`{record['command']}` changed files while it ran, so it did not check this tree", record
        passed.append(record)
    if not passed:
        return False, "the only runs on this tree fail on main too, so nothing has checked the change", None
    return True, "", max(passed, key=records.index)
