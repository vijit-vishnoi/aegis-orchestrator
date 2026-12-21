# Aegis Orchestrator

**Event-Driven, Human-in-the-Loop Infrastructure Auto-Remediation Pipeline**

Aegis Orchestrator monitors containerized services via Prometheus and Alertmanager, diagnoses incidents using a cyclic tool-calling LangGraph state machine powered by Gemini, requests human approval in Slack, and executes validated container restarts via Docker with post-restart health verification.

---

## System Architecture

Aegis runs as a **cyclic LangGraph state machine** (not a static DAG) backed by PostgreSQL (`PostgresSaver` for durable graph checkpoints and `IncidentStore` for alert deduplication, cooldowns, approval claims, and lifecycle tracking):

```text
Prometheus -> Alertmanager -> FastAPI Webhook (POST /webhook)
                                 |
                                 v  (Pydantic v4 + auth + allowlist + semaphore)
                       Postgres IncidentStore + PostgresSaver
                                 |
                                 v
                  Cyclic Diagnostic Supervisor (Gemini)
                    |  ^
                    v  |  (bounded <= 4 tool rounds)
                  MCP Diagnostic Tools: fetch_container_logs, get_container_stats
                    |
                    v  (Pydantic DiagnosticDecision: restart_container | no_action)
                  Slack Dispatch (escaped mrkdwn, <3000 char cap)
                    |
                    +--> no_action: info-only card -> RESOLVED
                    +--> restart_container: Approve/Reject buttons -> interrupt()
                                                |
Slack Socket Mode Listener (slack_app.py) <-----+
  - Optional ALLOWED_APPROVERS allowlist check
  - Atomic Postgres claim (prevents double-click/retry races)
  - Background expiry reaper (APPROVAL_TIMEOUT_SECONDS)
  - Resumes checkpoint -> docker restart -- <container_name>
  - 2s wait -> post-restart get_container_stats verification
  - Updates Slack card with SUCCEEDED / FAILED outcome & approver
```

### Active MCP Tools (`src/tools/mcp_server.py`)
* `fetch_container_logs(container_name, tail=50)` — Fetches combined `stdout` and `stderr` via `docker logs --tail <1..200> -- <container_name>` with UTF-8 `errors="replace"` and a 16 KiB tail cap.
* `get_container_stats(container_name)` — Fetches one-shot CPU and memory usage via `docker stats --no-stream --format ... -- <container_name>`.
* `get_cpu_metrics(pod_name, duration_mins)` — Queries `PROMETHEUS_URL` for `rate(process_cpu_seconds_total{job="<pod_name>"}[<1..60>m])` and reports honestly when no data exists.
* `execute_container_restart(container_name)` — Executes `docker restart -- <container_name>` (CWD-independent).

All four tools validate names against `^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$` and `ALLOWED_CONTAINERS`. You can also expose the server directly over stdio (`show_banner=False`) via `python src/tools/mcp_server.py` (or `python src/mcp_server.py`).

---

## Key Safeguards & Features

* **Prompt-Injection Containment:** `target_container` is locked to the validated webhook payload and `ALLOWED_CONTAINERS`. Alert fields and tool outputs are framed strictly as untrusted data inside `<untrusted_alert>` delimiters (with embedded tags stripped).
* **Structured AI Decisions:** Separates tool-calling (`bind_tools`, capped at `MAX_TOOL_ITERATIONS=4`) from final synthesis (`with_structured_output(DiagnosticDecision)` returning `restart_container` or `no_action`). Restarts execute only when `action == "restart_container"`.
* **Decision Criteria:** Treats `/chaos/*` endpoints as genuine simulated production faults; recommends `restart_container` on active resource saturation (e.g., CPU > 70% or memory pressure) or repeated HTTP 500 / fatal errors, and `no_action` when live stats and logs are healthy.
* **Alert Deduplication, Cooldown & Auto-Resolve:** Backed by the Postgres `incidents` table (`IncidentStore`) keyed by Alertmanager `fingerprint` (fallback: SHA-256 of `alertname:container_name`), with per-container restart cooldown (`REMEDIATION_COOLDOWN_SECONDS`), `status == "resolved"` handling that disables Slack buttons, and bounded concurrency (`MAX_CONCURRENT_ALERTS`).
* **Atomic Human-in-the-Loop Approval:** Prevents double-click and Slack retry races with an atomic `UPDATE ... WHERE status = 'PENDING_APPROVAL'` claim (`expires_at > NOW()`). Aborts cleanly if Slack dispatch fails instead of hanging at `interrupt()`. Stale approvals expire automatically via a background reaper.
* **Secret-Free Tool Subprocess Environment:** When invoking the stdio MCP fallback, `_build_mcp_env()` passes only `PATH`, `SYSTEMROOT`, `DOCKER_HOST`, `PYTHONUNBUFFERED`, `ALLOWED_CONTAINERS`, and `PROMETHEUS_URL` (stripping `GOOGLE_API_KEY`, `SLACK_*`, and `DB_URI`).
* **Observability:** Structured key-value logging with `thread_id` and `fingerprint` contextvars, runtime MTTD (`alert_received_at` -> `slack_dispatched_at`) and MTTR (`alert_received_at` -> `remediation_completed_at`) logs, plus `/healthz` and `/readyz` endpoints.

---

## Local Setup

### 1. Prerequisites
* **Docker** with Compose v2 (`docker compose`)
* **Python 3.10+**
* **Slack App** with Socket Mode enabled (`SLACK_BOT_TOKEN` starting with `xoxb-` and `SLACK_APP_TOKEN` starting with `xapp-`) and the target channel ID (`SLACK_CHANNEL_ID`)
* **Gemini API Key** (`GOOGLE_API_KEY`) — optional for offline smoke tests (falls back to direct tool inspection if unset)

### 2. Create Virtual Environment & Install Dependencies

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
# Optional: for running the test suite
pip install -r requirements-dev.txt
```

**Windows (CMD):**
```cmd
python -m venv .venv
.venv\Scripts\activate.bat
pip install -r requirements.txt
REM Optional: for running the test suite
pip install -r requirements-dev.txt
```

**macOS / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Optional: for running the test suite
pip install -r requirements-dev.txt
```

### 3. Configure Environment Variables (`.env`)

Copy `.env.example` to `.env`:

**Windows (PowerShell):**
```powershell
Copy-Item .env.example .env
```

**Windows (CMD):**
```cmd
copy .env.example .env
```

**macOS / Linux:**
```bash
cp .env.example .env
```

Edit `.env` with your credentials (matches `.env.example` verbatim):

```env
# Slack integration
SLACK_BOT_TOKEN=xoxb-your-bot-token
SLACK_APP_TOKEN=xapp-your-app-token
SLACK_CHANNEL_ID=C0123456789
# Optional comma-separated Slack user IDs allowed to approve/reject (unset allows any channel user)
ALLOWED_APPROVERS=

# PostgreSQL persistence (must match docker-compose credentials)
POSTGRES_USER=postgres
POSTGRES_PASSWORD=postgrespassword
POSTGRES_DB=aegis
DB_URI=postgresql://postgres:postgrespassword@127.0.0.1:5432/aegis

# LLM reasoning engine (Gemini)
GOOGLE_API_KEY=your-google-api-key
LLM_MODEL=gemini-3.5-flash-lite
LLM_TIMEOUT_SECONDS=30

# Diagnostics & guardrails
PROMETHEUS_URL=http://127.0.0.1:9090
ALLOWED_CONTAINERS=target_app
WEBHOOK_AUTH_TOKEN=

# Reliability & observability tuning
APPROVAL_TIMEOUT_SECONDS=900
REMEDIATION_COOLDOWN_SECONDS=120
MAX_CONCURRENT_ALERTS=5
EXPIRY_REAPER_INTERVAL_SECONDS=30
POST_RESTART_VERIFY_DELAY_SECONDS=2
LOG_LEVEL=INFO
```

> **Note:** `src/slack_app.py` fails fast at startup if `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, or `DB_URI` are missing. Keep `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_DB` aligned with `DB_URI` (using `127.0.0.1`). If `WEBHOOK_AUTH_TOKEN` or `ALLOWED_APPROVERS` are unset, the services log a warning and allow unauthenticated webhooks / any channel member for local development.

### 4. Start Infrastructure Services

```bash
docker compose up -d --remove-orphans
docker compose ps
```

Services bound to `127.0.0.1`:
* `postgres` (`127.0.0.1:5432`) — `postgres:15-alpine` with persistent volume `postgres_data`
* `prometheus` (`127.0.0.1:9090`) — `prom/prometheus:v2.55.1`
* `alertmanager` (`127.0.0.1:9093`) — `prom/alertmanager:v0.27.0`
* `target_app` (`127.0.0.1:8000`) — `python:3.11-slim` demo FastAPI target

### 5. Run the Orchestrator Processes

With `.venv` activated, start both decoupled processes in separate terminals:

**Terminal 1 — Webhook ingestion server:**
```bash
python src/webhook_server.py
```

**Terminal 2 — Slack Socket Mode listener & expiry reaper:**
```bash
python src/slack_app.py
```

Verify liveness and database readiness:
```bash
curl http://127.0.0.1:8080/healthz
curl http://127.0.0.1:8080/readyz
```
* `/healthz` returns `200 {"status": "ok"}`.
* `/readyz` returns `200 {"status": "ready"}` when the shared Postgres pool answers `SELECT 1`, or `503 {"status": "not_ready"}`.

---

## Triggering a Live Demo / Incident

### Option A: Simulated Error Logs (`HTTP 500`)
Logs a fatal database connection pool error in `target_app` and returns HTTP `500`:
```bash
curl -i http://127.0.0.1:8000/chaos/error
```

### Option B: Simulated High CPU (`HighCPUUsage` Alert)
Burns CPU for 30 seconds in FastAPI's threadpool without blocking `/metrics` scrapes (triggers Alertmanager after `for: 30s` in `alert_rules.yml`):
```bash
curl http://127.0.0.1:8000/chaos/cpu
```
Wait ~30–40 seconds for Prometheus and Alertmanager to fire to `http://host.docker.internal:8080/webhook`. Slack will display the concise AI diagnosis with `Approve` and `Reject` buttons. Approving runs `docker restart -- target_app`, waits 2 seconds, checks `get_container_stats`, and updates the Slack card with the final outcome and post-restart health snapshot.

### Option C: Direct Alertmanager v4 `POST /webhook` Test

**Standard (when `WEBHOOK_AUTH_TOKEN` is unset):**

*bash / macOS / Linux:*
```bash
curl -X POST http://127.0.0.1:8080/webhook \
  -H "Content-Type: application/json" \
  -d '{
    "version": "4",
    "status": "firing",
    "alerts": [
      {
        "status": "firing",
        "fingerprint": "demo-fp-001",
        "labels": {
          "alertname": "HighCPUUsage",
          "severity": "critical",
          "container": "target_app",
          "instance": "target_app:8000"
        },
        "annotations": {
          "summary": "High CPU usage detected on target_app"
        }
      }
    ]
  }'
```

*Windows PowerShell:*
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8080/webhook" `
  -ContentType "application/json" `
  -Body '{"version":"4","status":"firing","alerts":[{"status":"firing","fingerprint":"demo-fp-001","labels":{"alertname":"HighCPUUsage","severity":"critical","container":"target_app","instance":"target_app:8000"},"annotations":{"summary":"High CPU usage detected on target_app"}}]}'
```

**With `WEBHOOK_AUTH_TOKEN` enabled** (also accepts `X-Webhook-Token: <WEBHOOK_AUTH_TOKEN>`):

*bash / macOS / Linux:*
```bash
curl -X POST http://127.0.0.1:8080/webhook \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <WEBHOOK_AUTH_TOKEN>" \
  -d '{
    "version": "4",
    "status": "firing",
    "alerts": [
      {
        "status": "firing",
        "fingerprint": "demo-fp-001",
        "labels": {
          "alertname": "HighCPUUsage",
          "severity": "critical",
          "container": "target_app",
          "instance": "target_app:8000"
        },
        "annotations": {
          "summary": "High CPU usage detected on target_app"
        }
      }
    ]
  }'
```

*Windows PowerShell:*
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8080/webhook" `
  -Headers @{ Authorization = "Bearer <WEBHOOK_AUTH_TOKEN>" } `
  -ContentType "application/json" `
  -Body '{"version":"4","status":"firing","alerts":[{"status":"firing","fingerprint":"demo-fp-001","labels":{"alertname":"HighCPUUsage","severity":"critical","container":"target_app","instance":"target_app:8000"},"annotations":{"summary":"High CPU usage detected on target_app"}}]}'
```

*(Send the same `fingerprint` with `"status": "resolved"` to test automatic resolution and Slack button disabling.)*

---

## Running Tests

`pytest.ini` configures `pythonpath = src`, `asyncio_mode = auto`, and excludes live integration tests by default (`addopts = -m "not integration"`).

Run the fast, fully mocked unit test suite (**36 unit tests**):
```bash
pytest -v
```

Run live integration tests (`tests/test_agent_diagnosis.py`, requires a running Docker daemon and configured environment):
```bash
pytest -m integration -v
```
