# ADR 0001 — Pilot voice route: factory XiaoZhi voice with Sanding MCP tools

**Status:** Accepted | **Date:** 2026-12-11 | **Owner:** Sanding owner

## Context
R0 compared two voice routes on the K151 with firmware v1.6.2.

- **Direct VPS voice.** The robot streams audio to Sanding's bridge, and Sanding runs STT, LLM and TTS through OpenRouter. It worked end to end over `wss://sanding.thelabs.id`. Server-side, the time from detected end of speech to first reply audio was 5.6 to 14.3 s. Batch TTS caused most of the delay, so the 5 s target would require streaming TTS or another provider.
- **Factory voice with MCP.** The robot keeps its factory XiaoZhi pairing. A connector on the VPS publishes Sanding tools to the vendor agent. Five logged tool invocations returned the current VPS value, which the robot spoke in English. The owner reports that factory replies are much faster.

See [FACTORY-VOICE-MCP.md](../FACTORY-VOICE-MCP.md) and [R0-HARDWARE-FEASIBILITY.md](../R0-HARDWARE-FEASIBILITY.md).

## Decision
Use factory XiaoZhi voice for the R1 pilot. Sanding capabilities reach the robot as MCP tools through an outbound VPS connector. Sanding's VPS remains the source of truth for identity settings, memory, reminders, policy and audit. The direct VPS bench stays available for comparison and as a fallback route.

## Alternatives
- **Direct VPS voice with streaming TTS.** Sanding would own identity and voice and could speak unprompted. This requires more build work and is currently too slow.
- **Community firmware MOD.** Unevaluated on this unit.

## Consequences
- The vendor controls conversation, persona, voice, transcripts and the interaction state. These are outside Sanding's deletion and provider-switch guarantees (ID-01, AI-01, MEM-02 for conversation content). Vendor terms, processing location and retention need review before personal or company data flows through tools (SECURITY.md).
- Sanding cannot currently make the robot speak first. Reminders are scheduled on the VPS and recorded in the console. The robot can retrieve them through a tool when asked. Spoken unprompted delivery (PRO-01) remains open; the owner approved this console-only / pull-on-request limitation for the R1 pilot on 2026-12-12.
- Local stop, mute, reconnect and Indonesian replies must be verified on the factory route (DEV-02–05, ID-02). One Indonesian request returned an English reply. Wake word: the owner reports (2026-12-11) that the factory firmware wakes hands-free on the spoken wake word without speaking close to the device; distance and false starts are not yet measured.
- Real reminder data reaches the vendor only as explicitly approved data (REQUIREMENTS CAP-01): robot access is off by default, and turning it on requires the owner to confirm the vendor-terms review in the console. The approval is timestamped, audited, and cleared when access is turned off. The tool returns titles and times, never notes; reminders marked private are excluded; quiet hours hold back titles of reminders without a quiet-hours opt-in (BEHAVIOR.md).
- Preferences reach the vendor under a separate approval (Settings → Robot memory). The robot can look up confirmed, non-private preferences and suggest new ones. Suggestions stay unused until the owner confirms them in the console (MEMORY.md, R1 implementation).
- Tool descriptions are part of the contract. They must state when values change, or the vendor agent may reuse stale answers.
- The `MCP_ENDPOINT` URL is a credential. Keep it only in the VPS service environment, and document its rotation and revocation behavior.

**Update 2026-12-12:** the direct VPS bench is no longer publicly reachable. Its Caddy route (`/xiaozhi/*`) was removed and the `sanding-bridge` and `sanding-voice` services were stopped and disabled ([SECURITY-REVIEW.md](../SECURITY-REVIEW.md) #5). Its code and unit files remain on the VPS, so it can be restored for a comparison by re-adding the route and starting the services.

**Owner pilot approvals (2026-12-12):** the owner formally approved the following R1 pilot limitations inherent to this route:
- Console-only / pull-on-request reminder delivery (`PRO-01`; no unsolicited robot speech in R1).
- Vendor ownership of live conversation voice, persona, interaction state, and conversation history/transcripts (`ID-01`, `AI-01`, `MEM-01`, `MEM-02` for conversation content); Sanding's persistence, provider-independence, and deletion guarantees apply to identity settings, reminders, and explicit preferences.
- Vendor access point caller-binding limit ([SECURITY-REVIEW.md](../SECURITY-REVIEW.md) #2: Sanding cannot identify which device or speaker initiated a call). The revocation and endpoint-rotation drill remains open before the pilot.
