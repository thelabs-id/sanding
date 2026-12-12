# R1 security review

Evidence for the R1 release gate's security checks (ROADMAP R1 gate, SECURITY.md). Reviewed 2026-12-12 on `main` at 666bb41 plus the fixes listed below.

**Method**
- An independent, read-only code review of `apps/server`, the Dockerfile, Compose and `infrastructure/`, checked against SECURITY.md, ARCHITECTURE.md and REQUIREMENTS.md.
- Live checks on the production host, sanding.thelabs.id:
  - listening ports and the firewall;
  - SSH settings;
  - TLS versions and certificate;
  - response headers and cookies;
  - error pages and hidden endpoints;
  - container settings and file permissions.

**Result:** not yet passing. All code findings are fixed, apart from the database-role split. The remaining open items are host hardening that needs the owner's SSH key, the database-role split, and items that depend on the backup and offsite decision.

## Verified controls

| Control | Evidence |
|---|---|
| Password storage | Argon2, 12–1024 characters, a dummy verification for unknown usernames, at most two checks at once (`security.py`, `web/app.py`). |
| Second factor | A TOTP secret encrypted with Fernet, a ±1 step window, and a monotonic accepted-step counter under a row lock, so codes cannot be replayed. `reset-mfa` revokes sessions. |
| Sessions | A signed cookie: `Secure`, `HttpOnly`, `SameSite=Strict`, 12 h absolute age. An epoch in the database lets sign-out, password change or MFA reset end every session. Session state is cleared at each login step (no fixation). Checked live. |
| CSRF | All 15 POST routes check a random session-bound token in constant time, plus the Origin header when present. A login POST without a token gets 403 (live). |
| Browser hardening | Jinja autoescaping, with no `\|safe` in templates. CSP with scripts disabled, `frame-ancestors 'none'`, nosniff, Referrer-Policy and Permissions-Policy. HSTS for one year at Caddy. No caller-supplied redirect targets. Checked live. |
| Authorization | The owner is taken from the session, never the request. Memory, reminder, occurrence and voice-trial IDs are scoped by owner and personal workspace. |
| Robot tools | Both data grants are off by default and approved separately, and consent is re-read inside each query. Private and unconfirmed memories never leave. Results are minimised. Robot suggestions wait for console confirmation, with 20 a day. The audit log records counts only, never arguments. The endpoint credential is redacted from logs and withheld from the tool process. |
| TLS | TLS 1.3 negotiated, and TLS 1.0 and 1.1 refused. Let's Encrypt certificate valid to 2027-03-11. HTTP redirects to HTTPS (live). |
| Exposure | Only 22, 80 and 443 are public. The API, PostgreSQL, the Caddy admin and the R0 services listen on loopback or the Docker network only. `/docs`, `/openapi.json` and `/redoc` are disabled (404). |
| Containers | The app runs as UID 10001 on a read-only root filesystem, with all capabilities dropped and `no-new-privileges`. Memory limits are set and no Docker socket is mounted (live). |
| Secrets at rest | `/etc/sanding/*.env` are root- or group-only (the only world-readable file is the public certificate). The database password was rotated on 2026-12-12 after it appeared in session output; the old password is rejected. |
| Host updates | unattended-upgrades is enabled, no updates are pending and no reboot is required (live). |
| Supply chain | `requirements.lock` pins every package. CI runs gitleaks over the full history and pip-audit, uses SHA-pinned actions, and now runs mypy. |

## Findings

P0 = exploitable now, P1 = before the pilot, P2 = should fix, P3 = hardening.

| # | Pri | Finding | Status |
|---|---|---|---|
| 1 | P0 | Anyone who knew the username could lock the only owner out by sending wrong passwords, and keep the lock going. | **Fixed.** Wrong passwords no longer count towards the lock; they are bounded by the per-address throttle, Argon2 and the second factor. Only wrong codes lock the account, which needs the password, and attempts while locked neither count nor extend the lock. |
| 2 | P1 | The vendor access point maps every call to the configured owner. Sanding cannot tell which device or speaker asked. | **Open: owner approval.** This is inherent to the factory route (ADR 0001). Approve it as a known limitation, and run a revocation drill: turn both grants off, rotate the vendor endpoint, and confirm the old one fails. |
| 3 | P1 | No call budget at the robot tool boundary. | **Fixed.** 20 calls a minute and 400 a day, refused before any database work. One aggregate audit row a minute records refused calls. |
| 4 | P1 | The robot connector and the worker held the console's session-signing and encryption keys. | **Fixed:** Compose withholds both keys from them. |
| 4b | P1 | All services use the PostgreSQL bootstrap superuser. | **Open: next work.** Separate roles for migrations, the app and the robot tools, each limited to what it needs. |
| 5 | P1 | Caddy publicly routes `/xiaozhi/*` to the R0 bench bridge. | **Open: owner decision.** It is protected by a 32-character pairing code and device token, but no longer needed on the factory route. Recommended: remove the route and stop the R0 services. |
| 6 | P1 | The restore drill proves a database import, not full recovery. | **Open: blocked on backups.** The gate drill must use a copy retrieved from offsite, time retrieval through console sign-in, and check the restored state. It needs the backup key and destination. |
| 7 | P1 | Backup files have checksums but no proof of who produced them. | **Open: with backup setup.** Sign a manifest with a key kept apart from the backup store, and use immutable retention at the destination. |
| 8 | P2 | The API trusted forwarded client addresses from any peer, and the throttle map was unbounded. | **Fixed.** Forwarded addresses are trusted only from the Docker gateway (Caddy's path in), and the map is pruned with a cap. |
| 9 | P2 | No request-body limit before form parsing. | **Open: deploy step.** Add `request_body { max_size 64KB }` to the Caddy site. |
| 10 | P2 | Opening `/login` signed the browser out without a CSRF check. | **Fixed:** a signed-in session is redirected to the dashboard instead. |
| 11 | P2 | Granting vendor access used a session up to 12 h old and a stale settings snapshot. | **Fixed.** A new grant needs a sign-in from the last 15 minutes, and the owner row is locked and re-read, so a withdrawal saved meanwhile wins. |
| 12 | P2 | Voice trials were scoped by owner only. | **Fixed:** scoped by the personal workspace too. Identity and audit queries are owner-scoped, which is correct while each owner has one workspace (R2 adds more). |
| 13 | P2 | The relay passed raw frames to stdio, so embedded newlines could split one frame into several records, and short sessions reset the backoff. | **Fixed.** Each frame is parsed and re-serialised as one JSON record, and anything else is dropped unlogged. The backoff resets only after a 5-minute session. |
| 14 | P2 | Memory searches in access-log query strings, SQL parameters in tracebacks, and 500 responses without security headers. | **Fixed.** The access log keeps the path only, SQLAlchemy hides parameters, and errors return a generic page with the full header set. |
| 15 | P2 | The drill database sat on the default bridge with a fixed password, and cleanup failures were silent. | **Fixed.** `--network none`, a per-run password, volumes removed, and a warning if cleanup fails. |
| 16 | P3 | The ledger sync can leave a plaintext temporary file on a crash. | Open, with backup setup. |
| 17 | P3 | No distribution hashes in the lock, mutable image tags, and test code in the production image. | Open: hardening backlog. |

### Host findings (live)

| # | Pri | Finding | Status |
|---|---|---|---|
| H1 | P1 | SSH allows root login with a password, and root has no authorized keys. 9 failed attempts in 24 h. | **Open: owner action.** Add your SSH key, then set `PermitRootLogin prohibit-password` and `PasswordAuthentication no`. Changing this first would lock you out. |
| H2 | P2 | No host firewall (ufw inactive) and no fail2ban. Only 22, 80 and 443 are listening, so exposure is unchanged today. | **Open: owner approval.** Enable ufw allowing 22/tcp, 80/tcp and 443/tcp+udp, and install fail2ban for SSH. |
| H3 | P3 | The public `/readyz` reports worker and ledger state. | Accepted: no personal data, and it is useful for an outside uptime monitor. |
| H4 | — | The database password appeared in session output on 2026-12-11. | **Done:** rotated 2026-12-12. Old password verified rejected; services and the robot connector reconnected. |
