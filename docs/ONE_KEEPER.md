# One-keeper sync contract

MemoryBridge beside another memory system (a MEMORY.md, a notes vault,
another agent's store) is a declared relationship, not a second source
of truth. This contract says which store is canonical, which direction
facts flow, and what happens when both sides edit the same fact.

## Canonical store per profile

Declare it in `memorybridge.yaml`:

```yaml
canonical:
  default: "memorybridge"
  work: "external:MEMORY.md"
```

`memorybridge` means this store is the keeper for that profile and
other surfaces read from it (exports, passport) rather than forking
copies. `external:<name>` means the named surface is the keeper and
MemoryBridge imports from it. `mb check` warns for every profile with
live memories that has no declaration. Undeclared is not forbidden; it
is flagged, because drift starts where ownership is unstated.

## Import direction

Facts flow keeper -> reader. When MemoryBridge is not canonical for a
profile, imports enter through `MemoryStore.import_memory` (or an
ingestion path built on it), never by writing the database directly.
Exports are restating surfaces: they are regenerated from the keeper,
and `mb check` greps them for superseded phrasings (see
`export_surfaces` in config) so a correction that failed to propagate
is caught instead of served.

## Conflict rule

Fact identity across stores is `(profile, origin_file)` — the source
document a fact came from. When the same fact is edited in both
stores:

- Newer `valid_from` wins and stays live.
- The loser is superseded: archived, `superseded_by` pointing at the
  winner, `valid_until` stamped, a `supersedes` edge recording why.
- Nothing is silently overwritten and no fact is ever left with two
  live versions. An imported older edit is still recorded, archived
  as history pointing at the winner, so the edit trail survives.
- Supersession records the replaced phrasings in `stale_claims`, which
  the propagation check greps for on export/synced surfaces. History
  surfaces (daily notes, archives) are excluded by design; they may
  keep the old words.

Equal `valid_from` keeps the existing live version (first keeper
wins ties) and archives the import as above.
