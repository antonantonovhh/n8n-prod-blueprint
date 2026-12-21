# CLAUDE.md — Self-Hosted n8n Production Blueprint

## Project Purpose
Production-ready self-hosted **n8n (Queue Mode)** deployment stack (`Docker Compose + PostgreSQL 16 + Redis 7 + Caddy HTTPS`) paired with two importable enterprise workflows (B2B PDF/Text LLM intake with SHA-256 deduplication and a global Error Trigger handler with Redis DLQ + Telegram alerts) and an automated backup/SHA-256 verification utility.

## Architecture Map
- `docker-compose.yml` — Queue Mode (`EXECUTIONS_MODE=queue`): `n8n-main`, horizontally scalable `n8n-worker`, isolated `postgres:16-alpine` & `redis:7-alpine` (no host port exposure), `caddy:2.8-alpine` HTTPS edge proxy.
- `caddy/Caddyfile` — Automatic TLS, security headers, SSE streaming (`flush_interval -1`), and external block on `/metrics*` (`403`).
- `workflows/01_intake_llm_json_dedupe.json` — Webhook (`headerAuth`) → PDF/Text extraction → native SHA-256 key → Redis dedupe gate → OpenAI-compatible LLM `json_schema` (`strict: true`, 3x retry) → JS schema & business validation → ERP/1C webhook (`Idempotency-Key`, 3x retry) → Redis 7d TTL mark → Telegram summary → HTTP 201.
- `workflows/02_global_error_handler_telegram.json` — `Error Trigger` → severity classification + secret redaction (`Bearer`, `sk-`, `bot...`, `password=`) → Redis Dead-Letter Queue (`n8n:dead_letter_queue`) → Telegram Ops HTML alert with failed node & UI link.
- `schemas/order_intake.schema.json` — Canonical JSON Schema (draft 2020-12) synced with Workflow `01`.
- `scripts/n8n_backup.py` — Stdlib-only nightly backup (`pg_dump -Fc` + `n8n export:workflow` + encrypted `n8n export:credentials` + SHA-256 `manifest.json` + retention pruning + atomic `.prom` Prometheus metrics + Telegram report).
- `systemd/n8n-backup.{service,timer}` — Daily `03:30` automated backup schedule.
- `tests/test_blueprint.py` — Automated graph, schema sync, backup integrity, and config tests.

## Engineering Rules
- Never commit `.env`, real API tokens, Telegram bot tokens, `N8N_ENCRYPTION_KEY`, or server IPs.
- Never export decrypted credentials (`--decrypted`) to disk in automated backups.
- Keep `N8N_ENCRYPTION_KEY` identical across `n8n-main` and all `n8n-worker` replicas and store it only in an offline vault.
- Always run `python -m unittest discover -s tests -v` after editing any workflow, schema, compose file, or script.
