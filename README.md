# Aegis Orchestrator

**Event-Driven, Human-in-the-Loop Infrastructure Auto-Remediation Pipeline**

Aegis Orchestrator monitors containerized services via Prometheus and Alertmanager, diagnoses incidents using a cyclic tool-calling LangGraph agent powered by Gemini, requests human approval in Slack, and executes validated container restarts via Docker with post-restart health verification.

---

## System Architecture

```text
Prometheus -> Alertmanager -> FastAPI Webhook (/webhook)
                                 |
                                 v  (dedup + cooldown + semaphore)
                       Postgres incidents table + LangGraph checkpointer
                                 |
                                 v
                  Cyclic Diagnostic Supervisor (Gemini)
                    |  ^
                    v  |  (bounded <= 4 tool rounds)
                  Diagnostic Tools: fetch_container_logs, get_container_stats
                    |
                    v  (Pydantic DiagnosticDecision: restart_container | no_action)
                  Slack Dispatch (escaped mrkdwn, <3000 char cap)
                    |
                    +--> no_action: info-only message -> RESOLVED
                    +--> restart_container: Approve/Reject buttons -> interrupt()
                                                |
Slack Socket Mode Listener (slack_app.py) <-----+
  - Optional ALLOWED_APPROVERS check
  - Atomic Postgres claim (prevents double-click/retry races)
  - Expiry reaper (APPROVAL_TIMEOUT_SECONDS)
  - Resumes graph -> docker restart -- <container> -> 2s wait -> post-restart stats
  - Updates Slack message with SUCCEEDED / FAILED outcome & approver
```

---

## Key Safeguards & Features

* **Prompt-Injection Containment:** `target_container` is locked to the validated webhook payload and allowlist (`ALLOWED_CONTAINERS`). Alert text and tool outputs are treated strictly as untrusted data inside `<untrusted_alert>` delimiters.
* **Structured AI Decisions:** Uses `with_structured_output(DiagnosticDecision)` (`restart_container` | `no_action`) instead of fragile string parsing; container restarts execute only when `action == "restart_container"`.
* **MCP Input Validation:** Container names are validated against `^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$` and `ALLOWED_CONTAINERS`, positional args follow `--`, `tail` (`1..200`) and `duration_mins` (`1..60`) are clamped, both `stdout` and `stderr` are combined with UTF-8 `errors="replace"`, log output is capped at 16 KiB, and subprocesses receive a minimal secret-free environment.
* **Alert Deduplication, Cooldown & Auto-Resolve:** Backed by a Postgres `incidents` table keyed by Alertmanager `fingerprint` (fallback: SHA-256 of `alertname:container_name`), with per-container restart cooldown (`REMEDIATION_COOLDOWN_SECONDS`), `status == "resolved"` handling that disables Slack buttons, and bounded concurrency (`MAX_CONCURRENT_ALERTS`).
* **Atomic Human-in-the-Loop Approval:** Double-click/retry races are prevented with an atomic `UPDATE ... WHERE status = 'PENDING_APPROVAL'` claim. If Slack dispatch fails, the workflow aborts cleanly instead of hanging at `interrupt()`. Stale approvals expire automatically via a background reaper.
* **Observability:** Structured key-value logging with `thread_id` and `fingerprint` contextvars, computed MTTD (alert received -> Slack dispatched) and MTTR (alert received -> remediation verified), plus `/healthz` and `/readyz` endpoints.

---

## Local Setup

### 1. Prerequisites
* Docker & Docker Compose
* Python 3.10+
* A Slack App with Socket Mode enabled (`SLACK_BOT_TOKEN` `xoxb-...`, `SLACK_APP_TOKEN` `xapp-...`)
* A Gemini API key (`GOOGLE_API_KEY`)

### 2. Install Dependencies
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

For running tests:
```bash
pip install -r requirements-dev.txt
```

### 3. Configure Environment Variables
Copy `.env.example` to `.env` and fill in your credentials:
```bash
cp .env.example .env
```

Core variables:
* `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_CHANNEL_ID` — Slack Bot/App tokens and target channel ID.
* `DB_URI` — PostgreSQL URI (default Compose match: `postgresql://postgres:postgrespassword@127.0.0.1:5432/aegis`).
* `GOOGLE_API_KEY` — Gemini API key used by the diagnostic supervisor (falls back to direct tool inspection if unset).
* `LLM_MODEL` — Optional model override (default: `gemini-3.5-flash-lite`).
* `PROMETHEUS_URL` — Prometheus base URL (default: `http://127.0.0.1:9090`).
* `ALLOWED_CONTAINERS` — Comma-separated container allowlist (default: `target_app`).
* `WEBHOOK_AUTH_TOKEN` — Optional shared secret / Bearer token required on `POST /webhook` (warns and allows if unset for local dev).
* `ALLOWED_APPROVERS` — Optional comma-separated Slack user IDs allowed to click Approve/Reject (warns and allows any channel user if unset).
* `APPROVAL_TIMEOUT_SECONDS` — Pending approval expiry window (default: `900`).
* `REMEDIATION_COOLDOWN_SECONDS` — Per-container cooldown after a restart (default: `120`).

### 4. Start Infrastructure
```bash
docker compose up -d
```

Services started on `127.0.0.1`:
* `postgres` (`5432`) with persistent volume `postgres_data`
* `prometheus` (`9090`)
* `alertmanager` (`9093`)
* `target_app` (`8000`)

### 5. Run the Orchestrator Processes
Terminal 1 (webhook ingestion server):
```bash
python src/webhook_server.py
```

Terminal 2 (Slack Socket Mode listener & expiry reaper):
```bash
python src/slack_app.py
```

Verify health:
```bash
curl http://127.0.0.1:8080/healthz
curl http://127.0.0.1:8080/readyz
```

### 6. Trigger a Test Incident
```bash
curl http://127.0.0.1:8000/chaos/cpu
```
After the alert persists for 30s (`alert_rules.yml`), Alertmanager fires to `/webhook`, the supervisor investigates logs and live stats, and Slack displays the concise AI diagnosis with `Approve` / `Reject` buttons. Approving runs `docker restart -- target_app`, waits briefly, checks `get_container_stats`, and updates Slack with the final status and health snapshot.

---

## Running Tests

Run the fast, fully mocked unit test suite:
```bash
pytest
```

Run live integration tests (requires running Docker daemon and configured services):
```bash
pytest -m integration
```
