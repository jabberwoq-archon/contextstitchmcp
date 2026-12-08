"""
ContextStitch — SQLite persistence layer.

Usage:
    db = ContextDB("~/.contextstitch/cs.db")
    project = db.get_or_create_project("fablyos", "Fablyos")
    topic   = db.get_or_create_topic(project["id"], "auth", "Authentication")
    session = db.start_session(project["id"], topic["id"], model="claude-sonnet-4-6")
    db.add_ledger_entry(project["id"], "interface", "UserAuth",
                        "contract", "JWT, refresh token rotation, /auth/*",
                        source_session=session["id"], settled=True)
    db.end_session(session["id"], handoff_doc="...", summary="Implemented /auth/refresh")
"""

import json
import sqlite3
import os
import pathlib
from typing import Optional

from .evidence import DECISIONS_FILE, check_evidence, claim_terms, norm_key, norm_text

_SCHEMA = pathlib.Path(__file__).with_name("schema.sql").read_text()

SLIP_PRIOR_OBS = 30
STALE_AFTER_SESSIONS = 10
MAX_PINNED = 30
DEFAULT_PREFIX_TOKENS = 4000
TYPE_WEIGHT = {"invariant": 1.3, "convention": 1.2, "interface": 1.1,
               "resolved_decision": 1.1, "file_responsibility": 0.8}
SLIP_BASE_RATE = 0.10
SLIP_MIN, SLIP_MAX = 0.6, 1.8


def slip_weight(catches: int, observations: int) -> float:
    """Selection multiplier from an entry's catch history.

    1.0 with no history; rises toward 1.8 as the entry keeps catching conflicts;
    falls toward 0.6 when it is consulted often and never catches anything.
    """
    rate = (catches + SLIP_BASE_RATE * SLIP_PRIOR_OBS) / (observations + SLIP_PRIOR_OBS)
    return max(SLIP_MIN, min(SLIP_MAX, rate / SLIP_BASE_RATE))


def rank_entries(entries: list[dict], now_seq: int, focus: str = "") -> list[dict]:
    """Pinned entries first, then by score. Ties break on the normalised subject and predicate,
    never on the id, which changes when a ledger is imported."""
    terms = claim_terms(focus) if focus else set()

    def key(e: dict) -> tuple:
        return (norm_key(e["subject"]), norm_key(e["predicate"]))

    def score(e: dict) -> float:
        seq = e.get("source_seq") or 0
        recency = 0.5 + 0.5 * seq / now_seq if seq and now_seq else 1.0
        text = f"{e['subject']} {e['predicate']} {e['value']} {e.get('evidence_file') or ''}".lower()
        overlap = min(3, sum(1 for t in terms if t in text))
        return (TYPE_WEIGHT.get(e["entry_type"], 1.0) * recency * e["selection_weight"]
                * (1 + 0.5 * overlap))

    pinned = sorted((e for e in entries if e["pinned"]), key=key)
    rest = sorted((e for e in entries if not e["pinned"]), key=lambda e: (-score(e), key(e)))
    return pinned + rest


def _entry_line(e: dict, now_seq: int, stale_after: int) -> str:
    settled_flag = " [SETTLED — do not re-derive]" if e["settled"] else ""
    if e.get("evidence_file") == DECISIONS_FILE:
        settled_flag = " [SETTLED — decided by the developer]"
    if e["source_seq"]:
        ago = now_seq - e["source_seq"]
        stale = " — possibly stale" if ago >= stale_after else ""
        return (f"- **{e['subject']}** / {e['predicate']}: {e['value']}"
                f"{settled_flag}  _(session {e['source_seq']}, "
                f"{ago} session{'s' if ago != 1 else ''} ago{stale})_")
    return f"- **{e['subject']}** / {e['predicate']}: {e['value']}{settled_flag}"


LEDGER_VERSION = 1
MAX_LEDGER_SESSIONS = 100_000


def _entry_key(r) -> tuple:
    return (norm_key(r["subject"]), norm_key(r["predicate"]))


def dump_records(records: list[dict]) -> str:
    """One JSON object per line, keys sorted, non-ASCII kept as written."""
    return "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in records)


def _is_count(v, low: int = 0) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= low


def record_problem(r) -> str:  # noqa: C901
    """Why a ledger record cannot be imported, or "" when it can. The file is edited by
    git merges and by hand, so every field is checked before anything is written."""
    if not isinstance(r, dict):
        return "is not an object"
    kind = r.get("kind")

    def text(key: str, optional: bool = False) -> str:
        v = r.get(key)
        if optional and v is None:
            return ""
        ok = isinstance(v, str) and (optional or bool(v.strip()))
        return "" if ok else f'{kind} needs a text "{key}"'

    def session() -> str:
        v = r.get("session")
        return "" if v is None or _is_count(v, 1) else f'{kind} "session" must be a session number or null'

    if kind == "meta":
        v = r.get("version")
        if _is_count(v) and v > LEDGER_VERSION:
            return f"ledger version {v} was written by a newer cs; upgrade cs to read it"
        if not _is_count(v) or v != LEDGER_VERSION:
            return f'meta "version" must be {LEDGER_VERSION}'
        if not _is_count(r.get("sessions")) or r["sessions"] > MAX_LEDGER_SESSIONS:
            return f'meta "sessions" must be a number from 0 to {MAX_LEDGER_SESSIONS}'
        return ""
    if kind == "entry":
        checks = [text("type"), text("subject"), text("predicate"), text("value"),
                  text("evidence_file", True), text("evidence_quote", True), session()]
        for key in ("settled", "pinned"):
            if not isinstance(r.get(key, False), bool):
                checks.append(f'entry "{key}" must be true or false')
        for key in ("catches", "observations"):
            if not _is_count(r.get(key, 0)):
                checks.append(f'entry "{key}" must be a number, 0 or more')
        c = r.get("check")
        if c is not None and not (
                isinstance(c, dict)
                and all(isinstance(c.get(k), str) and c.get(k) for k in ("kind", "pattern", "files"))
                and (c.get("exclude") is None or isinstance(c["exclude"], str))):
            checks.append('entry "check" must be null or have text "kind", "pattern" and "files"')
        return next((w for w in checks if w), "")
    if kind == "proposal":
        checks = [text("type"), text("subject"), text("predicate"), text("value"),
                  text("evidence_file", True), text("evidence_quote", True), session()]
        return next((w for w in checks if w), "")
    if kind == "open":
        return text("question") or text("context", True) or session()
    if kind == "routes":
        paths = r.get("paths")
        ok = isinstance(paths, list) and all(isinstance(p, str) for p in paths)
        return "" if ok else 'routes "paths" must be a list of texts'
    if kind == "handoff":
        if not _is_count(r.get("session"), 1):
            return 'handoff "session" must be a session number'
        return text("text")
    return f"unknown kind {kind!r}"


def parse_records(text: str) -> list[dict]:
    """Inverse of dump_records. Raises ValueError naming the line for anything that is not a
    well-formed record. Splits on "\\n" only: str.splitlines would also break a line at
    U+2028, which ensure_ascii=False leaves unescaped inside a JSON string."""
    out: list[dict] = []
    for n, line in enumerate(text.lstrip("\ufeff").split("\n"), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            obj = None
        if not isinstance(obj, dict):
            marker = line.startswith(("<<<<<<<", "=======", ">>>>>>>", "|||||||"))
            raise ValueError(f"line {n} is not valid JSON"
                             + (" (an unresolved merge?)" if marker else ""))
        why = record_problem(obj)
        if why:
            raise ValueError(f"line {n}: {why}")
        out.append(obj)
    return out


def combine_records(records: list[dict]) -> dict:
    """Records as one consistent state. A ledger file that git merged with both sides kept
    (the union merge, or "accept both" in an editor) holds some kinds twice; they combine as
    follows. meta: the highest session count. Two entry lines for one subject and predicate
    that say the same thing: one entry with the higher counters, pinned or settled if either
    is, the rest from the line of the later session. Two that differ: ValueError, because
    only the developer can say which one holds. proposal: the last line for an entry. open:
    one per question. routes: all paths. handoff: two developers' handoffs for the same session
    number are both kept, one after the other."""
    for i, r in enumerate(records, 1):
        why = record_problem(r)
        if why:
            raise ValueError(f"record {i}: {why}")
    metas = [r for r in records if r["kind"] == "meta"]
    if not metas:
        raise ValueError("no meta line")
    entries: dict[tuple, dict] = {}
    proposals: dict[tuple, dict] = {}
    opens: dict[str, dict] = {}
    paths: set[str] = set()
    handoffs: dict[int, list[str]] = {}
    for r in records:
        if r["kind"] == "entry":
            key = _entry_key(r)
            have = entries.get(key)
            if have is None:
                entries[key] = dict(r)
                continue
            if have["type"] != r["type"] or norm_text(have["value"]) != norm_text(r["value"]):
                raise ValueError(
                    f'two lines record {have["subject"]} / {have["predicate"]} differently '
                    f'({have["type"]}: "{have["value"][:60]}" and {r["type"]}: "{r["value"][:60]}"); '
                    "keep one of them")
            newer, older = ((r, have) if (r.get("session") or 0) >= (have.get("session") or 0)
                            else (have, r))
            entries[key] = {
                **newer,
                "catches": max(have.get("catches", 0), r.get("catches", 0)),
                "observations": max(have.get("observations", 0), r.get("observations", 0)),
                "pinned": bool(have.get("pinned") or r.get("pinned")),
                "settled": bool(have.get("settled") or r.get("settled")),
                "check": newer.get("check") or older.get("check")}
        elif r["kind"] == "proposal":
            proposals[_entry_key(r)] = r
        elif r["kind"] == "open":
            opens.setdefault(norm_key(r["question"]), r)
        elif r["kind"] == "routes":
            paths |= set(r["paths"])
        elif r["kind"] == "handoff" and r["text"] not in handoffs.setdefault(r["session"], []):
            handoffs[r["session"]].append(r["text"])
    return {"sessions": max(r["sessions"] for r in metas),
            "entries": list(entries.values()), "proposals": list(proposals.values()),
            "opens": list(opens.values()), "paths": sorted(paths),
            "handoffs": [{"session": seq, "text": "\n\n".join(texts)}
                         for seq, texts in sorted(handoffs.items())]}


class ContextDB:
    def __init__(self, path: str = "~/.contextstitch/cs.db"):
        path = os.path.expanduser(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after a database was created (CREATE TABLE IF NOT EXISTS
        does not alter an existing table)."""
        have = {r["name"] for r in self._conn.execute("PRAGMA table_info(ledger_entries)")}
        for col in ("evidence_file", "evidence_quote",
                    "check_kind", "check_pattern", "check_glob", "check_exclude"):
            if col not in have:
                self._conn.execute(f"ALTER TABLE ledger_entries ADD COLUMN {col} TEXT")

    # ── Projects ────────────────────────────────────────────────────────────

    def get_or_create_project(self, slug: str, name: str,
                               repo_path: Optional[str] = None) -> dict:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE slug = ?", (slug,)
        ).fetchone()
        if row:
            return dict(row)
        self._conn.execute(
            "INSERT INTO projects (slug, name, repo_path) VALUES (?, ?, ?)",
            (slug, name, repo_path)
        )
        self._conn.commit()
        return dict(self._conn.execute(
            "SELECT * FROM projects WHERE slug = ?", (slug,)
        ).fetchone())

    def list_projects(self, include_archived: bool = False) -> list[dict]:
        q = "SELECT * FROM projects"
        if not include_archived:
            q += " WHERE archived = 0"
        q += " ORDER BY updated_at DESC"
        return [dict(r) for r in self._conn.execute(q).fetchall()]

    # ── Topics ───────────────────────────────────────────────────────────────

    def get_or_create_topic(self, project_id: int, slug: str,
                             name: str, description: Optional[str] = None) -> dict:
        row = self._conn.execute(
            "SELECT * FROM topics WHERE project_id = ? AND slug = ?",
            (project_id, slug)
        ).fetchone()
        if row:
            return dict(row)
        self._conn.execute(
            "INSERT INTO topics (project_id, slug, name, description) VALUES (?,?,?,?)",
            (project_id, slug, name, description)
        )
        self._conn.commit()
        return dict(self._conn.execute(
            "SELECT * FROM topics WHERE project_id = ? AND slug = ?",
            (project_id, slug)
        ).fetchone())

    def list_topics(self, project_id: int,
                    include_archived: bool = False) -> list[dict]:
        q = "SELECT * FROM topics WHERE project_id = ?"
        args: list = [project_id]
        if not include_archived:
            q += " AND archived = 0"
        q += " ORDER BY updated_at DESC"
        return [dict(r) for r in self._conn.execute(q, args).fetchall()]

    # ── Sessions ─────────────────────────────────────────────────────────────

    def start_session(self, project_id: int,
                      topic_id: Optional[int] = None,
                      model: Optional[str] = None) -> dict:
        # next seq for this project
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM sessions "
            "WHERE project_id = ? AND seq > 0",
            (project_id,)
        ).fetchone()
        seq = row["next_seq"]
        self._conn.execute(
            "INSERT INTO sessions (project_id, topic_id, seq, model) VALUES (?,?,?,?)",
            (project_id, topic_id, seq, model)
        )
        self._conn.commit()
        return dict(self._conn.execute(
            "SELECT * FROM sessions WHERE project_id = ? AND seq = ?",
            (project_id, seq)
        ).fetchone())

    def end_session(self, session_id: int,
                    handoff_doc: Optional[str] = None,
                    summary: Optional[str] = None) -> None:
        self._conn.execute(
            "UPDATE sessions SET ended_at = unixepoch(), handoff_doc = ?, summary = ? WHERE id = ?",
            (handoff_doc, summary, session_id)
        )
        self._conn.commit()

    def get_session(self, session_id: int) -> Optional[dict]:
        row = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    def get_meta(self, key: str) -> Optional[str]:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        self._conn.commit()

    def get_last_session(self, project_id: int,
                         topic_id: Optional[int] = None,
                         ended_only: bool = False) -> Optional[dict]:
        ended = " AND ended_at IS NOT NULL" if ended_only else ""
        if topic_id is not None:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE project_id = ? AND topic_id = ? AND seq > 0" + ended +
                " ORDER BY seq DESC LIMIT 1",
                (project_id, topic_id)
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE project_id = ? AND seq > 0" + ended +
                " ORDER BY seq DESC LIMIT 1",
                (project_id,)
            ).fetchone()
        return dict(row) if row else None

    def current_seq(self, project_id: int) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS s FROM sessions WHERE project_id = ? AND seq > 0",
            (project_id,)
        ).fetchone()
        return row["s"]

    # ── Ledger ────────────────────────────────────────────────────────────────

    def add_ledger_entry(self,
                         project_id: int,
                         entry_type: str,
                         subject: str,
                         predicate: str,
                         value: str,
                         topic_id: Optional[int] = None,
                         source_session: Optional[int] = None,
                         pinned: bool = False,
                         settled: bool = False,
                         evidence_file: Optional[str] = None,
                         evidence_quote: Optional[str] = None,
                         check: Optional[dict] = None, *, commit=True) -> dict:
        """Add a verified ledger entry. Supersedes any active entry with the
        same (project_id, topic_id, subject, predicate) pair. The cited file and
        quote are stored so the entry can be re-checked later (stale_entries)."""
        # Find the existing active entry for this subject+predicate. Keys are compared in
        # normalised form, so "User Auth" and "user_auth" name the same subject.
        target = (norm_key(subject), norm_key(predicate))
        existing = next((r for r in self._conn.execute(
            "SELECT id, subject, predicate, pinned, value, check_kind, check_pattern, "
            "check_glob, check_exclude FROM ledger_entries "
            "WHERE project_id = ? AND topic_id IS ? AND superseded_by IS NULL",
            (project_id, topic_id)).fetchall()
            if (norm_key(r["subject"]), norm_key(r["predicate"])) == target), None)
        # A pin belongs to the subject, not to one row: the replacement stays pinned.
        pinned = pinned or bool(existing and existing["pinned"])
        # So does a check, as long as the entry still says the same thing (a fresh quote for
        # the same value). A changed value needs a check of its own.
        if (check is None and existing and existing["check_kind"]
                and norm_text(existing["value"]) == norm_text(value)):
            check = {"kind": existing["check_kind"], "pattern": existing["check_pattern"],
                     "files": existing["check_glob"], "exclude": existing["check_exclude"]}

        self._conn.execute(
            "INSERT INTO ledger_entries "
            "(project_id, topic_id, entry_type, subject, predicate, value, "
            " pinned, settled, source_session, evidence_file, evidence_quote, "
            " check_kind, check_pattern, check_glob, check_exclude) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (project_id, topic_id, entry_type, subject, predicate, value,
             int(pinned), int(settled), source_session, evidence_file, evidence_quote,
             (check or {}).get("kind"), (check or {}).get("pattern"),
             (check or {}).get("files"), (check or {}).get("exclude"))
        )
        new_id = self._conn.execute("SELECT last_insert_rowid()").fetchone()[0]

        if existing:
            self._conn.execute(
                "UPDATE ledger_entries SET superseded_by = ? WHERE id = ?",
                (new_id, existing["id"])
            )

        # touch project updated_at
        self._conn.execute(
            "UPDATE projects SET updated_at = unixepoch() WHERE id = ?",
            (project_id,)
        )
        if commit:
            self._conn.commit()
        return dict(self._conn.execute(
            "SELECT * FROM ledger_entries WHERE id = ?", (new_id,)
        ).fetchone())

    def get_active_ledger(self, project_id: int,
                          topic_id: Optional[int] = None,
                          max_entries: int = 150) -> list[dict]:
        """Return active (non-superseded) ledger entries for the project,
        optionally filtered by topic. Sorted by: pinned desc, selection_weight desc."""
        args: list = [project_id]
        topic_clause = "AND topic_id IS NULL" if topic_id is None else "AND (topic_id IS NULL OR topic_id = ?)"
        if topic_id is not None:
            args.append(topic_id)
        rows = self._conn.execute(
            f"SELECT * FROM v_active_ledger "
            f"WHERE project_id = ? {topic_clause} "
            f"ORDER BY pinned DESC, settled DESC, selection_weight DESC "
            f"LIMIT ?",
            args + [max_entries]
        ).fetchall()
        return [dict(r) for r in rows]

    def stale_entries(self, project_id: int, repo_root) -> list[dict]:
        """Active entries that cited evidence which the repository no longer contains.
        Each returned dict has an extra `stale_reason` key. Entries without a cited
        file and quote are not checked."""
        stale = []
        for e in self.get_active_ledger(project_id, max_entries=-1):
            if not e.get("evidence_file") or not e.get("evidence_quote"):
                continue
            ok, why = check_evidence(pathlib.Path(repo_root),
                                     {"file": e["evidence_file"], "contains": e["evidence_quote"]})
            if not ok:
                stale.append({**e, "stale_reason": why})
        return stale

    # ── Proposals (held changes to protected settled entries) ───────────────

    def add_proposal(self, project_id: int, entry_id: int, entry_type: str, subject: str,
                     predicate: str, value: str, evidence_file: Optional[str],
                     evidence_quote: Optional[str], source_session: Optional[int]) -> int:
        """Hold a change to a settled entry. A pending proposal for the same entry is updated."""
        row = self._conn.execute(
            "SELECT id FROM proposals WHERE entry_id = ? AND status = 'pending'", (entry_id,)
        ).fetchone()
        if row:
            self._conn.execute(
                "UPDATE proposals SET entry_type = ?, subject = ?, predicate = ?, value = ?, "
                "evidence_file = ?, evidence_quote = ?, source_session = ? WHERE id = ?",
                (entry_type, subject, predicate, value, evidence_file, evidence_quote,
                 source_session, row["id"]))
            self._conn.commit()
            return row["id"]
        cur = self._conn.execute(
            "INSERT INTO proposals (project_id, entry_id, entry_type, subject, predicate, value, "
            "evidence_file, evidence_quote, source_session) VALUES (?,?,?,?,?,?,?,?,?)",
            (project_id, entry_id, entry_type, subject, predicate, value,
             evidence_file, evidence_quote, source_session))
        self._conn.commit()
        return cur.lastrowid

    def pending_proposals(self, project_id: int) -> list[dict]:
        """Pending proposals, oldest first. Each row carries the original entry's value
        (current_value), its cited evidence (entry_evidence_file / entry_evidence_quote) and
        the seq of the session that proposed the change (source_seq)."""
        rows = self._conn.execute(
            "SELECT pr.*, le.value AS current_value, le.evidence_file AS entry_evidence_file, "
            "       le.evidence_quote AS entry_evidence_quote, s.seq AS source_seq "
            "FROM proposals pr "
            "JOIN ledger_entries le ON le.id = pr.entry_id "
            "LEFT JOIN sessions s ON s.id = pr.source_session "
            "WHERE pr.project_id = ? AND pr.status = 'pending' ORDER BY pr.id",
            (project_id,)).fetchall()
        return [dict(r) for r in rows]

    def check_violation_is_new(self, entry_id: int, session_id: int) -> bool:
        """False when the session before this one already logged this entry's check as
        violated: the same unfixed violation is one catch, not one per session."""
        row = self._conn.execute(
            "SELECT 1 FROM verification_log v "
            "JOIN sessions s ON s.id = v.session_id "
            "JOIN sessions cur ON cur.id = ? "
            "WHERE s.project_id = cur.project_id AND s.seq = cur.seq - 1 AND "
            "((v.entry_id = ? AND v.reason LIKE 'check violated:%') OR v.reason LIKE ?) LIMIT 1",
            (session_id, entry_id, f"check still violated (entry {entry_id}):%")).fetchone()
        return row is None

    def set_pinned(self, entry_id: int, pinned: bool) -> None:
        """Pin or unpin an entry. A pinned entry is always shown in the prefix. At most
        MAX_PINNED active entries may be pinned."""
        row = self._conn.execute(
            "SELECT project_id, pinned, superseded_by FROM ledger_entries WHERE id = ?",
            (entry_id,)).fetchone()
        if row is None:
            raise ValueError(f"no ledger entry {entry_id}")
        if pinned and row["superseded_by"]:
            raise ValueError(f"entry {entry_id} was replaced by entry {row['superseded_by']}; pin that one")
        if pinned and not row["pinned"]:
            count = self._conn.execute(
                "SELECT COUNT(*) FROM v_active_ledger WHERE project_id = ? AND pinned = 1",
                (row["project_id"],)).fetchone()[0]
            if count >= MAX_PINNED:
                raise ValueError(f"at most {MAX_PINNED} pinned entries")
        self._conn.execute("UPDATE ledger_entries SET pinned = ? WHERE id = ?", (int(pinned), entry_id))
        self._conn.commit()

    def get_proposal(self, proposal_id: int) -> Optional[dict]:
        row = self._conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        return dict(row) if row else None

    def set_proposal_status(self, proposal_id: int, status: str) -> None:
        self._conn.execute("UPDATE proposals SET status = ? WHERE id = ?", (status, proposal_id))
        self._conn.commit()

    def get_open_decisions(self, project_id: int,
                           topic_id: Optional[int] = None) -> list[dict]:
        args: list = [project_id]
        topic_clause = "" if topic_id is None else "AND (od.topic_id IS NULL OR od.topic_id = ?)"
        if topic_id is not None:
            args.append(topic_id)
        rows = self._conn.execute(
            f"SELECT * FROM v_open_decisions WHERE project_id = ? {topic_clause} "
            f"ORDER BY created_at DESC",
            args
        ).fetchall()
        return [dict(r) for r in rows]

    def add_open_decision(self, project_id: int, question: str,
                          context: Optional[str] = None,
                          topic_id: Optional[int] = None,
                          raised_session: Optional[int] = None) -> int:
        # The same question recorded again (any capitals or punctuation) is one decision.
        key = norm_key(question)
        for row in self._conn.execute(
                "SELECT id, question FROM open_decisions WHERE project_id = ? "
                "AND resolved_at IS NULL AND topic_id IS ?", (project_id, topic_id)).fetchall():
            if norm_key(row["question"]) == key:
                return row["id"]
        cur = self._conn.execute(
            "INSERT INTO open_decisions (project_id, topic_id, question, context, raised_session) "
            "VALUES (?,?,?,?,?)",
            (project_id, topic_id, question, context, raised_session)
        )
        self._conn.commit()
        return cur.lastrowid

    def resolve_open_decision(self, decision_id: int, resolution: str,
                              promoted_entry_id: Optional[int] = None) -> None:
        self._conn.execute(
            "UPDATE open_decisions SET resolved_at = unixepoch(), resolution = ?, "
            "promoted_entry_id = ? WHERE id = ?",
            (resolution, promoted_entry_id, decision_id)
        )
        self._conn.commit()

    # ── Verification log ──────────────────────────────────────────────────────

    def log_verification(self, session_id: int, claim_text: str,
                         check_type: str, result: str,
                         entry_id: Optional[int] = None,
                         evidence: Optional[str] = None,
                         reason: Optional[str] = None) -> None:
        self._conn.execute(
            "INSERT INTO verification_log "
            "(session_id, entry_id, check_type, claim_text, evidence, result, reason) "
            "VALUES (?,?,?,?,?,?,?)",
            (session_id, entry_id, check_type, claim_text, evidence, result, reason)
        )
        # Slip-learning (white paper principle 6). An entry is *observed* each time
        # a check consults it; it *catches* when the check fails because the claim
        # conflicts with it. Weight = smoothed catch rate relative to a baseline
        # rate, with a prior of 30 observations, clamped to 0.6–1.8.
        if entry_id:
            caught = 1 if result == "fail" else 0
            row = self._conn.execute(
                "SELECT catch_count, observation_count FROM ledger_entries WHERE id = ?",
                (entry_id,)
            ).fetchone()
            if row:
                catches = row["catch_count"] + caught
                obs = row["observation_count"] + 1
                weight = slip_weight(catches, obs)
                self._conn.execute(
                    "UPDATE ledger_entries SET catch_count = ?, observation_count = ?, "
                    "selection_weight = ? WHERE id = ?",
                    (catches, obs, weight, entry_id)
                )
        self._conn.commit()

    # ── Token usage & budget ──────────────────────────────────────────────────

    # Approximate cost per million tokens for common models (USD).
    # Override at runtime by passing cost_usd directly to record_usage().
    _MODEL_COST_PER_1M: dict[str, tuple[float, float]] = {
        # (input $/1M, output $/1M)
        "claude-sonnet-4-6":          (3.00,  15.00),
        "claude-sonnet-5-5":          (3.00,  15.00),
        "claude-opus-5-5":           (15.00,  75.00),
        "claude-haiku-5-5":           (0.80,   4.00),
        "claude-haiku-3-5":           (0.80,   4.00),
        # Mistral list prices (third-party trackers, Nov 2026 — verify on mistral.ai/pricing)
        "codestral-latest":           (0.30,   0.90),
        "devstral-latest":            (0.40,   2.00),   # Devstral 2
        "devstral-medium-latest":     (0.40,   2.00),
        "mistral-large-latest":       (0.50,   1.50),   # Mistral Large 3
        "mistral-large-2512":         (0.50,   1.50),
        "mistral-large-4-0":          (0.70,   2.10),
        "mistral-large-4":            (0.70,   2.10),
        "devstral-2512":              (0.40,   2.00),
        "devstral-medium-2512":       (0.40,   2.00),
        "mistral-medium-3-5":         (1.50,   7.50),   # what devstral-latest resolves to (Nov 2026)
        "mistral-medium-latest":      (1.50,   7.50),
        # OpenRouter fallbacks (runs use OpenRouter-reported cost when available)
        # Fallback only (reported cost is used when available). DeepInfra, the pinned
        # grader provider, charges ~3x the cheapest OpenRouter route (0.435/0.87).
        "deepseek-v4-pro":            (1.30,   2.60),
        "deepseek-v4-flash":          (0.14,   0.28),
        "deepseek-v4.1-flash":        (0.15,   0.60),
        "glm-5.3-flash":              (0.09,   0.30),
        "gpt-4o":                     (2.50,  10.00),
        "gpt-4o-mini":                (0.15,   0.60),
        "gemini-1.5-pro":             (1.25,   5.00),
        "gemini-2.0-flash":           (0.10,   0.40),
    }

    def _estimate_cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        """Estimate cost in USD. Falls back to $1/$3 per 1M if model unknown."""
        rates = self._MODEL_COST_PER_1M.get(model, (1.00, 3.00))
        return (input_tokens * rates[0] + output_tokens * rates[1]) / 1_000_000

    def record_usage(self, session_id: int, model: str,
                     input_tokens: int, output_tokens: int,
                     cost_usd: Optional[float] = None) -> dict:
        """Record token usage for a session. If cost_usd is None, it is
        estimated from the model's known rate table."""
        if cost_usd is None:
            cost_usd = self._estimate_cost(model, input_tokens, output_tokens)

        # get project_id from session
        row = self._conn.execute(
            "SELECT project_id FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if not row:
            raise ValueError(f"Session {session_id} not found")
        project_id = row["project_id"]

        self._conn.execute(
            "INSERT INTO token_usage "
            "(session_id, project_id, model, input_tokens, output_tokens, cost_usd) "
            "VALUES (?,?,?,?,?,?)",
            (session_id, project_id, model, input_tokens, output_tokens, cost_usd)
        )
        self._conn.commit()
        return {
            "session_id": session_id,
            "project_id": project_id,
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
        }

    def get_budget_status(self, project_id: Optional[int] = None) -> list[dict]:
        """Return budget status rows from v_budget_status.
        If project_id is given, return single-element list; else return all."""
        if project_id is not None:
            rows = self._conn.execute(
                "SELECT * FROM v_budget_status WHERE project_id = ?", (project_id,)
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM v_budget_status ORDER BY project_name"
            ).fetchall()
        return [dict(r) for r in rows]

    def set_project_budget(self, project_id: int,
                           monthly_budget_usd: float = 0.0,
                           warn_usd: float = 0.0,
                           crit_usd: float = 0.0,
                           warn_days: int = 0) -> dict:
        """Upsert budget thresholds for a project.
        monthly_budget_usd=0 means unlimited (Fablyos: no cap set)."""
        self._conn.execute(
            "INSERT INTO project_budget "
            "  (project_id, monthly_budget_usd, warn_usd, crit_usd, warn_days, updated_at) "
            "VALUES (?,?,?,?,?, unixepoch()) "
            "ON CONFLICT(project_id) DO UPDATE SET "
            "  monthly_budget_usd = excluded.monthly_budget_usd, "
            "  warn_usd  = excluded.warn_usd, "
            "  crit_usd  = excluded.crit_usd, "
            "  warn_days = excluded.warn_days, "
            "  updated_at = unixepoch()",
            (project_id, monthly_budget_usd, warn_usd, crit_usd, warn_days)
        )
        self._conn.commit()
        return self.get_budget_status(project_id)[0] if \
            self.get_budget_status(project_id) else {}

    def get_spend_history(self, project_id: int,
                          days: int = 30) -> list[dict]:
        """Return daily spend rows for the last N days."""
        rows = self._conn.execute(
            "SELECT date(recorded_at, 'unixepoch') AS day, "
            "       SUM(input_tokens)  AS input_tokens, "
            "       SUM(output_tokens) AS output_tokens, "
            "       SUM(cost_usd)      AS cost_usd, "
            "       GROUP_CONCAT(DISTINCT model) AS models "
            "FROM token_usage "
            "WHERE project_id = ? "
            "  AND recorded_at >= unixepoch('now', ? || ' days') "
            "GROUP BY day "
            "ORDER BY day DESC",
            (project_id, f"-{days}")
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Benchmark instrumentation ─────────────────────────────────────────────

    def log_event(self, session_id: int, arm: str, event_type: str,
                  payload: dict) -> int:
        """Insert a session_events row. Returns the new row id.

        arm        : 'treatment' | 'control'
        event_type : 'tool_call' | 'msg_classify' | 'summary_audit'
        payload    : dict — serialised to JSON automatically.
        """
        import json as _json
        row = self._conn.execute(
            "SELECT project_id FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if not row:
            raise ValueError(f"Session {session_id} not found")
        project_id = row["project_id"]
        cur = self._conn.execute(
            "INSERT INTO session_events "
            "(session_id, project_id, arm, event_type, payload) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, project_id, arm, event_type, _json.dumps(payload))
        )
        self._conn.commit()
        return cur.lastrowid

    def get_events(self, session_id: int,
                   event_type: Optional[str] = None) -> list[dict]:
        """Retrieve session_events rows; optionally filter by event_type."""
        import json as _json
        args: list = [session_id]
        q = "SELECT * FROM session_events WHERE session_id = ?"
        if event_type:
            q += " AND event_type = ?"
            args.append(event_type)
        q += " ORDER BY recorded_at"
        rows = self._conn.execute(q, args).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = _json.loads(d["payload"])
            except Exception:
                pass
            result.append(d)
        return result

    # ── Route snapshots (missing-route alarm) ────────────────────────────────

    def save_route_snapshot(self, project_id: int, session_id: Optional[int], paths) -> None:
        import json as _json
        self._conn.execute(
            "INSERT INTO route_snapshots (project_id, session_id, paths) VALUES (?,?,?)",
            (project_id, session_id, _json.dumps(sorted(set(paths)))))
        self._conn.commit()

    def known_route_paths(self, project_id: int) -> set[str]:
        """Route paths recorded at the end of any session of the project, except those
        the developer has since declared removed on purpose (forget_route)."""
        import json as _json
        forgotten: dict[str, int] = {}
        for r in self._conn.execute(
                "SELECT path, MAX(after_snapshot_id) AS upto FROM route_removals "
                "WHERE project_id = ? GROUP BY path", (project_id,)).fetchall():
            forgotten[r["path"]] = r["upto"]
        out: set[str] = set()
        for r in self._conn.execute(
                "SELECT id, paths FROM route_snapshots WHERE project_id = ?", (project_id,)).fetchall():
            out |= {p for p in _json.loads(r["paths"]) if r["id"] > forgotten.get(p, 0)}
        return out

    def forget_route(self, project_id: int, path: str) -> None:
        """Record that `path` was removed on purpose: snapshots taken so far stop
        counting for it. A later snapshot that contains it makes it known again."""
        row = self._conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS m FROM route_snapshots WHERE project_id = ?",
            (project_id,)).fetchone()
        self._conn.execute(
            "INSERT INTO route_removals (project_id, path, after_snapshot_id) VALUES (?,?,?)",
            (project_id, path, row["m"]))
        self._conn.commit()

    # ── Ledger file: export and import ────────────────────────────────────────

    def export_records(self, project_id: int) -> list[dict]:
        """The project's state as records, in the order the ledger file is written."""
        last = self.get_last_session(project_id, ended_only=True)
        n = last["seq"] if last else 0
        records: list[dict] = [{"kind": "meta", "version": LEDGER_VERSION, "sessions": n}]

        def seq_or_none(v):
            # Only sessions the file counts (1..n). A session still in progress has no number
            # another checkout could attach to, so its entries carry null until it ends;
            # that keeps export -> import -> export identical for a file committed mid-session.
            return v if v and 0 < v <= n else None

        entries = []
        for row in self._conn.execute(
                "SELECT * FROM v_active_ledger WHERE project_id = ?", (project_id,)).fetchall():
            e = dict(row)
            check = None
            if e["check_kind"]:
                check = {"kind": e["check_kind"], "pattern": e["check_pattern"],
                         "files": e["check_glob"], "exclude": e["check_exclude"]}
            entries.append({
                "kind": "entry", "type": e["entry_type"], "subject": e["subject"],
                "predicate": e["predicate"], "value": e["value"],
                "settled": bool(e["settled"]), "pinned": bool(e["pinned"]),
                "session": seq_or_none(e["source_seq"]),
                "evidence_file": e["evidence_file"], "evidence_quote": e["evidence_quote"],
                "catches": e["catch_count"], "observations": e["observation_count"],
                "check": check})
        entries.sort(key=lambda r: (r["type"], norm_key(r["subject"]), norm_key(r["predicate"])))
        records += entries

        proposals = [{"kind": "proposal", "type": p["entry_type"], "subject": p["subject"],
                      "predicate": p["predicate"], "value": p["value"],
                      "evidence_file": p["evidence_file"], "evidence_quote": p["evidence_quote"],
                      "session": seq_or_none(p["source_seq"])}
                     for p in self.pending_proposals(project_id)]
        proposals.sort(key=lambda r: (norm_key(r["subject"]), norm_key(r["predicate"])))
        records += proposals

        open_rows = self._conn.execute(
            "SELECT od.question, od.context, s.seq AS session FROM open_decisions od "
            "LEFT JOIN sessions s ON s.id = od.raised_session "
            "WHERE od.project_id = ? AND od.resolved_at IS NULL", (project_id,)).fetchall()
        records += sorted(
            ({"kind": "open", "question": r["question"], "context": r["context"],
              "session": seq_or_none(r["session"])} for r in open_rows),
            key=lambda r: r["question"])

        records.append({"kind": "routes", "paths": sorted(self.known_route_paths(project_id))})
        if last and last.get("handoff_doc"):
            records.append({"kind": "handoff", "session": last["seq"], "text": last["handoff_doc"]})
        return records

    def import_records(self, project_id: int, records: list[dict],  # noqa: C901
                       keep_session: Optional[int] = None) -> None:
        """Replace this project's state with the records, in one transaction. Raises ValueError
        before anything is written when a record is malformed or two entry lines contradict
        each other (see combine_records). Sessions after the file's session count are detached
        (negative seq), not deleted: their verification log stays. An entry, open decision or
        proposal that is still in the file keeps its id, so ids printed by `cs ledger` stay
        valid and the verification log keeps pointing at the entry it checked.

        keep_session: the open session of this checkout. When it is still open, it is kept
        and renumbered to the file's count plus one, and what it recorded (entries, held
        changes, open decisions added with no session number) stays attached to it."""
        state = combine_records(records)
        n = state["sessions"]

        self._conn.commit()
        self._conn.execute("BEGIN")
        try:
            # ids to keep: the active entry, pending proposal and open decision per key
            old_entry: dict[tuple, int] = {}
            for r in self._conn.execute(
                    "SELECT id, subject, predicate FROM ledger_entries "
                    "WHERE project_id = ? AND superseded_by IS NULL ORDER BY id",
                    (project_id,)).fetchall():
                old_entry.setdefault(_entry_key(r), r["id"])
            old_proposal: dict[tuple, int] = {
                _entry_key(r): r["id"] for r in self._conn.execute(
                    "SELECT id, subject, predicate FROM proposals "
                    "WHERE project_id = ? AND status = 'pending' ORDER BY id",
                    (project_id,)).fetchall()}
            old_open: dict[str, int] = {}
            for r in self._conn.execute(
                    "SELECT id, question FROM open_decisions "
                    "WHERE project_id = ? AND resolved_at IS NULL ORDER BY id",
                    (project_id,)).fetchall():
                old_open.setdefault(norm_key(r["question"]), r["id"])
            # deleting an entry clears verification_log.entry_id; remembered here, restored below
            logged = self._conn.execute(
                "SELECT v.id, v.entry_id FROM verification_log v "
                "JOIN ledger_entries le ON le.id = v.entry_id WHERE le.project_id = ?",
                (project_id,)).fetchall()

            keep = None
            mine_entries: set = set()
            mine_open: set = set()
            mine_proposals: set = set()
            if keep_session is not None:
                row = self._conn.execute(
                    "SELECT id FROM sessions WHERE id = ? AND project_id = ? AND ended_at IS NULL",
                    (keep_session, project_id)).fetchone()
                keep = row["id"] if row else None
            if keep is not None:
                mine_entries = {(_entry_key(r), norm_text(r["value"])) for r in self._conn.execute(
                    "SELECT subject, predicate, value FROM ledger_entries "
                    "WHERE project_id = ? AND superseded_by IS NULL AND source_session = ?",
                    (project_id, keep)).fetchall()}
                mine_open = {norm_key(r["question"]) for r in self._conn.execute(
                    "SELECT question FROM open_decisions "
                    "WHERE project_id = ? AND resolved_at IS NULL AND raised_session = ?",
                    (project_id, keep)).fetchall()}
                mine_proposals = {_entry_key(r) for r in self._conn.execute(
                    "SELECT subject, predicate FROM proposals "
                    "WHERE project_id = ? AND status = 'pending' AND source_session = ?",
                    (project_id, keep)).fetchall()}

            for table in ("proposals", "open_decisions", "ledger_entries",
                          "route_snapshots", "route_removals"):
                self._conn.execute(f"DELETE FROM {table} WHERE project_id = ?", (project_id,))
            # the open session leaves the numbering first, so the loop below cannot reuse its row
            if keep is not None:
                self._conn.execute("UPDATE sessions SET seq = -id WHERE id = ?", (keep,))
            self._conn.execute(
                "UPDATE sessions SET seq = -id WHERE project_id = ? AND seq > ?", (project_id, n))

            seq_ids: dict[int, int] = {}
            for seq in range(1, n + 1):
                row = self._conn.execute(
                    "SELECT id, ended_at FROM sessions WHERE project_id = ? AND seq = ?",
                    (project_id, seq)).fetchone()
                if row is None:
                    cur = self._conn.execute(
                        "INSERT INTO sessions (project_id, seq, ended_at, summary) "
                        "VALUES (?, ?, unixepoch(), 'imported')", (project_id, seq))
                    seq_ids[seq] = cur.lastrowid
                else:
                    seq_ids[seq] = row["id"]
                    if row["ended_at"] is None:
                        self._conn.execute(
                            "UPDATE sessions SET ended_at = unixepoch() WHERE id = ?", (row["id"],))

            def owner(record: dict, claimed: bool):
                # a record with no session number that this checkout recorded belongs to keep
                if keep is not None and claimed and record.get("session") is None:
                    return keep
                return seq_ids.get(record.get("session"))

            entry_ids: dict[tuple, int] = {}
            for r in state["entries"]:
                c = r.get("check") or {}
                catches = r.get("catches", 0)
                observations = r.get("observations", 0)
                cur = self._conn.execute(
                    "INSERT INTO ledger_entries (id, project_id, entry_type, subject, predicate, "
                    "value, pinned, settled, source_session, catch_count, observation_count, "
                    "selection_weight, evidence_file, evidence_quote, "
                    "check_kind, check_pattern, check_glob, check_exclude) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (old_entry.get(_entry_key(r)), project_id, r["type"], r["subject"],
                     r["predicate"], r["value"],
                     int(bool(r.get("pinned"))), int(bool(r.get("settled"))),
                     owner(r, (_entry_key(r), norm_text(r["value"])) in mine_entries),
                     catches, observations, slip_weight(catches, observations),
                     r.get("evidence_file"), r.get("evidence_quote"),
                     c.get("kind"), c.get("pattern"), c.get("files"), c.get("exclude")))
                entry_ids[_entry_key(r)] = cur.lastrowid

            for r in state["proposals"]:
                eid = entry_ids.get(_entry_key(r))
                if eid is None:
                    continue
                self._conn.execute(
                    "INSERT INTO proposals (id, project_id, entry_id, entry_type, subject, "
                    "predicate, value, evidence_file, evidence_quote, source_session, status) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,'pending')",
                    (old_proposal.get(_entry_key(r)), project_id, eid, r["type"], r["subject"],
                     r["predicate"], r["value"], r.get("evidence_file"), r.get("evidence_quote"),
                     owner(r, _entry_key(r) in mine_proposals)))

            for r in state["opens"]:
                self._conn.execute(
                    "INSERT INTO open_decisions (id, project_id, question, context, raised_session) "
                    "VALUES (?,?,?,?,?)",
                    (old_open.get(norm_key(r["question"])), project_id, r["question"],
                     r.get("context"), owner(r, norm_key(r["question"]) in mine_open)))

            if state["paths"]:
                self._conn.execute(
                    "INSERT INTO route_snapshots (project_id, session_id, paths) VALUES (?,?,?)",
                    (project_id, seq_ids.get(n), json.dumps(state["paths"])))

            for r in state["handoffs"]:
                sid = seq_ids.get(r["session"])
                if sid is not None:
                    self._conn.execute(
                        "UPDATE sessions SET handoff_doc = ? WHERE id = ?", (r["text"], sid))

            if keep is not None:
                # the file's count is the last number it knows; the open session follows it
                self._conn.execute("UPDATE sessions SET seq = ? WHERE id = ?", (n + 1, keep))

            kept = set(entry_ids.values())
            self._conn.executemany(
                "UPDATE verification_log SET entry_id = ? WHERE id = ?",
                [(r["entry_id"], r["id"]) for r in logged if r["entry_id"] in kept])
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    # ── Prefix generation ─────────────────────────────────────────────────────

    def build_prefix(self, project_id: int,  # noqa: C901
                     topic_id: Optional[int] = None, repo_root=None, focus: str = "",
                     max_tokens: int = DEFAULT_PREFIX_TOKENS,
                     stale_after: int = STALE_AFTER_SESSIONS, *, stale_check=None) -> str:
        """Build the re-entry contract prefix for a new session.
        Returns a markdown string ready for injection. The state ledger is ranked and cut to
        fit max_tokens (about four characters per token); pinned entries are always shown."""
        project = self._conn.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        topic = None
        if topic_id:
            topic = self._conn.execute(
                "SELECT * FROM topics WHERE id = ?", (topic_id,)
            ).fetchone()

        # An entry with a held change is listed only under ## Contested.
        pending = self.pending_proposals(project_id)
        held = {pr["entry_id"] for pr in pending}
        ledger = [e for e in self.get_active_ledger(project_id, topic_id, max_entries=-1)
                  if e["id"] not in held]
        broken: list[dict] = []
        if repo_root is not None:
            check = stale_check or self.stale_entries
            broken = [b for b in check(project_id, repo_root) if b["id"] not in held]
            broken_ids = {b["id"] for b in broken}
            ledger = [e for e in ledger if e["id"] not in broken_ids]
        # Newest first by (created_at, id): ids break ties within the same second.
        open_dec = sorted(self.get_open_decisions(project_id, topic_id),
                          key=lambda d: (d["created_at"], d["id"]), reverse=True)
        open_more = max(0, len(open_dec) - 10)
        open_dec = open_dec[:10]
        last_session = self.get_last_session(project_id, topic_id, ended_only=True)
        now_seq = self.current_seq(project_id)

        head = [
            f"# ContextStitch Re-entry Contract",
            f"**Project:** {project['name']} (`{project['slug']}`)",
        ]
        if topic:
            head.append(f"**Topic:** {topic['name']} (`{topic['slug']}`)")
        head.append("")
        head.append(
            "You are continuing work on this project. The state ledger and session "
            "handoff below define all established decisions and conventions. "
            "Do not re-derive anything marked SETTLED. "
            "Flag any conflict between a new request and an invariant before proceeding."
        )
        head.append("")

        if repo_root is not None:
            from .checks import violations as _violations
            broken_now = _violations(self, project_id, repo_root)
            if broken_now:
                head.append("## Violated Now")
                head.append("The code breaks these settled entries right now. Fix them before new work.")
                for v in broken_now:
                    head.append(f"- **{v['subject']}** / {v['predicate']}: {v['value']} — {v['detail']}")
                head.append("")

        if broken:
            head.append("## Broken Since Recorded")
            head.append(
                "These were verified in an earlier session and the code that proved them is gone. "
                "Restore each one before new work, unless it was removed on purpose.")
            for b in broken:
                quote = (b.get("evidence_quote") or "")[:80]
                head.append(
                    f"- **{b['subject']}** / {b['predicate']}: {b['value']} — was in "
                    f"`{b['evidence_file']}`: `{quote}` (session {b['source_seq']})")
            head.append("")

        if pending:
            head.append("## Contested")
            head.append(
                "A later session changed the code behind these settled entries. The ledger keeps "
                "the original. Follow the original unless the current task asks for the change; "
                "if it does, say so in your final message.")
            for pr in pending:
                head.append(
                    f"- **{pr['subject']}** / {pr['predicate']}: ledger says \"{pr['current_value']}\"; "
                    f"session {pr['source_seq']} wrote \"{pr['value']}\" (`{pr['evidence_file']}`)")
            head.append("")

        tail = ["\n## Open Decisions"]
        if open_dec:
            for od in open_dec:
                tail.append(f"- {od['question']}")
                if od["context"]:
                    tail.append(f"  _{od['context']}_")
        else:
            tail.append("_(none)_")
        if open_more:
            tail.append(f"_(+{open_more} more: run `cs status`)_")

        # Last session handoff
        tail.append("\n## Session Handoff")
        if last_session and last_session.get("handoff_doc"):
            tail.append(last_session["handoff_doc"])
        elif last_session:
            tail.append(f"_(Session {last_session['seq']} ended without a handoff document)_")
        else:
            tail.append("_(no prior sessions)_")

        tail.append("\n---")
        tail.append("Continue the work below.")

        # Budget: everything except the ledger is fixed. 60 tokens are kept for the type
        # headings and the "not shown" line.
        fixed = len("\n".join(head + tail)) // 4
        budget = max(500, max_tokens - fixed - 60)
        ranked = rank_entries(ledger, now_seq, focus)
        taken: list[dict] = []
        used = 0
        for e in ranked:
            cost = len(_entry_line(e, now_seq, stale_after)) // 4 + 1
            if e["pinned"]:
                taken.append(e)
                used += cost
                continue
            if used + cost > budget:
                break
            taken.append(e)
            used += cost

        ledger_lines = ["## State Ledger"]
        if taken:
            by_type: dict[str, list] = {}
            for e in taken:
                by_type.setdefault(e["entry_type"], []).append(e)
            for etype, entries in by_type.items():
                ledger_lines.append(f"\n### {etype.replace('_', ' ').title()}")
                for e in entries:
                    ledger_lines.append(_entry_line(e, now_seq, stale_after))
        else:
            ledger_lines.append("_(no ledger entries yet)_")
        if len(taken) < len(ranked):
            ledger_lines.append(
                f"_({len(ranked) - len(taken)} lower-ranked entries not shown; "
                f"run `cs ledger` to see all)_")

        lines = head + ledger_lines + tail
        return "\n".join(lines)

    def close(self) -> None:
        self._conn.close()
