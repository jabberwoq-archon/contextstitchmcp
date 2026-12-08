"""Checkable invariants. A settled entry may carry a regex the code must never contain
(forbid) or must contain (require). `cs check` and the write-back test the working tree
against it, so an invariant is no longer only text."""

from __future__ import annotations

import re
import time
from fnmatch import fnmatch
from pathlib import Path

from .repomap import _source_files

MAX_PATTERN_CHARS = 200
MAX_FILE_BYTES = 200_000
MAX_HITS = 20
MAX_CHECK_SECONDS = 2.0     # one check over the whole repository
WIDE_REPEAT = 10            # a repeat that may run more than this many times
MAX_WIDE_REPEATS = 4


class CheckTooSlow(Exception):
    pass


def slow_pattern(pattern: str) -> str:
    """Why a pattern could take exponential time on one line, or "" when it looks safe.
    Patterns come from a model and are re-run on every sync, so one that backtracks without
    bound would hang the tool: `(a+)+$` needs 17 seconds on a 29-character line. Rejected:
    a wide repeat inside a wide repeat, alternatives inside a wide repeat, backreferences,
    and more than four wide repeats. This is a conservative screen, not a proof."""
    try:
        from re import _constants as sc, _parser as sp
    except ImportError:                     # private modules moved: skip the screen
        return ""
    repeats = {sc.MAX_REPEAT, sc.MIN_REPEAT, getattr(sc, "POSSESSIVE_REPEAT", None)}
    wide_count = 0

    def walk(items, inside: bool) -> str:
        nonlocal wide_count
        for op, av in items:
            why = ""
            if op in repeats:
                _, hi, sub = av
                wide = hi > WIDE_REPEAT
                if wide:
                    wide_count += 1
                    if inside:
                        return "a repeat inside a repeat"
                why = walk(sub, inside or wide)
            elif op is sc.SUBPATTERN:
                why = walk(av[3], inside)
            elif op is sc.BRANCH:
                if inside:
                    return "alternatives inside a repeat"
                why = next((w for w in (walk(alt, inside) for alt in av[1]) if w), "")
            elif op in (sc.ASSERT, sc.ASSERT_NOT):
                why = walk(av[1], inside)
            elif op is getattr(sc, "ATOMIC_GROUP", None):
                why = walk(av, inside)
            elif op in (sc.GROUPREF, sc.GROUPREF_EXISTS):
                return "a backreference"
            if why:
                return why
        return ""

    why = walk(sp.parse(pattern), False)
    if not why and wide_count > MAX_WIDE_REPEATS:
        why = f"more than {MAX_WIDE_REPEATS} open-ended repeats"
    return why


def valid_check(check) -> tuple[bool, str]:
    if not isinstance(check, dict):
        return False, "check is not an object"
    if check.get("kind") not in ("forbid", "require"):
        return False, "kind must be forbid or require"
    pattern = check.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return False, "pattern is empty"
    if len(pattern) > MAX_PATTERN_CHARS:
        return False, f"pattern is longer than {MAX_PATTERN_CHARS} characters"
    try:
        re.compile(pattern)
    except re.error as e:
        return False, f"pattern does not compile: {e}"
    why = slow_pattern(pattern)
    if why:
        return False, f"pattern could take too long to run ({why})"
    files = check.get("files")
    if not isinstance(files, str) or not files:
        return False, "files glob is empty"
    if "exclude" in check and not isinstance(check["exclude"], str):
        return False, "exclude must be a glob"
    return True, ""


def _matches(path: str, glob: str) -> bool:
    return fnmatch(path, glob) or fnmatch(Path(path).name, glob)


def _files(root, glob: str, exclude: str | None) -> list[str]:
    root = Path(root)
    out = []
    for f in _source_files(root):
        if not _matches(f, glob) or (exclude and _matches(f, exclude)):
            continue
        try:
            if not (root / f).is_file() or (root / f).stat().st_size > MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        out.append(f)
    return out


def check_hits(root, check: dict) -> list[str]:
    """"file:line" for each line whose first 500 characters match the pattern (at most 20)."""
    rx = re.compile(check["pattern"])
    hits: list[str] = []
    deadline = time.monotonic() + MAX_CHECK_SECONDS
    for f in _files(root, check["files"], check.get("exclude")):
        try:
            lines = (Path(root) / f).read_text(errors="replace").splitlines()
        except OSError:
            continue
        for n, line in enumerate(lines, 1):
            if time.monotonic() > deadline:
                raise CheckTooSlow(f"check took longer than {MAX_CHECK_SECONDS:g} seconds")
            if rx.search(line[:500]):
                hits.append(f"{f}:{n}")
                if len(hits) >= MAX_HITS:
                    return hits
    return hits


def holds(root, check: dict) -> tuple[bool, str]:
    """(True, "") when the code satisfies the check, else (False, why). A check that runs
    out of time does not hold: it is refused when proposed."""
    try:
        hits = check_hits(root, check)
    except CheckTooSlow as e:
        return False, str(e)
    if check["kind"] == "forbid":
        return (not hits), ", ".join(hits[:3])
    if hits:
        return True, ""
    return False, f"pattern not found in {check['files']}"


def violations(db, project_id: int, root) -> list[dict]:
    """Active entries with a check that the working tree now breaks. Each carries `detail`."""
    out = []
    for e in db.get_active_ledger(project_id, max_entries=-1):
        if not e.get("check_kind"):
            continue
        check = {"kind": e["check_kind"], "pattern": e["check_pattern"], "files": e["check_glob"]}
        if e.get("check_exclude"):
            check["exclude"] = e["check_exclude"]
        if not valid_check(check)[0]:
            continue
        try:
            hits = check_hits(root, check)
        except CheckTooSlow:
            continue                        # could not be decided: not reported as broken
        if check["kind"] == "forbid" and hits:
            out.append({**e, "detail": ", ".join(hits[:3])})
        elif check["kind"] == "require" and not hits:
            out.append({**e, "detail": f"pattern not found in {check['files']}"})
    return out
