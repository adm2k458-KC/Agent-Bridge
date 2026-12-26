"""Per-user Windows startup configuration, external state root, DPAPI credentials,
Orca CLI discovery/manual selection, safe legacy state migration, and actionable diagnostics.

Checklist Item 5 contract:
- Stores per-user configuration, CurrentUser DPAPI credentials (`bearer.dpapi`), and writable
  operational state (`fixed-text/`, `browser-delivery/`, `jobs.sqlite3`) outside any read-only
  program tree (default `%LOCALAPPDATA%\\AgentBridge`, or any user-selected local non-reparse path).
- Preserves existing in-tree deployments and historical receipts untouched; provides safe,
  copy-only migration from an existing idle install via SQLite's online backup API.
- Auto-discovers local `orca.exe` safely (`ORCA_CLI_COMMAND`, `%LOCALAPPDATA%\\Programs\\orca`,
  `%ProgramFiles%\\orca`, safe `PATH`) while supporting explicit manual `orca.exe` path selection.
- Allows users to complete setup and launch before picking a project (`allow_unselected_project=True`).
- Surfaces actionable diagnostics for read-only program trees, per-user DPAPI credential errors,
  missing/unrunning Orca, disappeared/moved workspaces, and agent CLIs waiting on interactive login.
"""

from __future__ import annotations

import argparse
import base64
import codecs
from contextlib import closing, contextmanager, suppress
import ctypes
import ctypes.wintypes as wt
from dataclasses import dataclass
from datetime import UTC, datetime
import errno
import hashlib
import importlib.util
import json
import locale
import os
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import stat
import string
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Literal, Mapping, Sequence
import urllib.error
import urllib.request
import webbrowser

_RUNTIME_ROOT = Path(__file__).resolve().parent

SERVER_REQUIRED_MODULES: tuple[str, ...] = (
    "mcp",
    "anyio",
    "httpx2",
    "pydantic",
    "starlette",
    "typing_extensions",
    "uvicorn",
)


def check_server_runtime_prereqs(modules: Sequence[str] = SERVER_REQUIRED_MODULES) -> int:
    """Verify Python 3.12+ and required core server modules before importing third-party dependencies."""
    if sys.version_info < (3, 12):
        return 3
    missing = [name for name in modules if importlib.util.find_spec(name) is None]
    if missing:
        print(" ".join(missing), file=sys.stderr)
        return 4
    return 0


if __name__ == "__main__" and len(sys.argv) > 1:
    if sys.argv[1] == "check-server-prereqs":
        sys.exit(check_server_runtime_prereqs(sys.argv[2:] or SERVER_REQUIRED_MODULES))
    if sys.argv[1] == "launch-server":
        _early_prereq_rc = check_server_runtime_prereqs()
        if _early_prereq_rc != 0:
            sys.exit(23 if _early_prereq_rc == 3 else 24)


def _load_local_sibling(module_name: str):
    existing = sys.modules.get(module_name)
    existing_file = getattr(existing, "__file__", None) if existing is not None else None
    if existing is not None and existing_file and Path(existing_file).resolve().parent == _RUNTIME_ROOT:
        return existing
    candidate = _RUNTIME_ROOT / f"{module_name}.py"
    if not candidate.is_file() or candidate.is_symlink():
        raise ModuleNotFoundError(
            f"No module named '{module_name}' in runtime directory '{_RUNTIME_ROOT}'",
            name=module_name,
        )
    spec = importlib.util.spec_from_file_location(module_name, candidate)
    if spec is None or spec.loader is None:
        raise ModuleNotFoundError(f"Could not load '{module_name}' from '{candidate}'", name=module_name)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return mod


_receipt_mod = _load_local_sibling("result_receipt")
PROJECT_PATTERN: str = _receipt_mod.PROJECT_PATTERN
unique_object = _receipt_mod.unique_object

USER_CONFIG_SCHEMA_VERSION = 1
MAX_USER_CONFIG_BYTES = 32768
MAX_DPAPI_FILE_BYTES = 32768
DEFAULT_USER_APP_DIR_NAME = "AgentBridge"
DEFAULT_USER_PORT = 18765
DEFAULT_CONNECTOR_PROJECT = "orca-pilot"
DEFAULT_MAMMOUTH_CONNECTOR = "Agent Bridge"
MAX_DELIVERY_CONFIG_BYTES = 8192
MAMMOUTH_CHAT_URL_RE = re.compile(r"^https://mammouth\.ai/app/a/[A-Za-z0-9_-]+/c/[0-9]+$")
DELIVERY_REQUIRED_MODULES = ("automatic_delivery", "browser_delivery", "completion_outbox")
BEARER_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{32,256}$")
HEX32_JOB_DIR_RE = re.compile(r"^[a-f0-9]{32}$")
CRYPTPROTECT_UI_FORBIDDEN = 0x1

# Verified official upstream Orca Windows install source (stablyai/orca, signed by SignPath Foundation).
OFFICIAL_ORCA_PUBLISHER = "stablyai"
OFFICIAL_ORCA_SIGNING_PUBLISHER = "SignPath Foundation"
OFFICIAL_ORCA_DOWNLOAD_PAGE_URL = "https://orca.dev/download"
OFFICIAL_ORCA_RELEASES_URL = "https://github.com/stablyai/orca/releases/latest"
OFFICIAL_ORCA_WIN_X64_FILENAME = "orca-windows-setup.exe"
OFFICIAL_ORCA_WIN_X64_INSTALLER_URL = (
    "https://github.com/stablyai/orca/releases/latest/download/orca-windows-setup.exe"
)
OFFICIAL_ORCA_WIN_X64_MANIFEST_URL = (
    "https://github.com/stablyai/orca/releases/latest/download/latest.yml"
)
OFFICIAL_ORCA_WIN_ARM64_FILENAME = "orca-windows-setup-arm64.exe"
OFFICIAL_ORCA_WIN_ARM64_INSTALLER_URL = (
    "https://github.com/stablyai/orca/releases/latest/download/orca-windows-setup-arm64.exe"
)
OFFICIAL_ORCA_WIN_ARM64_MANIFEST_URL = (
    "https://github.com/stablyai/orca/releases/latest/download/latest-arm64.yml"
)
ALLOWED_OFFICIAL_ORCA_WEB_URLS = frozenset({
    OFFICIAL_ORCA_DOWNLOAD_PAGE_URL,
    OFFICIAL_ORCA_RELEASES_URL,
})
ALLOWED_OFFICIAL_ORCA_DOWNLOAD_URLS = frozenset({
    OFFICIAL_ORCA_WIN_X64_INSTALLER_URL,
    OFFICIAL_ORCA_WIN_X64_MANIFEST_URL,
    OFFICIAL_ORCA_WIN_ARM64_INSTALLER_URL,
    OFFICIAL_ORCA_WIN_ARM64_MANIFEST_URL,
})
OFFICIAL_GIT_DOWNLOAD_PAGE_URL = "https://github.com/git-for-windows/git/releases/latest"
ALLOWED_OFFICIAL_GIT_WEB_URLS = frozenset({
    OFFICIAL_GIT_DOWNLOAD_PAGE_URL,
})
FORBIDDEN_INSTALLER_SILENT_FLAGS = frozenset({
    "/s",
    "/silent",
    "/verysilent",
    "/q",
    "/qn",
    "/qb",
    "/quiet",
    "/passive",
    "-s",
    "-q",
    "--silent",
    "--quiet",
    "--unattended",
})
MAX_ORCA_INSTALLER_BYTES = 600 * 1024 * 1024  # 600 MiB safety ceiling

# Read-only Orca local runtime status probe & bounded startup/redetection retry budgets.
# Normal status checks are single-shot (`retry_transient=False`) and cheap; bounded retry/backoff
# applies only during explicit startup/redetection and only for transient read-only status states.
OrcaReadinessCategory = Literal[
    "missing_cli",
    "not_running",
    "starting",
    "timeout",
    "unreachable",
    "access_denied",
    "invalid_response",
    "ready",
    "not_probed",
]
DEFAULT_ORCA_STATUS_TIMEOUT_SECONDS: float = 8.0
TRAY_ORCA_STATUS_TIMEOUT_SECONDS: float = 5.0
ORCA_REDETECTION_INITIAL_TIMEOUT_SECONDS: float = 10.0
ORCA_REDETECTION_RETRY_TIMEOUT_SECONDS: float = 15.0
ORCA_REDETECTION_DEADLINE_SECONDS: float = 35.0
ORCA_REDETECTION_MAX_ATTEMPTS: int = 5
ORCA_REDETECTION_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)
ORCA_REDETECTION_MIN_ATTEMPT_BUDGET_SECONDS: float = 1.0
_SCRUBBED_ORCA_PROBE_ENV_KEYS: frozenset[str] = frozenset({
    "ORCA_MCP_BEARER_TOKEN",
    "PYTHONPATH",
    "ORCA_PAIRING_CODE",
    "ORCA_REMOTE_PAIRING",
    "ORCA_ENVIRONMENT",
    "ORCA_AGENT_SESSION_ID",
    "ORCA_AGENT_SESSION_SPAWN_TOKEN",
    "ORCA_TERMINAL_HANDLE",
    "ORCA_STRUCTURED_SESSION",
})

# ---------------------------------------------------------------------------
# Windows UI Localization (en, zh-TW, ja, es)
# ---------------------------------------------------------------------------
# Single per-user setting (`ui_language` in `user-config.json`: "auto" | "en" | "zh-TW" | "ja" | "es").
# Default is "auto" (follows Windows UI language with English fallback).
# Machine-readable MCP keys, IDs, diagnostic codes, CLI JSON fields, paths, URLs, and model/provider
# output are strictly preserved verbatim and never translated.

UiLanguageCode = Literal["en", "zh-TW", "ja", "es"]
UiLanguageSetting = Literal["auto", "en", "zh-TW", "ja", "es"]

SUPPORTED_UI_LANGUAGES: tuple[UiLanguageCode, ...] = ("en", "zh-TW", "ja", "es")
UI_LANGUAGE_SETTING_VALUES: tuple[UiLanguageSetting, ...] = ("auto", "en", "zh-TW", "ja", "es")
DEFAULT_UI_LANGUAGE: UiLanguageCode = "en"

UI_LANGUAGE_DISPLAY_NAMES: dict[UiLanguageCode, str] = {
    "en": "English",
    "zh-TW": "繁體中文 (zh-TW)",
    "ja": "日本語",
    "es": "Español",
}

UI_CATALOGS: dict[UiLanguageCode, dict[str, str]] = {
    "en": {
        # --- Preceding Orca Setup & Recovery Flow ---
        "orca.setup.window_title": "Agent Bridge — Orca First-Time Setup & Detection",
        "orca.setup.header_missing": "Orca is required to run coding agent work orders",
        "orca.setup.header_disappeared": "Orca was not found at its previous location",
        "orca.setup.header_ready": "Orca CLI is installed and configured",
        "orca.setup.language_label": "Language:",
        "orca.setup.intro": (
            "Agent Bridge dispatches local coding agents through Orca. No installer or browser action runs "
            "without your confirmation, and installation always runs interactively as your standard Windows user."
        ),
        "orca.setup.source_box_title": "Verified Official Orca Windows Source",
        "orca.setup.source_summary": (
            "Publisher: {publisher} (code signing: {signing_publisher})\n"
            "Official Download Page: {download_page_url}\n"
            "Official Windows Installer ({architecture}): {installer_url}"
        ),
        "orca.setup.consent_title": "Confirm Official Orca Installer Download",
        "orca.setup.consent_prompt": (
            "Download the official Orca Windows installer ({installer_filename}) from:\n"
            "{installer_url}\n\n"
            "Agent Bridge will verify its SHA-512 checksum against {manifest_url} and open the interactive "
            "Windows installer without silent flags or administrator elevation. Continue?"
        ),
        "orca.setup.status_box_title": "Current Detection & Readiness Status",
        "orca.setup.status_already_installed": "Orca detected ({mode}): {path} | Runtime: {runtime_status}",
        "orca.setup.status_not_running": (
            "Orca is installed at {path}, but its local runtime is not running yet. "
            "Start Orca for this Windows user, then click Retry Discovery."
        ),
        "orca.setup.status_starting": (
            "Orca at {path} is starting or restarting and its local CLI runtime is not ready yet. "
            "Wait for startup to finish, then click Retry Discovery (do not launch a duplicate instance)."
        ),
        "orca.setup.status_timeout": (
            "Timed out waiting for 'orca status' from {path}. Orca may still be initializing under system load; "
            "wait a moment and click Retry Discovery."
        ),
        "orca.setup.status_unreachable": (
            "Orca CLI is present at {path}, but its local runtime could not be reached ({runtime_status}). "
            "Ensure Orca is open for this Windows user, or reopen Orca if it stopped responding, then click Retry Discovery."
        ),
        "orca.setup.status_access_denied": (
            "Access to the local Orca runtime via {path} was denied ({runtime_status}). "
            "Run Agent Bridge as the same standard non-elevated Windows user that owns Orca (do not auto-restart or elevate Orca)."
        ),
        "orca.setup.status_invalid_response": (
            "The executable at {path} did not return a valid Orca CLI status response ({runtime_status}). "
            "Verify that resources\\bin\\orca.exe from an official Orca installation is selected."
        ),
        "orca.setup.status_probing": (
            "Checking local Orca CLI and runtime readiness (retrying briefly if Orca is still starting)..."
        ),
        "orca.setup.status_absent": (
            "Orca CLI (orca.exe) was not detected on this Windows account. "
            "Install Orca from the official source below or select an existing orca.exe path."
        ),
        "orca.setup.status_disappeared": (
            "Orca is no longer present at '{path}'. Reinstall Orca, click Retry Discovery if it moved to a "
            "standard/registered location, or select its new orca.exe path manually."
        ),
        "orca.setup.status_invalid_path": "Configured Orca path is invalid: {error}",
        "orca.setup.status_downloading": "Downloading and verifying official Orca installer from GitHub Releases...",
        "orca.setup.status_installer_launched": (
            "Official Orca installer opened interactively. Complete setup in the Orca installer window, "
            "then click Retry Discovery."
        ),
        "orca.setup.status_installer_finished_retry": (
            "Installer closed without a detected orca.exe yet (exit code {exit_code}). "
            "If you chose a custom folder, browse to orca.exe below, or click Retry Discovery."
        ),
        "orca.setup.status_browser_opened": (
            "Opened official download page ({url}). After running the official Orca installer, click Retry Discovery."
        ),
        "orca.setup.status_offline_failed": (
            "Could not download the official Orca installer ({error}). Check your network connection, open "
            "{download_page_url} when online, or browse to a locally available orca.exe, then click Retry Discovery."
        ),
        "orca.setup.status_integrity_failed": (
            "Downloaded file did not match the official SHA-512 manifest and was deleted without running ({error}). "
            "Retry or download directly from {download_page_url}."
        ),
        "orca.setup.status_setup_error": (
            "Could not prepare or run Orca setup ({error}). Fix the local path or permissions and retry download, "
            "open {download_page_url} in your browser, or browse to an existing orca.exe, then click Retry Discovery."
        ),
        "orca.setup.status_retry_succeeded": "Orca discovered at {path} (runtime: {runtime_status}).",
        "orca.setup.status_still_missing": (
            "Orca CLI (orca.exe) was still not found in standard or registered Windows locations. "
            "Finish the Orca installer or select a manual orca.exe path."
        ),
        "orca.setup.status_manual_saved": "Saved manual Orca CLI path: {path} (runtime: {runtime_status}).",
        "orca.setup.status_canceled": "Orca setup was canceled. You can retry discovery or configure Orca on any later run.",
        "orca.setup.status_orca_launching": "Requested 'orca open' to start Orca desktop; click Retry Discovery once open.",
        "orca.setup.status_orca_post_launch_probing": (
            "Requested 'orca open' to start Orca desktop; verifying local runtime readiness automatically..."
        ),
        "orca.setup.manual_box_title": "Installed in a Different Folder? Select Manual orca.exe Path",
        "orca.setup.manual_label": "orca.exe Path:",
        "orca.setup.file_dialog_title": "Select Local Orca CLI Executable (orca.exe)",
        "orca.setup.file_filter_exe": "Orca CLI Executable",
        "orca.setup.file_filter_all": "All Files",
        "orca.setup.btn_download_installer": "Download & Open Official Installer...",
        "orca.setup.btn_open_download_page": "Open Official Download Page",
        "orca.setup.btn_open_releases_page": "All Builds (GitHub Releases)",
        "orca.setup.btn_retry_discovery": "Retry Discovery Now",
        "orca.setup.btn_browse_manual": "Browse...",
        "orca.setup.btn_use_manual": "Use Manual Path",
        "orca.setup.btn_start_orca": "Start Orca",
        "orca.setup.btn_done": "Done / Continue",
        "orca.setup.btn_cancel": "Cancel / Finish Later",
        "orca.setup.console_choose_action": "Choose an action:",
        "orca.setup.console_interactive_note": "(interactive, non-silent)",
        "orca.setup.console_selection_prompt": "Selection [1-5]: ",
        "orca.setup.console_confirm_download": "Confirm downloading official {installer_filename} and launching interactively? [y/N]: ",
        "orca.setup.console_manual_prompt": "Enter full local path to orca.exe: ",
        "orca.setup.empty_path_error": "empty path",
        "orca.setup.launch_failed_error": "launch failed",
        "orca.recovery.box_title": "Setup & Orca Recovery Required",
        "orca.recovery.banner_uninitialized": (
            "Per-user setup is not initialized yet (or had a configuration error). Initialize per-user state "
            "and configure Orca below."
        ),
        "orca.recovery.banner_missing": (
            "Orca CLI (orca.exe) is not installed or not discovered yet. Use Guided Orca Setup, open the "
            "official download page ({url}), retry discovery after installing, or browse to orca.exe."
        ),
        "orca.recovery.banner_disappeared": (
            "Orca disappeared from '{path}'. Reinstall from the official source ({url}), click Retry Discovery, "
            "or browse to its relocated orca.exe path."
        ),
        "orca.recovery.banner_config_error": (
            "Startup configuration requires attention ({error}). Re-initialize per-user setup or select a valid "
            "orca.exe path below."
        ),
        "orca.recovery.banner_not_running": (
            "Orca is installed at '{path}', but its local runtime is not running. "
            "Start Orca for this Windows user (or open Guided Orca Setup), then click Retry Discovery Now."
        ),
        "orca.recovery.banner_starting": (
            "Orca at '{path}' is currently starting or restarting. "
            "Wait a few seconds for the local runtime to finish initializing, then click Retry Discovery Now."
        ),
        "orca.recovery.banner_timeout": (
            "Orca status probe timed out for '{path}'. "
            "Wait briefly if Orca is still loading under system load, then click Retry Discovery Now."
        ),
        "orca.recovery.banner_unreachable": (
            "Local Orca runtime is unreachable via '{path}' ({runtime_status}). "
            "Ensure Orca is open for this Windows user, then click Retry Discovery Now."
        ),
        "orca.recovery.banner_access_denied": (
            "Access to local Orca runtime via '{path}' was denied ({runtime_status}). "
            "Run as the same standard non-elevated Windows user and check account or sandbox permissions."
        ),
        "orca.recovery.banner_invalid_response": (
            "Configured Orca executable '{path}' returned an invalid status response ({runtime_status}). "
            "Select resources\\bin\\orca.exe from an official Orca installation."
        ),
        "orca.recovery.btn_init_config": "Initialize Per-User Config",
        "orca.recovery.btn_guided_setup": "Guided Orca Setup...",
        "mcp.auth.btn_copy_url": "Copy MCP Endpoint URL",
        "mcp.auth.btn_copy_token": "Copy Bearer Token to Clipboard",
        "mcp.auth.copied_url": "Copied MCP URL to clipboard: {url}",
        "mcp.auth.copied_token": (
            "Copied current Windows user's DPAPI bearer token to clipboard (plaintext never shown on screen or logged)."
        ),
        # --- Tray Status & Settings UI ---
        "tray.window_title": "Agent Bridge — Status & Settings",
        "tray.header_title": "Agent Bridge — Windows Tray Status",
        "tray.tooltip_default": "Agent Bridge Tray Status",
        "tray.tooltip_starting": "Agent Bridge — Starting Status Monitor",
        "tray.tooltip_srv_running": "MCP Running",
        "tray.tooltip_srv_idle": "MCP Idle",
        "tray.tooltip_ws_unselected": "Unselected",
        "tray.tooltip_format": "Agent Bridge ({server_status}) | Run:{running} Q:{queued} Done:{completed} | Default:{workspace}",
        "tray.menu_open": "Open Agent Bridge Status",
        "tray.menu_minimize": "Minimize to Tray",
        "tray.menu_refresh": "Refresh Status Now",
        "tray.menu_delivery_pinned": "Mammouth Delivery: ON (env-pinned)",
        "tray.menu_delivery_disable": "Disable Mammouth Delivery (Switch to Pull-Only)",
        "tray.menu_delivery_enable": "Enable Mammouth Delivery",
        "tray.menu_exit": "Exit Tray UI (Backend Jobs Continue)",
        "tray.btn_refresh": "Refresh Now",
        "tray.btn_minimize_tray": "Minimize to Tray",
        "tray.btn_minimize_taskbar": "Minimize to Taskbar",
        "tray.btn_exit": "Exit Tray UI",
        "tray.summary_service_checking": "Backend MCP: checking...",
        "tray.summary_workspace_checking": "Chosen Default Workspace: checking...",
        "tray.summary_delivery_checking": "Mammouth Delivery: checking...",
        "tray.summary_service_running": "Backend MCP: RUNNING ({mcp_url}, server-lease={lease_state})",
        "tray.summary_service_idle": "Backend MCP: IDLE / STOPPED ({mcp_url})",
        "tray.lease_held": "held",
        "tray.lease_free": "free",
        "tray.summary_workspace_unselected": "Chosen Default Workspace: Unselected (setup mode — select a project or pass target_project)",
        "tray.summary_workspace_selected": "Chosen Default Workspace: {display_name} [{availability}] — {path} ({source})",
        "tray.summary_delivery_on": "Mammouth Delivery: ON ({count} chat(s), connector='{connector}')",
        "tray.summary_delivery_off": "Mammouth Delivery: OFF (Pull-by-ID only)",
        "tray.summary_delivery_pinned_suffix": " [Pinned by env]",
        "tray.tab_orders": "Orders & Job Status",
        "tray.tab_projects": "Projects & Chosen Workspace",
        "tray.tab_settings": "Mammouth Delivery & Settings",
        "tray.orders.counts_initial": "Orders: 0",
        "tray.orders.counts_summary": (
            "Total: {total}  |  Running: {running}  |  Queued: {queued}  |  "
            "Completed: {completed}  |  Failed: {failed}  |  Unknown: {unknown}  |  "
            "Held Legacy: {ambiguous_hold}  |  Waiting Login: {waiting_login}  |  "
            "Conversation Bindings: {conv_count}"
        ),
        "tray.orders.filter_label": "Filter:",
        "tray.orders.filter_all": "All",
        "tray.orders.filter_active": "Active",
        "tray.orders.filter_completed": "Completed",
        "tray.orders.filter_failed_or_unknown": "Failed / Unknown",
        "tray.orders.filter_attention": "Needs Attention",
        "tray.orders.col_job_id": "Job ID",
        "tray.orders.col_status": "Status",
        "tray.orders.col_project": "Project",
        "tray.orders.col_workspace": "Chosen Workspace",
        "tray.orders.col_routing": "Routing",
        "tray.orders.col_agent": "Agent / Model",
        "tray.orders.col_delivery": "Mode",
        "tray.orders.col_mammouth": "Mammouth Notice",
        "tray.orders.detail_box_title": "Selected Order Details, Pinned Workspace & Verbatim Report",
        "tray.orders.empty_message": "No matching orders in orders.sqlite3.",
        "tray.orders.conv_bindings_header": "Active Conversation-Local Chosen Workspaces:",
        "tray.orders.detail_line_job": "Job ID: {job_id}   |   Status: {status}   |   Request Key: {request_key}",
        "tray.orders.detail_line_project": "Project: {project_display} (caller='{caller}')   |   Routing Source: {routing_source}",
        "tray.orders.detail_line_workspace": "Pinned Chosen Workspace: {workspace}",
        "tray.orders.detail_line_orca_ids": "Orca IDs: project_id={project_id}  repo_id={repo_id}  workspace_id={workspace_id}  selector={selector}",
        "tray.orders.detail_line_agent": "Agent: {agent}  model={model}  effort={effort}",
        "tray.orders.detail_default_value": "(default)",
        "tray.orders.detail_line_delivery": "Delivery Mode: {delivery_mode}   |   Mammouth Notice: {mammouth_status}",
        "tray.orders.detail_line_conversation": "Conversation Handle: {conversation_id}",
        "tray.orders.detail_line_run": "Orca Run / Task / Dispatch: {run_id} / {task_id} / {dispatch_id}",
        "tray.orders.detail_line_continuation": "Manual Continuation: {count} attempt(s), latest={latest_state}",
        "tray.orders.detail_line_continuation_followup": ", followUp={followup_dispatch_id}",
        "tray.orders.detail_line_action": "Action Required: {action}",
        "tray.orders.detail_report_header": "Verbatim Worker Report:",
        "tray.orders.detail_prompt_preview": "Task Prompt Preview: {preview}",
        "tray.status.queued": "Queued",
        "tray.status.running": "Running",
        "tray.status.completed": "Completed",
        "tray.status.failed": "Failed",
        "tray.status.unknown": "Unknown",
        "tray.status.queued_hold": "Queued (hold)",
        "tray.status.running_login": "Running (login)",
        "tray.workspace.ambiguous_hold": "(ambiguous hold — confirm project)",
        "tray.workspace.legacy": "(legacy)",
        "tray.avail.available": "Available",
        "tray.avail.disappeared": "Disappeared",
        "tray.avail.unselected": "Unselected",
        "tray.avail.tool_unavailable": "Git Tool Unavailable",
        "tray.base_status.ready": "Ready",
        "tray.base_status.missing": "Missing",
        "tray.base_status.not_configured": "Not configured",
        "tray.source.user_default": "Global Default",
        "tray.source.legacy_env_workspace": "Env Workspace",
        "tray.projects.base_box_title": "Projects Base Directory (projects-config.json)",
        "tray.projects.base_path_label": "Base Path:",
        "tray.projects.create_if_missing": "Create if missing",
        "tray.projects.btn_save_base": "Save Base",
        "tray.projects.base_status_checking": "Status: checking...",
        "tray.projects.base_status_line": "Projects Base Status: {status}  |  Config: {config_path}",
        "tray.projects.default_box_title": "Global Default Project / Chosen Workspace",
        "tray.projects.default_unselected": "No global default project selected yet. Select a registered project below or adopt/create one.",
        "tray.projects.default_detail_line1": "Name: {name}  |  Kind: {kind}  |  Availability: {availability}",
        "tray.projects.default_detail_line2": "Project ID: {project_id}  |  Workspace ID: {workspace_id}",
        "tray.projects.default_detail_line3": "Path: {path}",
        "tray.projects.default_relocation": "Relocation Needed: {prompt}",
        "tray.projects.default_tool_unavailable": (
            "Git Tooling Repair Needed (Project Still Present — Do Not Relocate): {prompt}"
        ),
        "git.tool.not_found": (
            "Git project '{display_name}' is still present at '{path}', but Git for Windows (git.exe) was not found. "
            "Install or restore Git for Windows and ensure Git's cmd folder is on PATH, then refresh or restart "
            "Agent Bridge. Do not relocate or re-register this project."
        ),
        "git.tool.timeout": (
            "Git project '{display_name}' is still present at '{path}', but Git CLI timed out while checking "
            "repository metadata. Check local Git responsiveness (antivirus or disk locks) and refresh or restart "
            "Agent Bridge. Do not relocate or re-register this project."
        ),
        "git.tool.unlaunchable": (
            "Git project '{display_name}' is still present at '{path}', but Git CLI could not be launched cleanly. "
            "Repair or reinstall Git for Windows, then refresh or restart Agent Bridge. "
            "Do not relocate or re-register this project."
        ),
        "git.tool.override_invalid": (
            "Git project '{display_name}' is still present at '{path}', but the configured Git executable override "
            "(BRIDGE_GIT_EXE) is invalid or points to a reparse point. Fix or unset BRIDGE_GIT_EXE so a real local "
            "git.exe is used, then refresh Agent Bridge. Do not relocate this project."
        ),
        "tray.projects.list_box_title": "Registered Local Orca Projects",
        "tray.projects.col_name": "Project Name",
        "tray.projects.col_kind": "Kind",
        "tray.projects.col_availability": "Availability",
        "tray.projects.col_default": "Global Default",
        "tray.projects.col_project_id": "Orca Project ID",
        "tray.projects.col_workspace_id": "Workspace ID",
        "tray.projects.col_path": "Local Path",
        "tray.projects.default_yes": "Yes",
        "tray.projects.btn_set_default": "Set Selected as Global Default",
        "tray.projects.adopt_label": "Adopt Path:",
        "tray.projects.btn_adopt": "Adopt Project",
        "tray.projects.new_git_label": "New Git Name:",
        "tray.projects.btn_create_base": "Create in Base",
        "tray.projects.relocate_label": "Relocate Disappeared Project -> New Path:",
        "tray.projects.btn_relocate": "Relocate Selected",
        "tray.settings.lang_box_title": "Display Language (Per-User Setting)",
        "tray.settings.lang_label": "UI Language:",
        "tray.settings.lang_auto_option": "Auto (Windows default — {detected})",
        "tray.settings.lang_hint": "Applies immediately and saves to user-config.json. MCP keys, IDs, paths, and model output remain unchanged.",
        "tray.settings.delivery_box_title": "Mammouth Origin-Chat Automatic Delivery Switch (user-config.json + delivery-config.json)",
        "tray.settings.delivery_checkbox": "Enable Mammouth origin-chat completion delivery (when OFF, server runs pull-only)",
        "tray.settings.btn_save_delivery": "Save Mammouth Delivery Settings",
        "tray.settings.connector_label": "Connector Label:",
        "tray.settings.readiness_line": "Modules: {modules} | Playwright: {playwright}",
        "tray.settings.readiness_ok": "OK",
        "tray.settings.readiness_missing": "Missing",
        "tray.settings.readiness_installed": "Installed",
        "tray.settings.readiness_not_installed": "Not Installed",
        "tray.settings.chats_prompt": "Configured Mammouth Chat URLs (1 to 10 canonical https://mammouth.ai/app/a/<workspace>/c/<id> URLs, one per line):",
        "tray.settings.orca_box_title": "Orca CLI & Per-User Runtime Configuration",
        "tray.settings.orca_manual_label": "Manual orca.exe Path:",
        "tray.settings.btn_orca_auto": "Auto-Discover Orca",
        "tray.settings.diag_box_title": "Shared Auth (CurrentUser DPAPI), Paths & Actionable Diagnostics (Secret-Free)",
        "tray.settings.diag_platform": "Platform: {platform} | Python {python_version} | Tk {tk_version}",
        "tray.settings.diag_desktop": "Win32 Desktop: {window_station}\\{desktop_name} (shell_tray_present={shell_tray_present}, tray_registered={tray_registered}, surface={surface})",
        "tray.settings.diag_language": "UI Language: {effective} (setting={configured}, source={source})",
        "tray.settings.diag_user_config": "User Config: {path}",
        "tray.settings.diag_unconfigured": "(unconfigured — will initialize on save)",
        "tray.settings.diag_state_dir": "State Directory: {state_dir} (external={external})",
        "tray.settings.diag_dpapi": "DPAPI Credential (bearer.dpapi): status={status} (valid_for_current_user={valid})",
        "tray.settings.diag_orca": "Orca CLI ({mode}): {path} | Runtime: {runtime_status}",
        "tray.settings.diag_not_found": "Not Found",
        "tray.settings.diag_issues_header": "Active Diagnostics / Warnings:",
        "tray.settings.diag_action_prefix": "Action: {action}",
        "tray.settings.diag_no_issues": "Diagnostics: No configuration or runtime issues detected.",
        "tray.banner.lang_saved": "Saved UI language setting: {display_name}.",
        "tray.banner.lang_error": "UI language setting error: {error}",
        "tray.banner.projects_base_saved": "Saved projects_base: {projects_base} (created={created}).",
        "tray.banner.projects_base_error": "Projects base error: {error}",
        "tray.banner.select_project_first": "Select a registered project in the table first.",
        "tray.banner.default_project_saved": "Global default project set to '{display_name}' ({path}).",
        "tray.banner.default_project_error": "Set default project error: {error}",
        "tray.banner.adopt_path_required": "Enter an existing local folder or Git repo path to adopt.",
        "tray.banner.adopt_saved": "Adopted '{display_name}' ({kind}) at '{path}'.",
        "tray.banner.adopt_error": "Adopt project error: {error}",
        "tray.banner.create_name_required": "Enter a new project folder name to create under projects_base.",
        "tray.banner.create_saved": "Created new Git project '{display_name}' at '{path}'.",
        "tray.banner.create_error": "Create project error: {error}",
        "tray.banner.relocate_required": "Select a disappeared project and enter its relocated path.",
        "tray.banner.relocate_saved": "Relocated '{display_name}' -> '{path}'.",
        "tray.banner.relocate_error": "Relocate project error: {error}",
        "tray.banner.delivery_state_enabled": "ENABLED",
        "tray.banner.delivery_state_disabled": "DISABLED (pull-only)",
        "tray.banner.delivery_saved": "Saved Mammouth delivery setting: {state}.",
        "tray.banner.delivery_error": "Mammouth delivery setting error: {error}",
        "tray.banner.delivery_toggle_error": "Mammouth delivery toggle error: {error}",
        "tray.banner.orca_path_required": "Enter an absolute local path to orca.exe.",
        "tray.banner.orca_manual_saved": "Saved manual Orca CLI path: {path}",
        "tray.banner.orca_path_error": "Orca path error: {error}",
        "tray.banner.orca_auto_saved": "Reset Orca CLI to auto-discovery ({path}).",
        "tray.banner.orca_auto_not_found": "not found",
        "tray.banner.orca_auto_error": "Orca auto-discovery error: {error}",
        "tray.banner.init_config_saved": "Initialized per-user configuration at '{path}'.",
        "tray.banner.init_config_error": "Initialize config error: {error}",
        "tray.banner.orca_retry_error": "Orca discovery retry error: {error}",
        "tray.banner.copy_url_error": "Copy MCP URL error: {error}",
        "tray.banner.copy_token_error": "Copy bearer token error: {error}",
        "tray.banner.fallback_unavailable": "System tray icon unavailable; minimized to Windows taskbar instead of hiding (use 'Exit Tray UI' to close monitor).",
        "tray.banner.fallback_restored": "System tray icon registration unavailable; restored to Windows taskbar without stealing focus.",
        "tray.banner.fallback_kept_taskbar": "System tray icon unavailable; kept minimized on the Windows taskbar.",
        "tray.banner.fallback_lost": "System tray icon registration lost; restored to Windows taskbar without stealing focus.",
        "tray.btn_git_help": "Git Help...",
        "tray.settings.diag_git": "Git CLI ({mode}): {path} | Status: {status}",
        "tray.banner.git_detected": "Git verified at '{path}' ({status}). Project status refreshed.",
        "tray.banner.git_still_unavailable": "Git CLI unavailable ({status}). Folder projects still work; see Git Help for manual setup.",
        "git.guidance.window_title": "Agent Bridge — Git for Windows Setup & Recovery Guide",
        "git.guidance.header": "Git for Windows Manual Setup & Portable MinGit Guide",
        "git.guidance.language_label": "Language:",
        "git.guidance.when_needed_title": "When Git Is Optional vs. Required",
        "git.guidance.when_needed_body": (
            "• Folder-only projects (folder): Git is OPTIONAL. Plain folders work immediately without Git.\n"
            "• Git repositories & isolated worktrees (git): Git for Windows (git.exe) is REQUIRED to create Git repos, "
            "verify .git metadata, and run isolated worktree tasks or reviews.\n"
            "• Safe manual policy: Agent Bridge never downloads or installs Git automatically and never modifies settings, "
            "registry, PATH, or your chosen project. If an existing Git project shows 'Git Tool Unavailable', do NOT "
            "relocate or re-register it — install or repair Git manually and click Recheck Git & Refresh."
        ),
        "git.guidance.status_box_title": "Current Local Git Detection Status",
        "git.guidance.status_probing": "Checking local Git for Windows (git.exe)...",
        "git.guidance.status_detected": "Bridge detected Git ({mode}): {path} ({status}). Orca also needs Git on its PATH for worktrees.",
        "git.guidance.btn_user_path": "Add to user PATH",
        "git.guidance.confirm_path": "Append this folder permanently to your Windows user PATH?\n\n{path}\n\nThis affects newly opened apps for this account. Earlier entries take priority. The system PATH will stay unchanged.",
        "git.guidance.path_added": "Added to user PATH.",
        "git.guidance.path_present": "Already in user PATH. No duplicate added.",
        "git.guidance.path_restart": "Fully quit Orca from the tray and reopen it from the desktop. If Git is still missing, sign out and back in. Check existing worktrees before retrying.",
        "git.guidance.path_error": "Could not verify Git or save the change. Check your user PATH and recheck Git.",
        "git.guidance.status_missing": (
            "Git for Windows (git.exe) was not found on safe PATH or standard Windows locations (such as {path}). "
            "Folder-only projects continue working without Git. To use Git repositories or worktrees, install Git manually "
            "or extract portable MinGit below, then click Recheck Git & Refresh. Do not relocate existing Git projects."
        ),
        "git.guidance.status_override_missing": (
            "Explicit Git override ({source} = {path}) was not found. Agent Bridge fails closed and will not silently "
            "fall back to another Git binary. Point {source} to a real local non-reparse git.exe or unset {source}, "
            "then restart or click Recheck Git & Refresh. Do not relocate existing Git projects."
        ),
        "git.guidance.status_override_reparse": (
            "Explicit Git override ({source} = {path}) was rejected because it traverses a symlink or NTFS reparse point. "
            "Agent Bridge fails closed on reparse overrides. Point {source} to a real local git.exe directory without "
            "symlinks/junctions or unset {source}, then restart or click Recheck Git & Refresh."
        ),
        "git.guidance.status_override_invalid": (
            "Explicit Git override ({source} = {path}) is invalid or unlaunchable ({error}). Agent Bridge fails closed "
            "and requires an absolute local Windows path to a working non-reparse git.exe. Fix or unset {source}, "
            "then restart or click Recheck Git & Refresh. Do not relocate existing Git projects."
        ),
        "git.guidance.status_unlaunchable": (
            "Candidate Git binary ({path}) could not be verified or launched cleanly ({error}). Ensure the full Git / MinGit "
            "archive was extracted intact (do not copy git.exe alone), repair or reinstall Git, then click Recheck Git & Refresh. "
            "Do not relocate existing Git projects."
        ),
        "git.guidance.status_timeout": (
            "Timed out while verifying local Git CLI ({error}). Check antivirus or disk locks, then click Recheck Git & Refresh. "
            "Do not relocate existing Git projects."
        ),
        "git.guidance.browser_opened": (
            "Opened official Git for Windows download page ({url}). After manual setup, click Recheck Git & Refresh."
        ),
        "git.guidance.browser_failed": (
            "Could not open browser automatically ({error}). Open {download_page_url} manually in your browser, "
            "complete manual Git or portable MinGit setup, then click Recheck Git & Refresh."
        ),
        "git.guidance.instructions_box_title": "Manual Per-User Portable MinGit & Official Install Steps (No Admin / No Machine PATH)",
        "git.guidance.instructions_body": (
            "Official Download Page (HTTPS, user-opened only): {url}\n\n"
            "Per-User Portable MinGit (Recommended without Administrator rights or machine PATH edits):\n"
            "1. Open the official release page. Under Assets, download the MinGit ZIP for your Windows architecture (for example MinGit-<version>-64-bit.zip on x64). Compare its SHA-256 with the value on the same page.\n"
            "2. Check %LOCALAPPDATA%\\Programs\\Git (target for this Windows user: {path}). Confirm this target folder "
            "does NOT exist yet or is completely EMPTY — do NOT overwrite or merge into an existing non-empty folder.\n"
            "3. Extract the verified official MinGit ZIP directly into %LOCALAPPDATA%\\Programs\\Git so that "
            "%LOCALAPPDATA%\\Programs\\Git\\cmd\\git.exe exists with all archive subfolders intact "
            "(do not copy git.exe alone, do not use symlinks/junctions, and make no machine PATH or registry changes).\n"
            "4. Click 'Recheck Git & Refresh' below. Agent Bridge verifies %LOCALAPPDATA%\\Programs\\Git\\cmd\\git.exe "
            "automatically (even on an unchanged process PATH) and refreshes project status without changing your chosen project.\n\n"
            "Alternative — Standard Git for Windows Installer:\n"
            "• Machine-wide installs under %ProgramFiles%\\Git\\cmd\\git.exe are also detected automatically on Recheck. "
            "Avoid running an elevated installer targeted at %LOCALAPPDATA% (which can write a per-user path to machine PATH). "
            "For custom non-standard folders, add <folder>\\cmd to your user PATH and restart Agent Bridge."
        ),
        "git.guidance.btn_open_download": "Open Official Git Download Page",
        "git.guidance.btn_recheck": "Recheck Git & Refresh",
        "git.guidance.btn_close": "Close",
    },
    "zh-TW": {
        # --- Preceding Orca Setup & Recovery Flow ---
        "orca.setup.window_title": "Agent Bridge — Orca 首次安裝設定與偵測",
        "orca.setup.header_missing": "需要安裝 Orca 才能執行程式開發代理工作單",
        "orca.setup.header_disappeared": "先前設定的位置找不到 Orca",
        "orca.setup.header_ready": "Orca CLI 已安裝並完成設定",
        "orca.setup.language_label": "語言：",
        "orca.setup.intro": (
            "Agent Bridge 透過 Orca 派發本機程式開發代理。未經您的確認絕不會執行任何安裝程式或開啟瀏覽器，"
            "安裝過程一律以您的標準 Windows 使用者身分互動執行。"
        ),
        "orca.setup.source_box_title": "已驗證的官方 Orca Windows 來源",
        "orca.setup.source_summary": (
            "發行者：{publisher}（程式碼簽章：{signing_publisher}）\n"
            "官方下載頁面：{download_page_url}\n"
            "官方 Windows 安裝程式（{architecture}）：{installer_url}"
        ),
        "orca.setup.consent_title": "確認下載官方 Orca 安裝程式",
        "orca.setup.consent_prompt": (
            "是否從以下來源下載官方 Orca Windows 安裝程式（{installer_filename}）？\n"
            "{installer_url}\n\n"
            "Agent Bridge 將依據 {manifest_url} 驗證 SHA-512 雜湊值，並以互動方式開啟 "
            "Windows 安裝程式（不使用靜默參數，亦不要求系統管理員權限）。要繼續嗎？"
        ),
        "orca.setup.status_box_title": "目前偵測與就緒狀態",
        "orca.setup.status_already_installed": "已偵測到 Orca（{mode}）：{path} | 執行階段：{runtime_status}",
        "orca.setup.status_not_running": (
            "Orca 已安裝於 {path}，但本機執行階段尚未啟動。"
            "請先為此 Windows 使用者啟動 Orca，再點擊「立即重新偵測」。"
        ),
        "orca.setup.status_starting": (
            "位於 {path} 的 Orca 正在啟動或重新啟動，本機 CLI 執行階段尚未就緒。"
            "請等待啟動完成後再點擊「立即重新偵測」（請勿重複啟動）。"
        ),
        "orca.setup.status_timeout": (
            "查詢 {path} 的 'orca status' 逾時。Orca 可能仍在系統負載下初始化；"
            "請稍候片刻再點擊「立即重新偵測」。"
        ),
        "orca.setup.status_unreachable": (
            "已於 {path} 找到 Orca CLI，但無法連線至本機執行階段（{runtime_status}）。"
            "請確認此 Windows 使用者已開啟 Orca，若無回應請重開 Orca，再點擊「立即重新偵測」。"
        ),
        "orca.setup.status_access_denied": (
            "透過 {path} 存取本機 Orca 執行階段遭到拒絕（{runtime_status}）。"
            "請以擁有 Orca 的同一位標準（非系統管理員提升）Windows 使用者身分執行 Agent Bridge，切勿自動重啟或提升權限。"
        ),
        "orca.setup.status_invalid_response": (
            "位於 {path} 的執行檔未回傳有效的 Orca CLI 狀態回應（{runtime_status}）。"
            "請確認所選檔案為官方 Orca 安裝目錄下的 resources\\bin\\orca.exe。"
        ),
        "orca.setup.status_probing": (
            "正在檢查本機 Orca CLI 與執行階段就緒狀態（若 Orca 仍在啟動中將短暫自動重試）..."
        ),
        "orca.setup.status_absent": (
            "此 Windows 帳戶尚未偵測到 Orca CLI（orca.exe）。"
            "請從下方官方來源安裝 Orca，或手動選擇既有的 orca.exe 路徑。"
        ),
        "orca.setup.status_disappeared": (
            "'{path}' 已找不到 Orca。請重新安裝 Orca，若已移至標準或已登錄位置請點擊「立即重新偵測」，"
            "或手動選擇新的 orca.exe 路徑。"
        ),
        "orca.setup.status_invalid_path": "設定的 Orca 路徑無效：{error}",
        "orca.setup.status_downloading": "正在從 GitHub Releases 下載並驗證官方 Orca 安裝程式...",
        "orca.setup.status_installer_launched": (
            "已以互動方式開啟官方 Orca 安裝程式。請在 Orca 安裝視窗完成安裝，"
            "完成後點擊「立即重新偵測」。"
        ),
        "orca.setup.status_installer_finished_retry": (
            "安裝程式已關閉，但尚未偵測到 orca.exe（結束代碼 {exit_code}）。"
            "若您選擇了自訂資料夾，請於下方瀏覽選擇 orca.exe，或點擊「立即重新偵測」。"
        ),
        "orca.setup.status_browser_opened": (
            "已開啟官方下載頁面（{url}）。執行完官方 Orca 安裝程式後，請點擊「立即重新偵測」。"
        ),
        "orca.setup.status_offline_failed": (
            "無法下載官方 Orca 安裝程式（{error}）。請檢查網路連線，連線後開啟 "
            "{download_page_url}，或瀏覽選擇本機既有的 orca.exe，然後點擊「立即重新偵測」。"
        ),
        "orca.setup.status_integrity_failed": (
            "下載的檔案與官方 SHA-512 清單不符，已立即刪除且未執行（{error}）。"
            "請重試或直接前往 {download_page_url} 下載。"
        ),
        "orca.setup.status_setup_error": (
            "無法準備或執行 Orca 設定（{error}）。請修正本機路徑或權限後重試下載，"
            "於瀏覽器開啟 {download_page_url}，或瀏覽選擇既有的 orca.exe 後再點擊「立即重新偵測」。"
        ),
        "orca.setup.status_retry_succeeded": "已於 {path} 偵測到 Orca（執行階段：{runtime_status}）。",
        "orca.setup.status_still_missing": (
            "在標準或已登錄的 Windows 位置中仍找不到 Orca CLI（orca.exe）。"
            "請完成 Orca 安裝，或手動指定 orca.exe 路徑。"
        ),
        "orca.setup.status_manual_saved": "已儲存手動 Orca CLI 路徑：{path}（執行階段：{runtime_status}）。",
        "orca.setup.status_canceled": "已取消 Orca 設定。您隨時可在之後執行時重新偵測或設定 Orca。",
        "orca.setup.status_orca_launching": "已執行 'orca open' 以啟動 Orca 桌面程式；開啟後請點擊「立即重新偵測」。",
        "orca.setup.status_orca_post_launch_probing": (
            "已執行 'orca open' 啟動 Orca 桌面程式；正在自動確認本機執行階段就緒狀態..."
        ),
        "orca.setup.manual_box_title": "安裝在其他資料夾？手動選擇 orca.exe 路徑",
        "orca.setup.manual_label": "orca.exe 路徑：",
        "orca.setup.file_dialog_title": "選擇本機 Orca CLI 執行檔（orca.exe）",
        "orca.setup.file_filter_exe": "Orca CLI 執行檔",
        "orca.setup.file_filter_all": "所有檔案",
        "orca.setup.btn_download_installer": "下載並開啟官方安裝程式...",
        "orca.setup.btn_open_download_page": "開啟官方下載頁面",
        "orca.setup.btn_open_releases_page": "所有版本 (GitHub Releases)",
        "orca.setup.btn_retry_discovery": "立即重新偵測",
        "orca.setup.btn_browse_manual": "瀏覽...",
        "orca.setup.btn_use_manual": "使用手動路徑",
        "orca.setup.btn_start_orca": "啟動 Orca",
        "orca.setup.btn_done": "完成 / 繼續",
        "orca.setup.btn_cancel": "取消 / 稍後設定",
        "orca.setup.console_choose_action": "請選擇操作：",
        "orca.setup.console_interactive_note": "（互動式、非靜默安裝）",
        "orca.setup.console_selection_prompt": "請輸入選項 [1-5]：",
        "orca.setup.console_confirm_download": "確定下載官方 {installer_filename} 並以互動方式啟動安裝程式？[y/N]：",
        "orca.setup.console_manual_prompt": "請輸入本機 orca.exe 完整路徑：",
        "orca.setup.empty_path_error": "路徑不可為空",
        "orca.setup.launch_failed_error": "啟動失敗",
        "orca.recovery.box_title": "需要完成初始設定或復原 Orca",
        "orca.recovery.banner_uninitialized": (
            "個人使用者設定尚未初始化（或設定檔發生錯誤）。請於下方初始化個人狀態並設定 Orca。"
        ),
        "orca.recovery.banner_missing": (
            "尚未安裝或尚未偵測到 Orca CLI（orca.exe）。請使用「引導式 Orca 設定」、開啟官方下載頁面（{url}），"
            "安裝後重新偵測，或瀏覽選擇 orca.exe。"
        ),
        "orca.recovery.banner_disappeared": (
            "'{path}' 已找不到 Orca。請從官方來源（{url}）重新安裝、點擊「立即重新偵測」，"
            "或瀏覽選擇移動後的 orca.exe 路徑。"
        ),
        "orca.recovery.banner_config_error": (
            "啟動設定需要處理（{error}）。請於下方重新初始化個人設定或選擇有效的 orca.exe 路徑。"
        ),
        "orca.recovery.banner_not_running": (
            "Orca 已安裝於 '{path}'，但本機執行階段尚未啟動。"
            "請先為此 Windows 使用者啟動 Orca（或開啟「引導式 Orca 設定」），再點擊「立即重新偵測」。"
        ),
        "orca.recovery.banner_starting": (
            "位於 '{path}' 的 Orca 正在啟動或重新啟動中。"
            "請稍候數秒待本機執行階段完成初始化，再點擊「立即重新偵測」。"
        ),
        "orca.recovery.banner_timeout": (
            "'{path}' 的 Orca 狀態檢查逾時。"
            "若 Orca 仍在載入中請稍候片刻，再點擊「立即重新偵測」。"
        ),
        "orca.recovery.banner_unreachable": (
            "無法透過 '{path}' 連線至本機 Orca 執行階段（{runtime_status}）。"
            "請確認此 Windows 使用者已開啟 Orca，再點擊「立即重新偵測」。"
        ),
        "orca.recovery.banner_access_denied": (
            "透過 '{path}' 存取本機 Orca 執行階段遭到拒絕（{runtime_status}）。"
            "請以同一位標準未提升權限的 Windows 使用者執行，並檢查帳戶或沙盒權限。"
        ),
        "orca.recovery.banner_invalid_response": (
            "設定的 Orca 執行檔 '{path}' 回傳無效的狀態回應（{runtime_status}）。"
            "請選擇官方 Orca 安裝目錄下的 resources\\bin\\orca.exe。"
        ),
        "orca.recovery.btn_init_config": "初始化個人設定",
        "orca.recovery.btn_guided_setup": "引導式 Orca 設定...",
        "mcp.auth.btn_copy_url": "複製 MCP 端點網址",
        "mcp.auth.btn_copy_token": "複製 Bearer 權杖至剪貼簿",
        "mcp.auth.copied_url": "已將 MCP 網址複製到剪貼簿：{url}",
        "mcp.auth.copied_token": (
            "已將目前 Windows 使用者的 DPAPI Bearer 權杖複製到剪貼簿（明文不會顯示於畫面或寫入紀錄）。"
        ),
        # --- Tray Status & Settings UI ---
        "tray.window_title": "Agent Bridge — 狀態與設定",
        "tray.header_title": "Agent Bridge — Windows 系統匣狀態",
        "tray.tooltip_default": "Agent Bridge 系統匣狀態",
        "tray.tooltip_starting": "Agent Bridge — 正在啟動狀態監視器",
        "tray.tooltip_srv_running": "MCP 執行中",
        "tray.tooltip_srv_idle": "MCP 待機",
        "tray.tooltip_ws_unselected": "未選擇",
        "tray.tooltip_format": "Agent Bridge（{server_status}）| 執行:{running} 排隊:{queued} 完成:{completed} | 預設:{workspace}",
        "tray.menu_open": "開啟 Agent Bridge 狀態",
        "tray.menu_minimize": "最小化至系統匣",
        "tray.menu_refresh": "立即重新整理狀態",
        "tray.menu_delivery_pinned": "Mammouth 投遞：開啟（環境變數鎖定）",
        "tray.menu_delivery_disable": "停用 Mammouth 投遞（切換為僅拉取模式）",
        "tray.menu_delivery_enable": "啟用 Mammouth 投遞",
        "tray.menu_exit": "結束系統匣介面（背景工作將繼續執行）",
        "tray.btn_refresh": "立即重新整理",
        "tray.btn_minimize_tray": "最小化至系統匣",
        "tray.btn_minimize_taskbar": "最小化至工作列",
        "tray.btn_exit": "結束系統匣介面",
        "tray.summary_service_checking": "後端 MCP：檢查中...",
        "tray.summary_workspace_checking": "已選預設工作區：檢查中...",
        "tray.summary_delivery_checking": "Mammouth 投遞：檢查中...",
        "tray.summary_service_running": "後端 MCP：執行中（{mcp_url}，server-lease={lease_state}）",
        "tray.summary_service_idle": "後端 MCP：待機 / 已停止（{mcp_url}）",
        "tray.lease_held": "已鎖定",
        "tray.lease_free": "空閒",
        "tray.summary_workspace_unselected": "已選預設工作區：未選擇（設定模式 — 請選擇專案或於呼叫時傳入 target_project）",
        "tray.summary_workspace_selected": "已選預設工作區：{display_name} [{availability}] — {path}（{source}）",
        "tray.summary_delivery_on": "Mammouth 投遞：開啟（{count} 個對話，connector='{connector}'）",
        "tray.summary_delivery_off": "Mammouth 投遞：關閉（僅依 ID 拉取）",
        "tray.summary_delivery_pinned_suffix": " [環境變數鎖定]",
        "tray.tab_orders": "工作單與執行狀態",
        "tray.tab_projects": "專案與預設工作區",
        "tray.tab_settings": "Mammouth 投遞與設定",
        "tray.orders.counts_initial": "工作單：0",
        "tray.orders.counts_summary": (
            "總計：{total}  |  執行中：{running}  |  排隊中：{queued}  |  "
            "已完成：{completed}  |  失敗：{failed}  |  未知：{unknown}  |  "
            "舊版保留：{ambiguous_hold}  |  等待登入：{waiting_login}  |  "
            "對話綁定：{conv_count}"
        ),
        "tray.orders.filter_label": "篩選：",
        "tray.orders.filter_all": "全部",
        "tray.orders.filter_active": "進行中",
        "tray.orders.filter_completed": "已完成",
        "tray.orders.filter_failed_or_unknown": "失敗 / 未知",
        "tray.orders.filter_attention": "需要注意",
        "tray.orders.col_job_id": "工作 ID",
        "tray.orders.col_status": "狀態",
        "tray.orders.col_project": "專案",
        "tray.orders.col_workspace": "選用工作區",
        "tray.orders.col_routing": "路由來源",
        "tray.orders.col_agent": "代理 / 模型",
        "tray.orders.col_delivery": "模式",
        "tray.orders.col_mammouth": "Mammouth 通知",
        "tray.orders.detail_box_title": "已選工作單詳情、鎖定工作區與原始報告",
        "tray.orders.empty_message": "orders.sqlite3 中沒有符合條件的工作單。",
        "tray.orders.conv_bindings_header": "作用中的對話層級工作區綁定：",
        "tray.orders.detail_line_job": "工作 ID：{job_id}   |   狀態：{status}   |   請求鍵：{request_key}",
        "tray.orders.detail_line_project": "專案：{project_display} (caller='{caller}')   |   路由來源：{routing_source}",
        "tray.orders.detail_line_workspace": "鎖定工作區：{workspace}",
        "tray.orders.detail_line_orca_ids": "Orca ID：project_id={project_id}  repo_id={repo_id}  workspace_id={workspace_id}  selector={selector}",
        "tray.orders.detail_line_agent": "代理：{agent}  model={model}  effort={effort}",
        "tray.orders.detail_default_value": "(預設)",
        "tray.orders.detail_line_delivery": "投遞模式：{delivery_mode}   |   Mammouth 通知：{mammouth_status}",
        "tray.orders.detail_line_conversation": "對話代碼：{conversation_id}",
        "tray.orders.detail_line_run": "Orca Run / Task / Dispatch：{run_id} / {task_id} / {dispatch_id}",
        "tray.orders.detail_line_continuation": "手動續接：{count} 次嘗試，最新狀態={latest_state}",
        "tray.orders.detail_line_continuation_followup": "，followUp={followup_dispatch_id}",
        "tray.orders.detail_line_action": "需要操作：{action}",
        "tray.orders.detail_report_header": "原始工作報告：",
        "tray.orders.detail_prompt_preview": "任務提示預覽：{preview}",
        "tray.status.queued": "排隊中",
        "tray.status.running": "執行中",
        "tray.status.completed": "已完成",
        "tray.status.failed": "失敗",
        "tray.status.unknown": "未知",
        "tray.status.queued_hold": "排隊中（暫留）",
        "tray.status.running_login": "執行中（待登入）",
        "tray.workspace.ambiguous_hold": "（暫留待確認專案）",
        "tray.workspace.legacy": "（舊版）",
        "tray.avail.available": "可用",
        "tray.avail.disappeared": "已遺失",
        "tray.avail.unselected": "未選擇",
        "tray.avail.tool_unavailable": "Git 工具無法使用",
        "tray.base_status.ready": "就緒",
        "tray.base_status.missing": "遺失",
        "tray.base_status.not_configured": "尚未設定",
        "tray.source.user_default": "全域預設",
        "tray.source.legacy_env_workspace": "環境變數工作區",
        "tray.projects.base_box_title": "專案根目錄（projects-config.json）",
        "tray.projects.base_path_label": "根目錄路徑：",
        "tray.projects.create_if_missing": "若不存在則建立",
        "tray.projects.btn_save_base": "儲存根目錄",
        "tray.projects.base_status_checking": "狀態：檢查中...",
        "tray.projects.base_status_line": "專案根目錄狀態：{status}  |  設定檔：{config_path}",
        "tray.projects.default_box_title": "全域預設專案 / 選用工作區",
        "tray.projects.default_unselected": "尚未選擇全域預設專案。請從下方已登錄專案中選取，或納管／建立專案。",
        "tray.projects.default_detail_line1": "名稱：{name}  |  類型：{kind}  |  可用性：{availability}",
        "tray.projects.default_detail_line2": "專案 ID：{project_id}  |  工作區 ID：{workspace_id}",
        "tray.projects.default_detail_line3": "路徑：{path}",
        "tray.projects.default_relocation": "需要重新指定位置：{prompt}",
        "tray.projects.default_tool_unavailable": (
            "需要修復 Git 工具（專案仍在原路徑，請勿重新指定位置）：{prompt}"
        ),
        "git.tool.not_found": (
            "Git 專案 '{display_name}' 仍存在於 '{path}'，但找不到 Git for Windows（git.exe）。"
            "請安裝或修復 Git for Windows 並確認其 cmd 資料夾位於 PATH，完成後重新整理或重啟 Agent Bridge；"
            "請勿重新指定位置或重新登錄此專案。"
        ),
        "git.tool.timeout": (
            "Git 專案 '{display_name}' 仍存在於 '{path}'，但 Git CLI 檢查儲存庫中繼資料時逾時。"
            "請確認本機 Git 回應狀態（例如防毒掃描或磁碟鎖定），再重新整理或重啟 Agent Bridge；"
            "請勿重新指定位置或重新登錄此專案。"
        ),
        "git.tool.unlaunchable": (
            "Git 專案 '{display_name}' 仍存在於 '{path}'，但無法正常啟動 Git CLI。"
            "請修復或重新安裝 Git for Windows，完成後重新整理或重啟 Agent Bridge；"
            "請勿重新指定位置或重新登錄此專案。"
        ),
        "git.tool.override_invalid": (
            "Git 專案 '{display_name}' 仍存在於 '{path}'，但指定的 Git 執行檔覆寫設定（BRIDGE_GIT_EXE）無效或指向重解析點。"
            "請修正或取消設定 BRIDGE_GIT_EXE 以改用真實的本機 git.exe，再重新整理 Agent Bridge；請勿重新指定此專案的位置。"
        ),
        "tray.projects.list_box_title": "已登錄的本機 Orca 專案",
        "tray.projects.col_name": "專案名稱",
        "tray.projects.col_kind": "類型",
        "tray.projects.col_availability": "可用性",
        "tray.projects.col_default": "全域預設",
        "tray.projects.col_project_id": "Orca 專案 ID",
        "tray.projects.col_workspace_id": "工作區 ID",
        "tray.projects.col_path": "本機路徑",
        "tray.projects.default_yes": "是",
        "tray.projects.btn_set_default": "設為全域預設",
        "tray.projects.adopt_label": "納管路徑：",
        "tray.projects.btn_adopt": "納管專案",
        "tray.projects.new_git_label": "新建 Git 名稱：",
        "tray.projects.btn_create_base": "於根目錄建立",
        "tray.projects.relocate_label": "重新指定遺失專案的新路徑：",
        "tray.projects.btn_relocate": "重新指定已選專案",
        "tray.settings.lang_box_title": "介面顯示語言（個人使用者設定）",
        "tray.settings.lang_label": "介面語言：",
        "tray.settings.lang_auto_option": "自動（依 Windows 語言 — {detected}）",
        "tray.settings.lang_hint": "立即套用並儲存至 user-config.json。MCP 鍵名、ID、路徑與模型輸出皆維持原樣。",
        "tray.settings.delivery_box_title": "Mammouth 原對話自動投遞開關（user-config.json + delivery-config.json）",
        "tray.settings.delivery_checkbox": "啟用 Mammouth 原對話完成投遞（關閉時伺服器僅提供依 ID 拉取）",
        "tray.settings.btn_save_delivery": "儲存 Mammouth 投遞設定",
        "tray.settings.connector_label": "連接器名稱：",
        "tray.settings.readiness_line": "模組：{modules} | Playwright：{playwright}",
        "tray.settings.readiness_ok": "就緒",
        "tray.settings.readiness_missing": "缺少",
        "tray.settings.readiness_installed": "已安裝",
        "tray.settings.readiness_not_installed": "未安裝",
        "tray.settings.chats_prompt": "已設定的 Mammouth 對話網址（1 至 10 筆標準 https://mammouth.ai/app/a/<workspace>/c/<id> 網址，每行一筆）：",
        "tray.settings.orca_box_title": "Orca CLI 與個人執行階段設定",
        "tray.settings.orca_manual_label": "手動 orca.exe 路徑：",
        "tray.settings.btn_orca_auto": "自動偵測 Orca",
        "tray.settings.diag_box_title": "共用驗證（CurrentUser DPAPI）、路徑與可操作診斷（不含機密）",
        "tray.settings.diag_platform": "平台：{platform} | Python {python_version} | Tk {tk_version}",
        "tray.settings.diag_desktop": "Win32 桌面：{window_station}\\{desktop_name} (shell_tray_present={shell_tray_present}, tray_registered={tray_registered}, surface={surface})",
        "tray.settings.diag_language": "介面語言：{effective} (setting={configured}, source={source})",
        "tray.settings.diag_user_config": "個人設定檔：{path}",
        "tray.settings.diag_unconfigured": "（尚未設定 — 儲存時將自動初始化）",
        "tray.settings.diag_state_dir": "狀態目錄：{state_dir} (external={external})",
        "tray.settings.diag_dpapi": "DPAPI 憑證（bearer.dpapi）：status={status} (valid_for_current_user={valid})",
        "tray.settings.diag_orca": "Orca CLI（{mode}）：{path} | 執行階段：{runtime_status}",
        "tray.settings.diag_not_found": "未找到",
        "tray.settings.diag_issues_header": "目前診斷與警告：",
        "tray.settings.diag_action_prefix": "建議操作：{action}",
        "tray.settings.diag_no_issues": "診斷結果：未偵測到設定或執行階段問題。",
        "tray.banner.lang_saved": "已儲存介面語言設定：{display_name}。",
        "tray.banner.lang_error": "介面語言設定錯誤：{error}",
        "tray.banner.projects_base_saved": "已儲存 projects_base：{projects_base} (created={created})。",
        "tray.banner.projects_base_error": "專案根目錄錯誤：{error}",
        "tray.banner.select_project_first": "請先在表格中選取一個已登錄的專案。",
        "tray.banner.default_project_saved": "已將全域預設專案設為 '{display_name}'（{path}）。",
        "tray.banner.default_project_error": "設定預設專案錯誤：{error}",
        "tray.banner.adopt_path_required": "請輸入要納管的既有本機資料夾或 Git 儲存庫路徑。",
        "tray.banner.adopt_saved": "已納管 '{display_name}'（{kind}），路徑：{path}。",
        "tray.banner.adopt_error": "納管專案錯誤：{error}",
        "tray.banner.create_name_required": "請輸入要在 projects_base 下建立的新專案資料夾名稱。",
        "tray.banner.create_saved": "已建立新 Git 專案 '{display_name}'，路徑：{path}。",
        "tray.banner.create_error": "建立專案錯誤：{error}",
        "tray.banner.relocate_required": "請選取已遺失的專案並輸入移動後的新路徑。",
        "tray.banner.relocate_saved": "已重新指定 '{display_name}' -> '{path}'。",
        "tray.banner.relocate_error": "重新指定專案錯誤：{error}",
        "tray.banner.delivery_state_enabled": "已啟用",
        "tray.banner.delivery_state_disabled": "已停用（僅拉取模式）",
        "tray.banner.delivery_saved": "已儲存 Mammouth 投遞設定：{state}。",
        "tray.banner.delivery_error": "Mammouth 投遞設定錯誤：{error}",
        "tray.banner.delivery_toggle_error": "切換 Mammouth 投遞錯誤：{error}",
        "tray.banner.orca_path_required": "請輸入 orca.exe 的本機絕對路徑。",
        "tray.banner.orca_manual_saved": "已儲存手動 Orca CLI 路徑：{path}",
        "tray.banner.orca_path_error": "Orca 路徑錯誤：{error}",
        "tray.banner.orca_auto_saved": "已重設 Orca CLI 為自動偵測（{path}）。",
        "tray.banner.orca_auto_not_found": "未找到",
        "tray.banner.orca_auto_error": "Orca 自動偵測錯誤：{error}",
        "tray.banner.init_config_saved": "已於 '{path}' 初始化個人設定。",
        "tray.banner.init_config_error": "初始化設定錯誤：{error}",
        "tray.banner.orca_retry_error": "重新偵測 Orca 錯誤：{error}",
        "tray.banner.copy_url_error": "複製 MCP 網址錯誤：{error}",
        "tray.banner.copy_token_error": "複製 Bearer 權杖錯誤：{error}",
        "tray.banner.fallback_unavailable": "系統匣圖示無法使用；已改為最小化至 Windows 工作列而非隱藏（可使用「結束系統匣介面」關閉監視器）。",
        "tray.banner.fallback_restored": "系統匣圖示登錄無法使用；已還原至 Windows 工作列且不搶佔焦點。",
        "tray.banner.fallback_kept_taskbar": "系統匣圖示無法使用；已保持最小化於 Windows 工作列。",
        "tray.banner.fallback_lost": "系統匣圖示登錄已遺失；已還原至 Windows 工作列且不搶佔焦點。",
        "tray.btn_git_help": "Git 安裝說明...",
        "tray.settings.diag_git": "Git CLI ({mode})：{path} | 狀態：{status}",
        "tray.banner.git_detected": "已驗證 Git：'{path}'（{status}），並已重新整理專案狀態。",
        "tray.banner.git_still_unavailable": "Git CLI 仍無法使用（{status}）。純資料夾專案仍可正常運作；請開啟「Git 安裝說明」查看手動設定步驟。",
        "git.guidance.window_title": "Agent Bridge — Git for Windows 安裝與修復指南",
        "git.guidance.header": "Git for Windows 手動安裝與可攜式 MinGit 指南",
        "git.guidance.language_label": "語言：",
        "git.guidance.when_needed_title": "何時可選用 Git、何時必須安裝",
        "git.guidance.when_needed_body": (
            "• 純資料夾專案（folder）：Git 為「選用」，不需安裝 Git 即可直接採用與執行一般資料夾專案。\n"
            "• Git 儲存庫與隔離工作樹（git）：建立 Git 專案、驗證 .git 中繼資料及執行隔離工作樹（worktree）必須安裝 Git for Windows (git.exe)。\n"
            "• 安全手動原則：Agent Bridge 絕不自動下載或安裝 Git，亦不修改設定檔、登錄檔、PATH 或您選定的預設專案。"
            "若既有 Git 專案顯示「Git 工具無法使用」，專案仍在磁碟上，請勿重新定位或重複註冊；請手動安裝或修復 Git 後按一下「重新檢查 Git 並重新整理」。"
        ),
        "git.guidance.status_box_title": "目前本機 Git 偵測狀態",
        "git.guidance.status_probing": "正在檢查本機 Git for Windows (git.exe)...",
        "git.guidance.status_detected": "Bridge 偵測到 Git（{mode}）：{path}（{status}）。建立工作樹時，Orca 也必須能從 PATH 找到 Git。",
        "git.guidance.btn_user_path": "加入使用者 PATH",
        "git.guidance.confirm_path": "將以下資料夾永久加到目前帳號的 Windows PATH 末端？\n\n{path}\n\n會影響此帳號之後開啟的程式。原有項目優先，系統 PATH 維持不變。",
        "git.guidance.path_added": "已加入使用者 PATH。",
        "git.guidance.path_present": "使用者 PATH 已有此項目，未重複加入。",
        "git.guidance.path_restart": "請從系統匣完全結束 Orca，再從桌面開啟。若仍找不到 Git，請登出 Windows 後再登入。重試前先確認工作樹是否已建立。",
        "git.guidance.path_error": "無法確認 Git 或儲存結果。請檢查使用者 PATH 並重新偵測 Git。",
        "git.guidance.status_missing": (
            "在安全的 PATH 與標準 Windows 安裝位置（例如 {path}）中找不到 Git for Windows (git.exe)。"
            "純資料夾專案仍可在無 Git 下正常使用。若需使用 Git 儲存庫或工作樹，請依下方說明手動安裝 Git 或解壓縮可攜式 MinGit，"
            "完成後按一下「重新檢查 Git 並重新整理」。請勿重新定位既有 Git 專案。"
        ),
        "git.guidance.status_override_missing": (
            "找不到明確指定的 Git 覆寫路徑（{source} = {path}）。Agent Bridge 採取失敗即關閉（fail-closed）保護，不會靜默退回其他 Git 執行檔。"
            "請將 {source} 指向真實的本機非重解析點 git.exe，或取消設定 {source} 後重新啟動或按一下「重新檢查 Git 並重新整理」。請勿重新定位既有 Git 專案。"
        ),
        "git.guidance.status_override_reparse": (
            "明確指定的 Git 覆寫路徑（{source} = {path}）經過符號連結或 NTFS 重解析點（junction），已被安全機制拒絕。"
            "請將 {source} 指向不含符號連結／重解析點的真實本機 git.exe 路徑，或取消設定 {source} 後重新啟動或按一下「重新檢查 Git 並重新整理」。"
        ),
        "git.guidance.status_override_invalid": (
            "明確指定的 Git 覆寫設定（{source} = {path}）無效或無法啟動（{error}）。Agent Bridge 採取失敗即關閉保護，"
            "要求指向可正常執行的本機絕對路徑非重解析點 git.exe。請修正或取消設定 {source} 後重新啟動或按一下「重新檢查 Git 並重新整理」。請勿重新定位既有 Git 專案。"
        ),
        "git.guidance.status_unlaunchable": (
            "找到候選 Git 執行檔（{path}），但無法通過驗證或正常啟動（{error}）。請確認已完整解壓縮整個 Git／MinGit 壓縮檔（切勿只單獨複製 git.exe），"
            "修復或重新安裝後按一下「重新檢查 Git 並重新整理」。請勿重新定位既有 Git 專案。"
        ),
        "git.guidance.status_timeout": (
            "驗證本機 Git CLI 時發生逾時（{error}）。請檢查防毒軟體或磁碟鎖定狀態後，按一下「重新檢查 Git 並重新整理」。請勿重新定位既有 Git 專案。"
        ),
        "git.guidance.browser_opened": (
            "已開啟 Git for Windows 官方下載頁面（{url}）。完成手動安裝後，請按一下「重新檢查 Git 並重新整理」。"
        ),
        "git.guidance.browser_failed": (
            "無法自動開啟瀏覽器（{error}）。請在瀏覽器手動開啟 {download_page_url}，完成手動安裝 Git 或可攜式 MinGit 後，"
            "按一下「重新檢查 Git 並重新整理」。"
        ),
        "git.guidance.instructions_box_title": "單一使用者可攜式 MinGit 與官方手動安裝步驟（免系統管理員／不改系統 PATH）",
        "git.guidance.instructions_body": (
            "官方下載頁面（固定 HTTPS，僅於使用者點擊時開啟）：{url}\n\n"
            "方式 A — 單一使用者可攜式 MinGit（建議：免系統管理員權限、免安裝程式、不修改系統 PATH）：\n"
            "1. 開啟官方發行頁，展開 Assets（附件），依 Windows 架構下載 MinGit ZIP。例如 x64 請選 MinGit-<版本>-64-bit.zip。解壓縮前，先比對同頁列出的 SHA-256。\n"
            "2. 檢查 %LOCALAPPDATA%\\Programs\\Git（此 Windows 使用者的實際目標路徑：{path}）。請確認該目標資料夾「尚不存在」或「完全為空」"
            "——切勿覆寫或合併至既有非空資料夾。\n"
            "3. 將驗證過的官方 MinGit ZIP 完整解壓縮至空的 %LOCALAPPDATA%\\Programs\\Git，使 %LOCALAPPDATA%\\Programs\\Git\\cmd\\git.exe 存在且保留所有子目錄結構"
            "（切勿只複製 git.exe、勿使用符號連結／junction，亦不需修改系統 PATH 或登錄檔）。\n"
            "4. 按一下下方「重新檢查 Git 並重新整理」。即使程序 PATH 未變更，Agent Bridge 也會自動驗證 %LOCALAPPDATA%\\Programs\\Git\\cmd\\git.exe "
            "並恢復專案狀態，不會更改您選定的預設專案或造成路由錯誤。\n\n"
            "方式 B — 標準 Git for Windows 安裝程式：\n"
            "• 由系統管理員安裝於 %ProgramFiles%\\Git\\cmd\\git.exe 的標準版本同樣可於重新檢查時自動偵測。"
            "請避免以提權安裝程式強制指定 %LOCALAPPDATA% 路徑（可能將個人設定檔路徑寫入全機系統 PATH）。若安裝於其他自訂資料夾，請將 <資料夾>\\cmd 加入使用者 PATH 後重新啟動 Agent Bridge。"
        ),
        "git.guidance.btn_open_download": "開啟官方 Git 下載頁面",
        "git.guidance.btn_recheck": "重新檢查 Git 並重新整理",
        "git.guidance.btn_close": "關閉",
    },
    "ja": {
        # --- Preceding Orca Setup & Recovery Flow ---
        "orca.setup.window_title": "Agent Bridge — Orca 初回セットアップと検出",
        "orca.setup.header_missing": "コーディングエージェントの作業を実行するには Orca が必要です",
        "orca.setup.header_disappeared": "以前の場所で Orca が見つかりませんでした",
        "orca.setup.header_ready": "Orca CLI はインストール済みで設定されています",
        "orca.setup.language_label": "言語:",
        "orca.setup.intro": (
            "Agent Bridge は Orca を通じてローカルのコーディングエージェントを実行します。"
            "確認なしにインストーラーやブラウザーを起動することはなく、インストールは常に標準 Windows ユーザーとして対話的に実行されます。"
        ),
        "orca.setup.source_box_title": "検証済みの公式 Orca Windows 配布元",
        "orca.setup.source_summary": (
            "発行元: {publisher}（コード署名: {signing_publisher}）\n"
            "公式ダウンロードページ: {download_page_url}\n"
            "公式 Windows インストーラー ({architecture}): {installer_url}"
        ),
        "orca.setup.consent_title": "公式 Orca インストーラーのダウンロード確認",
        "orca.setup.consent_prompt": (
            "公式 Orca Windows インストーラー ({installer_filename}) を次からダウンロードしますか？\n"
            "{installer_url}\n\n"
            "Agent Bridge は {manifest_url} と照合して SHA-512 チェックサムを検証し、"
            "サイレントオプションや管理者昇格なしで対話型 Windows インストーラーを開きます。続行しますか？"
        ),
        "orca.setup.status_box_title": "現在の検出・準備状況",
        "orca.setup.status_already_installed": "Orca を検出しました ({mode}): {path} | ランタイム: {runtime_status}",
        "orca.setup.status_not_running": (
            "Orca は {path} にインストールされていますが、ローカルランタイムがまだ起動していません。"
            "この Windows ユーザーで Orca を起動してから「今すぐ再検出」をクリックしてください。"
        ),
        "orca.setup.status_starting": (
            "{path} の Orca は起動中または再起動中のため、ローカル CLI ランタイムがまだ準備できていません。"
            "起動完了を待ってから「今すぐ再検出」をクリックしてください（重複起動は不要です）。"
        ),
        "orca.setup.status_timeout": (
            "{path} の 'orca status' 応答がタイムアウトしました。システム負荷により初期化中の可能性があります。"
            "しばらく待ってから「今すぐ再検出」をクリックしてください。"
        ),
        "orca.setup.status_unreachable": (
            "{path} に Orca CLI がありますが、ローカルランタイムに接続できませんでした ({runtime_status})。"
            "この Windows ユーザーで Orca が開いているか確認し、応答しない場合は再起動後に「今すぐ再検出」をクリックしてください。"
        ),
        "orca.setup.status_access_denied": (
            "{path} を通じたローカル Orca ランタイムへのアクセスが拒否されました ({runtime_status})。"
            "Orca を所有する同じ標準（非昇格）Windows ユーザーで実行してください（自動再起動や管理者昇格は行わないでください）。"
        ),
        "orca.setup.status_invalid_response": (
            "{path} の実行ファイルから有効な Orca CLI ステータス応答が得られませんでした ({runtime_status})。"
            "公式 Orca インストールの resources\\bin\\orca.exe が選択されているか確認してください。"
        ),
        "orca.setup.status_probing": (
            "ローカル Orca CLI とランタイムの準備状況を確認しています（起動中の場合は短時間再試行します）..."
        ),
        "orca.setup.status_absent": (
            "この Windows アカウントで Orca CLI (orca.exe) が検出されませんでした。"
            "下の公式配布元から Orca をインストールするか、既存の orca.exe パスを選択してください。"
        ),
        "orca.setup.status_disappeared": (
            "'{path}' に Orca が存在しません。Orca を再インストールするか、標準／登録済みの場所へ移動した場合は"
            "「今すぐ再検出」をクリックするか、新しい orca.exe パスを手動で選択してください。"
        ),
        "orca.setup.status_invalid_path": "設定された Orca パスが無効です: {error}",
        "orca.setup.status_downloading": "GitHub Releases から公式 Orca インストーラーをダウンロードして検証しています...",
        "orca.setup.status_installer_launched": (
            "公式 Orca インストーラーを対話モードで開きました。Orca インストーラー画面でセットアップを完了し、"
            "完了後に「今すぐ再検出」をクリックしてください。"
        ),
        "orca.setup.status_installer_finished_retry": (
            "インストーラーは終了しましたが orca.exe はまだ検出されていません（終了コード {exit_code}）。"
            "カスタムフォルダーを選んだ場合は下で orca.exe を参照するか、「今すぐ再検出」をクリックしてください。"
        ),
        "orca.setup.status_browser_opened": (
            "公式ダウンロードページ ({url}) を開きました。公式 Orca インストーラーの実行後、「今すぐ再検出」をクリックしてください。"
        ),
        "orca.setup.status_offline_failed": (
            "公式 Orca インストーラーをダウンロードできませんでした ({error})。ネットワーク接続を確認し、オンライン時に "
            "{download_page_url} を開くか、ローカルの orca.exe を参照してから「今すぐ再検出」をクリックしてください。"
        ),
        "orca.setup.status_integrity_failed": (
            "ダウンロードしたファイルが公式 SHA-512 マニフェストと一致しなかったため、実行せずに削除しました ({error})。"
            "再試行するか {download_page_url} から直接ダウンロードしてください。"
        ),
        "orca.setup.status_setup_error": (
            "Orca セットアップの準備または実行に失敗しました ({error})。ローカルパスや権限を修正して再試行するか、"
            "ブラウザーで {download_page_url} を開くか、既存の orca.exe を参照して「今すぐ再検出」をクリックしてください。"
        ),
        "orca.setup.status_retry_succeeded": "{path} で Orca を検出しました（ランタイム: {runtime_status}）。",
        "orca.setup.status_still_missing": (
            "標準または登録済みの Windows の場所で Orca CLI (orca.exe) がまだ見つかりません。"
            "Orca のインストールを完了するか、手動で orca.exe パスを選択してください。"
        ),
        "orca.setup.status_manual_saved": "手動の Orca CLI パスを保存しました: {path}（ランタイム: {runtime_status}）。",
        "orca.setup.status_canceled": "Orca セットアップをキャンセルしました。後からいつでも再検出や設定を行えます。",
        "orca.setup.status_orca_launching": "'orca open' で Orca デスクトップの起動を要求しました。起動後に「今すぐ再検出」をクリックしてください。",
        "orca.setup.status_orca_post_launch_probing": (
            "'orca open' で Orca デスクトップの起動を要求しました。ローカルランタイムの準備状況を自動確認しています..."
        ),
        "orca.setup.manual_box_title": "別のフォルダーにインストール済みですか？ orca.exe を手動選択",
        "orca.setup.manual_label": "orca.exe パス:",
        "orca.setup.file_dialog_title": "ローカルの Orca CLI 実行ファイル (orca.exe) を選択",
        "orca.setup.file_filter_exe": "Orca CLI 実行ファイル",
        "orca.setup.file_filter_all": "すべてのファイル",
        "orca.setup.btn_download_installer": "公式インストーラーをダウンロードして開く...",
        "orca.setup.btn_open_download_page": "公式ダウンロードページを開く",
        "orca.setup.btn_open_releases_page": "全ビルド (GitHub Releases)",
        "orca.setup.btn_retry_discovery": "今すぐ再検出",
        "orca.setup.btn_browse_manual": "参照...",
        "orca.setup.btn_use_manual": "手動パスを使用",
        "orca.setup.btn_start_orca": "Orca を起動",
        "orca.setup.btn_done": "完了 / 続行",
        "orca.setup.btn_cancel": "キャンセル / 後で行う",
        "orca.setup.console_choose_action": "操作を選択してください:",
        "orca.setup.console_interactive_note": "（対話形式・非サイレント）",
        "orca.setup.console_selection_prompt": "選択 [1-5]: ",
        "orca.setup.console_confirm_download": "公式 {installer_filename} をダウンロードして対話モードで起動しますか？ [y/N]: ",
        "orca.setup.console_manual_prompt": "orca.exe のローカル絶対パスを入力してください: ",
        "orca.setup.empty_path_error": "パスが空です",
        "orca.setup.launch_failed_error": "起動に失敗しました",
        "orca.recovery.box_title": "初期設定または Orca の復旧が必要です",
        "orca.recovery.banner_uninitialized": (
            "ユーザーごとの初期設定が未完了です（または設定エラーがあります）。下からユーザー状態を初期化し、Orca を設定してください。"
        ),
        "orca.recovery.banner_missing": (
            "Orca CLI (orca.exe) が未インストールまたは未検出です。「ガイド付き Orca セットアップ」を使うか、"
            "公式ダウンロードページ ({url}) を開き、インストール後に再検出または orca.exe を参照してください。"
        ),
        "orca.recovery.banner_disappeared": (
            "'{path}' から Orca が見つからなくなりました。公式配布元 ({url}) から再インストールするか、"
            "「今すぐ再検出」をクリックするか、移動先の orca.exe を参照してください。"
        ),
        "orca.recovery.banner_config_error": (
            "起動設定の確認が必要です ({error})。下からユーザー設定を再初期化するか、有効な orca.exe パスを選択してください。"
        ),
        "orca.recovery.banner_not_running": (
            "Orca は '{path}' にインストールされていますが、ローカルランタイムが起動していません。"
            "この Windows ユーザーで Orca を起動（または「ガイド付き Orca セットアップ」を開く）してから「今すぐ再検出」をクリックしてください。"
        ),
        "orca.recovery.banner_starting": (
            "'{path}' の Orca は現在起動中または再起動中です。"
            "ローカルランタイムの初期化完了まで数秒待ってから「今すぐ再検出」をクリックしてください。"
        ),
        "orca.recovery.banner_timeout": (
            "'{path}' の Orca ステータス確認がタイムアウトしました。"
            "読み込み中の場合は少し待ってから「今すぐ再検出」をクリックしてください。"
        ),
        "orca.recovery.banner_unreachable": (
            "'{path}' からローカル Orca ランタイムに接続できません ({runtime_status})。"
            "この Windows ユーザーで Orca が開いていることを確認し、「今すぐ再検出」をクリックしてください。"
        ),
        "orca.recovery.banner_access_denied": (
            "'{path}' 経由のローカル Orca ランタイムへのアクセスが拒否されました ({runtime_status})。"
            "同じ標準（非昇格）Windows ユーザーで実行し、アカウントやサンドボックス権限を確認してください。"
        ),
        "orca.recovery.banner_invalid_response": (
            "設定された Orca 実行ファイル '{path}' が無効なステータス応答を返しました ({runtime_status})。"
            "公式 Orca インストールの resources\\bin\\orca.exe を選択してください。"
        ),
        "orca.recovery.btn_init_config": "ユーザー設定を初期化",
        "orca.recovery.btn_guided_setup": "ガイド付き Orca セットアップ...",
        "mcp.auth.btn_copy_url": "MCP エンドポイント URL をコピー",
        "mcp.auth.btn_copy_token": "Bearer トークンをクリップボードにコピー",
        "mcp.auth.copied_url": "MCP URL をクリップボードにコピーしました: {url}",
        "mcp.auth.copied_token": (
            "現在の Windows ユーザーの DPAPI Bearer トークンをクリップボードにコピーしました（平文は画面表示・ログ出力されません）。"
        ),
        # --- Tray Status & Settings UI ---
        "tray.window_title": "Agent Bridge — ステータスと設定",
        "tray.header_title": "Agent Bridge — Windows トレイステータス",
        "tray.tooltip_default": "Agent Bridge トレイステータス",
        "tray.tooltip_starting": "Agent Bridge — ステータス監視を起動中",
        "tray.tooltip_srv_running": "MCP 稼働中",
        "tray.tooltip_srv_idle": "MCP 待機中",
        "tray.tooltip_ws_unselected": "未選択",
        "tray.tooltip_format": "Agent Bridge（{server_status}）| 実行:{running} 待機:{queued} 完了:{completed} | 既定:{workspace}",
        "tray.menu_open": "Agent Bridge ステータスを開く",
        "tray.menu_minimize": "トレイに最小化",
        "tray.menu_refresh": "今すぐステータスを更新",
        "tray.menu_delivery_pinned": "Mammouth 配信: ON（環境変数で固定）",
        "tray.menu_delivery_disable": "Mammouth 配信を無効化（プル専用に切替）",
        "tray.menu_delivery_enable": "Mammouth 配信を有効化",
        "tray.menu_exit": "トレイ UI を終了（バックグラウンドジョブは継続）",
        "tray.btn_refresh": "今すぐ更新",
        "tray.btn_minimize_tray": "トレイに最小化",
        "tray.btn_minimize_taskbar": "タスクバーに最小化",
        "tray.btn_exit": "トレイ UI を終了",
        "tray.summary_service_checking": "バックエンド MCP: 確認中...",
        "tray.summary_workspace_checking": "選択中の既定ワークスペース: 確認中...",
        "tray.summary_delivery_checking": "Mammouth 配信: 確認中...",
        "tray.summary_service_running": "バックエンド MCP: 稼働中 ({mcp_url}, server-lease={lease_state})",
        "tray.summary_service_idle": "バックエンド MCP: 待機中 / 停止 ({mcp_url})",
        "tray.lease_held": "保持中",
        "tray.lease_free": "空き",
        "tray.summary_workspace_unselected": "選択中の既定ワークスペース: 未選択（セットアップ状態 — プロジェクトを選択するか target_project を指定）",
        "tray.summary_workspace_selected": "選択中の既定ワークスペース: {display_name} [{availability}] — {path} ({source})",
        "tray.summary_delivery_on": "Mammouth 配信: ON（{count} 件のチャット、connector='{connector}'）",
        "tray.summary_delivery_off": "Mammouth 配信: OFF（ID プル専用）",
        "tray.summary_delivery_pinned_suffix": " [環境変数で固定]",
        "tray.tab_orders": "オーダーとジョブ状態",
        "tray.tab_projects": "プロジェクトと既定ワークスペース",
        "tray.tab_settings": "Mammouth 配信と設定",
        "tray.orders.counts_initial": "オーダー: 0",
        "tray.orders.counts_summary": (
            "合計: {total}  |  実行中: {running}  |  待機中: {queued}  |  "
            "完了: {completed}  |  失敗: {failed}  |  不明: {unknown}  |  "
            "旧形式保留: {ambiguous_hold}  |  ログイン待ち: {waiting_login}  |  "
            "会話バインド: {conv_count}"
        ),
        "tray.orders.filter_label": "フィルター:",
        "tray.orders.filter_all": "すべて",
        "tray.orders.filter_active": "進行中",
        "tray.orders.filter_completed": "完了",
        "tray.orders.filter_failed_or_unknown": "失敗 / 不明",
        "tray.orders.filter_attention": "要確認",
        "tray.orders.col_job_id": "ジョブ ID",
        "tray.orders.col_status": "状態",
        "tray.orders.col_project": "プロジェクト",
        "tray.orders.col_workspace": "選択ワークスペース",
        "tray.orders.col_routing": "ルーティング",
        "tray.orders.col_agent": "エージェント / モデル",
        "tray.orders.col_delivery": "モード",
        "tray.orders.col_mammouth": "Mammouth 通知",
        "tray.orders.detail_box_title": "選択オーダー詳細・固定ワークスペース・原文レポート",
        "tray.orders.empty_message": "orders.sqlite3 に一致するオーダーはありません。",
        "tray.orders.conv_bindings_header": "有効な会話別ワークスペース設定:",
        "tray.orders.detail_line_job": "ジョブ ID: {job_id}   |   状態: {status}   |   リクエストキー: {request_key}",
        "tray.orders.detail_line_project": "プロジェクト: {project_display} (caller='{caller}')   |   ルーティング元: {routing_source}",
        "tray.orders.detail_line_workspace": "固定ワークスペース: {workspace}",
        "tray.orders.detail_line_orca_ids": "Orca ID: project_id={project_id}  repo_id={repo_id}  workspace_id={workspace_id}  selector={selector}",
        "tray.orders.detail_line_agent": "エージェント: {agent}  model={model}  effort={effort}",
        "tray.orders.detail_default_value": "(既定)",
        "tray.orders.detail_line_delivery": "配信モード: {delivery_mode}   |   Mammouth 通知: {mammouth_status}",
        "tray.orders.detail_line_conversation": "会話ハンドル: {conversation_id}",
        "tray.orders.detail_line_run": "Orca Run / Task / Dispatch: {run_id} / {task_id} / {dispatch_id}",
        "tray.orders.detail_line_continuation": "手動継続: {count} 回試行、最新={latest_state}",
        "tray.orders.detail_line_continuation_followup": ", followUp={followup_dispatch_id}",
        "tray.orders.detail_line_action": "必要な操作: {action}",
        "tray.orders.detail_report_header": "ワーカー原文レポート:",
        "tray.orders.detail_prompt_preview": "タスクプロンプト概要: {preview}",
        "tray.status.queued": "待機中",
        "tray.status.running": "実行中",
        "tray.status.completed": "完了",
        "tray.status.failed": "失敗",
        "tray.status.unknown": "不明",
        "tray.status.queued_hold": "待機中（保留）",
        "tray.status.running_login": "実行中（ログイン待ち）",
        "tray.workspace.ambiguous_hold": "（保留 — プロジェクト要確認）",
        "tray.workspace.legacy": "（レガシー）",
        "tray.avail.available": "利用可能",
        "tray.avail.disappeared": "見つかりません",
        "tray.avail.unselected": "未選択",
        "tray.avail.tool_unavailable": "Git ツール利用不可",
        "tray.base_status.ready": "準備完了",
        "tray.base_status.missing": "見つかりません",
        "tray.base_status.not_configured": "未設定",
        "tray.source.user_default": "全体既定",
        "tray.source.legacy_env_workspace": "環境変数ワークスペース",
        "tray.projects.base_box_title": "プロジェクト基準ディレクトリー (projects-config.json)",
        "tray.projects.base_path_label": "基準パス:",
        "tray.projects.create_if_missing": "存在しない場合は作成",
        "tray.projects.btn_save_base": "基準を保存",
        "tray.projects.base_status_checking": "状態: 確認中...",
        "tray.projects.base_status_line": "基準ディレクトリー状態: {status}  |  設定ファイル: {config_path}",
        "tray.projects.default_box_title": "全体既定プロジェクト / 選択ワークスペース",
        "tray.projects.default_unselected": "全体既定プロジェクトはまだ選択されていません。下の登録済みプロジェクトを選ぶか、取り込み／新規作成してください。",
        "tray.projects.default_detail_line1": "名前: {name}  |  種別: {kind}  |  状態: {availability}",
        "tray.projects.default_detail_line2": "プロジェクト ID: {project_id}  |  ワークスペース ID: {workspace_id}",
        "tray.projects.default_detail_line3": "パス: {path}",
        "tray.projects.default_relocation": "再配置が必要: {prompt}",
        "tray.projects.default_tool_unavailable": (
            "Git ツールの修復が必要（プロジェクトは元の場所に存在 — 再配置不要）: {prompt}"
        ),
        "git.tool.not_found": (
            "Git プロジェクト '{display_name}' は '{path}' に存在しますが、Git for Windows (git.exe) が見つかりません。"
            "Git for Windows をインストールまたは復元して cmd フォルダーを PATH に追加し、Agent Bridge を更新または"
            "再起動してください（プロジェクトの再配置や再登録は行わないでください）。"
        ),
        "git.tool.timeout": (
            "Git プロジェクト '{display_name}' は '{path}' に存在しますが、リポジトリー確認中に Git CLI がタイムアウトしました。"
            "ローカル Git の応答（ウイルス対策やディスクロックなど）を確認し、Agent Bridge を更新または再起動してください"
            "（プロジェクトの再配置や再登録は行わないでください）。"
        ),
        "git.tool.unlaunchable": (
            "Git プロジェクト '{display_name}' は '{path}' に存在しますが、Git CLI を正常に起動できませんでした。"
            "Git for Windows を修復または再インストールしてから、Agent Bridge を更新または再起動してください"
            "（プロジェクトの再配置や再登録は行わないでください）。"
        ),
        "git.tool.override_invalid": (
            "Git プロジェクト '{display_name}' は '{path}' に存在しますが、明示的な Git 実行ファイル指定 (BRIDGE_GIT_EXE) "
            "が無効または再解析ポイントを指しています。実在するローカルの git.exe を使うよう修正または解除し、"
            "Agent Bridge を更新してください（プロジェクトの再配置は行わないでください）。"
        ),
        "tray.projects.list_box_title": "登録済みのローカル Orca プロジェクト",
        "tray.projects.col_name": "プロジェクト名",
        "tray.projects.col_kind": "種別",
        "tray.projects.col_availability": "状態",
        "tray.projects.col_default": "全体既定",
        "tray.projects.col_project_id": "Orca プロジェクト ID",
        "tray.projects.col_workspace_id": "ワークスペース ID",
        "tray.projects.col_path": "ローカルパス",
        "tray.projects.default_yes": "はい",
        "tray.projects.btn_set_default": "選択を全体既定に設定",
        "tray.projects.adopt_label": "取り込みパス:",
        "tray.projects.btn_adopt": "プロジェクトを取り込む",
        "tray.projects.new_git_label": "新規 Git 名:",
        "tray.projects.btn_create_base": "基準内に作成",
        "tray.projects.relocate_label": "紛失プロジェクトの移動先パス:",
        "tray.projects.btn_relocate": "選択を再配置",
        "tray.settings.lang_box_title": "表示言語（ユーザーごとの設定）",
        "tray.settings.lang_label": "UI 言語:",
        "tray.settings.lang_auto_option": "自動（Windows の言語 — {detected}）",
        "tray.settings.lang_hint": "即時に反映され user-config.json に保存されます。MCP キー、ID、パス、モデル出力は変更されません。",
        "tray.settings.delivery_box_title": "Mammouth 元チャット自動配信スイッチ (user-config.json + delivery-config.json)",
        "tray.settings.delivery_checkbox": "Mammouth 元チャットへの完了配信を有効化（OFF の場合はプル専用）",
        "tray.settings.btn_save_delivery": "Mammouth 配信設定を保存",
        "tray.settings.connector_label": "コネクター名:",
        "tray.settings.readiness_line": "モジュール: {modules} | Playwright: {playwright}",
        "tray.settings.readiness_ok": "OK",
        "tray.settings.readiness_missing": "不足",
        "tray.settings.readiness_installed": "インストール済み",
        "tray.settings.readiness_not_installed": "未インストール",
        "tray.settings.chats_prompt": "設定済み Mammouth チャット URL（1〜10 件の正規 https://mammouth.ai/app/a/<workspace>/c/<id> URL、1 行 1 件）:",
        "tray.settings.orca_box_title": "Orca CLI とユーザー別ランタイム設定",
        "tray.settings.orca_manual_label": "手動 orca.exe パス:",
        "tray.settings.btn_orca_auto": "Orca を自動検出",
        "tray.settings.diag_box_title": "共有認証 (CurrentUser DPAPI)・パス・対処可能な診断（機密非表示）",
        "tray.settings.diag_platform": "プラットフォーム: {platform} | Python {python_version} | Tk {tk_version}",
        "tray.settings.diag_desktop": "Win32 デスクトップ: {window_station}\\{desktop_name} (shell_tray_present={shell_tray_present}, tray_registered={tray_registered}, surface={surface})",
        "tray.settings.diag_language": "UI 言語: {effective} (setting={configured}, source={source})",
        "tray.settings.diag_user_config": "ユーザー設定ファイル: {path}",
        "tray.settings.diag_unconfigured": "（未設定 — 保存時に初期化されます）",
        "tray.settings.diag_state_dir": "状態ディレクトリー: {state_dir} (external={external})",
        "tray.settings.diag_dpapi": "DPAPI 資格情報 (bearer.dpapi): status={status} (valid_for_current_user={valid})",
        "tray.settings.diag_orca": "Orca CLI ({mode}): {path} | ランタイム: {runtime_status}",
        "tray.settings.diag_not_found": "未検出",
        "tray.settings.diag_issues_header": "現在の診断・警告:",
        "tray.settings.diag_action_prefix": "対処: {action}",
        "tray.settings.diag_no_issues": "診断: 設定またはランタイムの問題は検出されませんでした。",
        "tray.banner.lang_saved": "UI 言語設定を保存しました: {display_name}。",
        "tray.banner.lang_error": "UI 言語設定エラー: {error}",
        "tray.banner.projects_base_saved": "projects_base を保存しました: {projects_base} (created={created})。",
        "tray.banner.projects_base_error": "プロジェクト基準パスエラー: {error}",
        "tray.banner.select_project_first": "先に一覧から登録済みプロジェクトを選択してください。",
        "tray.banner.default_project_saved": "全体既定プロジェクトを '{display_name}' ({path}) に設定しました。",
        "tray.banner.default_project_error": "既定プロジェクト設定エラー: {error}",
        "tray.banner.adopt_path_required": "取り込む既存のローカルフォルダーまたは Git リポジトリーのパスを入力してください。",
        "tray.banner.adopt_saved": "'{display_name}' ({kind}) を '{path}' から取り込みました。",
        "tray.banner.adopt_error": "プロジェクト取り込みエラー: {error}",
        "tray.banner.create_name_required": "projects_base 配下に作成する新規プロジェクトフォルダー名を入力してください。",
        "tray.banner.create_saved": "新規 Git プロジェクト '{display_name}' を '{path}' に作成しました。",
        "tray.banner.create_error": "プロジェクト作成エラー: {error}",
        "tray.banner.relocate_required": "見つからないプロジェクトを選択し、移動先のパスを入力してください。",
        "tray.banner.relocate_saved": "'{display_name}' を '{path}' へ再配置しました。",
        "tray.banner.relocate_error": "プロジェクト再配置エラー: {error}",
        "tray.banner.delivery_state_enabled": "有効",
        "tray.banner.delivery_state_disabled": "無効（プル専用）",
        "tray.banner.delivery_saved": "Mammouth 配信設定を保存しました: {state}。",
        "tray.banner.delivery_error": "Mammouth 配信設定エラー: {error}",
        "tray.banner.delivery_toggle_error": "Mammouth 配信切替エラー: {error}",
        "tray.banner.orca_path_required": "orca.exe へのローカル絶対パスを入力してください。",
        "tray.banner.orca_manual_saved": "手動 Orca CLI パスを保存しました: {path}",
        "tray.banner.orca_path_error": "Orca パスエラー: {error}",
        "tray.banner.orca_auto_saved": "Orca CLI を自動検出に戻しました ({path})。",
        "tray.banner.orca_auto_not_found": "未検出",
        "tray.banner.orca_auto_error": "Orca 自動検出エラー: {error}",
        "tray.banner.init_config_saved": "'{path}' にユーザー設定を初期化しました。",
        "tray.banner.init_config_error": "設定初期化エラー: {error}",
        "tray.banner.orca_retry_error": "Orca 再検出エラー: {error}",
        "tray.banner.copy_url_error": "MCP URL コピーエラー: {error}",
        "tray.banner.copy_token_error": "Bearer トークンコピーエラー: {error}",
        "tray.banner.fallback_unavailable": "システムトレイアイコンが利用できないため、非表示にせず Windows タスクバーへ最小化しました（終了するには「トレイ UI を終了」を使用してください）。",
        "tray.banner.fallback_restored": "システムトレイアイコンの登録が利用できないため、フォーカスを奪わずに Windows タスクバーへ復元しました。",
        "tray.banner.fallback_kept_taskbar": "システムトレイアイコンが利用できないため、Windows タスクバーに最小化したまま維持します。",
        "tray.banner.fallback_lost": "システムトレイアイコンの登録が失われたため、フォーカスを奪わずに Windows タスクバーへ復元しました。",
        "tray.btn_git_help": "Git 導入案内...",
        "tray.settings.diag_git": "Git CLI ({mode}): {path} | 状態: {status}",
        "tray.banner.git_detected": "Git を確認しました: '{path}' ({status})。プロジェクト状態を更新しました。",
        "tray.banner.git_still_unavailable": "Git CLI はまだ利用できません ({status})。フォルダのみのプロジェクトは引き続き利用可能です。手動導入は「Git 導入案内」をご確認ください。",
        "git.guidance.window_title": "Agent Bridge — Git for Windows 導入・復旧ガイド",
        "git.guidance.header": "Git for Windows 手動セットアップとポータブル MinGit ガイド",
        "git.guidance.language_label": "言語:",
        "git.guidance.when_needed_title": "Git が任意のケースと必須のケース",
        "git.guidance.when_needed_body": (
            "• フォルダのみのプロジェクト (folder): Git は「任意」です。Git なしで通常のフォルダをそのまま利用できます。\n"
            "• Git リポジトリと分離ワークツリー (git): Git リポジトリの新規作成、.git メタデータの検証、分離ワークツリー作業／レビューには Git for Windows (git.exe) が「必須」です。\n"
            "• 安全な手動ポリシー: Agent Bridge は Git の自動ダウンロードや自動インストールを一切行わず、設定・レジストリ・PATH・選択済みプロジェクトも変更しません。"
            "既存の Git プロジェクトが「Git ツール利用不可」と表示されても再配置や再登録は行わず、Git を手動で導入・修復してから「Git を再確認して更新」をクリックしてください。"
        ),
        "git.guidance.status_box_title": "現在のローカル Git 検出状態",
        "git.guidance.status_probing": "ローカルの Git for Windows (git.exe) を確認しています...",
        "git.guidance.status_detected": "Bridge が Git を検出しました ({mode}): {path} ({status})。ワークツリーには Orca の PATH にも Git が必要です。",
        "git.guidance.btn_user_path": "ユーザー PATH に追加",
        "git.guidance.confirm_path": "次のフォルダーを Windows のユーザー PATH の末尾に永続的に追加しますか？\n\n{path}\n\nこのアカウントで新たに開くアプリに影響します。既存の項目が優先され、システム PATH は変わりません。",
        "git.guidance.path_added": "ユーザー PATH に追加しました。",
        "git.guidance.path_present": "ユーザー PATH に登録済みです。重複追加はありません。",
        "git.guidance.path_restart": "トレイから Orca を完全に終了し、デスクトップから開いてください。Git が見つからない場合は再サインインしてください。再試行前に既存のワークツリーを確認してください。",
        "git.guidance.path_error": "Git の確認または保存に失敗しました。ユーザー PATH を確認し、Git を再検出してください。",
        "git.guidance.status_missing": (
            "安全な PATH または標準の Windows インストール先 ({path} など) に Git for Windows (git.exe) が見つかりませんでした。"
            "フォルダのみのプロジェクトは Git なしで引き続き動作します。Git リポジトリやワークツリーを使うには、下記の手順で手動導入またはポータブル MinGit を展開し、"
            "「Git を再確認して更新」をクリックしてください。既存の Git プロジェクトは再配置しないでください。"
        ),
        "git.guidance.status_override_missing": (
            "明示的な Git 上書きパス ({source} = {path}) が見つかりません。Agent Bridge はフェイルクローズで動作し、別の Git へ暗黙にフォールバックしません。"
            "{source} を実在するローカルの非リパース git.exe に修正するか {source} を解除してから、再起動または「Git を再確認して更新」をクリックしてください。既存の Git プロジェクトは再配置しないでください。"
        ),
        "git.guidance.status_override_reparse": (
            "明示的な Git 上書きパス ({source} = {path}) はシンボリックリンクまたは NTFS リパースポイントを経由しているため拒否されました。"
            "シンボリックリンク／ジャンクションを含まない実在のローカル git.exe を {source} に指定するか {source} を解除してから、再起動または「Git を再確認して更新」をクリックしてください。"
        ),
        "git.guidance.status_override_invalid": (
            "明示的な Git 上書き設定 ({source} = {path}) が無効または起動不能です ({error})。Agent Bridge はフェイルクローズで動作し、"
            "正常に動作するローカル絶対パスの非リパース git.exe を要求します。{source} を修正または解除してから、再起動または「Git を再確認して更新」をクリックしてください。既存の Git プロジェクトは再配置しないでください。"
        ),
        "git.guidance.status_unlaunchable": (
            "候補の Git 実行ファイル ({path}) を検証または正常起動できませんでした ({error})。Git / MinGit アーカイブ全体が完全に展開されていることを確認し "
            "(git.exe だけをコピーしないでください)、修復または再導入後に「Git を再確認して更新」をクリックしてください。既存の Git プロジェクトは再配置しないでください。"
        ),
        "git.guidance.status_timeout": (
            "ローカル Git CLI の検証がタイムアウトしました ({error})。ウイルス対策ソフトやディスクロックを確認してから「Git を再確認して更新」をクリックしてください。"
            "既存の Git プロジェクトは再配置しないでください。"
        ),
        "git.guidance.browser_opened": (
            "公式 Git for Windows ダウンロードページ ({url}) を開きました。手動セットアップ完了後に「Git を再確認して更新」をクリックしてください。"
        ),
        "git.guidance.browser_failed": (
            "ブラウザーを自動で開けませんでした ({error})。ブラウザーで {download_page_url} を手動で開き、"
            "Git またはポータブル MinGit の手動セットアップ後に「Git を再確認して更新」をクリックしてください。"
        ),
        "git.guidance.instructions_box_title": "ユーザー単位のポータブル MinGit と公式手動導入手順 (管理者権限不要・システム PATH 変更なし)",
        "git.guidance.instructions_body": (
            "公式ダウンロードページ (固定 HTTPS・ユーザーのクリック時のみ開きます): {url}\n\n"
            "手順 A — ユーザー単位のポータブル MinGit (推奨: 管理者権限不要・インストーラー不要・マシン PATH 変更なし):\n"
            "1. 公式リリースページで Assets を開き、Windows の種類に合う MinGit ZIP をダウンロードします。x64 の場合は MinGit-<version>-64-bit.zip です。展開前に同じページの SHA-256 と照合してください。\n"
            "2. %LOCALAPPDATA%\\Programs\\Git (このユーザーの展開先: {path}) を確認します。対象フォルダが「未作成」または「完全に空」であることを確認してください"
            "（既存の空でないフォルダへの上書きやマージは絶対に行わないでください）。\n"
            "3. 検証済みの公式 MinGit ZIP を空の %LOCALAPPDATA%\\Programs\\Git にそのまま展開し、%LOCALAPPDATA%\\Programs\\Git\\cmd\\git.exe と全サブフォルダが揃う状態にします"
            "（git.exe 単体のコピーやシンボリックリンク／ジャンクションは不可。マシン PATH やレジストリの変更は不要です）。\n"
            "4. 下の「Git を再確認して更新」をクリックします。プロセスの PATH が変更されていなくても %LOCALAPPDATA%\\Programs\\Git\\cmd\\git.exe を自動検証し、"
            "選択済みプロジェクトを変えずにプロジェクト状態を復旧します。\n\n"
            "手順 B — 標準の Git for Windows インストーラー:\n"
            "• %ProgramFiles%\\Git\\cmd\\git.exe への標準インストールも再確認で自動検出されます。昇格インストーラーで %LOCALAPPDATA% を指定することは避けてください "
            "(マシン全体の PATH にユーザーパスが書き込まれる恐れがあります)。任意のカスタム先へ導入した場合は <フォルダ>\\cmd をユーザー PATH に追加して Agent Bridge を再起動してください。"
        ),
        "git.guidance.btn_open_download": "公式 Git ダウンロードページを開く",
        "git.guidance.btn_recheck": "Git を再確認して更新",
        "git.guidance.btn_close": "閉じる",
    },
    "es": {
        # --- Preceding Orca Setup & Recovery Flow ---
        "orca.setup.window_title": "Agent Bridge — Configuración inicial y detección de Orca",
        "orca.setup.header_missing": "Se requiere Orca para ejecutar órdenes de agentes de código",
        "orca.setup.header_disappeared": "No se encontró Orca en su ubicación anterior",
        "orca.setup.header_ready": "Orca CLI está instalado y configurado",
        "orca.setup.language_label": "Idioma:",
        "orca.setup.intro": (
            "Agent Bridge envía tareas a agentes locales a través de Orca. Ningún instalador ni acción del "
            "navegador se ejecuta sin su confirmación, y la instalación siempre es interactiva con su usuario estándar de Windows."
        ),
        "orca.setup.source_box_title": "Origen oficial verificado de Orca para Windows",
        "orca.setup.source_summary": (
            "Editor: {publisher} (firma de código: {signing_publisher})\n"
            "Página oficial de descarga: {download_page_url}\n"
            "Instalador oficial para Windows ({architecture}): {installer_url}"
        ),
        "orca.setup.consent_title": "Confirmar descarga del instalador oficial de Orca",
        "orca.setup.consent_prompt": (
            "¿Descargar el instalador oficial de Orca para Windows ({installer_filename}) desde:\n"
            "{installer_url}\n\n"
            "Agent Bridge verificará su suma SHA-512 contra {manifest_url} y abrirá el instalador interactivo "
            "de Windows sin opciones silenciosas ni elevación de administrador. ¿Continuar?"
        ),
        "orca.setup.status_box_title": "Estado actual de detección y disponibilidad",
        "orca.setup.status_already_installed": "Orca detectado ({mode}): {path} | Entorno: {runtime_status}",
        "orca.setup.status_not_running": (
            "Orca está instalado en {path}, pero su entorno local aún no se está ejecutando. "
            "Inicie Orca para este usuario de Windows y haga clic en Reintentar detección."
        ),
        "orca.setup.status_starting": (
            "Orca en {path} se está iniciando o reiniciando y su entorno CLI local aún no está listo. "
            "Espere a que termine de iniciar y haga clic en Reintentar detección (no inicie otra instancia)."
        ),
        "orca.setup.status_timeout": (
            "Se agotó el tiempo de espera de 'orca status' en {path}. Orca puede seguir inicializándose bajo carga; "
            "espere un momento y haga clic en Reintentar detección."
        ),
        "orca.setup.status_unreachable": (
            "Orca CLI está en {path}, pero no se pudo conectar con su entorno local ({runtime_status}). "
            "Asegúrese de que Orca esté abierto con este usuario o reábralo si no responde, y haga clic en Reintentar detección."
        ),
        "orca.setup.status_access_denied": (
            "Se denegó el acceso al entorno local de Orca mediante {path} ({runtime_status}). "
            "Ejecute Agent Bridge con el mismo usuario estándar sin elevación que posee Orca (no reinicie ni eleve Orca)."
        ),
        "orca.setup.status_invalid_response": (
            "El ejecutable en {path} no devolvió una respuesta válida de estado de Orca CLI ({runtime_status}). "
            "Verifique haber seleccionado resources\\bin\\orca.exe de una instalación oficial de Orca."
        ),
        "orca.setup.status_probing": (
            "Comprobando disponibilidad de Orca CLI y su entorno local (reintentando brevemente si sigue iniciándose)..."
        ),
        "orca.setup.status_absent": (
            "No se detectó Orca CLI (orca.exe) en esta cuenta de Windows. "
            "Instale Orca desde el origen oficial de abajo o seleccione una ruta existente de orca.exe."
        ),
        "orca.setup.status_disappeared": (
            "Orca ya no está en '{path}'. Reinstale Orca, haga clic en Reintentar detección si se movió a "
            "una ubicación estándar o registrada, o seleccione manualmente la nueva ruta de orca.exe."
        ),
        "orca.setup.status_invalid_path": "La ruta configurada de Orca no es válida: {error}",
        "orca.setup.status_downloading": "Descargando y verificando el instalador oficial de Orca desde GitHub Releases...",
        "orca.setup.status_installer_launched": (
            "Se abrió el instalador oficial de Orca de forma interactiva. Complete la instalación en su ventana "
            "y luego haga clic en Reintentar detección."
        ),
        "orca.setup.status_installer_finished_retry": (
            "El instalador se cerró sin detectar aún orca.exe (código de salida {exit_code}). "
            "Si eligió una carpeta personalizada, busque orca.exe abajo o haga clic en Reintentar detección."
        ),
        "orca.setup.status_browser_opened": (
            "Se abrió la página oficial de descarga ({url}). Tras ejecutar el instalador oficial de Orca, haga clic en Reintentar detección."
        ),
        "orca.setup.status_offline_failed": (
            "No se pudo descargar el instalador oficial de Orca ({error}). Revise su conexión, abra "
            "{download_page_url} al tener red o busque un orca.exe local y haga clic en Reintentar detección."
        ),
        "orca.setup.status_integrity_failed": (
            "El archivo descargado no coincidió con el manifiesto SHA-512 oficial y se eliminó sin ejecutarse ({error}). "
            "Reintente o descárguelo directamente desde {download_page_url}."
        ),
        "orca.setup.status_setup_error": (
            "No se pudo preparar ni ejecutar la configuración de Orca ({error}). Corrija la ruta o permisos locales y reintente, "
            "abra {download_page_url} en su navegador o seleccione un orca.exe existente y haga clic en Reintentar detección."
        ),
        "orca.setup.status_retry_succeeded": "Orca detectado en {path} (entorno: {runtime_status}).",
        "orca.setup.status_still_missing": (
            "Aún no se encontró Orca CLI (orca.exe) en ubicaciones estándar o registradas de Windows. "
            "Termine el instalador de Orca o seleccione manualmente una ruta de orca.exe."
        ),
        "orca.setup.status_manual_saved": "Ruta manual de Orca CLI guardada: {path} (entorno: {runtime_status}).",
        "orca.setup.status_canceled": "Se canceló la configuración de Orca. Puede reintentar la detección o configurarlo en cualquier ejecución posterior.",
        "orca.setup.status_orca_launching": "Se solicitó 'orca open' para iniciar Orca; haga clic en Reintentar detección al abrirse.",
        "orca.setup.status_orca_post_launch_probing": (
            "Se solicitó 'orca open' para iniciar Orca; comprobando automáticamente la disponibilidad del entorno local..."
        ),
        "orca.setup.manual_box_title": "¿Instalado en otra carpeta? Seleccionar ruta manual de orca.exe",
        "orca.setup.manual_label": "Ruta de orca.exe:",
        "orca.setup.file_dialog_title": "Seleccionar ejecutable local de Orca CLI (orca.exe)",
        "orca.setup.file_filter_exe": "Ejecutable de Orca CLI",
        "orca.setup.file_filter_all": "Todos los archivos",
        "orca.setup.btn_download_installer": "Descargar instalador oficial...",
        "orca.setup.btn_open_download_page": "Abrir página de descarga",
        "orca.setup.btn_open_releases_page": "Todas las versiones (GitHub)",
        "orca.setup.btn_retry_discovery": "Reintentar detección",
        "orca.setup.btn_browse_manual": "Examinar...",
        "orca.setup.btn_use_manual": "Usar ruta manual",
        "orca.setup.btn_start_orca": "Iniciar Orca",
        "orca.setup.btn_done": "Listo / Continuar",
        "orca.setup.btn_cancel": "Cancelar / Más tarde",
        "orca.setup.console_choose_action": "Elija una acción:",
        "orca.setup.console_interactive_note": "(interactivo, no silencioso)",
        "orca.setup.console_selection_prompt": "Selección [1-5]: ",
        "orca.setup.console_confirm_download": "¿Confirmar descarga oficial de {installer_filename} e inicio interactivo? [y/N]: ",
        "orca.setup.console_manual_prompt": "Ingrese la ruta local completa de orca.exe: ",
        "orca.setup.empty_path_error": "ruta vacía",
        "orca.setup.launch_failed_error": "error al iniciar",
        "orca.recovery.box_title": "Se requiere configuración o recuperación de Orca",
        "orca.recovery.banner_uninitialized": (
            "La configuración por usuario aún no se inicializó (o tiene un error). Inicialice el estado por usuario "
            "y configure Orca abajo."
        ),
        "orca.recovery.banner_missing": (
            "Orca CLI (orca.exe) no está instalado ni detectado. Use Configuración guiada de Orca, abra la "
            "página oficial de descarga ({url}), reintente la detección tras instalar o examine hasta orca.exe."
        ),
        "orca.recovery.banner_disappeared": (
            "Orca desapareció de '{path}'. Reinstale desde el origen oficial ({url}), haga clic en Reintentar detección "
            "o seleccione la nueva ruta de orca.exe."
        ),
        "orca.recovery.banner_config_error": (
            "La configuración de inicio requiere atención ({error}). Reinicialice la configuración por usuario o elija "
            "una ruta válida de orca.exe abajo."
        ),
        "orca.recovery.banner_not_running": (
            "Orca está instalado en '{path}', pero su entorno local no se está ejecutando. "
            "Inicie Orca para este usuario de Windows (o abra Config. guiada de Orca) y haga clic en Reintentar detección."
        ),
        "orca.recovery.banner_starting": (
            "Orca en '{path}' se está iniciando o reiniciando. "
            "Espere unos segundos a que el entorno local termine de inicializarse y haga clic en Reintentar detección."
        ),
        "orca.recovery.banner_timeout": (
            "La comprobación de estado de Orca agotó el tiempo en '{path}'. "
            "Espere brevemente si Orca sigue cargando y haga clic en Reintentar detección."
        ),
        "orca.recovery.banner_unreachable": (
            "No se puede conectar con el entorno local de Orca mediante '{path}' ({runtime_status}). "
            "Asegúrese de que Orca esté abierto para este usuario y haga clic en Reintentar detección."
        ),
        "orca.recovery.banner_access_denied": (
            "Se denegó el acceso al entorno local de Orca mediante '{path}' ({runtime_status}). "
            "Ejecute con el mismo usuario estándar sin elevación y revise los permisos de cuenta o sandbox."
        ),
        "orca.recovery.banner_invalid_response": (
            "El ejecutable configurado '{path}' devolvió una respuesta de estado no válida ({runtime_status}). "
            "Seleccione resources\\bin\\orca.exe de una instalación oficial de Orca."
        ),
        "orca.recovery.btn_init_config": "Inicializar config. de usuario",
        "orca.recovery.btn_guided_setup": "Config. guiada de Orca...",
        "mcp.auth.btn_copy_url": "Copiar URL de MCP",
        "mcp.auth.btn_copy_token": "Copiar token Bearer al portapapeles",
        "mcp.auth.copied_url": "URL de MCP copiada al portapapeles: {url}",
        "mcp.auth.copied_token": (
            "Token Bearer DPAPI del usuario actual copiado al portapapeles (el texto plano nunca se muestra ni se registra)."
        ),
        # --- Tray Status & Settings UI ---
        "tray.window_title": "Agent Bridge — Estado y configuración",
        "tray.header_title": "Agent Bridge — Estado en bandeja de Windows",
        "tray.tooltip_default": "Estado en bandeja de Agent Bridge",
        "tray.tooltip_starting": "Agent Bridge — Iniciando monitor de estado",
        "tray.tooltip_srv_running": "MCP activo",
        "tray.tooltip_srv_idle": "MCP inactivo",
        "tray.tooltip_ws_unselected": "Sin elegir",
        "tray.tooltip_format": "Agent Bridge ({server_status}) | Ejec:{running} Cola:{queued} Listo:{completed} | Pred:{workspace}",
        "tray.menu_open": "Abrir estado de Agent Bridge",
        "tray.menu_minimize": "Minimizar a la bandeja",
        "tray.menu_refresh": "Actualizar estado ahora",
        "tray.menu_delivery_pinned": "Entrega Mammouth: ACTIVA (fijada por env)",
        "tray.menu_delivery_disable": "Desactivar entrega Mammouth (solo extracción)",
        "tray.menu_delivery_enable": "Activar entrega Mammouth",
        "tray.menu_exit": "Salir de la bandeja (los trabajos continúan)",
        "tray.btn_refresh": "Actualizar ahora",
        "tray.btn_minimize_tray": "Minimizar a bandeja",
        "tray.btn_minimize_taskbar": "Minimizar a barra",
        "tray.btn_exit": "Salir de bandeja",
        "tray.summary_service_checking": "MCP de fondo: comprobando...",
        "tray.summary_workspace_checking": "Espacio predeterminado: comprobando...",
        "tray.summary_delivery_checking": "Entrega Mammouth: comprobando...",
        "tray.summary_service_running": "MCP de fondo: ACTIVO ({mcp_url}, server-lease={lease_state})",
        "tray.summary_service_idle": "MCP de fondo: INACTIVO / DETENIDO ({mcp_url})",
        "tray.lease_held": "activo",
        "tray.lease_free": "libre",
        "tray.summary_workspace_unselected": "Espacio predeterminado: Sin seleccionar (modo inicial — elija un proyecto o pase target_project)",
        "tray.summary_workspace_selected": "Espacio predeterminado: {display_name} [{availability}] — {path} ({source})",
        "tray.summary_delivery_on": "Entrega Mammouth: ACTIVA ({count} chat(s), connector='{connector}')",
        "tray.summary_delivery_off": "Entrega Mammouth: DESACTIVADA (solo consulta por ID)",
        "tray.summary_delivery_pinned_suffix": " [Fijado por env]",
        "tray.tab_orders": "Órdenes y estado",
        "tray.tab_projects": "Proyectos y espacio elegido",
        "tray.tab_settings": "Entrega Mammouth y ajustes",
        "tray.orders.counts_initial": "Órdenes: 0",
        "tray.orders.counts_summary": (
            "Total: {total}  |  En ejecución: {running}  |  En cola: {queued}  |  "
            "Completadas: {completed}  |  Fallidas: {failed}  |  Desconocidas: {unknown}  |  "
            "Retenidas: {ambiguous_hold}  |  Espera de sesión: {waiting_login}  |  "
            "Vínculos de chat: {conv_count}"
        ),
        "tray.orders.filter_label": "Filtro:",
        "tray.orders.filter_all": "Todas",
        "tray.orders.filter_active": "Activas",
        "tray.orders.filter_completed": "Completadas",
        "tray.orders.filter_failed_or_unknown": "Fallidas / Desconocidas",
        "tray.orders.filter_attention": "Requiere atención",
        "tray.orders.col_job_id": "ID de trabajo",
        "tray.orders.col_status": "Estado",
        "tray.orders.col_project": "Proyecto",
        "tray.orders.col_workspace": "Espacio elegido",
        "tray.orders.col_routing": "Enrutamiento",
        "tray.orders.col_agent": "Agente / Modelo",
        "tray.orders.col_delivery": "Modo",
        "tray.orders.col_mammouth": "Aviso Mammouth",
        "tray.orders.detail_box_title": "Detalles de la orden, espacio fijado e informe literal",
        "tray.orders.empty_message": "No hay órdenes coincidentes en orders.sqlite3.",
        "tray.orders.conv_bindings_header": "Espacios elegidos activos por conversación:",
        "tray.orders.detail_line_job": "ID de trabajo: {job_id}   |   Estado: {status}   |   Clave de solicitud: {request_key}",
        "tray.orders.detail_line_project": "Proyecto: {project_display} (caller='{caller}')   |   Origen de ruta: {routing_source}",
        "tray.orders.detail_line_workspace": "Espacio fijado: {workspace}",
        "tray.orders.detail_line_orca_ids": "IDs de Orca: project_id={project_id}  repo_id={repo_id}  workspace_id={workspace_id}  selector={selector}",
        "tray.orders.detail_line_agent": "Agente: {agent}  model={model}  effort={effort}",
        "tray.orders.detail_default_value": "(predeterminado)",
        "tray.orders.detail_line_delivery": "Modo de entrega: {delivery_mode}   |   Aviso Mammouth: {mammouth_status}",
        "tray.orders.detail_line_conversation": "Identificador de conversación: {conversation_id}",
        "tray.orders.detail_line_run": "Orca Run / Task / Dispatch: {run_id} / {task_id} / {dispatch_id}",
        "tray.orders.detail_line_continuation": "Continuación manual: {count} intento(s), último={latest_state}",
        "tray.orders.detail_line_continuation_followup": ", followUp={followup_dispatch_id}",
        "tray.orders.detail_line_action": "Acción requerida: {action}",
        "tray.orders.detail_report_header": "Informe literal del trabajador:",
        "tray.orders.detail_prompt_preview": "Vista previa de la tarea: {preview}",
        "tray.status.queued": "En cola",
        "tray.status.running": "En ejecución",
        "tray.status.completed": "Completada",
        "tray.status.failed": "Fallida",
        "tray.status.unknown": "Desconocida",
        "tray.status.queued_hold": "En cola (retenida)",
        "tray.status.running_login": "En ejecución (sesión)",
        "tray.workspace.ambiguous_hold": "(retenida — confirmar proyecto)",
        "tray.workspace.legacy": "(heredado)",
        "tray.avail.available": "Disponible",
        "tray.avail.disappeared": "Desaparecido",
        "tray.avail.unselected": "Sin seleccionar",
        "tray.avail.tool_unavailable": "Herramienta Git no disponible",
        "tray.base_status.ready": "Listo",
        "tray.base_status.missing": "Faltante",
        "tray.base_status.not_configured": "Sin configurar",
        "tray.source.user_default": "Predeterminado global",
        "tray.source.legacy_env_workspace": "Espacio por entorno",
        "tray.projects.base_box_title": "Directorio base de proyectos (projects-config.json)",
        "tray.projects.base_path_label": "Ruta base:",
        "tray.projects.create_if_missing": "Crear si falta",
        "tray.projects.btn_save_base": "Guardar base",
        "tray.projects.base_status_checking": "Estado: comprobando...",
        "tray.projects.base_status_line": "Estado de base de proyectos: {status}  |  Configuración: {config_path}",
        "tray.projects.default_box_title": "Proyecto predeterminado global / Espacio elegido",
        "tray.projects.default_unselected": "Aún no hay un proyecto predeterminado global. Seleccione un proyecto registrado abajo o adopte/cree uno.",
        "tray.projects.default_detail_line1": "Nombre: {name}  |  Tipo: {kind}  |  Disponibilidad: {availability}",
        "tray.projects.default_detail_line2": "ID de proyecto: {project_id}  |  ID de espacio: {workspace_id}",
        "tray.projects.default_detail_line3": "Ruta: {path}",
        "tray.projects.default_relocation": "Reubicación necesaria: {prompt}",
        "tray.projects.default_tool_unavailable": (
            "Reparación de Git necesaria (el proyecto sigue en disco — no reubicar): {prompt}"
        ),
        "git.tool.not_found": (
            "El proyecto Git '{display_name}' sigue presente en '{path}', pero no se encontró Git para Windows (git.exe). "
            "Instale o restaure Git para Windows y asegúrese de que su carpeta cmd esté en PATH, luego actualice o "
            "reinicie Agent Bridge. No reubique ni vuelva a registrar este proyecto."
        ),
        "git.tool.timeout": (
            "El proyecto Git '{display_name}' sigue presente en '{path}', pero Git CLI agotó el tiempo de espera al "
            "verificar el repositorio. Compruebe la respuesta local de Git (antivirus o bloqueos de disco) y actualice "
            "o reinicie Agent Bridge. No reubique ni vuelva a registrar este proyecto."
        ),
        "git.tool.unlaunchable": (
            "El proyecto Git '{display_name}' sigue presente en '{path}', pero no se pudo iniciar Git CLI correctamente. "
            "Repare o reinstale Git para Windows y luego actualice o reinicie Agent Bridge. "
            "No reubique ni vuelva a registrar este proyecto."
        ),
        "git.tool.override_invalid": (
            "El proyecto Git '{display_name}' sigue presente en '{path}', pero la ruta configurada de Git (BRIDGE_GIT_EXE) "
            "no es válida o apunta a un punto de reanálisis. Corrija o elimine BRIDGE_GIT_EXE para usar un git.exe "
            "local real y actualice Agent Bridge. No reubique este proyecto."
        ),
        "tray.projects.list_box_title": "Proyectos locales registrados en Orca",
        "tray.projects.col_name": "Nombre del proyecto",
        "tray.projects.col_kind": "Tipo",
        "tray.projects.col_availability": "Disponibilidad",
        "tray.projects.col_default": "Predeterminado",
        "tray.projects.col_project_id": "ID de proyecto Orca",
        "tray.projects.col_workspace_id": "ID de espacio",
        "tray.projects.col_path": "Ruta local",
        "tray.projects.default_yes": "Sí",
        "tray.projects.btn_set_default": "Establecer como predeterminado",
        "tray.projects.adopt_label": "Ruta a adoptar:",
        "tray.projects.btn_adopt": "Adoptar proyecto",
        "tray.projects.new_git_label": "Nuevo nombre Git:",
        "tray.projects.btn_create_base": "Crear en base",
        "tray.projects.relocate_label": "Reubicar proyecto desaparecido -> Nueva ruta:",
        "tray.projects.btn_relocate": "Reubicar seleccionado",
        "tray.settings.lang_box_title": "Idioma de la interfaz (ajuste por usuario)",
        "tray.settings.lang_label": "Idioma de UI:",
        "tray.settings.lang_auto_option": "Automático (idioma de Windows — {detected})",
        "tray.settings.lang_hint": "Se aplica al instante y se guarda en user-config.json. Las claves MCP, IDs, rutas y salidas del modelo no cambian.",
        "tray.settings.delivery_box_title": "Entrega automática al chat de origen de Mammouth (user-config.json + delivery-config.json)",
        "tray.settings.delivery_checkbox": "Activar entrega al chat de origen de Mammouth (desactivado: solo extracción)",
        "tray.settings.btn_save_delivery": "Guardar entrega Mammouth",
        "tray.settings.connector_label": "Etiqueta conector:",
        "tray.settings.readiness_line": "Módulos: {modules} | Playwright: {playwright}",
        "tray.settings.readiness_ok": "OK",
        "tray.settings.readiness_missing": "Faltan",
        "tray.settings.readiness_installed": "Instalado",
        "tray.settings.readiness_not_installed": "No instalado",
        "tray.settings.chats_prompt": "URLs de chat Mammouth configuradas (de 1 a 10 URLs canónicas https://mammouth.ai/app/a/<workspace>/c/<id>, una por línea):",
        "tray.settings.orca_box_title": "Orca CLI y configuración de ejecución por usuario",
        "tray.settings.orca_manual_label": "Ruta manual de orca.exe:",
        "tray.settings.btn_orca_auto": "Autodetectar Orca",
        "tray.settings.diag_box_title": "Autenticación compartida (CurrentUser DPAPI), rutas y diagnósticos (sin secretos)",
        "tray.settings.diag_platform": "Plataforma: {platform} | Python {python_version} | Tk {tk_version}",
        "tray.settings.diag_desktop": "Escritorio Win32: {window_station}\\{desktop_name} (shell_tray_present={shell_tray_present}, tray_registered={tray_registered}, surface={surface})",
        "tray.settings.diag_language": "Idioma de UI: {effective} (setting={configured}, source={source})",
        "tray.settings.diag_user_config": "Configuración de usuario: {path}",
        "tray.settings.diag_unconfigured": "(sin configurar — se inicializará al guardar)",
        "tray.settings.diag_state_dir": "Directorio de estado: {state_dir} (external={external})",
        "tray.settings.diag_dpapi": "Credencial DPAPI (bearer.dpapi): status={status} (valid_for_current_user={valid})",
        "tray.settings.diag_orca": "Orca CLI ({mode}): {path} | Entorno: {runtime_status}",
        "tray.settings.diag_not_found": "No encontrado",
        "tray.settings.diag_issues_header": "Diagnósticos y advertencias activos:",
        "tray.settings.diag_action_prefix": "Acción: {action}",
        "tray.settings.diag_no_issues": "Diagnósticos: No se detectaron problemas de configuración ni de ejecución.",
        "tray.banner.lang_saved": "Idioma de la interfaz guardado: {display_name}.",
        "tray.banner.lang_error": "Error de idioma de la interfaz: {error}",
        "tray.banner.projects_base_saved": "projects_base guardado: {projects_base} (created={created}).",
        "tray.banner.projects_base_error": "Error de ruta base de proyectos: {error}",
        "tray.banner.select_project_first": "Seleccione primero un proyecto registrado en la tabla.",
        "tray.banner.default_project_saved": "Proyecto predeterminado global establecido en '{display_name}' ({path}).",
        "tray.banner.default_project_error": "Error al establecer proyecto predeterminado: {error}",
        "tray.banner.adopt_path_required": "Ingrese la ruta de una carpeta local o repositorio Git existente para adoptar.",
        "tray.banner.adopt_saved": "Se adoptó '{display_name}' ({kind}) en '{path}'.",
        "tray.banner.adopt_error": "Error al adoptar proyecto: {error}",
        "tray.banner.create_name_required": "Ingrese un nombre de carpeta para el nuevo proyecto dentro de projects_base.",
        "tray.banner.create_saved": "Se creó el nuevo proyecto Git '{display_name}' en '{path}'.",
        "tray.banner.create_error": "Error al crear proyecto: {error}",
        "tray.banner.relocate_required": "Seleccione un proyecto desaparecido e ingrese su nueva ruta.",
        "tray.banner.relocate_saved": "Se reubicó '{display_name}' -> '{path}'.",
        "tray.banner.relocate_error": "Error al reubicar proyecto: {error}",
        "tray.banner.delivery_state_enabled": "ACTIVADA",
        "tray.banner.delivery_state_disabled": "DESACTIVADA (solo extracción)",
        "tray.banner.delivery_saved": "Ajuste de entrega Mammouth guardado: {state}.",
        "tray.banner.delivery_error": "Error de ajuste de entrega Mammouth: {error}",
        "tray.banner.delivery_toggle_error": "Error al cambiar entrega Mammouth: {error}",
        "tray.banner.orca_path_required": "Ingrese una ruta local absoluta a orca.exe.",
        "tray.banner.orca_manual_saved": "Ruta manual de Orca CLI guardada: {path}",
        "tray.banner.orca_path_error": "Error de ruta de Orca: {error}",
        "tray.banner.orca_auto_saved": "Orca CLI restablecido a detección automática ({path}).",
        "tray.banner.orca_auto_not_found": "no encontrado",
        "tray.banner.orca_auto_error": "Error de detección automática de Orca: {error}",
        "tray.banner.init_config_saved": "Configuración por usuario inicializada en '{path}'.",
        "tray.banner.init_config_error": "Error al inicializar configuración: {error}",
        "tray.banner.orca_retry_error": "Error al reintentar detección de Orca: {error}",
        "tray.banner.copy_url_error": "Error al copiar URL de MCP: {error}",
        "tray.banner.copy_token_error": "Error al copiar token Bearer: {error}",
        "tray.banner.fallback_unavailable": "Icono de bandeja no disponible; se minimizó a la barra de tareas de Windows sin ocultar la ventana (use 'Salir de bandeja' para cerrar el monitor).",
        "tray.banner.fallback_restored": "Registro de icono de bandeja no disponible; ventana restaurada a la barra de tareas de Windows sin robar el foco.",
        "tray.banner.fallback_kept_taskbar": "Icono de bandeja no disponible; se mantiene minimizado en la barra de tareas de Windows.",
        "tray.banner.fallback_lost": "Se perdió el registro del icono de bandeja; ventana restaurada a la barra de tareas de Windows sin robar el foco.",
        "tray.btn_git_help": "Ayuda de Git...",
        "tray.settings.diag_git": "Git CLI ({mode}): {path} | Estado: {status}",
        "tray.banner.git_detected": "Git verificado en '{path}' ({status}). Estado de proyectos actualizado.",
        "tray.banner.git_still_unavailable": "Git CLI sigue sin estar disponible ({status}). Los proyectos de carpeta siguen funcionando; abra Ayuda de Git.",
        "git.guidance.window_title": "Agent Bridge — Guía de instalación y recuperación de Git para Windows",
        "git.guidance.header": "Instalación manual de Git para Windows y guía portátil de MinGit",
        "git.guidance.language_label": "Idioma:",
        "git.guidance.when_needed_title": "Cuándo Git es opcional y cuándo es obligatorio",
        "git.guidance.when_needed_body": (
            "• Proyectos solo de carpeta (folder): Git es OPCIONAL. Las carpetas simples funcionan de inmediato sin Git.\n"
            "• Repositorios Git y árboles de trabajo aislados (git): Git para Windows (git.exe) es OBLIGATORIO para crear repositorios Git, "
            "verificar metadatos .git y ejecutar tareas o revisiones en árboles de trabajo (worktrees).\n"
            "• Política manual segura: Agent Bridge nunca descarga ni instala Git automáticamente y nunca modifica ajustes, "
            "el registro, PATH ni su proyecto elegido. Si un proyecto Git existente muestra 'Herramienta Git no disponible', NO lo "
            "reubique ni vuelva a registrarlo: instale o repare Git manualmente y pulse Volver a comprobar Git y actualizar."
        ),
        "git.guidance.status_box_title": "Estado actual de detección local de Git",
        "git.guidance.status_probing": "Comprobando Git para Windows local (git.exe)...",
        "git.guidance.status_detected": "Bridge detectó Git ({mode}): {path} ({status}). Para crear árboles de trabajo, Orca también necesita Git en su PATH.",
        "git.guidance.btn_user_path": "Añadir al PATH de usuario",
        "git.guidance.confirm_path": "¿Añadir esta carpeta al final del PATH de usuario de forma permanente?\n\n{path}\n\nAfectará a las aplicaciones que abra esta cuenta. Las entradas anteriores tienen prioridad. El PATH del sistema no cambiará.",
        "git.guidance.path_added": "Carpeta añadida al PATH de usuario.",
        "git.guidance.path_present": "La carpeta ya figura en el PATH de usuario. No se duplicó.",
        "git.guidance.path_restart": "Cierre Orca desde la bandeja y ábralo desde el escritorio. Si no encuentra Git, vuelva a iniciar sesión en Windows. Revise los árboles de trabajo antes de reintentar.",
        "git.guidance.path_error": "No se pudo verificar Git o guardar el cambio. Revise el PATH de usuario y vuelva a comprobar Git.",
        "git.guidance.status_missing": (
            "No se encontró Git para Windows (git.exe) en el PATH seguro ni en las ubicaciones estándar de Windows (como {path}). "
            "Los proyectos solo de carpeta siguen funcionando sin Git. Para usar repositorios Git o árboles de trabajo, instale Git manualmente "
            "o extraiga MinGit portátil siguiendo los pasos de abajo y pulse Volver a comprobar Git y actualizar. No reubique proyectos Git existentes."
        ),
        "git.guidance.status_override_missing": (
            "No se encontró la ruta explícita de Git configurada ({source} = {path}). Agent Bridge falla de forma cerrada (fail-closed) "
            "y no usará otro binario de Git en silencio. Apunte {source} a un git.exe local real sin puntos de reanálisis o elimine {source}, "
            "luego reinicie o pulse Volver a comprobar Git y actualizar. No reubique proyectos Git existentes."
        ),
        "git.guidance.status_override_reparse": (
            "La ruta explícita de Git ({source} = {path}) fue rechazada porque atraviesa un enlace simbólico o punto de reanálisis NTFS. "
            "Apunte {source} a un directorio local real de git.exe sin enlaces simbólicos/uniones o elimine {source}, "
            "luego reinicie o pulse Volver a comprobar Git y actualizar."
        ),
        "git.guidance.status_override_invalid": (
            "La ruta explícita de Git ({source} = {path}) no es válida o no se puede iniciar ({error}). Agent Bridge falla de forma cerrada "
            "y requiere una ruta local absoluta en Windows hacia un git.exe funcional sin puntos de reanálisis. Corrija o elimine {source}, "
            "luego reinicie o pulse Volver a comprobar Git y actualizar. No reubique proyectos Git existentes."
        ),
        "git.guidance.status_unlaunchable": (
            "El binario candidato de Git ({path}) no pudo verificarse ni iniciarse limpiamente ({error}). Asegúrese de extraer el archivo "
            "Git / MinGit completo (no copie git.exe solo), repare o reinstale Git y pulse Volver a comprobar Git y actualizar. "
            "No reubique proyectos Git existentes."
        ),
        "git.guidance.status_timeout": (
            "Se agotó el tiempo al verificar Git CLI local ({error}). Revise el antivirus o bloqueos de disco y pulse "
            "Volver a comprobar Git y actualizar. No reubique proyectos Git existentes."
        ),
        "git.guidance.browser_opened": (
            "Se abrió la página oficial de descarga de Git para Windows ({url}). Tras la instalación manual, pulse Volver a comprobar Git y actualizar."
        ),
        "git.guidance.browser_failed": (
            "No se pudo abrir el navegador automáticamente ({error}). Abra {download_page_url} manualmente en su navegador, "
            "complete la instalación manual de Git o MinGit portátil y pulse Volver a comprobar Git y actualizar."
        ),
        "git.guidance.instructions_box_title": "Pasos manuales de MinGit portátil por usuario e instalación oficial (sin administrador / sin PATH global)",
        "git.guidance.instructions_body": (
            "Página oficial de descarga (HTTPS fija, solo se abre al hacer clic): {url}\n\n"
            "Opción A — MinGit portátil por usuario (recomendado sin permisos de administrador ni cambios en el PATH del sistema):\n"
            "1. Abra la página oficial de versiones y despliegue Assets. Descargue el ZIP de MinGit para su arquitectura de Windows (por ejemplo, MinGit-<versión>-64-bit.zip para x64). Compare su SHA-256 con el de la misma página antes de extraerlo.\n"
            "2. Revise %LOCALAPPDATA%\\Programs\\Git (ruta de destino para este usuario: {path}). Confirme que la carpeta de destino "
            "NO exista todavía o esté completamente VACÍA — NO sobrescriba ni mezcle con una carpeta existente que no esté vacía.\n"
            "3. Extraiga el ZIP oficial verificado directamente en %LOCALAPPDATA%\\Programs\\Git de modo que exista "
            "%LOCALAPPDATA%\\Programs\\Git\\cmd\\git.exe conservando todas las subcarpetas del archivo "
            "(no copie git.exe solo, no use enlaces simbólicos/uniones y no modifique el PATH de la máquina ni el registro).\n"
            "4. Pulse 'Volver a comprobar Git y actualizar' abajo. Agent Bridge verificará %LOCALAPPDATA%\\Programs\\Git\\cmd\\git.exe "
            "automáticamente (incluso sin cambios en el PATH del proceso) y actualizará el estado de los proyectos sin cambiar su proyecto elegido.\n\n"
            "Opción B — Instalador estándar de Git para Windows:\n"
            "• Las instalaciones en %ProgramFiles%\\Git\\cmd\\git.exe también se detectan automáticamente al volver a comprobar. "
            "Evite ejecutar un instalador elevado apuntando a %LOCALAPPDATA% (puede escribir una ruta de usuario en el PATH global del sistema). "
            "Para carpetas personalizadas no estándar, añada <carpeta>\\cmd a su PATH de usuario y reinicie Agent Bridge."
        ),
        "git.guidance.btn_open_download": "Abrir página oficial de Git",
        "git.guidance.btn_recheck": "Volver a comprobar Git y actualizar",
        "git.guidance.btn_close": "Cerrar",
    },
}

# Backward-compatible export of the English Orca onboarding/recovery/MCP-auth label subset.
ORCA_ONBOARDING_LABELS_EN: dict[str, str] = {
    k: v
    for k, v in UI_CATALOGS["en"].items()
    if k.startswith(("orca.setup.", "orca.recovery.", "mcp.auth."))
}


def normalize_locale_tag_to_ui_language(tag: str | None) -> UiLanguageCode | None:
    """Map a Windows BCP-47 / locale tag to a supported UI language (`en`, `zh-TW`, `ja`, `es`) or None."""
    if not isinstance(tag, str):
        return None
    cleaned = tag.strip().split(".", 1)[0].split("@", 1)[0].replace("_", "-").lower()
    if not cleaned:
        return None
    parts = [p for p in cleaned.split("-") if p]
    if not parts:
        return None
    primary = parts[0]
    if primary == "en":
        return "en"
    if primary == "ja":
        return "ja"
    if primary == "es":
        return "es"
    if primary == "zh":
        # Map Traditional Chinese locales strictly to zh-TW; Simplified Chinese falls back cleanly to English.
        subtags = set(parts[1:])
        if "hant" in subtags or bool(subtags & {"tw", "hk", "mo"}):
            return "zh-TW"
        return None
    return None


def get_windows_ui_language_tags() -> list[str]:
    """Query the current Windows user's preferred UI language tags (BCP-47) via Win32 MUI APIs."""
    tags: list[str] = []
    if os.name == "nt":
        MUI_LANGUAGE_NAME = 0x8
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            num_langs = wt.ULONG(0)
            buf_chars = wt.ULONG(0)
            if k32.GetUserPreferredUILanguages(
                MUI_LANGUAGE_NAME, ctypes.byref(num_langs), None, ctypes.byref(buf_chars)
            ) and buf_chars.value > 0:
                buf = ctypes.create_unicode_buffer(buf_chars.value)
                if k32.GetUserPreferredUILanguages(
                    MUI_LANGUAGE_NAME, ctypes.byref(num_langs), buf, ctypes.byref(buf_chars)
                ):
                    raw = ctypes.wstring_at(buf, buf_chars.value)
                    tags.extend(item for item in raw.split("\x00") if item.strip())
        except Exception:
            pass
        if not tags:
            try:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                lid = int(k32.GetUserDefaultUILanguage() or 0)
                if lid:
                    name_buf = ctypes.create_unicode_buffer(85)
                    if k32.LCIDToLocaleName(lid, name_buf, len(name_buf), 0):
                        if name_buf.value.strip():
                            tags.append(name_buf.value.strip())
            except Exception:
                pass
    if not tags:
        with suppress(Exception):
            loc = locale.getlocale()[0]
            if loc:
                tags.append(loc)
    return tags


def detect_windows_ui_language_info(
    *,
    windows_languages: Sequence[str] | str | None = None,
) -> dict[str, Any]:
    """Detect the default UI language from Windows preferred UI languages with English fallback."""
    if isinstance(windows_languages, str):
        tags = [windows_languages] if windows_languages.strip() else []
    elif windows_languages is not None:
        tags = [str(item) for item in windows_languages if isinstance(item, str) and item.strip()]
    else:
        tags = get_windows_ui_language_tags()
    for tag in tags:
        mapped = normalize_locale_tag_to_ui_language(tag)
        if mapped is not None:
            return {
                "language": mapped,
                "matched_tag": tag,
                "source": "windows_language",
                "tags": tags,
            }
    return {
        "language": DEFAULT_UI_LANGUAGE,
        "matched_tag": None,
        "source": "english_fallback",
        "tags": tags,
    }


def detect_windows_ui_language(
    *,
    windows_languages: Sequence[str] | str | None = None,
) -> UiLanguageCode:
    """Return the detected Windows UI language (`en`, `zh-TW`, `ja`, `es`) with English fallback."""
    return detect_windows_ui_language_info(windows_languages=windows_languages)["language"]


def resolve_ui_language(
    configured_language: str | None = None,
    *,
    windows_languages: Sequence[str] | str | None = None,
) -> dict[str, Any]:
    """Resolve effective UI language from the single per-user setting (`auto` or explicit) + Windows fallback."""
    detected = detect_windows_ui_language_info(windows_languages=windows_languages)
    if configured_language in SUPPORTED_UI_LANGUAGES:
        eff: UiLanguageCode = configured_language  # type: ignore[assignment]
        return {
            "configured": eff,
            "effective": eff,
            "source": "user_config",
            "windows_detected": detected["language"],
            "windows_tags": detected["tags"],
        }
    return {
        "configured": "auto",
        "effective": detected["language"],
        "source": detected["source"],
        "windows_detected": detected["language"],
        "windows_tags": detected["tags"],
    }


def get_ui_catalog(language: str | None = None) -> dict[str, str]:
    """Return the translation catalog for `language` (`en`, `zh-TW`, `ja`, `es`), falling back to English."""
    if language in UI_CATALOGS:
        return UI_CATALOGS[language]  # type: ignore[index]
    return UI_CATALOGS[DEFAULT_UI_LANGUAGE]


def _extract_format_fields(template: str) -> set[str]:
    fields: set[str] = set()
    for _, field_name, _, _ in string.Formatter().parse(template):
        if field_name is not None:
            fields.add(field_name)
    return fields


def validate_ui_catalogs() -> dict[str, Any]:
    """Validate completeness, non-empty values, and placeholder parity across all 4 UI language catalogs."""
    en_cat = UI_CATALOGS[DEFAULT_UI_LANGUAGE]
    en_keys = set(en_cat.keys())
    issues: list[str] = []
    for lang in SUPPORTED_UI_LANGUAGES:
        cat = UI_CATALOGS.get(lang)
        if not isinstance(cat, dict):
            issues.append(f"Missing catalog for '{lang}'")
            continue
        lang_keys = set(cat.keys())
        missing = sorted(en_keys - lang_keys)
        extra = sorted(lang_keys - en_keys)
        if missing:
            issues.append(f"{lang}: missing keys {missing}")
        if extra:
            issues.append(f"{lang}: extra keys {extra}")
        for key in sorted(en_keys & lang_keys):
            val = cat[key]
            if not isinstance(val, str) or not val.strip():
                issues.append(f"{lang}.{key}: empty translation")
                continue
            try:
                en_fields = _extract_format_fields(en_cat[key])
                lang_fields = _extract_format_fields(val)
            except ValueError as err:
                issues.append(f"{lang}.{key}: invalid format string ({err})")
                continue
            if en_fields != lang_fields:
                issues.append(f"{lang}.{key}: placeholder mismatch expected={sorted(en_fields)} got={sorted(lang_fields)}")
    return {
        "ok": not issues,
        "languages": list(SUPPORTED_UI_LANGUAGES),
        "key_count": len(en_keys),
        "issues": issues,
    }


def ui_label(
    key: str,
    *,
    language: str | None = None,
    catalog: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> str:
    """Resolve a user-visible UI string with safe English fallback, undefined-key safety, and placeholder formatting."""
    en_fallback = UI_CATALOGS[DEFAULT_UI_LANGUAGE].get(key)
    if catalog is not None:
        raw = catalog.get(key)
    elif language is not None:
        raw = get_ui_catalog(language).get(key)
    else:
        raw = en_fallback
    template = raw if (isinstance(raw, str) and raw) else (en_fallback if isinstance(en_fallback, str) and en_fallback else key)
    if not kwargs:
        return template
    try:
        return template.format(**kwargs)
    except (KeyError, ValueError, IndexError):
        if en_fallback and template != en_fallback:
            with suppress(KeyError, ValueError, IndexError):
                return en_fallback.format(**kwargs)
        return template


def infer_orca_readiness_category(runtime_diag: Mapping[str, Any] | None) -> OrcaReadinessCategory:
    """Resolve canonical readiness category from a `_probe_orca_runtime_status` dictionary (API-compatible)."""
    if not isinstance(runtime_diag, Mapping):
        return "not_probed"
    explicit = str(runtime_diag.get("readiness") or "").strip()
    if explicit in {
        "missing_cli",
        "not_running",
        "starting",
        "timeout",
        "unreachable",
        "access_denied",
        "invalid_response",
        "ready",
        "not_probed",
    }:
        return explicit  # type: ignore[return-value]
    status = str(runtime_diag.get("status") or "").strip()
    low = status.lower()
    if not low or low == "not_probed":
        return "not_probed"
    if low in {"executable_not_found", "missing_cli", "missing_orca", "disappeared"}:
        return "missing_cli"
    if low in {"runtime_access_denied", "access_denied", "permission_denied", "unauthorized", "forbidden"}:
        return "access_denied"
    if low in {"invalid_response", "invocation_error", "invalid_argument", "unknown_command", "unsupported_command"}:
        return "invalid_response"
    if low in {"timeout", "status_timeout", "runtime_timeout", "ipc_timeout"}:
        return "timeout"
    if low in {"starting", "restarting", "runtime_starting", "runtime_restarting", "initializing"} or bool(
        runtime_diag.get("restarting")
    ):
        return "starting"
    if low in {"not_running", "app_not_running", "orca_not_running", "stopped"}:
        if runtime_diag.get("reachable") is True:
            return "invalid_response"
        return "starting" if bool(runtime_diag.get("running")) else "not_running"
    if low == "ready":
        if runtime_diag.get("reachable") is False or runtime_diag.get("running") is False:
            return "invalid_response"
        return "ready"
    if runtime_diag.get("reachable") is True and runtime_diag.get("running") is not False:
        return "ready"
    return "unreachable"


def orca_readiness_ui_key_and_kwargs(
    *,
    path: str | None,
    runtime_diag: Mapping[str, Any] | None,
    mode: str = "auto",
    context: Literal["initial", "retry", "manual", "recovery_banner"] = "initial",
) -> tuple[str, bool, dict[str, Any]]:
    """Map an Orca runtime probe dictionary to a localized UI catalog key, `is_error`, and format kwargs."""
    eff_path = path or ""
    rt = runtime_diag if isinstance(runtime_diag, Mapping) else {}
    category = infer_orca_readiness_category(rt)
    rt_status = str(rt.get("status") or category or "ready")

    if category in ("ready", "not_probed"):
        if context == "retry":
            return "orca.setup.status_retry_succeeded", False, {"path": eff_path, "runtime_status": rt_status}
        if context == "manual":
            return "orca.setup.status_manual_saved", False, {"path": eff_path, "runtime_status": rt_status}
        return (
            "orca.setup.status_already_installed",
            False,
            {"mode": mode, "path": eff_path, "runtime_status": rt_status},
        )

    if category == "not_running":
        key = "orca.recovery.banner_not_running" if context == "recovery_banner" else "orca.setup.status_not_running"
        return key, False, {"path": eff_path}

    if category == "starting":
        key = "orca.recovery.banner_starting" if context == "recovery_banner" else "orca.setup.status_starting"
        return key, False, {"path": eff_path}

    if category == "timeout":
        key = "orca.recovery.banner_timeout" if context == "recovery_banner" else "orca.setup.status_timeout"
        return key, True, {"path": eff_path}

    if category == "access_denied":
        key = (
            "orca.recovery.banner_access_denied"
            if context == "recovery_banner"
            else "orca.setup.status_access_denied"
        )
        return key, True, {"path": eff_path, "runtime_status": rt_status}

    if category == "invalid_response":
        key = (
            "orca.recovery.banner_invalid_response"
            if context == "recovery_banner"
            else "orca.setup.status_invalid_response"
        )
        return key, True, {"path": eff_path, "runtime_status": rt_status}

    key = "orca.recovery.banner_unreachable" if context == "recovery_banner" else "orca.setup.status_unreachable"
    return key, True, {"path": eff_path, "runtime_status": rt_status}


def format_orca_readiness_ui_status(
    *,
    path: str | None,
    runtime_diag: Mapping[str, Any] | None,
    mode: str = "auto",
    context: Literal["initial", "retry", "manual", "recovery_banner"] = "initial",
    language: str | None = None,
    catalog: Mapping[str, str] | None = None,
) -> str:
    """Render an actionable localized Orca readiness message in `en`, `zh-TW`, `ja`, or `es`."""
    key, _, kwargs = orca_readiness_ui_key_and_kwargs(
        path=path,
        runtime_diag=runtime_diag,
        mode=mode,
        context=context,
    )
    return ui_label(key, language=language, catalog=catalog, **kwargs)


def git_tool_unavailable_ui_key(unavailable_reason: str | None) -> str:
    """Map a `GitUnavailableError` reason code to its localized UI catalog key."""
    reason = str(unavailable_reason or "").strip().lower()
    if reason == "git_timeout":
        return "git.tool.timeout"
    if reason == "git_unlaunchable":
        return "git.tool.unlaunchable"
    if reason in ("git_override_invalid", "git_override_reparse_rejected"):
        return "git.tool.override_invalid"
    return "git.tool.not_found"


def format_git_tool_unavailable_guidance(
    *,
    display_name: str | None,
    path: str | None,
    unavailable_reason: str | None = None,
    language: str | None = None,
    catalog: Mapping[str, str] | None = None,
) -> str:
    """Render localized actionable Git repair guidance (`en`, `zh-TW`, `ja`, `es`) without relocation advice."""
    key = git_tool_unavailable_ui_key(unavailable_reason)
    eff_path = str(path or "-")
    eff_name = str(display_name or eff_path)
    return ui_label(
        key,
        language=language,
        catalog=catalog,
        display_name=eff_name,
        path=eff_path,
    )


def inspect_project_record_disk_readonly(
    project_rec: Mapping[str, Any],
    *,
    projects_base: str | Path | None = None,
    program_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    git_timeout_seconds: float = 5.0,
    probe_git_tools: bool = True,
) -> dict[str, Any]:
    """Read-only disk inspection for a pinned project record aligned with `ProjectRegistry.list_projects()`.

    - Distinguishes `available`, `tool_unavailable` (`GitUnavailableError`), and `disappeared` (genuine missing
      directory / invalid local path / reparse point / missing or corrupt `.git` metadata).
    - Never raises `GitUnavailableError` or `ProjectOperationError`, never mutates config, and never emits
      relocation advice when `availability == "tool_unavailable"`.
    """
    environ = env if env is not None else os.environ
    prog_root = (program_root or _RUNTIME_ROOT).resolve()
    orca_projects_mod = _load_local_sibling("orca_projects")

    raw_path = str(project_rec.get("path") or "").strip()
    kind = str(project_rec.get("kind") or "folder").strip().lower()
    display_name = str(project_rec.get("display_name") or raw_path or "default")
    project_id = str(project_rec.get("project_id") or "")

    if not raw_path or raw_path.startswith(("\\\\", "//")):
        return {
            "availability": "disappeared",
            "needs_relocation": True,
            "disappeared_reason": "invalid_path",
            "relocation_prompt": f"Configured project '{display_name}' has an invalid local path '{raw_path}'.",
            "unavailable_reason": None,
            "unavailable_prompt": None,
            "unavailable_action": None,
        }

    disk_candidate = Path(raw_path.replace("/", "\\"))
    disappeared_reason: str | None = None
    if not disk_candidate.drive or not Path(disk_candidate.anchor).exists():
        disappeared_reason = "drive_unavailable"
    elif orca_projects_mod._path_reparse_segment(disk_candidate) is not None:
        disappeared_reason = "reparse_point"
    elif not disk_candidate.exists():
        disappeared_reason = "path_missing"
    elif not disk_candidate.is_dir():
        disappeared_reason = "not_a_directory"

    if disappeared_reason is not None:
        return {
            "availability": "disappeared",
            "needs_relocation": True,
            "disappeared_reason": disappeared_reason,
            "relocation_prompt": (
                f"Configured project '{display_name}' disappeared or moved from '{raw_path}' ({disappeared_reason})."
            ),
            "unavailable_reason": None,
            "unavailable_prompt": None,
            "unavailable_action": None,
        }

    if kind != "git":
        return {
            "availability": "available",
            "needs_relocation": False,
            "disappeared_reason": None,
            "relocation_prompt": None,
            "unavailable_reason": None,
            "unavailable_prompt": None,
            "unavailable_action": None,
        }

    if not probe_git_tools:
        dot_git = disk_candidate / ".git"
        if not dot_git.exists() or orca_projects_mod._is_reparse_entry(dot_git):
            return {
                "availability": "disappeared",
                "needs_relocation": True,
                "disappeared_reason": "git_metadata_missing",
                "relocation_prompt": (
                    f"Configured Git project '{display_name}' disappeared or lost '.git' metadata at '{raw_path}'."
                ),
                "unavailable_reason": None,
                "unavailable_prompt": None,
                "unavailable_action": None,
            }
        return {
            "availability": "available",
            "needs_relocation": False,
            "disappeared_reason": None,
            "relocation_prompt": None,
            "unavailable_reason": None,
            "unavailable_prompt": None,
            "unavailable_action": None,
        }

    try:
        insp = orca_projects_mod.inspect_local_directory(
            disk_candidate,
            base_env=dict(environ),
            timeout=git_timeout_seconds,
            runtime_root=prog_root,
            excluded_roots=(Path(projects_base),) if projects_base else None,
        )
    except orca_projects_mod.GitUnavailableError as git_err:
        reason = str(git_err.details.get("reason") or git_err.code or "git_not_found")
        action = orca_projects_mod._git_unavailable_action(reason)
        prompt = orca_projects_mod._build_git_unavailable_prompt(
            display_name,
            project_id or display_name,
            reason,
            str(git_err),
        )
        return {
            "availability": "tool_unavailable",
            "needs_relocation": False,
            "disappeared_reason": None,
            "relocation_prompt": None,
            "unavailable_reason": reason,
            "unavailable_prompt": prompt,
            "unavailable_action": action,
        }
    except orca_projects_mod.ProjectOperationError:
        return {
            "availability": "disappeared",
            "needs_relocation": True,
            "disappeared_reason": "git_metadata_invalid",
            "relocation_prompt": (
                f"Configured Git project '{display_name}' at '{raw_path}' has invalid or reparse Git metadata."
            ),
            "unavailable_reason": None,
            "unavailable_prompt": None,
            "unavailable_action": None,
        }

    if insp.state != "existing_git":
        return {
            "availability": "disappeared",
            "needs_relocation": True,
            "disappeared_reason": "git_metadata_missing",
            "relocation_prompt": (
                f"Configured Git project '{display_name}' disappeared or lost '.git' metadata at '{raw_path}' ({insp.state})."
            ),
            "unavailable_reason": None,
            "unavailable_prompt": None,
            "unavailable_action": None,
        }

    return {
        "availability": "available",
        "needs_relocation": False,
        "disappeared_reason": None,
        "relocation_prompt": None,
        "unavailable_reason": None,
        "unavailable_prompt": None,
        "unavailable_action": None,
    }


def detect_windows_architecture(*, env: Mapping[str, str] | None = None) -> Literal["arm64", "x64"]:
    """Detect native Windows OS architecture (handling WOW64 via PROCESSOR_ARCHITEW6432)."""
    environ = env if env is not None else os.environ
    for var_name in ("PROCESSOR_ARCHITEW6432", "PROCESSOR_ARCHITECTURE"):
        raw = environ.get(var_name, "").strip().upper()
        if raw == "ARM64":
            return "arm64"
    return "x64"


def official_orca_install_source(
    *,
    arch: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return verified upstream official Orca Windows download & installer metadata."""
    eff_arch = (arch.strip().lower() if isinstance(arch, str) and arch.strip() else detect_windows_architecture(env=env))
    if eff_arch == "arm64":
        filename = OFFICIAL_ORCA_WIN_ARM64_FILENAME
        installer_url = OFFICIAL_ORCA_WIN_ARM64_INSTALLER_URL
        manifest_url = OFFICIAL_ORCA_WIN_ARM64_MANIFEST_URL
    else:
        eff_arch = "x64"
        filename = OFFICIAL_ORCA_WIN_X64_FILENAME
        installer_url = OFFICIAL_ORCA_WIN_X64_INSTALLER_URL
        manifest_url = OFFICIAL_ORCA_WIN_X64_MANIFEST_URL
    return {
        "publisher": OFFICIAL_ORCA_PUBLISHER,
        "signing_publisher": OFFICIAL_ORCA_SIGNING_PUBLISHER,
        "architecture": eff_arch,
        "download_page_url": OFFICIAL_ORCA_DOWNLOAD_PAGE_URL,
        "releases_url": OFFICIAL_ORCA_RELEASES_URL,
        "installer_filename": filename,
        "installer_url": installer_url,
        "manifest_url": manifest_url,
        "silent_install_allowed": False,
        "elevation_allowed": False,
    }


def parse_electron_builder_latest_yml(
    yaml_text: str,
    *,
    expected_filename: str | None = None,
) -> dict[str, Any]:
    """Parse electron-builder `latest.yml` / `latest-arm64.yml` strictly with stdlib (version, path, size, sha512)."""
    if not isinstance(yaml_text, str) or not yaml_text.strip() or len(yaml_text) > 65536:
        raise UserConfigError("Invalid or oversized Orca release manifest (latest.yml).", code="invalid_orca_manifest")
    version: str | None = None
    top_path: str | None = None
    top_sha512: str | None = None
    top_size: int | None = None
    for raw_line in yaml_text.splitlines():
        if not raw_line or raw_line[0].isspace() or raw_line.lstrip().startswith("#"):
            continue
        key, sep, val = raw_line.partition(":")
        if not sep:
            continue
        k = key.strip()
        v = val.strip().strip("'").strip('"')
        if k == "version" and v:
            version = v
        elif k == "path" and v:
            top_path = v
        elif k == "sha512" and v:
            top_sha512 = v
        elif k == "size" and v.isdigit():
            top_size = int(v)

    if top_size is None:
        size_matches = re.findall(r"(?m)^\s*size:\s*([0-9]+)\s*$", yaml_text)
        if len(size_matches) >= 1:
            top_size = int(size_matches[0])

    if not top_sha512:
        raise UserConfigError("Official Orca manifest is missing a top-level sha512 digest.", code="invalid_orca_manifest")
    try:
        sha512_bytes = base64.b64decode(top_sha512, validate=True)
    except Exception as error:
        raise UserConfigError("Official Orca manifest sha512 is not valid base64.", code="invalid_orca_manifest") from error
    if len(sha512_bytes) != 64:
        raise UserConfigError("Official Orca manifest sha512 must decode to 64 bytes.", code="invalid_orca_manifest")
    if expected_filename and top_path and Path(top_path).name.lower() != expected_filename.lower():
        raise UserConfigError(
            f"Official Orca manifest path '{top_path}' does not match expected '{expected_filename}'.",
            code="invalid_orca_manifest",
        )
    if top_size is not None and (top_size <= 0 or top_size > MAX_ORCA_INSTALLER_BYTES):
        raise UserConfigError("Official Orca manifest reports an invalid installer file size.", code="invalid_orca_manifest")
    return {
        "version": version,
        "path": top_path or expected_filename,
        "sha512_base64": top_sha512,
        "sha512_hex": sha512_bytes.hex(),
        "size": top_size,
    }

OrcaSelectionMode = Literal["auto", "manual"]


class UserConfigError(ValueError):
    """Structured error for per-user startup config, credentials, discovery, or migration."""

    code: str = "user_config_error"

    def __init__(self, message: str, *, code: str | None = None, details: dict[str, Any] | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code
        self.details: dict[str, Any] = dict(details) if details else {}

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": {
                "code": self.code,
                "type": type(self).__name__,
                "message": str(self),
            },
        }
        if self.details:
            payload["error"]["details"] = self.details
        return payload


class CredentialProtectError(UserConfigError):
    code = "dpapi_credential_error"


class MigrationError(UserConfigError):
    code = "migration_error"


class MigrationSourceBusyError(MigrationError):
    code = "migration_source_has_active_jobs"


class MigrationTargetNotEmptyError(MigrationError):
    code = "migration_target_not_empty"


class MigrationTargetBusyError(MigrationError):
    code = "migration_target_busy"


def _is_reparse_entry(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(stat.S_ISLNK(info.st_mode) or reparse)


def _path_reparse_segment(path: Path) -> Path | None:
    candidate = path if path.is_absolute() else Path.cwd() / path
    if not candidate.anchor:
        return None
    current = Path(candidate.anchor)
    for part in candidate.parts[1:]:
        current /= part
        if _is_reparse_entry(current):
            return current
    return None


def _normalize_windows_path_string(raw: str | Path, *, role: str) -> str:
    text = str(raw).strip() if isinstance(raw, Path) else (raw.strip() if isinstance(raw, str) else "")
    if not text or "\x00" in text:
        raise UserConfigError(f"Provide a non-empty local Windows path for {role}.")
    if text.startswith(("\\\\", "//")):
        raise UserConfigError(f"{role} cannot be a UNC, network, or device path.")
    return text.replace("/", "\\")


def validate_local_windows_path(
    raw: str | Path,
    *,
    role: str,
    allow_missing: bool = True,
    forbid_system_dirs: bool = False,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Validate an absolute drive-rooted local Windows path and reject any symlink or reparse segment."""
    normalized = _normalize_windows_path_string(raw, role=role)
    candidate = Path(normalized)
    if (
        not candidate.is_absolute()
        or not candidate.drive
        or candidate.drive.startswith("\\\\")
        or candidate.root != "\\"
    ):
        raise UserConfigError(
            f"{role} must be a drive-rooted absolute local Windows path (for example 'C:\\Users\\Alice\\AppData\\Local\\AgentBridge')."
        )
    for part in candidate.parts[1:]:
        if ":" in part or part in {".", ".."} or any(ord(ch) < 32 or ord(ch) == 127 for ch in part):
            raise UserConfigError(f"{role} contains unsupported or relative segments: {raw}")

    drive_root = Path(candidate.anchor)
    if not drive_root.exists():
        raise UserConfigError(
            f"Drive '{candidate.drive}\\' for {role} is unavailable; choose a mounted local drive."
        )

    reparse = _path_reparse_segment(candidate)
    if reparse is not None:
        raise UserConfigError(
            f"{role} traverses a symlink or reparse point ({reparse}); use real non-reparse local paths.",
            code="reparse_point_rejected",
            details={"path": str(candidate), "reparse_segment": str(reparse)},
        )

    resolved = candidate.resolve(strict=False)
    if resolved == Path(resolved.anchor):
        raise UserConfigError(f"{role} cannot be a bare drive root ({resolved}).")

    reparse_resolved = _path_reparse_segment(resolved)
    if reparse_resolved is not None:
        raise UserConfigError(
            f"{role} resolves through a symlink or reparse point ({reparse_resolved}); use real non-reparse local paths.",
            code="reparse_point_rejected",
            details={"path": str(resolved), "reparse_segment": str(reparse_resolved)},
        )

    if forbid_system_dirs:
        environ = env if env is not None else os.environ
        for var in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            val = environ.get(var, "").strip()
            if not val:
                continue
            sys_path = Path(val)
            if sys_path.is_absolute() and not sys_path.drive.startswith("\\\\"):
                with suppress(OSError):
                    resolved_sys = sys_path.resolve(strict=False)
                    if resolved == resolved_sys or resolved.is_relative_to(resolved_sys):
                        raise UserConfigError(
                            f"{role} ('{resolved}') cannot be inside protected system directory '{resolved_sys}'."
                        )

    if not allow_missing and not resolved.exists():
        raise UserConfigError(f"{role} does not exist: {resolved}")
    return resolved


def probe_directory_writable(directory: Path, *, role: str = "state directory") -> tuple[bool, str | None]:
    """Check whether an existing directory (or nearest existing ancestor if missing) is writable without leaving files."""
    target = directory
    while not target.exists():
        parent = target.parent
        if parent == target:
            return False, f"{role} drive root does not exist: {directory}"
        target = parent
    if _is_reparse_entry(target) or not target.is_dir():
        return False, f"{role} ancestor is not a real directory: {target}"
    probe = target / f".agentbridge-write-probe-{secrets.token_hex(8)}"
    try:
        fd = os.open(str(probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    except OSError as error:
        return False, f"{role} is not writable ({type(error).__name__}): {target}"
    finally:
        with suppress(OSError):
            probe.unlink()
    return True, None


def default_user_root(*, env: Mapping[str, str] | None = None) -> Path:
    """Return the default per-user Agent Bridge root (`%LOCALAPPDATA%\\AgentBridge`) without creating it."""
    environ = env if env is not None else os.environ
    local_app_data = environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        base = validate_local_windows_path(
            local_app_data,
            role="LOCALAPPDATA",
            forbid_system_dirs=True,
            env=environ,
        )
        return base / DEFAULT_USER_APP_DIR_NAME
    user_profile = environ.get("USERPROFILE", "").strip()
    if user_profile:
        prof = validate_local_windows_path(
            user_profile,
            role="USERPROFILE",
            forbid_system_dirs=True,
            env=environ,
        )
        return prof / "AppData" / "Local" / DEFAULT_USER_APP_DIR_NAME
    raise UserConfigError(
        "Neither LOCALAPPDATA nor USERPROFILE is set; pass an explicit --user-root or --state-dir path."
    )


def default_user_config_path(*, env: Mapping[str, str] | None = None) -> Path:
    return default_user_root(env=env) / "user-config.json"


# ---------------------------------------------------------------------------
# Windows CurrentUser DPAPI (100% compatible with PowerShell ConvertTo-SecureString)
# ---------------------------------------------------------------------------


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _win_dpapi_handles():
    if os.name != "nt":
        raise CredentialProtectError("Windows CurrentUser DPAPI is supported on Windows only.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wt.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        wt.LPVOID,
        wt.LPVOID,
        wt.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wt.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wt.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        wt.LPVOID,
        wt.LPVOID,
        wt.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wt.BOOL
    kernel32.LocalFree.argtypes = [wt.HLOCAL]
    kernel32.LocalFree.restype = wt.HLOCAL
    return crypt32, kernel32


def protect_dpapi_secret(plaintext: str) -> str:
    """Encrypt a UTF-16LE string with Windows CurrentUser DPAPI, returning PowerShell-compatible hex."""
    if not isinstance(plaintext, str) or not plaintext:
        raise CredentialProtectError("Secret to protect must be a non-empty string.")
    crypt32, kernel32 = _win_dpapi_handles()
    raw = plaintext.encode("utf-16-le")
    in_buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = _DATA_BLOB(len(raw), in_buf)
    blob_out = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        err_code = ctypes.GetLastError()
        raise CredentialProtectError(
            f"Windows DPAPI CryptProtectData failed (WinError {err_code}).",
            details={"win_error": err_code},
        )
    try:
        protected = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)
    return protected.hex()


def unprotect_dpapi_secret(hex_ciphertext: str) -> str:
    """Decrypt a PowerShell-compatible hex DPAPI blob for the current Windows user."""
    if not isinstance(hex_ciphertext, str) or not hex_ciphertext.strip():
        raise CredentialProtectError("DPAPI credential file is empty.")
    cleaned = "".join(hex_ciphertext.strip().split())
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError as error:
        raise CredentialProtectError(
            "DPAPI credential file is corrupted or not valid hex ciphertext.",
            code="dpapi_corrupt_ciphertext",
        ) from error
    if not raw:
        raise CredentialProtectError("DPAPI credential payload is empty.", code="dpapi_corrupt_ciphertext")
    crypt32, kernel32 = _win_dpapi_handles()
    in_buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = _DATA_BLOB(len(raw), in_buf)
    blob_out = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        err_code = ctypes.GetLastError()
        raise CredentialProtectError(
            "Failed to decrypt bearer.dpapi for the current Windows user; DPAPI credentials are "
            "per-user and cannot be shared across Windows accounts. Run per-user setup to generate "
            "a fresh bearer.dpapi for this Windows user.",
            code="dpapi_unprotect_failed",
            details={"win_error": err_code},
        )
    try:
        plain_bytes = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)
    try:
        return plain_bytes.decode("utf-16-le")
    except UnicodeDecodeError as error:
        raise CredentialProtectError(
            "Decrypted DPAPI payload is not valid UTF-16LE text.",
            code="dpapi_invalid_plaintext",
        ) from error


def write_bearer_dpapi_file(
    dpapi_path: Path,
    token: str | None = None,
    *,
    overwrite: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Create (or rotate) a CurrentUser DPAPI `bearer.dpapi` file atomically without writing plaintext to disk."""
    resolved = validate_local_windows_path(
        dpapi_path,
        role="bearer DPAPI path",
        forbid_system_dirs=True,
        env=env,
    )
    if resolved.exists() and not overwrite:
        if not resolved.is_file():
            raise CredentialProtectError(f"Bearer DPAPI path is not a regular file: {resolved}")
        # Verify existing file is decryptable and valid for the current Windows user.
        existing_token = read_bearer_dpapi_file(resolved, env=env)
        del existing_token
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
        return {
            "path": str(resolved),
            "created": False,
            "rotated": False,
            "ciphertext_sha256_prefix": digest[:16],
        }

    secret_val = token if token is not None else secrets.token_urlsafe(32)
    if not BEARER_PATTERN.fullmatch(secret_val):
        raise CredentialProtectError(
            "Bearer token must be 32–256 URL-safe characters ([A-Za-z0-9_-])."
        )
    hex_blob = protect_dpapi_secret(secret_val)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    reparse_parent = _path_reparse_segment(resolved.parent)
    if reparse_parent is not None:
        raise CredentialProtectError(
            f"Bearer DPAPI parent traverses a symlink or reparse point ({reparse_parent})."
        )
    encoded = (hex_blob + "\n").encode("ascii")
    tmp = resolved.parent / f".bearer-{secrets.token_hex(8)}.tmp"
    existed = resolved.exists()
    try:
        with tmp.open("wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, resolved)
    finally:
        with suppress(OSError):
            if tmp.exists():
                tmp.unlink()
    digest = hashlib.sha256(encoded).hexdigest()
    return {
        "path": str(resolved),
        "created": not existed,
        "rotated": existed,
        "ciphertext_sha256_prefix": digest[:16],
    }


def read_bearer_dpapi_file(dpapi_path: Path, *, env: Mapping[str, str] | None = None) -> str:
    """Read and decrypt a CurrentUser DPAPI `bearer.dpapi` file, validating token syntax."""
    resolved = validate_local_windows_path(
        dpapi_path,
        role="bearer DPAPI path",
        allow_missing=False,
        env=env,
    )
    if not resolved.is_file():
        raise CredentialProtectError(f"Bearer DPAPI path is not a regular file: {resolved}")
    try:
        with resolved.open("rb") as handle:
            raw = handle.read(MAX_DPAPI_FILE_BYTES + 1)
    except OSError as error:
        raise CredentialProtectError(
            f"Bearer DPAPI file could not be read ({type(error).__name__}): {resolved}"
        ) from error
    if not raw or len(raw) > MAX_DPAPI_FILE_BYTES:
        raise CredentialProtectError("Bearer DPAPI file is empty or exceeds 32 KiB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise CredentialProtectError("Bearer DPAPI file is not valid UTF-8/ASCII hex text.") from error
    token = unprotect_dpapi_secret(text)
    if not BEARER_PATTERN.fullmatch(token):
        raise CredentialProtectError(
            "Decrypted bearer.dpapi token does not match required format (32–256 URL-safe characters)."
        )
    return token


def set_windows_clipboard_unicode(text: str) -> None:
    """Copy a Unicode string directly to the Windows Clipboard via Win32 APIs (zero subprocesses or stdout)."""
    if not isinstance(text, str) or not text:
        raise UserConfigError("Clipboard text must be a non-empty string.", code="clipboard_error")
    if os.name != "nt":
        raise UserConfigError("Windows Clipboard API is available on Windows only.", code="clipboard_error")
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.OpenClipboard.restype = wt.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wt.BOOL
    user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    user32.SetClipboardData.restype = wt.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wt.BOOL
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wt.HGLOBAL
    kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalLock.restype = wt.LPVOID
    kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    kernel32.GlobalUnlock.restype = wt.BOOL
    kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
    kernel32.GlobalFree.restype = wt.HGLOBAL

    encoded = text.encode("utf-16-le") + b"\x00\x00"
    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
    if not opened:
        err = ctypes.get_last_error()
        raise UserConfigError(
            f"Could not open Windows Clipboard (WinError {err}); retry in a moment.",
            code="clipboard_busy",
        )
    hmem = None
    transferred = False
    try:
        if not user32.EmptyClipboard():
            err = ctypes.get_last_error()
            raise UserConfigError(f"EmptyClipboard failed (WinError {err}).", code="clipboard_error")
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not hmem:
            err = ctypes.get_last_error()
            raise UserConfigError(f"GlobalAlloc failed (WinError {err}).", code="clipboard_error")
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            err = ctypes.get_last_error()
            raise UserConfigError(f"GlobalLock failed (WinError {err}).", code="clipboard_error")
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            err = ctypes.get_last_error()
            raise UserConfigError(f"SetClipboardData failed (WinError {err}).", code="clipboard_error")
        transferred = True
    finally:
        if hmem and not transferred:
            kernel32.GlobalFree(hmem)
        user32.CloseClipboard()


def copy_bearer_token_to_clipboard(
    config_path: Path | str,
    *,
    env: Mapping[str, str] | None = None,
    clipboard_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Decrypt CurrentUser `bearer.dpapi` in-memory and place it on the Windows Clipboard.

    Never prints, logs, or includes the plaintext bearer token in the returned receipt.
    """
    environ = env if env is not None else os.environ
    cfg = load_user_config_readonly(config_path, must_exist=True, env=environ)
    assert cfg is not None
    if not cfg.bearer_dpapi_path:
        raise CredentialProtectError(
            "No bearer_dpapi_path is configured in user-config.json; run 'user_config.py ensure-token --config <path>'.",
            code="bearer_dpapi_missing",
        )
    dpapi_p = validate_local_windows_path(
        cfg.bearer_dpapi_path,
        role="bearer DPAPI path",
        allow_missing=False,
        env=environ,
    )
    token = read_bearer_dpapi_file(dpapi_p, env=environ)
    try:
        setter = clipboard_fn if clipboard_fn is not None else set_windows_clipboard_unicode
        setter(token)
    finally:
        del token
    digest = hashlib.sha256(dpapi_p.read_bytes()).hexdigest()
    return {
        "ok": True,
        "copied_to_clipboard": True,
        "mcp_url": f"http://127.0.0.1:{cfg.port}/mcp",
        "connector_project": cfg.connector_project,
        "credential_path": str(dpapi_p),
        "ciphertext_sha256_prefix": digest[:16],
    }


# ---------------------------------------------------------------------------
# Safe Orca CLI Auto-Discovery & Manual Override Validation
# ---------------------------------------------------------------------------


def _discovery_excluded_roots(
    *,
    runtime_root: Path | None = None,
    workspace: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    environ = env if env is not None else os.environ
    protected_parents: set[Path] = set()
    for var in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "LOCALAPPDATA", "APPDATA", "USERPROFILE"):
        raw = environ.get(var, "").strip()
        if not raw:
            continue
        p = Path(raw)
        if p.is_absolute() and not p.drive.startswith("\\\\"):
            with suppress(OSError):
                protected_parents.add(p.resolve(strict=False))

    excluded: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path | None) -> None:
        if p is None or not p.is_absolute() or p.drive.startswith("\\\\"):
            return
        with suppress(OSError):
            rp = p.resolve(strict=False)
            if rp == Path(rp.anchor):
                return
            if any(rp == prot or prot.is_relative_to(rp) for prot in protected_parents):
                return
            key = os.path.normcase(str(rp))
            if key not in seen:
                seen.add(key)
                excluded.append(rp)

    for tmp_raw in (environ.get("TEMP", ""), environ.get("TMP", "")):
        if tmp_raw.strip():
            _add(Path(tmp_raw.strip()))
    if runtime_root is not None:
        _add(runtime_root)
    if workspace is not None:
        _add(workspace)
    return tuple(excluded)


def _is_under_any(path: Path, roots: Sequence[Path]) -> bool:
    for r in roots:
        if path == r or path.is_relative_to(r):
            return True
    return False


def validate_manual_orca_exe(raw_path: str | Path, *, role: str = "BRIDGE_ORCA_EXE") -> Path:
    """Validate an explicitly selected local Orca CLI executable (supports .exe/.cmd/.bat for local tests)."""
    resolved = validate_local_windows_path(raw_path, role=role, allow_missing=False)
    if not resolved.is_file():
        raise UserConfigError(f"Configured {role} is not an executable file: {raw_path}")
    return resolved


_WIN_ENV_TOKEN_RE = re.compile(r"%([A-Za-z_][A-Za-z0-9_()]*)%")


def _expand_windows_env_vars(raw: str, environ: Mapping[str, str]) -> str:
    """Expand `%VAR%` placeholders case-insensitively against `environ` without leaking `os.environ`."""
    if "%" not in raw:
        return raw
    ci_map = {k.upper(): v for k, v in environ.items() if isinstance(v, str)}
    return _WIN_ENV_TOKEN_RE.sub(lambda m: ci_map.get(m.group(1).upper(), m.group(0)), raw)


def _extract_orca_dir_from_uninstall_entry(entry: Mapping[str, Any]) -> list[Path]:
    """Extract candidate Orca installation root directories from a Windows Uninstall registry record."""
    disp_name = str(entry.get("DisplayName") or "").strip()
    publisher = str(entry.get("Publisher") or "").strip().lower()
    url_about = str(entry.get("URLInfoAbout") or entry.get("HelpLink") or "").strip().lower()
    if not disp_name:
        return []
    name_low = disp_name.lower()
    is_orca_name = name_low == "orca" or name_low.startswith("orca ")
    is_official_pub = (
        publisher == OFFICIAL_ORCA_PUBLISHER
        or "stably" in publisher
        or "stablyai/orca" in url_about
        or "orca.dev" in url_about
    )
    if not (is_orca_name and is_official_pub):
        return []

    dirs: list[Path] = []
    install_loc = str(entry.get("InstallLocation") or "").strip().strip('"')
    if install_loc:
        dirs.append(Path(install_loc))

    icon_raw = str(entry.get("DisplayIcon") or "").strip()
    if icon_raw:
        icon_part = icon_raw.split(",", 1)[0].strip().strip('"')
        if icon_part:
            p_icon = Path(icon_part)
            dirs.append(p_icon.parent if p_icon.suffix.lower() == ".exe" else p_icon)

    for key_name in ("UninstallString", "QuietUninstallString"):
        uninst = str(entry.get(key_name) or "").strip()
        if not uninst:
            continue
        if uninst.startswith('"'):
            end_q = uninst.find('"', 1)
            exe_str = uninst[1:end_q].strip() if end_q > 1 else ""
        else:
            exe_str = uninst.split(None, 1)[0].strip()
        if exe_str:
            p_un = Path(exe_str)
            if p_un.suffix.lower() == ".exe":
                dirs.append(p_un.parent)
    return dirs


def _should_query_live_windows_registry(environ: Mapping[str, str]) -> bool:
    """Query live Windows Registry ONLY when `environ` represents the real current Windows user session.

    Scrubbed or redirected test environments (`LOCALAPPDATA` unset or pointing to a synthetic folder
    different from `%USERPROFILE%\\AppData\\Local`, whether in-process or in a child subprocess)
    never read the host user's HKCU/HKLM registry, preserving deterministic test isolation.
    """
    if os.name != "nt":
        return False
    if environ.get("BRIDGE_DISABLE_ORCA_REGISTRY_PROBE", "").strip().lower() in {"1", "true", "yes"}:
        return False
    env_lad = environ.get("LOCALAPPDATA", "").strip()
    env_prof = environ.get("USERPROFILE", "").strip()
    if not env_lad or not env_prof:
        return False
    try:
        expected_user_lad = (Path(env_prof) / "AppData" / "Local").resolve(strict=False)
        actual_lad = Path(env_lad).resolve(strict=False)
        if os.path.normcase(str(actual_lad)) != os.path.normcase(str(expected_user_lad)):
            return False
        host_prof = os.environ.get("USERPROFILE", "").strip()
        if host_prof and os.path.normcase(str(Path(env_prof).resolve(strict=False))) != os.path.normcase(
            str(Path(host_prof).resolve(strict=False))
        ):
            return False
        return True
    except OSError:
        return False


def _read_windows_registry_orca_hints(
    environ: Mapping[str, str],
    *,
    registry_hints: Mapping[str, Any] | None = None,
) -> dict[str, list[Any]]:
    """Return Windows Registry uninstall records and live User/Machine PATH strings for immediate Orca re-discovery."""
    raw_override = environ.get("BRIDGE_ORCA_REGISTRY_HINTS_JSON", "").strip()
    source_obj: Mapping[str, Any] | None = registry_hints
    if source_obj is None and raw_override:
        with suppress(ValueError, TypeError):
            parsed = json.loads(raw_override)
            if isinstance(parsed, dict):
                source_obj = parsed
    if source_obj is not None:
        raw_uninst = source_obj.get("uninstall_entries")
        raw_paths = source_obj.get("registry_paths")
        return {
            "uninstall_entries": [e for e in raw_uninst if isinstance(e, Mapping)] if isinstance(raw_uninst, list) else [],
            "registry_paths": [str(p) for p in raw_paths if isinstance(p, str)] if isinstance(raw_paths, list) else [],
        }

    if not _should_query_live_windows_registry(environ):
        return {"uninstall_entries": [], "registry_paths": []}

    uninstall_entries: list[dict[str, str]] = []
    registry_paths: list[str] = []
    with suppress(Exception):
        import winreg

        for root_hive, subkey in (
            (winreg.HKEY_CURRENT_USER, r"Environment"),
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        ):
            with suppress(OSError):
                with winreg.OpenKey(root_hive, subkey, 0, winreg.KEY_READ) as k_env:
                    val, _ = winreg.QueryValueEx(k_env, "Path")
                    if isinstance(val, str) and val.strip():
                        registry_paths.append(_expand_windows_env_vars(val, environ))

        uninstall_locations = (
            (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        )
        wanted_fields = (
            "DisplayName",
            "Publisher",
            "InstallLocation",
            "DisplayIcon",
            "UninstallString",
            "QuietUninstallString",
            "URLInfoAbout",
            "HelpLink",
        )
        for root_hive, base_subkey in uninstall_locations:
            with suppress(OSError):
                with winreg.OpenKey(root_hive, base_subkey, 0, winreg.KEY_READ) as k_base:
                    num_sub, _, _ = winreg.QueryInfoKey(k_base)
                    for idx in range(min(num_sub, 2048)):
                        with suppress(OSError):
                            child_name = winreg.EnumKey(k_base, idx)
                            with winreg.OpenKey(k_base, child_name, 0, winreg.KEY_READ) as k_child:
                                rec: dict[str, str] = {}
                                for fld in wanted_fields:
                                    with suppress(OSError):
                                        v_fld, _ = winreg.QueryValueEx(k_child, fld)
                                        if isinstance(v_fld, str) and v_fld.strip():
                                            rec[fld] = _expand_windows_env_vars(v_fld.strip(), environ)
                                if rec.get("DisplayName"):
                                    uninstall_entries.append(rec)
    return {
        "uninstall_entries": uninstall_entries,
        "registry_paths": registry_paths,
    }


def discover_orca_executables(
    *,
    env: Mapping[str, str] | None = None,
    runtime_root: Path | None = None,
    workspace: Path | None = None,
    registry_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Safely probe standard per-user/machine locations, safe PATH, and live Windows Registry for `orca.exe`.

    Probe order:
    1. `ORCA_CLI_COMMAND` (when explicitly set)
    2. `%LOCALAPPDATA%\\Programs\\orca\\resources\\bin\\orca.exe` (only when `LOCALAPPDATA` is set)
    3. `%ProgramFiles%\\orca\\resources\\bin\\orca.exe` (only when `ProgramFiles` is set)
    4. `%ProgramFiles(x86)%\\orca\\resources\\bin\\orca.exe` (only when `ProgramFiles(x86)` is set)
    5. Safe process `PATH` directories containing `orca.exe` (excluding temp/runtime/workspace trees)
    6. Official Windows Uninstall Registry entries for `stablyai` / `Orca` (`<dir>\\resources\\bin\\orca.exe`)
    7. Live Windows User/Machine Registry `Path` entries (catches fresh NSIS installs in an already-open session
       even when `ORCA_CLI_COMMAND` is absent and process `os.environ['PATH']` predates installation)

    Never falls back to `%USERPROFILE%\\AppData\\Local` or host registry when `LOCALAPPDATA` is unset or
    redirected so scrubbed test environments remain cleanly isolated.
    """
    environ = env if env is not None else os.environ
    excluded = _discovery_excluded_roots(runtime_root=runtime_root, workspace=workspace, env=environ)
    candidates: list[dict[str, str]] = []
    reparse_rejected: list[dict[str, str]] = []
    skipped_untrusted: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    def _consider(raw: Path, source: str, *, require_exe_name: bool = True) -> None:
        if not raw.is_absolute() or not raw.drive or raw.drive.startswith("\\\\") or raw.root != "\\":
            return
        if require_exe_name and (raw.suffix.lower() != ".exe" or raw.name.lower() != "orca.exe"):
            return
        if not require_exe_name and raw.suffix.lower() != ".exe":
            return
        if not Path(raw.anchor).exists():
            return
        reparse = _path_reparse_segment(raw)
        if reparse is not None:
            reparse_rejected.append({"source": source, "path": str(raw), "reparse_segment": str(reparse)})
            return
        if not raw.exists() or not raw.is_file():
            return
        try:
            resolved = raw.resolve(strict=True)
        except OSError:
            return
        reparse_res = _path_reparse_segment(resolved)
        if reparse_res is not None:
            reparse_rejected.append({"source": source, "path": str(resolved), "reparse_segment": str(reparse_res)})
            return
        if resolved.suffix.lower() != ".exe":
            return
        if (resolved.parent / "resources" / "app.asar").exists() or (
            resolved.parent / "Uninstall Orca.exe"
        ).exists():
            skipped_untrusted.append({
                "source": source,
                "path": str(resolved),
                "reason": "electron_gui_binary_not_cli",
            })
            return
        if _is_under_any(resolved, excluded):
            skipped_untrusted.append({"source": source, "path": str(resolved), "reason": "excluded_temp_or_runtime_or_workspace"})
            return
        key = os.path.normcase(str(resolved))
        if key in seen_keys:
            return
        seen_keys.add(key)
        candidates.append({"source": source, "path": str(resolved)})

    # 1. Explicit ORCA_CLI_COMMAND
    orca_cmd_env = environ.get("ORCA_CLI_COMMAND", "").strip().strip('"')
    if orca_cmd_env:
        _consider(Path(orca_cmd_env), "env_orca_cli_command", require_exe_name=False)

    # 2. Per-user %LOCALAPPDATA% install
    local_app = environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        lad = Path(local_app)
        _consider(lad / "Programs" / "orca" / "resources" / "bin" / "orca.exe", "localappdata")
        _consider(lad / "Programs" / "Orca" / "resources" / "bin" / "orca.exe", "localappdata")

    # 3. Machine-wide %ProgramFiles% / %ProgramFiles(x86)%
    for var_name, source_label in (("ProgramFiles", "program_files"), ("ProgramFiles(x86)", "program_files_x86")):
        pf = environ.get(var_name, "").strip()
        if pf:
            pf_dir = Path(pf)
            _consider(pf_dir / "orca" / "resources" / "bin" / "orca.exe", source_label)
            _consider(pf_dir / "Orca" / "resources" / "bin" / "orca.exe", source_label)

    # 4. Safe process PATH entries
    for raw_entry in environ.get("PATH", "").split(os.pathsep):
        entry = raw_entry.strip().strip('"')
        if not entry or entry == ".":
            continue
        entry_path = Path(entry)
        if not entry_path.is_absolute() or entry_path.drive.startswith("\\\\"):
            continue
        _consider(entry_path / "orca.exe", "path")

    # 5 & 6. Live Windows Registry Uninstall entries + live User/Machine Registry Path
    reg_info = _read_windows_registry_orca_hints(environ, registry_hints=registry_hints)
    for u_entry in reg_info["uninstall_entries"]:
        for install_dir in _extract_orca_dir_from_uninstall_entry(u_entry):
            _consider(install_dir / "resources" / "bin" / "orca.exe", "windows_registry_uninstall")
    for reg_path_blob in reg_info["registry_paths"]:
        for raw_entry in reg_path_blob.split(os.pathsep):
            entry = raw_entry.strip().strip('"')
            if not entry or entry == ".":
                continue
            entry_path = Path(entry)
            if not entry_path.is_absolute() or entry_path.drive.startswith("\\\\"):
                continue
            _consider(entry_path / "orca.exe", "windows_registry_path")

    selected = candidates[0]["path"] if candidates else None
    selected_source = candidates[0]["source"] if candidates else None
    return {
        "found": selected is not None,
        "selected": selected,
        "selected_source": selected_source,
        "candidates": candidates,
        "reparse_rejected": reparse_rejected,
        "skipped_untrusted": skipped_untrusted,
    }


def discover_orca_executable(
    *,
    env: Mapping[str, str] | None = None,
    runtime_root: Path | None = None,
    workspace: Path | None = None,
    registry_hints: Mapping[str, Any] | None = None,
) -> Path | None:
    report = discover_orca_executables(
        env=env,
        runtime_root=runtime_root,
        workspace=workspace,
        registry_hints=registry_hints,
    )
    return Path(report["selected"]) if report["selected"] else None


def resolve_effective_orca_executable(
    cfg: "UserConfig | None" = None,
    *,
    explicit_orca_exe: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    runtime_root: Path | None = None,
    workspace: Path | None = None,
    registry_hints: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve effective `orca.exe` across explicit overrides, `user-config.json` (`auto`/`manual`), and live discovery.

    - Explicit override (`--orca-exe` / `BRIDGE_ORCA_EXE`) and `orca_selection_mode='manual'` fail closed when
      their pinned path disappears or is invalid (never silently substituting a different binary).
    - `orca_selection_mode='auto'` automatically adopts a newly discovered `orca.exe` if a previously cached
      auto-discovered path disappeared (for example after reinstalling Orca to `%ProgramFiles%` or another drive),
      while still honoring a valid existing `cfg.orca_exe` when launched under a minimal environment.
    """
    environ = env if env is not None else os.environ
    prog_root = (runtime_root or _RUNTIME_ROOT).resolve()
    discovery = discover_orca_executables(
        env=environ,
        runtime_root=prog_root,
        workspace=workspace,
        registry_hints=registry_hints,
    )

    def _classify_missing_or_invalid(raw_p: Path | str, role_label: str) -> tuple[str, str]:
        try:
            validated_p = validate_local_windows_path(raw_p, role=role_label, allow_missing=True, env=environ)
            if not validated_p.exists():
                return "disappeared", f"Configured {role_label} does not exist: {validated_p}"
            return "invalid_configured_path", f"Configured {role_label} is not an executable file: {validated_p}"
        except UserConfigError as err:
            return "invalid_configured_path", str(err)

    if explicit_orca_exe is not None and str(explicit_orca_exe).strip():
        raw_exp = str(explicit_orca_exe).strip()
        try:
            valid_exp = validate_manual_orca_exe(raw_exp, role="BRIDGE_ORCA_EXE")
            return {
                "selection_mode": "explicit_override",
                "configured_path": raw_exp,
                "effective_path": str(valid_exp),
                "path_status": "ready",
                "error": None,
                "discovery": discovery,
                "recovered_new_auto_path": False,
            }
        except UserConfigError as error:
            st, msg = _classify_missing_or_invalid(raw_exp, "BRIDGE_ORCA_EXE")
            return {
                "selection_mode": "explicit_override",
                "configured_path": raw_exp,
                "effective_path": None,
                "path_status": st,
                "error": str(error) or msg,
                "discovery": discovery,
                "recovered_new_auto_path": False,
            }

    mode = cfg.orca_selection_mode if cfg is not None else "auto"
    configured = cfg.orca_exe if cfg is not None else None

    if mode == "manual":
        if not configured:
            return {
                "selection_mode": "manual",
                "configured_path": None,
                "effective_path": None,
                "path_status": "invalid_configured_path",
                "error": "Manual Orca selection mode has no configured orca_exe path.",
                "discovery": discovery,
                "recovered_new_auto_path": False,
            }
        try:
            valid_man = validate_manual_orca_exe(configured, role="configured orca_exe")
            return {
                "selection_mode": "manual",
                "configured_path": configured,
                "effective_path": str(valid_man),
                "path_status": "ready",
                "error": None,
                "discovery": discovery,
                "recovered_new_auto_path": False,
            }
        except UserConfigError as error:
            st, _ = _classify_missing_or_invalid(configured, "configured orca_exe")
            return {
                "selection_mode": "manual",
                "configured_path": configured,
                "effective_path": None,
                "path_status": st,
                "error": str(error),
                "discovery": discovery,
                "recovered_new_auto_path": False,
            }

    # Auto mode
    configured_valid: Path | None = None
    configured_err: str | None = None
    configured_status: str = "not_found"
    if configured:
        try:
            configured_valid = validate_manual_orca_exe(configured, role="configured orca_exe")
        except UserConfigError as error:
            configured_err = str(error)
            configured_status, _ = _classify_missing_or_invalid(configured, "configured orca_exe")

    if configured_valid is not None:
        return {
            "selection_mode": "auto",
            "configured_path": configured,
            "effective_path": str(configured_valid),
            "path_status": "ready",
            "error": None,
            "discovery": discovery,
            "recovered_new_auto_path": False,
        }

    if discovery["selected"]:
        return {
            "selection_mode": "auto",
            "configured_path": configured,
            "effective_path": discovery["selected"],
            "path_status": "ready",
            "error": None,
            "discovery": discovery,
            "recovered_new_auto_path": configured is not None,
        }

    return {
        "selection_mode": "auto",
        "configured_path": configured,
        "effective_path": None,
        "path_status": configured_status if configured else "not_found",
        "error": configured_err,
        "discovery": discovery,
        "recovered_new_auto_path": False,
    }


def _assert_non_silent_unprivileged_command(argv: Sequence[str]) -> None:
    """Enforce no silent installer flags and no elevation launchers before starting any external installer."""
    if not argv:
        raise UserConfigError("Empty installer command.", code="invalid_installer_command")
    exe_name = Path(argv[0]).name.lower()
    if exe_name in {"runas.exe", "elevate.exe", "gsudo.exe", "sudo.exe"}:
        raise UserConfigError(
            f"Refusing elevated launcher '{exe_name}'; Orca setup must run as the current Windows user.",
            code="elevation_forbidden",
        )
    for arg in argv[1:]:
        norm = arg.strip().lower()
        if norm in FORBIDDEN_INSTALLER_SILENT_FLAGS or norm.startswith(("/silent", "/verysilent", "/quiet")):
            raise UserConfigError(
                f"Refusing silent installer argument '{arg}'; Orca setup must run interactively with user consent.",
                code="silent_install_forbidden",
            )


def open_official_orca_download_page(
    *,
    consent: bool,
    page: Literal["download", "releases"] = "download",
    open_url_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Open the verified official Orca download or GitHub releases page in the user's browser after explicit consent."""
    if consent is not True:
        raise UserConfigError(
            "Explicit user consent (consent=True) is required before opening an external download URL.",
            code="consent_required",
        )
    url = OFFICIAL_ORCA_RELEASES_URL if page == "releases" else OFFICIAL_ORCA_DOWNLOAD_PAGE_URL
    if url not in ALLOWED_OFFICIAL_ORCA_WEB_URLS or not url.startswith("https://"):
        raise UserConfigError(f"Refusing non-official URL: {url}", code="untrusted_orca_url")
    try:
        if open_url_fn is not None:
            open_url_fn(url)
        elif os.name == "nt" and hasattr(os, "startfile"):
            os.startfile(url)  # type: ignore[attr-defined]
        else:
            opened = webbrowser.open(url)
            if not opened:
                raise OSError("webbrowser.open returned False")
    except Exception as error:
        return {
            "ok": False,
            "status": "browser_open_failed",
            "url": url,
            "error": f"{type(error).__name__}: {error}",
            "action": f"Open {url} manually in your browser, install Orca, then retry discovery.",
        }
    return {
        "ok": True,
        "status": "browser_opened",
        "url": url,
    }


def open_official_git_download_page(
    *,
    consent: bool,
    open_url_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Open the verified fixed HTTPS Git for Windows download page in the user's browser on explicit user click only."""
    if consent is not True:
        raise UserConfigError(
            "Explicit user consent (consent=True) is required before opening an external download URL.",
            code="consent_required",
        )
    url = OFFICIAL_GIT_DOWNLOAD_PAGE_URL
    if url not in ALLOWED_OFFICIAL_GIT_WEB_URLS or not url.startswith("https://"):
        raise UserConfigError(f"Refusing non-official URL: {url}", code="untrusted_git_url")
    try:
        if open_url_fn is not None:
            opened = open_url_fn(url)
            if opened is False:
                raise OSError("Browser launcher returned False")
        elif os.name == "nt" and hasattr(os, "startfile"):
            os.startfile(url)  # type: ignore[attr-defined]
        else:
            opened = webbrowser.open(url)
            if not opened:
                raise OSError("webbrowser.open returned False")
    except Exception as error:
        return {
            "ok": False,
            "status": "browser_open_failed",
            "url": url,
            "error": f"{type(error).__name__}: {error}",
            "action": f"Open {url} manually in your browser, install Git or portable MinGit, then recheck Git.",
        }
    return {
        "ok": True,
        "status": "browser_opened",
        "url": url,
    }


class _OrcaHTTPSRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise UserConfigError("Orca release redirect requires HTTPS.", code="untrusted_orca_url")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _orca_download_context():
    # Use Windows chain building even on a fresh profile with few cached CAs.
    # Scope this to the two release requests, leaving other TLS clients alone.
    if sys.platform == "win32":
        try:
            import truststore
        except ModuleNotFoundError as error:
            if error.name != "truststore":
                raise
            # The standalone onboarding CLI may run before dependencies are installed.
        else:
            return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return ssl.create_default_context()


def _default_https_urlopen(url: str, timeout_seconds: float):
    if not url.startswith("https://") or url not in ALLOWED_OFFICIAL_ORCA_DOWNLOAD_URLS:
        raise UserConfigError(f"Refusing download outside official Orca HTTPS release URLs: {url}", code="untrusted_orca_url")
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "AgentBridge-OrcaOnboarding/1.0"},
    )
    opener = urllib.request.build_opener(
        _OrcaHTTPSRedirect(), urllib.request.HTTPSHandler(context=_orca_download_context())
    )
    return opener.open(req, timeout=timeout_seconds)


def download_and_launch_official_orca_installer(
    *,
    consent: bool,
    download_dir: Path | str | None = None,
    wait_for_exit: bool = False,
    wait_timeout_seconds: float = 600.0,
    http_timeout_seconds: float = 30.0,
    arch: str | None = None,
    env: Mapping[str, str] | None = None,
    urlopen_fn: Callable[[str, float], Any] | None = None,
    popen_fn: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any]:
    """Download the official Orca Windows installer over HTTPS, verify SHA-512 against `latest.yml`, and open interactively.

    Guarantees:
    - Requires `consent=True` (never runs automatically or silently).
    - Downloads only from `ALLOWED_OFFICIAL_ORCA_DOWNLOAD_URLS` (`github.com/stablyai/orca/releases/latest/download/...`).
    - Verifies exact byte size, `MZ` PE header, and SHA-512 digest against the official `latest.yml` manifest
      BEFORE renaming `.part` or launching; deletes incomplete/mismatched files immediately without executing.
    - Launches `[str(installer_path)]` with ZERO silent flags (`/S`, `/SILENT`) and ZERO UAC elevation (`runas`).
    - Returns structured status for offline/network errors, hash mismatches, launch errors, or user cancel in installer.
    """
    if consent is not True:
        raise UserConfigError(
            "Explicit user consent (consent=True) is required before downloading or launching the Orca installer.",
            code="consent_required",
        )
    environ = env if env is not None else os.environ
    source = official_orca_install_source(arch=arch, env=environ)
    installer_url = source["installer_url"]
    manifest_url = source["manifest_url"]
    filename = source["installer_filename"]

    raw_target_dir = (
        Path(str(download_dir))
        if download_dir is not None
        else (Path(environ.get("TEMP") or environ.get("TMP") or tempfile.gettempdir()) / "AgentBridge-OrcaSetup")
    )
    try:
        target_dir = validate_local_windows_path(
            raw_target_dir,
            role="Orca installer download directory",
            forbid_system_dirs=True,
            env=environ,
        )
    except (UserConfigError, OSError) as error:
        return {
            "ok": False,
            "status": "local_filesystem_error",
            "error": f"{type(error).__name__}: {error}",
            "error_type": type(error).__name__,
            "download_dir": str(raw_target_dir),
            "official_source": source,
            "download_page_url": source["download_page_url"],
            "action": (
                f"Could not use installer download directory '{raw_target_dir}' ({type(error).__name__}: {error}). "
                f"Fix your TEMP/download path and retry, open {source['download_page_url']} in your browser, "
                "or select an existing local orca.exe path."
            ),
        }

    fetcher = urlopen_fn if urlopen_fn is not None else _default_https_urlopen

    # 1. Fetch & parse official electron-builder latest.yml manifest (SHA-512 + byte size)
    try:
        with closing(fetcher(manifest_url, min(http_timeout_seconds, 15.0))) as m_resp:
            manifest_bytes = m_resp.read(65537)
        manifest_info = parse_electron_builder_latest_yml(
            manifest_bytes.decode("utf-8-sig", errors="strict"),
            expected_filename=filename,
        )
    except UserConfigError as error:
        return {
            "ok": False,
            "status": "integrity_mismatch" if error.code == "invalid_orca_manifest" else "offline_or_download_failed",
            "error": str(error),
            "official_source": source,
            "download_page_url": source["download_page_url"],
            "action": (
                f"Check your network connection or download Orca directly from {source['download_page_url']}, "
                "then retry discovery."
            ),
        }
    except Exception as error:
        return {
            "ok": False,
            "status": "offline_or_download_failed",
            "error": f"{type(error).__name__}: {error}",
            "official_source": source,
            "download_page_url": source["download_page_url"],
            "action": (
                f"Could not reach GitHub Releases ({type(error).__name__}). When online, open "
                f"{source['download_page_url']}, or select an existing local orca.exe path."
            ),
        }

    # 2. Stream official installer to a non-executable `.part` file & verify SHA-512 before rename/launch
    try:
        if _is_reparse_entry(target_dir):
            raise UserConfigError(
                f"Download directory cannot be a symlink or reparse point ({target_dir}).",
                code="reparse_point_rejected",
            )
        if target_dir.exists() and not target_dir.is_dir():
            raise FileExistsError(
                errno.EEXIST,
                "Cannot create installer download directory when a file already exists at that path",
                str(target_dir),
            )
        target_dir.mkdir(parents=True, exist_ok=True)
        reparse_dir = _path_reparse_segment(target_dir)
        if reparse_dir is not None:
            raise UserConfigError(
                f"Download directory traverses a symlink or reparse point ({reparse_dir}).",
                code="reparse_point_rejected",
            )
    except (OSError, UserConfigError) as error:
        return {
            "ok": False,
            "status": "local_filesystem_error",
            "error": f"{type(error).__name__}: {error}",
            "error_type": type(error).__name__,
            "download_dir": str(target_dir),
            "official_source": source,
            "download_page_url": source["download_page_url"],
            "action": (
                f"Could not prepare installer download folder '{target_dir}' ({type(error).__name__}: {error}). "
                f"Remove or rename the conflicting file/folder and retry, open {source['download_page_url']} "
                "in your browser, or select an existing local orca.exe path."
            ),
        }
    part_path = target_dir / f".{filename}.{secrets.token_hex(8)}.part"
    final_installer = target_dir / filename
    hasher = hashlib.sha512()
    total_bytes = 0
    first_two = b""

    try:
        with closing(fetcher(installer_url, http_timeout_seconds)) as resp:
            with part_path.open("wb") as out_f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    if len(first_two) < 2:
                        first_two = (first_two + chunk)[:2]
                    total_bytes += len(chunk)
                    if total_bytes > MAX_ORCA_INSTALLER_BYTES:
                        raise ValueError("Downloaded file exceeded maximum allowed installer size (600 MiB).")
                    hasher.update(chunk)
                    out_f.write(chunk)
                out_f.flush()
                os.fsync(out_f.fileno())
    except Exception as error:
        with suppress(OSError):
            if part_path.exists():
                part_path.unlink()
        return {
            "ok": False,
            "status": "offline_or_download_failed",
            "error": f"{type(error).__name__}: {error}",
            "official_source": source,
            "download_page_url": source["download_page_url"],
            "action": (
                f"Installer download did not complete ({type(error).__name__}). Check network connectivity, "
                f"open {source['download_page_url']}, or retry."
            ),
        }

    actual_sha512 = hasher.hexdigest()
    expected_sha512 = manifest_info["sha512_hex"]
    expected_size = manifest_info["size"]
    if (
        total_bytes < 2
        or first_two != b"MZ"
        or (expected_size is not None and total_bytes != expected_size)
        or actual_sha512.lower() != expected_sha512.lower()
    ):
        with suppress(OSError):
            if part_path.exists():
                part_path.unlink()
        mismatch_reason = (
            "not a valid Windows PE executable"
            if first_two != b"MZ"
            else (
                f"size {total_bytes} != expected {expected_size}"
                if (expected_size is not None and total_bytes != expected_size)
                else "SHA-512 checksum mismatch against official latest.yml"
            )
        )
        return {
            "ok": False,
            "status": "integrity_mismatch",
            "error": mismatch_reason,
            "official_source": source,
            "download_page_url": source["download_page_url"],
            "action": (
                f"Deleted unverified download ({mismatch_reason}). Retry or download directly from "
                f"{source['download_page_url']}."
            ),
        }

    try:
        if _is_reparse_entry(final_installer):
            raise OSError("Refusing reparse point at target installer path.")
        os.replace(part_path, final_installer)
    except OSError as error:
        with suppress(OSError):
            if part_path.exists():
                part_path.unlink()
        return {
            "ok": False,
            "status": "offline_or_download_failed",
            "error": f"Could not finalize installer file ({type(error).__name__}): {error}",
            "official_source": source,
            "download_page_url": source["download_page_url"],
            "action": "Verify write access to your Windows TEMP folder and retry.",
        }

    # 3. Launch official NSIS installer interactively as the current standard user (NO silent flags, NO elevation)
    argv = [str(final_installer)]
    _assert_non_silent_unprivileged_command(argv)
    launcher = popen_fn if popen_fn is not None else (lambda cmd: subprocess.Popen(cmd))
    try:
        proc = launcher(argv)
    except Exception as error:
        return {
            "ok": False,
            "status": "installer_launch_failed",
            "installer_path": str(final_installer),
            "version": manifest_info["version"],
            "sha512": actual_sha512,
            "error": f"{type(error).__name__}: {error}",
            "official_source": source,
            "download_page_url": source["download_page_url"],
            "action": (
                f"Downloaded verified installer to '{final_installer}', but Windows did not start it "
                f"({type(error).__name__}). Run it interactively or open {source['download_page_url']}, then retry discovery."
            ),
        }

    pid = getattr(proc, "pid", None)
    if not wait_for_exit:
        return {
            "ok": True,
            "status": "installer_launched",
            "pid": pid,
            "installer_path": str(final_installer),
            "version": manifest_info["version"],
            "size_bytes": total_bytes,
            "sha512": actual_sha512,
            "silent_flags_used": False,
            "elevated": False,
            "official_source": source,
        }

    try:
        rc = int(proc.wait(timeout=wait_timeout_seconds))
    except subprocess.TimeoutExpired:
        return {
            "ok": True,
            "status": "installer_still_running",
            "pid": pid,
            "installer_path": str(final_installer),
            "version": manifest_info["version"],
            "size_bytes": total_bytes,
            "sha512": actual_sha512,
            "silent_flags_used": False,
            "elevated": False,
            "official_source": source,
        }
    except Exception as error:
        return {
            "ok": False,
            "status": "installer_launch_failed",
            "pid": pid,
            "installer_path": str(final_installer),
            "version": manifest_info["version"],
            "size_bytes": total_bytes,
            "sha512": actual_sha512,
            "error": f"{type(error).__name__}: {error}",
            "official_source": source,
            "download_page_url": source["download_page_url"],
            "action": (
                f"Installer wait failed ({type(error).__name__}). Complete setup in the Orca installer or open "
                f"{source['download_page_url']}, then retry discovery."
            ),
        }

    return {
        "ok": rc == 0,
        "status": "installer_exited" if rc == 0 else "installer_canceled_or_failed",
        "exit_code": rc,
        "pid": pid,
        "installer_path": str(final_installer),
        "version": manifest_info["version"],
        "size_bytes": total_bytes,
        "sha512": actual_sha512,
        "silent_flags_used": False,
        "elevated": False,
        "official_source": source,
    }


def launch_installed_orca_app(
    orca_exe: Path | str,
    *,
    consent: bool,
    env: Mapping[str, str] | None = None,
    popen_fn: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any]:
    """Run `<orca.exe> open` non-blockingly when the user explicitly clicks Start Orca."""
    if consent is not True:
        raise UserConfigError("Explicit user consent is required to start Orca desktop.", code="consent_required")
    validated = validate_manual_orca_exe(orca_exe, role="Orca executable")
    argv = [str(validated), "open"]
    _assert_non_silent_unprivileged_command(argv)
    base = env if env is not None else os.environ
    scrubbed = {k: v for k, v in base.items() if k not in _SCRUBBED_ORCA_PROBE_ENV_KEYS}
    try:
        if popen_fn is not None:
            proc = popen_fn(argv)
        else:
            proc = subprocess.Popen(
                argv,
                env=scrubbed,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except OSError as error:
        return {
            "ok": False,
            "status": "launch_failed",
            "orca_exe": str(validated),
            "error": f"{type(error).__name__}: {error}",
        }
    return {
        "ok": True,
        "status": "launching",
        "orca_exe": str(validated),
        "pid": getattr(proc, "pid", None),
    }


def retry_orca_discovery(
    *,
    config_path: Path | str | None = None,
    program_root: Path | None = None,
    workspace: Path | None = None,
    env: Mapping[str, str] | None = None,
    registry_hints: Mapping[str, Any] | None = None,
    probe_runtime: bool = True,
    retry_transient_runtime: bool = True,
    runtime_timeout_seconds: float | None = None,
    runtime_deadline_seconds: float = ORCA_REDETECTION_DEADLINE_SECONDS,
    runtime_max_attempts: int = ORCA_REDETECTION_MAX_ATTEMPTS,
    runtime_backoff_seconds: Sequence[float] = ORCA_REDETECTION_BACKOFF_SECONDS,
    status_runner_fn: Callable[..., Any] | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    cancel_check: Callable[[], bool] | None = None,
    persist: bool = True,
    switch_to_auto_if_found: bool = True,
) -> dict[str, Any]:
    """Immediately re-probe Orca installations (even outside an Orca terminal) and optionally persist to `user-config.json`."""
    environ = env if env is not None else os.environ
    prog_root = (program_root or _RUNTIME_ROOT).resolve()

    resolved_cfg_path: Path | None = None
    cfg: UserConfig | None = None
    if config_path is not None and str(config_path).strip():
        resolved_cfg_path = validate_local_windows_path(config_path, role="user configuration path", env=environ)
        cfg = load_user_config_readonly(resolved_cfg_path, must_exist=False, env=environ)

    # First check fresh live auto-discovery (including live Windows Registry Uninstall & Path)
    discovery = discover_orca_executables(
        env=environ,
        runtime_root=prog_root,
        workspace=workspace,
        registry_hints=registry_hints,
    )

    chosen_exe: str | None = None
    chosen_mode: OrcaSelectionMode = cfg.orca_selection_mode if cfg is not None else "auto"
    selected_source: str | None = None

    if cfg is not None and cfg.orca_selection_mode == "manual" and cfg.orca_exe:
        try:
            valid_manual = validate_manual_orca_exe(cfg.orca_exe, role="configured orca_exe")
            chosen_exe = str(valid_manual)
            chosen_mode = "manual"
            selected_source = "manual_configured"
        except UserConfigError:
            if switch_to_auto_if_found and discovery["selected"]:
                chosen_exe = discovery["selected"]
                chosen_mode = "auto"
                selected_source = discovery["selected_source"]
    elif discovery["selected"]:
        chosen_exe = discovery["selected"]
        chosen_mode = "auto"
        selected_source = discovery["selected_source"]
    elif cfg is not None and cfg.orca_selection_mode == "auto" and cfg.orca_exe:
        with suppress(UserConfigError):
            valid_cached = validate_manual_orca_exe(cfg.orca_exe, role="configured orca_exe")
            chosen_exe = str(valid_cached)
            chosen_mode = "auto"
            selected_source = "cached_auto_config"

    is_cancelled = bool(cancel_check is not None and cancel_check())
    persisted = False
    if (
        not is_cancelled
        and persist
        and cfg is not None
        and resolved_cfg_path is not None
        and chosen_exe is not None
        and (cfg.orca_exe != chosen_exe or cfg.orca_selection_mode != chosen_mode)
    ):
        updated = UserConfig(
            schema_version=cfg.schema_version,
            state_dir=cfg.state_dir,
            port=cfg.port,
            connector_project=cfg.connector_project,
            orca_exe=chosen_exe,
            orca_selection_mode=chosen_mode,
            bearer_dpapi_path=cfg.bearer_dpapi_path,
            mock_db_path=cfg.mock_db_path,
            projects_config_path=cfg.projects_config_path,
            delivery_enabled=cfg.delivery_enabled,
            delivery_config_path=cfg.delivery_config_path,
            allow_unselected_project=cfg.allow_unselected_project,
            ui_language=cfg.ui_language,
        )
        save_user_config_atomic(resolved_cfg_path, updated, env=environ)
        persisted = True

    runtime_diag: dict[str, Any] = {
        "status": "not_probed",
        "readiness": "not_probed",
        "running": None,
        "reachable": None,
        "runtime_id": None,
    }
    if chosen_exe is not None and probe_runtime and not is_cancelled:
        runtime_diag = _probe_orca_runtime_status(
            Path(chosen_exe),
            env=environ,
            timeout_seconds=runtime_timeout_seconds,
            retry_transient=retry_transient_runtime,
            deadline_seconds=runtime_deadline_seconds,
            max_attempts=runtime_max_attempts,
            backoff_seconds=runtime_backoff_seconds,
            status_runner_fn=status_runner_fn,
            monotonic_fn=monotonic_fn,
            sleep_fn=sleep_fn,
            cancel_check=cancel_check,
        )

    source_meta = official_orca_install_source(env=environ)
    if chosen_exe is not None:
        return {
            "ok": True,
            "found": True,
            "status": "discovered",
            "orca_exe": chosen_exe,
            "orca_selection_mode": chosen_mode,
            "selected_source": selected_source,
            "persisted": persisted,
            "user_config_path": str(resolved_cfg_path) if resolved_cfg_path is not None else None,
            "runtime": runtime_diag,
            "discovery": discovery,
            "official_source": source_meta,
        }
    return {
        "ok": True,
        "found": False,
        "status": "still_missing",
        "orca_exe": None,
        "orca_selection_mode": chosen_mode,
        "selected_source": None,
        "persisted": False,
        "user_config_path": str(resolved_cfg_path) if resolved_cfg_path is not None else None,
        "runtime": runtime_diag,
        "discovery": discovery,
        "official_source": source_meta,
        "action": (
            f"Install Orca from {source_meta['download_page_url']} ({source_meta['installer_filename']}) "
            "or select an existing orca.exe path manually, then retry discovery."
        ),
    }


class OrcaOnboardingDialog:
    """Minimal consent-driven Tkinter `ttk` onboarding & recovery dialog for missing or relocated Orca.

    Reusable both as a standalone entrypoint (`user_config.py onboard-orca` / `init-user.ps1 -Guided` /
    `start-user.ps1 -Guided` before Tray opens) and as a child dialog of `tray_status_ui.py`.
    All user-visible strings resolve through `ORCA_ONBOARDING_LABELS_EN` (`ui_label`) for Phase 03 localization.
    """

    def __init__(
        self,
        *,
        config_path: Path | str | None = None,
        program_root: Path | None = None,
        env: Mapping[str, str] | None = None,
        registry_hints: Mapping[str, Any] | None = None,
        labels: Mapping[str, str] | None = None,
        language: str | None = None,
        windows_languages: Sequence[str] | str | None = None,
        parent: Any = None,
        probe_runtime: bool = True,
        on_change: Callable[[dict[str, Any]], None] | None = None,
        confirm_fn: Callable[[str, str], bool] | None = None,
        browse_file_fn: Callable[[], str] | None = None,
        download_installer_fn: Callable[[], dict[str, Any]] | None = None,
        open_page_fn: Callable[[Literal["download", "releases"]], dict[str, Any]] | None = None,
        launch_orca_fn: Callable[[str], dict[str, Any]] | None = None,
        urlopen_fn: Callable[[str, float], Any] | None = None,
        popen_fn: Callable[[list[str]], Any] | None = None,
        async_download: bool | None = None,
        status_runner_fn: Callable[..., Any] | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        async_probe: bool | None = None,
    ):
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk

        self._tk = tk
        self._ttk = ttk
        self._filedialog = filedialog
        self._messagebox = messagebox
        self.environ: dict[str, str] = dict(env if env is not None else os.environ)
        self.program_root = (program_root or _RUNTIME_ROOT).resolve()
        self.registry_hints = registry_hints
        self._windows_languages = windows_languages
        self._custom_labels = labels is not None
        self.probe_runtime = probe_runtime
        self.on_change = on_change
        self._confirm_fn = confirm_fn
        self._browse_file_fn = browse_file_fn
        self._download_installer_fn = download_installer_fn
        self._open_page_fn = open_page_fn
        self._launch_orca_fn = launch_orca_fn
        self._urlopen_fn = urlopen_fn
        self._popen_fn = popen_fn
        self._async_download = async_download
        self._status_runner_fn = status_runner_fn
        self._monotonic_fn = monotonic_fn
        self._sleep_fn = sleep_fn
        self._async_probe = async_probe

        self.config_path: Path | None = None
        if config_path is not None and str(config_path).strip():
            self.config_path = validate_local_windows_path(
                config_path, role="user configuration path", env=self.environ
            )
        else:
            with suppress(UserConfigError):
                cand = default_user_config_path(env=self.environ)
                self.config_path = cand

        cfg_lang: str | None = None
        if self.config_path is not None and self.config_path.exists():
            with suppress(UserConfigError):
                existing_cfg = load_user_config_readonly(self.config_path, must_exist=False, env=self.environ)
                if existing_cfg is not None:
                    cfg_lang = existing_cfg.ui_language
        lang_info = resolve_ui_language(
            language if language is not None else cfg_lang,
            windows_languages=self._windows_languages,
        )
        self.ui_language_info: dict[str, Any] = lang_info
        self.ui_language_setting: str = str(lang_info["configured"])
        self.ui_language: str = str(lang_info["effective"])
        self.labels: Mapping[str, str] = labels if labels is not None else get_ui_catalog(self.ui_language)

        self.official_source = official_orca_install_source(env=self.environ)
        self._owns_root = parent is None
        self.window = tk.Tk() if self._owns_root else tk.Toplevel(parent)
        self.window.title(self._t("orca.setup.window_title"))
        self.window.geometry("800x580")
        self.window.minsize(720, 500)
        if not self._owns_root:
            with suppress(Exception):
                self.window.transient(parent)
                self.window.grab_set()

        self._closed = False
        self._download_in_progress = False
        self._download_thread: threading.Thread | None = None
        self._download_result_holder: list[dict[str, Any]] = []
        self.last_download_result: dict[str, Any] | None = None
        self._after_poll_id: str | None = None
        self._probe_in_progress = False
        self._probe_epoch: int = 0
        self._probe_thread: threading.Thread | None = None
        self._probe_result_holder: list[tuple[int, dict[str, Any]]] = []
        self._after_probe_poll_id: str | None = None
        self.outcome: str = "canceled"
        self.last_state: dict[str, Any] = {}
        self._last_header_key: str = "orca.setup.header_missing"
        self._last_status_key: str | None = None
        self._last_status_kwargs: dict[str, Any] = {}
        self._last_status_is_error: bool = False
        self._lang_display_to_code: dict[str, str] = {}

        self._build_ui()
        self.window.protocol("WM_DELETE_WINDOW", self.cancel)
        self.refresh_initial_status()

    def _t(self, key: str, **kwargs: Any) -> str:
        return ui_label(key, catalog=self.labels, **kwargs)

    def _ensure_config_initialized(self) -> Path:
        if self.config_path is not None and self.config_path.is_file():
            return self.config_path
        init_receipt = initialize_user_setup(
            config_path=self.config_path,
            ui_language=self.ui_language_setting if self.ui_language_setting in UI_LANGUAGE_SETTING_VALUES else None,
            program_root=self.program_root,
            env=self.environ,
        )
        self.config_path = Path(init_receipt["user_config_path"])
        return self.config_path

    def _language_option_items(self) -> list[tuple[str, str]]:
        detected_code = str(self.ui_language_info.get("windows_detected") or DEFAULT_UI_LANGUAGE)
        detected_name = UI_LANGUAGE_DISPLAY_NAMES.get(detected_code, detected_code)  # type: ignore[arg-type]
        auto_label = self._t("tray.settings.lang_auto_option", detected=detected_name)
        items: list[tuple[str, str]] = [("auto", auto_label)]
        for code in SUPPORTED_UI_LANGUAGES:
            items.append((code, UI_LANGUAGE_DISPLAY_NAMES[code]))
        return items

    def _refresh_language_selector(self) -> None:
        items = self._language_option_items()
        self._lang_display_to_code = {label: code for code, label in items}
        labels_list = [label for _, label in items]
        self.cb_language.configure(values=labels_list)
        selected_label = next(
            (label for code, label in items if code == self.ui_language_setting),
            labels_list[0],
        )
        self.var_language.set(selected_label)

    def _apply_language_to_widgets(self) -> None:
        self.window.title(self._t("orca.setup.window_title"))
        self.lbl_lang.configure(text=self._t("orca.setup.language_label"))
        self._refresh_language_selector()
        self.var_header.set(self._t(self._last_header_key))
        self.lbl_intro.configure(text=self._t("orca.setup.intro"))
        self.src_box.configure(text=self._t("orca.setup.source_box_title"))
        src_text = self._t(
            "orca.setup.source_summary",
            publisher=self.official_source["publisher"],
            signing_publisher=self.official_source["signing_publisher"],
            download_page_url=self.official_source["download_page_url"],
            architecture=self.official_source["architecture"],
            installer_url=self.official_source["installer_url"],
        )
        self.lbl_source.configure(text=src_text)
        self.btn_download.configure(text=self._t("orca.setup.btn_download_installer"))
        self.btn_open_page.configure(text=self._t("orca.setup.btn_open_download_page"))
        self.btn_open_releases.configure(text=self._t("orca.setup.btn_open_releases_page"))
        self.status_box.configure(text=self._t("orca.setup.status_box_title"))
        self.btn_retry.configure(text=self._t("orca.setup.btn_retry_discovery"))
        self.btn_start_orca.configure(text=self._t("orca.setup.btn_start_orca"))
        self.man_box.configure(text=self._t("orca.setup.manual_box_title"))
        self.lbl_manual.configure(text=self._t("orca.setup.manual_label"))
        self.btn_browse.configure(text=self._t("orca.setup.btn_browse_manual"))
        self.btn_use_manual.configure(text=self._t("orca.setup.btn_use_manual"))
        self.btn_cancel.configure(text=self._t("orca.setup.btn_cancel"))
        self.btn_done.configure(text=self._t("orca.setup.btn_done"))
        if self._last_status_key is not None:
            self._set_status_key(
                self._last_status_key,
                is_error=self._last_status_is_error,
                **self._last_status_kwargs,
            )

    def set_language(self, language_setting: str, *, persist: bool = True) -> dict[str, Any]:
        if language_setting not in UI_LANGUAGE_SETTING_VALUES:
            raise UserConfigError(
                "ui_language must be one of: 'auto', 'en', 'zh-TW', 'ja', 'es'.",
                code="invalid_ui_language",
            )
        lang_info = resolve_ui_language(language_setting, windows_languages=self._windows_languages)
        self.ui_language_info = lang_info
        self.ui_language_setting = str(lang_info["configured"])
        self.ui_language = str(lang_info["effective"])
        self._custom_labels = False
        self.labels = get_ui_catalog(self.ui_language)
        self._apply_language_to_widgets()
        res: dict[str, Any] = {
            "ok": True,
            "ui_language": self.ui_language_setting,
            "resolved_language": lang_info,
        }
        if persist:
            try:
                cfg_p = self._ensure_config_initialized()
                res = update_ui_language(
                    cfg_p,
                    self.ui_language_setting,
                    env=self.environ,
                    windows_languages=self._windows_languages,
                )
            except (UserConfigError, OSError) as error:
                self._set_status_key(
                    "orca.setup.status_setup_error",
                    is_error=True,
                    error=f"{type(error).__name__}: {error}",
                    download_page_url=self.official_source["download_page_url"],
                )
                return {"ok": False, "error": str(error), "resolved_language": lang_info}
        if self.on_change is not None:
            self.on_change(res)
        return res

    def _on_language_selected(self, _event=None) -> None:
        chosen_label = self.var_language.get()
        code = self._lang_display_to_code.get(chosen_label)
        if code:
            self.set_language(code, persist=True)

    def _build_ui(self) -> None:
        tk = self._tk
        ttk = self._ttk

        outer = ttk.Frame(self.window, padding=14)
        outer.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        header_row = ttk.Frame(outer)
        header_row.pack(side=tk.TOP, fill=tk.X)
        self.var_header = tk.StringVar(value=self._t("orca.setup.header_missing"))
        ttk.Label(header_row, textvariable=self.var_header, font=("Segoe UI", 12, "bold"), wraplength=480, justify=tk.LEFT).pack(
            side=tk.LEFT, anchor="w"
        )

        lang_bar = ttk.Frame(header_row)
        lang_bar.pack(side=tk.RIGHT, anchor="ne")
        self.lbl_lang = ttk.Label(lang_bar, text=self._t("orca.setup.language_label"))
        self.lbl_lang.pack(side=tk.LEFT, padx=(8, 4))
        self.var_language = tk.StringVar(value="")
        self.cb_language = ttk.Combobox(
            lang_bar,
            textvariable=self.var_language,
            state="readonly",
            width=26,
        )
        self.cb_language.pack(side=tk.LEFT)
        self.cb_language.bind("<<ComboboxSelected>>", self._on_language_selected)
        self._refresh_language_selector()

        self.lbl_intro = ttk.Label(
            outer,
            text=self._t("orca.setup.intro"),
            wraplength=750,
            justify=tk.LEFT,
        )
        self.lbl_intro.pack(side=tk.TOP, anchor="w", pady=(6, 10))

        self.src_box = ttk.LabelFrame(outer, text=self._t("orca.setup.source_box_title"), padding=8)
        self.src_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 10))
        src_text = self._t(
            "orca.setup.source_summary",
            publisher=self.official_source["publisher"],
            signing_publisher=self.official_source["signing_publisher"],
            download_page_url=self.official_source["download_page_url"],
            architecture=self.official_source["architecture"],
            installer_url=self.official_source["installer_url"],
        )
        self.lbl_source = ttk.Label(self.src_box, text=src_text, font=("Consolas", 8), wraplength=740, justify=tk.LEFT)
        self.lbl_source.pack(side=tk.TOP, anchor="w")

        act_row = ttk.Frame(self.src_box)
        act_row.pack(side=tk.TOP, fill=tk.X, pady=(8, 0))
        self.btn_download = ttk.Button(
            act_row,
            text=self._t("orca.setup.btn_download_installer"),
            command=self.action_download_and_open_installer,
        )
        self.btn_download.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_open_page = ttk.Button(
            act_row,
            text=self._t("orca.setup.btn_open_download_page"),
            command=lambda: self.action_open_download_page("download"),
        )
        self.btn_open_page.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_open_releases = ttk.Button(
            act_row,
            text=self._t("orca.setup.btn_open_releases_page"),
            command=lambda: self.action_open_download_page("releases"),
        )
        self.btn_open_releases.pack(side=tk.LEFT)

        self.status_box = ttk.LabelFrame(outer, text=self._t("orca.setup.status_box_title"), padding=8)
        self.status_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 10))
        self.var_status = tk.StringVar(value="")
        self.lbl_status = ttk.Label(
            self.status_box,
            textvariable=self.var_status,
            wraplength=740,
            justify=tk.LEFT,
            foreground="#0F766E",
        )
        self.lbl_status.pack(side=tk.TOP, anchor="w")

        retry_row = ttk.Frame(self.status_box)
        retry_row.pack(side=tk.TOP, fill=tk.X, pady=(8, 0))
        self.btn_retry = ttk.Button(
            retry_row,
            text=self._t("orca.setup.btn_retry_discovery"),
            command=self._on_retry_button_clicked,
        )
        self.btn_retry.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_start_orca = ttk.Button(
            retry_row,
            text=self._t("orca.setup.btn_start_orca"),
            command=self.action_start_orca,
        )
        self.btn_start_orca.pack(side=tk.LEFT)

        self.man_box = ttk.LabelFrame(outer, text=self._t("orca.setup.manual_box_title"), padding=8)
        self.man_box.pack(side=tk.TOP, fill=tk.X, pady=(0, 10))
        man_row = ttk.Frame(self.man_box)
        man_row.pack(side=tk.TOP, fill=tk.X)
        self.lbl_manual = ttk.Label(man_row, text=self._t("orca.setup.manual_label"))
        self.lbl_manual.pack(side=tk.LEFT)
        self.var_manual_path = tk.StringVar(value="")
        ttk.Entry(man_row, textvariable=self.var_manual_path).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=6
        )
        self.btn_browse = ttk.Button(
            man_row,
            text=self._t("orca.setup.btn_browse_manual"),
            command=self.action_browse_manual,
        )
        self.btn_browse.pack(side=tk.LEFT, padx=(0, 4))
        self.btn_use_manual = ttk.Button(
            man_row,
            text=self._t("orca.setup.btn_use_manual"),
            command=self.action_save_manual,
        )
        self.btn_use_manual.pack(side=tk.LEFT)

        bottom = ttk.Frame(outer)
        bottom.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        self.btn_cancel = ttk.Button(
            bottom,
            text=self._t("orca.setup.btn_cancel"),
            command=self.cancel,
        )
        self.btn_cancel.pack(side=tk.RIGHT)
        self.btn_done = ttk.Button(
            bottom,
            text=self._t("orca.setup.btn_done"),
            command=self.finish_done,
        )
        self.btn_done.pack(side=tk.RIGHT, padx=(0, 8))

    def _set_header_key(self, key: str) -> None:
        self._last_header_key = key
        self.var_header.set(self._t(key))

    def _set_status(self, message: str, *, is_error: bool = False) -> None:
        self._last_status_key = None
        self._last_status_kwargs = {}
        self._last_status_is_error = bool(is_error)
        self.var_status.set(message)
        self.lbl_status.configure(foreground="#B91C1C" if is_error else "#0F766E")

    def _set_status_key(self, key: str, *, is_error: bool = False, **kwargs: Any) -> None:
        self._last_status_key = key
        self._last_status_kwargs = dict(kwargs)
        self._last_status_is_error = bool(is_error)
        self.var_status.set(self._t(key, **kwargs))
        self.lbl_status.configure(foreground="#B91C1C" if is_error else "#0F766E")

    def _sync_buttons(self) -> None:
        if self._closed:
            return
        eff = self.last_state.get("effective_path")
        rt = self.last_state.get("runtime") or {}
        has_orca = bool(eff)
        busy = bool(self._download_in_progress or self._probe_in_progress)
        self.btn_done.configure(state=self._tk.NORMAL if (has_orca and not busy) else self._tk.DISABLED)
        can_start_orca = bool(
            has_orca
            and not busy
            and rt.get(
                "can_start_orca",
                infer_orca_readiness_category(rt) == "not_running",
            )
        )
        self.btn_start_orca.configure(state=self._tk.NORMAL if can_start_orca else self._tk.DISABLED)
        # Disable overlapping setup/probe mutations while an installer or bounded redetection probe is running.
        idle_state = self._tk.DISABLED if busy else self._tk.NORMAL
        self.btn_download.configure(state=idle_state)
        self.btn_retry.configure(state=idle_state)
        self.btn_browse.configure(state=idle_state)
        self.btn_use_manual.configure(state=idle_state)

    def _should_probe_async(self) -> bool:
        return self._async_probe if self._async_probe is not None else (self._status_runner_fn is None)

    def _apply_orca_readiness_status(
        self,
        *,
        path: str,
        mode: str,
        runtime_diag: Mapping[str, Any] | None,
        context: Literal["initial", "retry", "manual"],
    ) -> None:
        key, is_err, kwargs = orca_readiness_ui_key_and_kwargs(
            path=path,
            runtime_diag=runtime_diag,
            mode=mode,
            context=context,
        )
        self._set_status_key(key, is_error=is_err, **kwargs)

    def refresh_initial_status(self) -> dict[str, Any]:
        if self._closed:
            return self.last_state
        cfg: UserConfig | None = None
        cfg_err: str | None = None
        if self.config_path is not None and self.config_path.exists():
            try:
                cfg = load_user_config_readonly(self.config_path, must_exist=False, env=self.environ)
            except UserConfigError as err:
                cfg_err = str(err)

        resolved = resolve_effective_orca_executable(
            cfg,
            env=self.environ,
            runtime_root=self.program_root,
            registry_hints=self.registry_hints,
        )
        eff = resolved["effective_path"]
        rt_diag: dict[str, Any] = {
            "status": "not_probed",
            "readiness": "not_probed",
            "running": None,
            "reachable": None,
            "runtime_id": None,
        }
        defer_initial_probe = bool(eff and self.probe_runtime and self._should_probe_async())
        if eff and self.probe_runtime and not defer_initial_probe:
            # Initial dialog open runs a cheap single-shot probe so window open stays responsive.
            rt_diag = _probe_orca_runtime_status(
                Path(eff),
                env=self.environ,
                retry_transient=False,
                status_runner_fn=self._status_runner_fn,
                monotonic_fn=self._monotonic_fn,
                sleep_fn=self._sleep_fn,
            )

        self.last_state = {
            **resolved,
            "runtime": rt_diag,
            "config_error": cfg_err,
        }
        if eff:
            self._set_header_key("orca.setup.header_ready")
            if not self.var_manual_path.get().strip():
                self.var_manual_path.set(eff)
            if self.outcome == "canceled":
                self.outcome = "already_installed"
            if defer_initial_probe:
                self.start_async_initial_status_probe(eff, selection_mode=resolved["selection_mode"])
                return self.last_state
            self._apply_orca_readiness_status(
                path=eff,
                mode=resolved["selection_mode"],
                runtime_diag=rt_diag,
                context="initial",
            )
        elif cfg_err:
            self._set_header_key("orca.setup.header_missing")
            self._set_status_key("orca.setup.status_invalid_path", is_error=True, error=cfg_err)
        elif resolved["path_status"] == "disappeared":
            self._set_header_key("orca.setup.header_disappeared")
            self._set_status_key(
                "orca.setup.status_disappeared",
                is_error=True,
                path=resolved["configured_path"] or "",
            )
        elif resolved["path_status"] == "invalid_configured_path":
            self._set_header_key("orca.setup.header_disappeared")
            self._set_status_key(
                "orca.setup.status_invalid_path",
                is_error=True,
                error=resolved["error"] or "",
            )
        else:
            self._set_header_key("orca.setup.header_missing")
            self._set_status_key("orca.setup.status_absent", is_error=True)

        self._sync_buttons()
        return self.last_state

    def action_open_download_page(self, page: Literal["download", "releases"] = "download") -> dict[str, Any]:
        target_url = (
            self.official_source["releases_url"]
            if page == "releases"
            else self.official_source["download_page_url"]
        )
        try:
            if self._open_page_fn is not None:
                res = self._open_page_fn(page)
            else:
                res = open_official_orca_download_page(consent=True, page=page)
        except Exception as error:
            res = {
                "ok": False,
                "status": "browser_open_failed",
                "url": target_url,
                "error": f"{type(error).__name__}: {error}",
            }
        if res.get("ok"):
            self._set_status_key("orca.setup.status_browser_opened", is_error=False, url=res["url"])
        else:
            self._set_status_key(
                "orca.setup.status_offline_failed",
                is_error=True,
                error=res.get("error") or "browser failed",
                download_page_url=res.get("url") or target_url,
            )
        return res

    def action_download_and_open_installer(self) -> None:
        if self._closed or self._download_in_progress or self._probe_in_progress:
            return
        title = self._t("orca.setup.consent_title")
        prompt = self._t(
            "orca.setup.consent_prompt",
            installer_filename=self.official_source["installer_filename"],
            installer_url=self.official_source["installer_url"],
            manifest_url=self.official_source["manifest_url"],
        )
        try:
            approved = (
                bool(self._confirm_fn(title, prompt))
                if self._confirm_fn is not None
                else bool(self._messagebox.askyesno(title, prompt, parent=self.window))
            )
        except Exception as error:
            self._set_status_key(
                "orca.setup.status_setup_error",
                is_error=True,
                error=f"{type(error).__name__}: {error}",
                download_page_url=self.official_source["download_page_url"],
            )
            self._sync_buttons()
            return
        if not approved:
            self._set_status_key("orca.setup.status_canceled", is_error=False)
            return

        self._probe_epoch += 1
        dl_epoch = self._probe_epoch
        self._download_in_progress = True
        self._download_thread = None
        self._download_result_holder.clear()
        self._set_status_key("orca.setup.status_downloading", is_error=False)
        self._sync_buttons()

        run_async = (
            self._async_download
            if self._async_download is not None
            else (self._download_installer_fn is None)
        )

        def _worker() -> None:
            try:
                if self._download_installer_fn is not None:
                    res = self._download_installer_fn()
                else:
                    res = download_and_launch_official_orca_installer(
                        consent=True,
                        wait_for_exit=True,
                        env=self.environ,
                        urlopen_fn=self._urlopen_fn,
                        popen_fn=self._popen_fn,
                    )
                if not isinstance(res, dict):
                    res = {
                        "ok": False,
                        "status": "setup_exception",
                        "error": f"Unexpected installer result type: {type(res).__name__}",
                        "official_source": self.official_source,
                        "download_page_url": self.official_source["download_page_url"],
                    }
                elif (
                    run_async
                    and res.get("status") in ("installer_exited", "installer_canceled_or_failed")
                    and not self._closed
                    and dl_epoch == self._probe_epoch
                ):
                    # Run bounded post-installer readiness redetection off the Tk UI thread to avoid nested UI stalls.
                    res = dict(res)
                    res["_post_install_retry"] = self._execute_retry_discovery(
                        cancel_check=lambda: self._closed or dl_epoch != self._probe_epoch
                    )
            except Exception as error:
                res = {
                    "ok": False,
                    "status": "local_filesystem_error" if isinstance(error, OSError) else "setup_exception",
                    "error": f"{type(error).__name__}: {error}",
                    "error_type": type(error).__name__,
                    "official_source": self.official_source,
                    "download_page_url": self.official_source["download_page_url"],
                    "action": (
                        f"Could not complete Orca installer download or setup ({type(error).__name__}: {error}). "
                        f"Fix the local path/permissions and retry, open {self.official_source['download_page_url']}, "
                        "or select an existing orca.exe path."
                    ),
                }
            res_with_epoch = dict(res)
            res_with_epoch["_dl_epoch"] = dl_epoch
            self._download_result_holder.append(res_with_epoch)

        if not run_async:
            # Synchronous deterministic path when an injected test handler is supplied without async_download=True
            _worker()
            self._complete_download_step(self._download_result_holder.pop(0))
        else:
            t = threading.Thread(target=_worker, name="agentbridge-orca-installer", daemon=True)
            self._download_thread = t
            t.start()
            try:
                self._after_poll_id = self.window.after(120, self._poll_download_worker)
            except Exception as error:
                self._download_in_progress = False
                self._download_thread = None
                self._set_status_key(
                    "orca.setup.status_setup_error",
                    is_error=True,
                    error=f"{type(error).__name__}: {error}",
                    download_page_url=self.official_source["download_page_url"],
                )
                self._sync_buttons()

    def _poll_download_worker(self) -> None:
        self._after_poll_id = None
        if self._closed:
            return
        if not self._download_result_holder:
            worker_thread = self._download_thread
            if worker_thread is not None and not worker_thread.is_alive() and not self._download_result_holder:
                self._complete_download_step({
                    "ok": False,
                    "status": "setup_exception",
                    "error": "Installer background worker terminated without returning a result.",
                    "official_source": self.official_source,
                    "download_page_url": self.official_source["download_page_url"],
                })
                return
            self._after_poll_id = self.window.after(120, self._poll_download_worker)
            return
        res = self._download_result_holder.pop(0)
        self._complete_download_step(res)

    def _complete_download_step(self, res: dict[str, Any]) -> None:
        dl_epoch = res.get("_dl_epoch")
        clean_res = {k: v for k, v in res.items() if k not in ("_dl_epoch", "_post_install_retry")}
        post_retry = res.get("_post_install_retry")
        self._download_in_progress = False
        self._download_thread = None
        if self._closed or (dl_epoch is not None and dl_epoch != self._probe_epoch):
            return
        self.last_download_result = clean_res
        try:
            st = clean_res.get("status")
            if st == "integrity_mismatch":
                self._set_status_key(
                    "orca.setup.status_integrity_failed",
                    is_error=True,
                    error=clean_res.get("error") or st,
                    download_page_url=self.official_source["download_page_url"],
                )
                return
            if st in ("local_filesystem_error", "setup_exception"):
                self._set_status_key(
                    "orca.setup.status_setup_error",
                    is_error=True,
                    error=clean_res.get("error") or st,
                    download_page_url=self.official_source["download_page_url"],
                )
                return
            if not clean_res.get("ok") and st in ("offline_or_download_failed", "installer_launch_failed"):
                self._set_status_key(
                    "orca.setup.status_offline_failed",
                    is_error=True,
                    error=clean_res.get("error") or st,
                    download_page_url=self.official_source["download_page_url"],
                )
                return

            if st in ("installer_exited", "installer_canceled_or_failed"):
                # Automatically retry discovery right after the interactive installer closes!
                retry_res = (
                    self._apply_retry_discovery_result(post_retry)
                    if isinstance(post_retry, dict)
                    else self.action_retry_discovery()
                )
                if not retry_res.get("found"):
                    self._set_status_key(
                        "orca.setup.status_installer_finished_retry",
                        is_error=True,
                        exit_code=clean_res.get("exit_code", "?"),
                    )
                return

            if not clean_res.get("ok"):
                self._set_status_key(
                    "orca.setup.status_setup_error",
                    is_error=True,
                    error=clean_res.get("error") or st or "setup failed",
                    download_page_url=self.official_source["download_page_url"],
                )
                return

            self._set_status_key("orca.setup.status_installer_launched", is_error=False)
        except Exception as error:
            self._set_status_key(
                "orca.setup.status_setup_error",
                is_error=True,
                error=f"{type(error).__name__}: {error}",
                download_page_url=self.official_source["download_page_url"],
            )
        finally:
            self._download_in_progress = False
            self._sync_buttons()

    def _execute_retry_discovery(
        self,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        try:
            cfg_p = self._ensure_config_initialized()
            return retry_orca_discovery(
                config_path=cfg_p,
                program_root=self.program_root,
                env=self.environ,
                registry_hints=self.registry_hints,
                probe_runtime=self.probe_runtime,
                retry_transient_runtime=True,
                status_runner_fn=self._status_runner_fn,
                monotonic_fn=self._monotonic_fn,
                sleep_fn=self._sleep_fn,
                cancel_check=cancel_check,
                persist=True,
                switch_to_auto_if_found=True,
            )
        except (UserConfigError, OSError) as error:
            err_msg = f"{type(error).__name__}: {error}"
            return {
                "ok": False,
                "found": False,
                "status": "local_filesystem_error" if isinstance(error, OSError) else "config_error",
                "error": err_msg,
                "orca_exe": None,
                "official_source": self.official_source,
            }

    def _apply_retry_discovery_result(self, res: dict[str, Any]) -> dict[str, Any]:
        if self._closed:
            return res
        if not res.get("ok"):
            self._set_status_key(
                "orca.setup.status_setup_error",
                is_error=True,
                error=res.get("error") or res.get("status") or "retry failed",
                download_page_url=self.official_source["download_page_url"],
            )
            self._sync_buttons()
            return res
        if res.get("found"):
            self.outcome = "discovered_on_retry"
            self._set_header_key("orca.setup.header_ready")
            self.var_manual_path.set(res["orca_exe"] or "")
            self.last_state = {
                "selection_mode": res["orca_selection_mode"],
                "configured_path": res["orca_exe"],
                "effective_path": res["orca_exe"],
                "path_status": "ready",
                "runtime": res.get("runtime"),
                "discovery": res.get("discovery"),
            }
            self._apply_orca_readiness_status(
                path=res["orca_exe"] or "",
                mode=res["orca_selection_mode"],
                runtime_diag=res.get("runtime"),
                context="retry",
            )
            if self.on_change is not None and not self._closed:
                self.on_change(res)
        else:
            self.last_state["effective_path"] = None
            self.last_state["discovery"] = res.get("discovery")
            self._set_status_key("orca.setup.status_still_missing", is_error=True)
        self._sync_buttons()
        return res

    def _on_retry_button_clicked(self) -> None:
        if self._closed or self._download_in_progress or self._probe_in_progress:
            return
        if self._should_probe_async():
            self.start_async_retry_discovery()
        else:
            self.action_retry_discovery()

    def _start_async_probe_worker(
        self,
        *,
        status_key: str,
        thread_name: str,
        worker_fn: Callable[[int], dict[str, Any]],
    ) -> bool:
        if self._closed or self._download_in_progress or self._probe_in_progress:
            return False
        self._probe_epoch += 1
        req_epoch = self._probe_epoch
        self._probe_in_progress = True
        self._probe_thread = None
        self._probe_result_holder.clear()
        self._set_status_key(status_key, is_error=False)
        self._sync_buttons()

        def _runner() -> None:
            try:
                res = worker_fn(req_epoch)
            except Exception as error:
                res = {
                    "ok": False,
                    "found": False,
                    "status": "setup_exception",
                    "error": f"{type(error).__name__}: {error}",
                    "orca_exe": None,
                    "official_source": self.official_source,
                }
            self._probe_result_holder.append((req_epoch, res))

        t = threading.Thread(target=_runner, name=thread_name, daemon=True)
        self._probe_thread = t
        t.start()
        try:
            self._after_probe_poll_id = self.window.after(80, self._poll_probe_worker)
        except Exception as error:
            self._probe_in_progress = False
            self._probe_thread = None
            self._set_status_key(
                "orca.setup.status_setup_error",
                is_error=True,
                error=f"{type(error).__name__}: {error}",
                download_page_url=self.official_source["download_page_url"],
            )
            self._sync_buttons()
            return False
        return True

    def start_async_initial_status_probe(self, orca_exe: str, *, selection_mode: str = "auto") -> bool:
        """Run the initial single-shot read-only Orca status check off the UI thread."""
        return self._start_async_probe_worker(
            status_key="orca.setup.status_probing",
            thread_name="agentbridge-orca-initial-probe",
            worker_fn=lambda _req_epoch: {
                "_probe_kind": "initial",
                "ok": True,
                "orca_exe": orca_exe,
                "orca_selection_mode": selection_mode,
                "runtime": _probe_orca_runtime_status(
                    Path(orca_exe),
                    env=self.environ,
                    retry_transient=False,
                    status_runner_fn=self._status_runner_fn,
                    monotonic_fn=self._monotonic_fn,
                    sleep_fn=self._sleep_fn,
                ),
            },
        )

    def _execute_post_launch_recheck(
        self,
        orca_exe: str,
        *,
        selection_mode: str = "auto",
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        rt_diag = _probe_orca_runtime_status(
            Path(orca_exe),
            env=self.environ,
            retry_transient=True,
            treat_not_running_as_transient=True,
            status_runner_fn=self._status_runner_fn,
            monotonic_fn=self._monotonic_fn,
            sleep_fn=self._sleep_fn,
            cancel_check=cancel_check,
        )
        return {
            "_probe_kind": "post_launch",
            "ok": True,
            "found": True,
            "orca_exe": orca_exe,
            "orca_selection_mode": selection_mode,
            "runtime": rt_diag,
            "read_only_probe": True,
        }

    def _apply_post_launch_probe_result(self, res: Mapping[str, Any]) -> None:
        if self._closed:
            return
        eff = str(res.get("orca_exe") or self.last_state.get("effective_path") or "")
        mode = str(res.get("orca_selection_mode") or self.last_state.get("selection_mode") or "auto")
        rt_diag = res.get("runtime") if isinstance(res.get("runtime"), Mapping) else None
        if rt_diag is not None:
            self.last_state["runtime"] = dict(rt_diag)
        if eff:
            self._apply_orca_readiness_status(
                path=eff,
                mode=mode,
                runtime_diag=rt_diag,
                context="retry",
            )
        self._sync_buttons()
        if self.on_change is not None and not self._closed:
            clean_notice = {k: v for k, v in res.items() if k != "_probe_kind"}
            self.on_change(clean_notice)

    def start_async_post_launch_recheck(self, orca_exe: str, *, selection_mode: str = "auto") -> bool:
        """Verify local Orca readiness asynchronously using bounded read-only status retries after user launch."""
        return self._start_async_probe_worker(
            status_key="orca.setup.status_orca_post_launch_probing",
            thread_name="agentbridge-orca-post-launch-probe",
            worker_fn=lambda req_epoch: self._execute_post_launch_recheck(
                orca_exe,
                selection_mode=selection_mode,
                cancel_check=lambda: self._closed or req_epoch != self._probe_epoch,
            ),
        )

    def start_async_retry_discovery(self) -> bool:
        """Start bounded Orca discovery + transient readiness retry on a background worker thread."""
        return self._start_async_probe_worker(
            status_key="orca.setup.status_probing",
            thread_name="agentbridge-orca-readiness",
            worker_fn=lambda req_epoch: self._execute_retry_discovery(
                cancel_check=lambda: self._closed or req_epoch != self._probe_epoch
            ),
        )

    def _poll_probe_worker(self) -> None:
        self._after_probe_poll_id = None
        if self._closed:
            return
        if not self._probe_result_holder:
            worker_thread = self._probe_thread
            if worker_thread is not None and not worker_thread.is_alive() and not self._probe_result_holder:
                self._probe_in_progress = False
                self._probe_thread = None
                self._apply_retry_discovery_result({
                    "ok": False,
                    "found": False,
                    "status": "setup_exception",
                    "error": "Readiness background worker terminated without returning a result.",
                    "orca_exe": None,
                    "official_source": self.official_source,
                })
                return
            self._after_probe_poll_id = self.window.after(80, self._poll_probe_worker)
            return
        req_epoch, res = self._probe_result_holder.pop(0)
        self._probe_in_progress = False
        self._probe_thread = None
        if self._closed or req_epoch != self._probe_epoch:
            self._sync_buttons()
            return
        probe_kind = res.get("_probe_kind")
        if probe_kind == "initial":
            rt_diag = res.get("runtime") if isinstance(res.get("runtime"), Mapping) else None
            if rt_diag is not None:
                self.last_state["runtime"] = dict(rt_diag)
            eff = str(res.get("orca_exe") or self.last_state.get("effective_path") or "")
            mode = str(res.get("orca_selection_mode") or self.last_state.get("selection_mode") or "auto")
            if eff:
                self._apply_orca_readiness_status(
                    path=eff,
                    mode=mode,
                    runtime_diag=rt_diag,
                    context="initial",
                )
            self._sync_buttons()
            return
        if probe_kind == "post_launch":
            self._apply_post_launch_probe_result(res)
            return
        self._apply_retry_discovery_result(res)

    def action_retry_discovery(self) -> dict[str, Any]:
        if self._closed:
            return {
                "ok": False,
                "found": False,
                "status": "canceled",
                "orca_exe": None,
                "official_source": self.official_source,
            }
        self._probe_epoch += 1
        req_epoch = self._probe_epoch
        self._probe_in_progress = False
        res = self._execute_retry_discovery(
            cancel_check=lambda: self._closed or req_epoch != self._probe_epoch
        )
        if self._closed or req_epoch != self._probe_epoch:
            return res
        return self._apply_retry_discovery_result(res)

    def action_browse_manual(self) -> str:
        if self._closed or self._download_in_progress or self._probe_in_progress:
            return ""
        chosen = (
            self._browse_file_fn()
            if self._browse_file_fn is not None
            else self._filedialog.askopenfilename(
                parent=self.window,
                title=self._t("orca.setup.file_dialog_title"),
                filetypes=[
                    (self._t("orca.setup.file_filter_exe"), "orca.exe *.exe *.cmd *.bat"),
                    (self._t("orca.setup.file_filter_all"), "*.*"),
                ],
            )
        )
        if chosen and not self._closed:
            self.var_manual_path.set(chosen)
            self.action_save_manual()
        return chosen or ""

    def action_save_manual(self) -> dict[str, Any] | None:
        if self._closed:
            return None
        self._probe_epoch += 1
        self._probe_in_progress = False
        raw = self.var_manual_path.get().strip()
        if not raw:
            self._set_status_key(
                "orca.setup.status_invalid_path",
                is_error=True,
                error=self._t("orca.setup.empty_path_error"),
            )
            return None
        try:
            cfg_p = self._ensure_config_initialized()
            saved = update_orca_selection(
                cfg_p,
                manual_path=raw,
                program_root=self.program_root,
                env=self.environ,
            )
        except (UserConfigError, OSError) as error:
            self._set_status_key("orca.setup.status_invalid_path", is_error=True, error=str(error))
            return None

        exe_str = saved["orca_exe"]
        assert exe_str is not None
        rt_diag = (
            _probe_orca_runtime_status(
                Path(exe_str),
                env=self.environ,
                retry_transient=False,
                status_runner_fn=self._status_runner_fn,
                monotonic_fn=self._monotonic_fn,
                sleep_fn=self._sleep_fn,
            )
            if self.probe_runtime
            else {
                "status": "not_probed",
                "readiness": "not_probed",
                "running": None,
                "reachable": None,
                "runtime_id": None,
            }
        )
        self.outcome = "manual_path_selected"
        self._set_header_key("orca.setup.header_ready")
        self.last_state = {
            "selection_mode": "manual",
            "configured_path": exe_str,
            "effective_path": exe_str,
            "path_status": "ready",
            "runtime": rt_diag,
            "discovery": saved["orca_discovery"],
        }
        self._apply_orca_readiness_status(
            path=exe_str,
            mode="manual",
            runtime_diag=rt_diag,
            context="manual",
        )
        self._sync_buttons()
        saved_with_rt = {**saved, "runtime": rt_diag}
        if self.on_change is not None and not self._closed:
            self.on_change(saved_with_rt)
        return saved_with_rt

    def action_start_orca(self) -> dict[str, Any] | None:
        if self._closed or self._download_in_progress or self._probe_in_progress:
            return None
        eff = self.last_state.get("effective_path")
        if not eff:
            return None
        rt = self.last_state.get("runtime") or {}
        if not rt.get(
            "can_start_orca",
            infer_orca_readiness_category(rt) == "not_running",
        ):
            return None
        try:
            res = (
                self._launch_orca_fn(eff)
                if self._launch_orca_fn is not None
                else launch_installed_orca_app(eff, consent=True, env=self.environ)
            )
        except Exception as error:
            res = {
                "ok": False,
                "status": "launch_failed",
                "orca_exe": eff,
                "error": f"{type(error).__name__}: {error}",
            }
        if res.get("ok"):
            mode = str(self.last_state.get("selection_mode") or "auto")
            if self.probe_runtime:
                if self._should_probe_async():
                    self.start_async_post_launch_recheck(eff, selection_mode=mode)
                else:
                    self._probe_epoch += 1
                    req_epoch = self._probe_epoch
                    self._set_status_key("orca.setup.status_orca_post_launch_probing", is_error=False)
                    probe_res = self._execute_post_launch_recheck(
                        eff,
                        selection_mode=mode,
                        cancel_check=lambda: self._closed or req_epoch != self._probe_epoch,
                    )
                    if not self._closed and req_epoch == self._probe_epoch:
                        self._apply_post_launch_probe_result(probe_res)
            else:
                self._set_status_key("orca.setup.status_orca_launching", is_error=False)
                self._sync_buttons()
        else:
            self._set_status_key(
                "orca.setup.status_invalid_path",
                is_error=True,
                error=res.get("error") or self._t("orca.setup.launch_failed_error"),
            )
            self._sync_buttons()
        return res

    def _close_window(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._probe_epoch += 1
        self._probe_in_progress = False
        self._download_in_progress = False
        for aid in (self._after_poll_id, self._after_probe_poll_id):
            if aid is not None:
                with suppress(Exception):
                    self.window.after_cancel(aid)
        self._after_poll_id = None
        self._after_probe_poll_id = None
        if not self._owns_root:
            with suppress(Exception):
                self.window.grab_release()
        with suppress(Exception):
            self.window.destroy()

    def finish_done(self) -> None:
        if self.last_state.get("effective_path"):
            if self.outcome == "canceled":
                self.outcome = "already_installed"
            # Persist discovered auto path into user-config.json if not yet written
            try:
                cfg_p = self._ensure_config_initialized()
                cfg = load_user_config_readonly(cfg_p, must_exist=True, env=self.environ)
                if cfg is not None and not cfg.orca_exe and self.last_state.get("selection_mode") == "auto":
                    update_orca_selection(cfg_p, auto=True, program_root=self.program_root, env=self.environ)
            except (UserConfigError, OSError) as error:
                self._set_status_key(
                    "orca.setup.status_setup_error",
                    is_error=True,
                    error=f"{type(error).__name__}: {error}",
                    download_page_url=self.official_source["download_page_url"],
                )
                return
        self._close_window()

    def cancel(self) -> None:
        if not self.last_state.get("effective_path"):
            self.outcome = "canceled"
        self._close_window()

    def to_receipt(self) -> dict[str, Any]:
        eff = self.last_state.get("effective_path")
        return {
            "ok": bool(eff),
            "outcome": self.outcome if eff else "canceled",
            "orca_found": bool(eff),
            "orca_exe": eff,
            "orca_selection_mode": self.last_state.get("selection_mode") or "auto",
            "path_status": self.last_state.get("path_status") or ("ready" if eff else "not_found"),
            "runtime": self.last_state.get("runtime"),
            "user_config_path": str(self.config_path) if self.config_path is not None else None,
            "official_source": self.official_source,
        }

    def run(self) -> dict[str, Any]:
        if self._owns_root:
            self.window.mainloop()
        else:
            self.window.master.wait_window(self.window)
        return self.to_receipt()


def run_orca_onboarding(
    *,
    config_path: Path | str | None = None,
    program_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    registry_hints: Mapping[str, Any] | None = None,
    mode: Literal["auto", "gui", "console", "status_only"] = "auto",
    probe_runtime: bool = True,
    retry_transient_runtime: bool = True,
    language: str | None = None,
    windows_languages: Sequence[str] | str | None = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] | None = None,
    download_installer_fn: Callable[[], dict[str, Any]] | None = None,
    open_page_fn: Callable[[Literal["download", "releases"]], dict[str, Any]] | None = None,
    urlopen_fn: Callable[[str, float], Any] | None = None,
    popen_fn: Callable[[list[str]], Any] | None = None,
    status_runner_fn: Callable[..., Any] | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run consent-driven Windows Orca first-time onboarding & re-detection (status-only, console, or Tk GUI).

    - If Orca is already installed and valid, returns `outcome='already_installed'` immediately without prompting
      for downloads (unless `mode='gui'` was explicitly requested for interactive recovery/switching).
    - Never performs silent installs, UAC elevation, unconsented downloads, or secret printing.
    """
    environ = env if env is not None else os.environ
    prog_root = (program_root or _RUNTIME_ROOT).resolve()
    source_meta = official_orca_install_source(env=environ)

    resolved_cfg_path: Path | None = None
    cfg: UserConfig | None = None
    cfg_error: str | None = None
    if config_path is not None and str(config_path).strip():
        try:
            resolved_cfg_path = validate_local_windows_path(config_path, role="user configuration path", env=environ)
            cfg = load_user_config_readonly(resolved_cfg_path, must_exist=False, env=environ)
        except UserConfigError as err:
            cfg_error = str(err)
    else:
        with suppress(UserConfigError):
            cand = default_user_config_path(env=environ)
            resolved_cfg_path = cand
            if cand.exists():
                cfg = load_user_config_readonly(cand, must_exist=False, env=environ)

    resolved = resolve_effective_orca_executable(
        cfg,
        env=environ,
        runtime_root=prog_root,
        registry_hints=registry_hints,
    )
    eff = resolved["effective_path"]
    if eff is not None:
        # Persist recovered auto path if config existed with missing/stale auto path
        if (
            cfg is not None
            and resolved_cfg_path is not None
            and cfg.orca_selection_mode == "auto"
            and cfg.orca_exe != eff
        ):
            updated = UserConfig(**{**cfg.to_dict(), "orca_exe": eff, "orca_selection_mode": "auto"})
            save_user_config_atomic(resolved_cfg_path, updated, env=environ)
        if mode != "gui":
            rt_diag = (
                _probe_orca_runtime_status(
                    Path(eff),
                    env=environ,
                    retry_transient=(retry_transient_runtime and mode != "status_only"),
                    status_runner_fn=status_runner_fn,
                    monotonic_fn=monotonic_fn,
                    sleep_fn=sleep_fn,
                )
                if probe_runtime
                else {
                    "status": "not_probed",
                    "readiness": "not_probed",
                    "running": None,
                    "reachable": None,
                    "runtime_id": None,
                }
            )
            return {
                "ok": True,
                "outcome": "already_installed",
                "orca_found": True,
                "orca_exe": eff,
                "orca_selection_mode": resolved["selection_mode"],
                "path_status": "ready",
                "runtime": rt_diag,
                "user_config_path": str(resolved_cfg_path) if resolved_cfg_path is not None else None,
                "official_source": source_meta,
            }

    if mode == "status_only":
        return {
            "ok": False,
            "outcome": "missing_orca",
            "orca_found": False,
            "orca_exe": None,
            "orca_selection_mode": resolved["selection_mode"],
            "path_status": resolved["path_status"],
            "config_error": cfg_error,
            "error": resolved["error"],
            "discovery": resolved["discovery"],
            "user_config_path": str(resolved_cfg_path) if resolved_cfg_path is not None else None,
            "official_source": source_meta,
        }

    use_gui = mode == "gui"
    if mode == "auto":
        with suppress(Exception):
            import tkinter  # noqa: F401

            use_gui = True

    lang_info = resolve_ui_language(
        language if language is not None else (cfg.ui_language if cfg is not None else None),
        windows_languages=windows_languages,
    )
    eff_lang = str(lang_info["effective"])

    if use_gui:
        try:
            dlg = OrcaOnboardingDialog(
                config_path=resolved_cfg_path,
                program_root=prog_root,
                env=environ,
                registry_hints=registry_hints,
                language=language,
                windows_languages=windows_languages,
                probe_runtime=probe_runtime,
                download_installer_fn=download_installer_fn,
                open_page_fn=open_page_fn,
                urlopen_fn=urlopen_fn,
                popen_fn=popen_fn,
                status_runner_fn=status_runner_fn,
                monotonic_fn=monotonic_fn,
                sleep_fn=sleep_fn,
            )
            return dlg.run()
        except Exception:
            if mode == "gui":
                raise
            # Fall through to console guided menu if Tk window creation is unavailable

    printer = output_fn if output_fn is not None else (lambda line: print(line, file=sys.stderr))

    def _t(key: str, **kwargs: Any) -> str:
        return ui_label(key, language=eff_lang, **kwargs)

    def _read_prompt(prompt_text: str) -> str:
        if input_fn is input:
            sys.stderr.write(prompt_text)
            sys.stderr.flush()
            return input()
        return input_fn(prompt_text)

    def _ensure_cfg() -> Path:
        nonlocal resolved_cfg_path
        if resolved_cfg_path is not None and resolved_cfg_path.is_file():
            try:
                load_user_config_readonly(resolved_cfg_path, must_exist=True, env=environ)
                return resolved_cfg_path
            except UserConfigError:
                pass
        init_out = initialize_user_setup(
            config_path=resolved_cfg_path,
            program_root=prog_root,
            env=environ,
        )
        resolved_cfg_path = Path(init_out["user_config_path"])
        return resolved_cfg_path

    printer(f"=== {_t('orca.setup.window_title')} ===")
    printer(_t("orca.setup.intro"))
    printer(
        _t(
            "orca.setup.source_summary",
            publisher=source_meta["publisher"],
            signing_publisher=source_meta["signing_publisher"],
            download_page_url=source_meta["download_page_url"],
            architecture=source_meta["architecture"],
            installer_url=source_meta["installer_url"],
        )
    )

    last_error: str | None = None
    for _ in range(25):
        printer("")
        printer(_t("orca.setup.console_choose_action"))
        printer(f"  [1] {_t('orca.setup.btn_download_installer')} {_t('orca.setup.console_interactive_note')}")
        printer(f"  [2] {_t('orca.setup.btn_open_download_page')} ({source_meta['download_page_url']})")
        printer(f"  [3] {_t('orca.setup.btn_retry_discovery')}")
        printer(f"  [4] {_t('orca.setup.btn_use_manual')}")
        printer(f"  [5] {_t('orca.setup.btn_cancel')}")
        try:
            choice = _read_prompt(_t("orca.setup.console_selection_prompt")).strip()
        except (EOFError, KeyboardInterrupt):
            choice = "5"

        if choice == "1":
            try:
                confirm_ans = _read_prompt(
                    _t("orca.setup.console_confirm_download", installer_filename=source_meta["installer_filename"])
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                confirm_ans = "n"
            if confirm_ans not in {"y", "yes", "s", "si", "sí", "是", "はい"}:
                printer(_t("orca.setup.status_canceled"))
                continue
            try:
                dl_res = (
                    download_installer_fn()
                    if download_installer_fn is not None
                    else download_and_launch_official_orca_installer(
                        consent=True,
                        wait_for_exit=True,
                        env=environ,
                        urlopen_fn=urlopen_fn,
                        popen_fn=popen_fn,
                    )
                )
            except Exception as error:
                dl_res = {
                    "ok": False,
                    "status": "local_filesystem_error" if isinstance(error, OSError) else "setup_exception",
                    "error": f"{type(error).__name__}: {error}",
                    "error_type": type(error).__name__,
                    "official_source": source_meta,
                    "download_page_url": source_meta["download_page_url"],
                }
            dl_status = dl_res.get("status")
            if dl_status == "integrity_mismatch":
                last_error = dl_res.get("error") or "integrity_mismatch"
                printer(
                    _t(
                        "orca.setup.status_integrity_failed",
                        error=last_error,
                        download_page_url=source_meta["download_page_url"],
                    )
                )
                continue
            if dl_status in ("local_filesystem_error", "setup_exception"):
                last_error = dl_res.get("error") or dl_status
                printer(
                    _t(
                        "orca.setup.status_setup_error",
                        error=last_error,
                        download_page_url=source_meta["download_page_url"],
                    )
                )
                continue
            if not dl_res.get("ok") and dl_status in (
                "offline_or_download_failed",
                "installer_launch_failed",
            ):
                last_error = dl_res.get("error") or dl_status
                printer(
                    _t(
                        "orca.setup.status_offline_failed",
                        error=last_error,
                        download_page_url=source_meta["download_page_url"],
                    )
                )
                continue
            if not dl_res.get("ok") and dl_status not in ("installer_exited", "installer_canceled_or_failed"):
                last_error = dl_res.get("error") or dl_status or "setup failed"
                printer(
                    _t(
                        "orca.setup.status_setup_error",
                        error=last_error,
                        download_page_url=source_meta["download_page_url"],
                    )
                )
                continue
            try:
                cfg_p = _ensure_cfg()
                ret = retry_orca_discovery(
                    config_path=cfg_p,
                    program_root=prog_root,
                    env=environ,
                    registry_hints=registry_hints,
                    probe_runtime=probe_runtime,
                    retry_transient_runtime=retry_transient_runtime,
                    status_runner_fn=status_runner_fn,
                    monotonic_fn=monotonic_fn,
                    sleep_fn=sleep_fn,
                    persist=True,
                )
            except (UserConfigError, OSError) as error:
                last_error = f"{type(error).__name__}: {error}"
                printer(
                    _t(
                        "orca.setup.status_setup_error",
                        error=last_error,
                        download_page_url=source_meta["download_page_url"],
                    )
                )
                continue
            if ret["found"]:
                printer(
                    format_orca_readiness_ui_status(
                        path=ret["orca_exe"],
                        runtime_diag=ret.get("runtime"),
                        mode=ret["orca_selection_mode"],
                        context="retry",
                        language=eff_lang,
                    )
                )
                return {
                    "ok": True,
                    "outcome": "discovered_on_retry",
                    "orca_found": True,
                    "orca_exe": ret["orca_exe"],
                    "orca_selection_mode": ret["orca_selection_mode"],
                    "path_status": "ready",
                    "runtime": ret.get("runtime"),
                    "user_config_path": str(cfg_p),
                    "official_source": source_meta,
                }
            printer(_t("orca.setup.status_installer_finished_retry", exit_code=dl_res.get("exit_code", "?")))
        elif choice == "2":
            try:
                pg_res = (
                    open_page_fn("download")
                    if open_page_fn is not None
                    else open_official_orca_download_page(consent=True, page="download")
                )
            except Exception as error:
                pg_res = {
                    "ok": False,
                    "status": "browser_open_failed",
                    "url": source_meta["download_page_url"],
                    "error": f"{type(error).__name__}: {error}",
                }
            if pg_res.get("ok"):
                printer(_t("orca.setup.status_browser_opened", url=pg_res["url"]))
            else:
                last_error = pg_res.get("error")
                printer(
                    _t(
                        "orca.setup.status_offline_failed",
                        error=last_error or "browser open failed",
                        download_page_url=source_meta["download_page_url"],
                    )
                )
        elif choice == "3":
            try:
                cfg_p = _ensure_cfg()
                ret = retry_orca_discovery(
                    config_path=cfg_p,
                    program_root=prog_root,
                    env=environ,
                    registry_hints=registry_hints,
                    probe_runtime=probe_runtime,
                    retry_transient_runtime=retry_transient_runtime,
                    status_runner_fn=status_runner_fn,
                    monotonic_fn=monotonic_fn,
                    sleep_fn=sleep_fn,
                    persist=True,
                )
            except (UserConfigError, OSError) as error:
                last_error = f"{type(error).__name__}: {error}"
                printer(
                    _t(
                        "orca.setup.status_setup_error",
                        error=last_error,
                        download_page_url=source_meta["download_page_url"],
                    )
                )
                continue
            if ret["found"]:
                printer(
                    format_orca_readiness_ui_status(
                        path=ret["orca_exe"],
                        runtime_diag=ret.get("runtime"),
                        mode=ret["orca_selection_mode"],
                        context="retry",
                        language=eff_lang,
                    )
                )
                return {
                    "ok": True,
                    "outcome": "discovered_on_retry",
                    "orca_found": True,
                    "orca_exe": ret["orca_exe"],
                    "orca_selection_mode": ret["orca_selection_mode"],
                    "path_status": "ready",
                    "runtime": ret.get("runtime"),
                    "user_config_path": str(cfg_p),
                    "official_source": source_meta,
                }
            printer(_t("orca.setup.status_still_missing"))
        elif choice == "4":
            try:
                manual_in = _read_prompt(_t("orca.setup.console_manual_prompt")).strip().strip('"')
            except (EOFError, KeyboardInterrupt):
                manual_in = ""
            if not manual_in:
                continue
            try:
                cfg_p = _ensure_cfg()
                saved = update_orca_selection(cfg_p, manual_path=manual_in, program_root=prog_root, env=environ)
                exe_p = saved["orca_exe"]
                assert exe_p is not None
                rt_diag = (
                    _probe_orca_runtime_status(
                        Path(exe_p),
                        env=environ,
                        retry_transient=False,
                        status_runner_fn=status_runner_fn,
                        monotonic_fn=monotonic_fn,
                        sleep_fn=sleep_fn,
                    )
                    if probe_runtime
                    else {
                        "status": "not_probed",
                        "readiness": "not_probed",
                        "running": None,
                        "reachable": None,
                        "runtime_id": None,
                    }
                )
                printer(
                    format_orca_readiness_ui_status(
                        path=exe_p,
                        runtime_diag=rt_diag,
                        mode="manual",
                        context="manual",
                        language=eff_lang,
                    )
                )
                return {
                    "ok": True,
                    "outcome": "manual_path_selected",
                    "orca_found": True,
                    "orca_exe": exe_p,
                    "orca_selection_mode": "manual",
                    "path_status": "ready",
                    "runtime": rt_diag,
                    "user_config_path": str(cfg_p),
                    "official_source": source_meta,
                }
            except (UserConfigError, OSError) as error:
                last_error = str(error)
                printer(_t("orca.setup.status_invalid_path", error=str(error)))
        elif choice in {"5", "q", "quit", "cancel", ""}:
            printer(_t("orca.setup.status_canceled"))
            break

    return {
        "ok": False,
        "outcome": "canceled",
        "orca_found": False,
        "orca_exe": None,
        "orca_selection_mode": resolved["selection_mode"],
        "path_status": resolved["path_status"],
        "last_error": last_error,
        "user_config_path": str(resolved_cfg_path) if resolved_cfg_path is not None else None,
        "official_source": source_meta,
    }


# ---------------------------------------------------------------------------
# UserConfig Model + Atomic Read/Write
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UserConfig:
    schema_version: int = USER_CONFIG_SCHEMA_VERSION
    state_dir: str = ""
    port: int = DEFAULT_USER_PORT
    connector_project: str = DEFAULT_CONNECTOR_PROJECT
    orca_exe: str | None = None
    orca_selection_mode: OrcaSelectionMode = "auto"
    bearer_dpapi_path: str | None = None
    mock_db_path: str | None = None
    projects_config_path: str | None = None
    delivery_enabled: bool = False
    delivery_config_path: str | None = None
    allow_unselected_project: bool = True
    ui_language: UiLanguageSetting = "auto"
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "state_dir": self.state_dir,
            "port": self.port,
            "connector_project": self.connector_project,
            "orca_exe": self.orca_exe,
            "orca_selection_mode": self.orca_selection_mode,
            "bearer_dpapi_path": self.bearer_dpapi_path,
            "mock_db_path": self.mock_db_path,
            "projects_config_path": self.projects_config_path,
            "delivery_enabled": self.delivery_enabled,
            "delivery_config_path": self.delivery_config_path,
            "allow_unselected_project": self.allow_unselected_project,
            "ui_language": self.ui_language,
            "updated_at": self.updated_at,
        }

    @property
    def resolved_state_dir(self) -> Path:
        return Path(self.state_dir)

    @property
    def resolved_orders_dir(self) -> Path:
        return Path(self.state_dir) / "fixed-text"

    @property
    def resolved_browser_dir(self) -> Path:
        return Path(self.state_dir) / "browser-delivery"

    @property
    def resolved_mock_db(self) -> Path:
        return Path(self.mock_db_path) if self.mock_db_path else (Path(self.state_dir) / "jobs.sqlite3")

    @property
    def resolved_projects_config(self) -> Path:
        return (
            Path(self.projects_config_path)
            if self.projects_config_path
            else (self.resolved_orders_dir / "projects-config.json")
        )


def load_user_config_readonly(
    config_path: Path | str,
    *,
    must_exist: bool = True,
    env: Mapping[str, str] | None = None,
) -> UserConfig | None:
    """Read and strictly validate `user-config.json` with zero filesystem mutations."""
    resolved = validate_local_windows_path(
        config_path,
        role="user configuration path",
        allow_missing=not must_exist,
        env=env,
    )
    if not resolved.exists():
        return None
    if not resolved.is_file():
        raise UserConfigError(f"User configuration path is not a regular file: {resolved.name}")
    try:
        with resolved.open("rb") as handle:
            raw = handle.read(MAX_USER_CONFIG_BYTES + 1)
    except OSError as error:
        raise UserConfigError(f"User configuration file could not be read ({type(error).__name__}).") from error
    if not raw or len(raw) > MAX_USER_CONFIG_BYTES:
        raise UserConfigError("User configuration file is empty or exceeds 32 KiB.")
    try:
        decoded = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise UserConfigError(f"User configuration JSON is malformed: {error}") from error
    if not isinstance(decoded, dict):
        raise UserConfigError("User configuration root must be a JSON object.")

    allowed = {
        "schema_version",
        "state_dir",
        "port",
        "connector_project",
        "orca_exe",
        "orca_selection_mode",
        "bearer_dpapi_path",
        "mock_db_path",
        "projects_config_path",
        "delivery_enabled",
        "delivery_config_path",
        "allow_unselected_project",
        "ui_language",
        "updated_at",
    }
    required = {"schema_version", "state_dir"}
    if not required <= set(decoded.keys()) <= allowed:
        raise UserConfigError("User configuration has missing or unexpected top-level fields.")
    if decoded["schema_version"] != USER_CONFIG_SCHEMA_VERSION or isinstance(decoded["schema_version"], bool):
        raise UserConfigError("Unsupported user configuration schema_version.")

    state_dir_path = validate_local_windows_path(
        decoded["state_dir"],
        role="user config state_dir",
        forbid_system_dirs=True,
        env=env,
    )

    port = decoded.get("port", DEFAULT_USER_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise UserConfigError("user config port must be an integer between 1 and 65535.")

    connector_project = decoded.get("connector_project", DEFAULT_CONNECTOR_PROJECT)
    if not isinstance(connector_project, str) or not re.fullmatch(PROJECT_PATTERN, connector_project):
        raise UserConfigError("user config connector_project must be a 1–64 character project identifier.")

    orca_mode = decoded.get("orca_selection_mode", "auto")
    if orca_mode not in ("auto", "manual"):
        raise UserConfigError("user config orca_selection_mode must be 'auto' or 'manual'.")

    orca_exe_raw = decoded.get("orca_exe")
    orca_exe_str: str | None = None
    if orca_exe_raw is not None:
        if not isinstance(orca_exe_raw, str) or not orca_exe_raw.strip():
            raise UserConfigError("user config orca_exe must be null or a non-empty local Windows path.")
        orca_exe_str = str(validate_local_windows_path(orca_exe_raw, role="user config orca_exe", env=env))
    elif orca_mode == "manual":
        raise UserConfigError("user config orca_selection_mode='manual' requires a non-null orca_exe path.")

    bearer_raw = decoded.get("bearer_dpapi_path")
    bearer_str: str | None = None
    if bearer_raw is not None:
        if not isinstance(bearer_raw, str) or not bearer_raw.strip():
            raise UserConfigError("user config bearer_dpapi_path must be null or a local Windows file path.")
        bearer_str = str(
            validate_local_windows_path(bearer_raw, role="user config bearer_dpapi_path", forbid_system_dirs=True, env=env)
        )

    mock_db_raw = decoded.get("mock_db_path")
    mock_db_str: str | None = None
    if mock_db_raw is not None:
        if not isinstance(mock_db_raw, str) or not mock_db_raw.strip():
            raise UserConfigError("user config mock_db_path must be null or a local Windows file path.")
        mock_db_str = str(
            validate_local_windows_path(mock_db_raw, role="user config mock_db_path", forbid_system_dirs=True, env=env)
        )

    proj_cfg_raw = decoded.get("projects_config_path")
    proj_cfg_str: str | None = None
    if proj_cfg_raw is not None:
        if not isinstance(proj_cfg_raw, str) or not proj_cfg_raw.strip():
            raise UserConfigError("user config projects_config_path must be null or a local Windows file path.")
        proj_cfg_p = validate_local_windows_path(
            proj_cfg_raw, role="user config projects_config_path", forbid_system_dirs=True, env=env
        )
        if not proj_cfg_p.is_relative_to(state_dir_path):
            raise UserConfigError(
                "user config projects_config_path must stay inside state_dir."
            )
        proj_cfg_str = str(proj_cfg_p)

    delivery_enabled = decoded.get("delivery_enabled", False)
    if not isinstance(delivery_enabled, bool):
        raise UserConfigError("user config delivery_enabled must be a boolean.")

    delivery_cfg_raw = decoded.get("delivery_config_path")
    delivery_cfg_str: str | None = None
    if delivery_cfg_raw is not None:
        if not isinstance(delivery_cfg_raw, str) or not delivery_cfg_raw.strip():
            raise UserConfigError("user config delivery_config_path must be null or a local Windows file path.")
        deliv_p = validate_local_windows_path(
            delivery_cfg_raw, role="user config delivery_config_path", forbid_system_dirs=True, env=env
        )
        if not deliv_p.is_relative_to(state_dir_path):
            raise UserConfigError("user config delivery_config_path must stay inside state_dir.")
        delivery_cfg_str = str(deliv_p)
    if delivery_enabled and delivery_cfg_str is None:
        raise UserConfigError("user config delivery_enabled=true requires delivery_config_path.")

    allow_unselected = decoded.get("allow_unselected_project", True)
    if not isinstance(allow_unselected, bool):
        raise UserConfigError("user config allow_unselected_project must be a boolean.")

    ui_lang_raw = decoded.get("ui_language", "auto")
    if ui_lang_raw is None:
        ui_lang: UiLanguageSetting = "auto"
    elif isinstance(ui_lang_raw, str) and ui_lang_raw in UI_LANGUAGE_SETTING_VALUES:
        ui_lang = ui_lang_raw  # type: ignore[assignment]
    else:
        raise UserConfigError(
            "user config ui_language must be one of: 'auto', 'en', 'zh-TW', 'ja', 'es'."
        )

    updated_at = decoded.get("updated_at")
    if updated_at is not None and (not isinstance(updated_at, str) or not updated_at.strip()):
        raise UserConfigError("user config updated_at must be null or an ISO-8601 string.")

    return UserConfig(
        schema_version=USER_CONFIG_SCHEMA_VERSION,
        state_dir=str(state_dir_path),
        port=port,
        connector_project=connector_project,
        orca_exe=orca_exe_str,
        orca_selection_mode=orca_mode,
        bearer_dpapi_path=bearer_str,
        mock_db_path=mock_db_str,
        projects_config_path=proj_cfg_str,
        delivery_enabled=delivery_enabled,
        delivery_config_path=delivery_cfg_str,
        allow_unselected_project=allow_unselected,
        ui_language=ui_lang,
        updated_at=updated_at,
    )


def save_user_config_atomic(
    config_path: Path | str,
    config: UserConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Atomically write a validated `user-config.json` without following symlinks or reparse points."""
    resolved = validate_local_windows_path(
        config_path,
        role="user configuration path",
        forbid_system_dirs=True,
        env=env,
    )
    resolved.parent.mkdir(parents=True, exist_ok=True)
    reparse_parent = _path_reparse_segment(resolved.parent)
    if reparse_parent is not None:
        raise UserConfigError(
            f"User configuration directory traverses a symlink or reparse point ({reparse_parent})."
        )
    stamped = UserConfig(
        schema_version=USER_CONFIG_SCHEMA_VERSION,
        state_dir=config.state_dir,
        port=config.port,
        connector_project=config.connector_project,
        orca_exe=config.orca_exe,
        orca_selection_mode=config.orca_selection_mode,
        bearer_dpapi_path=config.bearer_dpapi_path,
        mock_db_path=config.mock_db_path,
        projects_config_path=config.projects_config_path,
        delivery_enabled=config.delivery_enabled,
        delivery_config_path=config.delivery_config_path,
        allow_unselected_project=config.allow_unselected_project,
        ui_language=config.ui_language,
        updated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    encoded = (json.dumps(stamped.to_dict(), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp = resolved.parent / f".user-config-{secrets.token_hex(8)}.tmp"
    try:
        with tmp.open("wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, resolved)
    finally:
        with suppress(OSError):
            if tmp.exists():
                tmp.unlink()
    # Re-validate what we wrote read-only
    load_user_config_readonly(resolved, must_exist=True, env=env)
    return resolved


# ---------------------------------------------------------------------------
# Per-User Initialization & Launcher Generation (Works Before Picking a Project)
# ---------------------------------------------------------------------------


def _escape_ps_single_quoted(value: str) -> str:
    return value.replace("'", "''")


def render_user_launcher_ps1(
    *,
    program_root: Path,
    user_config_path: Path,
    python_exe: Path | None = None,
) -> str:
    """Render a machine-wide Windows PowerShell 5.1+ compatible per-user launcher script (no MSIX pwsh dependency)."""
    prog_str = _escape_ps_single_quoted(str(program_root))
    cfg_str = _escape_ps_single_quoted(str(user_config_path))
    py_line = (
        f"$pythonExe = '{_escape_ps_single_quoted(str(python_exe))}'"
        if python_exe is not None
        else "$pythonExe = Join-Path $programRoot '.venv\\Scripts\\python.exe'"
    )
    return "\n".join([
        "# Per-user Agent Bridge MCP launcher (generated by user_config.py; works with Windows PowerShell 5.1 or pwsh).",
        "$ErrorActionPreference = 'Stop'",
        f"$programRoot = '{prog_str}'",
        f"$userConfig = '{cfg_str}'",
        py_line,
        "Remove-Item Env:PYTHONPATH, Env:PYTHONSAFEPATH, Env:ORCA_MCP_BEARER_TOKEN -ErrorAction SilentlyContinue",
        "if (-not (Test-Path -LiteralPath $pythonExe)) {",
        "    throw \"Python runtime not found at '$pythonExe'. Create a per-user venv or pass -PythonExe.\"",
        "}",
        "$guided = ($args -contains '-Guided') -or ($args -contains '--guided')",
        "$consoleOnboard = ($args -contains '-Console') -or ($args -contains '--console')",
        "$serverArgs = @($args | Where-Object { $_ -notin @('-Guided', '--guided', '-Console', '--console') })",
        "if ($guided) {",
        "    $onboardArgs = @('-B', '-P', (Join-Path $programRoot 'user_config.py'), 'onboard-orca', '--config', $userConfig)",
        "    if ($consoleOnboard) { $onboardArgs += '--console' }",
        "    & $pythonExe @onboardArgs | Out-Null",
        "    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }",
        "}",
        "& $pythonExe -B -P (Join-Path $programRoot 'server.py') --production --user-config $userConfig @serverArgs",
        "exit $LASTEXITCODE",
        "",
    ])


def render_user_tray_launcher_ps1(
    *,
    program_root: Path,
    user_config_path: Path,
    python_exe: Path | None = None,
) -> str:
    """Render a Windows PowerShell 5.1+ compatible per-user Tray Status UI launcher script."""
    prog_str = _escape_ps_single_quoted(str(program_root))
    cfg_str = _escape_ps_single_quoted(str(user_config_path))
    if python_exe is not None:
        pyw_candidate = python_exe.with_name("pythonw.exe") if python_exe.name.lower() == "python.exe" else python_exe
        py_line = (
            f"$pythonGui = '{_escape_ps_single_quoted(str(pyw_candidate))}'; "
            f"$pythonFallback = '{_escape_ps_single_quoted(str(python_exe))}'"
        )
    else:
        py_line = (
            "$pythonGui = Join-Path $programRoot '.venv\\Scripts\\pythonw.exe'; "
            "$pythonFallback = Join-Path $programRoot '.venv\\Scripts\\python.exe'"
        )
    return "\n".join([
        "# Per-user Agent Bridge Windows Tray Status UI launcher (generated by user_config.py; no second scheduler).",
        "$ErrorActionPreference = 'Stop'",
        f"$programRoot = '{prog_str}'",
        f"$userConfig = '{cfg_str}'",
        py_line,
        "Remove-Item Env:PYTHONPATH, Env:PYTHONSAFEPATH, Env:ORCA_MCP_BEARER_TOKEN -ErrorAction SilentlyContinue",
        "$useConsole = ($args -contains '--snapshot-json') -or ($args -contains '-h') -or ($args -contains '--help')",
        "$runner = if (-not $useConsole -and (Test-Path -LiteralPath $pythonGui)) { $pythonGui } elseif (Test-Path -LiteralPath $pythonFallback) { $pythonFallback } else { throw \"Python runtime not found at '$pythonFallback'.\" }",
        "& $runner -B -P (Join-Path $programRoot 'tray_status_ui.py') --user-config $userConfig @args",
        "exit $LASTEXITCODE",
        "",
    ])


PROGRAM_LAUNCHER_CMD_NAME = "AgentBridge.cmd"
PROGRAM_SERVER_LAUNCHER_CMD_NAME = "start-user.cmd"

_SERVER_LAUNCHER_VALUE_FLAGS: frozenset[str] = frozenset({
    "--user-config",
    "-userconfig",
    "--program-root",
    "-programroot",
    "--python-exe",
    "-pythonexe",
})

_SERVER_LAUNCHER_BOOL_FLAGS: frozenset[str] = frozenset({
    "--guided",
    "-guided",
    "--console",
    "-console",
})


def launch_user_server_cli(
    argv: Sequence[str],
    *,
    default_program_root: Path | None = None,
) -> int:
    """Preflight prerequisites, handle optional `--guided` setup, and run `server.py --production` in-process."""
    import runpy

    os.environ.pop("PYTHONPATH", None)
    os.environ.pop("ORCA_MCP_BEARER_TOKEN", None)

    prereq_rc = check_server_runtime_prereqs()
    if prereq_rc == 3:
        return 23
    if prereq_rc == 4:
        return 24

    prog_dir = (default_program_root or _RUNTIME_ROOT).resolve()
    resolved_config = ""
    args = list(argv)
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--":
            idx += 1
            break
        if token == "--program-root" and idx + 1 < len(args):
            prog_dir = Path(args[idx + 1])
            idx += 2
            continue
        if token == "--resolved-config" and idx + 1 < len(args):
            resolved_config = args[idx + 1]
            idx += 2
            continue
        break

    user_args = args[idx:]
    passthrough: list[str] = []
    has_cfg_flag = False
    guided = False
    console_onboard = False
    pos = 0
    while pos < len(user_args):
        arg = user_args[pos]
        low = arg.lower()
        if low in _SERVER_LAUNCHER_VALUE_FLAGS:
            if pos + 1 >= len(user_args) or not user_args[pos + 1].strip():
                print(f"Invalid argument: {arg} requires a non-empty path.", file=sys.stderr)
                return 2
            val = user_args[pos + 1]
            if low in ("--user-config", "-userconfig"):
                has_cfg_flag = True
                resolved_config = val
            elif low in ("--program-root", "-programroot"):
                prog_dir = Path(val)
            pos += 2
            continue
        if low in _SERVER_LAUNCHER_BOOL_FLAGS:
            if low in ("--guided", "-guided"):
                guided = True
            elif low in ("--console", "-console"):
                console_onboard = True
            pos += 1
            continue
        passthrough.append(arg)
        pos += 1

    server_py = prog_dir / "server.py"
    if not server_py.is_file():
        print(
            f'Agent Bridge program files are incomplete: server.py was not found in "{prog_dir}".',
            file=sys.stderr,
        )
        return 2

    if any(a.lower() in ("--help", "-h") for a in passthrough):
        sys.argv = [str(server_py), "--production", "--help"]
        try:
            runpy.run_path(str(server_py), run_name="__main__")
            return 0
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 0

    if not has_cfg_flag and not resolved_config:
        cfg_env = os.environ.get("BRIDGE_USER_CONFIG")
        if cfg_env is not None:
            if cfg_env != "" and not cfg_env.strip():
                print(
                    "server.py: error: Invalid user configuration: BRIDGE_USER_CONFIG cannot be whitespace.",
                    file=sys.stderr,
                )
                return 2
            resolved_config = cfg_env.strip()
        if not resolved_config:
            lad = os.environ.get("LOCALAPPDATA", "").strip()
            if not lad:
                print(
                    "Per-user configuration path could not be determined: pass --user-config PATH or set BRIDGE_USER_CONFIG (LOCALAPPDATA is unset).",
                    file=sys.stderr,
                )
                return 2
            resolved_config = str(Path(lad) / DEFAULT_USER_APP_DIR_NAME / "user-config.json")

    cfg_file = Path(resolved_config)
    if not cfg_file.exists():
        if not guided:
            print(f'Per-user configuration not found: "{resolved_config}"', file=sys.stderr)
            print(
                "Run AgentBridge.cmd, start-user.cmd --guided, or user_config.py init to initialize per-user state and configure Orca.",
                file=sys.stderr,
            )
            return 2
        try:
            initialize_user_setup(
                config_path=resolved_config,
                program_root=prog_dir,
                python_exe=Path(sys.executable),
            )
        except (UserConfigError, OSError) as error:
            print(f'Per-user configuration initialization failed: {error}', file=sys.stderr)
            return 2

    if guided:
        try:
            onboard_res = run_orca_onboarding(
                config_path=resolved_config,
                program_root=prog_dir,
                mode="console" if console_onboard else "auto",
            )
        except (UserConfigError, OSError) as error:
            print(f"Guided Orca onboarding failed: {error}", file=sys.stderr)
            return 2
        if not onboard_res.get("ok"):
            print(f'Guided Orca onboarding did not complete: "{resolved_config}"', file=sys.stderr)
            return 2

    sys.argv = [str(server_py), "--production", "--user-config", resolved_config, *passthrough]
    try:
        runpy.run_path(str(server_py), run_name="__main__")
        return 0
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(exc.code, file=sys.stderr)
        return 1


def _oem_code_page_codec() -> str:
    with suppress(Exception):
        cp = int(ctypes.windll.kernel32.GetOEMCP())
        if cp:
            codecs.lookup(f"cp{cp}")
            return f"cp{cp}"
    return "ascii"


def render_user_tray_launcher_cmd(
    *,
    program_root: Path,
    user_config_path: Path,
    user_root: Path,
    python_exe: Path | None = None,
) -> str:
    """Render a per-user cmd.exe launcher that reopens the Tray UI with this user's settings.

    It hands over to the program's `AgentBridge.cmd`, so it runs when the PowerShell execution policy is
    Restricted and never changes that policy. Paths under the user root are written relative to the launcher
    (`%~dp0`) so non-ASCII folder names keep working; other paths are written verbatim (`%` doubled).
    """

    def _cmd_path(path: Path) -> str:
        try:
            rel = path.relative_to(user_root)
        except ValueError:
            return str(path).replace("%", "%%")
        return "%~dp0" + str(rel).replace("%", "%%")

    lines = [
        "@echo off",
        "rem Per-user Agent Bridge launcher (generated by user_config.py; cmd.exe, no PowerShell script).",
        "rem Reopens the Tray Status UI with this user's settings. Arguments pass through to tray_status_ui.py.",
        "setlocal EnableExtensions DisableDelayedExpansion",
        f'set "BRIDGE_USER_CONFIG={_cmd_path(user_config_path)}"',
    ]
    if python_exe is not None:
        lines.append(f'set "BRIDGE_PYTHON_EXE={_cmd_path(python_exe)}"')
    lines.append(f'"{_cmd_path(program_root / PROGRAM_LAUNCHER_CMD_NAME)}" %*')
    return "\r\n".join(lines) + "\r\n"


def render_user_launcher_cmd(
    *,
    program_root: Path,
    user_config_path: Path,
    user_root: Path,
    python_exe: Path | None = None,
) -> str:
    """Render a per-user cmd.exe launcher that runs the production MCP server with this user's settings.

    It hands over to the program's `start-user.cmd`, so it runs when the PowerShell execution policy is
    Restricted and never changes that policy. Paths under the user root are written relative to the launcher
    (`%~dp0`) so non-ASCII folder names keep working; other paths are written verbatim (`%` doubled).
    """

    def _cmd_path(path: Path) -> str:
        try:
            rel = path.relative_to(user_root)
        except ValueError:
            return str(path).replace("%", "%%")
        return "%~dp0" + str(rel).replace("%", "%%")

    lines = [
        "@echo off",
        "rem Per-user Agent Bridge MCP server launcher (generated by user_config.py; cmd.exe, no PowerShell script).",
        "rem Launches server.py --production with this user's settings. Arguments pass through to start-user.cmd.",
        "setlocal EnableExtensions DisableDelayedExpansion",
        f'set "BRIDGE_USER_CONFIG={_cmd_path(user_config_path)}"',
    ]
    if python_exe is not None:
        lines.append(f'set "BRIDGE_PYTHON_EXE={_cmd_path(python_exe)}"')
    lines.append(f'"{_cmd_path(program_root / PROGRAM_SERVER_LAUNCHER_CMD_NAME)}" %*')
    return "\r\n".join(lines) + "\r\n"


def initialize_user_setup(
    *,
    user_root: Path | str | None = None,
    state_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    orca_exe: Path | str | None = None,
    port: int | None = None,
    connector_project: str | None = None,
    rotate_token: bool = False,
    allow_unselected_project: bool | None = None,
    ui_language: str | None = None,
    program_root: Path | None = None,
    python_exe: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Initialize or safely update per-user config, writable state directory, DPAPI bearer token, Orca selection, and launcher.

    When re-run on an existing installation, any omitted option (`None`) preserves the existing
    `user-config.json` value (selected external `state_dir`, `port`, `connector_project`,
    `orca_exe`/`orca_selection_mode`, `bearer_dpapi_path`, `mock_db_path`, `projects_config_path`,
    `delivery_enabled`/`delivery_config_path`, `allow_unselected_project`). First-run defaults
    remain supported and explicit non-None arguments intentionally override existing settings.

    Succeeds BEFORE the user has picked or created any project (`default_project` is optional).
    Works even when `program_root` is read-only.
    """
    environ = env if env is not None else os.environ
    prog_root = (program_root or _RUNTIME_ROOT).resolve()

    if user_root is not None:
        resolved_root = validate_local_windows_path(
            user_root, role="user root", forbid_system_dirs=True, env=environ
        )
    elif config_path is not None:
        resolved_root = validate_local_windows_path(
            config_path, role="user configuration path", forbid_system_dirs=True, env=environ
        ).parent
    else:
        resolved_root = default_user_root(env=environ)

    resolved_cfg = (
        validate_local_windows_path(config_path, role="user configuration path", forbid_system_dirs=True, env=environ)
        if config_path is not None
        else (resolved_root / "user-config.json")
    )

    # Load existing user-config.json BEFORE deciding state_dir or mutating the filesystem so
    # omitted options preserve the existing installation and corrupt configs fail closed.
    existing = load_user_config_readonly(resolved_cfg, must_exist=False, env=environ)

    if state_dir is not None:
        resolved_state = validate_local_windows_path(
            state_dir, role="state directory", forbid_system_dirs=True, env=environ
        )
    elif existing is not None:
        resolved_state = validate_local_windows_path(
            existing.state_dir, role="state directory", forbid_system_dirs=True, env=environ
        )
    else:
        resolved_state = resolved_root / "state"

    if resolved_state == prog_root or resolved_state.is_relative_to(prog_root) or prog_root.is_relative_to(resolved_state):
        raise UserConfigError(
            f"Per-user state_dir ('{resolved_state}') must be separate from program directory '{prog_root}'."
        )

    if port is not None:
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise UserConfigError("user config port must be an integer between 1 and 65535.")
        effective_port = port
    elif existing is not None:
        effective_port = existing.port
    else:
        effective_port = DEFAULT_USER_PORT

    if connector_project is not None:
        if not isinstance(connector_project, str) or not re.fullmatch(PROJECT_PATTERN, connector_project):
            raise UserConfigError("user config connector_project must be a 1–64 character project identifier.")
        effective_project = connector_project
    elif existing is not None:
        effective_project = existing.connector_project
    else:
        effective_project = DEFAULT_CONNECTOR_PROJECT

    if allow_unselected_project is not None:
        if not isinstance(allow_unselected_project, bool):
            raise UserConfigError("user config allow_unselected_project must be a boolean.")
        effective_allow_unselected = allow_unselected_project
    elif existing is not None:
        effective_allow_unselected = existing.allow_unselected_project
    else:
        effective_allow_unselected = True

    if ui_language is not None:
        if not isinstance(ui_language, str) or ui_language not in UI_LANGUAGE_SETTING_VALUES:
            raise UserConfigError(
                "user config ui_language must be one of: 'auto', 'en', 'zh-TW', 'ja', 'es'."
            )
        effective_ui_language: UiLanguageSetting = ui_language  # type: ignore[assignment]
    elif existing is not None:
        effective_ui_language = existing.ui_language
    else:
        effective_ui_language = "auto"

    discovery = discover_orca_executables(env=environ, runtime_root=prog_root)
    orca_mode: OrcaSelectionMode
    selected_orca: str | None
    if orca_exe is not None:
        if not str(orca_exe).strip():
            raise UserConfigError("Provide a non-empty local Windows path for Orca executable.")
        validated_orca = validate_manual_orca_exe(orca_exe, role="Orca executable")
        selected_orca = str(validated_orca)
        orca_mode = "manual"
    elif existing is not None and existing.orca_selection_mode == "manual" and existing.orca_exe:
        selected_orca = existing.orca_exe
        orca_mode = "manual"
    elif (
        existing is not None
        and existing.orca_selection_mode == "auto"
        and existing.orca_exe
        and discovery["selected"] is None
    ):
        try:
            selected_orca = str(validate_manual_orca_exe(existing.orca_exe, role="configured orca_exe"))
        except UserConfigError:
            selected_orca = None
        orca_mode = "auto"
    else:
        selected_orca = discovery["selected"]
        orca_mode = "auto"

    writable_ok, writable_err = probe_directory_writable(resolved_state, role="state directory")
    if not writable_ok:
        raise UserConfigError(writable_err or f"State directory is not writable: {resolved_state}")

    root_writable_ok, root_writable_err = probe_directory_writable(resolved_root, role="user root")
    if not root_writable_ok:
        raise UserConfigError(root_writable_err or f"User root directory is not writable: {resolved_root}")

    dpapi_path = (
        Path(existing.bearer_dpapi_path)
        if existing is not None and existing.bearer_dpapi_path
        else (resolved_root / "secrets" / "bearer.dpapi")
    )
    validate_local_windows_path(dpapi_path, role="bearer DPAPI path", forbid_system_dirs=True, env=environ)

    state_dir_changed = (
        existing is not None
        and os.path.normcase(str(resolved_state)) != os.path.normcase(str(existing.resolved_state_dir))
    )

    if existing is not None and existing.mock_db_path:
        existing_mock = Path(existing.mock_db_path)
        if not state_dir_changed:
            effective_mock_db_path = existing.mock_db_path
        elif existing_mock.is_relative_to(existing.resolved_state_dir):
            effective_mock_db_path = str(resolved_state / existing_mock.relative_to(existing.resolved_state_dir))
        else:
            effective_mock_db_path = existing.mock_db_path
    else:
        effective_mock_db_path = str(resolved_state / "jobs.sqlite3")

    if existing is not None and existing.projects_config_path and Path(existing.projects_config_path).is_relative_to(resolved_state):
        effective_projects_cfg_path = existing.projects_config_path
    else:
        effective_projects_cfg_path = str(resolved_state / "fixed-text" / "projects-config.json")

    delivery_enabled = existing.delivery_enabled if existing is not None else False
    delivery_cfg_path = existing.delivery_config_path if existing is not None else None
    delivery_cleared_due_to_state_move = False
    if delivery_cfg_path and not Path(delivery_cfg_path).is_relative_to(resolved_state):
        # State directory explicitly moved: do not leave a stale path outside the new state_dir.
        delivery_enabled = False
        delivery_cfg_path = None
        delivery_cleared_due_to_state_move = True

    resolved_root.mkdir(parents=True, exist_ok=True)
    (resolved_state / "fixed-text").mkdir(parents=True, exist_ok=True)
    dpapi_path.parent.mkdir(parents=True, exist_ok=True)

    token_receipt = write_bearer_dpapi_file(dpapi_path, overwrite=rotate_token, env=environ)

    cfg = UserConfig(
        schema_version=USER_CONFIG_SCHEMA_VERSION,
        state_dir=str(resolved_state),
        port=effective_port,
        connector_project=effective_project,
        orca_exe=selected_orca,
        orca_selection_mode=orca_mode,
        bearer_dpapi_path=str(dpapi_path),
        mock_db_path=effective_mock_db_path,
        projects_config_path=effective_projects_cfg_path,
        delivery_enabled=delivery_enabled,
        delivery_config_path=delivery_cfg_path,
        allow_unselected_project=effective_allow_unselected,
        ui_language=effective_ui_language,
    )
    saved_cfg = save_user_config_atomic(resolved_cfg, cfg, env=environ)

    # Match the .cmd launchers when setup is invoked from the tray without --python-exe.
    launcher_python = python_exe
    if launcher_python is None:
        user_python = saved_cfg.parent / ".venv" / "Scripts" / "python.exe"
        if user_python.is_file():
            launcher_python = user_python

    launcher_path = resolved_root / "start-user.ps1"
    launcher_tmp = resolved_root / f".start-user-{secrets.token_hex(8)}.tmp"
    launcher_text = render_user_launcher_ps1(
        program_root=prog_root,
        user_config_path=saved_cfg,
        python_exe=launcher_python,
    )
    try:
        # Windows PowerShell 5.1 interprets BOM-less source using the system code page.
        launcher_tmp.write_text(launcher_text, encoding="utf-8-sig")
        os.replace(launcher_tmp, launcher_path)
    finally:
        with suppress(OSError):
            if launcher_tmp.exists():
                launcher_tmp.unlink()

    tray_launcher_path = resolved_root / "start-tray.ps1"
    tray_launcher_tmp = resolved_root / f".start-tray-{secrets.token_hex(8)}.tmp"
    tray_launcher_text = render_user_tray_launcher_ps1(
        program_root=prog_root,
        user_config_path=saved_cfg,
        python_exe=launcher_python,
    )
    try:
        tray_launcher_tmp.write_text(tray_launcher_text, encoding="utf-8-sig")
        os.replace(tray_launcher_tmp, tray_launcher_path)
    finally:
        with suppress(OSError):
            if tray_launcher_tmp.exists():
                tray_launcher_tmp.unlink()

    tray_launcher_cmd_path: Path | None = resolved_root / PROGRAM_LAUNCHER_CMD_NAME
    tray_launcher_cmd_tmp = resolved_root / f".agentbridge-cmd-{secrets.token_hex(8)}.tmp"
    try:
        cmd_text = render_user_tray_launcher_cmd(
            program_root=prog_root,
            user_config_path=saved_cfg,
            user_root=resolved_root,
            python_exe=python_exe,
        )
        cmd_bytes = cmd_text.encode(_oem_code_page_codec())
    except (UnicodeEncodeError, LookupError):
        # A path cannot be written in this console code page; the program launcher with --user-config still works.
        tray_launcher_cmd_path = None
    if os.path.normcase(str(resolved_root)) == os.path.normcase(str(prog_root)):
        # The user root is the program folder itself: never replace the program's own AgentBridge.cmd.
        tray_launcher_cmd_path = None
    if tray_launcher_cmd_path is not None:
        try:
            tray_launcher_cmd_tmp.write_bytes(cmd_bytes)
            os.replace(tray_launcher_cmd_tmp, tray_launcher_cmd_path)
        finally:
            with suppress(OSError):
                if tray_launcher_cmd_tmp.exists():
                    tray_launcher_cmd_tmp.unlink()
    program_launcher_cmd = prog_root / PROGRAM_LAUNCHER_CMD_NAME
    tray_cmd_command = (
        f'"{tray_launcher_cmd_path}"'
        if tray_launcher_cmd_path is not None
        else f'"{program_launcher_cmd}" --user-config "{saved_cfg}"'
    )

    launcher_cmd_path: Path | None = resolved_root / PROGRAM_SERVER_LAUNCHER_CMD_NAME
    launcher_cmd_tmp = resolved_root / f".start-user-cmd-{secrets.token_hex(8)}.tmp"
    try:
        server_cmd_text = render_user_launcher_cmd(
            program_root=prog_root,
            user_config_path=saved_cfg,
            user_root=resolved_root,
            python_exe=python_exe,
        )
        server_cmd_bytes = server_cmd_text.encode(_oem_code_page_codec())
    except (UnicodeEncodeError, LookupError):
        # A path cannot be written in this console code page; the program launcher with --user-config still works.
        launcher_cmd_path = None
    if os.path.normcase(str(resolved_root)) == os.path.normcase(str(prog_root)):
        # The user root is the program folder itself: never replace the program's own start-user.cmd.
        launcher_cmd_path = None
    if launcher_cmd_path is not None:
        try:
            launcher_cmd_tmp.write_bytes(server_cmd_bytes)
            os.replace(launcher_cmd_tmp, launcher_cmd_path)
        finally:
            with suppress(OSError):
                if launcher_cmd_tmp.exists():
                    launcher_cmd_tmp.unlink()
    program_server_launcher_cmd = prog_root / PROGRAM_SERVER_LAUNCHER_CMD_NAME
    if launcher_cmd_path is not None:
        server_cmd_command = f'"{launcher_cmd_path}"'
    elif python_exe is not None and str(python_exe).strip():
        server_cmd_command = (
            f'"{program_server_launcher_cmd}" --user-config "{saved_cfg}" --python-exe "{python_exe}"'
        )
    else:
        server_cmd_command = f'"{program_server_launcher_cmd}" --user-config "{saved_cfg}"'

    project_selected = False
    with suppress(Exception):
        orca_projects_mod = _load_local_sibling("orca_projects")
        pcfg = orca_projects_mod.load_projects_config_readonly(Path(effective_projects_cfg_path), must_exist=False)
        project_selected = pcfg.default_project is not None

    source_meta = official_orca_install_source(env=environ)
    warnings: list[dict[str, str]] = []
    if selected_orca is None:
        warnings.append({
            "code": "orca_not_found",
            "message": (
                f"Orca CLI (orca.exe) was not found automatically. Install Orca from {source_meta['download_page_url']} "
                f"(or run {tray_cmd_command} for guided setup & immediate retry), "
                "or select its path manually via 'user_config.py set-orca --path <path-to-orca.exe>'."
            ),
        })
    if discovery["reparse_rejected"]:
        warnings.append({
            "code": "orca_reparse_skipped",
            "message": (
                "One or more Orca paths were skipped because they traverse a symlink or reparse point; "
                "use a real non-reparse local path."
            ),
        })
    if delivery_cleared_due_to_state_move:
        warnings.append({
            "code": "delivery_config_reset_on_state_move",
            "message": (
                "Previous delivery_config_path was outside the newly selected state_dir and was cleared; "
                "re-configure delivery inside the new state_dir if needed."
            ),
        })

    return {
        "ok": True,
        "user_root": str(resolved_root),
        "user_config_path": str(saved_cfg),
        "launcher_ps1_path": str(launcher_path),
        "launcher_cmd_path": str(launcher_cmd_path) if launcher_cmd_path is not None else None,
        "tray_launcher_ps1_path": str(tray_launcher_path),
        "tray_launcher_cmd_path": str(tray_launcher_cmd_path) if tray_launcher_cmd_path is not None else None,
        "config": load_user_config_readonly(saved_cfg, must_exist=True, env=environ).to_dict(),
        "credential": token_receipt,
        "orca_discovery": discovery,
        "orca_onboarding": {
            "status": "ready" if selected_orca is not None else "missing_orca",
            "official_source": source_meta,
            "guided_cli_command": f'"{python_exe or sys.executable}" -B -P "{prog_root / "user_config.py"}" onboard-orca --config "{saved_cfg}"',
            "tray_command": tray_cmd_command,
            "server_command": server_cmd_command,
            "manual_path_command": f'"{python_exe or sys.executable}" -B -P "{prog_root / "user_config.py"}" set-orca --config "{saved_cfg}" --path "<path-to-orca.exe>"',
            "copy_token_command": f'"{python_exe or sys.executable}" -B -P "{prog_root / "user_config.py"}" copy-token --config "{saved_cfg}"',
        },
        "project_selected": project_selected,
        "warnings": warnings,
        "next_steps": [
            (
                "Start Orca for this Windows user if not already running."
                if selected_orca is not None
                else f"Install or locate Orca via guided onboarding ({tray_cmd_command}) or {source_meta['download_page_url']}."
            ),
            "Optional: configure a projects base or adopt/create a project via orca_projects.py (can also be done after starting the server).",
            f"Reopen the Agent Bridge window later with: {tray_cmd_command}",
            f"Launch the per-user MCP server with: {server_cmd_command}",
        ],
    }


def update_orca_selection(
    config_path: Path | str,
    *,
    manual_path: Path | str | None = None,
    auto: bool = False,
    program_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Update Orca CLI selection in `user-config.json` to a manual local path or back to auto-discovery."""
    if bool(manual_path) == bool(auto):
        raise UserConfigError("Specify either manual_path or auto=True (not both).")
    environ = env if env is not None else os.environ
    cfg = load_user_config_readonly(config_path, must_exist=True, env=environ)
    assert cfg is not None
    discovery = discover_orca_executables(env=environ, runtime_root=program_root or _RUNTIME_ROOT)
    if manual_path is not None:
        validated = validate_manual_orca_exe(manual_path, role="Orca executable")
        new_orca = str(validated)
        mode: OrcaSelectionMode = "manual"
    else:
        new_orca = discovery["selected"]
        mode = "auto"
    updated = UserConfig(
        schema_version=cfg.schema_version,
        state_dir=cfg.state_dir,
        port=cfg.port,
        connector_project=cfg.connector_project,
        orca_exe=new_orca,
        orca_selection_mode=mode,
        bearer_dpapi_path=cfg.bearer_dpapi_path,
        mock_db_path=cfg.mock_db_path,
        projects_config_path=cfg.projects_config_path,
        delivery_enabled=cfg.delivery_enabled,
        delivery_config_path=cfg.delivery_config_path,
        allow_unselected_project=cfg.allow_unselected_project,
        ui_language=cfg.ui_language,
    )
    saved = save_user_config_atomic(config_path, updated, env=environ)
    return {
        "ok": True,
        "user_config_path": str(saved),
        "orca_selection_mode": mode,
        "orca_exe": new_orca,
        "orca_discovery": discovery,
    }


def update_ui_language(
    config_path: Path | str,
    language: str,
    *,
    env: Mapping[str, str] | None = None,
    windows_languages: Sequence[str] | str | None = None,
) -> dict[str, Any]:
    """Update the single per-user UI language setting (`auto` | `en` | `zh-TW` | `ja` | `es`) in `user-config.json`."""
    if not isinstance(language, str) or language not in UI_LANGUAGE_SETTING_VALUES:
        raise UserConfigError(
            "ui_language must be one of: 'auto', 'en', 'zh-TW', 'ja', 'es'.",
            code="invalid_ui_language",
        )
    environ = env if env is not None else os.environ
    cfg = load_user_config_readonly(config_path, must_exist=True, env=environ)
    assert cfg is not None
    updated = UserConfig(
        schema_version=cfg.schema_version,
        state_dir=cfg.state_dir,
        port=cfg.port,
        connector_project=cfg.connector_project,
        orca_exe=cfg.orca_exe,
        orca_selection_mode=cfg.orca_selection_mode,
        bearer_dpapi_path=cfg.bearer_dpapi_path,
        mock_db_path=cfg.mock_db_path,
        projects_config_path=cfg.projects_config_path,
        delivery_enabled=cfg.delivery_enabled,
        delivery_config_path=cfg.delivery_config_path,
        allow_unselected_project=cfg.allow_unselected_project,
        ui_language=language,  # type: ignore[arg-type]
    )
    saved = save_user_config_atomic(config_path, updated, env=environ)
    return {
        "ok": True,
        "user_config_path": str(saved),
        "ui_language": language,
        "resolved_language": resolve_ui_language(language, windows_languages=windows_languages),
    }


# ---------------------------------------------------------------------------
# Mammouth Origin-Chat Automatic Delivery Settings (Shared by CLI & Tray UI)
# ---------------------------------------------------------------------------


def inspect_delivery_runtime_readiness(*, program_root: Path | None = None) -> dict[str, Any]:
    """Check whether Mammouth delivery runtime modules and Playwright are installed without importing Playwright."""
    prog_root = (program_root or _RUNTIME_ROOT).resolve()
    missing_modules: list[str] = []
    reparse_modules: list[str] = []
    for mod_name in DELIVERY_REQUIRED_MODULES:
        candidate = prog_root / f"{mod_name}.py"
        if not candidate.is_file():
            missing_modules.append(f"{mod_name}.py")
        elif _is_reparse_entry(candidate):
            reparse_modules.append(f"{mod_name}.py")
    playwright_installed = importlib.util.find_spec("playwright") is not None
    modules_ready = not missing_modules and not reparse_modules
    return {
        "ready": modules_ready and playwright_installed,
        "modules_ready": modules_ready,
        "missing_modules": missing_modules,
        "reparse_modules": reparse_modules,
        "playwright_installed": playwright_installed,
    }


def validate_delivery_config_payload(
    *,
    chats: Sequence[str],
    connector: str = DEFAULT_MAMMOUTH_CONNECTOR,
) -> tuple[tuple[str, ...], str]:
    """Validate Mammouth chat URLs and connector label identically to `automatic_delivery.DeliveryConfig.load`."""
    if not isinstance(chats, (list, tuple)):
        raise UserConfigError(
            "Provide 1 to 10 distinct, canonical Mammouth conversation URLs.",
            code="invalid_delivery_config",
        )
    cleaned_chats = [c.strip() if isinstance(c, str) else "" for c in chats]
    cleaned_chats = [c for c in cleaned_chats if c]
    if (
        not 1 <= len(cleaned_chats) <= 10
        or any(MAMMOUTH_CHAT_URL_RE.fullmatch(url) is None for url in cleaned_chats)
        or len(set(cleaned_chats)) != len(cleaned_chats)
    ):
        raise UserConfigError(
            "Provide 1 to 10 distinct, canonical Mammouth conversation URLs "
            "(for example 'https://mammouth.ai/app/a/default/c/10001').",
            code="invalid_delivery_config",
        )
    if not isinstance(connector, str) or not connector.strip() or connector != connector.strip():
        raise UserConfigError(
            "Provide the exact Mammouth connector label (no leading or trailing whitespace).",
            code="invalid_delivery_config",
        )
    return tuple(cleaned_chats), connector


def _read_delivery_config_file_readonly(
    config_file: Path,
    *,
    allowed_roots: Sequence[Path],
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[str, ...], str]:
    resolved = validate_local_windows_path(
        config_file,
        role="automatic delivery configuration",
        allow_missing=False,
        forbid_system_dirs=True,
        env=env,
    )
    resolved_roots = [Path(r).resolve(strict=False) for r in allowed_roots]
    if not any(resolved.is_relative_to(r) for r in resolved_roots):
        raise UserConfigError(
            "Automatic delivery configuration path must stay inside the configured state directory or runtime directory.",
            code="invalid_delivery_config",
        )
    if not resolved.is_file():
        raise UserConfigError(
            f"Automatic delivery configuration is not a regular file: {resolved.name}",
            code="invalid_delivery_config",
        )
    try:
        with resolved.open("rb") as handle:
            raw = handle.read(MAX_DELIVERY_CONFIG_BYTES + 1)
    except OSError as error:
        raise UserConfigError(
            f"Automatic delivery configuration could not be read ({type(error).__name__}).",
            code="invalid_delivery_config",
        ) from error
    if not raw or len(raw) > MAX_DELIVERY_CONFIG_BYTES:
        raise UserConfigError(
            "Automatic delivery configuration is empty or exceeds 8 KiB.",
            code="invalid_delivery_config",
        )
    try:
        parsed = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise UserConfigError(
            f"Automatic delivery configuration JSON is malformed: {error}",
            code="invalid_delivery_config",
        ) from error
    if not isinstance(parsed, dict) or not {"chats"} <= parsed.keys() <= {"chats", "connector"}:
        raise UserConfigError(
            "Expected 'chats' and optional 'connector' in the automatic delivery configuration.",
            code="invalid_delivery_config",
        )
    raw_chats = parsed["chats"]
    if (
        not isinstance(raw_chats, list)
        or not 1 <= len(raw_chats) <= 10
        or any(not isinstance(u, str) or MAMMOUTH_CHAT_URL_RE.fullmatch(u) is None for u in raw_chats)
        or len(set(raw_chats)) != len(raw_chats)
    ):
        raise UserConfigError(
            "Provide 1 to 10 distinct, canonical Mammouth conversation URLs.",
            code="invalid_delivery_config",
        )
    connector = parsed.get("connector", DEFAULT_MAMMOUTH_CONNECTOR)
    return validate_delivery_config_payload(chats=raw_chats, connector=connector)


def load_delivery_settings_readonly(
    *,
    config_path: Path | str | None = None,
    delivery_config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    program_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read Mammouth origin-chat delivery switch and configured chats without mutating disk."""
    environ = env if env is not None else os.environ
    prog_root = (program_root or _RUNTIME_ROOT).resolve()
    readiness = inspect_delivery_runtime_readiness(program_root=prog_root)

    cfg: UserConfig | None = None
    cfg_load_error: str | None = None
    resolved_cfg_path: Path | None = None
    if config_path is not None and str(config_path).strip():
        try:
            resolved_cfg_path = validate_local_windows_path(config_path, role="user configuration path", env=environ)
            cfg = load_user_config_readonly(resolved_cfg_path, must_exist=False, env=environ)
        except UserConfigError as error:
            cfg_load_error = str(error)

    env_deliv = environ.get("BRIDGE_TEXT_DELIVERY_CONFIG", "").strip()
    env_override_active = bool(env_deliv)

    if state_dir is not None and str(state_dir).strip():
        try:
            eff_state_dir = validate_local_windows_path(
                state_dir, role="state directory", forbid_system_dirs=True, env=environ
            )
        except UserConfigError as error:
            eff_state_dir = prog_root / ".state"
            cfg_load_error = f"{cfg_load_error}; {error}" if cfg_load_error else str(error)
    elif cfg is not None:
        eff_state_dir = cfg.resolved_state_dir
    else:
        eff_state_dir = prog_root / ".state"

    default_deliv_path = eff_state_dir / "fixed-text" / "delivery-config.json"
    if delivery_config_path is not None and str(delivery_config_path).strip():
        candidate_deliv = Path(str(delivery_config_path).strip())
    elif env_override_active:
        candidate_deliv = Path(env_deliv)
    elif cfg is not None and cfg.delivery_config_path:
        candidate_deliv = Path(cfg.delivery_config_path)
    else:
        candidate_deliv = default_deliv_path

    enabled = True if env_override_active else (cfg.delivery_enabled if cfg is not None else False)
    chats: list[str] = []
    connector = DEFAULT_MAMMOUTH_CONNECTOR
    config_valid = False
    config_error: str | None = cfg_load_error
    exists = False

    try:
        resolved_deliv = validate_local_windows_path(
            candidate_deliv,
            role="automatic delivery configuration",
            allow_missing=True,
            forbid_system_dirs=True,
            env=environ,
        )
        exists = resolved_deliv.is_file()
        if exists:
            loaded_chats, loaded_conn = _read_delivery_config_file_readonly(
                resolved_deliv,
                allowed_roots=(eff_state_dir, prog_root),
                env=environ,
            )
            chats = list(loaded_chats)
            connector = loaded_conn
            config_valid = True
    except UserConfigError as error:
        resolved_deliv = candidate_deliv
        config_error = str(error)

    return {
        "ok": True,
        "user_config_path": str(resolved_cfg_path) if resolved_cfg_path is not None else None,
        "user_config_loaded": cfg is not None,
        "delivery_enabled": enabled,
        "configured_in_user_config": cfg.delivery_enabled if cfg is not None else None,
        "env_override_active": env_override_active,
        "delivery_config_path": str(resolved_deliv),
        "delivery_config_exists": exists,
        "delivery_config_valid": config_valid,
        "delivery_config_error": config_error,
        "chats": chats,
        "connector": connector,
        "runtime_readiness": readiness,
    }


def update_delivery_settings(
    config_path: Path | str,
    *,
    enabled: bool,
    chats: Sequence[str] | None = None,
    connector: str | None = None,
    delivery_config_path: Path | str | None = None,
    require_runtime_deps: bool = False,
    program_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Update Mammouth origin-chat delivery switch and optional `delivery-config.json` atomically.

    - Reuses `user-config.json` (`delivery_enabled` + `delivery_config_path`) and `<state_dir>\\fixed-text\\delivery-config.json`.
    - Validates URLs/connector/non-reparse state containment BEFORE mutating any file.
    - When `enabled=False`, preserves existing `delivery-config.json` and `delivery_config_path` so
      re-enabling later restores saved Mammouth chat URLs cleanly.
    """
    if not isinstance(enabled, bool):
        raise UserConfigError("delivery_enabled must be a boolean.", code="invalid_delivery_config")
    environ = env if env is not None else os.environ
    prog_root = (program_root or _RUNTIME_ROOT).resolve()
    cfg = load_user_config_readonly(config_path, must_exist=True, env=environ)
    assert cfg is not None

    state_root = cfg.resolved_state_dir
    writable_ok, writable_err = probe_directory_writable(state_root, role="state directory")
    if not writable_ok:
        raise UserConfigError(writable_err or f"State directory is not writable: {state_root}")

    if delivery_config_path is not None and str(delivery_config_path).strip():
        target_deliv = validate_local_windows_path(
            delivery_config_path,
            role="delivery_config_path",
            forbid_system_dirs=True,
            env=environ,
        )
    elif cfg.delivery_config_path:
        target_deliv = validate_local_windows_path(
            cfg.delivery_config_path,
            role="delivery_config_path",
            forbid_system_dirs=True,
            env=environ,
        )
    else:
        target_deliv = cfg.resolved_orders_dir / "delivery-config.json"
        validate_local_windows_path(target_deliv, role="delivery_config_path", forbid_system_dirs=True, env=environ)

    if not target_deliv.is_relative_to(state_root):
        raise UserConfigError(
            "user config delivery_config_path must stay inside state_dir.",
            code="invalid_delivery_config",
        )

    readiness = inspect_delivery_runtime_readiness(program_root=prog_root)
    if enabled and require_runtime_deps and not readiness["ready"]:
        missing_parts: list[str] = []
        if not readiness["modules_ready"]:
            missing_parts.append(
                f"delivery modules ({', '.join(readiness['missing_modules'] + readiness['reparse_modules'])})"
            )
        if not readiness["playwright_installed"]:
            missing_parts.append("playwright (install requirements-browser.txt)")
        raise UserConfigError(
            f"Cannot enable Mammouth delivery: missing {', '.join(missing_parts)}.",
            code="missing_delivery_dependencies",
            details={"runtime_readiness": readiness},
        )

    existing_chats: tuple[str, ...] | None = None
    existing_connector: str = DEFAULT_MAMMOUTH_CONNECTOR
    if target_deliv.exists():
        if _is_reparse_entry(target_deliv) or not target_deliv.is_file():
            raise UserConfigError(
                f"Delivery configuration path is not a regular non-reparse file: {target_deliv}",
                code="invalid_delivery_config",
            )
        if enabled or chats is not None or connector is not None:
            with suppress(UserConfigError):
                existing_chats, existing_connector = _read_delivery_config_file_readonly(
                    target_deliv,
                    allowed_roots=(state_root,),
                    env=environ,
                )

    wrote_delivery_file = False
    if chats is not None or (connector is not None and (chats is not None or existing_chats is not None)):
        eff_chats_input = chats if chats is not None else list(existing_chats or ())
        eff_conn_input = connector if connector is not None else existing_connector
        validated_chats, validated_conn = validate_delivery_config_payload(
            chats=eff_chats_input,
            connector=eff_conn_input,
        )
        payload_obj = {
            "chats": list(validated_chats),
            "connector": validated_conn,
        }
        encoded = (json.dumps(payload_obj, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if len(encoded) > MAX_DELIVERY_CONFIG_BYTES:
            raise UserConfigError(
                "Automatic delivery configuration exceeds 8 KiB.",
                code="invalid_delivery_config",
            )
        target_deliv.parent.mkdir(parents=True, exist_ok=True)
        reparse_parent = _path_reparse_segment(target_deliv.parent)
        if reparse_parent is not None:
            raise UserConfigError(
                f"Delivery configuration directory traverses a symlink or reparse point ({reparse_parent}).",
                code="reparse_point_rejected",
            )
        tmp = target_deliv.parent / f".delivery-cfg-{secrets.token_hex(8)}.tmp"
        try:
            with tmp.open("wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target_deliv)
        finally:
            with suppress(OSError):
                if tmp.exists():
                    tmp.unlink()
        wrote_delivery_file = True

    if enabled:
        if not target_deliv.is_file():
            raise UserConfigError(
                "Enabling Mammouth origin-chat delivery requires at least 1 valid Mammouth conversation URL "
                "(save chat URLs or create delivery-config.json inside state_dir first).",
                code="invalid_delivery_config",
            )
        _read_delivery_config_file_readonly(target_deliv, allowed_roots=(state_root,), env=environ)
        new_deliv_path: str | None = str(target_deliv)
    else:
        new_deliv_path = str(target_deliv) if target_deliv.is_file() else cfg.delivery_config_path

    updated_cfg = UserConfig(
        schema_version=cfg.schema_version,
        state_dir=cfg.state_dir,
        port=cfg.port,
        connector_project=cfg.connector_project,
        orca_exe=cfg.orca_exe,
        orca_selection_mode=cfg.orca_selection_mode,
        bearer_dpapi_path=cfg.bearer_dpapi_path,
        mock_db_path=cfg.mock_db_path,
        projects_config_path=cfg.projects_config_path,
        delivery_enabled=enabled,
        delivery_config_path=new_deliv_path,
        allow_unselected_project=cfg.allow_unselected_project,
        ui_language=cfg.ui_language,
    )
    saved_cfg = save_user_config_atomic(config_path, updated_cfg, env=environ)
    round_trip = load_delivery_settings_readonly(
        config_path=saved_cfg,
        program_root=prog_root,
        env=environ,
    )
    warnings: list[dict[str, str]] = []
    if enabled and not readiness["ready"]:
        warnings.append({
            "code": "delivery_runtime_dependencies_missing",
            "message": (
                "Mammouth delivery is enabled in user-config.json, but Playwright or delivery runtime modules "
                "are not installed in this environment; install requirements-browser.txt before starting --production."
            ),
        })
    return {
        **round_trip,
        "wrote_delivery_config": wrote_delivery_file,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Safe Copy-Only Migration From Existing In-Tree Install (Zero Source Mutation)
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sqlite_sidecars(db_path: Path) -> list[Path]:
    found: list[Path] = []
    for suffix in ("-wal", "-shm", "-journal"):
        cand = Path(f"{db_path}{suffix}")
        if cand.exists() or _is_reparse_entry(cand):
            found.append(cand)
    return found


def _sqlite_readonly_uri(db_path: Path) -> str:
    has_wal = Path(f"{db_path}-wal").exists() or Path(f"{db_path}-shm").exists()
    query = "mode=ro" if has_wal else "mode=ro&immutable=1"
    return f"{db_path.resolve().as_uri()}?{query}"


def _sqlite_quick_check_readonly(db_path: Path) -> bool:
    with closing(sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True, timeout=5)) as conn:
        rows = conn.execute("PRAGMA quick_check(1)").fetchall()
    return len(rows) == 1 and str(rows[0][0]).lower() == "ok"


def _sqlite_backup_readonly_to_tmp(source_db: Path, tmp_db: Path) -> None:
    """Copy a SQLite database safely to a staged temp file without mutating the source file or its WAL sidecars."""
    uri = _sqlite_readonly_uri(source_db)
    tmp_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as src:
        with closing(sqlite3.connect(tmp_db, timeout=10)) as dst:
            src.backup(dst)


def _sqlite_backup_readonly(source_db: Path, target_db: Path) -> None:
    """Copy a SQLite database safely without mutating the source file or its WAL sidecars."""
    target_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = target_db.parent / f".{target_db.name}.{secrets.token_hex(6)}.tmp"
    try:
        _sqlite_backup_readonly_to_tmp(source_db, tmp_db)
        os.replace(tmp_db, target_db)
    finally:
        with suppress(OSError):
            if tmp_db.exists():
                tmp_db.unlink()


STATE_LEASE_FILENAME = "server-lease.sqlite3"


def _is_sqlite_lock_busy(error: BaseException) -> bool:
    if isinstance(error, PermissionError):
        return True
    if isinstance(error, sqlite3.OperationalError):
        msg = str(error).lower()
        return (
            error.sqlite_errorcode in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
            or "locked" in msg
            or "busy" in msg
        )
    return False


def probe_state_lease_if_exists(orders_dir: Path) -> None:
    """Non-mutating pre-flight probe: if `server-lease.sqlite3` already exists, verify it is not held or corrupt."""
    reparse_dir = _path_reparse_segment(orders_dir)
    if reparse_dir is not None or _is_reparse_entry(orders_dir):
        raise MigrationError(
            f"State directory cannot traverse a symlink or reparse point: {reparse_dir or orders_dir}",
            code="reparse_point_rejected",
            details={"orders_dir": str(orders_dir)},
        )
    if not orders_dir.exists():
        return
    if not orders_dir.is_dir():
        raise MigrationTargetNotEmptyError(
            f"State fixed-text path exists and is not a directory: {orders_dir}.",
            code="migration_target_conflict",
            details={"orders_dir": str(orders_dir)},
        )
    lease_path = orders_dir / STATE_LEASE_FILENAME
    if _is_reparse_entry(lease_path):
        raise MigrationError(
            f"State lease path cannot be a symlink or reparse point: {lease_path}",
            code="reparse_point_rejected",
            details={"lease_path": str(lease_path)},
        )
    if not lease_path.exists():
        return
    if not lease_path.is_file():
        raise MigrationTargetBusyError(
            f"State lease path is not a regular file: {lease_path}; refusing to proceed.",
            details={"lease_path": str(lease_path)},
        )
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(lease_path, timeout=0, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
    except (sqlite3.OperationalError, PermissionError) as error:
        if _is_sqlite_lock_busy(error):
            raise MigrationTargetBusyError(
                f"Destination state directory appears active (lease '{lease_path.name}' is held by an active "
                "Agent Bridge server or concurrent migration). Wait for the active operation to complete or stop "
                "the running server before retrying.",
                details={"lease_path": str(lease_path), "error": str(error)},
            ) from error
        raise MigrationTargetNotEmptyError(
            f"Destination lease file '{lease_path}' could not be opened or verified ({type(error).__name__}); "
            "refusing to proceed on unverifiable target state.",
            code="migration_target_unverifiable",
            details={"lease_path": str(lease_path)},
        ) from error
    except (sqlite3.Error, OSError) as error:
        raise MigrationTargetNotEmptyError(
            f"Destination lease file '{lease_path}' is unreadable or corrupted ({type(error).__name__}); "
            "refusing to proceed on unverifiable target state.",
            code="migration_target_unverifiable",
            details={"lease_path": str(lease_path)},
        ) from error
    finally:
        if conn is not None:
            with suppress(sqlite3.Error, OSError):
                conn.close()


@contextmanager
def acquire_state_lease(orders_dir: Path, *, owner: str = "migration"):
    """Acquire an exclusive, non-blocking, cross-process SQLite lease on `<orders_dir>/server-lease.sqlite3`.

    Shared by `migrate_existing_state` and `server.py` startup/lifespan so:
    - Competing migrations resolving to the same destination state (even via different config files)
      are mutually exclusive before validation/staging and through commit/rollback/cleanup.
    - Server startup and its process-lifetime lease cannot race an in-progress migration.
    - Uninitialized target directories are created safely on demand without racing.
    - Refusals, exceptions, and abrupt process termination always release the OS lock cleanly without
      hanging competing callers.
    """
    reparse_dir = _path_reparse_segment(orders_dir)
    if reparse_dir is not None or _is_reparse_entry(orders_dir):
        raise MigrationError(
            f"Destination state directory cannot traverse a symlink or reparse point: {reparse_dir or orders_dir}",
            code="reparse_point_rejected",
            details={"orders_dir": str(orders_dir)},
        )
    if orders_dir.exists() and not orders_dir.is_dir():
        raise MigrationTargetNotEmptyError(
            f"Destination fixed-text path exists and is not a directory: {orders_dir}; refusing to proceed.",
            code="migration_target_conflict",
            details={"orders_dir": str(orders_dir)},
        )
    try:
        orders_dir.mkdir(parents=True, exist_ok=True)
    except FileExistsError as error:
        raise MigrationTargetNotEmptyError(
            f"Destination state path conflicts with an existing non-directory entry: {orders_dir}.",
            code="migration_target_conflict",
            details={"orders_dir": str(orders_dir)},
        ) from error
    except OSError as error:
        raise MigrationError(
            f"Destination state directory '{orders_dir}' could not be initialized ({type(error).__name__}): {error}",
            details={"orders_dir": str(orders_dir)},
        ) from error

    reparse_after = _path_reparse_segment(orders_dir)
    if reparse_after is not None or _is_reparse_entry(orders_dir) or not orders_dir.is_dir():
        raise MigrationError(
            f"Destination state directory is not a real non-reparse directory: {orders_dir}",
            code="reparse_point_rejected",
            details={"orders_dir": str(orders_dir)},
        )

    lease_path = orders_dir / STATE_LEASE_FILENAME
    if _is_reparse_entry(lease_path):
        raise MigrationError(
            f"Destination lease path cannot be a symlink or reparse point: {lease_path}",
            code="reparse_point_rejected",
            details={"lease_path": str(lease_path)},
        )
    if lease_path.exists() and not lease_path.is_file():
        raise MigrationTargetBusyError(
            f"Destination lease path is not a regular file: {lease_path}; refusing to proceed.",
            details={"lease_path": str(lease_path)},
        )

    conn: sqlite3.Connection | None = None
    acquired = False
    try:
        conn = sqlite3.connect(lease_path, timeout=0, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        acquired = True
    except (sqlite3.OperationalError, PermissionError) as error:
        if conn is not None:
            with suppress(sqlite3.Error, OSError):
                conn.close()
        if _is_sqlite_lock_busy(error):
            raise MigrationTargetBusyError(
                f"Destination state directory is currently busy (lease '{lease_path.name}' is held by an active "
                f"Agent Bridge server or concurrent migration; {owner} refused without waiting). "
                "Wait for the active operation to complete or stop the running server before retrying.",
                details={"lease_path": str(lease_path), "owner": owner, "error": str(error)},
            ) from error
        raise MigrationTargetNotEmptyError(
            f"Destination lease file '{lease_path}' could not be opened or verified ({type(error).__name__}); "
            "refusing to proceed on unverifiable target state.",
            code="migration_target_unverifiable",
            details={"lease_path": str(lease_path), "owner": owner},
        ) from error
    except (sqlite3.Error, OSError) as error:
        if conn is not None:
            with suppress(sqlite3.Error, OSError):
                conn.close()
        raise MigrationTargetNotEmptyError(
            f"Destination lease file '{lease_path}' is unreadable or corrupted ({type(error).__name__}); "
            "refusing to proceed on unverifiable target state.",
            code="migration_target_unverifiable",
            details={"lease_path": str(lease_path), "owner": owner},
        ) from error

    try:
        yield lease_path
    finally:
        if acquired and conn is not None:
            with suppress(sqlite3.Error, OSError):
                conn.execute("ROLLBACK")
        if conn is not None:
            with suppress(sqlite3.Error, OSError):
                conn.close()


def _check_target_not_active(tgt_fixed: Path, tgt_browser: Path, *, skip_server_lease: bool = False) -> None:
    """Refuse to migrate into a target state directory with an active server, worker, continuation, or delivery lease."""
    lease_candidates: tuple[Path, ...] = (
        (
            tgt_fixed / "worker-lease.sqlite3",
            tgt_fixed / "continuation-lease.sqlite3",
            tgt_browser / "profile-lease.sqlite3",
        )
        if skip_server_lease
        else (
            tgt_fixed / STATE_LEASE_FILENAME,
            tgt_fixed / "worker-lease.sqlite3",
            tgt_fixed / "continuation-lease.sqlite3",
            tgt_browser / "profile-lease.sqlite3",
        )
    )
    for lease_path in lease_candidates:
        if _is_reparse_entry(lease_path):
            raise MigrationError(
                f"Destination lease path cannot be a symlink or reparse point: {lease_path}",
                code="reparse_point_rejected",
                details={"lease_path": str(lease_path)},
            )
        if not lease_path.exists():
            continue
        if not lease_path.is_file():
            raise MigrationTargetBusyError(
                f"Destination lease path is not a regular file: {lease_path}; refusing to migrate.",
                details={"lease_path": str(lease_path)},
            )
        try:
            with closing(sqlite3.connect(lease_path, timeout=0, isolation_level=None)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("ROLLBACK")
        except (sqlite3.OperationalError, PermissionError) as error:
            if _is_sqlite_lock_busy(error):
                raise MigrationTargetBusyError(
                    f"Destination state directory appears active (lease '{lease_path.name}' is held by a running process). "
                    "Stop the target Agent Bridge server and any active workers before migrating.",
                    details={"lease_path": str(lease_path), "error": str(error)},
                ) from error
            raise MigrationTargetNotEmptyError(
                f"Destination lease file '{lease_path}' could not be opened or verified ({type(error).__name__}); "
                "refusing to migrate into unverifiable target state.",
                code="migration_target_unverifiable",
                details={"lease_path": str(lease_path)},
            ) from error
        except (sqlite3.Error, OSError) as error:
            raise MigrationTargetNotEmptyError(
                f"Destination lease file '{lease_path}' is unreadable or corrupted ({type(error).__name__}); "
                "refusing to migrate into unverifiable target state.",
                code="migration_target_unverifiable",
                details={"lease_path": str(lease_path)},
            ) from error


def _inspect_target_orders_db(tgt_orders_db: Path, text_orders_mod) -> Literal["missing", "empty_zero_bytes", "empty_supported_schema"]:
    """Strictly inspect destination orders.sqlite3 read-only; refuse unknown, unreadable, corrupt, active, or non-empty DBs."""
    if _is_reparse_entry(tgt_orders_db):
        raise MigrationError(
            f"Destination orders database cannot be a symlink or reparse point: {tgt_orders_db}",
            code="reparse_point_rejected",
            details={"target_orders_db": str(tgt_orders_db)},
        )
    sidecars = _sqlite_sidecars(tgt_orders_db)
    for sc in sidecars:
        if _is_reparse_entry(sc):
            raise MigrationError(
                f"Destination SQLite sidecar cannot be a symlink or reparse point: {sc}",
                code="reparse_point_rejected",
                details={"sidecar": str(sc)},
            )
    if not tgt_orders_db.exists():
        if sidecars:
            raise MigrationTargetNotEmptyError(
                f"Destination has orphaned SQLite sidecar file(s) ({', '.join(s.name for s in sidecars)}) without "
                f"orders.sqlite3; refusing to discard unverifiable state. Back up or remove them before migrating.",
                code="migration_target_unverifiable",
                details={"sidecars": [str(s) for s in sidecars]},
            )
        return "missing"
    if not tgt_orders_db.is_file():
        raise MigrationTargetNotEmptyError(
            f"Destination orders database path is not a regular file: {tgt_orders_db}; refusing to overwrite.",
            code="migration_target_conflict",
            details={"target_orders_db": str(tgt_orders_db)},
        )
    try:
        size = tgt_orders_db.stat().st_size
    except OSError as error:
        raise MigrationTargetNotEmptyError(
            f"Destination orders database '{tgt_orders_db}' could not be inspected ({type(error).__name__}); "
            "refusing to overwrite unverifiable state.",
            code="migration_target_unreadable_db",
            details={"target_orders_db": str(tgt_orders_db)},
        ) from error

    if size == 0 and not sidecars:
        return "empty_zero_bytes"

    try:
        text_orders_mod.validate_orders_database_readonly(tgt_orders_db)
    except ValueError as error:
        raise MigrationTargetNotEmptyError(
            f"Refusing to overwrite non-empty destination orders database '{tgt_orders_db}' with an unrecognized, "
            f"incompatible, unreadable, or corrupt schema ({error}). Back up or move the existing destination "
            "file before migrating.",
            code="migration_target_incompatible_db",
            details={"target_orders_db": str(tgt_orders_db), "validation_error": str(error)},
        ) from error

    try:
        if not _sqlite_quick_check_readonly(tgt_orders_db):
            raise MigrationTargetNotEmptyError(
                f"Destination orders database '{tgt_orders_db}' failed SQLite integrity verification; "
                "refusing to overwrite or discard corrupt state.",
                code="migration_target_corrupt_db",
                details={"target_orders_db": str(tgt_orders_db)},
            )
        with closing(sqlite3.connect(_sqlite_readonly_uri(tgt_orders_db), uri=True, timeout=5)) as tdb:
            objects = tdb.execute(
                "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
            tables = {str(name) for obj_type, name in objects if obj_type == "table"}
            if "real_job" not in tables:
                raise MigrationTargetNotEmptyError(
                    f"Destination orders database '{tgt_orders_db}' is non-empty ({size} bytes) without a recognized "
                    "'real_job' table; refusing to silently discard unverifiable state. Back up or move it first.",
                    code="migration_target_unverifiable_db",
                    details={
                        "target_orders_db": str(tgt_orders_db),
                        "size_bytes": size,
                        "objects": [{"type": str(t), "name": str(n)} for t, n in objects],
                    },
                )
            status_counts: dict[str, int] = {}
            for st, cnt in tdb.execute("SELECT status, COUNT(*) FROM real_job GROUP BY status").fetchall():
                status_counts[str(st)] = int(cnt)
            in_flight = status_counts.get("queued", 0) + status_counts.get("running", 0)
            if in_flight > 0:
                raise MigrationTargetBusyError(
                    f"Destination orders database '{tgt_orders_db}' has {in_flight} active queued/running job(s); "
                    "refusing to replace an active target.",
                    details={"target_orders_db": str(tgt_orders_db), "status_counts": status_counts},
                )
            nonempty_tables: dict[str, int] = {}
            for tbl in sorted(tables):
                cnt = int(tdb.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
                if cnt > 0:
                    nonempty_tables[tbl] = cnt
            if nonempty_tables:
                summary = ", ".join(f"{k}={v}" for k, v in sorted(nonempty_tables.items()))
                raise MigrationTargetNotEmptyError(
                    f"Target orders database '{tgt_orders_db}' already contains existing data ({summary}); "
                    "refusing to overwrite. Keep existing target data or migrate into a fresh state directory.",
                    details={"target_orders_db": str(tgt_orders_db), "table_row_counts": nonempty_tables},
                )
    except MigrationError:
        raise
    except (sqlite3.Error, OSError) as error:
        raise MigrationTargetNotEmptyError(
            f"Destination orders database '{tgt_orders_db}' could not be verified read-only ({type(error).__name__}); "
            "refusing to overwrite unverifiable or locked state.",
            code="migration_target_unreadable_db",
            details={"target_orders_db": str(tgt_orders_db)},
        ) from error

    if sidecars:
        raise MigrationTargetBusyError(
            f"Destination orders database '{tgt_orders_db}' has active or uncheckpointed SQLite sidecar file(s) "
            f"({', '.join(s.name for s in sidecars)}); stop the target Agent Bridge server before migrating.",
            details={"target_orders_db": str(tgt_orders_db), "sidecars": [str(s) for s in sidecars]},
        )
    return "empty_supported_schema"


def _inspect_target_mock_db(
    tgt_mock: Path,
    tgt_orders_db: Path,
    server_mod,
) -> Literal["missing", "empty_zero_bytes", "empty_supported_schema"]:
    """Strictly inspect destination mock jobs.sqlite3 read-only before replacing."""
    if _is_reparse_entry(tgt_mock):
        raise MigrationError(
            f"Destination mock DB cannot be a symlink or reparse point: {tgt_mock}",
            code="reparse_point_rejected",
            details={"target_mock_db": str(tgt_mock)},
        )
    sidecars = _sqlite_sidecars(tgt_mock)
    for sc in sidecars:
        if _is_reparse_entry(sc):
            raise MigrationError(
                f"Destination mock DB sidecar cannot be a symlink or reparse point: {sc}",
                code="reparse_point_rejected",
                details={"sidecar": str(sc)},
            )
    if not tgt_mock.exists():
        if sidecars:
            raise MigrationTargetNotEmptyError(
                f"Destination has orphaned SQLite sidecar file(s) ({', '.join(s.name for s in sidecars)}) without "
                "jobs.sqlite3; refusing to discard unverifiable state.",
                code="migration_target_unverifiable",
                details={"sidecars": [str(s) for s in sidecars]},
            )
        return "missing"
    if not tgt_mock.is_file():
        raise MigrationTargetNotEmptyError(
            f"Destination mock DB path is not a regular file: {tgt_mock}; refusing to overwrite.",
            code="migration_target_conflict",
            details={"target_mock_db": str(tgt_mock)},
        )
    try:
        size = tgt_mock.stat().st_size
    except OSError as error:
        raise MigrationTargetNotEmptyError(
            f"Destination mock DB '{tgt_mock}' could not be inspected ({type(error).__name__}); "
            "refusing to overwrite unverifiable state.",
            code="migration_target_unreadable_db",
            details={"target_mock_db": str(tgt_mock)},
        ) from error

    if size == 0 and not sidecars:
        return "empty_zero_bytes"

    try:
        server_mod.validate_mock_database_readonly(
            tgt_mock,
            disallow_same_as=tgt_orders_db if tgt_orders_db.exists() else None,
        )
    except ValueError as error:
        raise MigrationTargetNotEmptyError(
            f"Refusing to overwrite non-empty destination mock DB '{tgt_mock}' with an unrecognized, "
            f"incompatible, unreadable, or corrupt schema ({error}). Back up or move it before migrating.",
            code="migration_target_incompatible_db",
            details={"target_mock_db": str(tgt_mock), "validation_error": str(error)},
        ) from error

    try:
        if not _sqlite_quick_check_readonly(tgt_mock):
            raise MigrationTargetNotEmptyError(
                f"Destination mock DB '{tgt_mock}' failed SQLite integrity verification; refusing to overwrite.",
                code="migration_target_corrupt_db",
                details={"target_mock_db": str(tgt_mock)},
            )
        with closing(sqlite3.connect(_sqlite_readonly_uri(tgt_mock), uri=True, timeout=5)) as mdb:
            tables = {
                str(row[0])
                for row in mdb.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
            }
            if tables != {"jobs"}:
                raise MigrationTargetNotEmptyError(
                    f"Destination mock DB '{tgt_mock}' has unrecognized or unexpected tables ({sorted(tables)}); "
                    "refusing to overwrite unverifiable state.",
                    code="migration_target_incompatible_db",
                    details={"target_mock_db": str(tgt_mock), "tables": sorted(tables)},
                )
            cnt = int(mdb.execute('SELECT COUNT(*) FROM "jobs"').fetchone()[0])
            if cnt > 0:
                raise MigrationTargetNotEmptyError(
                    f"Destination mock DB '{tgt_mock}' already contains {cnt} job row(s); refusing to overwrite.",
                    details={"target_mock_db": str(tgt_mock), "row_count": cnt},
                )
    except MigrationError:
        raise
    except (sqlite3.Error, OSError) as error:
        raise MigrationTargetNotEmptyError(
            f"Destination mock DB '{tgt_mock}' could not be verified read-only ({type(error).__name__}); "
            "refusing to overwrite unverifiable state.",
            code="migration_target_unreadable_db",
            details={"target_mock_db": str(tgt_mock)},
        ) from error

    if sidecars:
        raise MigrationTargetBusyError(
            f"Destination mock DB '{tgt_mock}' has active or uncheckpointed SQLite sidecar file(s) "
            f"({', '.join(s.name for s in sidecars)}); stop the target Agent Bridge server before migrating.",
            details={"target_mock_db": str(tgt_mock), "sidecars": [str(s) for s in sidecars]},
        )
    return "empty_supported_schema"


def _check_target_file_conflict(
    target_file: Path,
    source_bytes: bytes,
    *,
    role: str,
) -> Literal["write", "identical"]:
    """Protect existing destination config/receipt files from silent overwrite while allowing byte-identical idempotent retry."""
    if _is_reparse_entry(target_file):
        raise MigrationError(
            f"Destination {role} cannot be a symlink or reparse point: {target_file}",
            code="reparse_point_rejected",
            details={"target_path": str(target_file), "role": role},
        )
    if not target_file.exists():
        return "write"
    if not target_file.is_file():
        raise MigrationTargetNotEmptyError(
            f"Destination {role} '{target_file}' exists and is not a regular file; refusing to overwrite.",
            code="migration_target_conflict",
            details={"target_path": str(target_file), "role": role},
        )
    try:
        existing_bytes = target_file.read_bytes()
    except OSError as error:
        raise MigrationTargetNotEmptyError(
            f"Destination {role} '{target_file}' exists and could not be read ({type(error).__name__}); "
            "refusing to overwrite unverifiable file.",
            code="migration_target_unreadable",
            details={"target_path": str(target_file), "role": role},
        ) from error
    if existing_bytes == source_bytes:
        return "identical"
    raise MigrationTargetNotEmptyError(
        f"Destination {role} '{target_file}' already exists with different content; refusing to silently overwrite "
        "existing destination data. Back up or relocate it before migrating.",
        code="migration_target_conflict",
        details={"target_path": str(target_file), "role": role},
    )


def _detect_orders_schema_generation(db_path: Path) -> str:
    """Return a descriptive schema generation label for a validated orders.sqlite3."""
    with closing(sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True, timeout=5)) as db:
        tbl = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_job'").fetchone()
        if tbl is None:
            return "empty_no_tables"
        cols = {str(row[1]) for row in db.execute("PRAGMA table_info(real_job)").fetchall()}
        if "orca_project_id" in cols:
            return "gen6_routing"
        if "delivery_mode" in cols:
            return "gen4_delivery_mode"
        if "agent" in cols:
            return "gen3_agent_options"
        if "origin_proof" in cols or "launch_json" in cols:
            return "gen2_launch_receipt"
        return "gen1_base_real_job"


def migrate_existing_state(
    *,
    source_state_dir: Path | str,
    target_user_config_path: Path | str,
    source_mock_db: Path | str | None = None,
    allow_active_jobs_copy: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Copy state from an existing install (e.g. `RUNTIME_ROOT\\.state`) into a per-user external state root.

    Guarantees:
    - Strictly read-only on `source_state_dir` and `source_mock_db` (zero source mutations or deletions).
    - Performs ALL destination protection checks (active target leases, destination DB schema/integrity/non-empty
      checks, existing destination configs/receipts/mock DB conflict checks) AND ALL source validations read-only
      BEFORE creating directories or modifying any destination file.
    - Refuses to overwrite non-empty destination `orders.sqlite3` or `jobs.sqlite3` with unknown, unreadable,
      corrupt, or populated state, and refuses to overwrite differing destination configs or job receipts.
    - Refuses to replace an active target (active lease locks, active target jobs, or active/uncheckpointed SQLite
      WAL/journal sidecars) or migrate a busy source (`queued`/`running` jobs unless `allow_active_jobs_copy=True`).
    - Stages all copied files to temporary files and verifies SQLite backups before atomic commit, rolling back
      on commit failure so partial migrations are never left behind.
    - Skips lease lock files (`server-lease.sqlite3`, `worker-lease.sqlite3`, `continuation-lease.sqlite3`,
      `profile-lease.sqlite3`) and any symlink/reparse entries.
    """
    environ = env if env is not None else os.environ
    src_root = validate_local_windows_path(
        source_state_dir, role="source state directory", allow_missing=False, env=environ
    )
    if not src_root.is_dir():
        raise MigrationError(f"Source state directory is not a directory: {src_root}")

    cfg = load_user_config_readonly(target_user_config_path, must_exist=True, env=environ)
    assert cfg is not None
    tgt_state = cfg.resolved_state_dir
    if os.path.normcase(str(src_root)) == os.path.normcase(str(tgt_state)):
        raise MigrationError("Source state directory and target state_dir must be different directories.")
    if tgt_state.exists() and not tgt_state.is_dir():
        raise MigrationTargetNotEmptyError(
            f"Destination state_dir path exists and is not a directory: {tgt_state}; refusing to overwrite.",
            code="migration_target_conflict",
        )

    src_fixed_candidate = src_root / "fixed-text"
    if _is_reparse_entry(src_fixed_candidate):
        raise MigrationError(
            f"Source fixed-text directory cannot be a symlink or reparse point: {src_fixed_candidate}",
            code="reparse_point_rejected",
        )
    src_fixed = src_fixed_candidate if src_fixed_candidate.is_dir() else src_root
    tgt_fixed = cfg.resolved_orders_dir
    if os.path.normcase(str(src_fixed.resolve(strict=False))) == os.path.normcase(str(tgt_fixed.resolve(strict=False))):
        raise MigrationError("Source fixed-text directory and target fixed-text directory must be different.")
    if _is_reparse_entry(tgt_fixed):
        raise MigrationError(
            f"Destination fixed-text directory cannot be a symlink or reparse point: {tgt_fixed}",
            code="reparse_point_rejected",
        )
    if tgt_fixed.exists() and not tgt_fixed.is_dir():
        raise MigrationTargetNotEmptyError(
            f"Destination fixed-text path exists and is not a directory: {tgt_fixed}; refusing to overwrite.",
            code="migration_target_conflict",
        )

    writable_ok, writable_err = probe_directory_writable(tgt_state, role="target state directory")
    if not writable_ok:
        raise MigrationError(writable_err or f"Target state directory is not writable: {tgt_state}")
    if tgt_fixed.exists():
        fixed_writable_ok, fixed_writable_err = probe_directory_writable(tgt_fixed, role="target fixed-text directory")
        if not fixed_writable_ok:
            raise MigrationError(fixed_writable_err or f"Target fixed-text directory is not writable: {tgt_fixed}")

    # Acquire cross-process exclusive destination state lease BEFORE Phase 1 validation/staging
    # and hold it through Phase 3 commit, rollback, and temp cleanup. Anchored to canonical
    # destination state (`<state_dir>/fixed-text/server-lease.sqlite3`), so alternative user-config
    # files resolving to the same destination state and server startups are serialized cleanly.
    with acquire_state_lease(tgt_fixed, owner="migration"):
        locked_cfg = load_user_config_readonly(target_user_config_path, must_exist=True, env=environ)
        assert locked_cfg is not None
        if os.path.normcase(str(locked_cfg.resolved_orders_dir.resolve(strict=False))) != os.path.normcase(
            str(tgt_fixed.resolve(strict=False))
        ):
            raise MigrationTargetBusyError(
                "Target user-config.json state_dir changed while acquiring the destination state lease; retry migration.",
                details={"target_user_config_path": str(target_user_config_path)},
            )
        return _migrate_existing_state_locked(
            src_root=src_root,
            src_fixed=src_fixed,
            cfg=locked_cfg,
            target_user_config_path=target_user_config_path,
            source_mock_db=source_mock_db,
            allow_active_jobs_copy=allow_active_jobs_copy,
            environ=environ,
        )


def _migrate_existing_state_locked(
    *,
    src_root: Path,
    src_fixed: Path,
    cfg: UserConfig,
    target_user_config_path: Path | str,
    source_mock_db: Path | str | None,
    allow_active_jobs_copy: bool,
    environ: Mapping[str, str],
) -> dict[str, Any]:
    text_orders_mod = _load_local_sibling("text_orders")
    orca_projects_mod = _load_local_sibling("orca_projects")

    tgt_state = cfg.resolved_state_dir
    tgt_fixed = cfg.resolved_orders_dir
    src_orders_db = src_fixed / "orders.sqlite3"
    tgt_orders_db = tgt_fixed / "orders.sqlite3"
    src_projects_cfg = src_fixed / "projects-config.json"
    src_delivery_cfg = src_fixed / "delivery-config.json"

    # -----------------------------------------------------------------------
    # Phase 1: Pure read-only validation of target protection AND source data
    # (Held under exclusive destination `server-lease.sqlite3`; ZERO destination
    # data files modified if anything fails)
    # -----------------------------------------------------------------------
    _check_target_not_active(tgt_fixed, cfg.resolved_browser_dir, skip_server_lease=True)

    active_counts: dict[str, int] = {}
    source_schema_generation: str | None = None
    if src_orders_db.exists() or _is_reparse_entry(src_orders_db):
        if _is_reparse_entry(src_orders_db):
            raise MigrationError(
                f"Source orders.sqlite3 cannot be a symlink or reparse point: {src_orders_db}",
                code="reparse_point_rejected",
            )
        _inspect_target_orders_db(tgt_orders_db, text_orders_mod)
        try:
            text_orders_mod.validate_orders_database_readonly(src_orders_db)
        except ValueError as error:
            raise MigrationError(f"Source orders.sqlite3 failed compatibility check: {error}") from error
        try:
            if src_orders_db.stat().st_size > 0 and not _sqlite_quick_check_readonly(src_orders_db):
                raise MigrationError(
                    f"Source orders.sqlite3 failed SQLite integrity check: {src_orders_db}"
                )
            with closing(sqlite3.connect(_sqlite_readonly_uri(src_orders_db), uri=True, timeout=5)) as sdb:
                tbl = sdb.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_job'").fetchone()
                if tbl is not None:
                    for st, cnt in sdb.execute("SELECT status, COUNT(*) FROM real_job GROUP BY status").fetchall():
                        active_counts[str(st)] = int(cnt)
            source_schema_generation = _detect_orders_schema_generation(src_orders_db)
        except MigrationError:
            raise
        except (sqlite3.Error, OSError) as error:
            raise MigrationError(
                f"Source orders.sqlite3 could not be inspected read-only ({type(error).__name__}): {error}"
            ) from error
        in_flight = active_counts.get("queued", 0) + active_counts.get("running", 0)
        if in_flight > 0 and not allow_active_jobs_copy:
            raise MigrationSourceBusyError(
                f"Source orders.sqlite3 has {in_flight} queued/running job(s); wait until idle before migrating.",
                details={"status_counts": active_counts},
            )

    src_projects_bytes: bytes | None = None
    projects_action: Literal["write", "identical"] | None = None
    if src_projects_cfg.exists() or _is_reparse_entry(src_projects_cfg):
        if _is_reparse_entry(src_projects_cfg) or not src_projects_cfg.is_file():
            raise MigrationError("Source projects-config.json cannot be a symlink or reparse point.")
        try:
            orca_projects_mod.load_projects_config_readonly(src_projects_cfg, must_exist=True)
        except Exception as error:
            raise MigrationError(f"Source projects-config.json is invalid: {error}") from error
        src_projects_bytes = src_projects_cfg.read_bytes()
        projects_action = _check_target_file_conflict(
            cfg.resolved_projects_config,
            src_projects_bytes,
            role="projects-config.json",
        )

    delivery_valid_data: bytes | None = None
    delivery_action: Literal["write", "identical"] | None = None
    tgt_delivery_cfg = tgt_fixed / "delivery-config.json"
    if src_delivery_cfg.exists() or _is_reparse_entry(src_delivery_cfg):
        if _is_reparse_entry(src_delivery_cfg) or not src_delivery_cfg.is_file():
            raise MigrationError("Source delivery-config.json cannot be a symlink or reparse point.")
        raw_deliv = src_delivery_cfg.read_bytes()
        if len(raw_deliv) > 8192:
            raise MigrationError("Source delivery-config.json exceeds 8 KiB.")
        try:
            parsed_deliv = json.loads(raw_deliv.decode("utf-8-sig"), object_pairs_hook=unique_object)
        except (UnicodeDecodeError, ValueError) as error:
            raise MigrationError(f"Source delivery-config.json is malformed: {error}") from error
        if not isinstance(parsed_deliv, dict) or "chats" not in parsed_deliv:
            raise MigrationError("Source delivery-config.json is missing required 'chats' field.")
        delivery_valid_data = raw_deliv
        if (
            cfg.delivery_config_path
            and os.path.normcase(str(Path(cfg.delivery_config_path))) != os.path.normcase(str(tgt_delivery_cfg))
            and Path(cfg.delivery_config_path).exists()
        ):
            raise MigrationTargetNotEmptyError(
                f"Destination user-config.json already references a different delivery_config_path "
                f"('{cfg.delivery_config_path}'); refusing to silently replace existing delivery configuration.",
                code="migration_target_conflict",
                details={"existing_delivery_config_path": cfg.delivery_config_path},
            )
        delivery_action = _check_target_file_conflict(
            tgt_delivery_cfg,
            delivery_valid_data,
            role="delivery-config.json",
        )

    skipped_items: list[dict[str, str]] = []
    job_artifact_plan: list[tuple[Path, Path, bytes, str, Literal["write", "identical"]]] = []
    if src_fixed.is_dir():
        for entry in sorted(src_fixed.iterdir(), key=lambda p: p.name):
            if not HEX32_JOB_DIR_RE.fullmatch(entry.name):
                continue
            if _is_reparse_entry(entry) or not entry.is_dir():
                skipped_items.append({"path": str(entry), "reason": "reparse_or_non_dir"})
                continue
            tgt_job_dir = tgt_fixed / entry.name
            if _is_reparse_entry(tgt_job_dir):
                raise MigrationError(
                    f"Destination job receipt directory cannot be a symlink or reparse point: {tgt_job_dir}",
                    code="reparse_point_rejected",
                )
            if tgt_job_dir.exists() and not tgt_job_dir.is_dir():
                raise MigrationTargetNotEmptyError(
                    f"Destination job receipt path exists and is not a directory: {tgt_job_dir}; refusing to overwrite.",
                    code="migration_target_conflict",
                )
            for fname in ("launch.json", "task.txt"):
                sf = entry / fname
                if not sf.exists() and not _is_reparse_entry(sf):
                    continue
                if _is_reparse_entry(sf) or not sf.is_file():
                    skipped_items.append({"path": str(sf), "reason": "reparse_or_non_file"})
                    continue
                try:
                    raw_art = sf.read_bytes()
                except OSError as error:
                    raise MigrationError(
                        f"Source job receipt '{sf}' could not be read ({type(error).__name__})."
                    ) from error
                tf = tgt_job_dir / fname
                art_action = _check_target_file_conflict(tf, raw_art, role=f"job receipt {entry.name}/{fname}")
                job_artifact_plan.append((sf, tf, raw_art, f"job_artifact_{fname}", art_action))

    src_mock_path: Path | None = None
    server_mod = None
    if source_mock_db is not None and str(source_mock_db).strip():
        src_mock_path = validate_local_windows_path(
            source_mock_db, role="source mock DB", allow_missing=False, env=environ
        )
        server_mod = _load_local_sibling("server")
        try:
            server_mod.validate_mock_database_readonly(
                src_mock_path, disallow_same_as=src_orders_db if src_orders_db.exists() else None
            )
            if src_mock_path.stat().st_size > 0 and not _sqlite_quick_check_readonly(src_mock_path):
                raise ValueError("Source mock DB failed SQLite integrity check.")
        except (ValueError, sqlite3.Error, OSError) as error:
            raise MigrationError(f"Source mock DB failed validation: {error}") from error
        _inspect_target_mock_db(cfg.resolved_mock_db, tgt_orders_db, server_mod)

    writable_ok, writable_err = probe_directory_writable(tgt_state, role="target state directory")
    if not writable_ok:
        raise MigrationError(writable_err or f"Target state directory is not writable: {tgt_state}")

    # -----------------------------------------------------------------------
    # Phase 2: Stage all destination writes to temporary files & verify
    # (No existing destination files modified yet)
    # -----------------------------------------------------------------------
    created_dirs: list[Path] = []
    staged_entries: list[tuple[Path, Path, dict[str, Any]]] = []  # (tmp_path, final_path, receipt_item)
    unchanged_items: list[dict[str, Any]] = []

    def _ensure_dir_tracked(directory: Path) -> None:
        missing: list[Path] = []
        cur = directory
        while not cur.exists():
            missing.append(cur)
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        for d in reversed(missing):
            d.mkdir(exist_ok=False)
            created_dirs.append(d)

    def _stage_bytes(final_path: Path, payload: bytes, receipt: dict[str, Any]) -> None:
        _ensure_dir_tracked(final_path.parent)
        tmp_path = final_path.parent / f".{final_path.name}.mig-{secrets.token_hex(6)}.tmp"
        with tmp_path.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        staged_entries.append((tmp_path, final_path, receipt))

    def _cleanup_staged_and_dirs() -> None:
        for tmp_path, _, _ in staged_entries:
            with suppress(OSError):
                if tmp_path.exists():
                    tmp_path.unlink()
        for d in reversed(created_dirs):
            with suppress(OSError):
                d.rmdir()

    try:
        if src_orders_db.exists():
            _ensure_dir_tracked(tgt_orders_db.parent)
            tmp_orders = tgt_orders_db.parent / f".{tgt_orders_db.name}.mig-{secrets.token_hex(6)}.tmp"
            staged_entries.append((
                tmp_orders,
                tgt_orders_db,
                {
                    "kind": "orders_db",
                    "source": str(src_orders_db),
                    "target": str(tgt_orders_db),
                    "source_schema_generation": source_schema_generation,
                    "status_counts": active_counts,
                },
            ))
            _sqlite_backup_readonly_to_tmp(src_orders_db, tmp_orders)
            try:
                text_orders_mod.validate_orders_database_readonly(tmp_orders)
                if tmp_orders.stat().st_size > 0 and not _sqlite_quick_check_readonly(tmp_orders):
                    raise ValueError("Staged orders DB backup failed SQLite quick_check.")
            except (ValueError, sqlite3.Error, OSError) as error:
                raise MigrationError(f"Staged orders.sqlite3 backup verification failed: {error}") from error

        if src_projects_bytes is not None:
            tgt_projects_cfg = cfg.resolved_projects_config
            if projects_action == "write":
                _stage_bytes(
                    tgt_projects_cfg,
                    src_projects_bytes,
                    {
                        "kind": "projects_config",
                        "source": str(src_projects_cfg),
                        "target": str(tgt_projects_cfg),
                    },
                )
            else:
                unchanged_items.append({
                    "kind": "projects_config",
                    "source": str(src_projects_cfg),
                    "target": str(tgt_projects_cfg),
                    "sha256": _sha256_file(tgt_projects_cfg),
                })

        delivery_migrated_path: str | None = None
        if delivery_valid_data is not None:
            delivery_migrated_path = str(tgt_delivery_cfg)
            if delivery_action == "write":
                _stage_bytes(
                    tgt_delivery_cfg,
                    delivery_valid_data,
                    {
                        "kind": "delivery_config",
                        "source": str(src_delivery_cfg),
                        "target": str(tgt_delivery_cfg),
                    },
                )
            else:
                unchanged_items.append({
                    "kind": "delivery_config",
                    "source": str(src_delivery_cfg),
                    "target": str(tgt_delivery_cfg),
                    "sha256": _sha256_file(tgt_delivery_cfg),
                })

        for sf, tf, raw_art, kind, art_action in job_artifact_plan:
            if art_action == "write":
                _stage_bytes(tf, raw_art, {"kind": kind, "source": str(sf), "target": str(tf)})
            else:
                unchanged_items.append({"kind": kind, "source": str(sf), "target": str(tf)})

        if src_mock_path is not None:
            tgt_mock = cfg.resolved_mock_db
            _ensure_dir_tracked(tgt_mock.parent)
            tmp_mock = tgt_mock.parent / f".{tgt_mock.name}.mig-{secrets.token_hex(6)}.tmp"
            staged_entries.append((
                tmp_mock,
                tgt_mock,
                {
                    "kind": "mock_db",
                    "source": str(src_mock_path),
                    "target": str(tgt_mock),
                },
            ))
            _sqlite_backup_readonly_to_tmp(src_mock_path, tmp_mock)
            assert server_mod is not None
            try:
                server_mod.validate_mock_database_readonly(tmp_mock)
                if tmp_mock.stat().st_size > 0 and not _sqlite_quick_check_readonly(tmp_mock):
                    raise ValueError("Staged mock DB backup failed SQLite quick_check.")
            except (ValueError, sqlite3.Error, OSError) as error:
                raise MigrationError(f"Staged mock DB backup verification failed: {error}") from error
    except Exception as error:
        _cleanup_staged_and_dirs()
        if isinstance(error, MigrationError):
            raise
        raise MigrationError(f"Migration staging failed before modifying destination files: {error}") from error

    # -----------------------------------------------------------------------
    # Phase 3: Atomic commit with rollback on error (no partial migrations)
    # -----------------------------------------------------------------------
    _check_target_not_active(tgt_fixed, cfg.resolved_browser_dir, skip_server_lease=True)
    committed_backups: list[tuple[Path, bytes | None]] = []
    copied_items: list[dict[str, Any]] = []
    try:
        for tmp_path, final_path, receipt in staged_entries:
            prior_bytes: bytes | None = final_path.read_bytes() if final_path.exists() else None
            os.replace(tmp_path, final_path)
            committed_backups.append((final_path, prior_bytes))
            item = dict(receipt)
            if item["kind"] in ("orders_db", "mock_db"):
                item["target_sha256"] = _sha256_file(final_path)
            elif item["kind"] in ("projects_config", "delivery_config"):
                item["sha256"] = _sha256_file(final_path)
            copied_items.append(item)

        if delivery_migrated_path is not None and (
            not cfg.delivery_enabled or cfg.delivery_config_path != delivery_migrated_path
        ):
            updated_cfg = UserConfig(
                schema_version=cfg.schema_version,
                state_dir=cfg.state_dir,
                port=cfg.port,
                connector_project=cfg.connector_project,
                orca_exe=cfg.orca_exe,
                orca_selection_mode=cfg.orca_selection_mode,
                bearer_dpapi_path=cfg.bearer_dpapi_path,
                mock_db_path=cfg.mock_db_path,
                projects_config_path=cfg.projects_config_path,
                delivery_enabled=True,
                delivery_config_path=delivery_migrated_path,
                allow_unselected_project=cfg.allow_unselected_project,
                ui_language=cfg.ui_language,
            )
            save_user_config_atomic(target_user_config_path, updated_cfg, env=environ)
    except Exception as error:
        for final_path, prior_bytes in reversed(committed_backups):
            with suppress(OSError):
                if prior_bytes is None:
                    if final_path.exists():
                        final_path.unlink()
                else:
                    rb_tmp = final_path.parent / f".rollback-{secrets.token_hex(6)}.tmp"
                    rb_tmp.write_bytes(prior_bytes)
                    os.replace(rb_tmp, final_path)
        _cleanup_staged_and_dirs()
        if isinstance(error, PermissionError):
            raise MigrationTargetBusyError(
                f"Destination file is locked or in use during migration ({error}); rolled back without partial changes. "
                "Stop any process using the destination state directory and retry."
            ) from error
        if isinstance(error, MigrationError):
            raise
        raise MigrationError(
            f"Migration commit failed and was rolled back cleanly with no partial destination changes: {error}"
        ) from error
    finally:
        for tmp_path, _, _ in staged_entries:
            with suppress(OSError):
                if tmp_path.exists():
                    tmp_path.unlink()

    return {
        "ok": True,
        "mode": "copy_only_source_preserved",
        "source_state_dir": str(src_root),
        "target_state_dir": str(tgt_state),
        "source_schema_generation": source_schema_generation,
        "copied": copied_items,
        "unchanged": unchanged_items,
        "skipped": skipped_items,
        "notes": [
            "Source deployment files and historical receipts were left untouched.",
            "DPAPI bearer.dpapi and Chrome profile cookies are per-Windows-user; another Windows account must generate its own bearer.dpapi and sign in to Chrome/provider CLIs separately.",
        ],
    }


# ---------------------------------------------------------------------------
# Actionable Diagnostics (`diagnose_user_environment` / `doctor`)
# ---------------------------------------------------------------------------


_TRANSIENT_ORCA_UNREACHABLE_CODES: frozenset[str] = frozenset({
    "runtime_unavailable",
    "orca_unavailable",
    "unavailable",
    "connection_refused",
    "ipc_unavailable",
    "pipe_unavailable",
    "daemon_unavailable",
})
_ORCA_ACCESS_DENIED_CODES: frozenset[str] = frozenset({
    "runtime_access_denied",
    "access_denied",
    "permission_denied",
    "unauthorized",
    "forbidden",
    "ipc_access_denied",
    "pipe_access_denied",
})
_ORCA_STARTING_CODES: frozenset[str] = frozenset({
    "starting",
    "restarting",
    "runtime_starting",
    "runtime_restarting",
    "orca_starting",
    "orca_restarting",
    "initializing",
    "booting",
    "connecting",
    "warming_up",
})
_ORCA_TIMEOUT_CODES: frozenset[str] = frozenset({
    "timeout",
    "status_timeout",
    "runtime_timeout",
    "ipc_timeout",
})
_ORCA_NOT_RUNNING_CODES: frozenset[str] = frozenset({
    "not_running",
    "app_not_running",
    "orca_not_running",
    "stopped",
})
_ORCA_POSITIVE_READY_STATES: frozenset[str] = frozenset({
    "ready",
    "running",
    "ok",
    "online",
    "healthy",
    "active",
    "connected",
    "idle",
})
_ORCA_INVALID_CLI_CODES: frozenset[str] = frozenset({
    "invalid_argument",
    "unknown_command",
    "unsupported_command",
    "invalid_json",
    "schema_error",
    "protocol_mismatch",
})
_ORCA_HARD_UNREACHABLE_STATES: frozenset[str] = frozenset({
    "unreachable",
    "failed",
    "error",
    "crashed",
    "disconnected",
    "stopping",
    "shutting_down",
})


def _is_os_permission_denied(error: OSError) -> bool:
    if isinstance(error, PermissionError):
        return True
    if getattr(error, "errno", None) in (errno.EACCES, errno.EPERM):
        return True
    if getattr(error, "winerror", None) == 5:
        return True
    return False


def _classify_single_orca_status_attempt(
    orca_exe: Path,
    *,
    argv: list[str],
    run_env: Mapping[str, str],
    timeout_seconds: float,
    status_runner_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute one read-only `orca status --environment local --json` probe and classify readiness."""
    try:
        if status_runner_fn is not None:
            proc = status_runner_fn(orca_exe, argv, run_env, timeout_seconds)
        else:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout_seconds,
                env=dict(run_env),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except FileNotFoundError:
        return {
            "status": "executable_not_found",
            "readiness": "missing_cli",
            "raw_status": "executable_not_found",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": f"Orca CLI not found at '{orca_exe}'; install Orca or select a valid orca.exe path.",
        }
    except subprocess.TimeoutExpired:
        return {
            "status": "timeout",
            "readiness": "timeout",
            "raw_status": "timeout",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": True,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": (
                "Timed out querying 'orca status'; Orca may still be initializing under system load. "
                "Wait briefly for startup to finish, then retry discovery."
            ),
        }
    except OSError as error:
        if _is_os_permission_denied(error):
            return {
                "status": "runtime_access_denied",
                "readiness": "access_denied",
                "raw_status": "permission_denied",
                "running": False,
                "restarting": False,
                "reachable": False,
                "transient": False,
                "can_start_orca": False,
                "runtime_id": None,
                "app_version": None,
                "action": (
                    f"Permission denied running Orca CLI ({type(error).__name__}); run as the same standard "
                    "non-elevated Windows user and check file or sandbox permissions (do not auto-launch or elevate Orca)."
                ),
            }
        return {
            "status": "invocation_error",
            "readiness": "invalid_response",
            "raw_status": "invocation_error",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": f"Failed to run Orca CLI ({type(error).__name__}); verify the selected resources\\bin\\orca.exe binary.",
        }

    out_bytes = getattr(proc, "stdout", b"") or b""
    err_bytes = getattr(proc, "stderr", b"") or b""
    raw = (
        out_bytes.decode("utf-8-sig", errors="replace").strip()
        if isinstance(out_bytes, (bytes, bytearray))
        else str(out_bytes).strip()
    )
    raw_err = (
        err_bytes.decode("utf-8-sig", errors="replace").strip()
        if isinstance(err_bytes, (bytes, bytearray))
        else str(err_bytes).strip()
    )
    candidate_json = raw if raw else (raw_err if raw_err.startswith("{") else "")
    if not candidate_json:
        return {
            "status": "invalid_response",
            "readiness": "invalid_response",
            "raw_status": "empty_response",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": "Orca CLI returned empty status output; verify the selected executable is official resources\\bin\\orca.exe.",
        }
    try:
        reply = json.loads(candidate_json)
    except ValueError:
        return {
            "status": "invalid_response",
            "readiness": "invalid_response",
            "raw_status": "invalid_json",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": "Orca CLI returned non-JSON status output; verify the selected executable is official resources\\bin\\orca.exe.",
        }

    if not isinstance(reply, dict) or not isinstance(reply.get("ok"), bool):
        return {
            "status": "invalid_response",
            "readiness": "invalid_response",
            "raw_status": "malformed_reply",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": "Orca CLI returned an unexpected JSON envelope; verify official resources\\bin\\orca.exe is selected.",
        }

    if reply.get("ok") is False:
        raw_err = reply.get("error")
        if not isinstance(raw_err, dict) or not (
            str(raw_err.get("code") or "").strip() or str(raw_err.get("message") or "").strip()
        ):
            return {
                "status": "invalid_response",
                "readiness": "invalid_response",
                "raw_status": "malformed_error_envelope",
                "running": False,
                "restarting": False,
                "reachable": False,
                "transient": False,
                "can_start_orca": False,
                "runtime_id": None,
                "app_version": None,
                "action": "Orca CLI returned a malformed error envelope; verify official resources\\bin\\orca.exe is selected.",
            }
        err = raw_err
        raw_code = str(err.get("code") or "").strip()
        low_code = raw_code.lower()
        err_data = err.get("data") if isinstance(err.get("data"), dict) else {}

        if low_code in _ORCA_ACCESS_DENIED_CODES:
            status_code = raw_code or "runtime_access_denied"
            return {
                "status": status_code,
                "readiness": "access_denied",
                "raw_status": status_code,
                "running": False,
                "restarting": False,
                "reachable": False,
                "transient": False,
                "can_start_orca": False,
                "runtime_id": None,
                "app_version": None,
                "action": (
                    "Access to the local Orca runtime was denied; run Agent Bridge as the same standard "
                    "non-elevated Windows user that owns Orca and check sandbox or account permissions."
                ),
            }
        if low_code in _ORCA_INVALID_CLI_CODES:
            return {
                "status": "invalid_response",
                "readiness": "invalid_response",
                "raw_status": raw_code,
                "running": False,
                "restarting": False,
                "reachable": False,
                "transient": False,
                "can_start_orca": False,
                "runtime_id": None,
                "app_version": None,
                "action": "Orca CLI rejected the local status command; verify an up-to-date official resources\\bin\\orca.exe is selected.",
            }
        if low_code in _ORCA_TIMEOUT_CODES:
            return {
                "status": "timeout",
                "readiness": "timeout",
                "raw_status": raw_code or "timeout",
                "running": False,
                "restarting": False,
                "reachable": False,
                "transient": True,
                "can_start_orca": False,
                "runtime_id": None,
                "app_version": None,
                "action": "Timed out querying local Orca runtime status; wait briefly for startup and retry discovery.",
            }
        if low_code in _ORCA_STARTING_CODES or bool(err_data.get("restarting") or err_data.get("starting")):
            is_restarting = ("restart" in low_code) or bool(err_data.get("restarting"))
            return {
                "status": "starting",
                "readiness": "starting",
                "raw_status": raw_code or ("restarting" if is_restarting else "starting"),
                "running": True,
                "restarting": is_restarting,
                "reachable": False,
                "transient": True,
                "can_start_orca": False,
                "runtime_id": None,
                "app_version": None,
                "action": "Orca is currently starting or restarting; wait for startup to complete, then retry discovery.",
            }
        if low_code in _ORCA_NOT_RUNNING_CODES:
            if err_data.get("reachable") is True or err_data.get("running") is True:
                return {
                    "status": "invalid_response",
                    "readiness": "invalid_response",
                    "raw_status": "contradictory_error_envelope",
                    "running": False,
                    "restarting": False,
                    "reachable": False,
                    "transient": False,
                    "can_start_orca": False,
                    "runtime_id": None,
                    "app_version": None,
                    "action": "Orca CLI returned contradictory not_running error data; verify official resources\\bin\\orca.exe is selected.",
                }
            return {
                "status": "not_running",
                "readiness": "not_running",
                "raw_status": raw_code,
                "running": False,
                "restarting": False,
                "reachable": False,
                "transient": False,
                "can_start_orca": True,
                "runtime_id": None,
                "app_version": None,
                "action": "Orca is installed but not currently running for this Windows user. Start Orca before dispatching jobs.",
            }

        eff_code = raw_code or "orca_unavailable"
        is_transient_unavail = bool(raw_code) and (eff_code.lower() in _TRANSIENT_ORCA_UNREACHABLE_CODES)
        err_reports_running = err_data.get("running") is True
        err_reports_reachable = err_data.get("reachable") is True
        return {
            "status": eff_code,
            "readiness": "unreachable",
            "raw_status": eff_code,
            "running": err_reports_running,
            "restarting": False,
            "reachable": False,
            "transient": is_transient_unavail,
            "can_start_orca": bool(is_transient_unavail and not err_reports_running and not err_reports_reachable),
            "runtime_id": None,
            "app_version": None,
            "action": (
                f"Local Orca runtime is unreachable ({eff_code}); ensure Orca desktop is running for this Windows user, "
                "or reopen it if unresponsive, then retry discovery."
            ),
        }

    raw_res = reply.get("result")
    if not isinstance(raw_res, dict) or not raw_res:
        return {
            "status": "invalid_response",
            "readiness": "invalid_response",
            "raw_status": "malformed_status_result",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": "Orca CLI returned an empty or invalid status result; verify official resources\\bin\\orca.exe is selected.",
        }

    raw_app = raw_res.get("app")
    raw_rt = raw_res.get("runtime")
    if (raw_app is not None and not isinstance(raw_app, dict)) or not isinstance(raw_rt, dict) or not raw_rt:
        return {
            "status": "invalid_response",
            "readiness": "invalid_response",
            "raw_status": "malformed_status_result",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": "Orca CLI returned a malformed runtime status payload; verify official resources\\bin\\orca.exe is selected.",
        }

    app_info = raw_app if isinstance(raw_app, dict) else {}
    rt_info = raw_rt
    raw_rt_err = rt_info.get("error")
    if (
        ("reachable" in rt_info and not isinstance(rt_info.get("reachable"), bool))
        or ("running" in app_info and app_info.get("running") is not None and not isinstance(app_info.get("running"), bool))
        or ("restarting" in app_info and app_info.get("restarting") is not None and not isinstance(app_info.get("restarting"), bool))
        or ("restarting" in rt_info and rt_info.get("restarting") is not None and not isinstance(rt_info.get("restarting"), bool))
        or ("starting" in app_info and app_info.get("starting") is not None and not isinstance(app_info.get("starting"), bool))
        or ("starting" in rt_info and rt_info.get("starting") is not None and not isinstance(rt_info.get("starting"), bool))
        or ("state" in app_info and app_info.get("state") is not None and not isinstance(app_info.get("state"), str))
        or ("state" in rt_info and rt_info.get("state") is not None and not isinstance(rt_info.get("state"), str))
        or (
            raw_rt_err is not None
            and (
                isinstance(raw_rt_err, bool)
                or not isinstance(raw_rt_err, (str, dict))
                or (
                    isinstance(raw_rt_err, dict)
                    and raw_rt_err.get("code") is not None
                    and not isinstance(raw_rt_err.get("code"), str)
                )
            )
        )
    ):
        return {
            "status": "invalid_response",
            "readiness": "invalid_response",
            "raw_status": "malformed_status_fields",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": "Orca CLI returned invalid status field types; verify official resources\\bin\\orca.exe is selected.",
        }

    raw_rc = getattr(proc, "returncode", 0)
    nonzero_exit = isinstance(raw_rc, bool) or not isinstance(raw_rc, int) or raw_rc != 0

    runtime_id = rt_info.get("runtimeId") or (reply.get("_meta") if isinstance(reply.get("_meta"), dict) else {}).get("runtimeId")
    app_version = (
        rt_info.get("appVersion")
        if isinstance(rt_info.get("appVersion"), str)
        else (app_info.get("version") if isinstance(app_info.get("version"), str) else None)
    )
    rt_state = str(rt_info.get("state") or "").strip().lower()
    app_state = str(app_info.get("state") or "").strip().lower()
    rt_err = raw_rt_err
    rt_err_code = str((rt_err.get("code") if isinstance(rt_err, dict) else rt_err) or "").strip()
    low_rt_err = rt_err_code.lower()
    has_rt_error = bool(low_rt_err) or (isinstance(rt_err, dict) and bool(rt_err))

    has_bool_reachable = "reachable" in rt_info and isinstance(rt_info.get("reachable"), bool)
    known_runtime_states = (
        {"ready", "restarting"}
        | _ORCA_ACCESS_DENIED_CODES
        | _ORCA_TIMEOUT_CODES
        | _ORCA_STARTING_CODES
        | _ORCA_HARD_UNREACHABLE_STATES
        | _ORCA_NOT_RUNNING_CODES
    )
    if not has_bool_reachable and not low_rt_err and rt_state not in known_runtime_states:
        return {
            "status": "invalid_response",
            "readiness": "invalid_response",
            "raw_status": "malformed_status_result",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": None,
            "action": "Orca CLI status response omitted runtime reachability; verify official resources\\bin\\orca.exe is selected.",
        }

    explicit_reachable_true = has_bool_reachable and (rt_info.get("reachable") is True)
    explicit_reachable_false = has_bool_reachable and (rt_info.get("reachable") is False)
    raw_reachable = explicit_reachable_true or (not has_bool_reachable and rt_state == "ready")
    has_explicit_app_running = ("running" in app_info) and isinstance(app_info.get("running"), bool)
    app_running = bool(has_explicit_app_running and app_info.get("running") is True)
    explicit_app_stopped = bool(has_explicit_app_running and app_info.get("running") is False)
    explicit_state_not_running = (
        (rt_state in _ORCA_NOT_RUNNING_CODES)
        or (app_state in _ORCA_NOT_RUNNING_CODES)
        or (low_rt_err in _ORCA_NOT_RUNNING_CODES)
    )
    is_restarting = bool(
        app_info.get("restarting")
        or rt_info.get("restarting")
        or rt_state == "restarting"
        or app_state == "restarting"
    )
    is_starting_flag = is_restarting or bool(
        app_info.get("starting")
        or rt_info.get("starting")
        or rt_state in _ORCA_STARTING_CODES
        or app_state in _ORCA_STARTING_CODES
    )
    is_timeout = (
        (low_rt_err in _ORCA_TIMEOUT_CODES)
        or (rt_state in _ORCA_TIMEOUT_CODES)
        or (app_state in _ORCA_TIMEOUT_CODES)
    )

    if (
        low_rt_err in _ORCA_ACCESS_DENIED_CODES
        or rt_state in _ORCA_ACCESS_DENIED_CODES
        or app_state in _ORCA_ACCESS_DENIED_CODES
    ):
        status_code = rt_err_code if low_rt_err in _ORCA_ACCESS_DENIED_CODES else "runtime_access_denied"
        return {
            "status": status_code,
            "readiness": "access_denied",
            "raw_status": status_code,
            "running": app_running,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": runtime_id,
            "app_version": app_version,
            "action": (
                "Access to the local Orca runtime was denied; run Agent Bridge as the same standard "
                "non-elevated Windows user that owns Orca and check sandbox or account permissions."
            ),
        }

    if nonzero_exit:
        return {
            "status": "invalid_response",
            "readiness": "invalid_response",
            "raw_status": f"nonzero_exit_{raw_rc}",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": app_version,
            "action": (
                f"Orca CLI exited with non-zero code ({raw_rc}) despite returning ok=true; "
                "verify official resources\\bin\\orca.exe is selected."
            ),
        }

    if (
        (explicit_reachable_true and explicit_state_not_running)
        or (raw_reachable and explicit_app_stopped and not is_starting_flag)
        or (
            explicit_reachable_false
            and ((rt_state in _ORCA_POSITIVE_READY_STATES) or (app_state in _ORCA_POSITIVE_READY_STATES))
            and not is_starting_flag
            and not is_timeout
            and not has_rt_error
        )
        or (app_running and (app_state in _ORCA_NOT_RUNNING_CODES) and not is_starting_flag)
    ):
        return {
            "status": "invalid_response",
            "readiness": "invalid_response",
            "raw_status": "contradictory_status_fields",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": None,
            "app_version": app_version,
            "action": (
                "Orca CLI returned contradictory app/runtime readiness fields; "
                "verify official resources\\bin\\orca.exe is selected and retry discovery."
            ),
        }

    if is_timeout:
        return {
            "status": "timeout",
            "readiness": "timeout",
            "raw_status": rt_err_code or "timeout",
            "running": app_running,
            "restarting": is_restarting,
            "reachable": False,
            "transient": True,
            "can_start_orca": False,
            "runtime_id": runtime_id,
            "app_version": app_version,
            "action": "Timed out querying local Orca runtime status; wait briefly for startup and retry discovery.",
        }

    if is_starting_flag:
        return {
            "status": "starting",
            "readiness": "starting",
            "raw_status": "restarting" if is_restarting else (rt_state or "starting"),
            "running": bool(app_running or raw_reachable or is_starting_flag),
            "restarting": is_restarting,
            "reachable": False,
            "transient": True,
            "can_start_orca": False,
            "runtime_id": runtime_id,
            "app_version": app_version,
            "action": (
                "Orca desktop is starting or restarting and its local CLI runtime is not ready yet; "
                "wait a few seconds for initialization to complete, then retry discovery."
            ),
        }

    has_authoritative_stop = bool(explicit_app_stopped or (not app_running and explicit_state_not_running))
    if (
        rt_state in _ORCA_HARD_UNREACHABLE_STATES
        or app_state in _ORCA_HARD_UNREACHABLE_STATES
        or (has_rt_error and low_rt_err not in _ORCA_NOT_RUNNING_CODES)
    ):
        eff_unreach = rt_err_code or "runtime_unavailable"
        is_shutting_down = rt_state in {"stopping", "shutting_down"} or app_state in {"stopping", "shutting_down"}
        return {
            "status": eff_unreach,
            "readiness": "unreachable",
            "raw_status": eff_unreach,
            "running": app_running,
            "restarting": False,
            "reachable": False,
            "transient": (
                eff_unreach.lower() in _TRANSIENT_ORCA_UNREACHABLE_CODES
                or rt_state in _ORCA_HARD_UNREACHABLE_STATES
                or app_state in _ORCA_HARD_UNREACHABLE_STATES
            ),
            "can_start_orca": bool(has_authoritative_stop and not is_shutting_down),
            "runtime_id": runtime_id,
            "app_version": app_version,
            "action": (
                f"Local Orca runtime is unreachable ({eff_unreach}); ensure Orca is open for this Windows user "
                "or reopen it if unresponsive, then retry discovery."
            ),
        }

    if raw_reachable:
        return {
            "status": "ready",
            "readiness": "ready",
            "raw_status": "ready",
            "running": True,
            "restarting": False,
            "reachable": True,
            "transient": False,
            "can_start_orca": False,
            "runtime_id": runtime_id,
            "app_version": app_version,
            "action": None,
        }

    if app_running:
        return {
            "status": "starting",
            "readiness": "starting",
            "raw_status": rt_state or "starting",
            "running": True,
            "restarting": is_restarting,
            "reachable": False,
            "transient": True,
            "can_start_orca": False,
            "runtime_id": runtime_id,
            "app_version": app_version,
            "action": (
                "Orca desktop is starting or restarting and its local CLI runtime is not ready yet; "
                "wait a few seconds for initialization to complete, then retry discovery."
            ),
        }

    if has_authoritative_stop:
        return {
            "status": "not_running",
            "readiness": "not_running",
            "raw_status": "not_running",
            "running": False,
            "restarting": False,
            "reachable": False,
            "transient": False,
            "can_start_orca": True,
            "runtime_id": runtime_id,
            "app_version": app_version,
            "action": "Orca is installed but not currently running for this Windows user. Launch Orca before dispatching jobs.",
        }

    return {
        "status": "runtime_unavailable",
        "readiness": "unreachable",
        "raw_status": "runtime_unreachable",
        "running": False,
        "restarting": False,
        "reachable": False,
        "transient": True,
        "can_start_orca": False,
        "runtime_id": runtime_id,
        "app_version": app_version,
        "action": (
            "Local Orca runtime is unreachable and desktop process state was not confirmed; "
            "verify whether Orca is already open or unresponsive for this Windows user before retrying discovery."
        ),
    }


def _cancellable_backoff_sleep(
    delay_seconds: float,
    *,
    sleep_fn: Callable[[float], None],
    cancel_check: Callable[[], bool] | None,
) -> bool:
    """Sleep `delay_seconds` and return True if cancelled before completion."""
    if cancel_check is not None and cancel_check():
        return True
    if delay_seconds <= 0.0:
        return False
    if cancel_check is None or sleep_fn is not time.sleep:
        sleep_fn(delay_seconds)
        return bool(cancel_check is not None and cancel_check())
    remaining = delay_seconds
    while remaining > 0.0:
        if cancel_check():
            return True
        step = 0.1 if remaining > 0.1 else remaining
        sleep_fn(step)
        remaining -= step
    return bool(cancel_check())


def _probe_orca_runtime_status(
    orca_exe: Path | str,
    *,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float | None = None,
    retry_transient: bool = False,
    treat_not_running_as_transient: bool = False,
    deadline_seconds: float = ORCA_REDETECTION_DEADLINE_SECONDS,
    max_attempts: int = ORCA_REDETECTION_MAX_ATTEMPTS,
    backoff_seconds: Sequence[float] = ORCA_REDETECTION_BACKOFF_SECONDS,
    retry_timeout_seconds: float = ORCA_REDETECTION_RETRY_TIMEOUT_SECONDS,
    status_runner_fn: Callable[..., Any] | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Read-only probe of local Orca CLI readiness (`orca status --environment local --json`).

    - Normal calls (`retry_transient=False`, default) execute a single cheap probe with zero retries/sleeps.
    - Explicit startup/redetection calls (`retry_transient=True`) apply bounded retry/backoff strictly to
      transient read-only states (`starting`, `timeout`, transient `unreachable`), never retrying permission
      denials, invalid responses, missing CLI, or confirmed `not_running`, and never launching Orca.
    """
    exe_path = Path(orca_exe)
    base = env if env is not None else os.environ
    run_env = {k: v for k, v in base.items() if k not in _SCRUBBED_ORCA_PROBE_ENV_KEYS}
    argv = [str(exe_path), "status", "--environment", "local", "--json"]

    start_mono = float(monotonic_fn())
    single_mode = not bool(retry_transient)
    total_budget = max(0.5, float(deadline_seconds))
    deadline_mono = start_mono + total_budget
    attempt_cap = 1 if single_mode else max(1, int(max_attempts))
    backoff_seq = tuple(max(0.0, float(x)) for x in backoff_seconds) or (1.0,)

    last_result: dict[str, Any] | None = None
    attempts_made = 0
    exhausted = False
    cancelled = False

    for attempt in range(1, attempt_cap + 1):
        if attempt > 1 and cancel_check is not None and cancel_check():
            cancelled = True
            break

        now_mono = float(monotonic_fn())
        if single_mode:
            this_timeout = max(
                0.1,
                float(timeout_seconds) if timeout_seconds is not None else DEFAULT_ORCA_STATUS_TIMEOUT_SECONDS,
            )
        elif attempt == 1:
            initial_cap = (
                max(0.1, float(timeout_seconds))
                if timeout_seconds is not None
                else ORCA_REDETECTION_INITIAL_TIMEOUT_SECONDS
            )
            this_timeout = min(initial_cap, total_budget)
        else:
            remaining_for_probe = deadline_mono - now_mono
            if remaining_for_probe < ORCA_REDETECTION_MIN_ATTEMPT_BUDGET_SECONDS:
                exhausted = True
                break
            this_timeout = min(max(0.1, float(retry_timeout_seconds)), remaining_for_probe)

        attempts_made = attempt
        last_result = _classify_single_orca_status_attempt(
            exe_path,
            argv=argv,
            run_env=run_env,
            timeout_seconds=this_timeout,
            status_runner_fn=status_runner_fn,
        )

        is_retryable = bool(last_result.get("transient")) or (
            bool(treat_not_running_as_transient) and last_result.get("readiness") == "not_running"
        )
        if single_mode or not is_retryable:
            break

        if attempt >= attempt_cap:
            exhausted = True
            break

        now_after = float(monotonic_fn())
        remaining_after = deadline_mono - now_after
        delay = backoff_seq[min(attempt - 1, len(backoff_seq) - 1)]
        if remaining_after < delay + ORCA_REDETECTION_MIN_ATTEMPT_BUDGET_SECONDS:
            exhausted = True
            break

        if _cancellable_backoff_sleep(delay, sleep_fn=sleep_fn, cancel_check=cancel_check):
            cancelled = True
            break

    assert last_result is not None
    elapsed = round(max(0.0, float(monotonic_fn()) - start_mono), 4)
    return {
        **last_result,
        "attempts": attempts_made,
        "retried": attempts_made > 1,
        "elapsed_seconds": elapsed,
        "exhausted_deadline": bool(exhausted and not cancelled),
        "cancelled": cancelled,
    }


probe_orca_runtime_status = _probe_orca_runtime_status


def inspect_running_jobs_for_login_blocks(orders_db: Path) -> list[dict[str, Any]]:
    """Read-only scan of `orders.sqlite3` for running jobs waiting on interactive agent login."""
    if not orders_db.is_file() or _is_reparse_entry(orders_db) or orders_db.stat().st_size == 0:
        return []
    has_wal = Path(f"{orders_db}-wal").exists() or Path(f"{orders_db}-shm").exists()
    q = "mode=ro" if has_wal else "mode=ro&immutable=1"
    blocked: list[dict[str, Any]] = []
    with suppress(sqlite3.Error, OSError):
        with closing(sqlite3.connect(f"{orders_db.resolve().as_uri()}?{q}", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            tbl = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_job'").fetchone()
            if tbl is None:
                return []
            cols = {r["name"] for r in db.execute("PRAGMA table_info(real_job)")}
            if "launch_json" not in cols:
                return []
            rows = db.execute(
                "SELECT job_id, status, launch_json"
                + (", agent" if "agent" in cols else "")
                + (", target_display_name" if "target_display_name" in cols else "")
                + " FROM real_job WHERE status = 'running'"
            ).fetchall()
            for row in rows:
                raw = row["launch_json"]
                if not raw:
                    continue
                try:
                    launch = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(launch, dict):
                    continue
                reason = launch.get("blockedReason")
                if isinstance(reason, str) and reason.strip():
                    agent_name = (
                        (row["agent"] if "agent" in cols and row["agent"] else None)
                        or launch.get("agent")
                        or "unknown"
                    )
                    blocked.append({
                        "job_id": row["job_id"],
                        "agent": agent_name,
                        "project": row["target_display_name"] if "target_display_name" in cols else None,
                        "blocked_reason": reason.strip(),
                        "ready_by": launch.get("readyBy"),
                        "terminal": launch.get("terminal"),
                        "dispatch_id": launch.get("dispatchId"),
                        "interactive_login_required": True,
                        "action": (
                            f"Agent '{agent_name}' is waiting on an interactive prompt ({reason.strip()}). "
                            "Complete sign-in in Orca or the agent CLI as this Windows user; do not start a duplicate job."
                        ),
                    })
    return blocked


def diagnose_user_environment(
    *,
    config_path: Path | str | None = None,
    program_root: Path | None = None,
    state_dir_override: Path | str | None = None,
    projects_config_override: Path | str | None = None,
    explicit_orca_exe: Path | str | None = None,
    registry_hints: Mapping[str, Any] | None = None,
    probe_orca_runtime: bool = True,
    retry_transient_orca: bool = False,
    probe_projects: bool = True,
    probe_git_tools: bool = True,
    probe_quota_clis: bool = False,
    env: Mapping[str, str] | None = None,
    language: str | None = None,
    windows_languages: Sequence[str] | str | None = None,
    status_runner_fn: Callable[..., Any] | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Produce structured, secret-free, actionable onboarding diagnostics for CLI or Tray UI."""
    environ = env if env is not None else os.environ
    prog_root = (program_root or _RUNTIME_ROOT).resolve()
    prog_writable, _ = probe_directory_writable(prog_root, role="program directory")

    cfg: UserConfig | None = None
    cfg_error: str | None = None
    resolved_cfg_path: Path | None = None
    if config_path is not None and str(config_path).strip():
        try:
            resolved_cfg_path = validate_local_windows_path(config_path, role="user configuration path", env=environ)
            cfg = load_user_config_readonly(resolved_cfg_path, must_exist=False, env=environ)
        except UserConfigError as error:
            cfg_error = str(error)
    else:
        with suppress(UserConfigError):
            candidate = default_user_config_path(env=environ)
            resolved_cfg_path = candidate
            if candidate.exists():
                cfg = load_user_config_readonly(candidate, must_exist=False, env=environ)

    issues: list[dict[str, Any]] = []
    if cfg_error:
        issues.append({
            "severity": "error",
            "code": "invalid_user_config",
            "message": cfg_error,
            "action": "Fix or re-initialize user-config.json via user_config.py init.",
        })

    # State directory status
    if cfg is not None:
        state_dir = cfg.resolved_state_dir
        state_writable, state_err = probe_directory_writable(state_dir, role="state directory")
        state_outside_program = not (
            state_dir == prog_root or state_dir.is_relative_to(prog_root) or prog_root.is_relative_to(state_dir)
        )
    elif state_dir_override is not None and str(state_dir_override).strip():
        state_dir = Path(state_dir_override).resolve()
        state_writable, state_err = probe_directory_writable(state_dir, role="state directory")
        state_outside_program = not (
            state_dir == prog_root or state_dir.is_relative_to(prog_root) or prog_root.is_relative_to(state_dir)
        )
    else:
        state_dir = prog_root / ".state"
        state_writable, state_err = probe_directory_writable(state_dir, role="state directory")
        state_outside_program = False
        if not prog_writable:
            issues.append({
                "severity": "error",
                "code": "readonly_program_tree_needs_user_state",
                "message": f"Program directory '{prog_root}' is read-only and no per-user state_dir is configured.",
                "action": "Run init-user.ps1 or user_config.py init to create writable state under %LOCALAPPDATA%\\AgentBridge or an alternate writable drive.",
            })

    if cfg is not None and not state_writable:
        issues.append({
            "severity": "error",
            "code": "state_dir_not_writable",
            "message": state_err or f"Configured state_dir is not writable: {state_dir}",
            "action": "Choose a writable non-reparse local directory via user_config.py init --state-dir <dir>.",
        })

    # Credential status (never emits secret value)
    credential_diag: dict[str, Any]
    if cfg is not None and cfg.bearer_dpapi_path:
        dpapi_p = Path(cfg.bearer_dpapi_path)
        if not dpapi_p.exists():
            credential_diag = {"status": "missing", "path": str(dpapi_p), "valid_for_current_user": False}
            issues.append({
                "severity": "error",
                "code": "bearer_dpapi_missing",
                "message": f"Per-user credential file does not exist: {dpapi_p}",
                "action": "Run user_config.py ensure-token to generate a CurrentUser DPAPI bearer.dpapi.",
            })
        else:
            try:
                _ = read_bearer_dpapi_file(dpapi_p, env=environ)
                credential_diag = {"status": "ready", "path": str(dpapi_p), "valid_for_current_user": True}
            except CredentialProtectError as error:
                credential_diag = {
                    "status": error.code,
                    "path": str(dpapi_p),
                    "valid_for_current_user": False,
                    "error": str(error),
                }
                issues.append({
                    "severity": "error",
                    "code": error.code,
                    "message": str(error),
                    "action": "Run user_config.py ensure-token --rotate as this Windows user to create a per-user credential.",
                })
    else:
        has_env_tok = bool(BEARER_PATTERN.fullmatch(environ.get("ORCA_MCP_BEARER_TOKEN", "")))
        credential_diag = {
            "status": "env_only" if has_env_tok else "not_configured",
            "path": None,
            "valid_for_current_user": has_env_tok,
        }

    # Orca discovery + manual override + disappeared recovery status
    source_meta = official_orca_install_source(env=environ)
    orca_res = resolve_effective_orca_executable(
        cfg,
        explicit_orca_exe=explicit_orca_exe,
        env=environ,
        runtime_root=prog_root,
        registry_hints=registry_hints,
    )
    discovery = orca_res["discovery"]
    effective_orca: Path | None = Path(orca_res["effective_path"]) if orca_res["effective_path"] else None
    orca_mode: str = orca_res["selection_mode"]
    orca_path_status = orca_res["path_status"]
    if effective_orca is None:
        if orca_mode == "manual" or orca_path_status == "invalid_configured_path":
            issues.append({
                "severity": "error",
                "code": "configured_orca_exe_invalid",
                "message": orca_res["error"] or f"Configured Orca path is unavailable: {cfg.orca_exe if cfg else ''}",
                "action": (
                    f"Reinstall Orca from {source_meta['download_page_url']}, run 'user_config.py onboard-orca', "
                    "or update the path via 'user_config.py set-orca --path <valid-orca.exe>' / 'set-orca --auto'."
                ),
            })
        elif orca_path_status == "disappeared":
            issues.append({
                "severity": "error",
                "code": "orca_exe_not_found",
                "message": (
                    f"Previously discovered Orca executable disappeared from '{orca_res['configured_path']}' "
                    "and no local orca.exe was found."
                ),
                "action": (
                    f"Reinstall Orca from {source_meta['download_page_url']}, run 'user_config.py onboard-orca' "
                    "to retry discovery, or select its relocated path via 'user_config.py set-orca --path <path>'."
                ),
            })
        else:
            issues.append({
                "severity": "error",
                "code": "orca_exe_not_found",
                "message": "No local Orca CLI executable (orca.exe) was discovered automatically.",
                "action": (
                    f"Install Orca from {source_meta['download_page_url']} (or run 'AgentBridge.cmd' / "
                    "'init-user.ps1 -Guided' / 'user_config.py onboard-orca') or select its path manually via "
                    "'user_config.py set-orca --path <path>'."
                ),
            })

    orca_runtime_diag: dict[str, Any] = {
        "status": "not_probed",
        "readiness": "not_probed",
        "running": None,
        "reachable": None,
        "runtime_id": None,
    }
    if probe_orca_runtime and effective_orca is not None:
        orca_runtime_diag = _probe_orca_runtime_status(
            effective_orca,
            env=environ,
            retry_transient=retry_transient_orca,
            status_runner_fn=status_runner_fn,
            monotonic_fn=monotonic_fn,
            sleep_fn=sleep_fn,
        )
        if orca_runtime_diag["status"] != "ready":
            issues.append({
                "severity": "warning",
                "code": f"orca_runtime_{orca_runtime_diag['status']}",
                "readiness": orca_runtime_diag.get("readiness"),
                "message": orca_runtime_diag.get("action") or "Local Orca runtime is not reachable.",
                "action": orca_runtime_diag.get("action") or "Start Orca for this Windows user.",
            })

    # Projects / missing workspace / Git tool availability diagnostics
    eff_diag_lang = str(
        resolve_ui_language(
            language if language is not None else (cfg.ui_language if cfg is not None else None),
            windows_languages=windows_languages,
        )["effective"]
    )
    projects_diag: dict[str, Any] = {
        "projects_base": None,
        "default_project": None,
        "default_project_status": "unselected",
        "registered_count": None,
        "disappeared_projects": [],
        "tool_unavailable_projects": [],
        "can_start_before_picking_project": cfg.allow_unselected_project if cfg is not None else False,
    }
    proj_cfg_path = (
        Path(projects_config_override)
        if projects_config_override is not None and str(projects_config_override).strip()
        else (cfg.resolved_projects_config if cfg is not None else (state_dir / "fixed-text" / "projects-config.json"))
    )
    orca_projects_mod = _load_local_sibling("orca_projects")
    pcfg = None
    try:
        pcfg = orca_projects_mod.load_projects_config_readonly(proj_cfg_path, must_exist=False)
    except Exception as error:
        projects_diag["default_project_status"] = "invalid_config"
        issues.append({
            "severity": "error",
            "code": "invalid_projects_config",
            "message": str(error),
            "action": f"Repair or recreate '{proj_cfg_path}'.",
        })

    if pcfg is not None:
        projects_diag["projects_base"] = pcfg.projects_base
        if pcfg.default_project is not None:
            default_dict = pcfg.default_project.to_dict()
            projects_diag["default_project"] = default_dict
            disk_check = inspect_project_record_disk_readonly(
                default_dict,
                projects_base=pcfg.projects_base,
                program_root=prog_root,
                env=environ,
                probe_git_tools=probe_git_tools,
            )
            disk_avail = disk_check["availability"]
            projects_diag["default_project_status"] = disk_avail
            if disk_avail == "disappeared":
                issues.append({
                    "severity": "warning",
                    "code": "default_project_disappeared",
                    "project_id": default_dict.get("project_id"),
                    "display_name": default_dict.get("display_name"),
                    "path": default_dict.get("path"),
                    "message": (
                        f"Configured default project '{pcfg.default_project.display_name}' disappeared or moved "
                        f"from '{pcfg.default_project.path}' ({disk_check.get('disappeared_reason') or 'missing'})."
                    ),
                    "action": "Restore the folder, relocate it via 'orca_projects.py relocate', or select another default project.",
                })
            elif disk_avail == "tool_unavailable":
                unavail_reason = disk_check["unavailable_reason"]
                loc_guidance = format_git_tool_unavailable_guidance(
                    display_name=default_dict.get("display_name"),
                    path=default_dict.get("path"),
                    unavailable_reason=unavail_reason,
                    language=eff_diag_lang,
                )
                projects_diag["tool_unavailable_projects"].append({
                    "project_id": default_dict.get("project_id"),
                    "display_name": default_dict.get("display_name"),
                    "path": default_dict.get("path"),
                    "reason": unavail_reason,
                    "unavailable_prompt": disk_check["unavailable_prompt"],
                    "localized_guidance": loc_guidance,
                })
                issues.append({
                    "severity": "warning",
                    "code": "default_project_git_unavailable",
                    "project_id": default_dict.get("project_id"),
                    "display_name": default_dict.get("display_name"),
                    "path": default_dict.get("path"),
                    "unavailable_reason": unavail_reason,
                    "message": loc_guidance if language is not None else (disk_check["unavailable_prompt"] or loc_guidance),
                    "localized_message": loc_guidance,
                    "action": loc_guidance if language is not None else (disk_check["unavailable_action"] or loc_guidance),
                })

    if probe_projects and effective_orca is not None and orca_runtime_diag.get("reachable") is True:
        try:
            reg = orca_projects_mod.ProjectRegistry(
                effective_orca,
                config_path=proj_cfg_path,
                runtime_root=prog_root,
                config_root_guard=None,
                orca_env_overrides=dict(environ),
            )
            snap = reg.list_projects()
            proj_list = snap.get("projects") if isinstance(snap.get("projects"), list) else []
            projects_diag["registered_count"] = len(proj_list)
            snap_default_status = snap.get("default_project_status")
            if (
                pcfg is not None
                and pcfg.default_project is not None
                and snap_default_status in ("available", "disappeared", "tool_unavailable")
                and projects_diag["default_project_status"] != "invalid_config"
            ):
                if snap_default_status == "disappeared" or projects_diag["default_project_status"] == "available":
                    projects_diag["default_project_status"] = snap_default_status
            disappeared = [
                {
                    "project_id": p.get("project_id"),
                    "display_name": p.get("display_name"),
                    "path": p.get("path"),
                    "reason": p.get("disappeared_reason"),
                    "relocation_prompt": p.get("relocation_prompt"),
                }
                for p in proj_list
                if isinstance(p, dict) and p.get("availability") == "disappeared"
            ]
            projects_diag["disappeared_projects"] = disappeared
            for dp in disappeared:
                issues.append({
                    "severity": "warning",
                    "code": "registered_project_disappeared",
                    "message": dp["relocation_prompt"] or f"Registered project '{dp['display_name']}' disappeared.",
                    "action": "Restore the directory or run 'orca_projects.py relocate' to update its location.",
                })
            emitted_git_pids = {
                str(i.get("project_id") or "")
                for i in issues
                if i.get("code") in ("default_project_git_unavailable", "registered_project_git_unavailable")
            }
            existing_tu_pids = {
                str(item.get("project_id") or "")
                for item in projects_diag["tool_unavailable_projects"]
            }
            for p in proj_list:
                if not isinstance(p, dict) or p.get("availability") != "tool_unavailable":
                    continue
                pid = str(p.get("project_id") or "")
                unavail_reason = str(p.get("unavailable_reason") or "git_not_found")
                loc_guidance = format_git_tool_unavailable_guidance(
                    display_name=p.get("display_name"),
                    path=p.get("path"),
                    unavailable_reason=unavail_reason,
                    language=eff_diag_lang,
                )
                if pid not in existing_tu_pids:
                    projects_diag["tool_unavailable_projects"].append({
                        "project_id": p.get("project_id"),
                        "display_name": p.get("display_name"),
                        "path": p.get("path"),
                        "reason": unavail_reason,
                        "unavailable_prompt": p.get("unavailable_prompt"),
                        "localized_guidance": loc_guidance,
                    })
                    existing_tu_pids.add(pid)
                if pid not in emitted_git_pids:
                    issues.append({
                        "severity": "warning",
                        "code": "registered_project_git_unavailable",
                        "project_id": p.get("project_id"),
                        "display_name": p.get("display_name"),
                        "path": p.get("path"),
                        "unavailable_reason": unavail_reason,
                        "message": loc_guidance if language is not None else (p.get("unavailable_prompt") or loc_guidance),
                        "localized_message": loc_guidance,
                        "action": loc_guidance,
                    })
                    emitted_git_pids.add(pid)
        except Exception as error:
            projects_diag["orca_list_error"] = str(error)

    # Interactive agent login diagnostics (running orders blocked on agent-interactive-prompt)
    orders_db_path = (cfg.resolved_orders_dir if cfg is not None else (state_dir / "fixed-text")) / "orders.sqlite3"
    login_blocked_jobs = inspect_running_jobs_for_login_blocks(orders_db_path)
    for bj in login_blocked_jobs:
        issues.append({
            "severity": "warning",
            "code": "agent_waiting_for_interactive_login",
            "message": f"Running job '{bj['job_id']}' ({bj['agent']}) is blocked on '{bj['blocked_reason']}'.",
            "action": bj["action"],
            "job_id": bj["job_id"],
            "agent": bj["agent"],
        })

    agent_cli_diag: dict[str, Any] | None = None
    if probe_quota_clis:
        with suppress(Exception):
            quota_mod = _load_local_sibling("quota_status")
            qs = quota_mod.QuotaStatus()
            agent_cli_diag = qs.collect(cfg.connector_project if cfg is not None else DEFAULT_CONNECTOR_PROJECT)

    # Detect existing in-tree legacy state for optional non-destructive migration hint
    legacy_orders = prog_root / ".state" / "fixed-text" / "orders.sqlite3"
    legacy_detected = legacy_orders.is_file() and state_outside_program

    overall_ready = not any(i["severity"] == "error" for i in issues)
    return {
        "ok": True,
        "ready_to_start": overall_ready,
        "windows_user": environ.get("USERNAME") or "",
        "program_root": str(prog_root),
        "program_root_writable": prog_writable,
        "user_config_path": str(resolved_cfg_path) if resolved_cfg_path is not None else None,
        "user_config_loaded": cfg is not None,
        "state_dir": str(state_dir),
        "state_dir_writable": state_writable,
        "state_outside_program_tree": state_outside_program,
        "credential": credential_diag,
        "orca": {
            "selection_mode": orca_mode,
            "configured_path": cfg.orca_exe if cfg is not None else None,
            "effective_path": str(effective_orca) if effective_orca is not None else None,
            "path_status": orca_path_status,
            "recovered_new_auto_path": bool(orca_res["recovered_new_auto_path"]),
            "official_source": source_meta,
            "discovery": discovery,
            "runtime": orca_runtime_diag,
        },
        "projects": projects_diag,
        "interactive_agent_login": {
            "waiting_jobs": login_blocked_jobs,
            "waiting_count": len(login_blocked_jobs),
            "cli_probe": agent_cli_diag,
        },
        "legacy_in_tree_state_detected": legacy_detected,
        "issues": issues,
    }


# ---------------------------------------------------------------------------
# Machine-readable CLI JSON output (code-page independent)
# ---------------------------------------------------------------------------


def _stream_is_utf8_console(stream: Any) -> bool:
    try:
        if not stream.isatty():
            return False
    except (AttributeError, OSError, ValueError):
        return False
    enc = getattr(stream, "encoding", None)
    if not enc:
        return False
    try:
        return codecs.lookup(enc).name == "utf-8"
    except LookupError:
        return False


def write_cli_json(payload: Any, *, stream: Any | None = None, indent: int | None = 2) -> None:
    """Write one JSON document for a CLI receipt without depending on the Windows ANSI/OEM code page.

    An interactive UTF-8 console (Python writes it via WriteConsoleW) gets readable Unicode. Every other
    stream (a redirected file or pipe using cp950, cp932, cp1252, or UTF-8 when the reader may decode with
    another code page) gets ASCII-only JSON with standard `\\uXXXX` escapes, which any JSON parser decodes
    back to the exact original text. Keys, IDs, and values are unchanged; only the transport encoding differs.
    """
    out = stream if stream is not None else sys.stdout
    if out is None:
        return
    text = json.dumps(payload, indent=indent, ensure_ascii=not _stream_is_utf8_console(out))
    out.write(text + "\n")
    with suppress(AttributeError, OSError, ValueError):
        out.flush()


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _cli_main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv:
        if raw_argv[0] == "check-server-prereqs":
            return check_server_runtime_prereqs(raw_argv[1:] or SERVER_REQUIRED_MODULES)
        if raw_argv[0] == "launch-server":
            return launch_user_server_cli(raw_argv[1:])

    parser = argparse.ArgumentParser(
        description="Manage per-user Agent Bridge startup config, external state, DPAPI credentials, Orca discovery, migration, and diagnostics."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize per-user config, writable state dir, DPAPI secret, Orca path, and launcher.")
    p_init.add_argument("--user-root", help="Per-user root directory (defaults to %%LOCALAPPDATA%%\\AgentBridge).")
    p_init.add_argument("--state-dir", help="Optional custom writable state directory (defaults to <user-root>\\state).")
    p_init.add_argument("--config", help="Optional explicit path for user-config.json.")
    p_init.add_argument("--orca-exe", help="Optional manual path to orca.exe (omit to auto-discover).")
    p_init.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Loopback MCP port (preserves existing setting on repeat init; first-run default: {DEFAULT_USER_PORT}).",
    )
    p_init.add_argument(
        "--project",
        default=None,
        help=f"Connector project slug (preserves existing setting on repeat init; first-run default: {DEFAULT_CONNECTOR_PROJECT}).",
    )
    p_init.add_argument("--python-exe", help="Optional Python interpreter path to embed in generated start-user.ps1.")
    p_init.add_argument(
        "--ui-language",
        choices=list(UI_LANGUAGE_SETTING_VALUES),
        default=None,
        help="Optional per-user UI language ('auto', 'en', 'zh-TW', 'ja', 'es'; preserves existing value when omitted).",
    )
    p_init.add_argument("--rotate-token", action="store_true")

    p_disc = sub.add_parser("discover-orca", help="Discover local orca.exe installations safely.")
    p_disc.add_argument("--workspace", help="Optional workspace path to exclude from PATH probing.")

    p_orca = sub.add_parser("set-orca", help="Switch Orca CLI between manual path selection and auto-discovery.")
    p_orca.add_argument("--config", required=True, help="Path to user-config.json.")
    grp = p_orca.add_mutually_exclusive_group(required=True)
    grp.add_argument("--path", help="Manual absolute local Windows path to orca.exe.")
    grp.add_argument("--auto", action="store_true", help="Reset to automatic Orca discovery.")

    p_tok = sub.add_parser("ensure-token", help="Create or rotate a per-user CurrentUser DPAPI bearer.dpapi file.")
    p_tok.add_argument("--config", required=True, help="Path to user-config.json.")
    p_tok.add_argument("--rotate", action="store_true", help="Replace existing bearer.dpapi with a newly generated token.")

    p_mig = sub.add_parser("migrate-state", help="Copy-only non-destructive migration from an existing install into per-user state_dir.")
    p_mig.add_argument("--from-state-dir", required=True, help="Existing source .state or fixed-text directory (read-only).")
    p_mig.add_argument("--config", required=True, help="Target per-user user-config.json.")
    p_mig.add_argument("--from-mock-db", help="Optional existing mock jobs.sqlite3 to copy into target state_dir.")

    p_doc = sub.add_parser("doctor", help="Run actionable onboarding diagnostics (read-only, secret-free).")
    p_doc.add_argument("--config", help="Optional path to user-config.json (defaults to %%LOCALAPPDATA%%\\AgentBridge\\user-config.json).")
    p_doc.add_argument("--no-runtime-probe", action="store_true", help="Skip calling 'orca status' and 'orca repo/project list'.")
    p_doc.add_argument("--probe-clis", action="store_true", help="Also run read-only quota_status CLI check.")

    p_deliv = sub.add_parser("set-delivery", help="Enable or disable Mammouth origin-chat delivery in user-config.json.")
    p_deliv.add_argument("--config", required=True, help="Path to user-config.json.")
    deliv_grp = p_deliv.add_mutually_exclusive_group(required=True)
    deliv_grp.add_argument("--enable", action="store_true", help="Enable Mammouth origin-chat automatic delivery.")
    deliv_grp.add_argument("--disable", action="store_true", help="Disable Mammouth origin-chat automatic delivery (pull-only).")
    p_deliv.add_argument("--chat", action="append", default=None, help="Canonical Mammouth chat URL (repeatable, 1..10).")
    p_deliv.add_argument("--connector", default=None, help="Optional Mammouth connector label (default: 'Agent Bridge').")
    p_deliv.add_argument("--require-deps", action="store_true", help="Fail if Playwright or delivery modules are missing.")

    p_onb = sub.add_parser(
        "onboard-orca",
        help="Consent-driven guided Windows Orca setup, official source link/installer, manual path, and immediate re-detection.",
    )
    p_onb.add_argument("--config", help="Optional path to user-config.json (defaults to %%LOCALAPPDATA%%\\AgentBridge\\user-config.json).")
    onb_mode = p_onb.add_mutually_exclusive_group()
    onb_mode.add_argument("--gui", action="store_true", help="Open the Guided Orca Setup window explicitly.")
    onb_mode.add_argument("--console", action="store_true", help="Run interactive console menu instead of GUI.")
    onb_mode.add_argument("--status-only", action="store_true", help="Inspect Orca onboarding status and official source without prompting.")
    p_onb.add_argument("--no-runtime-probe", action="store_true", help="Skip querying 'orca status' after discovery.")

    p_copy_tok = sub.add_parser(
        "copy-token",
        help="Decrypt CurrentUser bearer.dpapi in-memory and copy to Windows Clipboard without printing any secret.",
    )
    p_copy_tok.add_argument("--config", required=True, help="Path to user-config.json.")

    p_lang = sub.add_parser(
        "set-language",
        help="Set the per-user UI language in user-config.json ('auto', 'en', 'zh-TW', 'ja', 'es').",
    )
    p_lang.add_argument("--config", required=True, help="Path to user-config.json.")
    p_lang.add_argument(
        "--language",
        required=True,
        choices=list(UI_LANGUAGE_SETTING_VALUES),
        help="UI language setting ('auto' follows Windows language with English fallback).",
    )

    args = parser.parse_args(argv)
    exit_code = 0
    try:
        if args.command == "init":
            out = initialize_user_setup(
                user_root=args.user_root,
                state_dir=args.state_dir,
                config_path=args.config,
                orca_exe=args.orca_exe,
                port=args.port,
                connector_project=args.project,
                ui_language=args.ui_language,
                rotate_token=args.rotate_token,
                python_exe=Path(args.python_exe) if args.python_exe else None,
            )
        elif args.command == "discover-orca":
            out = {
                "ok": True,
                **discover_orca_executables(
                    runtime_root=_RUNTIME_ROOT,
                    workspace=Path(args.workspace) if args.workspace else None,
                ),
            }
        elif args.command == "set-orca":
            out = update_orca_selection(args.config, manual_path=args.path, auto=args.auto)
        elif args.command == "ensure-token":
            cfg = load_user_config_readonly(args.config, must_exist=True)
            assert cfg is not None
            dpapi_p = Path(cfg.bearer_dpapi_path) if cfg.bearer_dpapi_path else (Path(args.config).resolve().parent / "secrets" / "bearer.dpapi")
            receipt = write_bearer_dpapi_file(dpapi_p, overwrite=args.rotate)
            if cfg.bearer_dpapi_path != str(dpapi_p):
                updated = UserConfig(**{**cfg.to_dict(), "bearer_dpapi_path": str(dpapi_p)})
                save_user_config_atomic(args.config, updated)
            out = {"ok": True, "credential": receipt}
        elif args.command == "migrate-state":
            out = migrate_existing_state(
                source_state_dir=args.from_state_dir,
                target_user_config_path=args.config,
                source_mock_db=args.from_mock_db,
            )
        elif args.command == "doctor":
            out = diagnose_user_environment(
                config_path=args.config,
                probe_orca_runtime=not args.no_runtime_probe,
                probe_projects=not args.no_runtime_probe,
                probe_quota_clis=args.probe_clis,
            )
        elif args.command == "set-delivery":
            out = update_delivery_settings(
                args.config,
                enabled=bool(args.enable),
                chats=args.chat,
                connector=args.connector,
                require_runtime_deps=args.require_deps,
            )
        elif args.command == "onboard-orca":
            selected_mode: Literal["auto", "gui", "console", "status_only"] = (
                "status_only"
                if args.status_only
                else ("gui" if args.gui else ("console" if args.console else "auto"))
            )
            out = run_orca_onboarding(
                config_path=args.config,
                mode=selected_mode,
                probe_runtime=not args.no_runtime_probe,
            )
            if not out.get("ok"):
                exit_code = 2
        elif args.command == "copy-token":
            out = copy_bearer_token_to_clipboard(args.config)
        elif args.command == "set-language":
            out = update_ui_language(args.config, args.language)
        else:
            raise UserConfigError(f"Unsupported command: {args.command}")
        write_cli_json(out)
        return exit_code
    except UserConfigError as error:
        write_cli_json(error.to_dict())
        return 2
    except OSError as error:
        fs_err = UserConfigError(
            f"Local filesystem error ({type(error).__name__}): {error}",
            code="local_filesystem_error",
            details={"os_error_type": type(error).__name__},
        )
        write_cli_json(fs_err.to_dict())
        return 2


if __name__ == "__main__":
    sys.exit(_cli_main())
