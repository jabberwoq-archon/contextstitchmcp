"""Evidence gate: a claim is kept only if the file it cites still contains the quote."""

from __future__ import annotations

import re
from pathlib import Path

MIN_QUOTE_CHARS = 8
DECISIONS_FILE = ".contextstitch/decisions.md"   # written by `cs decide`; committed with the code
STOP = {"the", "and", "for", "with", "all", "are", "uses", "use", "via", "from", "that",
        "this", "not", "must", "each", "every", "into", "when"}


def _split_camel(s: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)


def claim_terms(*texts: str) -> set[str]:
    """Content words of a claim: 3+ letters, not a stop word, one trailing 's' dropped."""
    out = set()
    for tok in re.split(r"[^a-z0-9]+", _split_camel(" ".join(str(t) for t in texts)).lower()):
        if len(tok) < 3 or tok in STOP:
            continue
        if len(tok) > 3 and tok.endswith("s"):
            tok = tok[:-1]
        out.add(tok)
    return out


def quote_supports(subject, predicate, value, evidence) -> tuple[bool, str]:
    """Does the cited quote relate to the claim? A quote that is too short, or that shares
    no content word with the claim, proves nothing about it even if it is in the file."""
    quote = str(evidence.get("contains") or "")
    if len("".join(quote.split())) < MIN_QUOTE_CHARS:
        return False, "quote shorter than 8 characters"
    hay = _split_camel(quote + " " + str(evidence.get("file") or "")).lower()
    if any(term in hay for term in claim_terms(subject, predicate, value)):
        return True, "quote shares a word with the claim"
    return False, "quote shares no word with the claim"


def norm_text(s: str) -> str:
    """Comparison form of a ledger value: case-folded, punctuation and spacing collapsed.
    Letters of every script are kept, so two different values never compare equal."""
    return re.sub(r"[\W_]+", " ", str(s).casefold()).strip()


def norm_key(s: str) -> str:
    """Comparison form of a ledger subject or predicate: lower case, every run of
    non-alphanumeric characters becomes one space, so 'User Auth' and 'user_auth' match.
    Same result as before for ASCII text; non-ASCII letters are now kept (they used to be
    dropped, which made every non-ASCII subject compare equal)."""
    return norm_text(s)


def harness_file(rel) -> bool:
    """True for files ContextStitch writes itself: anything under .contextstitch/ and the
    instruction files that carry the contract. They restate the ledger, so a model citing
    them proves nothing, and citing decisions.md would pass a model's claim off as the
    developer's decision."""
    import os
    parts = Path(os.path.normpath(str(rel or ""))).parts
    return bool(parts) and (parts[0] == ".contextstitch" or parts == ("AGENTS.md",) or parts == ("CLAUDE.md",))


def check_evidence(repo: Path, evidence: dict | None) -> tuple[bool, str]:
    """Cheapest sufficient check: the cited file exists inside the repo and
    contains the cited substring verbatim."""
    if not isinstance(evidence, dict):
        return False, "no evidence given"
    rel, needle = evidence.get("file"), evidence.get("contains")
    if not rel or not needle:
        return False, "evidence needs file and contains"
    root = repo.resolve()
    path = (root / rel).resolve()
    if root not in path.parents and path != root:
        return False, "evidence path escapes repo"
    if not path.is_file():
        return False, f"file not found: {rel}"
    try:
        text = path.read_text(errors="replace")
    except OSError as e:
        return False, f"unreadable: {e}"
    if needle in text:
        return True, f"{rel} contains cited text"
    # Tolerate whitespace-only differences (indentation, wrapped lines); nothing else.
    squash = lambda t: " ".join(t.split())
    if len(needle.strip()) >= 8 and squash(needle) in squash(text):
        return True, f"{rel} contains cited text (whitespace-normalized)"
    return False, f"substring not found in {rel}"
