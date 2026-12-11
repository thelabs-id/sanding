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
The command prompts for a password of at least 12 characters. It prints a TOTP secret once. Add the secret to an authenticator app. Set `SANDING_MCP_OWNER=<username>` in `/etc/sanding/app.env` and run `docker compose up -d mcp`. Other commands are `reset-mfa`, `set-password` and `unlock`. Five failed sign-in steps lock the account for 15 minutes.

## Robot access
The `mcp` connector publishes `sanding_reminders` to the factory XiaoZhi agent. The tool returns nothing personal until the owner turns on **Settings → Robot access**. When access is on, the vendor receives reminder titles and times, but never notes. Review the vendor's terms before enabling it for personal data ([SECURITY.md](SECURITY.md)). Every call is audited without reminder text. Run only one connector per access point.

## Backup and restore
- `sanding-backup.timer` runs `sanding-backup.sh` at 02:00 WIB. The script writes a checksummed `pg_dump` to `/var/backups/sanding` and keeps 30 days.
- `sanding-restore-drill.sh [dump]` restores the newest backup into a throwaway container and prints row counts and the schema version. Run a drill after the first backup and after each schema change.
- To restore for real, stop `api`, `worker` and `mcp`. Restore into `postgres` with `pg_restore --clean`. Start the services again and verify identity and reminders in the console.
- **Open:** encrypted offsite copies (SECURITY.md) need a chosen destination. Until then, backups live on the same VPS and do not protect against losing the VPS.

## Rollback
Redeploy the previous release export and run `docker compose up -d --build`. Migrations are reversible with `docker compose run --rm migrate alembic downgrade <revision>`. Take a backup before any schema change.
