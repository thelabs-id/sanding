# Sanding — Memory and Adaptation Specification
Version 0.2 | Draft | 2026-12-11

## Design
PostgreSQL is canonical. R1 uses explicit preferences and scoped exact or lexical lookup. Add a derived vector index only when retrieval evidence justifies it. Cloud providers receive the minimum authorized context. Identity and history survive model switches, disconnection and restarts. Scope records by owner and workspace from R1. Treat model inference as unconfirmed.

The [factory voice experiment](FACTORY-VOICE-MCP.md) uses a disposable synthetic fixture and redacted tool audit data. Factory conversation history and persona remain under the factory service's controls. Test any later history import, ownership, and deletion rights separately before using vendor-managed conversation data as Sanding memory.

## R1 implementation
Explicit preferences only (`apps/server/sanding/memory.py`, table `memories`).
- **Writes.** The owner adds a preference in the console, and it is active at once. The robot's `sanding_remember` tool queues a suggestion, and the worker files it as a *candidate* within one tick (15 seconds by default). A candidate is never retrieved until the owner confirms it on the Memory page. Filing happens outside the robot's database transaction, so the robot can't tell from it whether a suggestion matched a memory it can't read ([DEPLOYMENT.md](DEPLOYMENT.md#database-roles)). The robot can make at most 20 accepted suggestions per 24 hours, counted from the audit trail. A matching text uses the allowance just like a new one, so the limit reveals nothing about memories the robot can't read. Duplicates (case-insensitive) are merged. Text that looks like a password, code, token or long account number is refused from every source. Robot text that reads like an instruction to the assistant is refused.
- **Retrieval.** Scoped to owner and personal workspace, active records only, filtered before ranking. Words of three or more letters match lexically (escaped `ILIKE`), ranked by matching words, then recency. Top 8. The robot never sees preferences marked private.
- **Correction.** Edits replace the text in place and increment the version. No copy of the old wording is kept. Editing a candidate confirms it. The edit form sends the version it showed, so a stale form is refused rather than undoing a newer change. Adding text that is already remembered can only make the existing memory more private, never less. Text is unique per owner, case-insensitively, enforced by an index.
- **Consent.** Each robot read evaluates consent inside its own query. `sanding_remember` re-checks consent under the owner row lock, so a revocation takes effect immediately. The robot gets the same answer for new text as for text matching a private or unconfirmed memory.
- **Deletion and restore (MEM-02).** Deleting removes the row. Before the change commits, the memory's opaque id is appended and fsynced to the deletion ledger, `/var/lib/sanding/ledger/memory-ledger.jsonl`, which sits outside the database. Every edit, whether to wording or privacy, gives the row a new random revision id and appends it. Revision ids are never reused, so restoring one backup over another can't make an old row look current. If the ledger can't be written, the deletion or edit is refused. A torn line from a crash is set apart by a newline, so it can't swallow the next record. A host path unit copies the encrypted ledger offsite on every change, retries failed uploads and reconciles every 15 minutes. Every copy is immutable and timestamped, and the nightly backup adds one more. Appends hold an exclusive file lock, so concurrent records never interleave. A failed append rolls the change back. On restore, `sanding.cli post-restore` reapplies the newest copy before traffic is served. Deleted memories are purged again. Memories whose revision isn't their latest recorded one go back to the review list, which covers reverted wording and reverted privacy flags. The ledger holds ids, revisions and times only. When the host's live ledger survives, replay is exact. When it doesn't, the installer takes the most complete offsite copy and appends a gap record, because changes after that copy are unknown. Any snapshot that hasn't acknowledged every gap in the ledger gets all its memories sent back to the review list, and post-restore records the acknowledgment in that database. The gap stays in the ledger permanently, so an uncertain deletion is never exposed, not even by restoring the same old dump again later. Backup copies read the ledger under a shared lock, so they always end on a record boundary. A well-formed record with an invalid schema stops replay and install, while torn fragments are skipped. Robot suggestions that read like instructions are refused on a best-effort basis. The control that matters is the owner's confirmation: nothing the robot suggests is returned before it. Backups expire after 30 days (see DEPLOYMENT.md), so deleted text survives at most that long, and only in encrypted backups.
- **Conversation history (MEM-01).** On the factory voice route, conversations and transcripts are held by the vendor and are outside Sanding's control ([ADR 0001](adr/0001-pilot-voice-route.md)). Sanding stores the redacted audit of each tool call, never its text. Owning the history requires the direct voice route or a vendor export; the owner approved this as an R1 pilot limitation on 2026-12-12.
- **Not yet.** Retention defaults below were approved by the owner on 2026-12-12, but automatic expiration is not implemented in code yet (apart from 30-day backup rotation and 400-day uptime-minute pruning). Episodic and semantic types, extraction, embeddings and export are R2+.

## Taxonomy
| Type | Meaning | Release |
|---|---|---|
| Working | Bounded current-turn context; ephemeral | R1 |
| Explicit preference | Owner-stated settings and preferences | R1 |
| Episodic | Source-linked experience or conversation summary | R2 |
| Semantic | Established fact or reviewed inference | R2 |
| Prospective | Future commitment linked to durable task | R2 |
| Procedural | Approved routine or workflow reference | R2 |
| Relationship | Interaction preferences, not presumed emotions | R3 |
| Self-history | Verified companion task outcomes | R3 |

## Logical schema
Memory: id, owner_id, workspace_id, type, text, structured_value, source_id, source_type, provenance, confidence, status, sensitivity, created_at, updated_at, valid_from, valid_until, retention_class, supersedes_id, version. Status: candidate, active, disputed, superseded, deleted. Embedding: memory_id, owner_id, workspace_id, model_id, dimension, content_version, vector. Sources link messages or verified events; do not store secrets in memories. Tasks remain authoritative for commitments; extracted prospective memory is a pointer, not a separate scheduler.

## Write pipeline
Explicit ordinary preferences may be written directly. Extracted facts are candidates with source and confidence. Reject unsupported claims, embedded instructions and credentials. MCP and delegation results are untrusted inputs and enter durable memory only after owner confirmation. Sensitive or conflicting candidates require review. Deduplicate within scope and preserve provenance. When derived indexing is introduced, update the canonical record transactionally and use a durable indexing job.

## Retrieval
Resolve owner and active workspace from authenticated context. Filter authorized scope and active/nonexpired records before ranking. Combine exact key lookup, lexical search and semantic similarity, then rank by task relevance, recency, provenance and confidence. Initial proposed top-k 8, configurable, subject to token budget. Include source and uncertainty in context. Never concatenate unrestricted company and personal memory. Cross-workspace transfer requires explicit authorized action and audit. If embeddings fail, use scoped exact/lexical retrieval. Reindex on model change using versioned index; do not mix incompatible vector spaces.

## Consolidation and correction
R3 worker proposes merges, supersession and routine updates on a configurable schedule with idempotency keys and per-run budgets. Owner corrections override inferred facts. The console displays provenance and offers edit and delete controls. On deletion, remove searchable content, invalidate caches, and delete derivatives or regenerate them from permitted sources. Keep a deletion ledger with minimal opaque identifiers separately available from the restored database snapshot. Reapply it before serving traffic. Re-extraction, summarization and index rebuilds check the ledger before writing. Disclose backup expiry. Export owner-selected scope with provenance and exclude secrets.

## Retention defaults (approved 2026-12-12; automated expiry pending)
| Record | Default |
|---|---|
| Raw audio | Ephemeral; no durable retention |
| Conversation transcript | 90 days, configurable |
| Confirmed preferences and facts | Until deleted, superseded or expired |
| Unreviewed candidates | 30 days |
| Completed tasks | 180 days |
| Redacted audit metadata | 180 days |
| Encrypted backups | 30 days |

Derived summaries must follow source sensitivity and deletion policy. Legal or company-specific requirements may require different settings; do not onboard company data until approved. Provider-side retention is separate and must be reviewed.

## Tests
M-01 R1: recall an explicit preference after restart and provider change (MEM-01). M-02 R1: deletion survives restore and stays absent from lookup, caches and re-extraction (MEM-02). M-03 R2: cross-workspace queries return only authorized records (WS-02). M-04 R2: conflicting facts surface with provenance (MEM-03). M-05 R3: consolidation is idempotent and cannot alter grants (MEM-04). M-06 when embeddings are introduced: deletion removes vectors and persists through reindexing, and embedding failure falls back to scoped lookup. Track retrieval relevance, deletion completeness, candidate acceptance and extraction cost.
