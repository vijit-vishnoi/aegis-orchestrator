import asyncio
import os
import sys
from typing import Literal
from dotenv import load_dotenv

load_dotenv()

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore

from langgraph.types import Command
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
from main import (
    build_approval_blocks,
    build_status_blocks,
    close_graph,
    get_graph,
    get_incident_store,
    init_graph,
)
from observability import configure_logging, get_logger, log_context

logger = get_logger(__name__)
app = AsyncApp(token=os.environ.get("SLACK_BOT_TOKEN"))


def _validate_required_env() -> None:
    missing = [key for key in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "DB_URI") if not os.environ.get(key)]
    if missing:
        msg = f"Missing required environment variable(s): {', '.join(missing)}"
        logger.critical(msg)
        raise SystemExit(msg)


def get_allowed_approvers() -> frozenset[str]:
    raw = os.environ.get("ALLOWED_APPROVERS", "")
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _get_reaper_interval_seconds() -> float:
    try:
        return max(1.0, float(os.environ.get("EXPIRY_REAPER_INTERVAL_SECONDS", "30")))
    except ValueError:
        return 30.0


async def send_remediation_approval_message(
    channel_id: str,
    thread_id: str,
    proposed_action: str = "Restart container 'target_app'",
    alert_summary: str = "Alert detected on target_app",
    diagnosis: str = "Logs and resource metrics indicate container instability.",
):
    """
    Helper function called to send the interactive Block Kit message including AI diagnosis.
    """
    blocks = build_approval_blocks(
        thread_id=thread_id,
        alert_summary=alert_summary,
        diagnosis=diagnosis,
        proposed_action=proposed_action,
    )
    await app.client.chat_postMessage(
        channel=channel_id,
        text=f"Remediation Approval Required: {proposed_action}",
        blocks=blocks,
    )


async def _send_ephemeral(client, channel_id: str, user_id: str, text: str) -> None:
    try:
        await client.chat_postEphemeral(channel=channel_id, user=user_id, text=text)
    except Exception as exc:
        logger.warning("Failed to send ephemeral Slack notice: %s", exc)


async def _handle_decision(
    decision: Literal["approve", "reject"],
    ack,
    body,
    client,
) -> None:
    await ack()

    thread_id = body["actions"][0]["value"]
    channel_id = body["channel"]["id"]
    message_ts = body["message"]["ts"]
    user_id = body.get("user", {}).get("id", "unknown")

    allowed_approvers = get_allowed_approvers()
    if allowed_approvers and user_id not in allowed_approvers:
        logger.warning("Unauthorized %s attempt by user=%s for thread_id=%s", decision, user_id, thread_id)
        await _send_ephemeral(
            client,
            channel_id,
            user_id,
            "You are not authorized to approve or reject Aegis remediations.",
        )
        return

    store = get_incident_store()
    if store is None:
        logger.error("Incident store unavailable; cannot process decision for thread_id=%s", thread_id)
        await _send_ephemeral(client, channel_id, user_id, "Incident store is unavailable. Try again shortly.")
        return

    claimed = await asyncio.to_thread(store.claim_decision, thread_id, decision, user_id)
    if claimed is None:
        existing = await asyncio.to_thread(store.get_by_thread_id, thread_id)
        current_status = existing["status"] if existing else "UNAVAILABLE"
        logger.info("Ignoring duplicate or stale %s click by user=%s (status=%s)", decision, user_id, current_status)
        await _send_ephemeral(
            client,
            channel_id,
            user_id,
            f"This remediation request can no longer be modified (current status: {current_status}).",
        )
        return

    fingerprint = claimed.get("fingerprint")
    alert_summary = f"{claimed.get('alert_name', 'Alert')} on {claimed.get('container_name', 'unknown')}"
    diagnosis = claimed.get("diagnosis") or ""
    proposed_action = claimed.get("proposed_action") or ""

    with log_context(thread_id=thread_id, fingerprint=fingerprint):
        if decision == "reject":
            await client.chat_update(
                channel=channel_id,
                ts=message_ts,
                text=f"Remediation rejected by <@{user_id}>. Aborting.",
                blocks=build_status_blocks(
                    thread_id=thread_id,
                    status_label=f":x: *REJECTED* by <@{user_id}> — remediation aborted.",
                    alert_summary=alert_summary,
                    diagnosis=diagnosis,
                    proposed_action=proposed_action,
                ),
            )
            try:
                graph = get_graph()
                thread_config = {"configurable": {"thread_id": thread_id}}
                await asyncio.to_thread(
                    graph.invoke,
                    Command(resume={"action": "reject", "user_id": user_id}),
                    thread_config,
                )
            except Exception as exc:
                logger.exception("Error resuming graph on rejection: %s", exc)
            return

        await client.chat_update(
            channel=channel_id,
            ts=message_ts,
            text=f"Approved by <@{user_id}>. Executing...",
            blocks=build_status_blocks(
                thread_id=thread_id,
                status_label=f":hourglass_flowing_sand: *Approved by <@{user_id}> — Executing...*",
                alert_summary=alert_summary,
                diagnosis=diagnosis,
                proposed_action=proposed_action,
            ),
        )

        try:
            graph = get_graph()
            thread_config = {"configurable": {"thread_id": thread_id}}
            await asyncio.to_thread(
                graph.invoke,
                Command(resume={"action": "approve", "user_id": user_id}),
                thread_config,
            )
            final_row = await asyncio.to_thread(store.get_by_thread_id, thread_id) or {}
            final_status = final_row.get("status", "FAILED")
            stats = final_row.get("post_restart_stats") or ""
            output = final_row.get("remediation_output") or ""
            detail_parts = []
            if stats:
                detail_parts.append(f"*Post-Restart Health:* {stats}")
            if output:
                detail_parts.append(f"*Output:* {output[:500]}")
            detail = "\n".join(detail_parts)

            if final_status == "SUCCEEDED":
                label = f":white_check_mark: *SUCCEEDED* (approved by <@{user_id}>)"
            else:
                label = f":warning: *{final_status}* (approved by <@{user_id}>)"

            await client.chat_update(
                channel=channel_id,
                ts=message_ts,
                text=f"Remediation {final_status} (approved by <@{user_id}>)",
                blocks=build_status_blocks(
                    thread_id=thread_id,
                    status_label=label,
                    detail=detail,
                    alert_summary=alert_summary,
                    diagnosis=diagnosis,
                    proposed_action=proposed_action,
                ),
            )
        except Exception as exc:
            logger.exception("Error during graph resumption: %s", exc)
            await asyncio.to_thread(store.mark_failed, thread_id, f"Resumption error: {exc}")
            await client.chat_update(
                channel=channel_id,
                ts=message_ts,
                text=f"Remediation FAILED (approved by <@{user_id}>)",
                blocks=build_status_blocks(
                    thread_id=thread_id,
                    status_label=f":warning: *FAILED* (approved by <@{user_id}>)",
                    detail=f"*Error:* {exc}",
                    alert_summary=alert_summary,
                    diagnosis=diagnosis,
                    proposed_action=proposed_action,
                ),
            )


@app.action("approve_remediation")
async def handle_approve_remediation(ack, body, client):
    await _handle_decision("approve", ack, body, client)


@app.action("reject_remediation")
async def handle_reject_remediation(ack, body, client):
    await _handle_decision("reject", ack, body, client)


async def expire_stale_once(client) -> int:
    store = get_incident_store()
    if store is None:
        return 0

    expired_rows = await asyncio.to_thread(store.expire_stale_incidents)
    for row in expired_rows:
        thread_id = row.get("thread_id", "unknown-thread")
        channel_id = row.get("slack_channel_id")
        message_ts = row.get("slack_message_ts")
        with log_context(thread_id=thread_id, fingerprint=row.get("fingerprint")):
            logger.info("Expired stale approval request.")
            if channel_id and message_ts:
                try:
                    await client.chat_update(
                        channel=channel_id,
                        ts=message_ts,
                        text=f"Approval expired ({thread_id}). Buttons disabled.",
                        blocks=build_status_blocks(
                            thread_id=thread_id,
                            status_label=":hourglass: *EXPIRED* — approval window elapsed; buttons disabled.",
                            alert_summary=f"{row.get('alert_name', 'Alert')} on {row.get('container_name', 'unknown')}",
                            diagnosis=row.get("diagnosis") or "",
                            proposed_action=row.get("proposed_action") or "",
                        ),
                    )
                except Exception as exc:
                    logger.error("Failed to update expired Slack message: %s", exc)
    return len(expired_rows)


async def _expiry_reaper_loop(client, stop_event: asyncio.Event) -> None:
    interval = _get_reaper_interval_seconds()
    while not stop_event.is_set():
        try:
            await expire_stale_once(client)
        except Exception as exc:
            logger.exception("Expiry reaper cycle failed: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue


async def main():
    configure_logging("slack_app")
    _validate_required_env()
    if not get_allowed_approvers():
        logger.warning(
            "ALLOWED_APPROVERS is not set; any Slack channel member may approve/reject remediations."
        )

    await asyncio.to_thread(init_graph)
    stop_event = asyncio.Event()
    reaper_task = asyncio.create_task(_expiry_reaper_loop(app.client, stop_event))
    try:
        handler = AsyncSocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
        logger.info("Starting Slack Socket Mode listener...")
        await handler.start_async()
    finally:
        stop_event.set()
        reaper_task.cancel()
        try:
            await reaper_task
        except asyncio.CancelledError:
            pass
        await asyncio.to_thread(close_graph)


if __name__ == "__main__":
    asyncio.run(main())
