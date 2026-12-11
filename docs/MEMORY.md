# Sanding — Memory and Adaptation Specification
Version 0.2 | Draft | 2026-12-11

## Design
PostgreSQL is canonical. R1 uses explicit preferences and scoped exact or lexical lookup. Add a derived vector index only when retrieval evidence justifies it. Cloud providers receive the minimum authorized context. Identity and history survive model switches, disconnection and restarts. Scope records by owner and workspace from R1. Treat model inference as unconfirmed.

The [factory voice experiment](FACTORY-VOICE-MCP.md) uses a disposable synthetic fixture and redacted tool audit data. Factory conversation history and persona remain under the factory service's controls. Test any later history import, ownership, and deletion rights separately before using vendor-managed conversation data as Sanding memory.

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

## Proposed retention defaults (owner approval pending)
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
