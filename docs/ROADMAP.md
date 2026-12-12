# Sanding — Implementation Roadmap
Version 0.2 | Draft | 2026-12-11

## Delivery strategy
Personal-first, public later; one StackChan and one owner, VPS-hosted modular monolith. OpenRouter remains preferred for Sanding-owned generation. The factory XiaoZhi voice service is an R0 candidate for the pilot. Each route is designed to run without the development PC or a GPU. Each release must be usable and independently tested. Requirements.md IDs are authoritative.

## R0 — Feasibility spike (pre-release)
Keep the working factory K151 setup and run the [factory voice MCP experiment](FACTORY-VOICE-MCP.md) next. Confirm the VPS connector goes online, the factory AI discovers the single synthetic tool, and explicit voice requests return the current VPS value. Measure ordinary factory turns and tool turns separately in English and Indonesian.

Keep the [direct VPS voice bench and evidence](R0-HARDWARE-FEASIBILITY.md) available for comparison. Continue local stop, mute, reconnect, wake word and recovery checks on the route considered for release. Decide the R1 voice route after reviewing the timing, privacy, identity and unsolicited-reminder evidence. A touch-only pilot or console-only reminder limitation requires owner approval.

## R1 — Talking companion
| Workstream | Deliverable | Requirements |
|---|---|---|
| Infrastructure | Docker Compose, Caddy, FastAPI, PostgreSQL, worker, backup and health | OPS-01–02 |
| Identity and AI | Versioned personality, OpenRouter and alternative adapter, speech adapters, budgets | ID-01–02, AI-01–03 |
| Device | Enrollment, audio, expressions, motion, touch, stop, mute, reconnect | DEV-01–05 |
| Memory | History, explicit preferences, correction and deletion | MEM-01–02, WS-01 |
| Tasks | Durable reminders, offline queue and notification reconciliation | TASK-01, PRO-01 |
| Console | Authenticated configuration, device/task/memory views | UI-01 |

Gate: demonstrate both languages, a provider switch that preserves identity, a deterministic reminder with the robot and local PC offline, quiet-hours behavior, restore and security checks. Benchmark NFR-01–04 and agree on latency, EN/ID task success and cost review thresholds before a two-to-four-week owner pilot. Compare recurring tasks on the robot and the owner's usual interface. Review missed thresholds before expanding scope.

## R2 — Working companion
After R1 pilot review (`REQUIREMENTS.md` §6), ship one useful read-only MCP capability to complete the first MVP (CAP-01), backed by a server-side capability registry, per-capability grants, bound single-use approvals and console controls (CAP-01–03, UI-02). Ahead of that release gate, an initial R2 slice is implemented and available for testing (2026-12-12): `weather.forecast` (`sanding_weather`) using zero-account Open-Meteo with optional MET Norway fallback and preset city options, `web.search` (`sanding_search`) using a self-hosted SearXNG container as primary (forwarding queries to configured upstream engines) with optional Jina AI Search (`s.jina.ai`) fallback, strict provider allowlists, shared hourly limits, DB RLS/function isolation (`GRANTS_V2`/`GRANTS_V3`, migrations `0007`/`0008`), and `reminders.create` demonstrating L0–L4 grant enforcement and single-use exact-action bound approvals (L5 delegation and workspace/provider-usage UI views remain for broader R2/R3). Personal calendar (CAP-04) remains an optional next external capability when ready to connect an account. Broader R2 adds structured memory, workspaces, external events, notification controls and usage views (MEM-03, TASK-02, PRO-02, WS-02, UI-02).

## R3 — Proactive companion
Use pilot evidence to prioritize briefing, approved event sources, proactive decisions, external agent delegation, and reviewable adaptation. External writes require explicit policy and consequential actions require fresh approval. Requirements: MEM-04, TASK-03, PRO-03, CAP-05. Gate: verified outcomes, cancellation and reconciliation, bounded notifications, grant boundaries and regression checks.

## Post-MVP candidates (not commitments)
Potential integrations include Anyam after its job and permission contract is verified, and Tempa after capability provenance and permissions are verified. Sebar and company systems need a specific use case and separate authorization. Other candidates include additional hardware, mobile and desktop clients, a capability SDK and hosted multi-user service.

## Engineering workflow
Keep one monorepo; issue per requirement or technical decision; link tests and acceptance evidence. Use feature branches, review, CI lint/type/unit/integration tests and secret/dependency checks. Hardware-in-loop test before tagged release. Maintain migration and rollback instructions; publish limitations and reproducible deployment guide. Track latency, reminder reliability, task success, notification usefulness, memory relevance, provider cost, security failures and uptime. No release gate waived silently.

## Decision register
| Decision | Owner / evidence | When |
|---|---|---|
| Pilot voice and tool route | Decided 2026-12-11: factory XiaoZhi + MCP ([ADR 0001](adr/0001-pilot-voice-route.md)). Owner approved R1 pilot limitations (console-only reminders, vendor-owned voice/transcripts, caller-binding limit) on 2026-12-12 | R0/R1 |
| Firmware and codec for the direct route | Hardware spike | When needed for comparison |
| Wake word feasibility | Actual device test | R0 |
| Speech providers and model routing | Latency, quality, cost and privacy tests | R0/R1 |
| VPS sizing/region | Load and latency benchmark | R1 |
| Retention, quiet hours, pilot thresholds and budgets | Approved 2026-12-12: retention defaults ([MEMORY.md](MEMORY.md)), quiet hours 22:00–07:00 Asia/Jakarta ([BEHAVIOR.md](BEHAVIOR.md)), NFR-01–04 targets & ≥90% EN/ID task success, Sanding VPS inference cost $0 / N/A on R1 factory route | R1 |
| Company provider policies | Workspace authorization | R2 |
| External agent API | Integration contract | R3 |
| Public release and brand clearance | Owner review | Before public launch |

## Definition of done
Requirement implementation reviewed; tests pass; security/privacy impacts documented; deployment and rollback reproducible; observability in place; hardware-specific behavior tested where relevant; open defects recorded and accepted by owner. Documentation changes accompany behavior changes. No production readiness claim without evidence.
