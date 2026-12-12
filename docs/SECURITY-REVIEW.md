# R1 security review

Evidence for the R1 release gate's security checks (ROADMAP R1 gate, SECURITY.md). The code was reviewed on 2026-12-12 at `main` 666bb41, and the fixes below were reviewed on branch `r1-security`. The live checks were made on 2026-12-12 against the deployed revision a921a03 (before these fixes). Repeat them after each deploy.

**Method**
- An independent, read-only code review of `apps/server`, the Dockerfile, Compose and `infrastructure/`, checked against SECURITY.md, ARCHITECTURE.md and REQUIREMENTS.md.
- Live checks on the production host, sanding.thelabs.id:
  - listening ports and the firewall;
  - SSH settings;
  - TLS versions and certificate;
  - response headers and cookies;
  - error pages and hidden endpoints;
  - container settings and file permissions.

**Result:** not yet passing. These items remain open:
- one live drill: the vendor route's revocation and rotation drill (#2; limitation approved by owner on 2026-12-12);
- host hardening that needs the owner's SSH key first (H1, H2);
- items that depend on the backup and offsite decision (#6, #7, #16).

Every other code finding is fixed, apart from #16 (with the backup setup) and the pre-R2 residuals under #12.

## Verified controls

| Control | Evidence |
|---|---|
| Password storage | Argon2, 12–1024 characters, a dummy verification for unknown usernames, at most two checks at once (`security.py`, `web/app.py`). |
| Second factor | A TOTP secret encrypted with Fernet, a ±1 step window, and a monotonic accepted-step counter under a row lock, so codes cannot be replayed. `reset-mfa` revokes sessions. |
| Sessions | A signed cookie: `Secure`, `HttpOnly`, `SameSite=Strict`, 12 h absolute age. An epoch in the database lets sign-out, password change or MFA reset end every session. Session state is cleared at each login step (no fixation). Checked live. |
| CSRF | All 16 POST routes check a random session-bound token in constant time, plus the Origin header when present. A login POST without a token gets 403 (live). |
| Browser hardening | Jinja autoescaping, with no `\|safe` in templates. CSP with scripts disabled, `frame-ancestors 'none'`, nosniff, Referrer-Policy and Permissions-Policy. HSTS for one year at Caddy. No caller-supplied redirect targets. Checked live. |
| Authorization | The owner is taken from the session, never the request. Memory, reminder, occurrence and voice-trial IDs are scoped by owner and personal workspace. |
| Robot tools | Both data grants are off by default and approved separately, and consent is re-read inside each query. Private and unconfirmed memories never leave. Results are minimised. Robot suggestions wait for console confirmation, with 20 a day. The audit log records counts only, never arguments. The endpoint credential is redacted from logs and withheld from the tool process. |
| TLS | TLS 1.3 negotiated, and TLS 1.0 and 1.1 refused. Let's Encrypt certificate valid to 2027-03-11. HTTP redirects to HTTPS (live). |
| Exposure | Only 22, 80 and 443 are listening publicly. The API, PostgreSQL, the Caddy admin and the R0 services listen on loopback or the Docker network only. The R0 bench route was removed and its services stopped and disabled on 2026-12-12 (#5). `/docs`, `/openapi.json` and `/redoc` are disabled (404). |
| Containers | The app runs as UID 10001 on a read-only root filesystem, with all capabilities dropped and `no-new-privileges`. Memory limits are set and no Docker socket is mounted (live). |
| Secrets at rest | `/etc/sanding/*.env` are root- or group-only (the only world-readable file is the public certificate). The database password was rotated on 2026-12-12 after it appeared in session output; the old password is rejected. |
| Host updates | unattended-upgrades is enabled, no updates are pending and no reboot is required (live). |
| Supply chain | Three lock files pin every package with hashes, and pip refuses anything else; the production image holds no tests or test packages; the base and PostgreSQL images are pinned by digest. CI runs gitleaks over the full history and pip-audit, uses SHA-pinned actions, and runs mypy. |

## Findings

P0 = exploitable now, P1 = before the pilot, P2 = should fix, P3 = hardening.

| # | Pri | Finding | Status |
|---|---|---|---|
| 1 | P0 | Anyone who knew the username could lock the only owner out by sending wrong passwords, and keep the lock going. | **Fixed.** Wrong passwords no longer count towards the lock; they are bounded by the per-address throttle, Argon2 and the second factor. Only wrong codes lock the account, which needs the password, and attempts while locked neither count nor extend the lock. |
| 2 | P1 | The vendor access point maps every call to the configured owner. Sanding cannot tell which device or speaker asked. | **Partially closed (revocation drill open).** Approved by owner on 2026-12-12 as a known R1 pilot limitation inherent to the factory route (ADR 0001). Still open before pilot: run the revocation drill (turn both grants off, rotate the vendor endpoint, and confirm the old one fails). |
| 3 | P1 | No call budget at the robot tool boundary. | **Fixed.** The connector admits 20 tool calls a minute and 400 a day, counting known and unknown tools, before they reach the tool process. The budget lasts for the connector's lifetime, so reconnecting does not refill it; restarting the container does. Refused calls get a tool error and do no database work, apart from one aggregate audit row a minute. |
| 4 | P1 | The robot connector and the worker held the console's session-signing and encryption keys. | **Fixed:** Compose withholds both keys from them. |
| 4b | P1 | All services use the PostgreSQL bootstrap superuser. | **Done 2026-12-12:** deployed, and production services connect as their roles. Migration 0006 creates `sanding_app` for the console, worker and CLI. It handles data only: it can add audit events but never change or delete them, cannot delete owners or workspaces, and cannot change the schema or the migration version. It also creates `sanding_tools` for the robot connector and its tool process, which the database itself limits. Row-level security shows it only robot-visible reminders and confirmed, robot-visible memories, and only while the owner's matching consent is on. It never reads the password hash, authenticator secret, reminder notes or audit details. Its one memory write, `sanding_robot_suggest()`, only queues a suggestion and enforces consent and the daily allowance. The function never reads memories. The worker files queued suggestions as candidates for review in its own transaction, re-checking the app's text rules and that consent is the same approval the suggestion was made under. So the robot's transaction looks the same, in its answer and its statistics, whether or not a guess matched a private memory. Deleting or rewording a memory drops queued copies of its old text. The worker drops a suggestion it could not file within an hour, post-restore clears the queue, and backups leave its rows out. A stolen connector credential can neither approve a memory nor learn from its own transaction whether a guessed private preference exists. It also cannot spend, forge or backdate the allowance: audit rows it adds must be its own tool events stamped now, never accepted suggestions. The database owner runs only migrations, post-restore, credential resets and backups. The suite runs as `sanding_app`, the stdio tool test as `sanding_tools`, and `test_dbroles.py` checks the row limits, the function and 31 refusals. **Remaining limits:** the robot role can still read every owner's non-secret settings and the data of any owner who turned robot access on (R1 has one owner per installation). It can add misleading `tool.*` audit events of its own. Database-wide statistics updated later by the worker could hint whether a guess was new, but every such guess is committed and charged, so they stay within the daily allowance. |
| 5 | P1 | Caddy publicly routes `/xiaozhi/*` to the R0 bench bridge. | **Done 2026-12-12:** the route is removed from Caddy (`/xiaozhi/*` returns 404) and `sanding-bridge` and `sanding-voice` are stopped and disabled. Before: it was protected by a 32-character pairing code and device token, but no longer needed on the factory route. Recommended: remove the route and stop the R0 services. |
| 6 | P1 | The restore drill proves a database import, not full recovery. | **Open: blocked on backups.** The gate drill must use a copy retrieved from offsite, time retrieval through console sign-in, and check the restored state. It needs the backup key and destination. |
| 7 | P1 | Backup files have checksums but no proof of who produced them. | **Open: with backup setup.** Sign a manifest with a key kept apart from the backup store, and use immutable retention at the destination. |
| 8 | P2 | The API trusted forwarded client addresses from any peer, and the throttle map was unbounded. | **Fixed.** Forwarded addresses are trusted only from the Docker gateway, which is Caddy's path in, or from `SANDING_FORWARDED_ALLOW_IPS`. The console refuses to start if neither is found. At its cap of 10,000 addresses the map drops expired, then longest-idle, entries; tracked addresses keep their own quota and nobody is refused because others arrived. An evicted, idle address loses its history and starts with a fresh quota. **Deploy check:** a login POST through the public URL must reach the password check, not fail with 403, and the access log must show the real client address, not the gateway. |
| 9 | P2 | No request-body limit before form parsing. | **Done 2026-12-12:** Caddy stops any request body at 64 KB (the largest form field is a 2,000-character note), so the app never receives more than that. A streamed body can reach the app in part before Caddy cuts it off. Caddy 2.6 answered 502 rather than 413 in our check. The limit covers HTTP request bodies, not WebSocket frames; the robot connection is outbound. |
| 10 | P2 | Opening `/login` signed the browser out without a CSRF check. | **Fixed:** a signed-in session is redirected to the dashboard instead. |
| 11 | P2 | Granting vendor access used a session up to 12 h old and a stale settings snapshot. | **Fixed.** A new grant needs a sign-in from the last 15 minutes and an explicit terms confirmation. The owner row is locked and re-read, and the session epoch is checked again under the lock, so a sign-out everywhere that commits first ends the request. A stale form cannot reuse a withdrawn approval. A new, freshly authenticated, explicit grant is honoured even after an earlier withdrawal, because it is the owner's latest choice. |
| 12 | P2 | Voice trials were scoped by owner only. | **Fixed:** scoped by the personal workspace too. **Residual (P3, before R2 adds workspaces):** identity and audit queries are owner-scoped only; occurrence reads join the reminder by ID alone; and the schema does not force an occurrence's owner and workspace to match its reminder's. None of this is reachable with data created through the normal R1 paths, where each owner has one workspace. |
| 13 | P2 | The relay passed raw frames to stdio, so embedded newlines could split one frame into several records, and short sessions reset the backoff. | **Fixed.** Each frame must parse as one JSON-RPC object or a non-empty batch of objects, and is re-serialised on one line. Frames that cannot be re-serialised (a number beyond float range, a lone surrogate, excessive nesting) are dropped. Numbers pass through as floating point, so precision beyond that is not preserved; JSON-RPC traffic does not depend on it. Dropped frames get a content-free warning. The backoff resets only after a session lasting at least 5 minutes, however it ended. |
| 14 | P2 | Memory searches in access-log query strings, SQL parameters in tracebacks, and 500 responses without security headers. | **Fixed.** The access log keeps the path only, and SQLAlchemy hides bound parameters. Logged exceptions in the console, worker and tool process keep only the exception type, its cause chain and code locations, never the message, which can quote values (`logsafe.py`). Errors return a generic page with the full header set. |
| 15 | P2 | The drill database sat on the default bridge with a fixed password, and cleanup failures were silent. | **Fixed.** `--network none`, a per-run password, and the container is removed with its volume. Once the container may exist, any removal failure, including Docker being down, is reported. After a successful import the drill then exits with status 4; the passing result is already recorded, because only the cleanup failed. If the drill had already failed, its own status is kept. Seven volumes left by earlier test drills were removed. |
| 16 | P3 | The ledger sync can leave a plaintext temporary file on a crash. | Open, with backup setup. |
| 17 | P3 | No distribution hashes in the lock, mutable image tags, and test code in the production image. | **Fixed:** hashed locks for runtime, tests and dev tools (`lock.sh`), installed with `--require-hashes`; the app runs from source instead of a pip install that fetched an unpinned build backend; `python:3.13-slim` and `postgres:17-alpine` pinned by digest; a separate `test` build stage, with CI checking that the production image has neither tests nor pytest. |

### Host findings (live)

| # | Pri | Finding | Status |
|---|---|---|---|
| H1 | P1 | SSH allows root login with a password, and root has no authorized keys. 9 failed attempts in 24 h. | **Open: owner action.** Add your SSH key, then set `PermitRootLogin prohibit-password` and `PasswordAuthentication no`. Changing this first would lock you out. |
| H2 | P2 | No host firewall (ufw inactive) and no fail2ban. Only 22, 80 and 443 are listening, so exposure is unchanged today. | **Open: owner approval.** Enable ufw allowing 22/tcp, 80/tcp and 443/tcp+udp, and install fail2ban for SSH. |
| H3 | P3 | The public `/readyz` reports worker and ledger state. | Accepted: no personal data, and it is useful for an outside uptime monitor. |
| H4 | — | The database password appeared in session output on 2026-12-11. | **Done:** rotated 2026-12-12. Old password verified rejected; services and the robot connector reconnected. |
