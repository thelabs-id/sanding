# Sanding — R1 deployment

**Status:** Draft | **Date:** 2026-12-11

The R1 runtime runs on one Ubuntu VPS with Docker Compose. The host's Caddy terminates TLS for `sanding.thelabs.id` and is the only public application endpoint. A single VPS is not highly available. See [ARCHITECTURE.md](../ARCHITECTURE.md) §10 and [ADR 0001](adr/0001-pilot-voice-route.md).

| Service | Command | Exposure |
|---|---|---|
| `postgres` | PostgreSQL 17 with the `pgdata` volume | Compose network only |
| `migrate` | `alembic upgrade head`, then exits | none |
| `api` | Console and health checks (`sanding.web.app`) | `127.0.0.1:8000` behind Caddy |
| `worker` | Reminder scheduler (`sanding.worker`) | none |
| `mcp` | Outbound connector to the XiaoZhi MCP access point (`sanding.mcp_connector`). It serves the `sanding_reminders` tool | outbound WSS only |

The app containers run as a non-root user with a read-only root filesystem, no added capabilities and memory limits. Logs go to journald and are tagged `sanding-<container>`.

## Secrets
Secrets stay out of Git and out of the images. They live in root-owned files that only root can read:

| File | Variables |
|---|---|
| `/etc/sanding/postgres.env` | `POSTGRES_PASSWORD` |
| `/etc/sanding/app.env` | `DATABASE_URL`, `SANDING_SECRET_KEY` (session signing), `SANDING_DATA_KEY` (Fernet key for stored TOTP secrets), `SANDING_TIMEZONE`, `SANDING_MCP_OWNER` |
| `/etc/sanding/mcp.env` | `MCP_ENDPOINT`, the StackChan World access point address, which is a credential |

Generate keys with `docker compose run --rm api python -m sanding.cli generate-keys`. `SANDING_DATA_KEY` is not stored in database backups. Keep a separate offline copy. Without it, MFA secrets cannot be decrypted after a restore, and every owner must run `reset-mfa`.

## Install or update
First install only, create the memory deletion ledger (kept outside the database; see [MEMORY.md](MEMORY.md)). The API container runs as uid 10001:
```sh
install -d -o 10001 -g 10001 -m 700 /var/lib/sanding/ledger
install -o 10001 -g 10001 -m 600 /dev/null /var/lib/sanding/ledger/memory-ledger.jsonl
```
`/readyz` reports `"ledger": "unwritable"` if this is missing; edits and deletions of memories are then refused.

```sh
# as root on the VPS, from a clean export of the repository at the release commit
rsync -a --delete <export>/ /opt/sanding/app/
cd /opt/sanding/app
docker compose build
docker compose up -d          # migrate runs first; api, worker and mcp wait for it
docker compose ps
curl -s http://127.0.0.1:8000/readyz
```
Install `infrastructure/deployment/Caddyfile` as `/etc/caddy/Caddyfile` and reload Caddy. Install the backup unit and timer from `infrastructure/deployment/` into `/etc/systemd/system/`, then enable the timer with `systemctl enable --now sanding-backup.timer`.

## Owner account
```sh
docker compose run --rm -it api python -m sanding.cli create-owner <username>
```
The command asks for a password of at least 12 characters, then prints a QR code and a setup key, shown once. Scan the QR code with an authenticator app (Google Authenticator, Microsoft Authenticator, 1Password), or choose "Enter a setup key" and type the key. Set `SANDING_MCP_OWNER=<username>` in the app environment file and run `docker compose up -d mcp`.

Other commands: `reset-mfa` (new authenticator secret), `set-password` and `unlock`. `reset-mfa` and `set-password` sign out every session. Signing out of the console also signs out every other session. Five failed sign-in steps lock the account for 15 minutes; at most two password checks run at once, and each address is limited to 20 attempts per 15 minutes.

## Robot access
The `mcp` connector publishes `sanding_reminders` to the factory XiaoZhi agent. The tool returns nothing personal until the owner turns on **Settings → Robot access** and confirms reviewing the vendor's terms, processing location and retention. That approval is recorded with a timestamp and cleared when access is turned off. The vendor then receives reminder titles and times, never notes. Reminders marked **Keep private from the robot** are never returned. During quiet hours, only reminders allowed in quiet hours are named; the others are only counted. Every call, including refused, failed and unknown-tool calls, is audited without reminder or memory text, argument values or vendor-supplied strings. Run only one connector per access point.

The connector also publishes `sanding_preferences` (confirmed preferences, optionally narrowed by a topic) and `sanding_remember` (the robot suggests a preference the owner asked it to remember). They have their own switch and consent, **Settings → Robot memory**; reminder approval does not cover them. A suggestion waits on the **Memory** page and is never returned to the robot until the owner confirms it. Preferences marked private are never returned. Text that looks like a password, code or account number is refused from both the console and the robot.

## Backup and restore
Backups are encrypted with [age](https://age-encryption.org) to a public key; the private key stays offline, so neither the VPS nor the offsite store can read them.

One-time setup, as root:
```sh
age-keygen -o sanding-backup.key        # on an offline machine; store this key safely, e.g. in a password manager
# copy only its "public key: age1..." line to the VPS:
echo 'age1...' > /etc/sanding/backup-recipients.txt
rclone config --config /etc/sanding/rclone.conf   # add the offsite remote (S3, B2, Google Drive...)
echo 'OFFSITE_REMOTE=<remote>:<bucket-or-folder>' > /etc/sanding/backup.env
chmod 600 /etc/sanding/rclone.conf /etc/sanding/backup.env
```
- `sanding-backup.timer` runs `sanding-backup.sh` at 02:00 WIB: it streams `pg_dump` through a listing check and `age` (no plaintext on disk), keeps 30 days locally and offsite. Each run also writes an encrypted copy of the memory deletion ledger (`sanding-<stamp>.ledger.age`). It refuses to run without a recipient key, and exits with status 3 (the unit shows failed) while no offsite remote is configured.
- `sanding-restore-drill.sh <private-key-file> [backup]` decrypts the newest backup into a throwaway container and prints row counts and the schema version. Run it after setup and after each schema change, then remove the key file from the VPS.
- To restore for real:
  1. On a new host, first restore the environment files, including `SANDING_DATA_KEY` from its own offline copy (it is not in the backup, and post-restore needs it). Stop `api`, `worker` and `mcp`, and restore into `postgres` with `pg_restore --clean`.
  2. Bring the restored schema up to date: `docker compose run --rm migrate` (runs `alembic upgrade head`).
  3. Put the **newest** encrypted ledger copy (`sanding-<stamp>.ledger.age`, from the latest backup, not the one from the snapshot's night) in place, unless the host's own `/var/lib/sanding/ledger/memory-ledger.jsonl` survived: `age --decrypt -i <key> <copy> > /var/lib/sanding/ledger/memory-ledger.jsonl`, owned by 10001, mode 600.
  4. Run `docker compose run --rm migrate python -m sanding.cli post-restore` **before** starting `api` and `mcp`. It refuses to run on an out-of-date schema or without the ledger (`--ledger-lost` overrides that only when every copy is gone). It purges memories deleted after the snapshot and sends memories edited after it back for review. It signs out every session (including any revoked after the snapshot), turns robot access off until the owner re-approves it, and disables the restored passwords and authenticator secrets, because they may have been rotated after the snapshot. Add `--keep-credentials` only if you know no password or authenticator changed since the snapshot.
  5. Unless you kept them, set new credentials: `docker compose run --rm -it migrate python -m sanding.cli set-password <username>` and `... reset-mfa <username>`.
  6. Start the services and verify identity, reminders and memory in the console. Rotating `SANDING_SECRET_KEY` after a restore is a further safeguard.

## Tests
The tests erase every table before each test. They refuse to run unless `SANDING_TEST_DATABASE_URL` points to a database whose name ends in `_test`; they never use `DATABASE_URL`:
```sh
docker run --rm --network <net> -e SANDING_TEST_DATABASE_URL=postgresql+psycopg://sanding:...@<host>/sanding_test \
  sanding-server:local python -m pytest -q
```

## Rollback
Redeploy the previous release export and run `docker compose up -d --build`. Migrations are reversible with `docker compose run --rm migrate alembic downgrade <revision>`. Take a backup before any schema change.
