import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver
import main as aegis_main
import slack_app
import worker_nodes


def _make_paused_graph(fake_store, thread_id: str, expires_delta_s: int = 900):
    now = datetime.now(timezone.utc)
    fake_store.try_open_incident(
        f"fp-{thread_id}",
        thread_id,
        "HighCPUUsage",
        "target_app",
        alert_received_at=now,
        expires_at=now + timedelta(seconds=expires_delta_s),
    )
    slack_client = MagicMock()
    slack_client.chat_postMessage.return_value = {"channel": "C100", "ts": "555.666"}

    graph = aegis_main.build_graph().compile(checkpointer=MemorySaver())
    def fake_diag_mcp(tool_name, _args):
        return "error log" if tool_name == "fetch_container_logs" else "CPU: 99%"

    with patch.object(aegis_main, "get_diagnostic_llm", return_value=None), \
         patch.object(worker_nodes, "sync_call_mcp", side_effect=fake_diag_mcp), \
         patch.object(aegis_main, "WebClient", return_value=slack_client), \
         patch.dict("os.environ", {"SLACK_BOT_TOKEN": "xoxb-test", "SLACK_CHANNEL_ID": "C100"}):
        graph.invoke(
            {
                "messages": [HumanMessage(content="alert")],
                "target_container": "target_app",
                "fingerprint": f"fp-{thread_id}",
                "alert_received_at": now.isoformat(),
            },
            {"configurable": {"thread_id": thread_id}},
        )
    # Set explicit expiry override for deterministic expiry tests
    row = fake_store.rows[f"fp-{thread_id}"]
    row["expires_at"] = now + timedelta(seconds=expires_delta_s)
    return graph


def _action_body(thread_id: str, user_id: str = "U_OK", channel: str = "C100", ts: str = "555.666"):
    return {
        "actions": [{"value": thread_id}],
        "channel": {"id": channel},
        "message": {"ts": ts},
        "user": {"id": user_id},
    }


def test_validate_required_env_fails_fast(monkeypatch):
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    monkeypatch.delenv("DB_URI", raising=False)
    with pytest.raises(SystemExit) as exc:
        slack_app._validate_required_env()
    assert "SLACK_BOT_TOKEN" in str(exc.value)
    assert "DB_URI" in str(exc.value)


async def test_atomic_approve_and_double_click_prevention(monkeypatch, fake_store):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    monkeypatch.setenv("ALLOWED_APPROVERS", "U_OK")
    monkeypatch.setenv("POST_RESTART_VERIFY_DELAY_SECONDS", "0")

    graph = _make_paused_graph(fake_store, "t-double-click")
    client = AsyncMock()
    ack = AsyncMock()

    def fake_mcp(tool_name, args):
        if tool_name == "execute_container_restart":
            return f"Container {args['container_name']} restarted successfully."
        return "Container: target_app | CPU: 2.0% | Memory: 40MiB (4%)"

    with patch.object(slack_app, "get_graph", return_value=graph), \
         patch.object(aegis_main, "sync_call_mcp", side_effect=fake_mcp) as mock_mcp:
        await asyncio.gather(
            slack_app.handle_approve_remediation(ack, _action_body("t-double-click", "U_OK"), client),
            slack_app.handle_approve_remediation(ack, _action_body("t-double-click", "U_OK"), client),
        )

    assert ack.await_count == 2
    assert mock_mcp.call_count == 2  # exactly one restart + one post-restart stats check
    row = fake_store.get_by_thread_id("t-double-click")
    assert row["status"] == "SUCCEEDED"
    assert row["approved_by"] == "U_OK"
    assert "CPU: 2.0%" in row["post_restart_stats"]
    client.chat_postEphemeral.assert_awaited_once()
    final_update = client.chat_update.await_args_list[-1].kwargs["blocks"][0]["text"]["text"]
    assert "SUCCEEDED" in final_update
    assert "CPU: 2.0%" in final_update


async def test_unauthorized_approver_is_rejected(monkeypatch, fake_store):
    monkeypatch.setenv("ALLOWED_APPROVERS", "U_ADMIN")
    graph = _make_paused_graph(fake_store, "t-auth")
    client = AsyncMock()
    ack = AsyncMock()

    with patch.object(slack_app, "get_graph", return_value=graph):
        await slack_app.handle_approve_remediation(ack, _action_body("t-auth", "U_INTRUDER"), client)

    client.chat_postEphemeral.assert_awaited_once()
    client.chat_update.assert_not_awaited()
    assert fake_store.get_by_thread_id("t-auth")["status"] == "PENDING_APPROVAL"


async def test_reject_flow_updates_status_and_skips_restart(monkeypatch, fake_store):
    monkeypatch.setenv("ALLOWED_APPROVERS", "U_OK")
    graph = _make_paused_graph(fake_store, "t-reject")
    client = AsyncMock()
    ack = AsyncMock()

    with patch.object(slack_app, "get_graph", return_value=graph), \
         patch.object(aegis_main, "sync_call_mcp") as mock_mcp:
        await slack_app.handle_reject_remediation(ack, _action_body("t-reject", "U_OK"), client)

    mock_mcp.assert_not_called()
    row = fake_store.get_by_thread_id("t-reject")
    assert row["status"] == "REJECTED"
    assert row["approved_by"] == "U_OK"
    assert "REJECTED" in client.chat_update.await_args.kwargs["blocks"][0]["text"]["text"]


async def test_expired_approval_blocked_and_reaper_cleans_up(monkeypatch, fake_store):
    monkeypatch.setenv("ALLOWED_APPROVERS", "U_OK")
    graph = _make_paused_graph(fake_store, "t-expired", expires_delta_s=-10)
    client = AsyncMock()
    ack = AsyncMock()

    with patch.object(slack_app, "get_graph", return_value=graph), \
         patch.object(aegis_main, "sync_call_mcp") as mock_mcp:
        await slack_app.handle_approve_remediation(ack, _action_body("t-expired", "U_OK"), client)

    mock_mcp.assert_not_called()
    client.chat_postEphemeral.assert_awaited_once()

    expired_count = await slack_app.expire_stale_once(client)
    assert expired_count == 1
    assert fake_store.get_by_thread_id("t-expired")["status"] == "EXPIRED"
    client.chat_update.assert_awaited_once()
    assert "EXPIRED" in client.chat_update.await_args.kwargs["blocks"][0]["text"]["text"]
