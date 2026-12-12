# Sanding — Behavioral Specification
Version 0.2 | Draft | 2026-12-11

## Purpose and boundaries
Sanding is one persistent identity combining companionship, assistance and agency. Behavior is observable software state, not evidence of consciousness or feelings. The runtime on the VPS is authoritative for identity, permissions and tasks; the device is authoritative for local mute, stop and physical safety. English and Indonesian are supported. The owner can set name, voice, style, quiet hours and notification preferences. No local PC is required.

During the [factory voice experiment](FACTORY-VOICE-MCP.md), the factory agent controls conversation and its indicators. The test covers explicit requests for a Sanding result. A scheduled Sanding reminder, spontaneous robot speech, and direct interaction-state control remain separate acceptance checks for the release route.

## Identity configuration
Store versioned name, locale, voice reference, tone, humor, curiosity, formality, verbosity and proactivity (0–100). These are presentation preferences, not permissions. Keep immutable safety constraints outside the model prompt. A change is effective on the next turn; allow rollback. Provider changes must not change identity or memory. One identity per owner in MVP; workspace-specific context does not imply multiple personalities.

## Interaction state machine
| State | Trigger | Output | Exit |
|---|---|---|---|
| Offline | Connection lost | Local offline face; stop network-dependent playback | Authenticated reconnect |
| Idle | Connected, no activity | Neutral face, occasional bounded motion | Touch/wake/event |
| Listening | Explicit activation | Listening face and capture indicator | End of utterance, timeout, cancel |
| Thinking | Input accepted | Thinking face; no fabricated progress | Response, error, cancel |
| Speaking | TTS starts | Speaking face and bounded gestures | Playback complete or interruption |
| Alert | Approved notification | Priority-appropriate face; optionally speech | Acknowledge, defer, expiry |
| Muted | Local mute | Visible mute indication; capture disabled | Local unmute |
| Error | Provider or device failure | Neutral error expression and concise explanation | Recovery or timeout |

Mute and stop preempt other states. Stop clears active audio and motion commands, and cancels the current interaction where possible. It does not silently cancel unrelated durable tasks; task cancellation is explicit. Local limits override server motion requests. Focus and quiet hours are orthogonal flags. Never infer permission from a smile, gesture or proximity reading.

## Three runtime loops
Interaction: capture after activation, transcribe, resolve workspace, retrieve authorized context, reason, validate any tool proposal, respond, persist permitted records. Barge-in cancels current audio and stale turn outputs. Awareness: durable event ingestion, deduplication, policy evaluation, notify/defer/ignore/propose/execute. Reflection (R3): scheduled memory review and unresolved commitments, produce reviewable preference candidates; never modify authorization. No continuous LLM polling.

## Event and notification policy
Events contain event_id, source, owner/workspace, observed_at, type, priority_hint, correlation_id, expiry, payload and deduplication key. Validate sources and minimize payload. Apply deterministic eligibility before model evaluation. A model may recommend importance but cannot bypass policy.

| Priority | Default handling |
|---|---|
| P0 critical | Notify promptly if source and category explicitly authorized; quiet-hours exception only if configured |
| P1 time-sensitive | Notify when owner available, otherwise queue or console |
| P2 routine | Batch into briefing or deliver outside focus |
| P3 informational | Store for optional digest; no unsolicited speech |

R1 records a due reminder in the console even during quiet hours or while the device is offline. The owner-confirmed quiet-hours window is 22:00–07:00 Asia/Jakarta (approved 2026-12-12). Speech during that window requires explicit per-reminder opt-in allowed by owner policy. Otherwise defer speech and deliver after quiet hours only if the occurrence is still current. Keep expired and uncertain outcomes visible in the console. Use generic speech and keep sensitive detail in the authenticated console. Track dispatch, confirmed playback and explicit user acknowledgment separately. Missing acknowledgment after confirmed playback does not trigger speech again. R2 adds broader notification policies such as focus mode and cooldowns.

## Autonomy and learning
L0 conversational response is the baseline. Capability grants are L1 observe, L2 recommend, L3 approval-required execution, L4 bounded preauthorization and L5 authorized delegation. Each grant applies only to its authorized scope. Every action passes server policy and budget checks. Consequential actions require fresh authenticated approval in the console. Learning may suggest notification timing or style changes from explicit feedback. Sensitive, contradictory or durable changes require review. Never simulate distress, guilt, dependency or exclusive relationships to encourage engagement.

## Acceptance scenarios
| ID | Release | Test |
|---|---|---|
| B-01 | R1 | Change personality and LLM; identity survives restart (ID-01, AI-01). |
| B-02 | R1 | Interrupt TTS and motion; stale commands ignored (DEV-03–05). |
| B-03 | R1 | Offline and quiet-hours reminders are recorded on time. An expired or uncertain occurrence is visible in console and does not replay automatically (PRO-01). |
| B-04 | R2 | Focus defers routine notification; configured critical exception works (PRO-02). |
| B-05 | R2 | Tool proposal cannot change grant or bypass approval (CAP-02–03). |
| B-06 | R3 | Feedback produces reviewable adaptation, not permission escalation (MEM-04). |
| B-07 | R3 | Delegated task outcome is verified before announcement (TASK-03). |
