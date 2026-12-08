"""Opt-in Claude lifecycle bridge. Keep native notes and unverified handoffs separate."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shlex
import sqlite3
import sys

from .project import Project
from .mcp_server import call
from .retained import project_events

EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd")


def settings(repo, native=None):
    command = shlex.join([sys.executable, "-I", "-m", "contextstitch.hybrid",
                          "--repo", str(repo), "--hook"] +
                         (["--native", str(native)] if native else []))
    cfg = {"autoMemoryEnabled": bool(native), "hooks": {
        name: [{"hooks": [{"type": "command", "command": command, "timeout": 10}]}]
        for name in EVENTS}}
    if native:
        cfg["autoMemoryDirectory"] = str(native)
    return cfg


def notes(native):
    if native and native.is_dir() and not native.is_symlink():
        for f in sorted(native.rglob("*.md"))[:64]:
            if f.is_file() and not f.is_symlink() and f.stat().st_size <= 131072:
                yield f.read_text(errors="replace")


def handle(repo, native, event):
    kind, sid = event["hook_event_name"], event["session_id"]
    if not sid or kind not in EVENTS:
        raise ValueError("Unknown hook event")
    store = repo / ".contextstitch" / "cs.db-lifecycle.sqlite3"
    if store.is_symlink():
        raise ValueError("Invalid lifecycle store")
    con = sqlite3.connect(store)
    con.execute("CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, sid TEXT, kind TEXT, body TEXT, digest TEXT, at INTEGER DEFAULT (unixepoch()))")
    project_events(con)
    texts = list(notes(native))
    digest = hashlib.sha256(json.dumps(texts).encode()).hexdigest()
    body = ""
    if kind == "UserPromptSubmit":
        body = "\n".join(re.findall(r"<retain>(.*?)</retain>", event["prompt"], re.S))
        if len(body) > 4096:
            raise ValueError("Retained requirements exceed 4096 characters. Split the request.")
    elif kind == "Stop":
        body = "\n".join(re.findall(r"<handoff>(.*?)</handoff>", event.get("last_assistant_message") or "", re.S))[:4096]
    with con:
        con.execute("INSERT INTO events(sid,kind,body,digest) VALUES(?,?,?,?)", (sid,kind,body,digest))
    if kind != "SessionStart":
        con.close()
        return
    con.close()
    p = Project(repo)
    try:
        session = p.ensure_session(model="claude-code")
        prefix = call(p, "recall", {"focus":"project decisions"}, session["id"], hook_sid=sid)
        warnings = []
        for fact in p.db.get_active_ledger(p.pid, max_entries=-1):
            if fact["entry_type"] != "fact":
                continue
            key = re.escape(fact["predicate"]).replace(r"\ ", "[ _-]+")
            for text in texts:
                values = re.findall(r"(?im)^\s*"+key+r"""\s*[:=]\s*["']?([\w.-]+)["']?\s*$""", text)
                if any(v.casefold() != fact["value"].casefold() for v in values):
                    warnings.append(fact["predicate"])
                    break
        context = (prefix + "\nNative notes with conflicting assignments, verify before use: "
                   + json.dumps(sorted(set(warnings))))
        return {"hookSpecificOutput":{"hookEventName":kind,"additionalContext":context}}
    finally:
        p.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--native", type=Path)
    parser.add_argument("--hook", action="store_true")
    opts = parser.parse_args()
    repo = opts.repo.resolve()
    native = opts.native.resolve() if opts.native else None
    if not (repo/".contextstitch/config.json").is_file():
        parser.error("Initialize ContextStitch first")
    result = handle(repo, native, json.load(sys.stdin)) if opts.hook else settings(repo, native)
    if result:
        print(json.dumps(result))
