# IDM MCP

A local **Model Context Protocol (MCP) server** that lets Claude Code hand downloads to **Internet Download Manager (IDM)** on Windows, return immediately, and verify completion in the background.

**Version 2.** This is an MCP server, not a Claude skill. It is an independent project, unaffiliated with IDM, Tonec, or Anthropic. IDM is not included.

## What it does

- Starts direct HTTP/HTTPS downloads through IDM's COM API (no confirmation prompt, no mouse or clicks).
- **No IDM? It tells you** ("This PC doesn't have IDM installed...") and uses curl instead.
- **Live progress:** percent, downloaded/total, speed, time left, seconds since the last new byte, and a one-line plain summary.
- **Stuck detection:** no new bytes for `stall_seconds` (default 60) counts as stalled. It retries automatically (default 3 times), then switches from IDM to curl, then reports a clear failure.
- `retry_download` (resume or `fresh_start`, optionally on the other engine) and `cancel_download`.
- Verifies IDM completed status, byte counts, final size, exclusive-open availability, and optionally a published SHA-256.
- The background waiter prints progress every 30 s and exits on complete, failed or cancelled, or with `STUCK:` if the observer itself dies.

## Requirements

Windows, Python **3.11+**, an installed and usable copy of **Internet Download Manager**, and **Claude Code** for the installer below. You need your own IDM installation/license. Other local stdio MCP clients can use the server, but their notification behavior differs.

## Install with Claude Code

You can send Claude this repository link and say:

> Install IDM MCP from https://github.com/hushgazer/idm-mcp on this Windows computer. Read the README, check the prerequisites, and register the local MCP. Do not start a download during installation.

Or clone the repository and run its PowerShell installer:

```powershell
git clone https://github.com/hushgazer/idm-mcp.git
cd idm-mcp
.\install.ps1
```

The installer creates a local virtual environment and registers the user-scoped `idm` server in Claude Code. It does not import the author's settings or start any downloads. If the current Claude session does not discover the new tools, reconnect its MCP servers or start a new session.

For another MCP client, configure stdio with the absolute path to `.venv\Scripts\python.exe` as the command and the absolute path to `server.py` as its sole argument. Keep the cloned folder in place.

## Tools

| Tool | Purpose |
| --- | --- |
| `check_idm` | Is IDM installed? Version, path, and whether curl fallback exists. |
| `start_download` | URL, absolute new destination, optional `expected_bytes`, `expected_sha256`, `engine_choice` (auto/idm/curl), `stall_seconds`, `max_retries`, `allow_curl_fallback`. Returns immediately. |
| `check_status` | Percent, speed, ETA, stall flag, retries, recent events, plain summary, observer health. |
| `retry_download` | Restart a failed, cancelled or frozen task; resume or fresh start; same or other engine. |
| `cancel_download` | Stop a task (curl stops at once; for IDM the entry itself must be stopped in IDM). |
| `verify_completion` | Recheck a finished file. |
| `list_downloads` | Up to 100 tasks with summaries (`active_only` option). URLs are never shown. |
| `clean_up` | Remove old finished task records (never touches downloaded files). |

Example request to Claude:

> Download this direct file link with IDM MCP to my Downloads folder. Use the published size and SHA-256 if available, keep the chat responsive, and tell me when verification finishes.

## Completion notifications: read this

The observer records completion independently of the MCP connection. **MCP alone does not wake a disconnected assistant.** `start_download` returns a `notification_command` array. In Claude Code, launch that command **once** through its Bash tool with **`run_in_background: true`**. The waiter exits on verified completion or failure, letting Claude Code send its normal background-task notification. The server instructions tell Claude to do this.

Do not run the waiter in a foreground tool call or replace the background parameter with shell `&`. Other MCP clients need their own background notification mechanism. Completion detection checks once per second; checksum verification can add time. It does not claim an instantaneous network callback.

## Limits and honest failure behavior

- Completion uses an **undocumented IDM registry layout**. Completed status `3` was checked against real completed downloads on IDM 6.43 build 18. Other versions need testing. Unknown status or missing/ambiguous identity does not count as completion.
- Flags request silent operation, but this cannot guarantee every website or IDM configuration works without prompts. If IDM renames the destination, asks for authentication, or cannot accept a link, the MCP does not click through or guess success.
- Pausing or stopping an entry inside IDM, queue-wide controls, browser login/cookies and custom headers are not implemented. Closing this server does not stop IDM. Use IDM itself to manage existing transfers.
- Exact-URL duplicate checks do not recognize different signed links to the same content. Simultaneous external IDM submissions can still cause ambiguity. Do not run multiple copies of the same download.
- IDM's own progress and "download complete" windows are IDM options (Options > Downloads); this MCP does not change IDM settings.
- Small real transfers and completion verification have passed locally. Full large-file completion still needs independent validation.

## Configuration and privacy

IDM is discovered under the standard Program Files locations. Set `IDM_EXE` for a custom installation; its `idmantypeinfo.tlb` must be alongside the executable.

State is local to the installing account under `%LOCALAPPDATA%\idm-mcp\state`. Override with `IDM_MCP_STATE` if needed. The MCP stores local destination paths and a hash of the URL. A temporary request file contains the URL until the COM call finishes; IDM itself retains its normal history and logs. Treat signed links and the local state directory as private. No analytics, hosted service or network listener is included. Downloads naturally connect to the supplied source through IDM.

The repository contains source code and synthetic tests only: no download history, model files, credentials, author machine paths or personal configuration.

## Development

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The automated tests use synthetic data and mocks; they do not start IDM or download files. Windows CI runs them on pushes and pull requests. Real IDM integration tests are separate from these checks.

## Uninstall

```powershell
claude mcp remove idm --scope user
```

This removes the Claude registration. Existing IDM transfers and detached observers are not cancelled by uninstalling.

## License

MIT for this project's source code. IDM and other dependencies retain their respective licenses.

IDM's documented COM interface: https://www.internetdownloadmanager.com/support/idm_api.html
