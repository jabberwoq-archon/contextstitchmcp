"""Repo-local ContextStitch state.

Layout created by `cs init` at the repository root:

    .contextstitch/
      ledger.jsonl   the ledger of record: one JSON record per line (commit this)
      .gitattributes merge=union for ledger.jsonl                   (commit this)
      cs.db          cache of ledger.jsonl: sessions, verification log (git-ignored)
      session.json   the open session: id, base commit               (git-ignored)
      config.json    project slug, instruction files to manage, default model
      state.md       human-readable export of the ledger             (commit this)
      .gitignore

A checkout or revert that changes ledger.jsonl is picked up by the next `cs` command:
the cache is rebuilt from the file before anything else runs.

`cs sync` writes the re-entry contract into a managed block in AGENTS.md and/or
CLAUDE.md, which coding agents (Claude Code, Codex, Cursor, Aider, ...) read at the
start of every session.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

from .db import DEFAULT_PREFIX_TOKENS, STALE_AFTER_SESSIONS, ContextDB, dump_records, parse_records
from .evidence import DECISIONS_FILE
from .repomap import health_block, route_paths

DIRNAME = ".contextstitch"
BEGIN = "<!-- contextstitch:begin — managed by `cs sync`; edits inside this block are overwritten -->"
END = "<!-- contextstitch:end -->"
INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md")
PROPOSED = "proposed.json"
# Closing note of the contract: what the coding agent writes before it finishes. Plain text,
# not an f-string, because the example contains braces.
PROPOSAL_NOTE = '''_Before you finish a working session, write `.contextstitch/proposed.json`:_
`{"handoff": {"changed": "…", "decided": "…", "open": "…"}, "claims": [{"type": "invariant|convention|interface|resolved_decision|file_responsibility", "subject": "…", "predicate": "…", "value": "…", "evidence": {"file": "path", "contains": "exact text from that file, 8+ characters"}}]}`
_The developer then runs `cs end`. A claim is kept only when its quote is found in the file._
'''


class NotInitialized(SystemExit):
    pass


# ── locating the project ─────────────────────────────────────────────────────

def git(root: Path, *args: str) -> Optional[str]:
    try:
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def find_root(start: Optional[Path] = None) -> Optional[Path]:
    p = (start or Path.cwd()).resolve()
    for d in (p, *p.parents):
        if (d / DIRNAME).is_dir():
            return d
    return None


def init_root(start: Optional[Path] = None) -> Path:
    """Where `cs init` should create the project: git top level, else cwd."""
    cwd = (start or Path.cwd()).resolve()
    top = git(cwd, "rev-parse", "--show-toplevel")
    return Path(top) if top else cwd


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "project"


# ── the project object ───────────────────────────────────────────────────────

class Project:
    def __init__(self, root: Path):
        self.root = root
        self.dir = root / DIRNAME
        self.config_path = self.dir / "config.json"
        self.session_path = self.dir / "session.json"
        self.state_path = self.dir / "state.md"
        self.ledger_path = self.dir / "ledger.jsonl"
        self.config = json.loads(self.config_path.read_text()) if self.config_path.exists() else {}
        self.db = ContextDB(str(self.dir / "cs.db"))
        slug = self.config.get("slug") or slugify(root.name)
        name = self.config.get("name") or root.name
        self.project = self.db.get_or_create_project(slug, name, str(root))
        self.pid = self.project["id"]
        self.load_ledger()

    # construction ------------------------------------------------------------

    @classmethod
    def open(cls, start: Optional[Path] = None) -> "Project":
        root = find_root(start)
        if root is None:
            raise NotInitialized("Not a ContextStitch project (no .contextstitch/ here or above). "
                                 "Run `cs init` in your repository first.")
        return cls(root)

    @classmethod
    def create(cls, start: Optional[Path] = None, name: Optional[str] = None,
               files: Optional[list[str]] = None, model: Optional[str] = None) -> "Project":
        root = init_root(start)
        d = root / DIRNAME
        d.mkdir(exist_ok=True)
        (d / ".gitignore").write_text("cs.db\ncs.db-*\nsession.json\nproposed.json\n")
        cfg_path = d / "config.json"
        cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
        cfg.setdefault("name", name or root.name)
        cfg.setdefault("slug", slugify(name or root.name))
        if files:
            cfg["files"] = files
        if model:
            cfg["model"] = model
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n")
        return cls(root)

    def save_config(self) -> None:
        self.config_path.write_text(json.dumps(self.config, indent=2) + "\n")

    def close(self) -> None:
        self.db.close()

    # sessions ----------------------------------------------------------------

    def open_session(self) -> Optional[dict]:
        if not self.session_path.exists():
            return None
        return json.loads(self.session_path.read_text())

    def ensure_session(self, model: Optional[str] = None) -> dict:
        s = self.open_session()
        if s:
            return s
        row = self.db.start_session(self.pid, model=model)
        s = {"id": row["id"], "seq": row["seq"],
             "base_commit": git(self.root, "rev-parse", "HEAD")}
        self.session_path.write_text(json.dumps(s, indent=2) + "\n")
        return s

    def close_session(self, handoff: Optional[str], summary: Optional[str]) -> None:
        s = self.open_session()
        if s:
            self.db.save_route_snapshot(self.pid, s["id"], route_paths(self.root))
            self.db.end_session(s["id"], handoff_doc=handoff, summary=summary)
            self.session_path.unlink(missing_ok=True)

    def diff_since(self, base: Optional[str]) -> str:
        """Patch since `base` (or the working-tree diff when there is no base), without
        ContextStitch's own files: .contextstitch/ and the managed instruction files change
        every session and would crowd the developer's changes out of the write-back prompt."""
        skip = [f":(exclude){DIRNAME}"] + [
            f":(exclude){p.relative_to(self.root)}" for p in self.target_files()]
        args = ["diff", *([base] if base else []), "--", ".", *skip]
        return git(self.root, *args) or ""

    def changes_since(self, base: Optional[str]) -> tuple[str, str]:
        """(diff --stat incl. working tree and untracked files, commit subjects)."""
        if base:
            stat = git(self.root, "diff", "--stat", base) or ""
            log = git(self.root, "log", "--format=%s", f"{base}..HEAD") or ""
        else:
            stat = git(self.root, "diff", "--stat") or ""
            log = ""
        untracked = git(self.root, "ls-files", "--others", "--exclude-standard") or ""
        managed = {str(p.relative_to(self.root)) for p in self.target_files()}

        def ours(path: str) -> bool:
            path = path.strip()
            return path.startswith(DIRNAME + "/") or path in managed

        stat_lines = [l for l in stat.splitlines()
                      if "|" not in l or not ours(l.split("|", 1)[0])]
        if len(stat_lines) == 1 and "changed" in stat_lines[0]:
            stat_lines = []                         # only the summary line was left
        extra = [f" {f} | new" for f in untracked.splitlines() if f and not ours(f)]
        return "\n".join([*stat_lines, *extra]).strip(), log

    # instruction files -------------------------------------------------------

    def target_files(self, override: Optional[list[str]] = None) -> list[Path]:
        names = override or self.config.get("files")
        if not names:
            names = [n for n in INSTRUCTION_FILES if (self.root / n).exists()] or ["AGENTS.md"]
        return [self.root / n for n in names]

    def contract(self) -> str:
        last = self.db.get_last_session(self.pid, ended_only=True)
        focus = (last or {}).get("handoff_doc") or ""
        # The health block is part of the managed block, so it comes out of the same budget.
        health = health_block(self.root, self.db.known_route_paths(self.pid))
        budget = self.config.get("max_prefix_tokens", DEFAULT_PREFIX_TOKENS) - len(health or "") // 4
        prefix = self.db.build_prefix(
            self.pid, repo_root=self.root, focus=focus, max_tokens=budget,
            stale_after=self.config.get("stale_after_sessions", STALE_AFTER_SESSIONS))
        prefix = re.sub(r"\n---\nContinue the work below\.\s*$", "", prefix).rstrip()
        if health:
            prefix = f"{prefix}\n\n{health}"
        return (
            f"{BEGIN}\n"
            f"{prefix}\n\n" + PROPOSAL_NOTE +
            f"{END}"
        )

    def write_contract(self, path: Path) -> str:
        block = self.contract()
        text = path.read_text() if path.exists() else ""
        marker = "<!-- contextstitch:begin"
        if marker in text and END in text[text.index(marker):]:
            start = text.index(marker)
            end = text.index(END, start) + len(END)
            path.write_text(text[:start] + block + text[end:])
            return "updated"
        if not text:
            path.write_text(block + "\n")
            return "created"
        path.write_text(text.rstrip("\n") + "\n\n" + block + "\n")
        return "appended to"

    # export ------------------------------------------------------------------

    def record_decision(self, subject: str, decision: str, why: str | None,
                        rejected: str | None, seq: int) -> str:
        """Append a decision the code cannot show to .contextstitch/decisions.md. Returns the
        quote the ledger entry cites: the line's "subject: decision" text."""
        path = self.root / DECISIONS_FILE
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Decisions\n\n_Written by `cs decide`. Commit this file._\n\n")
        line = f"- (session {seq}) {subject}: {decision}"
        if why:
            line += f" Why: {why}."
        if rejected:
            line += f" Rejected: {rejected}."
        with path.open("a") as fh:
            fh.write(line + "\n")
        return f"{subject}: {decision}"

    def export_state(self) -> Path:
        led = self.db.get_active_ledger(self.pid, max_entries=1000)
        opn = self.db.get_open_decisions(self.pid)
        last = self.db.get_last_session(self.pid, ended_only=True)
        lines = [f"# ContextStitch state — {self.project['name']}", "",
                 "_Generated by `cs`; read-only. The ledger of record is `ledger.jsonl` in this folder. Commit both._", ""]
        lines.append("## Ledger")
        if not led:
            lines.append("_(empty)_")
        by: dict[str, list] = {}
        for e in led:
            by.setdefault(e["entry_type"], []).append(e)
        for t, es in by.items():
            lines += ["", f"### {t.replace('_', ' ').title()}"]
            for e in es:
                flag = " **[settled]**" if e["settled"] else ""
                lines.append(f"- **{e['subject']}** / {e['predicate']}: {e['value']}{flag} "
                             f"(session {e['source_seq'] or '?'})")
        lines += ["", "## Open decisions"]
        lines += [f"- [{o['id']}] {o['question']}" for o in opn] or ["_(none)_"]
        lines += ["", "## Last handoff", (last or {}).get("handoff_doc") or "_(none yet)_", ""]
        self.state_path.write_text("\n".join(lines))
        self.save_ledger()
        return self.state_path

    # ledger file -------------------------------------------------------------

    def save_ledger(self) -> None:
        """Write ledger.jsonl from the database, only when its bytes would change, and record
        the hash so the next open does not read the file back in."""
        data = dump_records(self.db.export_records(self.pid)).encode("utf-8")
        if not (self.ledger_path.exists() and self.ledger_path.read_bytes() == data):
            self.ledger_path.write_bytes(data)
        self.db.set_meta("ledger_sha", hashlib.sha256(data).hexdigest())
        attrs = self.dir / ".gitattributes"
        if not attrs.exists():
            attrs.write_text("ledger.jsonl merge=union\n")

    def _keep_unsaved_ledger(self) -> None:
        """A database from before ledger.jsonl existed has never been written to a file. When
        such a database meets a ledger.jsonl that came in through git, the import would erase
        its entries for good, so they are saved beside it first."""
        if self.db.get_meta("ledger_sha") is not None:
            return
        local = self.db.export_records(self.pid)
        if not any(r["kind"] in ("entry", "proposal", "open") for r in local):
            return
        backup = self.dir / "ledger.before-import.jsonl"
        backup.write_text(dump_records(local), encoding="utf-8")
        print(f"note: this checkout had ledger entries that were never written to ledger.jsonl. "
              f"They are replaced by the committed ledger and saved in {backup}; "
              "add back the ones you need with `cs add`.", file=sys.stderr)

    def unmerged_files(self) -> set[str]:
        """Paths git lists as unmerged (a merge or rebase stopped on a conflict)."""
        out = git(self.root, "diff", "--name-only", "--diff-filter=U")
        return set(out.splitlines()) if out else set()

    def load_ledger(self) -> bool:
        """Rebuild the database from ledger.jsonl when the file is not the one last imported
        or saved (a pull, a checkout, a merge). Returns True when it was imported."""
        if not self.ledger_path.exists():
            return False
        data = self.ledger_path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest == self.db.get_meta("ledger_sha"):
            return False
        open_s = self.open_session()
        try:
            records = parse_records(data.decode("utf-8"))
            self._keep_unsaved_ledger()
            self.db.import_records(self.pid, records,
                                   keep_session=open_s["id"] if open_s else None)
        except ValueError as e:
            raise SystemExit(f"{self.ledger_path}: {e}. Fix the file, then run cs again.") from None
        self.db.set_meta("ledger_sha", digest)
        # An open session that the import ended or left in the file's numbering is not this
        # developer's session any more: open a new one. An open session that was kept gets
        # its new number written to session.json.
        count = max((r["sessions"] for r in records if r.get("kind") == "meta"), default=0)
        if open_s:
            row = self.db.get_session(open_s["id"])
            if row is None or row["ended_at"] is not None or row["seq"] <= count:
                row = self.db.start_session(self.pid, model=self.config.get("model"))
                open_s = {"id": row["id"], "seq": row["seq"], "base_commit": open_s.get("base_commit")}
                self.session_path.write_text(json.dumps(open_s, indent=2) + "\n")
            elif row["seq"] != open_s.get("seq"):
                open_s = {"id": open_s["id"], "seq": row["seq"], "base_commit": open_s.get("base_commit")}
                self.session_path.write_text(json.dumps(open_s, indent=2) + "\n")
        return True
