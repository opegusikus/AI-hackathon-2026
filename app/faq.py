"""
FAQ retrieval (RAG). Embeds every FAQ question once at startup via
text-embedding-3-small (through the call_llm wrapper, so the cost is ledgered),
caches the vectors to disk keyed by a hash of the entries, and does cosine
search per turn.

The FAQ list itself lives in the `faq_entries` DB table (editable via the
settings page — see list_entries()/add_entry()/update_entry()/delete_entry()
below), migrated in once from data/faq_ja.yaml the first time that table is
empty. The YAML is a one-time seed only after that, not a second source of
truth — editing it post-migration has no effect.

If the best match is below FAQ_THRESHOLD we return NO context, so the pipeline
escalates to a human instead of letting the reply model guess. Refusing to
guess is a feature (criterion #7), not a gap.
"""

import hashlib
import json
import math
import uuid
from pathlib import Path

import yaml

from app import ledger
from app.llm import call_llm

ROOT = Path(__file__).resolve().parents[1]
FAQ_PATH = ROOT / "data" / "faq_ja.yaml"
CACHE_PATH = ROOT / "data" / "faq_vectors.json"

EMBED_MODEL = "openai/text-embedding-3-small"
FAQ_THRESHOLD = 0.55  # tune: below this, escalate rather than answer

_ENTRIES: list[dict] = []   # [{id, q, a, tags}]
_VECTORS: list[list[float]] = []  # aligned with _ENTRIES


def _load_yaml() -> list[dict]:
    with open(FAQ_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _row_to_entry(r) -> dict:
    return {"id": r["id"], "q": r["q"], "a": r["a"], "tags": json.loads(r["tags"] or "[]")}


def list_entries() -> list[dict]:
    with ledger._connect() as con:
        rows = con.execute("SELECT id, q, a, tags FROM faq_entries ORDER BY rowid").fetchall()
    return [_row_to_entry(r) for r in rows]


def _migrate_yaml_if_empty() -> None:
    with ledger._connect() as con:
        n = con.execute("SELECT COUNT(*) AS n FROM faq_entries").fetchone()["n"]
        if n > 0:
            return
        for e in _load_yaml():
            con.execute(
                "INSERT INTO faq_entries (id, q, a, tags) VALUES (?, ?, ?, ?)",
                (str(e["id"]), e["q"], e["a"], json.dumps(e.get("tags", []), ensure_ascii=False)),
            )


def add_entry(q: str, a: str, tags: list | None = None, client=None) -> dict:
    entry_id = str(uuid.uuid4())
    with ledger._connect() as con:
        con.execute(
            "INSERT INTO faq_entries (id, q, a, tags) VALUES (?, ?, ?, ?)",
            (entry_id, q, a, json.dumps(tags or [], ensure_ascii=False)),
        )
    init(client=client)  # re-embed so search() reflects this immediately
    return {"id": entry_id, "q": q, "a": a, "tags": tags or []}


def update_entry(entry_id: str, q: str, a: str, tags: list | None = None, client=None) -> bool:
    with ledger._connect() as con:
        cur = con.execute(
            "UPDATE faq_entries SET q = ?, a = ?, tags = ? WHERE id = ?",
            (q, a, json.dumps(tags or [], ensure_ascii=False), entry_id),
        )
        if cur.rowcount == 0:
            return False
    init(client=client)
    return True


def delete_entry(entry_id: str, client=None) -> bool:
    with ledger._connect() as con:
        cur = con.execute("DELETE FROM faq_entries WHERE id = ?", (entry_id,))
        if cur.rowcount == 0:
            return False
    init(client=client)
    return True


def _hash(entries: list[dict]) -> str:
    """Hash the model + every (id, q) so re-embedding happens only when the
    questions or the model change."""
    h = hashlib.sha256()
    h.update(EMBED_MODEL.encode("utf-8"))
    for e in entries:
        h.update((str(e["id"]) + "\x1f" + e["q"]).encode("utf-8"))
    return h.hexdigest()


def init(client=None) -> int:
    """Load the FAQ and its embeddings (from cache when unchanged). Returns
    the number of entries. Called once at startup, and again after any
    add/update/delete so search() never serves stale results."""
    global _ENTRIES, _VECTORS
    _migrate_yaml_if_empty()
    _ENTRIES = list_entries()
    digest = _hash(_ENTRIES)

    if CACHE_PATH.exists():
        try:
            cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if cache.get("hash") == digest and len(cache.get("vectors", [])) == len(_ENTRIES):
                _VECTORS = cache["vectors"]
                return len(_ENTRIES)
        except (json.JSONDecodeError, KeyError):
            pass  # fall through and re-embed

    # One batched embedding call for all questions (cheap, one ledger row).
    resp, _trace = call_llm(
        "retrieve", EMBED_MODEL, endpoint="embeddings",
        client=client, input=[e["q"] for e in _ENTRIES],
    )
    _VECTORS = [d.embedding for d in resp.data]
    CACHE_PATH.write_text(
        json.dumps({"hash": digest, "model": EMBED_MODEL, "vectors": _VECTORS}),
        encoding="utf-8",
    )
    return len(_ENTRIES)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def search(text: str, k: int = 3, *, call_id=None, turn_index=None, client=None):
    """Embed `text`, cosine-match the FAQ, return (hits, trace).

    hits: list of (entry, score) sorted best-first, length <= k. Empty if the
    top score is below FAQ_THRESHOLD (-> the pipeline should escalate).
    trace: the retrieve-stage trace dict for the demo panel (None if no vectors).
    """
    if not _VECTORS or not text:
        return [], None
    resp, trace = call_llm(
        "retrieve", EMBED_MODEL, endpoint="embeddings",
        call_id=call_id, turn_index=turn_index, client=client, input=text,
    )
    qv = resp.data[0].embedding
    scored = sorted(
        ((e, _cosine(qv, v)) for e, v in zip(_ENTRIES, _VECTORS)),
        key=lambda x: x[1], reverse=True,
    )
    top = scored[:k]
    if not top or top[0][1] < FAQ_THRESHOLD:
        return [], trace
    return top, trace
