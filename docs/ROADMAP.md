# Sanding — Implementation Roadmap
Version 0.2 | Draft | 2026-12-11

## Delivery strategy
Personal-first, public later; one StackChan and one owner, VPS-hosted modular monolith. OpenRouter preferred for cloud LLMs, independent speech adapters. No local computer or GPU required in operation. Each release must be usable and independently tested. No calendar commitments or effort estimates until hardware spike. Requirements.md IDs are authoritative.

## R0 — Feasibility spike (pre-release)
Follow the [R0 test plan and evidence log](R0-HARDWARE-FEASIBILITY.md). Identify the actual board, firmware and recovery route. Compare official/XiaoZhi and community firmware paths. Prove bilingual cloud voice through the VPS, touch, local stop/mute, bounded motion and reconnect on the device. Evaluate local wake word and record the tested audio format, timings and memory use. R0 exits with a reproducible demonstration and a verified recovery procedure. A touch-only pilot requires owner approval if local wake word fails.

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
After pilot review, ship one useful read-only MCP capability to complete the first MVP (CAP-01). Choose an owner-approved personal data source and test scope, denied actions, provider fallback and memory confirmation. Personal calendar is a candidate (CAP-04). Broader R2 can add structured memory, workspaces, external events, notification controls and usage views (MEM-03, TASK-02, PRO-02, WS-02, UI-02). Prototype authenticated approval in the console and verify exact-action binding and replay protection (CAP-02–03) before consequential writes.

## R3 — Proactive companion
Use pilot evidence to prioritize briefing, approved event sources, proactive decisions, external agent delegation, and reviewable adaptation. External writes require explicit policy and consequential actions require fresh approval. Requirements: MEM-04, TASK-03, PRO-03, CAP-05. Gate: verified outcomes, cancellation and reconciliation, bounded notifications, grant boundaries and regression checks.

## Post-MVP candidates (not commitments)
Potential integrations include Anyam after its job and permission contract is verified, and Tempa after capability provenance and permissions are verified. Sebar and company systems need a specific use case and separate authorization. Other candidates include additional hardware, mobile and desktop clients, a capability SDK and hosted multi-user service.

## Engineering workflow
Keep one monorepo; issue per requirement or technical decision; link tests and acceptance evidence. Use feature branches, review, CI lint/type/unit/integration tests and secret/dependency checks. Hardware-in-loop test before tagged release. Maintain migration and rollback instructions; publish limitations and reproducible deployment guide. Track latency, reminder reliability, task success, notification usefulness, memory relevance, provider cost, security failures and uptime. No release gate waived silently.

## Decision register
| Decision | Owner / evidence | When |
|---|---|---|
| Firmware and codec | Hardware spike | R0 |
| Wake word feasibility | Actual device test | R0 |
| Speech providers and model routing | Latency, quality, cost and privacy tests | R0/R1 |
| VPS sizing/region | Load and latency benchmark | R1 |
| Retention and budgets | Owner approval | R1 |
| Company provider policies | Workspace authorization | R2 |
| External agent API | Integration contract | R3 |
| Public release and brand clearance | Owner review | Before public launch |

## Definition of done
Requirement implementation reviewed; tests pass; security/privacy impacts documented; deployment and rollback reproducible; observability in place; hardware-specific behavior tested where relevant; open defects recorded and accepted by owner. Documentation changes accompany behavior changes. No production readiness claim without evidence.
