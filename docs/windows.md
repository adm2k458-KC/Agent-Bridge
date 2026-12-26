[Agent Bridge](../README.md) · [繁體中文安裝指南](../release/README.md)

# Windows setup

## Install

Use a regular Windows account. You need [Python 3.12 or later](https://www.python.org/downloads/windows/) with Tcl/Tk, [Orca Desktop](https://orca.dev/download) and at least one agent that Orca can launch. Install Git for worktrees. The tray supports English, Traditional Chinese, Japanese and Spanish.

If using a release ZIP, compare the output of `Get-FileHash .\AgentBridge-1.0.0-rc.2.zip -Algorithm SHA256` in PowerShell to the companion checksum. Extract into an ordinary local directory without symlinks or junctions. A Git checkout works too.

Open **Command Prompt** in the directory containing `AgentBridge.cmd`. Run the commands below. If the Python launcher is unavailable, replace `py -3` with the path to your Python executable.

```bat
py -3 -m venv "%LOCALAPPDATA%\AgentBridge\.venv"
"%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" -m pip install -r requirements.txt
```

| Entry point | Purpose |
| --- | --- |
| `AgentBridge.cmd` | Tray interface, language, configuration, job reports and setup guidance |
| `start-user.cmd` | MCP service for the current Windows account |

1. Open the tray. Initialize your account settings and use the Orca wizard to locate the CLI or request the official installer. Start Orca Desktop separately.
2. Check agent sign-in inside Orca. Select or create a test project. A normal folder supports shared jobs. An isolated worktree requires a registered Git repository with a commit.
3. Check any existing queue before starting the service. It can process pending jobs at startup. Open `start-user.cmd` and leave it running.

## Connect a local client

| Setting | Value |
| --- | --- |
| Transport | Streamable HTTP |
| URL | `http://127.0.0.1:18765/mcp` unless you changed the port |
| Authentication | Copy the token from the tray to the client's Bearer token field |
| For clients that require a header | `Authorization: Bearer <token>` |

Keep your token in a credential field. Clear the clipboard and clipboard history after use. Never paste a token into a model prompt, a public issue, a screenshot or source control. The current Windows account protects the stored token using DPAPI. Every client holding that token can access the same jobs.

**First check:** ask the client to call `list_orca_projects` and `list_orca_agents` with no dispatch. Check the project and available agents before trying [a worktree job](tools.md).

## Git discovery

If Bridge finds Git but Orca reports `git ENOENT`, check the environment inherited by Orca Desktop. A Git override inside Bridge does not change a running Orca process.

For a per-user installation, verify the checksum of the appropriate [official MinGit ZIP](https://github.com/git-for-windows/git/releases/latest). Extract the complete archive to an **empty** `%LOCALAPPDATA%\Programs\Git` so that `cmd\git.exe` exists there. Never overwrite another installation.

In Git Help, recheck Git. For the verified standard user location, you can choose **Add to user PATH**. Confirm the directory. This appends the directory for the current Windows user and affects future applications. Earlier entries retain priority. Fully quit Orca from the notification area and open the desktop shortcut again. If necessary, save work and sign out of Windows, then sign in. Check the worktree list before retrying an interrupted creation.

To undo the addition, remove only the newly appended Git cmd directory from your **user** Path in Windows environment variables. Leave pre-existing entries intact.

## Remote clients

A hosted client cannot connect to your PC through its own loopback address. Provide a protected HTTPS proxy or tunnel that can reach the local service. Preserve Bearer authentication, use an allowed loopback Host and validate allowed origins at the proxy before forwarding them. Keep the service bound to loopback. Do not publish the local port directly or disable origin checks.

**Optional Mammouth notifications.** Pulling by ID works without a browser. To enable notifications, install the optional dependencies in the same environment.

```bat
"%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" -m pip install -r requirements-browser.txt
```

Configure a dedicated Google Chrome profile, sign in to Mammouth and configure the conversation and connector in the tray. Enable delivery and restart the service. Dispatch from that conversation with `delivery_mode="mammouth_origin_chat"`. If the session expires or the chat disappears, check the original job by ID. Avoid sharing a personal browser profile with the delivery process.

## Recovery and shutdown

- **No response** — Check the server window and the configured port. The tray can be open while the service is stopped. Run `AgentBridge.cmd --snapshot-json` locally for diagnostics. Inspect the output for private data before sharing it.
- **Authentication failed** — Confirm that the URL and credential belong to the same account. If a token was exposed, stop the service and rotate it with the command below. Restart and reconnect only trusted clients.
- **Unknown job state** — Check the job ID and its workspace in Orca before trying again. Stopping Bridge does not guarantee that Orca workers stop.
- **Stop** — Review active jobs, pending approvals and undelivered reports. Press Ctrl+C in the service window and exit the tray separately. Disable any dedicated external route you no longer use.
- **Remove** — Back up the state you need first. Removing the program folder leaves personal settings, credentials and jobs in `%LOCALAPPDATA%\AgentBridge`. Keep shared Git, Orca and your projects intact.

Token rotation from the program directory, only when needed:

```bat
"%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" -B -P user_config.py ensure-token --config "%LOCALAPPDATA%\AgentBridge\user-config.json" --rotate
```
