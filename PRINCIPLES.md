# Sanding — Product and Engineering Principles

**Version:** 0.1 | **Status:** Draft for review | **Date:** 2026-12-11

These principles govern requirements, implementation and changes. MUST denotes a mandatory baseline; SHOULD denotes a default that may be overridden with a documented rationale.

| ID | Principle | Implementation rule |
|---|---|---|
| P01 | Identity over interface | Identity and durable state MUST live outside physical devices and model providers. |
| P02 | Continuity over sessions | Commitments and authorized scheduled work MUST survive disconnects and process restarts. |
| P03 | Proactive, not intrusive | Evaluate urgency, availability, quiet hours, deduplication and expiry before interrupting. |
| P04 | Agency over conversation | Tools MUST have explicit contracts, authorization and auditable outcomes. Never claim completion without evidence. |
| P05 | Trust over autonomy | Permissions MUST be checked outside the model; learned preferences cannot elevate privileges. |
| P06 | Context over commands | Retrieve only relevant, authorized memory and distinguish facts from assumptions. |
| P07 | Embodiment over decoration | Facial expressions and movement SHOULD convey useful interaction state; motion remains bounded locally. |
| P08 | Provider independence | Use adapter interfaces and configurable routing; no identity or commitments in provider-only storage. |
| P09 | Cloud-first independence | Runtime MUST work on a VPS without a personal computer or device connection. |
| P10 | Privacy by default | No continuous cloud audio streaming, camera off by default, no raw audio retention by default. |
| P11 | Honest companionship | Disclose AI nature; expressions are simulated; avoid dependency-promoting or manipulative behavior. |
| P12 | Owner control | Provide memory inspection/correction/deletion, mute, stop, permission revocation and notification controls. |
| P13 | Workspace boundaries | Personal and organizational data MUST remain scoped across retrieval, tools, logs and exports. |
| P14 | Simple before distributed | Prefer modular monolith, PostgreSQL and Compose; add infrastructure only with measured need. |
| P15 | Resilience and cost discipline | Bound retries, timeouts, model spending, task execution and queue growth. Degrade honestly when unavailable. |
| P16 | Open interfaces | Device protocol and extension boundaries SHOULD be documented and portable; open-core licensing requires explicit review. |
| P17 | Testable behavior | Each requirement MUST have acceptance criteria; hardware-dependent assumptions require a real-device spike. |

## Decision governance
Record architectural decisions with context, alternatives, decision, consequences, owner and status. Changes to confirmed product baseline require owner approval. Security and privacy controls are not optional optimizations. Where principles conflict, safety, authorization and privacy take precedence over convenience, autonomy or latency.

## Engineering definition of done
A change has tests, failure behavior, telemetry without unnecessary personal content, permission checks where relevant, migration/rollback instructions where relevant, and updated documentation. No secrets in source control, firmware images, prompts or logs. Dependencies and redistribution rights must be reviewed before public release.
