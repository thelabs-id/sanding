# Sanding — System Requirements

**Version:** 0.1 | **Status:** Draft for review | **Date:** 2026-12-11

## 1. Scope and terminology
Owner: initial single authenticated user. Companion: persistent AI identity. Device: physical endpoint. Workspace: isolation boundary for personal or company data. Capability: a registered action with schema, permissions and execution policy. R0 tests hardware feasibility and whether [factory voice can call a Sanding tool](docs/FACTORY-VOICE-MCP.md). R1 is the personal pilot. R1 plus one useful read-only MCP capability in R2 is the first MVP. Broader R2 work and R3 depend on pilot results. Priorities: MUST mandatory for assigned release; SHOULD desirable.

## 2. Functional requirements
Each row defines a mandatory requirement and minimum acceptance evidence unless marked SHOULD.

| ID | Release | Requirement | Acceptance evidence |
|---|---|---|---|
| ID-01 | R1 | One persistent companion identity per owner, configurable name, voice, language, personality and expression profile. | Settings and identity survive restart and provider switch. |
| ID-02 | R1 | English and Indonesian conversation; configurable language with automatic detection where supported. | Scripted conversations in both languages on actual device. |
| DEV-01 | R1 | Secure enrollment, unique device credential, revocation and authenticated connection. | Unknown/revoked device rejected; enrolled device reconnects. |
| DEV-02 | R1 | Touch activation; local wake word if supported by selected firmware. | Touch works; wake-word spike passes or documented touch-only fallback approved before release. |
| DEV-03 | R1 | Capture and play audio, interrupt playback, render idle/listening/thinking/speaking/error states. | Actual device demonstrates states and interruption. |
| DEV-04 | R1 | Local mute and stop; bounded servo commands; offline indicator. | Stop overrides queued motion/audio and mute prevents new capture transmission. |
| DEV-05 | R1 | Reconnect with backoff, synchronize state, reject stale commands. | Network outage test; no repeated expired action. |
| AI-01 | R1 | OpenRouter preferred LLM gateway; configurable alternative adapter and model per capability. | Switch between two configured providers without losing identity. |
| AI-02 | R1 | Separate interfaces for STT, TTS, embeddings and optional realtime speech. | Replace one speech adapter without changes to companion domain. |
| AI-03 | R1 | Timeouts, bounded retries, fallback, usage accounting and budget limits. | Simulated failure and exhausted budget produce graceful response. |
| MEM-01 | R1 | Persist conversation history and explicit owner preferences, with timestamps and source. | Recall preference after restart; source available for inspection. |
| MEM-02 | R1 | Owner can inspect, correct and delete memory. | Deleted entry and derived content stay out of retrieval, caches and re-extraction after restore. Test index deletion when an index is introduced. Document backup expiry. |
| MEM-03 | R2 | Structured episodic, semantic, prospective and procedural memory, with confidence and workspace scope. | Conflicting memories surfaced; unauthorized scope never retrieved. |
| MEM-04 | R3 | Periodic consolidation and preference learning, no permission elevation. | Reviewable changes; injected privilege request has no effect. |
| TASK-01 | R1 | Create, list, update, cancel and persist owner tasks/reminders with timezone. | Reminder survives runtime restart and device disconnect. |
| TASK-02 | R2 | Scheduled and external events processed durably with retries, deduplication and expiry. | Duplicate events do not duplicate user-visible reminders. |
| TASK-03 | R3 | Delegate authorized work to external agent, track status, cancel where supported and report verified result. | Successful, failed and canceled jobs tested. |
| PRO-01 | R1 | Schedule and record reminders on the VPS without inference, apply quiet hours, and track device dispatch, playback and explicit acknowledgment separately. | Offline reminder appears in console. Restart, reconnect, recurring occurrences and ambiguous playback do not cause duplicate or expired speech. |
| PRO-02 | R2 | Focus mode, urgency, cooldown, notification history and feedback for broader notifications. | Low-priority events deferred during focus; urgent exceptions follow policy. |
| PRO-03 | R3 | Scheduled briefing and proactive evaluation of approved event sources. | Test event causes notify, defer or ignore according to policy. |
| CAP-01 | R2 | Capability registry with schema, scope, risk and execution limits. The first MVP ships one useful read-only MCP capability on synthetic or explicitly approved data. | Scoped tool works, unauthorized calls and data sources are rejected, and its results enter durable memory only after owner confirmation. |
| CAP-02 | R2 | Per-capability grants cover L1–L5 (observe, recommend, approval-required execution, bounded preauthorization, and delegation). L0 conversational response is the baseline. | Tests cover grant modes and confirm that the model cannot bypass policy. |
| CAP-03 | R2 | Approval binds exact action arguments, scope, expiry and owner identity. | Modified or replayed approval rejected. |
| CAP-04 | R2 | Calendar read and briefing integration SHOULD be first external productivity capability. | Authorized calendar summary with correct timezone; missing access handled honestly. |
| CAP-05 | R3 | External write actions require explicit policy; consequential actions require fresh authenticated approval. | Email-send or equivalent mock cannot execute without approval. |
| WS-01 | R1 | Every durable record scoped to owner and workspace, even if only personal workspace is enabled. | Automated isolation tests and scoped schema. |
| WS-02 | R2 | Multiple workspaces, scoped credentials, explicit workspace switching. | Personal/company records never mixed without explicit authorized transfer. |
| UI-01 | R1 | Authenticated web console: device state, identity, tasks, notifications, memory and AI settings. | Owner can manage settings with robot offline. |
| UI-02 | R2 | Capability policies, approvals, audit views, workspace settings and provider usage. | Owner can revoke access and inspect outcomes. |
| OPS-01 | R1 | VPS operation independent of local PC; durable worker and scheduler. | Shut down local computer and device; scheduled job still executes. |
| OPS-02 | R1 | Backup, restore, health checks and recovery documentation. | Restore into clean environment and verify identity/tasks. |

## 3. Behavioral rules
Interaction loop handles user requests; awareness loop processes events; reflection loop consolidates memory and commitments. Rules filter ordinary events before invoking models. Model outputs are proposals, never authority. Each event produces an explicit outcome: ignore, defer, notify, propose action or execute authorized action. Notifications carry source, priority, deduplication key, expiry and workspace. Use a neutral expression if state is unknown; no simulated emotion may override safety or user instructions.

## 4. Data requirements
Entities: Owner, Companion, Device, Workspace, Membership, Conversation, Message, Memory, Task, Event, Notification, Capability, Grant, Approval, Execution, ProviderConfig, UsageRecord and AuditEvent. Each durable record has UUID, timestamps, relevant scope and lifecycle state. Memory additionally has type, provenance, confidence, validity and retention class. Store UTC timestamps, display owner timezone (initially Asia/Jakarta). Never retain raw microphone audio by default. Camera disabled by default. Retention settings and backup expiration must be documented and configurable.

## 5. Non-functional requirements
Targets below are proposed pilot objectives, not verified performance guarantees.

| ID | Requirement | Target / test |
|---|---|---|
| NFR-01 | Voice responsiveness | Provisional p95 <= 5 seconds from end of utterance to first substantive audible reply on the actual device under normal conditions. Measure activation-to-local-feedback separately and report by language. |
| NFR-02 | Reminder dispatch | >=95% of due occurrences recorded in the console within 60 seconds while the VPS scheduler and database are available. Report device dispatch, playback and acknowledgment separately. |
| NFR-03 | Availability | Pilot objective 99% monthly runtime availability; single VPS is not HA. |
| NFR-04 | Recovery | Proposed RPO 24h, RTO 4h; validate through restore drill. |
| NFR-05 | Transport security | TLS for public endpoints; authenticated device and console; private database network. |
| NFR-06 | Authorization | Deny by default; enforce server-side for every tool and workspace operation. |
| NFR-07 | Privacy | Minimize provider payloads; no secrets in prompts/logs; deletion propagates to derived indexes. |
| NFR-08 | Cost | Owner-configurable monthly/daily budgets; fail closed for nonessential inference when exceeded. |
| NFR-09 | Reliability | Persist jobs and idempotency keys; use bounded retries, dead-letter state and reconciliation for uncertain external outcomes. |
| NFR-10 | Observability | Structured redacted logs, health/readiness, job age, error rates, latency and model spend. |
| NFR-11 | Portability | Compose deployment, documented env settings, database migrations and provider adapters. |
| NFR-12 | Safety | Local motion bounds, no remote unbounded motion, stop/mute override; no unauthorized action in tests. |

## 6. Release gates
R1 follows the R0 hardware gate and demonstrates audio and expressions, a secure VPS connection, persistent identity, reminders, a web console and backup restore. Set review thresholds before piloting. The first MVP adds the CAP-01 read-only MCP slice after pilot review. Broader R2 requires scoped retrieval, workspace isolation and approval tests. R3 requires delegation, proactive policy, notification feedback and adaptive memory tests. Run integration tests with mock providers plus real hardware and at least one cloud provider. Record failures and owner-approved deviations before release.

For R0, a successful factory voice experiment establishes that XiaoZhi discovered one synthetic read-only tool, invoked it on the VPS, and spoke the current result. CAP-01 release acceptance still requires evidence against its defined scope. The chosen route must separately meet the R1 gates for identity and provider switching (ID-01, AI-01), device controls and recovery (DEV-01–05), memory ownership and deletion (MEM-01–02), and Sanding-initiated reminder delivery (PRO-01), unless the owner approves a specific limitation.

## 7. Out of scope and open decisions
No public multi-tenant SaaS, marketplace, biometric identity, autonomous financial transactions, unrestricted computer access, custom hardware, camera monitoring or local model hosting in initial MVP. Open: exact hardware revision, firmware route, audio codec, STT/TTS providers, wake word feasibility, retention defaults, budget thresholds, licensing and public name clearance. Company integrations require separate authorization and privacy assessment.
