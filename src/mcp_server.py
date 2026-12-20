"""MCP Server Entrypoint exposing infrastructure diagnostics and remediation tools."""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tools.mcp_server import mcp, fetch_container_logs, get_container_stats, execute_container_restart, get_cpu_metrics

if __name__ == "__main__":
    mcp.run(transport="stdio", show_banner=False)

