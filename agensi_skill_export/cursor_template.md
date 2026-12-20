# Adding Aegis SRE MCP Server to Cursor

Cursor manages Model Context Protocol (MCP) servers through its graphical settings interface. Follow these steps to register Aegis:

---

## 1. Open Cursor MCP Settings

1. In Cursor, open **Settings**:
   * **macOS:** `Cmd + ,`
   * **Windows/Linux:** `Ctrl + ,`
2. In the settings sidebar, select **Features** > **MCP** (or type `MCP` into the top search bar).

---

## 2. Add New MCP Server

Click the **"+ Add New MCP Server"** button and enter the following values:

| Field | Value to Enter | Notes |
| :--- | :--- | :--- |
| **Name** | `Aegis` | Label displayed in Composer / Chat tools list. |
| **Type** | `command` | Select `command` (stdio subprocess). |
| **Command** | `python /ABSOLUTE/PATH/TO/aegis-orchestrator/src/tools/mcp_server.py` | Replace with the full absolute path on your system. |

> **Tip for Virtual Environments:** If `fastmcp` was installed in a specific virtual environment, point directly to that Python binary:
> * **macOS/Linux:** `/path/to/aegis-orchestrator/.venv/bin/python /path/to/src/tools/mcp_server.py`
> * **Windows:** `C:\path\to\aegis-orchestrator\.venv\Scripts\python.exe C:\path\to\aegis-orchestrator\src\tools\mcp_server.py`

---

## 3. Verify Connection

* Click **Add** or **Save**.
* Cursor will spawn the server. Look for the status indicator:
  * **Green dot (Connected):** Tools are active and ready.
  * You should see 4 tools registered:
    * `get_container_stats`
    * `fetch_container_logs`
    * `get_cpu_metrics`
    * `execute_container_restart`

---

## 4. Test Query in Cursor Composer / Chat

Open the Cursor chat panel (`Cmd + L` or `Ctrl + L`) or Composer (`Cmd + I` or `Ctrl + I`) and type:

```text
Use the Aegis MCP tools to inspect the live CPU and memory stats of container 'target_app'. If it looks stressed, fetch the latest 50 lines of logs and diagnose the root cause.
```
