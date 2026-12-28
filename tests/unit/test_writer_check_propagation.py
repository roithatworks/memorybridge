"""Validated changes 4-7: verified writer, mb check, propagation, one-keeper."""

import os

import pytest

from db.check import run_check, check_ok
from db.store import MemoryStore


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORYBRIDGE_NO_EMBED", "1")
    s = MemoryStore(tmp_path / "memory.db")
    s.ensure_profile("default")
    return s


def _row(store, mid):
    return dict(store._conn.execute(
        "SELECT * FROM memories WHERE id=?", (mid,)).fetchone())


# --- 4. Verified writer identity -------------------------------------------

def test_writer_and_claimed_client_name_stored_distinctly(store):
    mid = store.add_memory("default", "Gateway runs on port 8080",
                           writer="stdio:claude", client_name="hermes",
                           source="claude")
    row = _row(store, mid)
    assert row["writer"] == "stdio:claude"
    assert row["client_name"] == "hermes"


def test_stdio_writer_from_operator_env_not_caller(monkeypatch):
    import server
    monkeypatch.setattr(server, "_REMOTE_MODE", False)
    server._WRITER_IDENTITY.set(None)
    monkeypatch.setenv("MEMORYBRIDGE_WRITER", "darwin")
    assert server._writer_identity() == "stdio:darwin"
    monkeypatch.delenv("MEMORYBRIDGE_WRITER")
    assert server._writer_identity() == "stdio:claude"


def test_http_writer_from_credential_binding(monkeypatch):
    import server
    monkeypatch.setattr(server, "_REMOTE_MODE", True)
    token = server._WRITER_IDENTITY.set("http:work:abcd1234")
    try:
        assert server._writer_identity() == "http:work:abcd1234"
    finally:
        server._WRITER_IDENTITY.reset(token)
    assert server._writer_identity() == "http:unattributed"


def test_add_memory_tool_cannot_spoof_writer(store, monkeypatch, tmp_path):
    """Caller sets client_name='claude'; writer stays transport-derived."""
    import server
    from server.tools.memory import add_memory
    monkeypatch.setattr(server, "_store", store)
    monkeypatch.setattr(server, "_REMOTE_MODE", True)
    token = server._WRITER_IDENTITY.set("http:primary:deadbeef")
    bound = server._BOUND_PROFILE.set(None)
    try:
        add_memory.fn(content="Remote fact about the deploy window",
                      client_name="claude", profile="default")
    finally:
        server._WRITER_IDENTITY.reset(token)
        server._BOUND_PROFILE.reset(bound)
    row = dict(store._conn.execute(
        "SELECT writer, client_name, source FROM memories").fetchone())
    assert row["writer"] == "http:primary:deadbeef"
    assert row["client_name"] == "claude"  # claim kept, labeled unverified
    assert row["source"] == "remote"


# --- 5. Computed conformance check ------------------------------------------

def test_clean_store_conformant(store):
    a = store.add_memory("default", "API gateway requires redis")
    b = store.add_memory("default", "Redis runs on port 6379")
    store.add_edge(a, b, "depends_on", why="Gateway config names redis")
    result = run_check(store._conn, canonical={"default": "memorybridge"})
    assert result["violations"] == {}
    assert check_ok(result, strict=True)


def test_check_catches_seeded_violations(store):
    a = store.add_memory("default", "Fact alpha about the cache tier")
    b = store.add_memory("default", "Fact beta about the queue tier")
    c = store._conn
    # reasonless asserted edge + discovered warning + legacy warning
    c.execute("INSERT INTO memory_edges (id,source_id,target_id,relation,created_at,why,provenance) "
              "VALUES ('e1',?,?,'relates_to','2026-01-01',NULL,'asserted')", (a, b))
    c.execute("INSERT INTO memory_edges (id,source_id,target_id,relation,created_at,why,provenance) "
              "VALUES ('e2',?,?,'part_of','2026-01-01','mined','discovered')", (a, b))
    c.execute("INSERT INTO memory_edges (id,source_id,target_id,relation,created_at) "
              "VALUES ('e3',?,?,'implements','2026-01-01')", (a, b))
    # dangling edge (FK off to seed what a manual DB edit could produce)
    c.commit()
    c.execute("PRAGMA foreign_keys=OFF")
    c.execute("INSERT INTO memory_edges (id,source_id,target_id,relation,created_at,why,provenance) "
              "VALUES ('e4',?,'missing_id','relates_to','2026-01-01','x','asserted')", (a,))
    c.execute("PRAGMA foreign_keys=ON")
    # superseded-but-active + expired-but-active
    c.execute("UPDATE memories SET superseded_by=? WHERE id=?", (b, a))
    c.execute("UPDATE memories SET valid_until='2020-01-01' WHERE id=?", (b,))
    c.commit()
    result = run_check(c, canonical={})
    v = result["violations"]
    assert v["reasonless_asserted_edges"] == ["e1"]
    assert v["edges_to_missing_memories"] == ["e4"]
    assert v["superseded_but_active"] == [a]
    assert v["valid_until_past_but_active"] == [b]
    assert result["warnings"]["discovered_edges_awaiting_confirmation"] == ["e2"]
    assert result["warnings"]["legacy_edges_unknown_basis"] == ["e3"]
    assert result["warnings"]["canonical_store_undeclared"] == ["default"]
    assert not check_ok(result)


def test_check_catches_duplicate_edges(store):
    a = store.add_memory("default", "Fact gamma about the search index")
    b = store.add_memory("default", "Fact delta about the ingest queue")
    c = store._conn
    c.execute("DROP INDEX idx_edge_unique")
    for eid in ("d1", "d2"):
        c.execute("INSERT INTO memory_edges (id,source_id,target_id,relation,created_at,why,provenance) "
                  "VALUES (?,?,?,'relates_to','2026-01-01','x','asserted')", (eid, a, b))
    c.commit()
    result = run_check(c, canonical={"default": "memorybridge"})
    assert len(result["violations"]["duplicate_edges"]) == 1
    assert not check_ok(result)


# --- 6. Correction propagation ----------------------------------------------

def test_supersession_records_stale_claims_and_check_greps_exports(store, tmp_path):
    old = store.add_memory("default", "Playbook checkout is live")
    new = store.add_memory("default", "Playbook checkout is stopped",
                           supersedes=[old])
    claims = store._conn.execute(
        "SELECT memory_id, superseded_by, phrase FROM stale_claims").fetchall()
    assert [(r[0], r[1], r[2]) for r in claims] == [
        (old, new, "Playbook checkout is live")]

    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "passport.md").write_text(
        "# Passport\n- Playbook checkout is live\n- Other fact\n")
    result = run_check(store._conn, surfaces=[exports],
                       canonical={"default": "memorybridge"})
    assert len(result["propagation"]) == 1
    hit = result["propagation"][0]
    assert hit["line"] == 2 and hit["path"].endswith("passport.md")
    assert check_ok(result)               # warns by default
    assert not check_ok(result, strict=True)


def test_explicit_stale_phrases_recorded(store):
    old = store.add_memory("default", "Danny runs the LOS pilots")
    store.add_memory("default", "Danny is license issuance only",
                     supersedes=[old], stale_phrases=["Danny pilot prospect"])
    phrases = [r[0] for r in store._conn.execute(
        "SELECT phrase FROM stale_claims")]
    assert phrases == ["Danny pilot prospect"]


def test_cli_check_exit_codes(store, tmp_path, monkeypatch, capsys):
    import cli
    import config
    data = tmp_path
    # store fixture db lives in tmp_path/memory.db == data_dir layout
    monkeypatch.setenv("MEMORYBRIDGE_DATA", str(data))
    config.reset_cache()
    try:
        assert cli.main(["check"]) == 0
        a = store.add_memory("default", "Fact epsilon about the billing job")
        b = store.add_memory("default", "Fact zeta about the report job")
        store._conn.execute(
            "INSERT INTO memory_edges (id,source_id,target_id,relation,created_at,provenance) "
            "VALUES ('x1',?,?,'relates_to','2026-01-01','asserted')", (a, b))
        store._conn.commit()
        assert cli.main(["check"]) == 1
        out = capsys.readouterr().out
        assert "VIOLATION reasonless_asserted_edges: 1" in out
        assert "NOT CONFORMANT" in out
    finally:
        config.reset_cache()


# --- 7. One-keeper import conflict ------------------------------------------

def test_import_newer_wins_loser_superseded(store):
    first = store.import_memory(
        "default", "Deploy window is Friday evening",
        origin_file="docs/ops.md", valid_from="2026-01-01T00:00:00",
        writer="cli:import")
    second = store.import_memory(
        "default", "Deploy window is Tuesday morning",
        origin_file="docs/ops.md", valid_from="2026-02-01T00:00:00",
        writer="cli:import")
    assert first and second and first != second
    old, new = _row(store, first), _row(store, second)
    assert old["archived"] == 1 and old["superseded_by"] == second
    assert new["archived"] == 0 and new["status"] == "active"
    live = store._conn.execute(
        "SELECT COUNT(*) FROM memories WHERE origin_file='docs/ops.md' "
        "AND archived=0 AND status='active'").fetchone()[0]
    assert live == 1


def test_import_older_edit_archived_as_history(store):
    winner = store.import_memory(
        "default", "On-call rotation is weekly",
        origin_file="docs/oncall.md", valid_from="2026-02-01T00:00:00")
    loser = store.import_memory(
        "default", "On-call rotation is monthly",
        origin_file="docs/oncall.md", valid_from="2026-01-01T00:00:00")
    assert loser and loser != winner
    w, l = _row(store, winner), _row(store, loser)
    assert w["archived"] == 0 and w["status"] == "active"
    assert l["archived"] == 1 and l["superseded_by"] == winner
    live = store._conn.execute(
        "SELECT COUNT(*) FROM memories WHERE origin_file='docs/oncall.md' "
        "AND archived=0 AND status='active'").fetchone()[0]
    assert live == 1
    # supersession edge records why
    edge = store._conn.execute(
        "SELECT why, provenance FROM memory_edges WHERE relation='supersedes' "
        "AND target_id=?", (loser,)).fetchone()
    assert edge and edge[1] == "supersession" and "valid_from" in edge[0]


def test_import_exact_duplicate_returns_none(store):
    store.import_memory("default", "Backup runs nightly at 02:00",
                        origin_file="docs/backup.md",
                        valid_from="2026-01-01T00:00:00")
    assert store.import_memory(
        "default", "Backup runs nightly at 02:00",
        origin_file="docs/backup.md",
        valid_from="2026-02-01T00:00:00") is None
