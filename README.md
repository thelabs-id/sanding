<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/sanding-mark-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/sanding-mark-light.svg">
    <img alt="Sanding" src="assets/sanding-mark-light.svg" width="72" height="72">
  </picture>
</p>

<h1 align="center">Sanding</h1>

<p align="center">
  <b>Intelligence by your side.</b><br>
  An open, persistent AI companion for everyday life and work. It runs on a
  server you own and talks to you through a small robot on your desk.
</p>

<p align="center">
  <a href="https://github.com/thelabs-id/sanding/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/thelabs-id/sanding/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-3B8258"></a>
  <img alt="Stage: R1 pilot in development" src="https://img.shields.io/badge/stage-R1%20pilot%20in%20development-B7791F">
  <img alt="First device: M5Stack StackChan K151" src="https://img.shields.io/badge/first%20device-StackChan%20K151-555">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-555">
</p>

<p align="center">
  <a href="#what-sanding-is">What it is</a> ·
  <a href="#where-it-stands">Where it stands</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#run-it">Run it</a> ·
  <a href="#privacy-and-security">Privacy</a> ·
  <a href="#documentation">Docs</a>
</p>

<p align="center">
  <sub>by <a href="https://thelabs.id">theLabs</a></sub>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/sanding-desk-dark.webp">
    <source media="(prefers-color-scheme: light)" srcset="assets/sanding-desk-light.webp">
    <img alt="Ink drawing of a small cube-headed desk robot on a wooden desk in morning light, beside an open notebook and a mug of coffee." src="assets/sanding-desk-light.webp" width="100%">
  </picture>
  <br>
  <sub>Illustration of the intended experience, not a photo of the current build.</sub>
</p>

> [!IMPORTANT]
> **Sanding is in development.** It is a single-owner personal pilot. It is not
> yet ready for anyone else to install and live with. This page separates what
> is built and tested from what is only designed.

---

## What Sanding is

Most assistants forget you when the session ends. They live inside one app and
one model. Sanding keeps a single identity that lasts: its name, its
preferences and the commitments you give it live in its own database on your
VPS. The robot is an endpoint, not the product. You can unplug it, switch AI
providers or turn your PC off, and the companion and its schedule keep going.

The design brings three roles together in **one identity with one memory**.
They are not separate personas.

| Role | What it gives you | Example |
|---|---|---|
| **Companion** | Familiarity and continuity | Remembers your preferences and follows up on earlier conversations. |
| **Assistant** | Practical daily support | Prepares your day and reminds you of commitments. |
| **Agent** | Initiative you have authorized | Takes on research, tracks it and reports back. |

Sanding says it is an AI. Its expressions show interaction state, not feelings.
It is designed not to encourage emotional dependency.
See [VISION.md](VISION.md) and [PRINCIPLES.md](PRINCIPLES.md).

> **The name.** *Sanding* is the side of something, the place right next to it.
> To *bersanding* is to sit side by side. Sanding is meant to keep that place:
> beside you, with a memory of its own, not inside a chat window you have to
> open.

## Where it stands

| Release | Scope | Status |
|---|---|---|
| **R0** | Feasibility spike on real hardware | ✅ Closed. Pilot route chosen in [ADR 0001](docs/adr/0001-pilot-voice-route.md). |
| **R1** | Talking companion: personal pilot | 🟡 Foundation built and deployed. Device checks and pilot still open. |
| **R2** | Working companion: capability registry, grants, bound approvals & read-only external capabilities | 🟡 Initial capability slice (`CAP-01`, `CAP-02` L0–L4, `CAP-03`, partial `UI-02`) with weather (`sanding_weather`) and web search (`sanding_search`: SearXNG primary + Jina AI fallback) implemented for testing; R1 pilot review & broader R2 (`MEM-03`, `WS-02`, `TASK-02`, `PRO-02`, `L5` delegation, workspace/usage console views) open |
| **R3** | Proactive companion: briefings, delegation, adaptation | ⬜ Planned |

### Built and tested

- **Owner console.** FastAPI and server-rendered pages, in light and dark.
  Password plus TOTP sign-in, set up from a QR code. Lockout after five wrong
  codes (wrong passwords alone never lock the owner out), per-address rate
  limits, and an audit log. Signing out, changing the
  password or resetting MFA ends every session.
- **Durable reminders.** The VPS worker is the only scheduler. Each due
  occurrence gets a stable ID and is recorded exactly once, with the robot
  unplugged and no PC running.
- **Versioned identity settings**, editable in the console.
- **`sanding_reminders` robot tool.** A read-only MCP tool. It stays off until
  the owner enables **Settings → Robot access** and records a review of the
  vendor's terms. It returns titles and times only, never notes, and never
  reminders marked **Keep private from the robot**. During quiet hours it names
  only reminders allowed for quiet hours and counts the rest. Every call is
  audited, including refused ones.
- **Memory of explicit preferences.** Add, correct, search and delete them on
  the **Memory** page. A deletion is recorded in a ledger kept outside the
  database, so restoring an older backup cannot bring it back.
- **`sanding_preferences` and `sanding_remember` robot tools.** These have their
  own switch and consent under **Settings → Robot memory**. The robot can look
  up confirmed preferences and suggest new ones. A suggestion waits for the
  owner's confirmation and is never used before that. Secrets are refused.
- **Capabilities, grants & bound approvals (initial R2 slice).** The
  **Capabilities** page manages workspace-scoped, deny-by-default capability
  grants (`L0`–`L4` exercised across registered capabilities; `L5` delegation
  reserved for R3), provider allowlists, hourly limits, execution history and
  single-use approvals bound by SHA-256 hash and nonce to exact owner,
  workspace, capability and arguments (`CAP-01`, partial `CAP-02`/`UI-02`,
  `CAP-03`). Includes `sanding_weather` (zero-account Open-Meteo primary with
  optional MET Norway fallback and preset city options) and `sanding_search`
  (self-hosted SearXNG primary forwarding queries to configured upstream
  engines, with optional Jina AI Search `s.jina.ai` fallback); external
  outputs never enter durable memory automatically and queries are never
  written to audit logs. Workspace settings and provider-usage views remain
  planned for broader R2.
- **Operations.** Docker Compose on one VPS. Nightly backups are encrypted with
  [age](https://age-encryption.org) to a key kept offline and copied offsite
  with rclone. A restore drill decrypts the newest backup into a throwaway
  database. A `post-restore` step signs out every session and switches robot
  access off until the owner approves it again.
- **Measurements for the release gate.** The **Measurements** page and
  `sanding.cli report` show voice speed, reminder timing, availability and
  restore drills against the R1 NFR-01–04 targets. Voice trials are
  timed by hand on the device; the rest comes from Sanding's own records. See
  [MEASUREMENTS.md](docs/MEASUREMENTS.md).
- **Continuous integration.** Every push to `main` and every pull request runs
  lint (ruff, ShellCheck), a type check (mypy), the full test suite on PostgreSQL, migration up and
  down checks, an image build, a secret scan of the whole history and a
  dependency audit. Dependabot proposes updates weekly.

### Measured in R0

| Check | Result |
|---|---|
| Factory voice + Sanding MCP tool, English | ✅ Five logged calls returned the current VPS value, and the robot spoke it |
| Same route, Indonesian request | ❌ Tool call worked, but the reply came back in English |
| Direct VPS voice route, server-side | ❌ 5.6–14.3 s from end of speech to first reply audio, against a 5 s target |
| Touch, microphone, speaker, servo | ✅ Owner-observed on firmware v1.6.2 |
| Wake word “Hi, StackChan” on the factory firmware | ✅ Hands-free at a distance, owner-observed. Distance and false starts unmeasured |
| Local stop, mute and reconnect on the pilot route | ⬜ Not yet tested |

Every row comes from the [hardware bench log](docs/R0-HARDWARE-FEASIBILITY.md)
and the [factory voice experiment](docs/FACTORY-VOICE-MCP.md).

### Known limits

- On the pilot route, the vendor's agent runs the conversation, persona and
  voice. Sanding cannot yet make the robot speak first. Reminders come due on
  the VPS, and the robot reads them out when you ask.
- Indonesian replies, local controls and timed latency still need verifying on
  the pilot route.

## How it works

For the R1 pilot, the robot keeps its factory XiaoZhi pairing. A connector on
your VPS dials out to the vendor's MCP access point and offers Sanding's tools.
Sanding stays the source of truth for identity, reminders, policy and audit.

```mermaid
flowchart LR
  R[StackChan K151<br/>factory firmware] <-->|voice| X[XiaoZhi agent<br/>vendor cloud]
  subgraph VPS[Your VPS · Docker Compose]
    M[mcp connector] --> DB[(PostgreSQL)]
    A[api · console] --> DB
    W[worker · scheduler] --> DB
  end
  M -->|outbound WSS · MCP tools| X
  O[You, in a browser] -->|HTTPS via Caddy| A
```

| Service | Role | Exposure |
|---|---|---|
| `postgres` | PostgreSQL 17, the single source of truth | Compose network only |
| `migrate` | Runs `alembic upgrade head`, then exits | none |
| `api` | Owner console and health checks | `127.0.0.1:8000`, behind Caddy |
| `worker` | Reminder scheduler | none |
| `mcp` | Outbound connector that serves the reminder and memory tools | outbound WSS only |

App containers run as a non-root user with a read-only root filesystem, no
added capabilities and memory limits.

The direct route is still kept for comparison. In it, the robot streams audio
to Sanding, which runs speech and models itself. The longer-term design
(device gateway, AI gateway, memory, capability policy) is in
[ARCHITECTURE.md](ARCHITECTURE.md).

### Repository layout

```text
apps/server/            R1 runtime: FastAPI console, worker, MCP connector, CLI
  sanding/              application package
  migrations/           Alembic migrations
  tests/                pytest suite (needs PostgreSQL)
infrastructure/
  backup/               backup and restore-drill scripts
  deployment/           Caddyfile, systemd backup unit and timer
r0/                     R0 spike tools: voice bench, device bridge, synthetic tool
docs/                   specifications, bench log, deployment guide, ADRs
docker-compose.yml      single-VPS stack
```

## Run it

Sanding targets **one Ubuntu VPS with Docker Compose**. It needs no GPU and no
local PC. [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) is the full runbook: secrets,
Caddy, backups, restore and rollback.

```sh
# on the VPS, from a clean export of a release commit in /opt/sanding/app
docker compose run --rm api python -m sanding.cli generate-keys   # keys for /etc/sanding/app.env
docker compose build
docker compose up -d                 # migrate runs first; api, worker and mcp wait for it
python3 infrastructure/deployment/sanding-db-roles.py && docker compose up -d   # once: each service gets its own database role
curl -s http://127.0.0.1:8000/readyz

docker compose run --rm -it api python -m sanding.cli create-owner <username>
```

Secrets live only in root-owned files under `/etc/sanding/`, never in Git or
images. `SANDING_DATA_KEY` is not in database backups, so keep an offline copy.

### Development

The tests erase every table before each test. They never use `DATABASE_URL`.
They refuse to run unless `SANDING_TEST_DATABASE_URL` names a database ending
in `_test`:

```sh
cd apps/server
python -m venv .venv && . .venv/bin/activate
# The locks target the image and CI: CPython 3.13 on x86-64 Linux. Elsewhere, use the test image.
pip install --no-deps --require-hashes --only-binary=:all: -r requirements-dev.lock
export PYTHONPATH=$PWD                                            # the app runs from source, as in the image
SANDING_TEST_DATABASE_URL=postgresql+psycopg://sanding:sanding@localhost:5432/sanding_test pytest
ruff check . && mypy                                              # the same lint and type check CI runs
```

CI runs these checks on every pull request; see
[DEPLOYMENT.md](docs/DEPLOYMENT.md#continuous-integration).

## Privacy and security

- **What the vendor sees.** Nothing personal until the owner turns on Robot
  access and records a review of the vendor's terms, processing location and
  retention. Then the vendor's agent receives reminder titles and times. It
  never receives notes or reminders marked private
  ([SECURITY.md](docs/SECURITY.md)).
- **Backups.** Backups are encrypted to a public key. The private key stays
  offline, so neither the VPS nor the offsite store can read them.
- **Credentials.** The MCP access-point URL is a credential and stays in the
  VPS service environment only. TOTP secrets are encrypted at rest.
- **Privacy by design.** The design rules out continuous audio streaming to the
  cloud. The camera is off by default, raw audio is not kept by default, and
  stop and mute stay local to the device ([P10, P12](PRINCIPLES.md)). The
  local controls are not yet verified on the pilot route.
- **Permissions are checked outside the model.** Learned preferences can never
  raise privileges ([P05](PRINCIPLES.md)).

## Documentation

| Document | What it covers |
|---|---|
| [VISION.md](VISION.md) | Product vision, pillars, MVP and non-goals |
| [PRINCIPLES.md](PRINCIPLES.md) | The seventeen product and engineering principles |
| [REQUIREMENTS.md](REQUIREMENTS.md) | Requirements with IDs and acceptance evidence |
| [ARCHITECTURE.md](ARCHITECTURE.md) | System design, modules, AI gateway, threat model |
| [docs/ROADMAP.md](docs/ROADMAP.md) | R0–R3 delivery plan and decision register |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | Single-VPS runbook |
| [docs/R0-HARDWARE-FEASIBILITY.md](docs/R0-HARDWARE-FEASIBILITY.md) | Bench log from the real K151 |
| [docs/FACTORY-VOICE-MCP.md](docs/FACTORY-VOICE-MCP.md) | Factory voice + MCP experiment and results |
| [docs/BEHAVIOR.md](docs/BEHAVIOR.md) | Identity settings and the interaction state machine |
| [docs/MEMORY.md](docs/MEMORY.md) | Memory taxonomy, retrieval and deletion |
| [docs/MEASUREMENTS.md](docs/MEASUREMENTS.md) | How the R1 gate measurements are taken and what they cover |
| [docs/DEVICE-PROTOCOL.md](docs/DEVICE-PROTOCOL.md) | Device protocol for the direct route |
| [docs/SECURITY.md](docs/SECURITY.md) | Trust boundaries and threat register |
| [docs/SECURITY-REVIEW.md](docs/SECURITY-REVIEW.md) | R1 security review: verified controls, findings and their status |
| [docs/adr/](docs/adr) | Architecture decision records |

## License

[Apache License 2.0](LICENSE). Open-core packaging for any later public
release has not been decided yet ([VISION.md](VISION.md) §10).

<p align="center"><sub>Sanding is a <a href="https://thelabs.id">theLabs</a> project. M5Stack and StackChan are trademarks of their respective owners; Sanding is not affiliated with them.</sub></p>
