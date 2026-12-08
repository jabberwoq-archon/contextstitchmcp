"""Repository map for the re-entry contract.

A fresh agent spends its first steps re-reading the repo to find where things are.
The map gives it that orientation up front: tracked files with sizes, the top-level
names and web routes in each source file, how the app is started, and any Python file
that does not currently parse (so a broken app is visible before new work starts).

It is derived from the working tree at session start, not from model claims, so it
needs no evidence gate. It is deliberately small: it orients, it does not replace
reading the code.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

SKIP_DIRS = {".git", ".contextstitch", "node_modules", "__pycache__", ".venv", "venv",
             "dist", "build", ".pytest_cache"}
SKIP_FILES = {"AGENTS.md", "CLAUDE.md"}           # carry the managed contract block itself
SKIP_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".png", ".jpg", ".jpeg", ".gif", ".ico",
                 ".pyc", ".lock", ".map", ".woff", ".woff2", ".ttf", ".zip", ".gz"}
ROUTE_RE = re.compile(r"""^\s*@\w+\.(route|get|post|put|patch|delete)\(\s*['"]([^'"]+)['"]"""
                      r"""(?:.*methods\s*=\s*\[([^\]]*)\])?""", re.M)
JS_EXPORT_RE = re.compile(r"^export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let)\s+(\w+)", re.M)

MAX_FILES = 60
MAX_CHARS = 3000


def _tracked(root: Path) -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                             cwd=root, capture_output=True, text=True, timeout=20)
        if out.returncode == 0:
            return sorted(set(out.stdout.split()))
    except (OSError, subprocess.SubprocessError):
        pass
    files = []
    for p in root.rglob("*"):
        if p.is_file() and not (set(p.relative_to(root).parts) & SKIP_DIRS):
            files.append(str(p.relative_to(root)))
    return sorted(files)


def _python_outline(src: str) -> tuple[list[str], str | None]:
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return [], f"{type(e).__name__} line {e.lineno}: {e.msg}"
    names = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    return names, None


def _routes(src: str) -> list[str]:
    out = []
    for m in ROUTE_RE.finditer(src):
        verb, path, methods = m.group(1), m.group(2), m.group(3)
        if verb != "route":
            out.append(f"{verb.upper()} {path}")
        elif methods:
            ms = ",".join(x.strip().strip("'\"") for x in methods.split(","))
            out.append(f"{ms} {path}")
        else:
            out.append(path)
    return out


MISSING_HEAD = ("**Routes that existed in an earlier session and are missing now — "
                "restore them unless they were removed on purpose:**")


def _source_files(root: Path) -> list[str]:
    """Tracked files the map reads. Every consumer uses this same filter."""
    return [f for f in _tracked(root)
            if not (set(Path(f).parts) & SKIP_DIRS) and Path(f).name not in SKIP_FILES
            and Path(f).suffix.lower() not in SKIP_SUFFIXES]


def route_paths(root: Path) -> list[str]:
    """Sorted unique route paths (methods dropped) in the repository's Python files."""
    root = Path(root)
    paths: set[str] = set()
    for f in _source_files(root):
        if not f.endswith(".py"):
            continue
        try:
            src = (root / f).read_text(errors="replace")
        except OSError:
            continue
        paths |= {entry.rsplit(" ", 1)[-1] for entry in _routes(src)}
    return sorted(paths)


def missing_routes(root: Path, known: set[str]) -> list[str]:
    """Routes seen in an earlier session that the working tree no longer has."""
    return sorted(set(known) - set(route_paths(root)))


def _missing_lines(root: Path, known_routes) -> list[str]:
    if not known_routes:
        return []
    miss = missing_routes(root, known_routes)
    if not miss:
        return []
    return [MISSING_HEAD] + [f"- `{p}`" for p in miss] + [""]


def broken_files(root: Path) -> list[str]:
    out = []
    for f in _source_files(Path(root)):
        if not f.endswith(".py"):
            continue
        try:
            src = (Path(root) / f).read_text(errors="replace")
        except OSError:
            continue
        _, err = _python_outline(src)
        if err:
            out.append(f"`{f}` — {err}")
    return out


def alarm_lines(root: Path, known_routes=None) -> list[str]:
    """Plain-text warnings for `cs end`: unparsable files and missing routes."""
    out = [f"file does not parse: {b}" for b in broken_files(root)]
    out += [f"route missing since an earlier session: {p}"
            for p in (missing_routes(root, known_routes) if known_routes else [])]
    return out


def health_block(root: Path, known_routes=None) -> str:
    """Alarm block for the re-entry contract; '' when there is nothing to report."""
    lines = []
    broken = broken_files(root)
    if broken:
        lines += ["**Broken right now — fix before adding features:**"] + [f"- {b}" for b in broken] + [""]
    lines += _missing_lines(root, known_routes)
    return "\n".join(lines).rstrip()


def _run_lines(root: Path) -> list[str]:
    for name in ("run.sh", "Makefile", "Procfile"):
        p = root / name
        if p.exists():
            lines = [l.strip() for l in p.read_text(errors="replace").splitlines()
                     if l.strip() and not l.strip().startswith("#") and not l.startswith("#!")]
            return [f"{name}: " + "; ".join(lines[-3:])] if lines else []
    return []


def repo_map(root: Path, max_files: int = MAX_FILES, max_chars: int = MAX_CHARS,
             known_routes=None) -> str:
    root = Path(root)
    files = _source_files(root)
    if not files:
        return ""
    broken: list[str] = []
    rows: list[str] = []
    for f in files[:max_files]:
        p = root / f
        try:
            src = p.read_text(errors="replace")
        except OSError:
            continue
        n = src.count("\n") + (1 if src and not src.endswith("\n") else 0)
        detail = ""
        if f.endswith(".py"):
            names, err = _python_outline(src)
            if err:
                broken.append(f"`{f}` — {err}")
                detail = " — DOES NOT PARSE"
            else:
                routes = _routes(src)
                bits = []
                if routes:
                    bits.append("routes: " + ", ".join(routes[:12]) + (" …" if len(routes) > 12 else ""))
                if names:
                    bits.append(", ".join(names[:10]) + (" …" if len(names) > 10 else ""))
                detail = (" — " + "; ".join(bits)) if bits else ""
        elif f.endswith((".js", ".ts", ".jsx", ".tsx", ".mjs")):
            names = JS_EXPORT_RE.findall(src)
            detail = (" — " + ", ".join(names[:10])) if names else ""
        rows.append(f"- `{f}` ({n} lines){detail}")
    more = len(files) - max_files
    lines = ["## Repository Map",
             "_Generated from the working tree at session start. It orients; read the files before editing._", ""]
    if broken:
        lines += ["**Broken right now — fix before adding features:**"] + [f"- {b}" for b in broken] + [""]
    lines += _missing_lines(root, known_routes)
    run = _run_lines(root)
    if run:
        lines += [f"**How it starts:** {run[0]}", ""]
    lines += rows
    if more > 0:
        lines.append(f"- … and {more} more files")
    text = "\n".join(lines)
    if len(text) > max_chars:
        cut = text[:max_chars].rsplit("\n", 1)[0]
        text = cut + "\n- … (map truncated)"
    return text


_CONTINUE = re.compile(r"\n---\nContinue the work below\.\s*$")


def with_repo_map(prefix: str, root: Path, known_routes=None) -> str:
    """Insert the repo map before the contract's closing 'Continue the work below.' line."""
    m = repo_map(root, known_routes=known_routes)
    if not m:
        return prefix
    match = _CONTINUE.search(prefix)
    if match:
        return prefix[:match.start()].rstrip() + "\n\n" + m + "\n" + prefix[match.start():]
    return prefix.rstrip() + "\n\n" + m
