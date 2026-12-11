# Sanding

Sanding is a project to build an open, persistent AI companion for everyday life and work, with M5Stack StackChan as its first device. The long-term design includes proactive assistance and authorized delegation. The runtime is designed to run on a self-hosted VPS with cloud AI providers.

R0 showed that the factory StackChan voice setup can call a read-only Sanding tool on the VPS. The owner selected that route for the R1 pilot ([ADR 0001](docs/adr/0001-pilot-voice-route.md)). See the [factory voice experiment](docs/FACTORY-VOICE-MCP.md), [hardware bench log](docs/R0-HARDWARE-FEASIBILITY.md), and [roadmap](docs/ROADMAP.md).

The R1 runtime (console, reminders, worker and robot tools) lives in [`apps/server`](apps/server) and is deployed with Docker Compose. See [DEPLOYMENT.md](docs/DEPLOYMENT.md).
