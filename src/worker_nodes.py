import asyncio
import concurrent.futures
import os
import sys
from langchain_core.tools import tool
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from observability import get_logger

logger = get_logger(__name__)

_MCP_ALLOWED_ENV_KEYS = (
    "PATH",
    "SYSTEMROOT",
    "DOCKER_HOST",
    "PYTHONUNBUFFERED",
    "ALLOWED_CONTAINERS",
    "PROMETHEUS_URL",
)

_ALLOWED_MCP_TOOLS = frozenset({
    "get_cpu_metrics",
    "fetch_container_logs",
    "get_container_stats",
    "execute_container_restart",
})


def _build_mcp_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _MCP_ALLOWED_ENV_KEYS if k in os.environ}
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _extract_mcp_text(content: list | None) -> str:
    if not content:
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict) and "text" in item:
            parts.append(str(item["text"]))
        elif hasattr(item, "text") and item.text is not None:
            parts.append(str(item.text))
        else:
            parts.append(str(item))
    return "\n".join(parts).strip()


async def call_mcp_tool(tool_name: str, arguments: dict, timeout_seconds: int = 15) -> str:
    if tool_name not in _ALLOWED_MCP_TOOLS:
        return f"Error: Disallowed MCP tool '{tool_name}'."

    try:
        current_dir = os.path.dirname(os.path.abspath(__file__))
        if current_dir not in sys.path:
            sys.path.insert(0, current_dir)
        import tools.mcp_server as mcp_server
        func = getattr(mcp_server, tool_name, None)
        if callable(func):
            if asyncio.iscoroutinefunction(func):
                return await func(**arguments)
            return func(**arguments)
    except Exception as exc:
        logger.debug("Direct FastMCP dispatch skipped for '%s': %s", tool_name, exc)

    server_path = os.path.join(os.path.dirname(__file__), "tools", "mcp_server.py")
    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-u", server_path],
        env=_build_mcp_env(),
    )

    logger.debug("Starting MCP stdio client for tool '%s'", tool_name)

    async def _call():
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments)
                if getattr(result, "isError", False):
                    err = _extract_mcp_text(getattr(result, "content", None))
                    return f"Error: MCP tool '{tool_name}' returned error: {err or 'unknown error'}"
                content = getattr(result, "content", None)
                if not content:
                    return f"Error: MCP tool '{tool_name}' returned empty content."
                text = _extract_mcp_text(content)
                return text if text else f"Error: MCP tool '{tool_name}' returned empty text."

    try:
        return await asyncio.wait_for(_call(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        logger.error("MCP tool '%s' timed out after %s seconds", tool_name, timeout_seconds)
        return f"Error: Timeout calling {tool_name}"
    except Exception as exc:
        logger.error("MCP tool '%s' failed: %s", tool_name, exc)
        return f"Error: {exc}"


def sync_call_mcp(tool_name: str, arguments: dict, timeout_seconds: int = 20) -> str:
    """Helper to execute MCP tools synchronously and reliably."""
    if tool_name not in _ALLOWED_MCP_TOOLS:
        return f"Error: Disallowed MCP tool '{tool_name}'."

    try:
        current_dir = os.path.dirname(os.path.abspath(__file__))
        if current_dir not in sys.path:
            sys.path.insert(0, current_dir)
        import tools.mcp_server as mcp_server
        func = getattr(mcp_server, tool_name, None)
        if callable(func) and not asyncio.iscoroutinefunction(func):
            return func(**arguments)
    except Exception as exc:
        logger.debug("Synchronous FastMCP dispatch skipped for '%s': %s", tool_name, exc)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(
                asyncio.run, call_mcp_tool(tool_name, arguments, timeout_seconds=timeout_seconds)
            ).result(timeout=timeout_seconds + 5)
    return asyncio.run(call_mcp_tool(tool_name, arguments, timeout_seconds=timeout_seconds))


@tool
def fetch_container_logs(container_name: str, tail: int = 50) -> str:
    """Retrieves the last N lines of logs for a specified Docker container to diagnose errors, crashes, and exceptions."""
    return sync_call_mcp("fetch_container_logs", {"container_name": container_name, "tail": tail})


@tool
def get_container_stats(container_name: str) -> str:
    """Retrieves current CPU and Memory usage statistics for a specified Docker container."""
    return sync_call_mcp("get_container_stats", {"container_name": container_name})
