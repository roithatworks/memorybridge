"""SQLite persistence layer for MemoryBridge. Zero MCP coupling.

All SQL lives here. server.py contains zero SQL.
Tool signatures are unchanged — this is a drop-in persistence swap.
"""

import json
import logging
import sqlite3
import threading
import uuid
import os
import re
import functools
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from db.constants import (  # noqa: E402
    VALID_CATEGORIES, IMPORTANCE_LEVELS, _content_hash, _count_tokens, effective_score,
    guardrail_check, _merge_tags, _max_importance, generate_tags, _normalize_entity
)
from db.entities import EntityExtractor


class GuardrailRejection(ValueError):
    """Raised when content is document-shaped and rejected by the write path.

    Carries the human-readable reason so callers (MCP tools, ingest pipeline)
    can report why and route the content to a file instead of a memory.
    """
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class DuplicateContentError(ValueError):
    """Raised when an edit would make a memory's content identical to another
    memory's (content_hash UNIQUE collision) — distinct from 'not found'."""


SCHEMA_SQL = Path(__file__).parent / "schema.sql"

# Edge provenance: how a graph edge came to exist. 'asserted' edges are
# stated by a caller and must carry a why; 'discovered' edges are
# machine-mined (relation mining, entity/semantic auto-linking) and stay
# flagged second-hand until a caller confirms them; 'confirmed' edges were
# discovered and later promoted by confirm_edge; 'supersession' edges are
# written by the supersession path itself, with the basis generated.
EDGE_PROVENANCE = ("asserted", "discovered", "confirmed", "supersession")

# Memory provenance tiers and the confidence each resolves to when the
# caller does not state one explicitly. Certainty is earned by origin:
# a directly stated fact is 1.0, an extracted/ingested fact stays below
# the 0.85 auto-accept threshold, an inferred fact is lowest.
PROVENANCE_TIERS = ("firsthand", "secondhand", "inferred")
_TIER_CONFIDENCE = {"firsthand": 1.0, "secondhand": 0.8, "inferred": 0.6}
_ORIGIN_TIER = {
    "manual": "firsthand",
    "conversation": "secondhand",
    "document": "secondhand",
    "ingestion": "secondhand",
    "extracted": "secondhand",
    "consolidation": "inferred",
    "inferred": "inferred",
}


def resolve_confidence(confidence: float | None, origin_type: str | None,
                       provenance_tier: str | None = None) -> tuple[float, str]:
    """Resolve (confidence, provenance_tier) for a memory write.

    An explicit confidence always wins. Otherwise confidence follows the
    provenance tier, which follows origin_type; an unknown/absent origin
    is a direct firsthand write (the historical default)."""
    tier = provenance_tier or _ORIGIN_TIER.get((origin_type or "").strip().lower(), "firsthand")
    if tier not in PROVENANCE_TIERS:
        raise ValueError(f"provenance_tier must be one of {PROVENANCE_TIERS}, got {tier!r}")
    if confidence is not None:
        return float(confidence), tier
    return _TIER_CONFIDENCE[tier], tier
MAX_EXACT_SEMANTIC_THRESHOLD = 1000  # Max vectors to score without SQL candidate pre-filtering


class _LockedCursor:
    """Wraps a sqlite cursor so its fetches re-acquire the connection lock.

    Locking ``execute()`` alone is not enough: ``execute`` runs the statement
    and returns a cursor, but the caller's subsequent ``fetchone()``/
    ``fetchall()``/iteration runs *outside* the lock. A concurrent statement on
    the same connection (the embed-on-write background thread is a real second
    writer) can step the shared connection mid-fetch and corrupt the result —
    surfacing as ``NoneType``/``IndexError`` on the fetched rows. Serializing
    fetches too closes that window (#96).
    """

    __slots__ = ("_cur", "_lock")

    def __init__(self, cur, lock):
        self._cur = cur
        self._lock = lock

    def fetchone(self):
        with self._lock:
            return self._cur.fetchone()

    def fetchall(self):
        with self._lock:
            return self._cur.fetchall()

    def fetchmany(self, size=None):
        with self._lock:
            return self._cur.fetchmany() if size is None else self._cur.fetchmany(size)

    def __iter__(self):
        # Materialize under the lock, then iterate the snapshot lock-free.
        with self._lock:
            rows = self._cur.fetchall()
        return iter(rows)

    @property
    def rowcount(self):
        return self._cur.rowcount

    @property
    def lastrowid(self):
        return self._cur.lastrowid

    @property
    def description(self):
        return self._cur.description


class _LockedConnection:
    """Serialize all access to a shared sqlite3.Connection (issue #6).

    The store uses one connection with check_same_thread=False; FastMCP may
    dispatch tool calls on different threads. Without serialization,
    interleaved execute/commit across threads can commit another handler's
    half-finished transaction. Guarding at the connection level (rather than
    per store method) also covers direct ``store._conn`` access from
    server.py (issue #15) and pruner.py.

    An RLock (re-entrant) is used so a locked method may call another locked
    method on the same thread. ``transaction()`` lets multi-statement
    sequences hold the lock across statements.
    """

    # execute/executemany return a cursor whose fetches must also be locked,
    # so they are wrapped in _LockedCursor. The rest just need the call itself
    # serialized.
    _CURSOR_RETURNING = ("execute", "executemany")
    _PASSTHROUGH = ("executescript", "commit", "rollback", "close")

    def __init__(self, conn: sqlite3.Connection):
        self._raw = conn
        self._lock = threading.RLock()

    def __getattr__(self, name):
        attr = getattr(self._raw, name)
        if name in self._CURSOR_RETURNING:
            def locked_cursor(*args, **kwargs):
                with self._lock:
                    cur = attr(*args, **kwargs)
                return _LockedCursor(cur, self._lock)
            return locked_cursor
        if name in self._PASSTHROUGH:
            def locked(*args, **kwargs):
                with self._lock:
                    return attr(*args, **kwargs)
            return locked
        return attr

    @property
    def row_factory(self):
        return self._raw.row_factory

    @row_factory.setter
    def row_factory(self, value):
        self._raw.row_factory = value

    def transaction(self):
        """Hold the lock across a multi-statement read-modify-write block."""
        return self._lock


def _jaccard_similarity(a: str, b: str) -> float:
    """Jaccard-style keyword overlap between two strings."""
    words_a = set(a.lower().split())
    words_b = set(b.lower().split())
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / max(len(words_a), len(words_b))


def _mem_id() -> str:
    return f"mem_{uuid.uuid4().hex[:8]}"


def _pack_vector(vec: list[float]) -> bytes:
    """Pack a float vector into a compact float32 BLOB (issue #181 P2-1).

    Replaces json.dumps(vec) storage: no repeated ASCII-float formatting on
    write, no json.loads()/parsing (~81ms per semantic search across a
    profile) on read, and roughly a quarter of the on-disk size of the
    JSON-text equivalent.
    """
    import numpy as np
    return np.asarray(vec, dtype=np.float32).tobytes()


def _unpack_vector(blob) -> list[float] | None:
    """Inverse of _pack_vector. Returns None (not raise) on unparseable input
    so a corrupt/legacy row can't crash search_semantic — same fail-soft
    contract the old json.loads()/except JSONDecodeError path had."""
    if blob is None:
        return None
    import numpy as np
    try:
        if isinstance(blob, (bytes, bytearray, memoryview)):
            return np.frombuffer(blob, dtype=np.float32).tolist()
        # Backward-compat: a row that hasn't been migrated from JSON text yet
        # (should not happen post-migration, but fail soft rather than crash).
        if isinstance(blob, str):
            return json.loads(blob)
    except Exception:
        return None
    return None


class _EmbeddingCache:
    """Process-local cache of (profile -> (ids[], confidences[], matrix)) for cosine search.
    Invalidated by any write to the profile's memories."""
    
    def __init__(self):
        self._cache = {}
        self._lock = threading.Lock()
    
    def get(self, profile: str):
        with self._lock:
            return self._cache.get(profile)
            
    def set(self, profile: str, ids: list, confidences: list[float], matrix):
        with self._lock:
            self._cache[profile] = (ids, confidences, matrix)
            
    def invalidate(self, profile: str):
        with self._lock:
            self._cache.pop(profile, None)


class MemoryStore:
    """
    SQLite-backed memory store with WAL mode, FTS5 search, and content-hash dedup.

    Usage:
        store = MemoryStore(Path.home() / "memorybridge" / "memory.db")
        store.ensure_profile("default")
        mid = store.add_memory("default", "The user prefers dark mode", category="preference")
    """

    def __init__(self, db_path: Path, entity_extractor: EntityExtractor | None = None,
                 merge_threshold: float = 0.35, merge_min_tags: int = 2,
                 recency_decay_days: int = 0,
                 llm_synthesize: Callable | None = None):
        """Initialize MemoryStore.

        *db_path* — path to the SQLite database file.
        *entity_extractor* — optional ``EntityExtractor`` instance. When set,
        ``add_memory`` automatically extracts entity tags from content and
        merges them with caller-supplied tags. Pass ``False`` to disable
        even if a default extractor is configured.
        *merge_threshold* — Jaccard similarity threshold for fuzzy dedup
        (0.0 = never merge, 1.0 = only merge identical content). Default 0.35.
        *merge_min_tags* — minimum shared entity tags required to consider
        two memories as related for fuzzy dedup. Default 2.
        *recency_decay_days* — half-life in days for recency weighting in
        search results. 0 (default) = no recency boost. Higher values = slower
        decay (older memories stay relevant longer).
        *llm_synthesize* — optional callable ``(question, memory_text) -> str``
        for the ``reflect()`` synthesis tool. If ``None``, uses keyword-based
        fallback.
        """
        self._path = db_path
        if entity_extractor is False:
            self._entity_extractor = None
        elif entity_extractor is None:
            self._entity_extractor = EntityExtractor()
        else:
            self._entity_extractor = entity_extractor
        self._merge_threshold = merge_threshold
        self._merge_min_tags = merge_min_tags
        self._recency_decay_days = recency_decay_days
        self._llm_synthesize = llm_synthesize
        self._reflector: Any = None
        # Pending embed threads (issue #5): daemon threads for embed-on-write
        # that must be drained before os._exit(0) so their SQLite writes
        # complete. Avoids backfill-on-next-startup for fast shutdowns.
        self._pending_embeds: set[threading.Thread] = set()
        self._pending_embed_lock = threading.Lock()
        self._embedding_cache = _EmbeddingCache()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False is safe only because _LockedConnection
        # serializes every statement (issue #6).
        self._conn = _LockedConnection(
            sqlite3.connect(str(db_path), check_same_thread=False)
        )
        self._conn.row_factory = sqlite3.Row
        # WAL mode: lets a second connection (e.g. the ingestion subprocess)
        # READ while the live MCP server holds a write, and vice-versa, instead
        # of serializing all access. The class docstring already assumes WAL,
        # but the pragma was never actually set — this enables it. Persists on
        # the DB file once set, but assert it every open to be safe.
        self._conn.execute("PRAGMA journal_mode=WAL")
        # busy_timeout: when another connection still holds the write lock,
        # wait up to N ms then raise sqlite3.OperationalError("database is
        # locked") INSTEAD OF blocking forever. Without this the ingestion CLI
        # hangs indefinitely whenever the server is running.
        self._conn.execute("PRAGMA busy_timeout=5000")
        # FK enforcement is OFF by default in SQLite and is per-connection —
        # without this, ON DELETE CASCADE (memory_embeddings) never fires.
        # Issue #4: 103/128 embeddings were orphaned because of this.
        self._conn.execute("PRAGMA foreign_keys=ON")

        # Is the DB already initialized? If the schema exists, a second process
        # (e.g. the ingestion CLI opening this DB while the server holds it)
        # must NOT re-run the one-time schema/DELETE/rebuild writes — those grab
        # the write lock and needlessly contend, which is what made the backfill
        # hang. All of that work is idempotent hygiene guarded by meta flags, so
        # on an already-initialized DB it's a no-op anyway. Fresh DBs (tests,
        # first run) take the full path below unchanged.
        already_init = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='memories'"
        ).fetchone() is not None

        if not already_init:
            self._conn.executescript(SCHEMA_SQL.read_text())
            # executescript commits and can reset pragmas — re-assert.
            self._conn.execute("PRAGMA foreign_keys=ON")
            # Pruner tables (idempotent CREATE IF NOT EXISTS)
            from db.pruner import PRUNER_SCHEMA, bootstrap_rules
            self._conn.executescript(PRUNER_SCHEMA)
            bootstrap_rules(self._conn)
            self._conn.commit()
            # One-time hygiene (issue #4): purge embedding rows orphaned while
            # FK enforcement was off. Idempotent and cheap.
            self._conn.execute(
                "DELETE FROM memory_embeddings "
                "WHERE id NOT IN (SELECT id FROM memories)"
            )
            self._conn.commit()
            # One-time repair (issue #3): rebuild FTS once, marked in meta.
            rebuilt = self._conn.execute(
                "SELECT value FROM meta WHERE key='fts_rebuilt_v1'"
            ).fetchone()
            if not rebuilt:
                self._conn.execute(
                    "INSERT INTO memories_fts(memories_fts) VALUES('rebuild')"
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta VALUES('fts_rebuilt_v1', ?)",
                    (datetime.now().isoformat(),)
                )
                self._conn.commit()

        # Apply post-v4 indexes to already-initialized DBs and trim old logs
        # so the log tables don't grow unbounded (#75/#125).
        self._ensure_maintenance()

        # Phase 4: lazy-loaded FastEmbed model (cached per-process)
        self._embed_model = None
        self._embed_lock = threading.Lock()
        # Issue #5: backfill embeddings for memories missing vectors, on a
        # background thread so startup isn't blocked by model load. New
        # memories are embedded on write (see add_memory). Skipped when
        # MEMORYBRIDGE_NO_EMBED is set — the ingestion subprocess writes via
        # add_memory (which embeds per-memory) and must not pay the one-time
        # model download just to start up.
        if not os.environ.get("MEMORYBRIDGE_NO_EMBED"):
            threading.Thread(
                target=self._backfill_missing_embeddings,
                daemon=True, name="embedding-backfill"
            ).start()

    @property
    def path(self) -> Path:
        """Return the filesystem Path to the underlying SQLite database."""
        return self._path

    # -------------------------------------------------------------------------
    # Profiles
    # -------------------------------------------------------------------------

    def ensure_profile(self, name: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO profiles(name) VALUES(?)", (name,)
        )
        self._conn.commit()

    def get_profile(self, name: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM profiles WHERE name=?", (name,)
        ).fetchone()
        if not row:
            return None
        return {
            "name": row["name"],
            "identity": json.loads(row["identity"]),
            "projects": json.loads(row["projects"]),
            "model_preferences": json.loads(row["model_prefs"]),
        }

    def update_profile(self, name: str, *,
                       identity: dict = None,
                       projects: list = None,
                       model_preferences: dict = None) -> None:
        self.ensure_profile(name)
        if identity is not None:
            self._conn.execute(
                "UPDATE profiles SET identity=? WHERE name=?",
                (json.dumps(identity), name)
            )
        if projects is not None:
            # Validate shape on write so list_projects (and other readers) can
            # rely on every element being a dict (#124). Reject early with a
            # clear error rather than persisting a bare string that 500s later.
            if not isinstance(projects, list) or not all(isinstance(p, dict) for p in projects):
                raise ValueError("projects must be a list of objects (dicts)")
            self._conn.execute(
                "UPDATE profiles SET projects=? WHERE name=?",
                (json.dumps(projects), name)
            )
        if model_preferences is not None:
            self._conn.execute(
                "UPDATE profiles SET model_prefs=? WHERE name=?",
                (json.dumps(model_preferences), name)
            )
        self._conn.commit()

    def list_profiles(self) -> list[str]:
        rows = self._conn.execute("SELECT name FROM profiles").fetchall()
        return [r["name"] for r in rows]

    # -------------------------------------------------------------------------
    # Memories — write
    # -------------------------------------------------------------------------

    def add_memory(self, profile: str, content: str, *,
                   category: str = "fact", importance: str = "medium",
                   tags: list = None, project_id: str = None,
                   enforce_guardrail: bool = True,
                   skip_enrichment: bool = False,
                   supersedes: list[str] | None = None,
                   source: str | None = None,
                   client_name: str | None = None,
                   writer: str | None = None,
                   stale_phrases: list[str] | None = None,
                   bypass_merge: bool = False,
                   confidence: float | None = None,
                   provenance_tier: str | None = None,
                   expires_at: str | None = None,
                   status: str = "active",
                   why_it_matters: str | None = None,
                   origin_type: str | None = None,
                   origin_file: str | None = None,
                   valid_from: str | None = None,
                   valid_until: str | None = None) -> str | None:
        """Returns memory ID on success, None if exact duplicate.

        Raises GuardrailRejection if content is document-shaped (too long, too
        many lines, or markdown-heading/multi-section) or contains secrets. Pass
        enforce_guardrail=False only for trusted internal migrations.

        Pass skip_enrichment=True for internal auto-saves (conversation
        snippets, session summaries) that don't need full tag enrichment.

        *supersedes* — memory IDs this new fact replaces (temporal supersession).
        Each is stamped valid_until=now, superseded_by=<new id>, and archived, so
        it drops out of default retrieval but stays queryable as history. Use
        this when a fact CHANGES ("left the job", "moved cities") rather than
        when it is merely reworded (which the fuzzy merge handles).

        *source* — write provenance (#180): "claude" (local stdio) or
        "remote" (HTTP bridge) from server.py's _caller_model(). None for
        internal/migration writes that don't go through an MCP tool call.

        *client_name* — self-reported caller label (e.g. "hermes"), already
        sanitized by the caller (server.py's add_memory/add_memories tools).
        Unverified, unlike *source* — a caller can claim to be anything.

        *writer* — verified writer identity derived by the server process
        from the transport/credential (stdio env, HTTP token binding),
        never from a caller parameter. Stored beside the unverified
        *client_name* claim so the two can never be conflated.

        *stale_phrases* — explicit superseded phrasings to record for the
        propagation check when *supersedes* replaces old facts. Defaults
        to each replaced memory's full content.

        *why_it_matters* — optional instruction on HOW the model should act on
        this fact (v5.1 belief injection). Stored alongside the fact but not
        indexed by FTS5.

        *origin_type* — how the memory entered the system: "manual", "conversation",
        "document", "consolidation". None for legacy/unknown.

        *origin_file* — source file path (e.g. "docs/ADR-003.md"). None for
        manual writes.

        *confidence* — explicit score wins. When None, confidence resolves
        from the provenance tier (see resolve_confidence): firsthand 1.0,
        secondhand (extracted/ingested) 0.8, inferred 0.6. Certainty is
        not the default for machine-extracted facts.

        *provenance_tier* — "firsthand" | "secondhand" | "inferred".
        Derived from origin_type when not given.
        """
        confidence, provenance_tier = resolve_confidence(
            confidence, origin_type, provenance_tier)
        if enforce_guardrail:
            ok, reason = guardrail_check(content)
            if not ok:
                raise GuardrailRejection(reason)
        self.ensure_profile(profile)
        h = _content_hash(content)
        mid = _mem_id()
        now = datetime.now().isoformat()
        tc = _count_tokens(content)

        # Entity extraction: if an EntityExtractor is configured, extract
        # entity tags from content and merge with caller-supplied tags.
        enriched_tags: list[str] | None = tags
        if self._entity_extractor:
            entity_tags = self._entity_extractor.extract(content)
            if entity_tags:
                enriched_tags = _merge_tags(tags or [], entity_tags)

        # Topical tag enrichment: adds category, project, content-type
        # (question, decision, bug, etc.), and keyword tags.
        # Skip for internal auto-saves (conversation snippets, summaries).
        if not skip_enrichment:
            enriched_tags = generate_tags(
                content,
                category=category,
                project_id=project_id,
                existing_tags=enriched_tags or [],
            )

        # Fuzzy dedup/merge: check for near-duplicate by entity tag overlap
        # + content similarity. Runs after entity extraction (tags available)
        # but before INSERT so we can redirect to UPDATE.
        # Superseding memories explicitly replace facts, so bypass fuzzy merge.
        merged_id = None
        if not supersedes and not bypass_merge:
            merged_id = self._maybe_merge(profile, content, enriched_tags or [])
        if merged_id:
            self._embedding_cache.invalidate(profile)
            return merged_id

        try:
            # Hold the lock across INSERT + FTS sync + commit so another
            # thread's commit can't land mid-sequence (issue #6).
            v_from = valid_from or now
            v_until = valid_until or expires_at
            with self._conn.transaction():
                self._conn.execute(
                    """INSERT INTO memories
                       (id,profile,content,content_hash,category,importance,
                        created_at,last_accessed,tags,project_id,token_count,source,client_name,writer,
                        confidence,expires_at,status,
                        why_it_matters,origin_type,origin_file,valid_from,valid_until,provenance_tier)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (mid, profile, content, h, category, importance,
                     now, now, json.dumps(enriched_tags or []), project_id, tc, source, client_name, writer,
                     float(confidence), expires_at, status,
                     why_it_matters, origin_type, origin_file, v_from, v_until, provenance_tier)
                )
                # Supersession: invalidate the facts this one replaces, in the
                # same transaction so the swap is atomic (#temporal).
                for old_id in (supersedes or []):
                    old_row = self._conn.execute(
                        "SELECT content FROM memories WHERE id=? AND profile=? AND archived=0",
                        (old_id, profile)).fetchone()
                    cur = self._conn.execute(
                        "UPDATE memories SET valid_until=?, superseded_by=?, "
                        "archived=1, archived_at=?, archive_reason=? "
                        "WHERE id=? AND profile=? AND archived=0",
                        (now, mid, now, f"superseded by {mid}", old_id, profile),
                    )
                    if cur.rowcount > 0:
                        edge_id = f"edge_{uuid.uuid4().hex[:12]}"
                        self._conn.execute(
                            """INSERT OR IGNORE INTO memory_edges
                               (id, source_id, target_id, relation, created_at, why, provenance)
                               VALUES (?, ?, ?, 'supersedes', ?, ?, 'supersession')""",
                            (edge_id, mid, old_id, now,
                             f"Memory {mid} was written superseding {old_id}; "
                             "the replaced fact is archived as history."),
                        )
                        # Record superseded phrasings so `mb check` can grep
                        # restating surfaces for stale claims (propagation).
                        phrases = stale_phrases or (
                            [old_row["content"]] if old_row else [])
                        for phrase in phrases:
                            if phrase and phrase.strip():
                                self._conn.execute(
                                    "INSERT INTO stale_claims "
                                    "(id, memory_id, superseded_by, profile, phrase, created_at) "
                                    "VALUES (?,?,?,?,?,?)",
                                    (f"stale_{uuid.uuid4().hex[:12]}", old_id, mid,
                                     profile, phrase.strip(), now))
                # FTS sync handled by memories_ai trigger (issue #3)
                self._conn.commit()
            self._embedding_cache.invalidate(profile)
            # Autonomous Knowledge Graph auto-linking on entity co-occurrence
            self._auto_link_entities(mid, profile, enriched_tags or [])
            # Embed-on-write (issue #5): background thread so model load
            # doesn't block the MCP response. Tracked in _pending_embeds
            # so shutdown drains it before os._exit(0).
            if not os.environ.get("MEMORYBRIDGE_NO_EMBED"):
                t = threading.Thread(
                    target=self._embed_and_cleanup, args=(mid, profile, content),
                    daemon=True, name=f"embed-{mid}"
                )
                with self._pending_embed_lock:
                    self._pending_embeds.add(t)
                t.start()
            return mid
        except sqlite3.IntegrityError:
            self._conn.rollback()
            return None  # duplicate content_hash

    # -------------------------------------------------------------------------
    # Fuzzy dedup / merge
    # -------------------------------------------------------------------------

    def _maybe_merge(self, profile: str, content: str,
                     enriched_tags: list[str]) -> str | None:
        """Check for a near-duplicate memory and merge if found.

        Uses entity tags (from step 1) + Jaccard content similarity.
        Returns existing memory ID if merged, ``None`` if no match.

        Disabled when ``merge_threshold`` is 0.0 or content has no entity tags.
        """
        if self._merge_threshold <= 0.0:
            return None

        # Need entity tags to find candidates — pure keyword content can't
        # reliably disambiguate "is this the same topic?"
        entity_tags = [t for t in enriched_tags if t.startswith("entity:")]
        if len(entity_tags) < self._merge_min_tags:
            return None

        # Find candidate memories sharing ≥ merge_min_tags entity tags.
        # Bind tags as ? placeholders — never interpolate caller-supplied
        # tag values into SQL (they reach here from add_memory's `tags` arg).
        placeholders = ",".join("?" for _ in entity_tags)
        try:
            rows = self._conn.execute(
                f"""SELECT m.id, m.content, m.importance, m.tags,
                           COUNT(DISTINCT jt.value) AS shared
                    FROM memories m, json_each(m.tags) AS jt
                    WHERE m.profile = ?
                      AND m.archived = 0
                      AND jt.value IN ({placeholders})
                    GROUP BY m.id
                    HAVING shared >= ?
                    ORDER BY shared DESC
                    LIMIT 5""",
                (profile, *entity_tags, self._merge_min_tags),
            ).fetchall()
        except Exception:
            return None  # json_each may fail on old SQLite — fail-soft

        if not rows:
            return None

        # Score each candidate by Jaccard similarity
        best_id: str | None = None
        best_sim = 0.0
        best_row = None
        for row in rows:
            sim = _jaccard_similarity(content, row["content"])
            if sim > best_sim:
                best_sim = sim
                best_id = row["id"]
                best_row = row

        if best_sim < self._merge_threshold:
            return None

        # Merge: append new info annotation, bump importance and timestamp.
        # Recompute content_hash and token_count for the merged content — the
        # old code left both stale, which under-counted the token budget and
        # broke exact-dedup (content_hash no longer matched content).
        now = datetime.now().isoformat()
        date_str = datetime.now().strftime("%Y-%m-%d")
        merge_note = f"\n[merged: {date_str}] {content.strip()}"
        new_content = (best_row["content"] or "") + merge_note
        new_hash = _content_hash(new_content)
        new_tokens = _count_tokens(new_content)
        # Keep the higher importance level
        final_imp = _max_importance(best_row["importance"], "medium")

        try:
            with self._conn.transaction():
                self._conn.execute(
                    """UPDATE memories
                       SET content = ?,
                           content_hash = ?,
                           token_count = ?,
                           importance = ?,
                           last_accessed = ?,
                           access_count = access_count + 1
                       WHERE id = ? AND profile = ?""",
                    (new_content, new_hash, new_tokens, final_imp, now, best_id, profile),
                )
                self._conn.commit()
            logger.info("Merged new content into existing memory %s (sim=%.2f)",
                        best_id, best_sim)
            return best_id
        except Exception:
            # A match WAS found and we intended to merge into it, but the write
            # failed (lock timeout, disk full, constraint). Returning None here
            # would make add_memory fall through to a normal INSERT and create a
            # NEW duplicate of the very content it meant to merge — inverting the
            # anti-duplication guarantee under load. Re-raise so the failure
            # surfaces (and a retry can merge correctly) instead of double-writing
            # (#94).
            logger.exception("Merge UPDATE failed for best_id=%s", best_id)
            raise

    def add_memories(self, profile: str, facts: list[str], *,
                     category: str = "fact", importance: str = "medium",
                     project_id: str = None,
                     confidence: float | None = None,
                     origin_type: str | None = None,
                     provenance_tier: str | None = None,
                     writer: str | None = None,
                     client_name: str | None = None,
                     source: str | None = None) -> int:
        """Batch insert. Returns count of actually inserted rows.

        Guardrail-rejected (document-shaped) facts are skipped, not fatal, and
        recorded on self.last_rejected as [(fact, reason), ...] for the caller.
        """
        added = 0
        self.last_rejected = []
        for fact in facts:
            try:
                if self.add_memory(profile, fact, category=category,
                                   importance=importance, project_id=project_id,
                                   confidence=confidence, origin_type=origin_type,
                                   provenance_tier=provenance_tier, writer=writer,
                                   client_name=client_name, source=source):
                    added += 1
            except GuardrailRejection as e:
                self.last_rejected.append((fact, e.reason))
        return added

    def import_memory(self, profile: str, content: str, *,
                      origin_file: str, valid_from: str | None = None,
                      category: str = "fact", importance: str = "medium",
                      writer: str | None = None,
                      stale_phrases: list[str] | None = None) -> str | None:
        """Import one fact from another store under the one-keeper contract.

        Fact identity across stores is (profile, origin_file): the source
        document a fact came from. Conflict rule: newer valid_from wins,
        the loser is superseded (archived with superseded_by set), never
        silently overwritten and never left as a second live version.
        An incoming older/equal version is still recorded, archived and
        pointing at the winner, so the edit history survives. Returns the
        imported memory's id, or None for an exact duplicate.
        """
        existing = self._conn.execute(
            "SELECT id, content, valid_from FROM memories "
            "WHERE profile=? AND origin_file=? AND archived=0 AND status='active' "
            "ORDER BY valid_from DESC LIMIT 1",
            (profile, origin_file)).fetchone()
        incoming_from = valid_from or datetime.now().isoformat()
        if existing is None:
            return self.add_memory(
                profile, content, category=category, importance=importance,
                origin_type="document", origin_file=origin_file,
                valid_from=incoming_from, writer=writer,
                stale_phrases=stale_phrases)
        if _content_hash(content) == _content_hash(existing["content"]):
            return None
        existing_from = existing["valid_from"] or ""
        if incoming_from > existing_from:
            # Incoming wins: supersede the live version atomically.
            return self.add_memory(
                profile, content, category=category, importance=importance,
                origin_type="document", origin_file=origin_file,
                valid_from=incoming_from, writer=writer,
                supersedes=[existing["id"]], stale_phrases=stale_phrases)
        # Existing wins: record the incoming edit as superseded history.
        mid = self.add_memory(
            profile, content, category=category, importance=importance,
            origin_type="document", origin_file=origin_file,
            valid_from=incoming_from, writer=writer, status="superseded",
            bypass_merge=True)
        if mid:
            now = datetime.now().isoformat()
            with self._conn.transaction():
                self._conn.execute(
                    "UPDATE memories SET valid_until=?, superseded_by=?, "
                    "archived=1, archived_at=?, archive_reason=? WHERE id=?",
                    (existing_from or now, existing["id"], now,
                     f"import conflict: older valid_from than {existing['id']}", mid))
                self._conn.execute(
                    "INSERT OR IGNORE INTO memory_edges "
                    "(id, source_id, target_id, relation, created_at, why, provenance) "
                    "VALUES (?, ?, ?, 'supersedes', ?, ?, 'supersession')",
                    (f"edge_{uuid.uuid4().hex[:12]}", existing["id"], mid, now,
                     "One-keeper import conflict: existing version has newer "
                     "valid_from, so the imported edit is archived as history."))
                self._conn.commit()
        return mid

    def edit_memory(self, profile: str, memory_id: str, **kwargs) -> bool:
        """Edit an existing memory in place. Only provided keyword fields are updated.

        Supported kwargs: content, importance, category, project_id, why_it_matters.
        If content is provided, content_hash and token_count are recomputed, and
        the old content is appended to edit_history (v5.1 provenance tracking).
        Returns True if the row was found and updated, False if not found.
        """
        allowed = {"content", "importance", "category", "project_id", "why_it_matters"}
        fields = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
        if not fields:
            # Nothing to update — check existence and return
            exists = self._conn.execute(
                "SELECT 1 FROM memories WHERE id=? AND profile=?",
                (memory_id, profile)
            ).fetchone()
            return exists is not None

        if "content" in fields:
            fields["content_hash"] = _content_hash(fields["content"])
            fields["token_count"] = _count_tokens(fields["content"])

        # v5.1 edit history: on content change, record the old content before
        # overwriting. Fetch the existing row to read old content + edit_history.
        edit_history_update = False
        if "content" in fields:
            existing = self._conn.execute(
                "SELECT content, edit_history, source FROM memories WHERE id=? AND profile=?",
                (memory_id, profile)
            ).fetchone()
            if existing and existing["content"] != fields["content"]:
                now = datetime.now().isoformat()
                history = json.loads(existing["edit_history"] or "[]")
                history.append({
                    "ts": now,
                    "old_content": existing["content"],
                    "editor": existing["source"] or "unknown"
                })
                fields["edit_history"] = json.dumps(history)
                edit_history_update = True

        set_clause = ", ".join(f"{col}=?" for col in fields)
        values = list(fields.values()) + [memory_id, profile]

        try:
            with self._conn.transaction():
                cur = self._conn.execute(
                    f"UPDATE memories SET {set_clause} WHERE id=? AND profile=?",
                    values
                )
                self._conn.commit()
            updated = cur.rowcount > 0
        except sqlite3.IntegrityError:
            # The new content collides with another memory's content_hash
            # (UNIQUE idx). That's a DUPLICATE, not a missing memory — signal it
            # distinctly so the caller doesn't report a misleading "not found".
            self._conn.rollback()
            raise DuplicateContentError(
                "edit would duplicate the content of an existing memory")

        # Re-embed if content changed (fire-and-forget, fail-soft)
        if updated and "content" in fields:
            self._embedding_cache.invalidate(profile)
            threading.Thread(
                target=self._embed_one,
                args=(memory_id, profile, fields["content"]),
                daemon=True, name=f"embed-edit-{memory_id}"
            ).start()

        return updated

    def delete_memory(self, profile: str, memory_id: str) -> int:
        """Delete memory. Returns token_count freed, or 0 if not found."""
        # SELECT + deletes + commit must be atomic vs. other threads
        # (issue #6): a concurrent delete of the same id would otherwise
        # double-issue the FTS delete command against a stale rowid.
        with self._conn.transaction():
            row = self._conn.execute(
                "SELECT token_count FROM memories WHERE id=? AND profile=?",
                (memory_id, profile)
            ).fetchone()
            if not row:
                return 0
            tc = row["token_count"]
            self._conn.execute("DELETE FROM memories WHERE id=?", (memory_id,))
            # Belt-and-suspenders for issue #4: FK CASCADE handles this when
            # foreign_keys=ON, but delete explicitly so a future connection
            # missing the pragma can't re-orphan embeddings.
            self._conn.execute(
                "DELETE FROM memory_embeddings WHERE id=?", (memory_id,)
            )
            # FTS removal handled by memories_ad trigger with original
            # content (issue #3 — the old manual delete passed "" which
            # left ghost tokens in the index).
            self._conn.commit()
        self._embedding_cache.invalidate(profile)
        return tc

    def archive_memory(self, profile: str, memory_id: str,
                       reason: str = "pruned") -> int:
        """Archive (soft-delete) a memory. Returns token_count freed, or 0 if not found.

        Counterpart to delete_memory for PRUNE paths. Drops the memory out of
        default retrieval (every read path hardcodes archived=0) while keeping
        the row recoverable, per the workspace archive-only policy.

        Same return contract as delete_memory so it is a drop-in delete_fn for
        db/pruner.py callers. Budget accounting needs no change: usage/budget
        queries already count archived=0, so archiving frees budget identically.

        The embeddings row is intentionally left in place (it is filtered by
        the archived=0 join in search_semantic). Hard-deleting embeddings here
        would make an un-archive lossy for no benefit.
        """
        with self._conn.transaction():
            row = self._conn.execute(
                "SELECT token_count FROM memories WHERE id=? AND profile=? AND archived=0",
                (memory_id, profile)
            ).fetchone()
            if not row:
                return 0
            tc = row["token_count"]
            now = datetime.now().isoformat()
            self._conn.execute(
                "UPDATE memories SET archived=1, archived_at=?, archive_reason=? "
                "WHERE id=? AND profile=?",
                (now, reason, memory_id, profile)
            )
            self._conn.commit()
        self._embedding_cache.invalidate(profile)
        return tc

    def purge_archived_embeddings(self, older_than_days: int | None = 30) -> int:
        """Delete embeddings belonging to archived memories (issue #192).

        Guard: only memories archived longer ago than *older_than_days* are
        purged. Purging a recently-archived memory's vector would leave it
        invisible to semantic search after a reversal (see
        autonomous_reverse_prune) until the next startup backfill re-embeds it
        -- a silent blind spot. 30 days covers any realistic reversal window at
        negligible storage cost.

        Pass None to purge regardless of age.

        Compared on date(archived_at) rather than a raw string compare:
        archived_at is stored via isoformat() ("...T...") while SQLite's
        datetime() emits a space separator, so a same-day string comparison
        would misorder. date() normalizes both.

        Returns the number of embedding rows deleted.
        """
        with self._conn.transaction():
            if older_than_days is None:
                cur = self._conn.execute(
                    "DELETE FROM memory_embeddings WHERE id IN "
                    "(SELECT id FROM memories WHERE archived=1)"
                )
            else:
                cur = self._conn.execute(
                    "DELETE FROM memory_embeddings WHERE id IN "
                    "(SELECT id FROM memories WHERE archived=1 "
                    " AND archived_at IS NOT NULL "
                    " AND date(archived_at) < date('now', ?))",
                    (f"-{int(older_than_days)} days",),
                )
            deleted = cur.rowcount
            self._conn.commit()
        return deleted

    # -------------------------------------------------------------------------
    # Memories — read
    # -------------------------------------------------------------------------

    def _temporal_filter(self, as_of: str | None = None, table_alias: str = "") -> tuple[str, list[Any]]:
        """Construct WHERE clause and parameter list for bi-temporal filtering.

        - When as_of is None (current recall):
          Filters for currently active memories that have not ceased validity:
          archived = 0 AND (valid_from IS NULL OR valid_from <= now) AND (valid_until IS NULL OR valid_until > now) AND (expires_at IS NULL OR expires_at > now).
        - When as_of is an ISO timestamp (historical epistemic time travel):
          Reconstructs what the agent believed was true as of that timestamp:
          created_at <= as_of AND (archived = 0 OR (archived_at IS NOT NULL AND archived_at > as_of)) AND (valid_from IS NULL OR valid_from <= as_of) AND (valid_until IS NULL OR valid_until > as_of) AND (expires_at IS NULL OR expires_at > as_of).
        """
        prefix = f"{table_alias}." if table_alias else ""
        if as_of is None:
            now_str = datetime.now().isoformat()
            clause = (
                f"{prefix}archived = 0 AND "
                f"({prefix}valid_from IS NULL OR {prefix}valid_from <= ?) AND "
                f"({prefix}valid_until IS NULL OR {prefix}valid_until > ?) AND "
                f"({prefix}expires_at IS NULL OR {prefix}expires_at > ?)"
            )
            return clause, [now_str, now_str, now_str]
        else:
            norm_as_of = as_of.strip()
            try:
                datetime.fromisoformat(norm_as_of.replace("Z", "+00:00"))
            except Exception as e:
                raise ValueError(f"Invalid ISO timestamp for as_of: {as_of}") from e

            clause = (
                f"{prefix}created_at <= ? AND "
                f"({prefix}archived = 0 OR ({prefix}archived_at IS NOT NULL AND {prefix}archived_at > ?)) AND "
                f"({prefix}valid_from IS NULL OR {prefix}valid_from <= ?) AND "
                f"({prefix}valid_until IS NULL OR {prefix}valid_until > ?) AND "
                f"({prefix}expires_at IS NULL OR {prefix}expires_at > ?)"
            )
            return clause, [norm_as_of, norm_as_of, norm_as_of, norm_as_of, norm_as_of]

    def get_memories(self, profile: str, category: str = None,
                     max_tokens: int = None, min_confidence: float = 0.0,
                     as_of: str | None = None) -> list[dict]:
        """Return active memories, ranked by relevance_score desc.
        
        Supports bi-temporal historical time travel via optional `as_of` ISO timestamp.
        """
        t_clause, t_params = self._temporal_filter(as_of)
        sql = f"SELECT * FROM memories WHERE profile=? AND {t_clause} AND confidence>=?"
        params = [profile, *t_params, min_confidence]
        if category:
            sql += " AND category=?"
            params.append(category)
        sql += " ORDER BY relevance_score DESC"
        rows = self._conn.execute(sql, params).fetchall()
        mems = [self._row_to_dict(r) for r in rows]

        if max_tokens:
            budget, result = 0, []
            for m in mems:
                tc = m["token_count"]
                if budget + tc <= max_tokens:
                    result.append(m)
                    budget += tc
            return result
        return mems

    def search(self, profile: str, query: str, category: str = None,
               limit: int = 5, max_tokens: int = 800, min_confidence: float = 0.0,
               importance_boost: bool = True, as_of: str | None = None,
               **kwargs) -> list[dict]:
        """FTS5 BM25 search with token budget.

        When BM25 returns no active results the query is re-run against archived
        memories so that queries using an obsolete term (e.g. an old employer
        name) can surface the replacement belief via the counter-signal path
        (Fix 4: counter-signal retrieval). Suppressed during as_of time-travel.

        When *importance_boost* is True (default), a second pass queries the DB
        for high-importance beliefs that fit in remaining budget but were not
        returned by BM25 (Fix 3). Set to False in internal callers (e.g. the
        search_hybrid BM25 leg) where the outer RRF ranking handles prioritisation.
        """
        # Sanitize each term for FTS5
        terms = [t for t in query.split() if len(t) > 1]
        if not terms:
            return []
        safe_query = " OR ".join(f'"{t}"' for t in terms)

        t_clause, t_params = self._temporal_filter(as_of, table_alias="m")
        sql = f"""
            SELECT m.*, bm25(memories_fts) AS bm25_score
            FROM memories_fts
            JOIN memories m ON memories_fts.rowid = m.rowid
            WHERE memories_fts MATCH ?
              AND m.profile = ?
              AND {t_clause}
              AND m.confidence >= ?
        """
        params = [safe_query, profile, *t_params, min_confidence]
        if category:
            sql += " AND m.category = ?"
            params.append(category)
        sql += " ORDER BY bm25_score LIMIT ?"
        params.append(limit * 3)  # over-fetch, then trim by token budget

        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as fts_err:
            logging.warning("FTS5 parse error for query %r: %s — falling back to LIKE search", query, fts_err)
            like_pattern = f"%{query}%"
            t_clause_bare, t_params_bare = self._temporal_filter(as_of)
            like_sql = (
                f"SELECT * FROM memories WHERE profile=? AND {t_clause_bare} AND confidence>=? AND content LIKE ?"
            )
            like_params = [profile, *t_params_bare, min_confidence, like_pattern]
            if category:
                like_sql += " AND category=?"
                like_params.append(category)
            like_sql += " LIMIT ?"
            like_params.append(limit * 3)
            rows = self._conn.execute(like_sql, like_params).fetchall()

        # Fix 4: counter-signal retrieval — when BM25 found nothing in active
        # memories, check whether any archived (superseded) memories matched the
        # query terms and, if so, surface their replacements.
        # Only run for current recall (suppressed for historical as_of queries).
        if not rows and as_of is None:
            archived_rows = self._conn.execute(
                "SELECT DISTINCT superseded_by FROM memories "
                "WHERE profile=? AND archived=1 AND superseded_by IS NOT NULL "
                "AND content LIKE ?",
                (profile, f"%{query.split()[0]}%" if query.split() else "%")
            ).fetchall()
            replacement_ids = [
                r["superseded_by"] for r in archived_rows if r["superseded_by"]
            ]
            if replacement_ids:
                placeholders = ",".join("?" * len(replacement_ids))
                repl_rows = self._conn.execute(
                    f"SELECT * FROM memories WHERE id IN ({placeholders}) AND archived=0",
                    replacement_ids
                ).fetchall()
                counter_results = []
                for row in repl_rows:
                    m = self._row_to_dict(row)
                    # match_score=0.0: no direct token hit; counter_signal marks
                    # the result as retrieved via supersession chain, not BM25.
                    m["match_score"] = 0.0
                    m["counter_signal"] = True
                    counter_results.append(m)
                return counter_results

        # Main token-budget trim: walk ranked list in BM25 order, admitting
        # memories until the budget is exhausted.
        pre_trim: list[dict] = []
        results, tokens_used = [], 0
        for row in rows:
            m = self._row_to_dict(row)
            m.pop("bm25_score", None)
            m["match_score"] = _jaccard_similarity(query, m["content"])
            pre_trim.append(m)
            if tokens_used + m["token_count"] <= max_tokens:
                results.append(m)
                tokens_used += m["token_count"]
            if len(results) >= limit:
                break

        # Fix 3: importance-aware budget second pass
        admitted_ids = {m["id"] for m in results}
        remaining = max_tokens - tokens_used
        if importance_boost and remaining > 0 and len(results) < limit:
            t_clause_imp, t_params_imp = self._temporal_filter(as_of)
            high_rows = self._conn.execute(
                f"SELECT * FROM memories "
                f"WHERE profile=? AND {t_clause_imp} AND importance='high' "
                f"  AND token_count <= ? "
                f"  AND confidence >= ? "
                f"ORDER BY relevance_score DESC "
                f"LIMIT ?",
                (profile, *t_params_imp, remaining, min_confidence, limit * 2)
            ).fetchall()
            for row in high_rows:
                m = self._row_to_dict(row)
                if m["id"] in admitted_ids:
                    continue
                if tokens_used + m["token_count"] <= max_tokens:
                    m["match_score"] = _jaccard_similarity(query, m["content"])
                    results.append(m)
                    tokens_used += m["token_count"]
                    admitted_ids.add(m["id"])
                if len(results) >= limit:
                    break

        return results


    def boost_batch(self, profile: str, ids: list,
                    boost: float = 0.1) -> None:
        """Boost relevance_score for multiple memories in a single commit.

        Boosts all accessed memories at once (issue #12): executemany + a single
        conn.commit() instead of one UPDATE+commit per result.
        """
        if not ids:
            return
        today = datetime.now().isoformat()
        with self._conn.transaction():
            self._conn.executemany(
                """UPDATE memories
                   SET access_count = access_count + 1,
                       last_accessed = ?,
                       relevance_score = MIN(relevance_score + ?, 1.0)
                   WHERE id = ? AND profile = ?""",
                [(today, boost, mid, profile) for mid in ids]
            )
            self._conn.commit()

    # -------------------------------------------------------------------------
    # Pruning
    # -------------------------------------------------------------------------

    def auto_prune(self, profile: str, threshold: float = 0.15) -> list[str]:
        """Archive memories whose decay-adjusted score is below threshold."""
        now = datetime.now()
        rows = self._conn.execute(
            "SELECT id, content, token_count, relevance_score, importance, access_count, created_at "
            "FROM memories WHERE profile=? AND archived=0", (profile,)
        ).fetchall()

        to_archive = []
        for row in rows:
            score = effective_score(dict(row), now)
            if score < threshold:
                to_archive.append(row)

        archived_ids = []
        if to_archive:
            now_str = now.isoformat()
            from db.pruner import _log_decision
            with self._conn.transaction():
                for row in to_archive:
                    mid = row["id"]
                    self._conn.execute(
                        "UPDATE memories SET archived=1, archived_at=?, "
                        "archive_reason='auto_prune_low_score' WHERE id=?",
                        (now_str, mid)
                    )
                    _log_decision(
                        self._conn, profile, "auto_prune_low_score", "archive",
                        {"candidate_id": mid, "superseded_by": None},
                        "auto_archived", row["token_count"], "budget_eviction", now_str, row["content"]
                    )
                    archived_ids.append(mid)
                
                self._conn.execute(
                    "UPDATE pruner_rules SET auto_count=auto_count+?, updated_at=? WHERE rule_name='auto_prune_low_score'",
                    (len(to_archive), now_str)
                )
                self._conn.commit()
            self._embedding_cache.invalidate(profile)
        return archived_ids

    # -------------------------------------------------------------------------
    # Access log
    # -------------------------------------------------------------------------

    def log_access(self, action: str, profile: str,
                   details: str = "", tokens_served: int = 0) -> None:
        self._conn.execute(
            "INSERT INTO access_log(ts,action,profile,details,tokens_served) "
            "VALUES(?,?,?,?,?)",
            (datetime.now().isoformat(), action, profile, details, tokens_served)
        )
        self._conn.commit()

    def get_access_log(self, limit: int = 50) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM access_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_access_log_count(self) -> int:
        """Return total number of rows in access_log."""
        return self._conn.execute(
            "SELECT COUNT(*) FROM access_log"
        ).fetchone()[0]

    def get_access_log_token_summary(self) -> dict:
        """Return total tokens served and a per-profile breakdown from access_log."""
        total_served = self._conn.execute(
            "SELECT COALESCE(SUM(tokens_served), 0) FROM access_log"
        ).fetchone()[0]
        served_by_profile = {}
        for row in self._conn.execute(
            "SELECT profile, SUM(tokens_served) as t FROM access_log GROUP BY profile"
        ).fetchall():
            served_by_profile[row["profile"]] = row["t"] or 0
        return {"total_served": total_served, "by_profile": served_by_profile}

    def get_archived_stats(self, profile: str) -> dict:
        """Return count and total tokens for archived memories in a profile."""
        row = self._conn.execute(
            "SELECT COUNT(*) as c, COALESCE(SUM(token_count), 0) as t "
            "FROM memories WHERE profile=? AND archived=1", (profile,)
        ).fetchone()
        return {"count": row["c"], "tokens": row["t"]}

    def get_tokens_served(self, profile: str) -> int:
        """Return total tokens_served from access_log for a profile."""
        return self._conn.execute(
            "SELECT COALESCE(SUM(tokens_served), 0) FROM access_log WHERE profile=?",
            (profile,)
        ).fetchone()[0]

    # -------------------------------------------------------------------------
    # Analytics events (issue #8: replaces analytics.json)
    # -------------------------------------------------------------------------

    def log_analytics_event(self, tokens_served: int, memories_returned: int,
                            model: str = "claude", profile: str = "default",
                            operation: str = "get_memory") -> None:
        """Insert one analytics event row. Errors go to stderr — never silently swallowed."""
        import uuid as _uuid
        now = datetime.now()
        try:
            self._conn.execute(
                "INSERT INTO analytics_events"
                "(id, session_date, tokens_served, memories_returned, model, operation, profile, created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (
                    f"ae_{_uuid.uuid4().hex[:8]}",
                    now.strftime("%Y-%m-%d"),
                    tokens_served,
                    memories_returned,
                    model,
                    operation,
                    profile,
                    now.isoformat(),
                )
            )
            self._conn.commit()
        except Exception as exc:
            logging.warning("log_analytics_event failed: %s", exc)

    def get_analytics_summary(self, since_days: int = 30) -> dict:
        """Return daily_stats, by_model, by_operation aggregations via SQL GROUP BY.

        Mirrors the dict shape that analytics.py previously read from analytics.json
        so the UI can be updated with a minimal diff.
        """
        from datetime import timedelta
        cutoff = (datetime.now() - timedelta(days=since_days)).strftime("%Y-%m-%d")

        daily_rows = self._conn.execute(
            """SELECT session_date,
                      SUM(tokens_served)     AS tokens_served,
                      COUNT(*)               AS sessions,
                      SUM(memories_returned) AS memories_returned
               FROM analytics_events
               WHERE session_date >= ?
               GROUP BY session_date
               ORDER BY session_date""",
            (cutoff,)
        ).fetchall()
        daily_stats = {
            r["session_date"]: {
                "tokens_served": r["tokens_served"] or 0,
                "sessions": r["sessions"] or 0,
                "memories_returned": r["memories_returned"] or 0,
            }
            for r in daily_rows
        }

        model_rows = self._conn.execute(
            """SELECT model,
                      SUM(tokens_served) AS tokens,
                      COUNT(*)           AS sessions
               FROM analytics_events
               WHERE session_date >= ?
               GROUP BY model""",
            (cutoff,)
        ).fetchall()
        by_model = {
            r["model"]: {"tokens": r["tokens"] or 0, "sessions": r["sessions"] or 0}
            for r in model_rows
        }

        op_rows = self._conn.execute(
            """SELECT operation,
                      SUM(tokens_served) AS tokens,
                      COUNT(*)           AS count
               FROM analytics_events
               WHERE session_date >= ?
               GROUP BY operation""",
            (cutoff,)
        ).fetchall()
        by_operation = {
            r["operation"]: {"tokens": r["tokens"] or 0, "count": r["count"] or 0}
            for r in op_rows
        }

        return {
            "daily_stats": daily_stats,
            "by_model": by_model,
            "by_operation": by_operation,
        }

    def get_rule_confidence_after(self, queue_id: str) -> dict | None:
        """Return rule_name and confidence for the pruner_rule linked to a queue item."""
        row = self._conn.execute(
            """SELECT pruner_rules.rule_name, pruner_rules.confidence FROM pruner_rules
            JOIN prune_queue ON pruner_rules.rule_name = prune_queue.rule_name
               WHERE prune_queue.id = ?""",
            (queue_id,)
        ).fetchone()
        if row is None:
            return None
        return {"rule_name": row["rule_name"], "confidence": row["confidence"]}

    # -------------------------------------------------------------------------
    # Stats
    # -------------------------------------------------------------------------

    def token_stats(self, profile: str) -> dict:
        row = self._conn.execute(
            """SELECT COUNT(*) as count, SUM(token_count) as total,
                      AVG(token_count) as avg
               FROM memories WHERE profile=? AND archived=0""", (profile,)
        ).fetchone()
        by_cat = {}
        for r in self._conn.execute(
            "SELECT category, SUM(token_count) as t FROM memories "
            "WHERE profile=? AND archived=0 GROUP BY category", (profile,)
        ).fetchall():
            by_cat[r["category"]] = r["t"] or 0
        return {
            "memory_count": row["count"] or 0,
            "total_tokens": row["total"] or 0,
            "avg_tokens_per_memory": int(row["avg"] or 0),
            "by_category": by_cat,
        }

    # -------------------------------------------------------------------------
    # Phase 4: Embeddings + hybrid search
    # -------------------------------------------------------------------------

    def _get_embed_model(self):
        """Lazy-load FastEmbed model once per process (thread-safe)."""
        if self._embed_model is None:
            with self._embed_lock:
                if self._embed_model is None:
                    from fastembed import TextEmbedding
                    # Pin the model cache to a persistent location. FastEmbed's
                    # default is tempfile.gettempdir()/fastembed_cache, which on
                    # macOS is /var/folders/.../T/ — purged after ~3 days of
                    # inactivity. A search landing mid-re-download then fails
                    # with a transient "utf-8 codec can't decode" error.
                    self._embed_model = TextEmbedding(
                        "BAAI/bge-small-en-v1.5",
                        cache_dir=str(Path.home() / ".cache" / "fastembed"),
                    )
        return self._embed_model

    @functools.lru_cache(maxsize=64)
    def _embed_query_cached(self, query: str) -> list[float]:
        return self._embed_texts([query])[0]

    def _embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Return list of 384-dim float vectors."""
        model = self._get_embed_model()
        return [v.tolist() for v in model.embed(texts)]

    def _embed_one(self, memory_id: str, profile: str, content: str) -> bool:
        """Embed and persist a single memory's vector. Fail-soft (issue #5):
        if fastembed is unavailable or inference fails, the memory still
        exists and FTS search still works — semantic search just won't see
        it until the next backfill. Returns True on success."""
        try:
            vec = self._embed_texts([content])[0]
            # Guard against the memory having been deleted while embedding
            with self._conn.transaction():
                exists = self._conn.execute(
                    "SELECT 1 FROM memories WHERE id=?", (memory_id,)
                ).fetchone()
                if exists:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO memory_embeddings(id, profile, vector) "
                        "VALUES(?,?,?)",
                        (memory_id, profile, _pack_vector(vec))
                    )
                    self._conn.commit()
            # Autonomous background semantic near-neighbor edge linking
            self._auto_link_semantic(memory_id, profile, vec)
            # Autonomous relation & triple mining in background
            # Guarded against multi-connection write bursts: only trigger background
            # mining if entity tags are present on the memory.
            try:
                tag_row = self._conn.execute("SELECT tags FROM memories WHERE id=?", (memory_id,)).fetchone()
                if tag_row and tag_row["tags"]:
                    tags = json.loads(tag_row["tags"]) if isinstance(tag_row["tags"], str) else tag_row["tags"]
                    if any(isinstance(t, str) and t.startswith("entity:") for t in tags):
                        self.mine_relations(memory_id, profile=profile, auto_link=True)
            except Exception as e:
                logger.debug("Background relation mining failed for %s: %s", memory_id, e)
            return True
        except Exception as e:
            import sys
            print(f"[memorybridge] embed failed for {memory_id}: {e}",
                  file=sys.stderr)
            return False

    def _embed_and_cleanup(self, mid: str, profile: str, content: str) -> None:
        """Wrapper around _embed_one that removes thread from pending set."""
        try:
            self._embed_one(mid, profile, content)
        finally:
            with self._pending_embed_lock:
                self._pending_embeds.discard(threading.current_thread())

    def drain_embeds(self, timeout: float = 3.0) -> None:
        """Block until all pending embed threads finish, or timeout.

        Call before os._exit(0) in the SIGTERM handler to avoid leaving
        orphaned memory_embeddings rows that trigger backfill on restart.
        """
        with self._pending_embed_lock:
            threads = list(self._pending_embeds)
        if not threads:
            return
        per_thread = timeout / max(len(threads), 1)
        for t in threads:
            t.join(timeout=per_thread)

    def _backfill_missing_embeddings(self) -> int:
        """Embed all active memories that have no vector (issue #5).
        Runs on a background thread at startup; fail-soft."""
        try:
            rows = self._conn.execute(
                """SELECT m.id, m.profile, m.content FROM memories m
                   LEFT JOIN memory_embeddings e ON m.id = e.id
                   WHERE m.archived = 0 AND e.id IS NULL"""
            ).fetchall()
            if not rows:
                return 0
            texts = [r["content"] for r in rows]
            vectors = self._embed_texts(texts)
            with self._conn.transaction():
                self._conn.executemany(
                    "INSERT OR REPLACE INTO memory_embeddings(id, profile, vector) "
                    "VALUES(?,?,?)",
                    [(r["id"], r["profile"], _pack_vector(v))
                     for r, v in zip(rows, vectors)]
                )
                self._conn.commit()
            import sys
            print(f"[memorybridge] backfilled {len(rows)} missing embeddings",
                  file=sys.stderr)
            return len(rows)
        except Exception as e:
            import sys
            print(f"[memorybridge] embedding backfill skipped: {e}",
                  file=sys.stderr)
            return 0

    def _ensure_maintenance(self) -> None:
        """Idempotent DB maintenance run at construction: add indexes that were
        introduced after a DB was first created (#75/#125), and trim old log
        rows so access_log/analytics_events/pruner_log/prune_queue don't grow
        without bound (#75). Retention window: MEMORYBRIDGE_LOG_RETENTION_DAYS
        (default 90; set 0 to keep everything)."""
        for ddl in (
            "CREATE INDEX IF NOT EXISTS idx_access_profile ON access_log(profile)",
            "CREATE INDEX IF NOT EXISTS idx_access_ts ON access_log(ts)",
            "CREATE INDEX IF NOT EXISTS idx_analytics_model ON analytics_events(model)",
            "CREATE INDEX IF NOT EXISTS idx_prune_queue_candidate ON prune_queue(candidate_id, resolved)",
            "CREATE INDEX IF NOT EXISTS idx_pruner_log_candidate ON pruner_log(candidate_id)",
            """CREATE TABLE IF NOT EXISTS memory_edges (
                id           TEXT PRIMARY KEY,
                source_id    TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                target_id    TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
                relation     TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                why          TEXT,
                provenance   TEXT,
                confirmed_by TEXT,
                confirmed_at TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_edge_source ON memory_edges(source_id)",
            "CREATE INDEX IF NOT EXISTS idx_edge_target ON memory_edges(target_id)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_edge_unique ON memory_edges(source_id, target_id, relation)",
        ):
            try:
                self._conn.execute(ddl)
            except Exception:
                pass  # table may not exist on a very old DB — harmless

        # Temporal-validity columns (supersession) for DBs created before they
        # existed. SQLite has no ADD COLUMN IF NOT EXISTS, so check first.
        try:
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(memories)").fetchall()}
            if "valid_from" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN valid_from TEXT")
            if "valid_until" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN valid_until TEXT")
            if "superseded_by" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN superseded_by TEXT")
            if "source" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN source TEXT")
            if "client_name" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN client_name TEXT")
            if "confidence" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN confidence REAL NOT NULL DEFAULT 1.0")
            if "expires_at" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN expires_at TEXT")
            if "status" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
            # v5.1: Belief injection + provenance + edit history
            if "why_it_matters" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN why_it_matters TEXT")
            if "origin_type" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN origin_type TEXT")
            if "origin_file" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN origin_file TEXT")
            if "edit_history" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN edit_history TEXT NOT NULL DEFAULT '[]'")
            if "provenance_tier" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN provenance_tier TEXT")
            if "writer" not in cols:
                self._conn.execute("ALTER TABLE memories ADD COLUMN writer TEXT")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS stale_claims ("
                "id TEXT PRIMARY KEY, memory_id TEXT NOT NULL, superseded_by TEXT, "
                "profile TEXT NOT NULL, phrase TEXT NOT NULL, created_at TEXT NOT NULL)")
            # Edge reason/provenance columns for DBs created before they
            # existed. Legacy rows keep why/provenance NULL: unknown basis,
            # never silently upgraded to asserted.
            edge_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(memory_edges)").fetchall()}
            for col in ("why", "provenance", "confirmed_by", "confirmed_at"):
                if edge_cols and col not in edge_cols:
                    self._conn.execute(f"ALTER TABLE memory_edges ADD COLUMN {col} TEXT")
            pruner_log_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(pruner_log)").fetchall()}
            if pruner_log_cols and "content" not in pruner_log_cols:
                self._conn.execute("ALTER TABLE pruner_log ADD COLUMN content TEXT")
        except Exception:
            pass
        try:
            days = int(os.environ.get("MEMORYBRIDGE_LOG_RETENTION_DAYS", "90"))
        except ValueError:
            days = 90
        if days > 0:
            cutoff = (datetime.now() - timedelta(days=days)).isoformat()
            # pruner_log is exempt (#175): it's the only durable record of what
            # an auto-deletion destroyed. access_log/analytics_events are
            # high-volume telemetry where 90 days is the right tradeoff;
            # pruner_log is a low-volume audit trail of irreversible actions
            # and should outlive the DELETE it describes.
            for sql, params in (
                ("DELETE FROM access_log WHERE ts < ?", (cutoff,)),
                ("DELETE FROM analytics_events WHERE created_at < ?", (cutoff,)),
                ("DELETE FROM prune_queue WHERE resolved=1 AND resolved_at IS NOT NULL AND resolved_at < ?", (cutoff,)),
            ):
                try:
                    self._conn.execute(sql, params)
                except Exception:
                    pass
        try:
            self._conn.commit()
        except Exception:
            pass

        self._migrate_embeddings_v2()

    def _migrate_embeddings_v2(self) -> None:
        """One-time hygiene for issue #181 (P2-1), run on EVERY construction —
        unlike the fresh-DB-only purge in __init__ (#4), this repairs DBs that
        were already initialized before this fix existed, which is exactly the
        case that let 440/1144 embedding rows sit orphaned forever (the old
        purge only ran inside ``if not already_init``, a branch an existing DB
        never takes again). Two independent problems, both idempotent:

        1. Purge memory_embeddings rows whose parent memory no longer exists.
           FK ON DELETE CASCADE only fires for deletes that happen *after*
           ``PRAGMA foreign_keys=ON`` was set on the deleting connection; rows
           orphaned before that (or by any out-of-band write) are permanent
           without an explicit sweep like this one.
        2. Convert any vector still stored as JSON text (pre-BLOB rows) to a
           packed float32 BLOB, so every row benefits from the parse-free read
           path in search_semantic regardless of which version wrote it.

        Guarded by a meta flag per logical migration step so a large table
        doesn't get re-scanned on every process start once it's clean.
        """
        try:
            purged_flag = self._conn.execute(
                "SELECT value FROM meta WHERE key='embeddings_orphan_purge_v1'"
            ).fetchone()
            if not purged_flag:
                cur = self._conn.execute(
                    "DELETE FROM memory_embeddings "
                    "WHERE id NOT IN (SELECT id FROM memories)"
                )
                purged = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta VALUES('embeddings_orphan_purge_v1', ?)",
                    (datetime.now().isoformat(),)
                )
                self._conn.commit()
                if purged:
                    import sys
                    print(f"[memorybridge] purged {purged} orphaned embedding rows",
                          file=sys.stderr)
        except Exception as e:
            logger.warning("Orphan embedding purge skipped: %s", e)

        try:
            blob_flag = self._conn.execute(
                "SELECT value FROM meta WHERE key='embeddings_blob_migration_v1'"
            ).fetchone()
            if not blob_flag:
                rows = self._conn.execute(
                    "SELECT id, vector FROM memory_embeddings"
                ).fetchall()
                converted = 0
                with self._conn.transaction():
                    for row in rows:
                        v = row["vector"]
                        if isinstance(v, str):
                            try:
                                vec = json.loads(v)
                            except (json.JSONDecodeError, TypeError):
                                continue
                            if isinstance(vec, list):
                                self._conn.execute(
                                    "UPDATE memory_embeddings SET vector=? WHERE id=?",
                                    (_pack_vector(vec), row["id"])
                                )
                                converted += 1
                    self._conn.execute(
                        "INSERT OR REPLACE INTO meta VALUES('embeddings_blob_migration_v1', ?)",
                        (datetime.now().isoformat(),)
                    )
                    self._conn.commit()
                if converted:
                    import sys
                    print(f"[memorybridge] migrated {converted} embedding rows from JSON to BLOB",
                          file=sys.stderr)
        except Exception as e:
            logger.warning("Embedding BLOB migration skipped: %s", e)

    def embeddings_available(self) -> bool:
        """True if the embedding model can actually embed text. Used as an
        ingestion pre-flight: if this is False, semantic dedup is unavailable
        and the pipeline should fail-fast (rather than pollute the store with
        duplicates) unless the caller explicitly opts into degraded mode."""
        try:
            self._embed_texts(["probe"])
            return True
        except Exception as e:
            logger.error("Embedding model unavailable: %s", e)
            return False

    def count_unembedded(self, profile: str) -> int:
        """Number of active memories in a profile that have no stored embedding
        (e.g. added during an embedding-model outage). These need a
        build_embeddings() sweep to restore semantic search."""
        return self._conn.execute(
            "SELECT COUNT(*) FROM memories m WHERE m.profile=? AND m.archived=0 "
            "AND NOT EXISTS (SELECT 1 FROM memory_embeddings e WHERE e.id=m.id)",
            (profile,),
        ).fetchone()[0]

    def build_embeddings(self, profile: str) -> int:
        """
        Compute and persist embeddings for all active memories in a profile.
        Returns count of embeddings written.
        Idempotent — re-running updates existing rows.
        """
        rows = self._conn.execute(
            "SELECT id, content FROM memories WHERE profile=? AND archived=0",
            (profile,)
        ).fetchall()
        if not rows:
            return 0

        ids = [r["id"] for r in rows]
        texts = [r["content"] for r in rows]
        vectors = self._embed_texts(texts)

        self._conn.executemany(
            "INSERT OR REPLACE INTO memory_embeddings(id, profile, vector) VALUES(?,?,?)",
            [(mid, profile, _pack_vector(vec)) for mid, vec in zip(ids, vectors)]
        )
        self._conn.commit()
        self._embedding_cache.invalidate(profile)
        return len(ids)

    def _cosine_similarity(self, a: list[float], b: list[float]) -> float:
        """Fast cosine similarity using numpy. Returns 0.0 on a shape mismatch
        rather than raising, so a stale-dimension vector can't crash a search."""
        if len(a) != len(b):
            return 0.0
        import numpy as np
        va, vb = np.array(a, dtype=np.float32), np.array(b, dtype=np.float32)
        denom = np.linalg.norm(va) * np.linalg.norm(vb)
        return float(np.dot(va, vb) / denom) if denom > 0 else 0.0

    def search_semantic(self, profile: str, query: str,
                        limit: int = 5, max_tokens: int = 800,
                        min_confidence: float = 0.0,
                        as_of: str | None = None) -> list[dict]:
        """
        Vector cosine-similarity search against stored embeddings.
        Falls back to FTS5 if no embeddings have been built for this profile.
        Supports bi-temporal as_of historical time travel.
        """
        # Check embeddings exist for this profile
        count = self._conn.execute(
            "SELECT COUNT(*) FROM memory_embeddings WHERE profile=?", (profile,)
        ).fetchone()[0]
        if count == 0:
            return self.search(profile, query, limit=limit, max_tokens=max_tokens,
                               min_confidence=min_confidence, as_of=as_of)

        # Embed query. If the embedding model can't load (fastembed missing,
        # download failed), DON'T let the exception propagate — callers (merger,
        # router) catch it and return [], which silently disables dedup and
        # conflict detection and floods the store with duplicates. Degrade to
        # keyword/FTS search instead: weaker, but still catches duplicates.
        try:
            q_vec = self._embed_query_cached(query)
        except Exception as e:
            logger.error("Embedding model unavailable (%s) — falling back to "
                         "keyword search; semantic dedup is degraded.", e)
            return self.search(profile, query, limit=limit, max_tokens=max_tokens,
                               min_confidence=min_confidence, as_of=as_of)
        q_len = len(q_vec)

        # Score by cosine similarity. Collect usable same-dimension vectors into
        # one matrix and score them with a single vectorized matmul instead of a
        # Python-level cosine call per row (#54). Stale/unparseable vectors are
        # skipped (dimension guard, #52) so a model change can't crash search.
        import numpy as np
        
        cached = self._embedding_cache.get(profile) if as_of is None else None
        if cached is not None:
            ids, confidences, M = cached
            mismatched = 0
        else:
            t_clause, t_params = self._temporal_filter(as_of, table_alias="m")
            rows = self._conn.execute(
                f"SELECT e.id, e.vector, m.confidence FROM memory_embeddings e "
                f"JOIN memories m ON m.id = e.id "
                f"WHERE e.profile=? AND {t_clause}",
                (profile, *t_params)
            ).fetchall()

            ids: list[str] = []
            confidences: list[float] = []
            mat: list[list[float]] = []
            mismatched = 0
            for row in rows:
                vec = _unpack_vector(row["vector"])
                if not isinstance(vec, list) or len(vec) != q_len:
                    mismatched += 1
                    continue
                ids.append(row["id"])
                confidences.append(float(row["confidence"]))
                mat.append(vec)
            
            if mat:
                M = np.asarray(mat, dtype=np.float32)
                if as_of is None:
                    self._embedding_cache.set(profile, ids, confidences, M)
            else:
                M = np.array([])

        # Performance optimization (Issue #211):
        # When profile vector count is large (> MAX_EXACT_SEMANTIC_THRESHOLD),
        # pre-filter candidate IDs using indexed SQL constraints (FTS5 matches +
        # top active relevance) to bound matmul size to O(K) instead of O(N).
        candidate_id_set: set[str] | None = None

        if len(ids) > MAX_EXACT_SEMANTIC_THRESHOLD:
            cand_ids: set[str] = set()
            # 1. Lexical hits from FTS5
            words = [w for w in re.findall(r"\b\w+\b", query) if len(w) > 2]
            if words:
                fts_query = " OR ".join(f'"{w}"' for w in words[:10])
                try:
                    fts_rows = self._conn.execute(
                        "SELECT m.id FROM memories_fts f JOIN memories m ON m.rowid = f.rowid "
                        "WHERE memories_fts MATCH ? AND m.profile = ? AND m.archived = 0 "
                        "LIMIT 500",
                        (fts_query, profile),
                    ).fetchall()
                    cand_ids.update(r[0] for r in fts_rows)
                except Exception:
                    pass

            # 2. High-relevance / recent active memories
            top_active = self._conn.execute(
                "SELECT id FROM memories WHERE profile=? AND archived=0 "
                "ORDER BY relevance_score DESC, created_at DESC LIMIT 500",
                (profile,),
            ).fetchall()
            cand_ids.update(r[0] for r in top_active)

            if cand_ids:
                candidate_id_set = cand_ids

        # Filter by min_confidence (and candidate pre-filter when dataset is large)
        if len(ids) > 0 and len(M) > 0:
            if candidate_id_set is not None:
                keep_idx = [i for i, mid in enumerate(ids)
                            if mid in candidate_id_set and confidences[i] >= min_confidence]
            else:
                keep_idx = [i for i, conf in enumerate(confidences) if conf >= min_confidence]
            if not keep_idx:
                return []
            ids_filtered = [ids[i] for i in keep_idx]
            M_filtered = M[keep_idx]
        else:
            ids_filtered = []
            M_filtered = np.array([])

        scored = []
        if len(ids_filtered) > 0 and len(M_filtered) > 0:
            q = np.asarray(q_vec, dtype=np.float32)
            q_norm = float(np.linalg.norm(q))
            if q_norm > 0:
                denom = np.linalg.norm(M_filtered, axis=1) * q_norm
                sims = np.divide(M_filtered @ q, denom,
                                 out=np.zeros(len(M_filtered), dtype=np.float32),
                                 where=denom > 0)
                scored = list(zip(ids_filtered, sims.tolist()))

        if mismatched:
            logger.warning(
                "search_semantic: %d/%d embeddings for profile '%s' have a stale "
                "dimension (current=%d) and were skipped — rebuild with "
                "build_embeddings(profile).", mismatched, len(rows), profile, q_len)
        if not scored:
            # Every stored vector is unusable (e.g. model changed) — don't return
            # an empty result set; degrade to keyword/FTS search.
            return self.search(profile, query, limit=limit, max_tokens=max_tokens,
                               min_confidence=min_confidence, as_of=as_of)

        # Sort descending by similarity
        scored.sort(key=lambda x: x[1], reverse=True)
        top_ids = [mid for mid, _ in scored[:limit * 2]]

        if not top_ids:
            return []

        # Fetch full memory rows for top IDs
        t_clause_final, t_params_final = self._temporal_filter(as_of)
        placeholders = ",".join("?" * len(top_ids))
        mem_rows = self._conn.execute(
            f"SELECT * FROM memories WHERE id IN ({placeholders}) AND {t_clause_final}",
            (*top_ids, *t_params_final)
        ).fetchall()

        # Re-rank in similarity order
        mem_by_id = {r["id"]: self._row_to_dict(r) for r in mem_rows}
        sim_by_id = {mid: sim for mid, sim in scored}
        results, tokens_used = [], 0
        for mid, _ in scored:
            if mid not in mem_by_id:
                continue
            m = mem_by_id[mid]
            m["match_score"] = sim_by_id[mid]
            if tokens_used + m["token_count"] <= max_tokens:
                results.append(m)
                tokens_used += m["token_count"]
            if len(results) >= limit:
                break
        return results

    def search_hybrid(self, profile: str, query: str,
                      category: str = None,
                      limit: int = 5, max_tokens: int = 800,
                      recency_boost: bool = True,
                      include_related: bool = False,
                      min_confidence: float = 0.0,
                      as_of: str | None = None) -> list[dict]:
        """
        Reciprocal Rank Fusion of FTS5 BM25 + semantic cosine results.
        RRF score = sum(1 / (60 + rank)) across both lists.
        Falls back to FTS5-only if no embeddings built.

        *recency_boost* — when True (default), applies recency weighting.
        *include_related* — when True (default), expands results with
        entity-tag-related memories.
        *min_confidence* — filter out memories below confidence threshold.
        *as_of* — optional ISO timestamp for historical epistemic time travel.
        """
        import concurrent.futures
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            kw_future = pool.submit(self.search, profile, query, category=category,
                                    limit=limit * 2, max_tokens=max_tokens * 2,
                                    min_confidence=min_confidence,
                                    importance_boost=False, as_of=as_of)
            sem_future = pool.submit(self.search_semantic, profile, query, limit=limit * 2,
                                     max_tokens=max_tokens * 2,
                                     min_confidence=min_confidence, as_of=as_of)
            
            keyword_results = kw_future.result()
            semantic_results = sem_future.result()

        scores: dict[str, float] = {}
        all_mems: dict[str, dict] = {}
        sim_scores: dict[str, float] = {}

        for rank, mem in enumerate(keyword_results):
            mid = mem["id"]
            scores[mid] = scores.get(mid, 0.0) + 1.0 / (60 + rank)
            # Fix 2: BM25 rank-0 tiebreak — a belief that holds the top BM25
            # slot has exact surface-term precision that the semantic leg cannot
            # provide for near-identical-vector cases (identity-discrimination).
            # Add an additive boost equal to one RRF slot (1/60 ≈ 0.0167) so
            # it wins ties against semantically adjacent but wrong beliefs.
            if rank == 0:
                scores[mid] += 1.0 / 60
            all_mems[mid] = mem

        for rank, mem in enumerate(semantic_results):
            mid = mem["id"]
            scores[mid] = scores.get(mid, 0.0) + 1.0 / (60 + rank)
            all_mems[mid] = mem
            sim_scores[mid] = mem.get("match_score", 0.0)

        ranked = sorted(scores, key=lambda k: scores[k], reverse=True)

        # Build result list with recency adjustment
        results, tokens_used = [], 0
        for mid in ranked:
            mem = all_mems[mid]
            mem["match_score"] = sim_scores.get(mid, mem.get("match_score", _jaccard_similarity(query, mem["content"])))
            if tokens_used + mem["token_count"] <= max_tokens:
                results.append(mem)
                tokens_used += mem["token_count"]
            if len(results) >= limit:
                break

        # Apply recency weighting if configured (re-ranks within search results)
        if recency_boost and self._recency_decay_days > 0 and results:
            results = self._re_rank_by_recency(results)

        # Expand with related memories by entity tag overlap
        if include_related and results:
            results = self._expand_related(results, profile)

        return results

    # -------------------------------------------------------------------------
    # Reflect — synthesis tool
    # -------------------------------------------------------------------------

    def reflect(self, profile: str, question: str,
                limit: int = 15, max_tokens: int = 3000) -> dict[str, Any]:
        """Synthesize a reasoned answer from memories.

        Retrieves relevant memories and produces a structured synthesis.
        Uses the configured ``llm_synthesize`` callable if provided, otherwise
        falls back to keyword-based summary.

        Returns a dict with keys: question, key_facts, dates, preferences,
        contradictions, confidence, raw_synthesis, memory_count, entity_groups.
        """
        from db.reflect import Reflector

        # Build the Reflector per call. Caching it on the instance froze the
        # first call's profile/limit/max_tokens into the search closure, so a
        # later reflect() for a different profile searched the first profile's
        # memories — a cross-profile data leak. The Reflector is cheap to build.
        reflector = Reflector(
            search_fn=lambda q: self.search_hybrid(
                profile, q, limit=limit, max_tokens=max_tokens
            ),
            llm_synthesize=self._llm_synthesize,
        )
        return reflector.reflect(question)

    def consolidate_memories(
        self,
        profile: str,
        topic_or_entity: str,
        *,
        summary: str | None = None,
        min_memories: int = 2,
        max_memories: int = 15,
        category: str = "insight",
        importance: str = "high",
    ) -> dict[str, Any]:
        """Consolidate multiple episodic micro-memories into a single high-density summary card.

        Constituent memories are atomically archived and linked via 'supersedes' graph edges
        for full provenance and auditability.
        """
        topic = (topic_or_entity or "").strip()
        if not topic:
            return {"status": "error", "reason": "topic_or_entity cannot be empty"}

        norm_entity = _normalize_entity(topic) or topic.lower()

        # 1. Identify candidate active memories
        search_tags: set[str] = {f"entity:{norm_entity}", f"entity:{topic.lower()}"}
        try:
            import config
            search_tags.update(config.get_entity_alias_group(topic))
        except Exception:
            pass

        placeholders = ",".join("?" for _ in search_tags)
        candidate_ids: list[str] = []
        try:
            tag_rows = self._conn.execute(
                f"""SELECT DISTINCT m.id
                    FROM memories m, json_each(m.tags) AS jt
                    WHERE m.profile = ?
                      AND m.archived = 0
                      AND jt.value IN ({placeholders})
                    ORDER BY m.created_at DESC
                    LIMIT ?""",
                (profile, *search_tags, max_memories),
            ).fetchall()
            for r in tag_rows:
                if r["id"] not in candidate_ids:
                    candidate_ids.append(r["id"])
        except Exception:
            pass

        # Also search hybrid for topic keywords to catch memories without explicit entity tags
        try:
            hybrid_results = self.search_hybrid(profile, topic, limit=max_memories, include_archived=False)
            for m in hybrid_results:
                mid = m.get("id")
                if mid and mid not in candidate_ids and not m.get("archived", False):
                    candidate_ids.append(mid)
        except Exception:
            pass

        candidate_ids = candidate_ids[:max_memories]

        if len(candidate_ids) < min_memories:
            return {
                "status": "no_op",
                "profile": profile,
                "topic": topic,
                "candidates_found": len(candidate_ids),
                "reason": f"Only found {len(candidate_ids)} active memories (minimum required: {min_memories}) for '{topic}'",
            }

        # 2. Fetch memory details
        placeholders_cand = ",".join("?" for _ in candidate_ids)
        rows = self._conn.execute(
            f"""SELECT id, content, category, importance, created_at, tags
                FROM memories
                WHERE id IN ({placeholders_cand}) AND profile = ? AND archived = 0""",
            (*candidate_ids, profile),
        ).fetchall()
        id_to_row = {r["id"]: r for r in rows}
        valid_candidates = [cid for cid in candidate_ids if cid in id_to_row]

        if len(valid_candidates) < min_memories:
            return {
                "status": "no_op",
                "profile": profile,
                "topic": topic,
                "candidates_found": len(valid_candidates),
                "reason": f"Only found {len(valid_candidates)} active memories after filtering",
            }

        # 3. Synthesize summary
        final_summary = summary
        if not final_summary:
            if self._llm_synthesize:
                bullet_list = "\n".join(f"- {id_to_row[cid]['content']}" for cid in valid_candidates)
                prompt = (
                    f"Synthesize the following facts and memories regarding '{topic}' into a single, high-density, "
                    f"concise reference summary card without loss of key details or specifics:\n\n{bullet_list}\n\nSummary:"
                )
                try:
                    res_text = self._llm_synthesize(prompt)
                    if res_text and isinstance(res_text, str) and len(res_text.strip()) > 10:
                        final_summary = res_text.strip()
                except Exception as e:
                    logger.debug("llm_synthesize failed during consolidate_memories: %s", e)

            if not final_summary:
                clean_lines = []
                for cid in valid_candidates:
                    c = id_to_row[cid]["content"].strip()
                    if c.startswith("- "):
                        c = c[2:].strip()
                    clean_lines.append(f"- {c}")
                final_summary = f"Consolidated summary for {topic}:\n" + "\n".join(clean_lines)

        # 4. Commit via add_memory with supersedes
        consolidated_tags = [
            f"entity:{norm_entity}",
            "consolidated",
            "summary",
            f"topic:{re.sub(r'[^a-zA-Z0-9_-]', '_', topic.lower())}",
        ]
        summary_mid = self.add_memory(
            profile=profile,
            content=final_summary,
            category=category,
            importance=importance,
            tags=consolidated_tags,
            supersedes=valid_candidates,
            source="consolidate_memories",
            confidence=0.95,
        )

        self.log_access(
            "consolidate_memories",
            profile,
            f"topic={topic}, archived={len(valid_candidates)}, summary_id={summary_mid}",
        )

        return {
            "status": "consolidated",
            "profile": profile,
            "topic": topic,
            "summary_id": summary_mid,
            "archived_count": len(valid_candidates),
            "superseded_ids": valid_candidates,
            "summary": final_summary,
        }

    # -------------------------------------------------------------------------
    # Internal helpers
    # -------------------------------------------------------------------------

    def _row_to_dict(self, row) -> dict:
        m = dict(row)
        if isinstance(m.get("tags"), str):
            m["tags"] = json.loads(m["tags"])
        if isinstance(m.get("edit_history"), str):
            try:
                m["edit_history"] = json.loads(m["edit_history"])
            except (json.JSONDecodeError, TypeError):
                m["edit_history"] = []
        return m

    def _re_rank_by_recency(self, results: list[dict]) -> list[dict]:
        """Re-rank search results by recency-adjusted score.

        Each result's relevance score is multiplied by an exponential decay
        factor: ``0.5 ** (days_old / recency_decay_days)`` (same formula as
        ``effective_score`` in constants.py). Results are re-sorted by the
        adjusted score.

        Only results with a ``created_at`` field are affected — memories
        without a valid timestamp keep their original rank.
        """
        if not results or self._recency_decay_days <= 0:
            return results

        now = datetime.now().replace(tzinfo=None)
        half_life = float(self._recency_decay_days)

        scored: list[tuple[float, int, dict]] = []
        for idx, mem in enumerate(results):
            raw_score = mem.get("match_score", 0.5)
            created = mem.get("created_at", "")
            if created:
                try:
                    dt = datetime.fromisoformat(created).replace(tzinfo=None)
                    days_old = (now - dt).total_seconds() / 86400.0
                    recency_factor = 0.5 ** (days_old / half_life)
                    adjusted = raw_score * recency_factor
                except (ValueError, TypeError):
                    adjusted = raw_score
            else:
                adjusted = raw_score
            scored.append((adjusted, idx, mem))

        # Sort by adjusted score descending, then original index as tiebreak
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [mem for _, _, mem in scored]

    def traverse_graph(
        self,
        start_ids: list[str] | str,
        profile: str | None = None,
        max_hops: int = 2,
        max_nodes: int = 10,
        include_archived: bool = False,
        directed: bool = False,
        as_of: str | None = None,
    ) -> list[dict]:
        """Perform breadth-first multi-hop graph traversal starting from start_ids.

        Traverses memory_edges up to max_hops (clamped between 1 and 3).
        Guards against graph cycles with a visited set.
        Applies geometric score decay per hop (hop 1: 1.0, hop 2: 0.5, hop 3: 0.25).
        Supports bi-temporal as_of historical time travel.

        Returns a list of discovered memory dicts enriched with:
            - 'hop_distance': int (1, 2, 3)
            - 'graph_score': float (1.0, 0.5, 0.25)
            - 'edge_relation': str (relation of the connecting edge)
            - 'connected_from': str (id of the immediate predecessor node)
            - 'traversal_path': list of memory IDs / relations forming the path
            - 'related': True
        """
        if isinstance(start_ids, str):
            start_ids = [start_ids]
        start_ids = [s for s in start_ids if s]
        if not start_ids or max_hops <= 0 or max_nodes <= 0:
            return []

        hops_clamped = min(max(1, int(max_hops)), 3)
        visited = set(start_ids)
        current_frontier = set(start_ids)
        paths: dict[str, list] = {sid: [sid] for sid in start_ids}
        results: list[dict] = []

        for hop in range(1, hops_clamped + 1):
            if not current_frontier or len(results) >= max_nodes:
                break

            frontier_list = list(current_frontier)
            placeholders = ",".join("?" for _ in frontier_list)
            try:
                edge_params: list[Any] = []
                edge_sql = "SELECT source_id, target_id, relation, why, provenance FROM memory_edges WHERE "
                if directed:
                    edge_sql += f"source_id IN ({placeholders})"
                    edge_params.extend(frontier_list)
                else:
                    edge_sql += f"(source_id IN ({placeholders}) OR target_id IN ({placeholders}))"
                    edge_params.extend(frontier_list)
                    edge_params.extend(frontier_list)
                if as_of is not None:
                    edge_sql += " AND created_at <= ?"
                    edge_params.append(as_of.strip())
                edge_sql += " ORDER BY created_at DESC"
                edge_rows = self._conn.execute(edge_sql, edge_params).fetchall()
            except Exception as e:
                logger.debug("Graph edge query failed: %s", e)
                break

            next_frontier = set()
            edge_meta: dict[str, tuple] = {}  # neighbor_id -> (relation, from_node, why, provenance)

            for er in edge_rows:
                src = er["source_id"]
                tgt = er["target_id"]
                rel = er["relation"]

                if src in current_frontier and tgt not in visited:
                    neighbor = tgt
                    from_node = src
                elif not directed and tgt in current_frontier and src not in visited:
                    neighbor = src
                    from_node = tgt
                else:
                    continue

                if neighbor not in next_frontier:
                    next_frontier.add(neighbor)
                    edge_meta[neighbor] = (rel, from_node, er["why"], er["provenance"])
                    paths[neighbor] = paths.get(from_node, [from_node]) + [rel, neighbor]

            if not next_frontier:
                break

            visited.update(next_frontier)
            nf_list = list(next_frontier)
            nf_placeholders = ",".join("?" for _ in nf_list)

            if as_of is not None:
                t_clause, t_params = self._temporal_filter(as_of)
                sql = f"SELECT * FROM memories WHERE id IN ({nf_placeholders}) AND {t_clause}"
                params: list[Any] = list(nf_list) + t_params
            else:
                sql = f"SELECT * FROM memories WHERE id IN ({nf_placeholders})"
                params = list(nf_list)
                if not include_archived:
                    sql += " AND archived = 0"
            if profile:
                sql += " AND profile = ?"
                params.append(profile)

            try:
                mem_rows = self._conn.execute(sql, params).fetchall()
            except Exception as e:
                logger.debug("Graph memory row query failed: %s", e)
                break

            mem_by_id = {r["id"]: self._row_to_dict(r) for r in mem_rows}
            hop_score = round(0.5 ** (hop - 1), 3)

            for nid in nf_list:
                if nid in mem_by_id:
                    mem = mem_by_id[nid]
                    rel, from_node, edge_why, edge_prov = edge_meta.get(
                        nid, ("relates_to", "", None, None))
                    mem["related"] = True
                    mem["edge_why"] = edge_why
                    mem["edge_provenance"] = edge_prov
                    mem["hop_distance"] = hop
                    mem["graph_score"] = hop_score
                    mem["edge_relation"] = rel
                    mem["connected_from"] = from_node
                    mem["traversal_path"] = paths.get(nid, [nid])
                    results.append(mem)
                    if len(results) >= max_nodes:
                        return results

            current_frontier = {nid for nid in next_frontier if nid in mem_by_id}

        return results

    def _expand_related(self, results: list[dict], profile: str,
                        max_related: int = 3, max_hops: int = 2) -> list[dict]:
        """Expand search results with related memories by knowledge graph edges
        (memory_edges, multi-hop BFS traversal) and entity tag overlap.

        1. Graph expansion: multi-hop traversal via traverse_graph (up to max_hops).
        2. Tag expansion: finds additional memories sharing >=2 entity tags if capacity remains.
        Related results are appended after primary results with a ``related: true`` flag.

        Skips memories already in the primary result set. Caps at
        ``max_related`` additional results.
        """
        if not results or max_related <= 0:
            return results

        existing_ids: set[str] = {mem["id"] for mem in results}
        related: list[dict] = []

        # 1. Multi-hop Graph Traversal (up to max_hops, max_nodes=max_related)
        if existing_ids:
            try:
                graph_nodes = self.traverse_graph(
                    list(existing_ids),
                    profile=profile,
                    max_hops=max_hops,
                    max_nodes=max_related,
                    include_archived=False,
                )
                for node in graph_nodes:
                    if node["id"] not in existing_ids:
                        related.append(node)
                        existing_ids.add(node["id"])
                        if len(related) >= max_related:
                            return results + related
            except Exception as e:
                logger.debug("Graph traversal in _expand_related failed: %s", e)

        # 2. Entity Tag Overlap Expansion (if remaining capacity)
        remaining = max_related - len(related)
        if remaining > 0:
            all_entity_tags: set[str] = set()
            for mem in results:
                tags = mem.get("tags", [])
                for tag in tags:
                    if isinstance(tag, str) and tag.startswith("entity:"):
                        all_entity_tags.add(tag)

            if len(all_entity_tags) >= 2:
                entity_tag_list = list(all_entity_tags)
                placeholders = ",".join("?" for _ in entity_tag_list)
                try:
                    rows = self._conn.execute(
                        f"""SELECT m.*, COUNT(DISTINCT jt.value) AS shared
                            FROM memories m, json_each(m.tags) AS jt
                            WHERE m.profile = ?
                              AND m.archived = 0
                              AND jt.value IN ({placeholders})
                            GROUP BY m.id
                            HAVING shared >= 2
                            ORDER BY shared DESC, m.relevance_score DESC
                            LIMIT ?""",
                        (profile, *entity_tag_list, remaining * 2),
                    ).fetchall()
                    for row in rows:
                        mem = self._row_to_dict(row)
                        if mem["id"] in existing_ids:
                            continue
                        mem["related"] = True
                        mem["match_score"] = row["shared"] / max(len(all_entity_tags), 1)
                        related.append(mem)
                        existing_ids.add(mem["id"])
                        if len(related) >= max_related:
                            break
                except Exception as e:
                    logger.debug("Related expansion query failed: %s", e)

        if not related:
            return results

        return results + related

    # -------------------------------------------------------------------------
    # Graph Memory Edges
    # -------------------------------------------------------------------------

    def add_edge(self, source_id: str, target_id: str, relation: str = "relates_to",
                 why: str | None = None, provenance: str = "asserted") -> str:
        """Create a directed relation edge between two memories.

        Asserted (manually stated) edges require a non-empty *why*: a
        connection nobody can justify does not enter the graph. Machine
        paths pass provenance='discovered' or 'supersession' with a
        generated why stating the basis; a discovered edge stays flagged
        until confirm_edge promotes it. Re-asserting an existing
        discovered/legacy edge with a why upgrades it to asserted.
        """
        if source_id == target_id:
            raise ValueError("Cannot create an edge from a memory to itself")
        if provenance not in EDGE_PROVENANCE:
            raise ValueError(f"provenance must be one of {EDGE_PROVENANCE}, got {provenance!r}")
        why = (why or "").strip() or None
        if provenance in ("asserted", "confirmed") and not why:
            raise ValueError(
                "asserted edges require a why: state the reason this "
                "connection exists")
        if not why:
            why = f"Machine-generated {relation} edge ({provenance}); basis not recorded."
        existing = self._conn.execute(
            "SELECT id, provenance FROM memory_edges WHERE source_id=? AND target_id=? AND relation=?",
            (source_id, target_id, relation)
        ).fetchone()
        if existing:
            if provenance == "asserted" and existing["provenance"] in (None, "discovered"):
                with self._conn.transaction():
                    self._conn.execute(
                        "UPDATE memory_edges SET why=?, provenance='asserted' WHERE id=?",
                        (why, existing["id"]))
                    self._conn.commit()
            return existing["id"]

        edge_id = f"edge_{uuid.uuid4().hex[:12]}"
        now = datetime.now().isoformat()
        with self._conn.transaction():
            self._conn.execute(
                """INSERT OR IGNORE INTO memory_edges
                   (id, source_id, target_id, relation, created_at, why, provenance)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (edge_id, source_id, target_id, relation, now, why, provenance)
            )
            self._conn.commit()
        return edge_id

    def confirm_edge(self, edge_id: str, confirmed_by: str | None = None,
                     why: str | None = None) -> bool:
        """Promote a discovered (or legacy unprovenanced) edge to confirmed.

        Records who confirmed and when; a supplied why replaces the
        machine-generated basis. Returns False if the edge does not exist
        or is not in a confirmable state (already asserted/confirmed/
        supersession edges need no confirmation)."""
        now = datetime.now().isoformat()
        with self._conn.transaction():
            if why and why.strip():
                cur = self._conn.execute(
                    """UPDATE memory_edges
                       SET provenance='confirmed', confirmed_by=?, confirmed_at=?, why=?
                       WHERE id=? AND (provenance='discovered' OR provenance IS NULL)""",
                    (confirmed_by, now, why.strip(), edge_id))
            else:
                cur = self._conn.execute(
                    """UPDATE memory_edges
                       SET provenance='confirmed', confirmed_by=?, confirmed_at=?
                       WHERE id=? AND (provenance='discovered' OR provenance IS NULL)""",
                    (confirmed_by, now, edge_id))
            self._conn.commit()
        return cur.rowcount > 0

    def get_edges(self, memory_id: str, include_archived: bool = False) -> list[dict]:
        """Get graph edges connected to a memory (outgoing and incoming)."""
        archive_clause = "" if include_archived else "AND ((m1.archived = 0 AND m2.archived = 0) OR e.relation = 'supersedes')"
        rows = self._conn.execute(
            f"""SELECT e.*, m1.content as source_content, m2.content as target_content
               FROM memory_edges e
               JOIN memories m1 ON e.source_id = m1.id
               JOIN memories m2 ON e.target_id = m2.id
               WHERE (e.source_id = ? OR e.target_id = ?)
                 {archive_clause}
               ORDER BY e.created_at DESC""",
            (memory_id, memory_id)
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_edge(self, edge_id: str) -> bool:
        """Delete a graph edge by ID."""
        with self._conn.transaction():
            cur = self._conn.execute("DELETE FROM memory_edges WHERE id=?", (edge_id,))
            deleted = cur.rowcount > 0
            self._conn.commit()
        return deleted

    def _auto_link_entities(self, memory_id: str, profile: str, tags: list[str], max_links: int = 5) -> int:
        """Auto-link memories in the same profile that share >= 2 entity tags (with alias expansion).
        Returns the number of edges created."""
        entity_tags = [t for t in (tags or []) if isinstance(t, str) and t.startswith("entity:")]
        if not entity_tags:
            return 0
        expanded_tags: set[str] = set(entity_tags)
        try:
            import config
            for t in entity_tags:
                expanded_tags.update(config.get_entity_alias_group(t))
        except Exception:
            pass
        search_tags = list(expanded_tags)
        if len(search_tags) < 2:
            return 0
        placeholders = ",".join("?" for _ in search_tags)
        try:
            rows = self._conn.execute(
                f"""SELECT m.id, COUNT(DISTINCT jt.value) AS shared
                    FROM memories m, json_each(m.tags) AS jt
                    WHERE m.profile = ?
                      AND m.archived = 0
                      AND m.id != ?
                      AND jt.value IN ({placeholders})
                    GROUP BY m.id
                    HAVING shared >= 2
                    ORDER BY shared DESC
                    LIMIT ?""",
                (profile, memory_id, *search_tags, max_links),
            ).fetchall()
            if not rows:
                return 0
            count = 0
            now = datetime.now().isoformat()
            with self._conn.transaction():
                for r in rows:
                    target_id = r["id"]
                    # Check both directions to prevent reciprocal duplicates
                    existing = self._conn.execute(
                        """SELECT 1 FROM memory_edges
                           WHERE (source_id=? AND target_id=? AND relation='shares_entities')
                              OR (source_id=? AND target_id=? AND relation='shares_entities')""",
                        (memory_id, target_id, target_id, memory_id)
                    ).fetchone()
                    if not existing:
                        edge_id = f"edge_{uuid.uuid4().hex[:12]}"
                        self._conn.execute(
                            """INSERT OR IGNORE INTO memory_edges
                               (id, source_id, target_id, relation, created_at, why, provenance)
                               VALUES (?, ?, ?, 'shares_entities', ?, ?, 'discovered')""",
                            (edge_id, memory_id, target_id, now,
                             f"Auto-linked: memories share {r['shared']} entity tags.")
                        )
                        count += 1
                self._conn.commit()
            return count
        except Exception as e:
            logger.debug("Auto entity linking failed: %s", e)
            return 0

    def _auto_link_semantic(self, memory_id: str, profile: str, vec: list[float],
                            threshold: float = 0.85, max_links: int = 3) -> int:
        """Find active memories in profile with cosine similarity >= threshold and link them.
        Returns number of edges created."""
        try:
            import numpy as np
            rows = self._conn.execute(
                """SELECT e.id, e.vector FROM memory_embeddings e
                   JOIN memories m ON e.id = m.id
                   WHERE e.profile = ? AND e.id != ? AND m.archived = 0""",
                (profile, memory_id)
            ).fetchall()
            if not rows:
                return 0

            other_ids = [r["id"] for r in rows]
            raw_vecs = [_unpack_vector(r["vector"]) for r in rows]
            valid_indices = [i for i, v in enumerate(raw_vecs) if v is not None]
            if not valid_indices:
                return 0

            filtered_ids = [other_ids[i] for i in valid_indices]
            other_mat = np.array([raw_vecs[i] for i in valid_indices], dtype=np.float32)
            q = np.asarray(vec, dtype=np.float32)
            q_norm = float(np.linalg.norm(q))
            if q_norm == 0 or len(other_mat) == 0:
                return 0

            denom = np.linalg.norm(other_mat, axis=1) * q_norm
            sims = np.divide(other_mat @ q, denom, out=np.zeros(len(other_mat), dtype=np.float32), where=denom > 0)

            high_sim_indices = np.where(sims >= threshold)[0]
            if len(high_sim_indices) == 0:
                return 0

            sorted_indices = high_sim_indices[np.argsort(-sims[high_sim_indices])][:max_links]
            count = 0
            now = datetime.now().isoformat()
            with self._conn.transaction():
                for idx in sorted_indices:
                    target_id = filtered_ids[idx]
                    existing = self._conn.execute(
                        """SELECT 1 FROM memory_edges
                           WHERE (source_id=? AND target_id=? AND relation='semantically_similar')
                              OR (source_id=? AND target_id=? AND relation='semantically_similar')""",
                        (memory_id, target_id, target_id, memory_id)
                    ).fetchone()
                    if not existing:
                        edge_id = f"edge_{uuid.uuid4().hex[:12]}"
                        self._conn.execute(
                            """INSERT OR IGNORE INTO memory_edges
                               (id, source_id, target_id, relation, created_at, why, provenance)
                               VALUES (?, ?, ?, 'semantically_similar', ?, ?, 'discovered')""",
                            (edge_id, memory_id, target_id, now,
                             f"Auto-linked: embedding cosine similarity "
                             f"{float(sims[idx]):.3f} >= {threshold}.")
                        )
                        count += 1
                self._conn.commit()
            return count
        except Exception as e:
            logger.debug("Auto semantic linking failed: %s", e)
            return 0

    def mine_relations(
        self,
        memory_id: str,
        candidate_ids: list[str] | None = None,
        profile: str | None = None,
        auto_link: bool = True,
    ) -> list[dict]:
        """Mine explicit relation triples for memory_id using LLM synthesis or heuristics.

        Discovered relations: 'depends_on', 'implements', 'contradicts', 'part_of', 'relates_to', 'supersedes'.
        When candidate_ids is None, automatically discovers candidates from:
          1. Shared entity tags
          2. Semantic near neighbors or BM25 matches
          3. Recent active memories in profile
        Idempotently inserts valid discovered relations into memory_edges when auto_link is True.
        """
        row = self._conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        if not row:
            return []
        source_mem = self._row_to_dict(row)
        prof = profile or source_mem["profile"]

        candidates: list[dict] = []
        if candidate_ids is not None:
            cids = [c for c in candidate_ids if c and c != memory_id]
            if cids:
                placeholders = ",".join("?" for _ in cids)
                c_rows = self._conn.execute(
                    f"SELECT * FROM memories WHERE id IN ({placeholders}) AND profile=? AND archived=0",
                    (*cids, prof)
                ).fetchall()
                candidates = [self._row_to_dict(r) for r in c_rows]
        else:
            cand_dict: dict[str, dict] = {}
            tags = source_mem.get("tags") or []
            entity_tags = [t for t in tags if isinstance(t, str) and t.startswith("entity:")]
            if entity_tags:
                placeholders = ",".join("?" for _ in entity_tags)
                try:
                    e_rows = self._conn.execute(
                        f"""SELECT m.*, COUNT(DISTINCT jt.value) AS shared
                            FROM memories m, json_each(m.tags) AS jt
                            WHERE m.profile = ? AND m.archived = 0 AND m.id != ?
                              AND jt.value IN ({placeholders})
                            GROUP BY m.id
                            ORDER BY shared DESC LIMIT 5""",
                        (prof, memory_id, *entity_tags)
                    ).fetchall()
                    for r in e_rows:
                        cand_dict[r["id"]] = self._row_to_dict(r)
                except Exception as e:
                    logger.debug("Entity candidate search failed: %s", e)

            try:
                search_hits = self.search(prof, source_mem["content"][:200], limit=5, importance_boost=False)
                for h in search_hits:
                    if h["id"] != memory_id and h["id"] not in cand_dict:
                        cand_dict[h["id"]] = h
            except Exception as e:
                logger.debug("Search candidate query failed: %s", e)

            if len(cand_dict) < 5:
                recent_rows = self._conn.execute(
                    "SELECT * FROM memories WHERE profile=? AND id!=? AND archived=0 ORDER BY created_at DESC LIMIT 5",
                    (prof, memory_id)
                ).fetchall()
                for r in recent_rows:
                    if r["id"] not in cand_dict:
                        cand_dict[r["id"]] = self._row_to_dict(r)

            candidates = list(cand_dict.values())[:10]

        if not candidates:
            return []

        from db.relations import RelationExtractor
        extractor = RelationExtractor(llm_synthesize=self._llm_synthesize)
        extracted = extractor.extract(
            source_id=memory_id,
            source_content=source_mem["content"],
            candidates=candidates,
        )

        if auto_link and extracted:
            for item in extracted:
                try:
                    eid = self.add_edge(
                        item["source_id"], item["target_id"], item["relation"],
                        why=item.get("reason") or
                        f"Relation mining classified this pair as {item['relation']}.",
                        provenance="discovered")
                    item["edge_id"] = eid
                    item["why"] = item.get("reason")
                    item["provenance"] = "discovered"
                except Exception as e:
                    logger.debug("Failed to auto-insert mined edge: %s", e)

        return extracted

    def backfill_graph_edges(self, profile: str | None = None) -> dict[str, int]:
        """Backfill knowledge graph edges across existing memories:
        - Supersession: links memories where superseded_by is set
        - Entity co-occurrence: links memories sharing >= 2 entity tags
        - Semantic similarity: links memories with cosine similarity >= 0.85
        - Relation mining: extracts semantic relations across active memories

        Returns dict with counts of created edges.
        """
        counts = {"supersedes": 0, "shares_entities": 0, "semantically_similar": 0, "mined_relations": 0}
        now = datetime.now().isoformat()

        # 1. Supersedes backfill
        try:
            sql = """SELECT m1.id, m1.superseded_by
                     FROM memories m1
                     JOIN memories m2 ON m1.superseded_by = m2.id
                     WHERE m1.superseded_by IS NOT NULL"""
            params = []
            if profile:
                sql += " AND m1.profile = ?"
                params.append(profile)
            rows = self._conn.execute(sql, params).fetchall()
            with self._conn.transaction():
                for r in rows:
                    old_id = r["id"]
                    new_id = r["superseded_by"]
                    existing = self._conn.execute(
                        "SELECT 1 FROM memory_edges WHERE source_id=? AND target_id=? AND relation='supersedes'",
                        (new_id, old_id)
                    ).fetchone()
                    if not existing:
                        edge_id = f"edge_{uuid.uuid4().hex[:12]}"
                        self._conn.execute(
                            """INSERT OR IGNORE INTO memory_edges
                               (id, source_id, target_id, relation, created_at, why, provenance)
                               VALUES (?, ?, ?, 'supersedes', ?, ?, 'supersession')""",
                            (edge_id, new_id, old_id, now,
                             f"Backfilled from superseded_by: memory {new_id} "
                             f"replaced {old_id}.")
                        )
                        counts["supersedes"] += 1
                self._conn.commit()
        except Exception as e:
            logger.debug("Backfill supersedes edges failed: %s", e)

        # 2. Entity co-occurrence backfill
        try:
            sql = "SELECT id, profile, tags FROM memories WHERE archived=0"
            params = []
            if profile:
                sql += " AND profile = ?"
                params.append(profile)
            mems = self._conn.execute(sql, params).fetchall()
            for m in mems:
                try:
                    t_list = json.loads(m["tags"])
                except Exception:
                    t_list = []
                counts["shares_entities"] += self._auto_link_entities(m["id"], m["profile"], t_list)
        except Exception as e:
            logger.debug("Backfill entity edges failed: %s", e)

        # 3. Semantic similarity backfill
        try:
            sql = "SELECT id, profile, vector FROM memory_embeddings"
            params = []
            if profile:
                sql += " WHERE profile = ?"
                params.append(profile)
            embed_rows = self._conn.execute(sql, params).fetchall()
            for er in embed_rows:
                vec = _unpack_vector(er["vector"])
                if vec is not None:
                    counts["semantically_similar"] += self._auto_link_semantic(er["id"], er["profile"], vec)
        except Exception as e:
            logger.debug("Backfill semantic edges failed: %s", e)

        # 4. Relation and triple mining backfill
        try:
            sql = "SELECT id, profile FROM memories WHERE archived=0 ORDER BY created_at DESC LIMIT 20"
            params = []
            if profile:
                sql = "SELECT id, profile FROM memories WHERE archived=0 AND profile=? ORDER BY created_at DESC LIMIT 20"
                params.append(profile)
            active_mems = self._conn.execute(sql, params).fetchall()
            for am in active_mems:
                mined = self.mine_relations(am["id"], profile=am["profile"], auto_link=True)
                counts["mined_relations"] += len([m for m in mined if "edge_id" in m])
        except Exception as e:
            logger.debug("Backfill relation mining failed: %s", e)

        return counts

    # -------------------------------------------------------------------------
    # Provenance (v5.1)
    # -------------------------------------------------------------------------

    def get_provenance(self, memory_id: str) -> dict | None:
        """Return full provenance chain for a memory.

        Includes: origin (file, type, source, client_name), edit history,
        supersession chain, and connected edges. Returns None if not found.
        """
        row = self._conn.execute(
            "SELECT * FROM memories WHERE id=?", (memory_id,)
        ).fetchone()
        if not row:
            return None
        mem = self._row_to_dict(row)

        # Supersession chain: walk superseded_by forward
        supersession_chain = []
        if mem.get("superseded_by"):
            successor = self._conn.execute(
                "SELECT id, content, created_at FROM memories WHERE id=?",
                (mem["superseded_by"],)
            ).fetchone()
            if successor:
                supersession_chain.append({
                    "id": successor["id"],
                    "content": successor["content"],
                    "created_at": successor["created_at"],
                    "relation": "superseded_by"
                })

        # Also check if this memory superseded anything
        predecessors = self._conn.execute(
            "SELECT id, content, created_at, valid_until FROM memories WHERE superseded_by=?",
            (memory_id,)
        ).fetchall()
        for p in predecessors:
            supersession_chain.append({
                "id": p["id"],
                "content": p["content"],
                "created_at": p["created_at"],
                "valid_until": p["valid_until"],
                "relation": "supersedes"
            })

        edges = self.get_edges(memory_id)

        return {
            "memory_id": memory_id,
            "content": mem.get("content"),
            "origin": {
                "type": mem.get("origin_type"),
                "file": mem.get("origin_file"),
                "source": mem.get("source"),
                "client_name": mem.get("client_name"),
                "created_at": mem.get("created_at"),
            },
            "edit_history": mem.get("edit_history", []),
            "supersession": supersession_chain,
            "edges": edges,
        }
