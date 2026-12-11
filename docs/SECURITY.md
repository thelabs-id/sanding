# Sanding — Security and Privacy Specification
Version 0.2 | Draft | 2026-12-11

## Scope and trust boundaries
The direct route connects StackChan and the console to a self-hosted VPS over the public internet. PostgreSQL and the worker are private services. Cloud LLM, STT, TTS, embedding and external tool providers are separate trust domains. Assume model outputs, retrieved documents, email bodies and tool results are untrusted. Company data onboarding requires explicit authorization and provider data-policy review.

In the [factory voice experiment](FACTORY-VOICE-MCP.md), the factory service handles speech and the vendor model chooses tool calls. The Sanding connector dials the vendor access point outbound over WSS. Sanding checks the tool invocation before serving the synthetic result, which flows back to the vendor agent for speech. The vendor session conveys tool traffic and carries no Sanding console authorization.

## Threat and control register
| Risk | Required control | Verification |
|---|---|---|
| Lost robot or stolen credential | Per-device credential, revocation, minimal local data | Revoked session disconnected |
| Unauthorized console access | Strong authentication, MFA, session expiry, rate limits | Auth and session tests |
| Cross-workspace leakage | Server-side scope checks before retrieval/execution, scoped secrets | Negative isolation tests |
| Prompt injection | Treat content as data; typed proposals and independent policy enforcement | Untrusted content cannot grant permissions |
| External results become lasting memory | Require owner confirmation before MCP or delegation results enter durable memory | Unconfirmed result is absent from retrieval after restart |
| Deleted content returns during recovery | Keep a minimal opaque deletion ledger available independently of the snapshot | Restore and derived rebuild cannot resurrect deleted content |
| Duplicate external side effect | Idempotency, durable execution record, reconciliation | Retry and crash tests |
| Audio/camera exposure | Local activation/mute, camera disabled, no raw audio retention | Actual-device privacy test |
| Provider data exposure | Scope-specific provider allowlist, minimal payload, redaction | Disallowed fallback rejected |
| Factory MCP access point exposed or misused | Store the URL as a secret in the VPS service environment, allowlist one read-only tool, and scope the connector to synthetic data in R0. In R1 it returns real reminder titles and times only after the owner turns on robot access and confirms the vendor-terms review in the console (recorded and audited); notes are never returned, reminders marked private never leave Sanding, and during quiet hours only reminders opted into quiet hours are named | Verify URL redaction, an unrelated voice prompt causes no call, disabled connector stops access, and credential rotation or revocation behavior is documented |
| Runaway cost | Per-owner and capability budgets, concurrency/time limits | Exhausted budget prevents nonessential calls |
| Physical motion hazard | Local bounds and stop override | Hardware test |
| Data loss | Encrypted offsite backup and restore drills | RPO/RTO measurement |
| Supply-chain compromise | Lock dependencies, review updates and upstream notices, secret scanning | CI (gitleaks secret scan, pip-audit, pinned actions and images, Dependabot) and release review |

## Identity and authorization
Console uses authenticated owner sessions and MFA through a maintained implementation. Devices authenticate separately and cannot call management endpoints. Deny by default and validate scope, grant, arguments, risk, budget and approval at execution. Approval binds canonical action hash, owner, workspace, capability, arguments, expiry and single-use nonce. A console deep link may open the approval screen. It conveys no authorization. Consequential writes require fresh authentication and approval. Autonomous financial transactions and unrestricted computer control are outside the MVP.

## Data handling
TLS for public traffic; secrets encrypted server-side with key outside database backups, rotate and redact logs. Database only private network; least-privilege service accounts. No third-party API tokens on robot. Enforce workspace-specific provider permissions including fallback. Avoid recording raw audio; camera disabled by default. Provide memory correction/deletion and retention controls as specified in MEMORY.md. Assess cloud AI provider retention and processing terms before sharing confidential content. Store redacted audit events with actor, workspace, action, policy decision, timestamp, correlation and outcome; never store raw secrets or full prompts by default.

Use disposable fixtures for factory MCP testing. Record field names and the minimum redacted metadata needed to verify discovery, invocation and recovery. Keep the access point URL, tokens, raw audio and full transcripts out of logs and Git. Before enabling real data, review the vendor's applicable terms, processing location, transcript retention, access and deletion controls. Sanding's deletion workflow covers the state it stores. Separately verify how to delete copies retained by the factory service.

## Deployment and operations
Expose HTTPS only plus restricted administrative access. Use patched VPS OS, SSH keys, least privilege, firewall, private database, container resource limits, reproducible images and secret-free public repository. Monitor authentication anomalies, job failures, provider spend, disk and backup health. Encrypted daily offsite backup; proposed RPO 24h, RTO 4h. Restore into isolated environment and reapply deletion ledger before exposing service. Single VPS is not HA. Document dependency update, incident triage, credential rotation, device revocation and recovery procedures.

## Incident response
Identify and record incident; disable affected capabilities or revoke devices; preserve minimal relevant audit evidence; rotate compromised credentials; investigate scope and provider exposure; restore verified state; communicate affected data and corrective actions as applicable. Owner has console emergency control to suspend autonomous execution; device stop remains local. External actions with uncertain outcomes require reconciliation, not blind retry.

## Release controls
R1 gates cover TLS, revocation of active device sessions, console MFA, personal workspace scope, local mute and stop, secrets, and backup restore. The first MVP tests scoped read-only MCP and provider fallback restrictions. Use synthetic or explicitly approved data. Review provider terms and data protection before using third-party or confidential data. Broader R2 tests cross-workspace isolation and approval handling. R3 checks delegated permissions, cancellation, reconciliation and learning boundaries. Review upstream redistribution rights and notices before shipping firmware or derived code. Retention and provider policies require owner review.
