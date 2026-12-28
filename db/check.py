"""Computed conformance + correction-propagation check (`mb check`).

Conformance is computed, not claimed: each violation class is a query
over the store, reported with counts and IDs. Propagation: superseded
phrasings recorded in stale_claims are grepped across restating surfaces
(export files, synced copies) and reported as file:line warnings;
--strict makes them fail. History/daily-note surfaces are excluded by
design — they may keep the old words.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

TEXT_SUFFIXES = {".md", ".txt", ".json", ".yaml", ".yml"}


def _ids(rows) -> list[str]:
    return [r[0] for r in rows]


def run_check(conn, profile: str | None = None,
              surfaces: list[Path] | None = None,
              canonical: dict | None = None) -> dict:
    """Return {violations: {class: [ids]}, warnings: {class: [...]},
    propagation: [{phrase, memory_id, path, line}]}.

    Violations fail the check; warnings (discovered edges awaiting
    confirmation, undeclared canonical store) report without failing.
    """
    now = datetime.now().isoformat()
    violations: dict[str, list[str]] = {}
    warnings: dict[str, list[str]] = {}

    def q(sql, params=()):
        return conn.execute(sql, params).fetchall()

    # Reasonless asserted/confirmed edges. Legacy NULL-provenance edges
    # are unknown-basis, reported as their own warning class, not
    # silently counted as asserted.
    violations["reasonless_asserted_edges"] = _ids(q(
        "SELECT id FROM memory_edges WHERE provenance IN ('asserted','confirmed') "
        "AND (why IS NULL OR TRIM(why)='')"))
    warnings["legacy_edges_unknown_basis"] = _ids(q(
        "SELECT id FROM memory_edges WHERE provenance IS NULL"))
    warnings["discovered_edges_awaiting_confirmation"] = _ids(q(
        "SELECT id FROM memory_edges WHERE provenance='discovered'"))

    # Duplicate edges (unique index should prevent; compute anyway —
    # a dropped index or manual DB edit must not pass silently).
    violations["duplicate_edges"] = [
        f"{r[0]}->{r[1]}:{r[2]} x{r[3]}" for r in q(
            "SELECT source_id, target_id, relation, COUNT(*) c FROM memory_edges "
            "GROUP BY source_id, target_id, relation HAVING c > 1")]

    violations["edges_to_missing_memories"] = _ids(q(
        "SELECT e.id FROM memory_edges e "
        "LEFT JOIN memories a ON a.id=e.source_id "
        "LEFT JOIN memories b ON b.id=e.target_id "
        "WHERE a.id IS NULL OR b.id IS NULL"))

    prof = " AND profile=?" if profile else ""
    pp = (profile,) if profile else ()
    violations["superseded_but_active"] = _ids(q(
        "SELECT id FROM memories WHERE superseded_by IS NOT NULL "
        f"AND archived=0 AND status='active'{prof}", pp))
    violations["valid_until_past_but_active"] = _ids(q(
        "SELECT id FROM memories WHERE valid_until IS NOT NULL AND valid_until < ? "
        f"AND archived=0 AND status='active'{prof}", (now, *pp)))

    # One-keeper: canonical store must be declared per profile in use.
    if canonical is not None:
        profiles = _ids(q(
            f"SELECT DISTINCT profile FROM memories WHERE archived=0{prof}", pp))
        undeclared = [p for p in profiles if p not in canonical]
        if undeclared:
            warnings["canonical_store_undeclared"] = undeclared

    # Propagation: stale phrases on restating surfaces.
    propagation = []
    try:
        claims = q(
            "SELECT memory_id, phrase FROM stale_claims" +
            (" WHERE profile=?" if profile else ""), pp)
    except Exception:
        claims = []
    files: list[Path] = []
    for surface in surfaces or []:
        surface = Path(surface)
        if surface.is_dir():
            files += sorted(f for f in surface.rglob("*")
                            if f.is_file() and f.suffix.lower() in TEXT_SUFFIXES)
        elif surface.is_file():
            files.append(surface)
        else:
            warnings.setdefault("export_surface_missing", []).append(str(surface))
    for memory_id, phrase in claims:
        if not phrase or not phrase.strip():
            continue
        needle = phrase.strip().lower()
        for f in files:
            try:
                lines = f.read_text(errors="ignore").splitlines()
            except OSError:
                continue
            for n, line in enumerate(lines, 1):
                if needle in line.lower():
                    propagation.append({
                        "memory_id": memory_id, "phrase": phrase,
                        "path": str(f), "line": n})

    return {"violations": {k: v for k, v in violations.items() if v},
            "warnings": {k: v for k, v in warnings.items() if v},
            "propagation": propagation,
            "stale_claims_checked": len(claims),
            "surfaces_checked": len(files)}


def check_ok(result: dict, strict: bool = False) -> bool:
    if result["violations"]:
        return False
    if strict and result["propagation"]:
        return False
    return True
