# Sanding — Product Vision

**Version:** 0.1 | **Status:** Draft for review | **Publisher:** theLabs | **Date:** 2026-12-11

> Intelligence by your side.

## 1. Vision
Sanding is an open, persistent, proactive embodied AI companion for everyday life and work. It combines companionship, executive assistance and authorized autonomous agency in one enduring identity. M5Stack StackChan is the first physical endpoint, not the product itself.

## 2. Problem
Most assistants are reactive, session-oriented and tied to a particular application or model. Notifications are fragmented, context is lost, and delegating work requires navigating multiple tools. Sanding aims to provide continuity, physical presence and a single conversational interface to authorized capabilities.

## 3. Product pillars
| Pillar | Value | Example |
|---|---|---|
| Companion | Familiarity and continuity | Remembers preferences and follows up on previous discussions. |
| Assistant | Practical daily support | Prepares agenda and reminds the owner of commitments. |
| Agent | Authorized initiative | Delegates research, tracks completion and reports results. |

The pillars share one identity and memory; they are not separate personas. Expressions simulate interaction states, not subjective feelings or consciousness. Sanding must not encourage emotional dependency or misrepresent itself as human.

## 4. Audience and positioning
Initial audience: the founder as a single owner with StackChan, multiple work contexts and a cloud-hosted runtime. Later: developers, self-hosters and knowledge workers seeking programmable physical AI companions. Enterprise and hardware partnerships are opportunities, not initial commitments.

## 5. Confirmed baseline
- Personal project first; public product later; open-core direction.
- One persistent identity per owner, with a customizable personal name.
- Cloud-first self-hosted VPS; no local computer, local LLM or GPU dependency.
- OpenRouter preferred for Sanding-owned LLM inference. Direct and alternative cloud providers remain available through adapters. Speech and embeddings may use separate providers.
- StackChan first; hardware-neutral protocol and runtime.
- Touch activation and a local wake-word target, subject to R0 hardware validation; configurable per-capability autonomy; memory and adaptive behavior.
- Proposed public paths: `thelabs.id/en/sanding`, `sanding.thelabs.id`, repository `theLabs/sanding`. Availability and trademark clearance are not verified.

## 6. Experience
Morning: a concise briefing when the owner is available. During work: the owner asks Sanding to remember a commitment or delegate research. Sanding tracks work on the VPS, reports useful outcomes when appropriate, and remains quiet during focus periods. When the robot disconnects, scheduled activities continue; upon reconnection Sanding delivers only relevant, unexpired notifications. A web console provides access without the robot.

## 7. Differentiation hypotheses
Persistent model-independent identity, programmable capabilities, physical expression, privacy controls, and event-driven initiative may differentiate Sanding. These are hypotheses to validate, not claims of uniqueness. Measure usefulness, reliability and interruption quality before investing in commercialization.

## 8. MVP and non-goals
R1 is a personal pilot with English and Indonesian voice, touch, expressions, persistent identity and explicit preferences, durable reminders, and a small web console. The first MVP adds one useful read-only MCP capability in R2. A personal calendar briefing is a candidate. The R3 roadmap develops broader initiative, authorized delegation and adaptive behavior after pilot review. Custom hardware, a marketplace, always-on camera, unrestricted autonomy, multi-user commercial service and model training are outside the first MVP.

The [factory voice experiment](docs/FACTORY-VOICE-MCP.md) tests a path to a personal pilot by keeping the existing StackChan voice setup and giving it one synthetic Sanding tool. It tests usefulness while the production voice route remains open. The durable identity, memory, and reminder schedule belong to Sanding's VPS design. A pilot limited to console reminders would need owner approval.

## 9. Success measures
Proposed pilot targets: at least 90% success on scripted voice/task scenarios in each language, at least 95% of due reminders recorded within 60 seconds when the VPS scheduler and database are available, and zero unauthorized capability actions in acceptance tests. Set latency, task-success and cost review thresholds before the pilot. Over two to four weeks, compare recurring tasks on the robot and the owner's usual phone or console. Record eligible attempts, outcomes, cost, reconnect behavior and reasons for choosing each interface. Evaluate broader proactive notification usefulness when that feature enters a pilot.

## 10. Long-term direction
Support additional physical and digital endpoints, capability SDK, optional managed hosting and curated integrations. Potential interfaces with Anyam, Tempa and other theLabs projects require separate API and permission verification. Public launch requires licensing, support, privacy and market validation. Open-core packaging and licenses remain to be finalized.
