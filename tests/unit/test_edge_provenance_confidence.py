"""Edge why/provenance and confidence-by-origin (validated changes 1-3).

Asserted edges must state a reason; machine-discovered edges stay flagged
until confirmed; confidence resolves from provenance tier instead of
defaulting to certainty for extracted/inferred facts.
"""

import sqlite3

import pytest

from db.store import MemoryStore, resolve_confidence


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORYBRIDGE_NO_EMBED", "1")
    s = MemoryStore(tmp_path / "memory.db")
    s.ensure_profile("default")
    return s


def _two(store):
    a = store.add_memory("default", "API gateway requires redis for rate limiting")
    b = store.add_memory("default", "Redis cache runs on port 6379")
    return a, b


def test_asserted_edge_without_why_rejected(store):
    a, b = _two(store)
    with pytest.raises(ValueError, match="require a why"):
        store.add_edge(a, b, "depends_on")
    with pytest.raises(ValueError, match="require a why"):
        store.add_edge(a, b, "depends_on", why="   ")
    assert store.get_edges(a) == []


def test_asserted_edge_carries_why_and_provenance(store):
    a, b = _two(store)
    eid = store.add_edge(a, b, "depends_on", why="Gateway config names redis as its limiter store")
    edges = store.get_edges(a)
    assert len(edges) == 1
    assert edges[0]["id"] == eid
    assert edges[0]["why"] == "Gateway config names redis as its limiter store"
    assert edges[0]["provenance"] == "asserted"


def test_discovered_edge_flagged_in_retrieval(store):
    a, b = _two(store)
    store.add_edge(a, b, "relates_to",
                   why="Relation mining classified this pair as relates_to.",
                   provenance="discovered")
    edges = store.get_edges(a)
    assert edges[0]["provenance"] == "discovered"
    nodes = store.traverse_graph([a], profile="default", max_hops=1)
    assert len(nodes) == 1
    assert nodes[0]["edge_provenance"] == "discovered"
    assert nodes[0]["edge_why"]


def test_mined_relations_are_discovered(store):
    a = store.add_memory("default", "API gateway requires redis cache for rate limiting")
    b = store.add_memory("default", "Redis cache instance configured on port 6379")
    mined = store.mine_relations(a, candidate_ids=[b], profile="default", auto_link=True)
    assert mined and "edge_id" in mined[0]
    assert mined[0]["provenance"] == "discovered"
    edges = store.get_edges(a)
    assert edges[0]["provenance"] == "discovered"
    assert edges[0]["why"]


def test_confirm_promotes_discovered_edge(store):
    a, b = _two(store)
    eid = store.add_edge(a, b, "relates_to", why="mined", provenance="discovered")
    assert store.confirm_edge(eid, confirmed_by="cale", why="Verified in gateway config")
    edge = store.get_edges(a)[0]
    assert edge["provenance"] == "confirmed"
    assert edge["confirmed_by"] == "cale"
    assert edge["confirmed_at"]
    assert edge["why"] == "Verified in gateway config"
    # Second confirm is a no-op; asserted edges need no confirmation.
    assert not store.confirm_edge(eid, confirmed_by="cale")
    asserted = store.add_edge(b, a, "relates_to", why="stated by hand")
    assert not store.confirm_edge(asserted, confirmed_by="cale")
    assert not store.confirm_edge("edge_missing", confirmed_by="cale")


def test_reasserting_discovered_edge_upgrades_it(store):
    a, b = _two(store)
    eid = store.add_edge(a, b, "depends_on", why="mined", provenance="discovered")
    again = store.add_edge(a, b, "depends_on", why="Confirmed by reading the config")
    assert again == eid
    edge = store.get_edges(a)[0]
    assert edge["provenance"] == "asserted"
    assert edge["why"] == "Confirmed by reading the config"


def test_supersession_edge_has_basis(store):
    old = store.add_memory("default", "Cale works at Workiva")
    new = store.add_memory("default", "Cale runs Control Alt Recover", supersedes=[old])
    edges = [e for e in store.get_edges(new, include_archived=True)
             if e["relation"] == "supersedes"]
    assert len(edges) == 1
    assert edges[0]["provenance"] == "supersession"
    assert edges[0]["why"]


def test_confidence_resolution_by_origin():
    assert resolve_confidence(None, "manual") == (1.0, "firsthand")
    assert resolve_confidence(None, None) == (1.0, "firsthand")
    conf, tier = resolve_confidence(None, "conversation")
    assert tier == "secondhand" and conf < 0.85
    conf, tier = resolve_confidence(None, "document")
    assert tier == "secondhand" and conf < 0.85
    conf, tier = resolve_confidence(None, "consolidation")
    assert tier == "inferred" and conf < 0.8
    # Explicit confidence always wins; tier still recorded.
    assert resolve_confidence(0.95, "consolidation") == (0.95, "inferred")
    assert resolve_confidence(0.4, "manual") == (0.4, "firsthand")
    with pytest.raises(ValueError):
        resolve_confidence(None, "manual", provenance_tier="certain")


def test_add_memory_confidence_by_origin(store):
    m_manual = store.add_memory("default", "Directly stated preference for dark mode",
                                origin_type="manual")
    m_doc = store.add_memory("default", "Extracted from a design document about queues",
                             origin_type="document")
    m_inf = store.add_memory("default", "Consolidated summary of queue decisions",
                             origin_type="consolidation")
    m_exp = store.add_memory("default", "Extracted but scored by the pipeline",
                             origin_type="conversation", confidence=0.92)
    rows = {r["id"]: r for r in store._conn.execute(
        "SELECT id, confidence, provenance_tier FROM memories").fetchall()}
    assert rows[m_manual]["confidence"] == 1.0
    assert rows[m_manual]["provenance_tier"] == "firsthand"
    assert rows[m_doc]["confidence"] < 0.85
    assert rows[m_doc]["provenance_tier"] == "secondhand"
    assert rows[m_inf]["confidence"] < rows[m_doc]["confidence"]
    assert rows[m_inf]["provenance_tier"] == "inferred"
    assert rows[m_exp]["confidence"] == 0.92


def test_add_memories_confidence_passthrough(store):
    added = store.add_memories(
        "default",
        ["Ingested fact one about deployment windows",
         "Ingested fact two about rollback policy"],
        origin_type="conversation")
    assert added == 2
    confs = [r["confidence"] for r in store._conn.execute(
        "SELECT confidence FROM memories").fetchall()]
    assert confs and all(c < 0.85 for c in confs)


def test_migration_on_preexisting_db(tmp_path, monkeypatch):
    """A DB created before why/provenance/tier columns gains them on open,
    with legacy rows keeping NULL (unknown), never upgraded to asserted."""
    monkeypatch.setenv("MEMORYBRIDGE_NO_EMBED", "1")
    db_file = tmp_path / "legacy.db"
    # Build a current DB, then strip the new columns to simulate legacy.
    s = MemoryStore(db_file)
    s.ensure_profile("default")
    a, b = _two(s)
    eid = s.add_edge(a, b, "depends_on", why="stated before downgrade")
    s._conn.execute("ALTER TABLE memory_edges DROP COLUMN why")
    s._conn.execute("ALTER TABLE memory_edges DROP COLUMN provenance")
    s._conn.execute("ALTER TABLE memory_edges DROP COLUMN confirmed_by")
    s._conn.execute("ALTER TABLE memory_edges DROP COLUMN confirmed_at")
    s._conn.execute("ALTER TABLE memories DROP COLUMN provenance_tier")
    s._conn.commit()
    s._conn.close()

    reopened = MemoryStore(db_file)
    edge_cols = {r["name"] for r in reopened._conn.execute(
        "PRAGMA table_info(memory_edges)").fetchall()}
    assert {"why", "provenance", "confirmed_by", "confirmed_at"} <= edge_cols
    mem_cols = {r["name"] for r in reopened._conn.execute(
        "PRAGMA table_info(memories)").fetchall()}
    assert "provenance_tier" in mem_cols
    legacy = reopened.get_edges(a)[0]
    assert legacy["id"] == eid
    assert legacy["why"] is None
    assert legacy["provenance"] is None
    # Legacy edges are confirmable, and new writes work post-migration.
    assert reopened.confirm_edge(eid, confirmed_by="cale")
    assert reopened.get_edges(a)[0]["provenance"] == "confirmed"
    c = reopened.add_memory("default", "Post-migration memory about backups",
                            origin_type="document")
    row = reopened._conn.execute(
        "SELECT confidence, provenance_tier FROM memories WHERE id=?", (c,)).fetchone()
    assert row["provenance_tier"] == "secondhand" and row["confidence"] < 0.85
