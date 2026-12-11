# Sanding — System Architecture

**Version:** 0.1 | **Status:** Draft for review | **Date:** 2026-12-11

## 1. Architectural intent
Cloud-first, single-owner, modular monolith with a separate background worker. Sanding owns durable identity, memory, scheduling, policy, and orchestration on the VPS. OpenRouter is preferred for Sanding-owned LLM inference. Speech, embeddings, and direct LLM providers remain configurable. Operation requires neither a GPU nor a local PC.

### Factory voice experiment

```mermaid
flowchart LR
  D[Factory StackChan] <-->|Voice and device session| X[XiaoZhi AI Agent]
  V[Connector on Sanding VPS] -->|Opens outbound WSS session| X
  V -->|Scoped read-only invocation| C[Sanding synthetic reminder tool]
```

The [R0 experiment](docs/FACTORY-VOICE-MCP.md) reuses the factory pairing, voice service and conversational state. The connector publishes one synthetic tool from the VPS. XiaoZhi chooses when to invoke it and receives its result. Sanding validates the call and owns the fixture and audit decision. The test is limited to tool requests and replies during user-initiated conversations. Provider-independent conversational identity and Sanding-initiated playback remain route-selection gates.

### Direct device architecture

The following design applies when StackChan connects to Sanding for voice and device control. The existing direct VPS bench remains available to compare latency and capabilities.

```mermaid
flowchart TD
  D[StackChan] <-->|WSS TLS| P[Caddy reverse proxy]
  U[Web console] <-->|HTTPS| P
  P --> A[FastAPI runtime]
  A --> F[Authenticated browser console]
  A --> DB[(PostgreSQL)]
  W[Background worker and scheduler] <--> DB
  A --> G[AI adapter layer]
  W --> G
  G --> O[OpenRouter and other cloud AI]
  A --> C[Capability policy and executor]
  W --> C
  C --> X[Approved MCP / APIs / external agents]
```

## 2. Technology decisions
| Layer | Proposed choice | Rationale |
|---|---|---|
| Device | Factory voice with MCP for the next R0 experiment. Direct firmware adapter remains a candidate. | Compare observed tool use, latency, voice ownership and reminder delivery before selecting the pilot route. |
| API | Python / FastAPI | Async IO and AI tooling. |
| UI | Minimal authenticated browser console | Serve from FastAPI if that is the simplest pilot deployment. Use established MFA. |
| Persistence | PostgreSQL | Transactional state and scoped lookup. Add a vector index when measured retrieval needs justify it. |
| Jobs | PostgreSQL durable jobs, dedicated worker | Avoid extra broker for initial scale. |
| Edge | Caddy | TLS termination and routing. |
| Deployment | Ubuntu LTS, Docker Compose | Reproducible single VPS. |
| Observability | OpenTelemetry-compatible structured telemetry | Diagnose voice, jobs and providers. |

Start with 4 vCPU, 8 GB RAM, 80 GB SSD as a sizing hypothesis; 2 vCPU/4 GB may suffice. Singapore or another suitable nearby region subject to latency, cost and data handling. Benchmark before committing. No current vendor pricing or hardware compatibility verified in this documentation pass.

## 3. Modules and boundaries
Device gateway: enrollment, sessions, protocol validation, commands, audio streaming. Interaction: voice pipeline, turn coordination, cancellation. Identity: versioned personality and language. Memory: extraction, retrieval, consolidation, deletion. Context: workspace and user availability. Behavior: state-to-expression mapping. Awareness: event ingestion, relevance and notification decisions. Tasks: persistent jobs, scheduler, delegation. Capabilities: registry, policy, approvals, execution and audit. AI gateway: provider adapters, routing and budgets. Console/API: authenticated management. Modules expose typed interfaces; do not read another module's tables directly except through defined repository interfaces.

## 4. Device protocol (initial design)
Versioned JSON control envelopes over WSS: `version`, `message_id`, `type`, `device_id`, `session_id`, `timestamp`, `correlation_id`, `payload`. Authenticate before accepting events. Device identity derived from credential, not trusted from payload. Binary audio frames negotiated separately with codec, sample rate, channels and stream ID. Exact framing and codec are hardware-spike decisions.

The [device protocol](docs/DEVICE-PROTOCOL.md) owns the message catalog. R0 may reuse an upstream transport through an adapter that preserves Sanding's expiry, sequencing and cancellation rules. The device enforces motion bounds and local stop and mute. The device connects outbound and resynchronizes on reconnect.

On the factory route, the connector uses the vendor MCP session and exposes capability calls only. The device remains paired to the factory agent. The direct command envelope and Sanding enrollment apply when the device connects directly to the VPS.

## 5. Voice sequence
Touch or local wake word opens turn; device streams audio after activation. Gateway validates session and limits. STT produces transcript; context retrieves authorized memories; LLM produces response or typed tool proposal; policy validates proposals; TTS streams audio; behavior engine sends bounded state changes. Turn cancellation stops playback and cancels outstanding inference where supported. Raw audio ephemeral by default. Fallback: clear error state and console status if cloud unavailable. Realtime speech-to-speech adapter may later replace the pipeline without changing identity or policy.

That sequence describes the direct route. On factory voice turns, Sanding observes only the calls and metadata the tool connector exposes. Ordinary conversation may continue using factory voice when the connector is unavailable. A Sanding tool failure should be visible during pilot validation.

## 6. AI gateway
Interface families: `generate`, `embed`, `transcribe`, `synthesize`, optional `realtime` and `vision`. Route by capability, supported modalities, workspace data policy, budget, latency and availability. OpenRouter initial general LLM adapter; alternative direct adapters configured independently. Store normalized usage with provider/model identifiers and cost estimates; reconcile actual billing where available. Fall back only to providers approved for that data scope. Never silently resend sensitive context to an unauthorized provider. Handle streaming, cancellation, rate limits and bounded retries. Provider output is untrusted; validate tool arguments and structured responses.

## 7. Memory and data flow
PostgreSQL is the source of truth. R1 retrieves explicit preferences and permitted history through scoped exact or lexical lookup. Any future embeddings are derived data scoped by owner, workspace and model version. Apply authorization before ranking. Deletion covers derived records and caches, and restore reapplies a deletion ledger before serving traffic. R3 consolidation checks that ledger and presents sensitive or conflicting candidates for review. Identity and commitments remain in Sanding's database across provider switches.

## 8. Events, scheduling and actions
The VPS is the sole reminder scheduler in R1. It records each due occurrence in the console and queues eligible device delivery without inference. Derive a stable occurrence ID from the reminder ID and scheduled UTC instant. Deleting a reminder cancels its pending and deferred occurrences. Use a durable notification outbox and leased jobs with bounded retries. Retry speech before expiry when playback is known to have failed or the device can durably deduplicate across reconnect and reboot. Otherwise surface uncertain playback in the console. Track dispatch, playback and explicit acknowledgment separately. A missing user acknowledgment after confirmed playback does not trigger repeat speech. External actions use idempotency keys and reconcile uncertain outcomes before retrying.

## 9. Authorization and threat model
Trust boundaries: physical device, internet, VPS services, cloud AI, external tools and web console. Threats include stolen device credentials, unauthorized workspace access, malicious tool results/prompt injection, replay, secret leakage, unexpected action and resource exhaustion. Use unique revocable device tokens, HTTPS/WSS, authenticated console with MFA, scoped grants, encrypted secrets, private DB, rate limits, redacted audit records and resource limits. Treat external content as data, not instructions. Model cannot grant privileges. Approval binds exact action, workspace, arguments, expiry and owner. High-impact actions excluded or require authenticated approval. Voice alone is not sufficient authentication for sensitive actions. Camera disabled; mute and stop local.

## 10. Deployment and recovery
Compose services: `proxy`, `api`, `worker`, `postgres`, and a separate console service only if the selected UI needs one. Only the proxy exposes public application endpoints. Use a persistent DB volume, encrypted offsite backups, restore drills and a migration rollback plan. Include worker heartbeat, queue-age alerts, restart policies and health checks. Inject secrets at runtime. A single VPS is a failure domain.

## 11. Repository layout
```
sanding/
  apps/{server,worker,console,stackchan}/
  packages/{core,identity,memory,behavior,awareness,autonomy,capabilities,ai_gateway,device_protocol,sdk}/
  integrations/{mcp,calendar,agents}/
  infrastructure/{docker,deployment,backup}/
  tests/{unit,integration,e2e,hardware}/
  docs/
  docker-compose.yml
  README.md
```
Python and TypeScript packages have language-specific build tooling; protocol contracts shared via versioned schemas rather than importing Python into firmware.

## 12. Implementation sequence and unresolved decisions
1. R0 next step is a factory voice session that proves discovery and invocation of one synthetic VPS tool. Preserve the factory recovery path and record comparable timings. Keep direct VPS audio and device-control tests available.
2. Select the R1 voice route after reviewing identity, provider independence, data scope, local controls, and unsolicited reminder delivery. Implement the corresponding enrollment, voice, expression, and identity slice.
3. Add durable tasks, reminders, web console, memory management and backup.
4. After pilot review, add one scoped read-only MCP tool to complete the first MVP. A personal calendar briefing is a candidate. Broader R2 work adds approval policy and multi-workspace controls as needed.
5. Use pilot results to prioritize R3 proactive evaluation, external delegation and adaptive memory.

ADR candidates: firmware selection; codec/protocol; speech providers; embedding dimension/migration; job lease design; secret encryption and key management; retention and backup defaults; open-core license boundaries. All are proposed design decisions, not tested implementation facts.
