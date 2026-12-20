# Aegis MCP Server: Setup & Integration Guide

Thank you for downloading the **Aegis SRE Agent Skill** from Agensi.io! This package enables AI coding assistants (like Cursor, Claude Desktop, and LangGraph agents) to directly inspect Docker container telemetry, analyze logs, and execute auto-remediations via the Model Context Protocol (MCP).

---

## 1. Prerequisites

Before setting up the MCP server, ensure your machine meets the following requirements:

* **Python:** Python 3.10 or newer installed (`python --version` or `python3 --version`).
* **Docker:** Docker Desktop or Docker Engine installed and running:
  * Verify by running:
    ```bash
    docker ps
    ```
  * Ensure your user has permissions to run Docker commands without `sudo` (on Linux, add your user to the `docker` group: `sudo usermod -aG docker $USER`).
* **AI Client:** Either [Claude Desktop](https://claude.ai/download) or [Cursor IDE](https://www.cursor.com/).

---

## 2. Installation

1. Open your terminal and navigate to the project directory:
   ```bash
   cd aegis-orchestrator
   ```

2. Install the lightweight FastMCP runtime and required dependencies:
   ```bash
   pip install fastmcp
   ```

   *(Optional)* If you are running in a dedicated virtual environment:
   ```bash
   python -m venv .venv
   # Windows:
   .venv\Scripts\activate
   # Linux/macOS:
   source .venv/bin/activate

   pip install fastmcp
   ```

---

## 3. Verifying the Server Locally

The MCP server runs over standard I/O (`stdio`), which allows AI clients like Claude Desktop and Cursor to spawn it as a background sub-process.

To verify that the script executes cleanly without syntax or import errors:
```bash
python src/tools/mcp_server.py
```
*(The server will start silently and await JSON-RPC input over stdin. Press `Ctrl+C` to stop).*

---

## 4. Connecting to Your AI Client

### Option A: Claude Desktop
1. Open your Claude Desktop configuration file:
   * **macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
   * **Windows:** `%APPDATA%\Claude\claude_desktop_config.json`
   * **Linux:** `~/.config/Claude/claude_desktop_config.json`
2. Add the server entry under `mcpServers`. You can copy the exact configuration from `claude_template.json` included in this folder:
   ```json
   {
     "mcpServers": {
       "aegis-sre": {
         "command": "python",
         "args": [
           "/ABSOLUTE/PATH/TO/src/tools/mcp_server.py"
         ],
         "env": {
           "PYTHONUNBUFFERED": "1"
         }
       }
     }
   }
   ```
3. Restart Claude Desktop. You will see a hammer icon indicating that the Aegis diagnostic tools are connected.

### Option B: Cursor IDE
1. Open Cursor and navigate to **Settings** (`Ctrl+,` or `Cmd+,`).
2. Go to **Features** > **MCP** (or search for "MCP" in settings).
3. Click **+ Add New MCP Server**.
4. Fill in the details:
   * **Name:** `Aegis`
   * **Type:** `command`
   * **Command:** `python /ABSOLUTE/PATH/TO/src/tools/mcp_server.py`
5. Click **Add**. Cursor will start the server and display a green indicator dot.
*(For step-by-step UI screenshots and prompts, refer to `cursor_template.md`).*

---

## 5. Trying It Out

Once connected, ask your AI assistant:
* *"Check the live CPU and memory stats for container `my-web-app`."*
* *"Fetch the last 50 lines of logs for `database-service` and tell me if there are any connection timeouts."*
* *"Diagnose why container `api-gateway` is throwing 500 errors and propose a fix."*

The agent will automatically invoke `get_container_stats`, `fetch_container_logs`, or `execute_container_restart` to resolve the issue!

---

## 6. Troubleshooting

| Issue | Cause | Solution |
| :--- | :--- | :--- |
| `docker: command not found` | Docker CLI is not in system `PATH`. | Ensure Docker is installed and accessible from terminal. |
| `Cannot connect to the Docker daemon` | Docker Desktop is closed or daemon is stopped. | Start Docker Desktop or run `sudo systemctl start docker`. |
| MCP tool times out | Python output buffering on stdio pipe. | Ensure `PYTHONUNBUFFERED=1` is passed in the client configuration environment. |
| ModuleNotFoundError: No module named 'fastmcp' | `fastmcp` installed in a different Python environment. | Provide the absolute path to your virtual environment's Python executable (e.g., `/path/to/.venv/bin/python` or `C:\path\to\.venv\Scripts\python.exe`). |

---

## About the Author
Created by **Vijit Vishnoi**, an engineering student at IIIT Ranchi currently seeking AI/Backend Engineering internships or jobs. 

* **GitHub Profile:** [github.com/vijit-vishnoi](https://github.com/vijit-vishnoi)
* **Aegis Orchestrator Open Source Repository:** [Aegis Orchestrator on GitHub](https://github.com/vijit-vishnoi/aegis-orchestrator)
* **LinkedIn:** [linkedin.com/in/vijit-vishnoi](https://www.linkedin.com/in/vijit-vishnoi/)

If you find this skill useful, consider dropping a star on the open-source repository!
