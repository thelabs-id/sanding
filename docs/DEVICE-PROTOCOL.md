# Sanding — Device Protocol Specification
Version 0.2 | Draft | 2026-12-11

## Scope
Hardware-agnostic contract for the direct device route, StackChan first. The device opens an outbound secure connection to the VPS. The [R0 spike](R0-HARDWARE-FEASIBILITY.md) checks the route, audio, and on-device wake word. Use a transport adapter if it preserves Sanding's expiry, sequencing, authentication and local controls. Touch activation is mandatory. A touch-only pilot requires owner approval if local wake word fails.

The [factory voice experiment](FACTORY-VOICE-MCP.md) uses the factory account and voice connection. Sanding's VPS connector exposes one MCP capability over the vendor session. The direct device envelope, enrollment, and control tests below apply to the direct route. Keep their guarantees open until the selected release route demonstrates them.

## Enrollment and connection
Owner authenticates to console and creates short-lived single-use pairing token. Device exchanges token via HTTPS for a unique revocable device credential; do not embed provider secrets. Store credential in available protected device storage, subject to hardware validation. TLS certificate validation mandatory. WSS authenticates device before application messages. Server binds owner/device scope to credential; payload identity is never authoritative. Rotate/revoke credentials from console. On reconnect use exponential backoff with jitter (proposed 1–60 s). New session invalidates stale commands.

## Envelope
JSON control message fields: version (major.minor), message_id (UUID), type, device_id, session_id, timestamp (UTC ISO 8601), correlation_id (optional), payload (object). Commands additionally include sequence and expires_at. Validate schema and size; reject unknown major versions. Minor extensions must be negotiated or ignored safely. Example:
```json
{"version":"1.0","message_id":"b2658184-7672-4e4a-8a7d-46ff9307a911","type":"expression.set","device_id":"dev-01","session_id":"session-01","timestamp":"2026-12-11T00:00:00Z","sequence":7,"expires_at":"2026-12-11T00:00:05Z","payload":{"state":"thinking"}}
```

## Message catalog
| Type | Direction | Payload / behavior |
|---|---|---|
| hello | D→S | Firmware, protocol versions, capabilities, audio formats |
| welcome | S→D | Selected version, session, heartbeat interval, safe configuration |
| heartbeat | Both | Liveness, device state, optional battery/network metrics |
| state.sync | Both | Snapshot, mute status, current expression, last acknowledged sequence |
| input.touch | D→S | Gesture, timestamp, activation correlation |
| input.wake | D→S | Local wake event; only if supported |
| input.stop | D→S | Local stop notification; stop acts locally first |
| input.mute | D→S | Local mute state; capture gate is local |
| audio.start | Both | Stream ID, direction, negotiated format, turn ID |
| audio.end | Both | Stream ID, final sequence |
| audio.cancel | Both | Stream/turn ID, reason |
| expression.set | S→D | Allowlisted semantic state, optional duration |
| motion.set | S→D | Bounded semantic gesture or negotiated safe coordinates |
| notification.deliver | S→D | Notification ID, stable occurrence ID for reminders, priority, expiry, approved content |
| ack | Both | Message ID, status accepted/applied/rejected, reason |
| error | Both | Stable code, correlation, retryability; no secrets |

## Audio and backpressure
Binary frames carry stream identifier and monotonic sequence using a format selected during spike. Baseline candidate PCM signed 16-bit mono, 16 kHz input; compare Opus if supported. Negotiate playback rate independently. Bound frame size and buffer duration (initial target 250 ms queued playback), enforce turn duration and bandwidth quotas. Drop obsolete frames after cancellation; never replay stale audio on reconnect. No capture upload until explicit activation and local mute check. Local capture indicator required. Raw audio ephemeral on VPS by default. Measure end-of-utterance to first audible response, jitter and memory use.

## Reliability and safety
Heartbeat candidate 20 seconds, with disconnect after three missed intervals. Validate on the real network. Deduplicate command IDs within a session and reject expired or out-of-order commands. Track dispatch, playback and user acknowledgment separately. A persistent reminder deduplication cache, if supported, stores opaque occurrence IDs only. Without durable deduplication or a definitive playback failure, the server records an uncertain outcome and suppresses automatic speech retry. On disconnect, stop remote motion and show offline state. Local stop and mute override queued commands. Enforce physical limits locally. Synchronize time and use monotonic elapsed time for local deadlines. Remote arbitrary code and firmware updates are outside the MVP.

## Test matrix
D-01 R1: valid enrollment, replay/expired token rejection, revoked credential rejection (DEV-01). D-02 R1: touch, wake feasibility, mute and stop on actual device (DEV-02–04). D-03 R1: loss/reconnect, duplicate and stale commands rejected (DEV-05). D-04 R1: invalid/oversized messages safely rejected; unsupported command neutral fallback. D-05 R1: audio latency measured against NFR-01 in English and Indonesian. D-06 R1: local physical limits and cancellation under loss of connection. Record firmware revision, board revision and reproducible flashing/recovery steps before release.
