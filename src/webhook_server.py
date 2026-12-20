import asyncio
from contextlib import asynccontextmanager
import hmac
import os
import re
import sys
import uuid
from dotenv import load_dotenv

load_dotenv()

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, ConfigDict, Field
from slack_sdk import WebClient
import uvicorn
from incident_store import compute_fingerprint
from main import (
    build_status_blocks,
    check_db_ready,
    close_graph,
    get_graph,
    get_incident_store,
    init_graph,
)
from observability import configure_logging, get_logger, log_context, utc_now
from tools.mcp_server import validate_container_name

logger = get_logger(__name__)

_DELIMITER_RE = re.compile(r"</?\s*untrusted_alert\s*>", re.IGNORECASE)
_background_tasks: set[asyncio.Task] = set()
_alert_semaphore: asyncio.Semaphore | None = None


class AlertmanagerAlert(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: str
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None
    endsAt: str | None = None
    generatorURL: str | None = None
    fingerprint: str | None = None


class AlertmanagerPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    version: str | None = None
    groupKey: str | None = None
    status: str | None = None
    receiver: str | None = None
    groupLabels: dict[str, str] = Field(default_factory=dict)
    commonLabels: dict[str, str] = Field(default_factory=dict)
    commonAnnotations: dict[str, str] = Field(default_factory=dict)
    externalURL: str | None = None
    alerts: list[AlertmanagerAlert] = Field(default_factory=list)


def _get_max_concurrent_alerts() -> int:
    try:
        return max(1, int(os.environ.get("MAX_CONCURRENT_ALERTS", "5")))
    except ValueError:
        return 5


def _get_semaphore() -> asyncio.Semaphore:
    global _alert_semaphore
    if _alert_semaphore is None:
        _alert_semaphore = asyncio.Semaphore(_get_max_concurrent_alerts())
    return _alert_semaphore


def _sanitize_untrusted(value: str) -> str:
    return _DELIMITER_RE.sub("[removed-delimiter]", value)


def _extract_container(alert: AlertmanagerAlert) -> str:
    target = alert.labels.get("instance", "unknown")
    raw_container = alert.labels.get("container") or (
        target.split(":", 1)[0] if target and target != "unknown" else ""
    )
    return raw_container.strip()


def _verify_webhook_auth(request: Request) -> None:
    expected_token = os.environ.get("WEBHOOK_AUTH_TOKEN")
    if not expected_token:
        return

    provided: str | None = None
    auth_header = request.headers.get("Authorization", "")
    if auth_header:
        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() == "bearer" and token:
            provided = token.strip()
    if provided is None:
        header_token = request.headers.get("X-Webhook-Token", "").strip()
        if header_token:
            provided = header_token

    if not provided or not hmac.compare_digest(provided, expected_token):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _update_resolved_slack_message(incident: dict) -> None:
    slack_token = os.environ.get("SLACK_BOT_TOKEN")
    channel_id = incident.get("slack_channel_id")
    message_ts = incident.get("slack_message_ts")
    if not slack_token or not channel_id or not message_ts:
        return

    thread_id = incident.get("thread_id", "unknown-thread")
    blocks = build_status_blocks(
        thread_id=thread_id,
        status_label=":large_green_circle: *Alert Resolved Automatically* — approval buttons disabled.",
        alert_summary=f"{incident.get('alert_name', 'Alert')} on {incident.get('container_name', 'unknown')}",
        diagnosis=incident.get("diagnosis") or "",
        proposed_action=incident.get("proposed_action") or "",
    )
    try:
        client = WebClient(token=slack_token)
        client.chat_update(
            channel=channel_id,
            ts=message_ts,
            text=f"Alert resolved automatically ({thread_id}). Approval disabled.",
            blocks=blocks,
        )
    except Exception as exc:
        logger.error("Failed to update resolved Slack message: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _alert_semaphore
    configure_logging("webhook_server")
    _alert_semaphore = asyncio.Semaphore(_get_max_concurrent_alerts())
    if not os.environ.get("WEBHOOK_AUTH_TOKEN"):
        logger.warning(
            "WEBHOOK_AUTH_TOKEN is not set; accepting unauthenticated webhooks (local dev only)."
        )
    await asyncio.to_thread(init_graph)
    try:
        yield
    finally:
        if _background_tasks:
            await asyncio.gather(*_background_tasks, return_exceptions=True)
        await asyncio.to_thread(close_graph)


app = FastAPI(lifespan=lifespan)


async def process_alert(
    alert: AlertmanagerAlert,
    thread_id: str,
    fingerprint: str,
    container: str,
    alert_received_at_iso: str,
):
    semaphore = _get_semaphore()
    async with semaphore:
        with log_context(thread_id=thread_id, fingerprint=fingerprint):
            target = alert.labels.get("instance", "unknown")
            alertname = _sanitize_untrusted(alert.labels.get("alertname", "Unknown Alert"))
            description = alert.annotations.get("description") or alert.annotations.get("summary", "")
            safe_target = _sanitize_untrusted(target)
            safe_description = _sanitize_untrusted(description)
            logger.info("Processing alert '%s' on %s (container=%s)", alertname, safe_target, container)

            graph = await asyncio.to_thread(get_graph)
            alert_summary = f"{alertname} on {container}"
            msg = HumanMessage(
                content=(
                    f"Locked target container: {container}\n"
                    "<untrusted_alert>\n"
                    f"alertname: {alertname}\n"
                    f"instance: {safe_target}\n"
                    f"annotations: {safe_description}\n"
                    "</untrusted_alert>\n"
                    "Use the diagnostic tools to inspect logs and stats for the locked target container, "
                    "then synthesize your root-cause diagnosis and decision."
                )
            )
            initial_state = {
                "messages": [msg],
                "alert_summary": alert_summary,
                "target_container": container,
                "fingerprint": fingerprint,
                "alert_received_at": alert_received_at_iso,
                "tool_iterations": 0,
            }
            config = {"configurable": {"thread_id": thread_id}}

            try:
                await asyncio.to_thread(graph.invoke, initial_state, config)
            except Exception as exc:
                logger.exception("Workflow crashed: %s", exc)
                store = get_incident_store()
                if store is not None:
                    await asyncio.to_thread(store.mark_failed, thread_id, f"Workflow crashed: {exc}")


async def _handle_resolved_alert(alert: AlertmanagerAlert) -> bool:
    alertname = _sanitize_untrusted(alert.labels.get("alertname", "Unknown Alert"))
    container = _extract_container(alert)
    fingerprint = compute_fingerprint(alertname, container or "unknown", alert.fingerprint)
    store = get_incident_store()
    if store is None:
        return False

    resolved = await asyncio.to_thread(store.resolve_by_fingerprint, fingerprint)
    if not resolved:
        return False

    with log_context(thread_id=resolved.get("thread_id", "-"), fingerprint=fingerprint):
        logger.info("Alert resolved automatically; disabling Slack approval buttons if present.")
        await asyncio.to_thread(_update_resolved_slack_message, resolved)
    return True


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    ready = await asyncio.to_thread(check_db_ready)
    if not ready:
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    return {"status": "ready"}


@app.post("/webhook")
async def webhook(payload: AlertmanagerPayload, request: Request):
    _verify_webhook_auth(request)

    store = get_incident_store()
    accepted = 0
    skipped = 0
    resolved_count = 0

    for alert in payload.alerts:
        if alert.status == "resolved":
            if await _handle_resolved_alert(alert):
                resolved_count += 1
            else:
                skipped += 1
            continue

        if alert.status != "firing":
            skipped += 1
            continue

        alertname = _sanitize_untrusted(alert.labels.get("alertname", "Unknown Alert"))
        container = _extract_container(alert)
        validation_error = validate_container_name(container)
        if validation_error:
            logger.warning("Skipping alert '%s': %s", alertname, validation_error)
            skipped += 1
            continue

        fingerprint = compute_fingerprint(alertname, container, alert.fingerprint)
        thread_id = f"incident-{uuid.uuid4()}"
        received_at = utc_now()

        if store is not None:
            opened, reason = await asyncio.to_thread(
                store.try_open_incident,
                fingerprint,
                thread_id,
                alertname,
                container,
                received_at,
            )
            if not opened:
                with log_context(thread_id="-", fingerprint=fingerprint):
                    logger.info(
                        "Skipping alert '%s' for '%s' (reason=%s)",
                        alertname,
                        container,
                        reason,
                    )
                skipped += 1
                continue

        task = asyncio.create_task(
            process_alert(alert, thread_id, fingerprint, container, received_at.isoformat())
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        accepted += 1

    return {
        "status": "ok",
        "accepted": accepted,
        "skipped": skipped,
        "resolved": resolved_count,
    }


if __name__ == "__main__":
    configure_logging("webhook_server")
    uvicorn.run(app, host="0.0.0.0", port=8080, loop="asyncio")
