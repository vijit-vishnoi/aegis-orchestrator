import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
from fastmcp import FastMCP

mcp = FastMCP("Aegis Infrastructure APIs")

CONTAINER_NAME_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
MAX_LOG_TAIL = 200
MAX_LOG_BYTES = 16 * 1024
MAX_DURATION_MINS = 60


def get_allowed_containers() -> frozenset[str]:
    raw = os.environ.get("ALLOWED_CONTAINERS", "target_app")
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def validate_container_name(container_name: str) -> str | None:
    if not isinstance(container_name, str) or not CONTAINER_NAME_RE.fullmatch(container_name):
        return f"Error: Invalid container name '{container_name}'."
    allowed = get_allowed_containers()
    if container_name not in allowed:
        return (
            f"Error: Container '{container_name}' is not in ALLOWED_CONTAINERS "
            f"({', '.join(sorted(allowed)) or 'none'})."
        )
    return None


def _clamp_int(value: int, minimum: int, maximum: int) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return max(minimum, min(maximum, parsed))


def _truncate_log_tail(text: str, max_bytes: int = MAX_LOG_BYTES) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    notice = f"[truncated to last {max_bytes} bytes]\n"
    keep = max(0, max_bytes - len(notice.encode("utf-8")))
    tail_text = encoded[-keep:].decode("utf-8", errors="ignore")
    return f"{notice}{tail_text}"


@mcp.tool()
def get_cpu_metrics(pod_name: str, duration_mins: int) -> str:
    """Query Prometheus CPU rate metrics for an allowed container/job."""
    validation_error = validate_container_name(pod_name)
    if validation_error:
        return validation_error

    clamped_duration = _clamp_int(duration_mins, 1, MAX_DURATION_MINS)
    if clamped_duration is None:
        return f"Error: Invalid duration_mins '{duration_mins}'."

    base_url = os.environ.get("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
    parsed_url = urllib.parse.urlparse(base_url)
    if parsed_url.scheme not in ("http", "https"):
        return f"Error: Unsupported PROMETHEUS_URL scheme '{parsed_url.scheme}'."

    query = f'rate(process_cpu_seconds_total{{job="{pod_name}"}}[{clamped_duration}m])'
    url = f"{base_url}/api/v1/query?query={urllib.parse.quote(query, safe='')}"
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            data = json.loads(response.read().decode("utf-8", errors="replace"))
            results = data.get("data", {}).get("result")
            if not results:
                return (
                    f"No CPU metric data found in Prometheus for '{pod_name}' "
                    f"over the last {clamped_duration} minute(s)."
                )
            return f"CPU Metrics for {pod_name}: {json.dumps(data)}"
    except Exception as e:
        return f"Error fetching metrics from Prometheus: {e}"


@mcp.tool()
def fetch_container_logs(container_name: str, tail: int = 50) -> str:
    """Fetch the last N lines of stdout and stderr logs from a specified Docker container."""
    validation_error = validate_container_name(container_name)
    if validation_error:
        return validation_error

    clamped_tail = _clamp_int(tail, 1, MAX_LOG_TAIL)
    if clamped_tail is None:
        return f"Error: Invalid tail value '{tail}'."

    try:
        result = subprocess.run(
            ["docker", "logs", "--tail", str(clamped_tail), "--", container_name],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
            encoding="utf-8",
            errors="replace",
        )
        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()
        parts: list[str] = []
        if stdout:
            parts.append(f"[stdout]\n{stdout}" if stderr else stdout)
        if stderr:
            parts.append(f"[stderr]\n{stderr}" if stdout else stderr)
        logs = "\n".join(parts).strip()
        if not logs:
            return f"No logs found for container '{container_name}'."
        return _truncate_log_tail(logs)
    except subprocess.CalledProcessError as e:
        err = (e.stderr or e.stdout or str(e)).strip()
        return f"Error executing docker logs for '{container_name}': {err}"
    except Exception as e:
        return f"Failed to fetch container logs for '{container_name}': {str(e)}"


@mcp.tool()
def get_container_stats(container_name: str) -> str:
    """Retrieve current CPU and Memory usage for a specified Docker container."""
    validation_error = validate_container_name(container_name)
    if validation_error:
        return validation_error

    try:
        result = subprocess.run(
            [
                "docker", "stats", "--no-stream",
                "--format", "Container: {{.Name}} | CPU: {{.CPUPerc}} | Memory: {{.MemUsage}} ({{.MemPerc}})",
                "--",
                container_name,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
            encoding="utf-8",
            errors="replace",
        )
        stats = (result.stdout or "").strip()
        if not stats:
            return f"No stats found for container '{container_name}'."
        return stats
    except subprocess.CalledProcessError as e:
        err = (e.stderr or e.stdout or str(e)).strip()
        return f"Error executing docker stats for '{container_name}': {err}"
    except Exception as e:
        return f"Failed to retrieve container stats for '{container_name}': {str(e)}"


@mcp.tool()
def execute_container_restart(container_name: str) -> str:
    """Restart an allowed Docker container using `docker restart -- <container_name>`."""
    validation_error = validate_container_name(container_name)
    if validation_error:
        return validation_error

    try:
        result = subprocess.run(
            ["docker", "restart", "--", container_name],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
            encoding="utf-8",
            errors="replace",
        )
        output = (result.stdout or "").strip()
        return f"Container {container_name} restarted successfully.\nOutput: {output}"
    except subprocess.CalledProcessError as e:
        err = (e.stderr or e.stdout or str(e)).strip()
        return f"Failed to restart container {container_name}.\nError: {err}"
    except Exception as e:
        return f"Failed to restart container {container_name}.\nError: {str(e)}"


if __name__ == "__main__":
    mcp.run(transport="stdio", show_banner=False)
