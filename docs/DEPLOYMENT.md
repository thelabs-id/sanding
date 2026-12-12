# Sanding — R1 deployment

**Status:** Draft | **Date:** 2026-12-11

The R1 runtime runs on one Ubuntu VPS with Docker Compose. The host's Caddy terminates TLS for `sanding.thelabs.id` and is the only public application endpoint. A single VPS is not highly available. See [ARCHITECTURE.md](../ARCHITECTURE.md) §10 and [ADR 0001](adr/0001-pilot-voice-route.md).

| Service | Command | Exposure |
|---|---|---|
| `postgres` | PostgreSQL 17 with the `pgdata` volume | Compose network only |
| `migrate` | `alembic upgrade head`, then exits | none |
| `api` | Console and health checks (`sanding.web.app`) | `127.0.0.1:8000` behind Caddy |
| `worker` | Reminder scheduler (`sanding.worker`) | none |
| `mcp` | Outbound connector to the XiaoZhi MCP access point (`sanding.mcp_connector`). It serves `sanding_reminders`, `sanding_preferences`, `sanding_remember`, `sanding_weather` and `sanding_search` | outbound WSS only |
| `searxng` | Private self-hosted SearXNG JSON metasearch backend (`web.search` free primary) | Compose network only |

The app containers run as a non-root user with a read-only root filesystem, no added capabilities and memory limits. Logs go to journald and are tagged `sanding-<container>`.

## Secrets
Secrets stay out of Git and out of the images. They live in root-owned files that only root can read:

| File | Variables |
|---|---|
| `/etc/sanding/postgres.env` | `POSTGRES_PASSWORD` |
| `/etc/sanding/app.env` | `DATABASE_URL` (the `sanding_app` role), `SANDING_SECRET_KEY` (session signing), `SANDING_DATA_KEY` (Fernet key for stored TOTP secrets), `SANDING_TIMEZONE`, `SANDING_MCP_OWNER`, optional `JINA_PAYG_API_KEY` (Jina AI Search API key; cleared on `worker` and `migrate`) |
| `/etc/sanding/mcp.env` | `MCP_ENDPOINT`, the StackChan World access point address, which is a credential; `DATABASE_URL` (the `sanding_tools` role) |
| `/etc/sanding/migrate.env` | `DATABASE_URL` (the database owner), used only by the `migrate` service |
| `/etc/sanding/searxng.env` | Optional `SEARXNG_SECRET` (32-byte hex secret for the `searxng` container; if absent, the container generates an ephemeral 256-bit secret at startup) |

Generate keys with `docker compose run --rm api python -m sanding.cli generate-keys`. `SANDING_DATA_KEY` is not stored in database backups. Keep a separate offline copy. Without it, MFA secrets cannot be decrypted after a restore, and every owner must run `reset-mfa`.

## Install or update
On a new install, **and before the first update that includes memory (migration 0004)**, create the memory deletion ledger. It lives outside the database (see [MEMORY.md](MEMORY.md)). The API container runs as uid 10001. These commands never overwrite an existing ledger:
```sh
install -d -o 10001 -g 10001 -m 700 /var/lib/sanding/ledger
[ -e /var/lib/sanding/ledger/memory-ledger.jsonl ] || install -o 10001 -g 10001 -m 600 /dev/null /var/lib/sanding/ledger/memory-ledger.jsonl
sync -f /var/lib/sanding/ledger
```
The application never creates the file itself, so its directory entry is durable before any deletion is recorded.
Compose refuses to start `api` and `migrate` if the directory is missing; it never creates it as root. `/readyz` reports `"ledger": "unwritable"` if the file can't be written, and edits and deletions of memories are then refused.

```sh
# as root on the VPS, from a clean export of the repository at the release commit
rsync -a --delete <export>/ /opt/sanding/app/
cd /opt/sanding/app
docker compose build
docker compose up -d          # migrate runs first; api, worker and mcp wait for it
docker compose ps
curl -s http://127.0.0.1:8000/readyz
```
Install `infrastructure/deployment/Caddyfile` as `/etc/caddy/Caddyfile` and reload Caddy. Install the backup unit and timer, and the ledger sync path, service and timer, from `infrastructure/deployment/` into `/etc/systemd/system/`. Then enable them with `systemctl enable --now sanding-backup.timer sanding-ledger-sync.path sanding-ledger-sync.timer`.

## Database roles
Each service connects with only the rights it needs (`apps/server/sanding/dbroles.py`, [SECURITY-REVIEW.md](SECURITY-REVIEW.md) #4b):

| Role | Used by | Can |
|---|---|---|
| `sanding` (owner) | `migrate`: migrations, `post-restore`, `set-password`, `reset-mfa`; backups | everything |
| `sanding_app` | `api`, `worker`, CLI commands run through `api` | read and write data; add audit events and capability executions but never change or delete them; no schema changes |
| `sanding_tools` | `mcp` and the robot's tool process | limited by the database, not only the code: row-level security shows it only robot-visible reminders, confirmed robot-visible memories, and enabled approved `weather.forecast` / `web.search` capability grants, and only while the owner's matching consent is on. It never reads the password hash, authenticator secret, reminder notes, capability approvals, capability executions or audit details, and has no direct writes to `capability_executions`. Its one memory write, `sanding_robot_suggest()`, queues a suggestion for the worker, and its capability admission/dispatch/finish functions enforce allowed read-only capability scope, server timestamps and the shared hourly quota. It writes only its own heartbeat and audit events |

Migration 0006 creates the two roles without a login. Once, after deploying it, give them passwords and move each service to its role:
```sh
cd /opt/sanding/app
python3 infrastructure/deployment/sanding-db-roles.py   # writes migrate.env first, then app.env and mcp.env; prints nothing secret
docker compose up -d
python3 infrastructure/deployment/sanding-db-roles.py --check   # reads the files only
curl -s http://127.0.0.1:8000/readyz && docker compose ps
```
Running the script again rotates both passwords. Both change in one transaction, PostgreSQL receives only SCRAM verifiers, and the files are replaced only after PostgreSQL accepted the change. If it refuses, nothing changes. If a run is interrupted or reports an error after PostgreSQL may have committed, run the script again **before** `docker compose up -d`: each run sets a fresh pair in both places. Then check that `/readyz` is ok (the console) and that `docker compose logs mcp` shows the connector connected (the robot role). A later change to the grants goes in a new migration with a new version of the grants; released versions are never edited.

## Owner account
```sh
docker compose run --rm -it api python -m sanding.cli create-owner <username>
```
The command asks for a password of at least 12 characters, then prints a QR code and a setup key, shown once. Scan the QR code with an authenticator app (Google Authenticator, Microsoft Authenticator, 1Password), or choose "Enter a setup key" and type the key. Set `SANDING_MCP_OWNER=<username>` in the app environment file and run `docker compose up -d mcp`.

Other commands: `reset-mfa` (new authenticator secret), `set-password` and `unlock`. `reset-mfa` and `set-password` sign out every session. Signing out of the console also signs out every other session. Five wrong authenticator codes lock the account for 15 minutes (`unlock` clears it); attempts while locked do not extend the lock. Wrong passwords never lock the account, so someone who only knows the username cannot lock the owner out: they are limited to 20 attempts per address per 15 minutes, at most two password checks run at once, and a correct password still needs the code. Turning on robot access to your data needs a sign-in from the last 15 minutes.

## Robot access
The `mcp` connector publishes `sanding_reminders` to the factory XiaoZhi agent. The tool returns nothing personal until the owner turns on **Settings → Robot access** and confirms reviewing the vendor's terms, processing location and retention. That approval is recorded with a timestamp and cleared when access is turned off. The vendor then receives reminder titles and times, never notes. Reminders marked **Keep private from the robot** are never returned. During quiet hours, only reminders allowed in quiet hours are named; the others are only counted. Every call, including refused, failed and unknown-tool calls, is audited without reminder or memory text, argument values or vendor-supplied strings. Run only one connector per access point.

The connector also publishes `sanding_preferences` (confirmed preferences, optionally narrowed by a topic) and `sanding_remember` (the robot suggests a preference the owner asked it to remember). They have their own switch and consent, **Settings → Robot memory**; reminder approval does not cover them. A suggestion waits on the **Memory** page and is never returned to the robot until the owner confirms it. Preferences marked private are never returned. Text that looks like a password, code or account number is refused from both the console and the robot.

The connector also publishes `sanding_weather` (read-only current weather and 1–3 day forecast via zero-account Open-Meteo and optional MET Norway fallback, with preset city coordinates or custom coordinates) and `sanding_search` (read-only web search via the internal `searxng` container primary — running non-root on a read-only filesystem with `infrastructure/deployment/searxng-settings.yml` and forwarding queries to its configured upstream engines — plus optional Jina AI Search `s.jina.ai` fallback). `SANDING_SEARXNG_URL` and `JINA_PAYG_API_KEY` are exposed only to `api` and `mcp` (cleared on `worker` and `migrate`). Both capabilities stay off by default until enabled on the **Capabilities** page with a recent sign-in and explicit provider terms approval. External capability outputs never enter durable memory automatically, queries are never written to audit logs, and `post-restore` disables all capability grants and expires pending approvals.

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
- `sanding-backup.timer` runs `sanding-backup.sh` at 02:00 WIB: it streams `pg_dump` through a listing check and `age` (no plaintext on disk; the robot's suggestion queue is left out), keeps 30 days locally and offsite. Each run also writes an encrypted copy of the memory deletion ledger (`sanding-<stamp>.ledger.age`). It refuses to run without a recipient key, and exits with status 3 (the unit shows failed) while no offsite remote is configured.
- `sanding-ledger-sync.path` runs `sanding-ledger-sync.sh` whenever the ledger changes, so a deletion is offsite within seconds and doesn't wait for the nightly backup. A failed upload retries every minute, and `sanding-ledger-sync.timer` reconciles every 15 minutes. Each copy is a new `sanding-<stamp>.ledger.age` with its checksum and is never overwritten. The checksum uploads first, so a half-finished upload leaves an incomplete pair that restore skips, and older good copies stay intact. Until an offsite remote is configured, the script exits 3 and the unit shows failed. Watch `systemctl status sanding-ledger-sync.service`: while it is failing, deletions since the last good copy exist only on this VPS.
- `sanding-restore-drill.sh <private-key-file> [backup]` decrypts the newest backup into a throwaway container and prints row counts and the schema version. Run it after setup and after each schema change, then remove the key file from the VPS. It records the result (pass or fail, seconds, backup age) for the **Measurements** page through the api container in `SANDING_APP_DIR` (default `/opt/sanding/app`); see [MEASUREMENTS.md](MEASUREMENTS.md#nfr-04-recovery).
- A restore loses the uptime samples taken since the backup, so that period shows as downtime on the Measurements page. It records the result, its duration and the backup's age on the **Measurements** page (NFR-04), through the api container in `SANDING_APP_DIR` (default `/opt/sanding/app`). Failures are recorded too. See [MEASUREMENTS.md](MEASUREMENTS.md).
- To restore for real:
  1. On a new host, first restore the environment files, including `SANDING_DATA_KEY` from its own offline copy (it is not in the backup, and post-restore needs it). Stop `api`, `worker` and `mcp`. Restore into an **empty** database and stop at the first error. An older dump restored over a newer schema leaves tables behind:
     ```sh
     docker compose stop api worker mcp
     docker compose exec -T postgres dropdb -U sanding sanding && docker compose exec -T postgres createdb -U sanding sanding
     # The dump grants to the least-privileged roles, which live in the cluster, not the database:
     # create any that are missing (a new host, or a lost PostgreSQL volume) before restoring.
     docker compose exec -T postgres psql -U sanding -d sanding -v ON_ERROR_STOP=1 <<'SQL'
     DO $$ BEGIN
       IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sanding_app') THEN CREATE ROLE sanding_app NOLOGIN; END IF;
       IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'sanding_tools') THEN CREATE ROLE sanding_tools NOLOGIN; END IF;
     END $$
     SQL
     age --decrypt -i <key> <backup>.dump.age | docker compose exec -T postgres pg_restore -U sanding -d sanding --no-owner --exit-on-error
     ```
  2. If the host's own `/var/lib/sanding/ledger/memory-ledger.jsonl` survived, keep it: post-restore then replays it precisely. Otherwise download the offsite folder and run `infrastructure/backup/sanding-ledger-install.sh <key> <downloaded-folder>`. The script decrypts every `sanding-*.ledger.age` whose checksum matches and checks that the copies are prefixes of one another. It installs the longest, after checking every record, and creates the ledger directory, which the next step's `migrate` container needs. If the copies disagree it stops, and you pass one chosen copy instead of the folder. If every copy is lost, run it with `--none`. Either way it appends a **gap** record. Changes after the copy are unknown, so post-restore sends **every** memory in a snapshot that predates the gap back to the owner's review list, and none reaches the robot until the owner confirms it again. The gap stays in the ledger and every later copy, so restoring an old dump again later can't skip that review. Snapshots taken after the recovery replay exactly.
  3. Bring the restored schema up to date: `docker compose run --rm migrate` (runs `alembic upgrade head`).
  4. Run `docker compose run --rm migrate python -m sanding.cli post-restore` **before** starting `api` and `mcp`. It refuses to run on an out-of-date schema or without the ledger. It purges memories deleted after the snapshot and sends memories edited after it back for review, or all memories when the snapshot predates a ledger gap. It signs out every session (including any revoked after the snapshot), turns robot access off until the owner re-approves it, and disables the restored passwords and authenticator secrets, because they may have been rotated after the snapshot. Add `--keep-credentials` only if you know no password or authenticator changed since the snapshot.
  5. Unless you kept them, set new credentials: `docker compose run --rm -it migrate python -m sanding.cli set-password <username>` and `... reset-mfa <username>`.
  6. If the roles were just created, run `infrastructure/deployment/sanding-db-roles.py` to give them passwords (see [Database roles](#database-roles)).
  7. Start the services and verify identity, reminders and memory in the console. Rotating `SANDING_SECRET_KEY` after a restore is a further safeguard.

## Tests
The tests erase every table before each test. They refuse to run unless `SANDING_TEST_DATABASE_URL` points to a database whose name ends in `_test`; they never use `DATABASE_URL`:
The production image holds neither the tests nor the test packages; build the test stage for them:
```sh
docker build --target test -t sanding-server:test apps/server
docker run --rm --network <net> -e SANDING_TEST_DATABASE_URL=postgresql+psycopg://sanding:...@<host>/sanding_test \
  sanding-server:test python -m pytest -q
```

## Continuous integration
GitHub Actions (`.github/workflows/ci.yml`) runs on every push to `main` and every pull request:
- **Lint:** ruff (configured in `pyproject.toml`), ShellCheck on the backup scripts, and a Compose file check.
- **Type check:** mypy against the locked dependencies, configured in `pyproject.toml`. Every function body is checked, annotated or not, and `Any` must not leak out of a typed function; it is not `--strict`, so unannotated helpers are allowed.
- **Tests and migrations:** the full suite against PostgreSQL 17, plus Alembic upgrade, drift check, downgrade and upgrade. The suite includes `test_mcp_stdio.py`, which starts the real robot tools server and speaks raw JSON-RPC to it as the vendor does, and `test_lockfile.py`, which fails when `pyproject.toml` and `requirements.lock` disagree.
- **Container image:** builds the server image, smoke-tests it, checks that it holds no tests or test packages, and builds the test stage.
- **Secrets and dependencies:** gitleaks over the full history, with known fake test values listed by fingerprint in `.gitleaksignore`, and pip-audit on `requirements-dev.lock` (every locked package).

## Dependencies
Every package is pinned with its hashes, and pip refuses anything else:
- `apps/server/requirements.lock`: the production image (runtime only);
- `requirements-test.lock`: the test image (runtime + tests);
- `requirements-dev.lock`: CI's lint, type check, tests and pip-audit (+ ruff, mypy).

They target CPython 3.13 on x86-64 Linux and install wheels only (`--only-binary=:all:`), so no source build can fetch an unpinned build backend.

The application itself is not pip-installed: it runs from its source directory (`PYTHONPATH`), because installing it would fetch an unpinned build backend. The base image (`python:3.13-slim`), PostgreSQL (`docker-compose.yml`, the restore drill, CI) and the workflow's actions are pinned by digest or commit.

Regenerate the locks with `apps/server/lock.sh`, which runs uv in a throwaway container. It keeps every pin unless asked: `./lock.sh --upgrade-package <name>` moves one package. Dependabot proposes weekly updates for pip packages, the base image, the Compose file's PostgreSQL image and the workflow's actions. Its pip pull requests change only the ranges in `pyproject.toml` and are a prompt to run `lock.sh` for that package; `tests/test_lockfile.py` fails while the ranges and the locks disagree. Major versions of `mcp` are ignored: version 2 removed `FastMCP`, which the tools server uses, so moving to it is planned work. A PostgreSQL digest update is a database server change: take a dump first.

When gitleaks flags a value that is deliberately fake, confirm it matches no real key, then add the fingerprint it prints to `.gitleaksignore` with a comment. Never allowlist a real secret: rotate it instead. Pushing changes to `.github/workflows/` needs a GitHub token with the `workflow` scope.

## Rollback
Redeploy the previous release export and run `docker compose up -d --build`. Migrations are reversible with `docker compose run --rm migrate alembic downgrade <revision>`. Take a backup before any schema change.

Rolling back past migration 0006 after the services moved to their roles takes this order. Releases before 0006 expect every service to connect as the owner, and their `migrate` service reads only `app.env`:
1. Stop the services: `docker compose stop api worker mcp`.
2. With the **current** release, which still knows the owner's URL: `docker compose run --rm migrate alembic downgrade 0005`.
3. Put the owner's URL back: copy `DATABASE_URL` from `migrate.env` into `app.env`, then remove it from `mcp.env` and delete `migrate.env`.
4. Deploy the previous release and run `docker compose up -d`.
