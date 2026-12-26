![Agent Bridge](docs/images/bridge.svg)

**English** · [繁體中文](README.zh-TW.md)　|　[Windows setup](docs/windows.md) · [MCP tools](docs/tools.md) · [MIT license](LICENSE)

# Agent Bridge

Start a coding task in one MCP client and review the Git diff in another. Agent Bridge runs on Windows, stores the job locally, and asks [Orca](https://orca.dev/download) to launch the agent in the selected workspace.

For example, ask a web assistant to draft a documentation fix. After you approve the task, Orca opens a separate Git worktree. Later, use a desktop client to inspect the change and ask for a revision or approve the merge. **The job moves between clients by ID. Chat history stays in each client.**

**Windows · Python 3.12+ · Release candidate 1.0.0-rc.2**<br>
The tray interface supports English, Traditional Chinese, Japanese and Spanish.

![Windows tray showing five sample jobs, the selected workspace and a worker report](docs/images/tray-en.png)

*The RC2 tray with sample jobs. Your agent list comes from your local Orca installation.*

## Quick start

1. Install [Python for Windows](https://www.python.org/downloads/windows/) with Tcl/Tk. Clone this repository or extract the source ZIP into a normal local folder.
2. Open **Command Prompt** in the folder containing `AgentBridge.cmd` and run both lines.

```bat
py -3 -m venv "%LOCALAPPDATA%\AgentBridge\.venv"
"%LOCALAPPDATA%\AgentBridge\.venv\Scripts\python.exe" -m pip install -r requirements.txt
```

3. Open **`AgentBridge.cmd`** to initialize your settings. The wizard can help you locate or install Orca. Open Orca, sign in to an agent and choose a project. For isolated work, use a Git repository with an initial commit.
4. Open **`start-user.cmd`** and leave its window running. This starts the MCP server. The tray and server run separately.
5. Configure a trusted local MCP client for **Streamable HTTP** at `http://127.0.0.1:18765/mcp`. Copy the token from the tray into the client's **Bearer token** field. Keep it out of prompts and logs.

A hosted client needs a protected HTTPS route to this server. [Remote access and optional Mammouth notifications](docs/windows.md#remote-clients) are separate from local setup.

## Try a handoff

Use a test project and keep tool approvals enabled in your client. The following prompts assume that Orca lists a project called Atlas and an available agent. Substitute your project and agent.

**1 · Plan in the first client**

> List my Orca projects and available agents. For Atlas, draft a task to add a Windows installation example to README.md. Show me the proposed agent and the files it may change. Wait for my approval before dispatching.

**2 · Dispatch once**

> Approved. Use the selected agent's default model. Create an isolated Git worktree for this task. Return the project argument you used and the job ID. Do not merge.

**3 · Review in another authorized client**

> Use project `orca-pilot` and job ID `<job_id>` to fetch the report and diff. Show the exact revision and flag any changes outside README.md. Wait for my decision.

Use the actual project argument and ID from step 2. If the change needs work, send it back to the same worktree. If you approve, merge the revision you inspected and request cleanup separately. [See the exact tool arguments](docs/tools.md).

## How it works

```mermaid
flowchart LR
    A[Web client] <-->|HTTPS via proxy| B[Agent Bridge]
    C[Desktop client] <-->|Local MCP| B
    B <--> D[(Jobs and reports)]
    B <-->|CLI| O[Orca]
    O --> W[Agent in selected workspace]
    O --> G[Agent in Git worktree]
```

| Decision | What happens |
| --- | --- |
| Which agent and model? | Bridge asks Orca what it can start. Omit model and effort for defaults, or choose a combination Orca reports. |
| Where does a job run? | A per-job target takes priority over the conversation choice, then the user default. Changing defaults leaves accepted jobs pinned. |
| Can the agent edit my current files? | Yes, in the default `shared` mode. Choose `worktree` before dispatch to review a separate branch. |
| What happens after a quota limit? | Check the job and available quota information. When eligible, confirm continuation. A quota reset alone does not resume the job. |
| Do I need Mammouth? | No. Reports are available by ID. Notifications to a configured Mammouth conversation are optional. |

## Before you share access

Clients using the same endpoint and token can operate on the same jobs. Give that token only to trusted clients. Keep human approval enabled for dispatch, continuation and review actions. Bridge cannot infer your consent from words in a chat.

RC2 passed a Windows VM check using an existing account to create an Orca worktree after adding Git to the user's PATH. First installation under a brand-new Windows account still needs verification.

[Installation and troubleshooting](docs/windows.md) · [Build and verification](docs/build.md) · [Release notes](docs/release-notes.md)

## License

[MIT](LICENSE) © 2026 Agent Bridge contributors. Orca and the agents are installed separately.
