import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
import mcp_server as mcp_entrypoint
import tools.mcp_server as tmcp
import worker_nodes


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "postgres",
        "--help",
        "-f",
        "../target_app",
        "target_app\n",
        "target_app;rm",
        "a" * 129,
    ],
)
def test_validate_container_name_rejects_invalid_and_disallowed(monkeypatch, bad_name):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    assert tmcp.validate_container_name(bad_name) is not None


def test_validate_container_name_accepts_allowlisted(monkeypatch):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app, api-svc_1.0")
    assert tmcp.validate_container_name("target_app") is None
    assert tmcp.validate_container_name("api-svc_1.0") is None


def test_fetch_container_logs_merges_stdout_stderr_and_clamps_tail(monkeypatch):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    proc = MagicMock(stdout="INFO server started\n", stderr="ERROR db timeout\n")
    with patch("subprocess.run", return_value=proc) as mock_run:
        output = tmcp.fetch_container_logs("target_app", tail=9999)

    assert mock_run.call_args[0][0] == ["docker", "logs", "--tail", "200", "--", "target_app"]
    kwargs = mock_run.call_args[1]
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert "[stdout]" in output and "INFO server started" in output
    assert "[stderr]" in output and "ERROR db timeout" in output


def test_fetch_container_logs_clamps_low_tail_and_caps_bytes(monkeypatch):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    proc = MagicMock(stdout="A" * 25000 + "TAIL_END", stderr="")
    with patch("subprocess.run", return_value=proc) as mock_run:
        output = tmcp.fetch_container_logs("target_app", tail=0)

    assert mock_run.call_args[0][0] == ["docker", "logs", "--tail", "1", "--", "target_app"]
    assert len(output.encode("utf-8")) <= tmcp.MAX_LOG_BYTES
    assert output.startswith("[truncated to last ")
    assert output.endswith("TAIL_END")


def test_fetch_container_logs_rejects_disallowed_and_boolean_tail(monkeypatch):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    assert "not in ALLOWED_CONTAINERS" in tmcp.fetch_container_logs("redis", tail=10)
    assert "Invalid tail value" in tmcp.fetch_container_logs("target_app", tail=True)  # type: ignore[arg-type]


def test_get_container_stats_uses_separator_and_utf8_replace(monkeypatch):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    proc = MagicMock(stdout="Container: target_app | CPU: 12.5% | Memory: 40MiB (5%)\n")
    with patch("subprocess.run", return_value=proc) as mock_run:
        out = tmcp.get_container_stats("target_app")

    args = mock_run.call_args[0][0]
    assert "--" in args and args[-1] == "target_app"
    assert mock_run.call_args[1]["encoding"] == "utf-8"
    assert mock_run.call_args[1]["errors"] == "replace"
    assert "CPU: 12.5%" in out


def test_execute_container_restart_uses_docker_restart(monkeypatch):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    proc = MagicMock(stdout="target_app\n", stderr="")
    with patch("subprocess.run", return_value=proc) as mock_run:
        out = tmcp.execute_container_restart("target_app")

    assert mock_run.call_args[0][0] == ["docker", "restart", "--", "target_app"]
    assert "restarted successfully" in out
    assert "not in ALLOWED_CONTAINERS" in tmcp.execute_container_restart("postgres")


def test_get_cpu_metrics_filters_job_clamps_duration_and_is_honest(monkeypatch):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    monkeypatch.setenv("PROMETHEUS_URL", "http://prom.local:9090/")
    fake_resp = MagicMock()
    fake_resp.read.return_value = json.dumps({"status": "success", "data": {"result": []}}).encode("utf-8")
    fake_resp.__enter__.return_value = fake_resp

    with patch("urllib.request.urlopen", return_value=fake_resp) as mock_open:
        out = tmcp.get_cpu_metrics("target_app", 999)

    called_url = mock_open.call_args[0][0]
    assert called_url.startswith("http://prom.local:9090/api/v1/query?query=")
    assert "job%3D%22target_app%22" in called_url
    assert "%5B60m%5D" in called_url
    assert "92%" not in out
    assert "No CPU metric data found" in out


def test_get_cpu_metrics_rejects_bad_scheme(monkeypatch):
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    monkeypatch.setenv("PROMETHEUS_URL", "file:///etc/passwd")
    assert "Unsupported PROMETHEUS_URL scheme" in tmcp.get_cpu_metrics("target_app", 5)


def test_stubbed_get_error_logs_removed():
    assert not hasattr(tmcp, "get_error_logs")
    assert not hasattr(mcp_entrypoint, "get_error_logs")
    assert "get_error_logs" not in worker_nodes._ALLOWED_MCP_TOOLS


def test_build_mcp_env_strips_secrets(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("ALLOWED_CONTAINERS", "target_app")
    monkeypatch.setenv("PROMETHEUS_URL", "http://127.0.0.1:9090")
    monkeypatch.setenv("GOOGLE_API_KEY", "secret-google")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-secret")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-secret")
    monkeypatch.setenv("DB_URI", "postgresql://secret")

    env = worker_nodes._build_mcp_env()
    for secret in ("GOOGLE_API_KEY", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "DB_URI"):
        assert secret not in env
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["ALLOWED_CONTAINERS"] == "target_app"
    assert env["PROMETHEUS_URL"] == "http://127.0.0.1:9090"


def test_sync_call_mcp_rejects_disallowed_tool():
    assert worker_nodes.sync_call_mcp("subprocess", {}).startswith("Error: Disallowed")


async def test_call_mcp_tool_handles_is_error_and_empty_content(monkeypatch):
    fake_session = AsyncMock()
    fake_session.initialize = AsyncMock()
    fake_session.call_tool = AsyncMock(
        return_value=SimpleNamespace(isError=True, content=[SimpleNamespace(text="boom")])
    )
    fake_session.__aenter__.return_value = fake_session
    fake_session.__aexit__.return_value = None

    fake_stdio = MagicMock()
    fake_stdio.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
    fake_stdio.__aexit__ = AsyncMock(return_value=None)

    with patch.object(tmcp, "get_container_stats", side_effect=RuntimeError("force stdio")), \
         patch.object(worker_nodes, "stdio_client", return_value=fake_stdio), \
         patch.object(worker_nodes, "ClientSession", return_value=fake_session):
        err_result = await worker_nodes.call_mcp_tool("get_container_stats", {"container_name": "target_app"})
        assert err_result.startswith("Error: MCP tool 'get_container_stats' returned error: boom")

        fake_session.call_tool = AsyncMock(return_value=SimpleNamespace(isError=False, content=[]))
        empty_result = await worker_nodes.call_mcp_tool("get_container_stats", {"container_name": "target_app"})
        assert "empty content" in empty_result
