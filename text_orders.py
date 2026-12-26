"""Text work orders on the fixed connector with per-order Orca workspace pinning and conversation-local routing."""
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, StrictBool

from orca_projects import (
    ORCA_GIT_ACTION,
    orca_missing_git,
    GitUnavailableError,
    ProjectOperationError,
    ProjectRegistry,
    canonical_windows_path_key,
    load_projects_config_readonly,
    match_project_by_pinned_identity,
    resolve_git_executable,
    resolve_registered_project_from_snapshot,
    validate_branch_name,
    validate_mcp_project_selector,
)
from server import JOB_ID_PATTERN, KEY_PATTERN


log = logging.getLogger(__name__)
LaunchOption = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9@][A-Za-z0-9@._:/+-]*$")]
CONVERSATION_ID_PATTERN = r"^conv_[0-9a-f]{32}$"
# Agent IDs are whatever the installed Orca reports (`orca agent installed`); Bridge keeps no agent list.
AGENT_ID_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"
AGENT_ID_RE = re.compile(AGENT_ID_PATTERN)
AgentId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=64,
        pattern=AGENT_ID_PATTERN,
        description="Orca agent id as returned by list_orca_agents (for example claude, codex, antigravity, hermes).",
    ),
]
AGENT_INSTALLED_TIMEOUT_SECONDS = 30
AGENT_MODELS_TIMEOUT_SECONDS = 90
AGENT_MODELS_CACHE_SECONDS = 120.0
ORCA_VERSION_CACHE_SECONDS = 300.0
CONVERSATION_ID_RE = re.compile(CONVERSATION_ID_PATTERN)
DELIVERY_MODE_PULL = "pull"
DELIVERY_MODE_MAMMOUTH = "mammouth_origin_chat"
DeliveryMode = Literal["pull", "mammouth_origin_chat"]
VALID_DELIVERY_MODES = frozenset({DELIVERY_MODE_PULL, DELIVERY_MODE_MAMMOUTH})

SQLITE_HEADER = b"SQLite format 3\x00"
REQUIRED_REAL_JOB_COLUMNS = frozenset({"job_id", "project", "request_key", "body", "status", "result_json"})
ROUTING_MIGRATION_COLUMNS = frozenset(
    {
        "orca_project_id",
        "orca_repo_id",
        "orca_setup_id",
        "orca_workspace_id",
        "orca_workspace_identity_key",
        "target_workspace_selector",
        "target_workspace_path",
        "target_display_name",
        "target_mcp_slug",
        "target_kind",
        "routing_source",
        "conversation_id",
        "legacy_workspace_status",
    }
)
WORKTREE_MIGRATION_COLUMNS = frozenset(
    {
        "isolation_mode",
        "target_branch",
        "base_branch",
        "base_commit",
        "work_branch",
        "child_workspace_id",
        "child_workspace_identity_key",
        "child_workspace_selector",
        "child_workspace_path",
        "review_status",
        "review_revision",
        "approved_revision",
    }
)
# Durable child-workspace verification, merge and cleanup evidence for isolated jobs (JSON object).
WORKTREE_DETAIL_COLUMNS = frozenset({"worktree_detail_json"})
OPTIONAL_REAL_JOB_COLUMNS = (
    frozenset({"origin_proof", "launch_json", "agent", "model", "effort", "delivery_mode"})
    | ROUTING_MIGRATION_COLUMNS
    | WORKTREE_MIGRATION_COLUMNS
    | WORKTREE_DETAIL_COLUMNS
)
ALLOWED_REAL_JOB_COLUMNS = REQUIRED_REAL_JOB_COLUMNS | OPTIONAL_REAL_JOB_COLUMNS
AGENT_MIGRATION_COLUMNS = frozenset({"agent", "model", "effort"})
LEGACY_REAL_SERVER_COLUMNS = frozenset(
    {"singleton", "nonce", "idempotency_key", "created_at", "started_at", "finished_at"}
)
VALID_LEGACY_WORKSPACE_STATUSES = frozenset(
    {
        "verified_receipt",
        "verified_confirmed",
        "ambiguous_hold",
        "legacy_terminal_unverified",
        "unverified_running",
        "cancelled_legacy",
    }
)
VALID_TARGET_KINDS = frozenset({"git", "folder"})
CONVERSATION_DEFAULTS_REQUIRED_COLUMNS = frozenset(
    {
        "conversation_id",
        "orca_project_id",
        "orca_repo_id",
        "orca_setup_id",
        "orca_workspace_id",
        "orca_workspace_identity_key",
        "target_workspace_selector",
        "target_workspace_path",
        "target_display_name",
        "target_mcp_slug",
        "target_kind",
        "created_at",
        "updated_at",
    }
)
ALLOWED_ORDERS_TABLES = frozenset(
    {
        "real_job",
        "continuation_attempts",
        "chat_binding",
        "completion_notifications",
        "notification_outcomes",
        "conversation_defaults",
        "worktree_review_actions",
        "review_notifications",
    }
)
WORKTREE_REVIEW_ACTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS worktree_review_actions (
    project TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    job_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('approve', 'discard', 'refresh', 'cleanup')),
    expected_revision TEXT NOT NULL,
    state TEXT NOT NULL,
    response_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    plan_json TEXT,
    PRIMARY KEY (project, idempotency_key)
)
"""
WORKTREE_REVIEW_ACTION_COLUMNS = (
    "project", "idempotency_key", "job_id", "action", "expected_revision",
    "state", "response_json", "created_at", "updated_at",
)
# Transient review states held only while the per-job lease is owned; a crash leaves them for recovery.
REVIEW_TRANSIENT_STATES = frozenset({"approving", "refreshing", "discarding"})
# States in which no new review side effect may start until a human inspects the job.
REVIEW_BLOCKED_STATES = frozenset(
    {"merged", "discarded", "revision_in_flight", "revision_unknown", "active",
     "approval_unknown", "discard_partial", "discard_unknown"}
) | REVIEW_TRANSIENT_STATES
ORCA_NOT_FOUND_CODES = frozenset({"selector_not_found", "worktree_not_found", "workspace_not_found"})
JOB_LEASE_WAIT_SECONDS = 2.0
REVIEW_LEASE_WAIT_SECONDS = 2.0
BRIDGE_GIT_IDENTITY = ("-c", "user.name=Agent Bridge", "-c", "user.email=agent-bridge@localhost", "-c", "commit.gpgsign=false")
VALID_ISOLATION_MODES = frozenset({"shared", "worktree"})
CONVERSATION_DEFAULTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_defaults (
    conversation_id TEXT PRIMARY KEY,
    orca_project_id TEXT,
    orca_repo_id TEXT,
    orca_setup_id TEXT,
    orca_workspace_id TEXT,
    orca_workspace_identity_key TEXT,
    target_workspace_selector TEXT,
    target_workspace_path TEXT,
    target_display_name TEXT,
    target_mcp_slug TEXT,
    target_kind TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
)
"""


def _normalize_workspace_id(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("\\", "/").strip().lower()


def _normalize_selector(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("\\", "/").strip().lower()


def reject_unexpected_arguments(ctx: Context | None, allowed: frozenset[str]) -> None:
    """Reject unknown MCP tool arguments (preventing silent dropping of client-supplied workspace/path args)."""
    if ctx is None:
        return
    req_ctx = getattr(ctx, "request_context", None)
    params = getattr(req_ctx, "params", None) if req_ctx is not None else None
    if not isinstance(params, dict):
        return
    arguments = params.get("arguments")
    if isinstance(arguments, dict):
        extra = set(arguments) - allowed
        if extra:
            names = ", ".join(sorted(extra))
            raise ToolError(
                f"Unsupported argument(s): {names}. Client-supplied workspace or filesystem path overrides are not accepted."
            )


def target_summary_from_row(row) -> dict | None:
    """Build the public redacted Orca project/workspace identity summary pinned on an order row."""
    if row is None:
        return None
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    if "target_workspace_selector" not in keys:
        return None
    if not any(
        row[k] is not None
        for k in ("orca_project_id", "orca_repo_id", "orca_workspace_id", "target_workspace_selector")
    ):
        return None
    return {
        "project_id": row["orca_project_id"],
        "repo_id": row["orca_repo_id"],
        "setup_id": row["orca_setup_id"],
        "workspace_id": row["orca_workspace_id"],
        "workspace_identity_key": row["orca_workspace_identity_key"],
        "workspace_selector": row["target_workspace_selector"],
        "display_name": row["target_display_name"],
        "mcp_project_slug": row["target_mcp_slug"],
        "kind": row["target_kind"],
    }


def agent_selection_from_row(row) -> dict:
    """What the order asked for, plus Orca's launch receipt check when the worker started. Read from the row only,
    so historical jobs stay readable after their agent is removed from Orca."""
    keys = set(row.keys())
    agent = row["agent"] if "agent" in keys else None
    model = row["model"] if "model" in keys else None
    effort = row["effort"] if "effort" in keys else None
    summary: dict[str, object] = {
        "agent": agent,
        "model": model,
        "effort": effort,
        "model_source": "explicit" if model else "agent_default",
    }
    launch = None
    if "launch_json" in keys and row["launch_json"]:
        try:
            launch = json.loads(row["launch_json"])
        except ValueError:
            launch = None
    if isinstance(launch, dict):
        verification = launch.get("bridge_launch_verification")
        if isinstance(verification, dict):
            summary["launch_receipt"] = verification
        else:
            summary["launch_receipt"] = {
                "status": "not_recorded",
                "reported_by_orca": {
                    k: launch.get(k) if isinstance(launch.get(k), str) else None for k in ("agent", "model", "effort")
                },
            }
    else:
        summary["launch_receipt"] = {"status": "not_launched"}
    return summary


def isolation_summary_from_row(row) -> dict:
    """Return durable isolated-job identity without accepting client-supplied paths."""
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    mode = row["isolation_mode"] if "isolation_mode" in keys else "shared"
    result = {
        "isolation_mode": mode or "shared",
        "review_status": row["review_status"] if "review_status" in keys else None,
        "review_revision": row["review_revision"] if "review_revision" in keys else None,
        "approved_revision": row["approved_revision"] if "approved_revision" in keys else None,
    }
    if mode == "worktree":
        result.update(
            {
                "target_branch": row["target_branch"],
                "base_branch": row["base_branch"],
                "base_commit": row["base_commit"],
                "work_branch": row["work_branch"],
                "child_workspace_id": row["child_workspace_id"],
                "child_workspace_identity_key": row["child_workspace_identity_key"],
                "child_workspace_selector": row["child_workspace_selector"],
                "child_workspace_path": row["child_workspace_path"],
            }
        )
        detail = worktree_detail_from_row(row)
        if detail:
            for name in ("child_state", "child_reason", "child_action", "merged_commit", "last_refresh"):
                if detail.get(name) is not None:
                    result[name] = detail[name]
    return result


def worktree_detail_from_row(row) -> dict:
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    if "worktree_detail_json" not in keys or not row["worktree_detail_json"]:
        return {}
    try:
        parsed = json.loads(row["worktree_detail_json"])
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _public_project_entry(entry: dict) -> dict:
    """Return the safe public project metadata exposed by list_orca_projects and select_conversation_project."""
    out = {
        "project_id": entry.get("project_id"),
        "repo_id": entry.get("repo_id"),
        "setup_id": entry.get("setup_id"),
        "workspace_id": entry.get("workspace_id"),
        "workspace_identity_key": entry.get("workspace_identity_key"),
        "workspace_selector": entry.get("workspace_selector"),
        "display_name": entry.get("display_name"),
        "mcp_project_slug": entry.get("mcp_project_slug"),
        "kind": entry.get("kind"),
        "availability": entry.get("availability"),
        "needs_relocation": entry.get("needs_relocation"),
        "relocation_prompt": entry.get("relocation_prompt"),
        "is_configured_default": entry.get("is_configured_default"),
    }
    if entry.get("availability") == "tool_unavailable" or entry.get("unavailable_reason") is not None:
        out["unavailable_reason"] = entry.get("unavailable_reason")
        out["unavailable_prompt"] = entry.get("unavailable_prompt")
    return out


def _parse_receipt_workspace(launch_workspace: str) -> dict[str, str | None]:
    """Extract durable Orca workspace/repo metadata from a verified launch receipt's `workspace` field."""
    ws = launch_workspace.strip()
    orca_repo_id: str | None = None
    orca_project_id: str | None = None
    target_path: str | None = None
    target_selector: str | None = None
    display_name: str | None = None

    if "::" in ws:
        repo_part, path_part = ws.split("::", 1)
        if repo_part.strip():
            orca_repo_id = repo_part.strip()
            orca_project_id = f"repo:{orca_repo_id}"
        cleaned_path = path_part.strip()
        if cleaned_path and re.match(r"^[A-Za-z]:[/\\]", cleaned_path):
            win_path = Path(cleaned_path.replace("/", "\\"))
            target_path = str(win_path)
            target_selector = f"id:{ws}"
            display_name = win_path.name or None
    elif re.match(r"^[A-Za-z]:[/\\]", ws):
        win_path = Path(ws.replace("/", "\\"))
        target_path = str(win_path)
        target_selector = "path:" + win_path.as_posix()
        display_name = win_path.name or None

    return {
        "orca_project_id": orca_project_id,
        "orca_repo_id": orca_repo_id,
        "orca_workspace_id": ws,
        "target_workspace_selector": target_selector,
        "target_workspace_path": target_path,
        "target_display_name": display_name,
    }


class LaunchRefused(Exception):
    """Orca rejected the requested worker launch options."""


class IncompatibleOrdersDatabaseError(ValueError):
    """Existing SQLite database is incompatible with fixed-text orders.sqlite3."""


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


def validate_orders_database_readonly(
    database: Path,
    *,
    root: Path | None = None,
    allowed_roots: tuple[Path, ...] | list[Path] | None = None,
) -> None:
    """Validate an existing orders.sqlite3 schema read-only before any directory or DB mutation."""
    if _path_reparse_segment(database) is not None:
        raise IncompatibleOrdersDatabaseError(
            "Orders state path traverses a symlink or reparse point."
        )
    if allowed_roots is not None:
        resolved_allowed = [Path(r).resolve(strict=False) for r in allowed_roots]
        candidate = database if database.is_absolute() else resolved_allowed[0] / database
        matched_root = next((r for r in resolved_allowed if candidate.is_relative_to(r)), None)
        if matched_root is None:
            raise IncompatibleOrdersDatabaseError(
                "Orders database path must stay inside the configured state directory or runtime directory."
            )
        current = matched_root
        for part in candidate.relative_to(matched_root).parts:
            current /= part
            if _is_reparse_entry(current):
                raise IncompatibleOrdersDatabaseError(
                    "Orders state path traverses a symlink or reparse point."
                )
    elif root is not None:
        resolved_root = root.resolve()
        candidate = database if database.is_absolute() else resolved_root / database
        if not candidate.is_relative_to(resolved_root):
            raise IncompatibleOrdersDatabaseError("Orders database path must stay inside the runtime directory.")
        current = resolved_root
        for part in candidate.relative_to(resolved_root).parts:
            current /= part
            if _is_reparse_entry(current):
                raise IncompatibleOrdersDatabaseError(
                    "Orders state path traverses a symlink or reparse point."
                )

    if _is_reparse_entry(database):
        raise IncompatibleOrdersDatabaseError("Orders database path cannot be a symlink or reparse point.")
    if not database.exists():
        return
    if not database.is_file():
        raise IncompatibleOrdersDatabaseError(f"Orders database path is not a regular file: {database.name}.")

    try:
        size = database.stat().st_size
        if size == 0:
            return
        with database.open("rb") as handle:
            header = handle.read(16)
    except OSError as error:
        raise IncompatibleOrdersDatabaseError(
            f"Orders database could not be inspected ({type(error).__name__})."
        ) from error

    if header != SQLITE_HEADER:
        raise IncompatibleOrdersDatabaseError(
            f"Incompatible database at {database.name}: file is not a valid SQLite 3 database."
        )

    has_wal_sidecar = Path(f"{database}-wal").exists() or Path(f"{database}-shm").exists()
    uri_query = "mode=ro" if has_wal_sidecar else "mode=ro&immutable=1"
    uri = f"{database.resolve().as_uri()}?{uri_query}"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            tables = {
                row["name"]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            if not tables:
                return
            if "quota_resume" in tables:
                raise IncompatibleOrdersDatabaseError(
                    "Incompatible legacy real_server.py database (found 'quota_resume' table); "
                    "keep archived real-jobs.sqlite3 separate from orders.sqlite3."
                )
            if "pickup_attempt" in tables:
                raise IncompatibleOrdersDatabaseError(
                    "Incompatible legacy recover_pickup.py database (found 'pickup_attempt' table); "
                    "keep archived pickup databases separate from orders.sqlite3."
                )
            if "real_job" not in tables:
                found = ", ".join(sorted(tables))
                raise IncompatibleOrdersDatabaseError(
                    f"Incompatible database at {database.name}: missing 'real_job' table (found: {found})."
                )
            unexpected_tables = tables - ALLOWED_ORDERS_TABLES
            if unexpected_tables:
                extra = ", ".join(sorted(unexpected_tables))
                raise IncompatibleOrdersDatabaseError(
                    f"Incompatible database at {database.name}: unexpected table(s) {extra}."
                )

            info = db.execute("PRAGMA table_info(real_job)").fetchall()
            columns = {row["name"]: row for row in info}
            legacy_cols = set(columns) & LEGACY_REAL_SERVER_COLUMNS
            if legacy_cols:
                bad = ", ".join(sorted(legacy_cols))
                raise IncompatibleOrdersDatabaseError(
                    f"Incompatible legacy real_server.py real-jobs schema (found legacy column(s): {bad}; "
                    "missing fixed-text request_key/body schema). "
                    "Keep archived real-jobs.sqlite3 separate from orders.sqlite3."
                )
            missing_base = REQUIRED_REAL_JOB_COLUMNS - set(columns)
            if missing_base:
                missing = ", ".join(sorted(missing_base))
                raise IncompatibleOrdersDatabaseError(
                    f"Incompatible real_job schema: missing required fixed-text column(s): {missing}."
                )
            pk_cols = [row["name"] for row in sorted(info, key=lambda r: r["pk"]) if row["pk"] > 0]
            if pk_cols != ["job_id"]:
                raise IncompatibleOrdersDatabaseError(
                    "Incompatible real_job schema: expected 'job_id' as sole PRIMARY KEY."
                )
            unexpected_cols = set(columns) - ALLOWED_REAL_JOB_COLUMNS
            if unexpected_cols:
                extra = ", ".join(sorted(unexpected_cols))
                raise IncompatibleOrdersDatabaseError(
                    f"Incompatible real_job schema: unexpected column(s): {extra}."
                )
            present_agent_cols = AGENT_MIGRATION_COLUMNS & set(columns)
            if present_agent_cols and present_agent_cols != AGENT_MIGRATION_COLUMNS:
                raise IncompatibleOrdersDatabaseError(
                    "Incompatible real_job schema: incomplete agent/model/effort migration columns."
                )
            if "delivery_mode" in columns:
                invalid_mode = db.execute(
                    "SELECT 1 FROM real_job "
                    "WHERE delivery_mode IS NULL OR delivery_mode NOT IN ('pull', 'mammouth_origin_chat') "
                    "LIMIT 1"
                ).fetchone()
                if invalid_mode is not None:
                    raise IncompatibleOrdersDatabaseError(
                        "Incompatible real_job schema: invalid delivery_mode value in existing rows."
                    )
            present_routing_cols = ROUTING_MIGRATION_COLUMNS & set(columns)
            if present_routing_cols and present_routing_cols != ROUTING_MIGRATION_COLUMNS:
                raise IncompatibleOrdersDatabaseError(
                    "Incompatible real_job schema: incomplete routing/workspace pinning migration columns."
                )
            present_worktree_cols = WORKTREE_MIGRATION_COLUMNS & set(columns)
            if present_worktree_cols and present_worktree_cols != WORKTREE_MIGRATION_COLUMNS:
                raise IncompatibleOrdersDatabaseError(
                    "Incompatible real_job schema: incomplete isolated-worktree review migration columns."
                )
            if "isolation_mode" in columns:
                invalid_isolation = db.execute(
                    "SELECT 1 FROM real_job WHERE isolation_mode IS NULL "
                    "OR isolation_mode NOT IN ('shared', 'worktree') LIMIT 1"
                ).fetchone()
                if invalid_isolation is not None:
                    raise IncompatibleOrdersDatabaseError(
                        "Incompatible real_job schema: invalid isolation_mode value in existing rows."
                    )
            if "legacy_workspace_status" in columns:
                placeholders = ", ".join("?" for _ in VALID_LEGACY_WORKSPACE_STATUSES)
                invalid_legacy = db.execute(
                    f"SELECT 1 FROM real_job WHERE legacy_workspace_status IS NOT NULL "
                    f"AND legacy_workspace_status NOT IN ({placeholders}) LIMIT 1",
                    tuple(sorted(VALID_LEGACY_WORKSPACE_STATUSES)),
                ).fetchone()
                if invalid_legacy is not None:
                    raise IncompatibleOrdersDatabaseError(
                        "Incompatible real_job schema: invalid legacy_workspace_status value in existing rows."
                    )
            if "target_kind" in columns:
                invalid_kind = db.execute(
                    "SELECT 1 FROM real_job WHERE target_kind IS NOT NULL "
                    "AND target_kind NOT IN ('git', 'folder') LIMIT 1"
                ).fetchone()
                if invalid_kind is not None:
                    raise IncompatibleOrdersDatabaseError(
                        "Incompatible real_job schema: invalid target_kind value in existing rows."
                    )
            if "conversation_defaults" in tables:
                conv_cols = {row["name"] for row in db.execute("PRAGMA table_info(conversation_defaults)")}
                missing_conv = CONVERSATION_DEFAULTS_REQUIRED_COLUMNS - conv_cols
                if missing_conv:
                    raise IncompatibleOrdersDatabaseError(
                        f"Incompatible conversation_defaults schema: missing column(s) {', '.join(sorted(missing_conv))}."
                    )
    except sqlite3.Error as error:
        raise IncompatibleOrdersDatabaseError(
            f"Orders database failed read-only SQLite validation ({type(error).__name__})."
        ) from error


def validate_workspace_and_orca_paths(workspace: Path | None, executable: Path) -> tuple[Path | None, Path]:
    """Resolve and verify optional workspace directory and Orca CLI executable before state mutation."""
    resolved_workspace: Path | None = None
    if workspace is not None:
        try:
            resolved_workspace = workspace.resolve(strict=True)
        except OSError as error:
            raise ValueError(f"Configured BRIDGE_TEXT_WORKSPACE does not exist: {workspace}") from error
        if not resolved_workspace.is_dir():
            raise ValueError(f"Configured BRIDGE_TEXT_WORKSPACE is not a directory: {workspace}")

    try:
        resolved_executable = executable.resolve(strict=True)
    except OSError as error:
        raise ValueError(f"Configured BRIDGE_ORCA_EXE does not exist: {executable}") from error
    if not resolved_executable.is_file():
        raise ValueError(f"Configured BRIDGE_ORCA_EXE is not an executable file: {executable}")

    return resolved_workspace, resolved_executable


_DIAG_SECRET_RE = re.compile(
    r"(?i)\b(?:bearer\s+[A-Za-z0-9._~+/=-]+|sk-[A-Za-z0-9_-]{10,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}[A-Za-z0-9._-]*)"
)
_DIAG_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_DIAG_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_DIAG_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s\"']*")


def _sanitize_prompt_excerpt(text: object, *, max_length: int = 200) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    cleaned = "".join(ch if ch.isprintable() and ch not in "\r\n\t" else " " for ch in text)
    for pat in (_DIAG_SECRET_RE, _DIAG_EMAIL_RE, _DIAG_URL_RE, _DIAG_WIN_PATH_RE):
        cleaned = pat.sub("[redacted]", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_length] if cleaned else None


def extract_worker_diagnostic(
    launch: dict | None,
    *,
    worker_show: dict | None = None,
    agent: str | None = None,
) -> dict | None:
    """Build actionable worker state diagnostics (especially interactive agent login prompts) for a running job."""
    if not isinstance(launch, dict):
        return None
    eff_agent = (
        agent
        or (launch.get("agent") if isinstance(launch.get("agent"), str) else None)
        or "unknown"
    )

    live_blocked: str | None = None
    live_ready = False
    if isinstance(worker_show, dict):
        worker_obj = worker_show.get("worker") if isinstance(worker_show.get("worker"), dict) else {}
        proj_obj = worker_show.get("projection") if isinstance(worker_show.get("projection"), dict) else {}
        obs_obj = worker_show.get("observation") if isinstance(worker_show.get("observation"), dict) else {}
        stage_obj = proj_obj.get("stage") if isinstance(proj_obj.get("stage"), dict) else {}
        for candidate in (
            worker_obj.get("blockedReason"),
            proj_obj.get("blockedReason"),
            obs_obj.get("blockedReason"),
            stage_obj.get("blockedReason"),
        ):
            if isinstance(candidate, str) and candidate.strip():
                live_blocked = candidate.strip()
                break
        if live_blocked is None:
            worker_stage = stage_obj.get("worker")
            activity = stage_obj.get("activity")
            if worker_stage == "ready" or activity in {"working", "idle"}:
                live_ready = True

    launch_blocked = (
        launch.get("blockedReason").strip()
        if isinstance(launch.get("blockedReason"), str) and launch.get("blockedReason").strip()
        else None
    )
    effective_blocked = live_blocked if live_blocked is not None else (None if live_ready else launch_blocked)

    if effective_blocked is not None:
        low_reason = effective_blocked.lower()
        is_interactive_login = any(
            token in low_reason for token in ("interactive", "prompt", "login", "auth", "signin", "sign-in")
        )
        diag: dict[str, object] = {
            "state": "waiting_for_agent_login" if is_interactive_login else "blocked",
            "blocked_reason": effective_blocked,
            "agent": eff_agent,
            "interactive_login_required": is_interactive_login,
            "terminal": launch.get("terminal") if isinstance(launch.get("terminal"), str) else None,
            "ready_by": launch.get("readyBy") if isinstance(launch.get("readyBy"), str) else None,
            "action": (
                f"Agent '{eff_agent}' is waiting for interactive sign-in ({effective_blocked}). "
                "Open Orca or sign in to this agent CLI as the current Windows user; "
                "Orca will continue this worker once ready (do not start a duplicate order)."
                if is_interactive_login
                else f"Worker for '{eff_agent}' is blocked ({effective_blocked}); inspect it in Orca."
            ),
        }
        excerpt = _sanitize_prompt_excerpt(launch.get("screen"))
        if excerpt:
            diag["prompt_summary"] = excerpt
        return diag

    if live_ready and launch_blocked is not None:
        return {
            "state": "ready",
            "blocked_reason": None,
            "agent": eff_agent,
            "interactive_login_required": False,
        }
    return None


class OrcaCommandError(RuntimeError):
    """Structured Orca CLI error preserving error metadata and any partial result."""

    def __init__(self, code: str, *, message: str | None = None, data=None, result=None):
        super().__init__(code)
        self.code = code
        self.error_message = message
        self.data = data if isinstance(data, dict) else {}
        self.result = result if isinstance(result, dict) else None


class AgentDiscoveryError(RuntimeError):
    """Orca could not tell which agents it can start (runtime down, old CLI, or unreadable reply)."""

    def __init__(self, code: str, reason: str, action: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.action = action

    def as_dict(self) -> dict:
        return {"diagnostic_code": self.code, "reason": self.reason, "action": self.action}


class AgentLaunchBlocked(RuntimeError):
    """The order's agent is not startable through Orca right now; no worker was started."""

    def __init__(self, details: dict):
        super().__init__(details.get("reason") or "agent unavailable")
        self.details = details


def _agent_discovery_error_from_orca(error: "OrcaCommandError", command: str) -> AgentDiscoveryError:
    message = (error.error_message or "").strip()
    if error.code == "orca_executable_missing":
        return AgentDiscoveryError(
            "orca_executable_missing",
            f"Orca CLI executable disappeared or was not found ({message[:160] or 'missing orca.exe'}).",
            "Reinstall Orca from https://orca.dev/download or update the orca.exe path in Agent Bridge Tray Settings / "
            "'user_config.py set-orca', then retry.",
        )
    if error.code == "invalid_argument" and message.lower().startswith("unknown command"):
        return AgentDiscoveryError(
            "agent_discovery_unsupported",
            f"The installed Orca CLI does not support '{command}' ({message[:160]}).",
            "Update Orca to a version that provides 'orca agent installed' and 'orca agent models'.",
        )
    if error.code in {"runtime_unavailable", "remote_runtime_unavailable", "not_running", "orca_unavailable", "orca_timeout"}:
        return AgentDiscoveryError(
            "agent_discovery_unavailable",
            f"Orca did not answer '{command}' ({error.code}).",
            "Start Orca for this Windows user, check 'orca status', then retry.",
        )
    return AgentDiscoveryError(
        "agent_discovery_failed",
        f"Orca refused '{command}' ({error.code}{': ' + message[:160] if message else ''}).",
        "Check 'orca agent installed --json' on this host, then retry.",
    )


class OrcaAgentCatalog:
    """Live agent discovery through the installed Orca CLI; Bridge itself keeps no agent list.

    installed():      `orca agent installed --json` -> agents Orca can start on this host now (never cached).
    model_catalog():  `orca agent models --agent <id> --json` -> model ids and effort levels Orca accepts at
                      worker launch for that agent. Answers for startable agents are cached for two minutes and
                      dropped as soon as `agent installed` stops listing the agent; negative answers are never cached.
    recognition():    classifies an id that is not startable, from the error `agent models` returns.
    """

    def __init__(self, query, *, clock=time.monotonic):
        self._query = query
        self._clock = clock
        self._lock = threading.Lock()
        self._models: dict[str, tuple[float, dict]] = {}
        self._version: tuple[float, str] | None = None

    def installed(self) -> list[dict]:
        try:
            result = self._query(("agent", "installed"), AGENT_INSTALLED_TIMEOUT_SECONDS)
        except OrcaCommandError as error:
            raise _agent_discovery_error_from_orca(error, "orca agent installed") from None
        agents = result.get("agents") if isinstance(result, dict) else None
        if not isinstance(agents, list):
            raise AgentDiscoveryError(
                "agent_discovery_invalid",
                "Orca 'agent installed' returned no agents array.",
                "Check 'orca agent installed --json' on this host.",
            )
        listed = []
        for entry in agents:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                continue
            agent_id = entry["id"].strip()
            if not AGENT_ID_RE.fullmatch(agent_id) or any(a["id"] == agent_id for a in listed):
                continue
            name = entry.get("name")
            listed.append(
                {
                    "id": agent_id,
                    "name": name.strip()[:80] if isinstance(name, str) and name.strip() else agent_id,
                    "orca_default": entry.get("default") is True,
                }
            )
        present = {a["id"] for a in listed}
        with self._lock:
            for stale in [k for k in self._models if k not in present]:
                del self._models[stale]
        return listed

    def orca_version(self) -> str:
        now = self._clock()
        with self._lock:
            if self._version is not None and now - self._version[0] < ORCA_VERSION_CACHE_SECONDS:
                return self._version[1]
        version = "unknown"
        try:
            status = self._query(("status",), AGENT_INSTALLED_TIMEOUT_SECONDS)
            runtime = status.get("runtime") if isinstance(status, dict) else None
            value = runtime.get("appVersion") if isinstance(runtime, dict) else None
            if isinstance(value, str) and re.fullmatch(r"[0-9A-Za-z.+-]{1,40}", value.strip()):
                version = value.strip()
        except Exception:
            version = "unknown"
        if version != "unknown":
            with self._lock:
                self._version = (now, version)
        return version

    def model_catalog(self, agent: str, *, timeout: int = AGENT_MODELS_TIMEOUT_SECONDS) -> dict:
        now = self._clock()
        with self._lock:
            cached = self._models.get(agent)
            if cached is not None and now - cached[0] < AGENT_MODELS_CACHE_SECONDS:
                return cached[1]
        try:
            result = self._query(("agent", "models", "--agent", agent), timeout)
        except OrcaCommandError as error:
            message = (error.error_message or "").strip()
            data = error.data if isinstance(error.data, dict) else {}
            if error.code == "capability_unsupported":
                info = {"recognized_by_orca": True, "model_selection": "unsupported",
                        "reason": message[:200] or f"Agent {agent} does not support --model at launch."}
            elif error.code == "agent_unconfigured":
                # Not cached: the agent may be installed or enabled at any moment.
                return {"recognized_by_orca": True, "model_selection": "unknown", "installed": False,
                        "reason": message[:200] or f"Agent {agent} is not installed on this host.",
                        "orca_reason": str(data.get("reason") or "")[:40] or None}
            elif error.code == "invalid_argument" and "unknown tui agent" in message.lower():
                return {"recognized_by_orca": False, "model_selection": "unknown",
                        "reason": message[:200]}
            else:
                raise _agent_discovery_error_from_orca(error, f"orca agent models --agent {agent}") from None
        else:
            models = []
            for entry in (result.get("models") if isinstance(result, dict) else None) or []:
                if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"].strip():
                    continue
                efforts = [
                    e["value"] for e in entry.get("efforts") or []
                    if isinstance(e, dict) and isinstance(e.get("value"), str) and e["value"].strip()
                ]
                models.append(
                    {
                        "id": entry["id"].strip(),
                        "label": entry.get("label") if isinstance(entry.get("label"), str) else None,
                        "is_default": entry.get("isDefault") is True,
                        "efforts": efforts,
                        "default_effort": entry.get("defaultEffort") if isinstance(entry.get("defaultEffort"), str) else None,
                    }
                )
            info = {
                "recognized_by_orca": True,
                "model_selection": "supported" if models else "unknown",
                "models": models,
                "catalog_origin": result.get("origin") if isinstance(result, dict) and isinstance(result.get("origin"), str) else None,
            }
        with self._lock:
            self._models[agent] = (now, info)
        return info

    def recognition(self, agent: str) -> dict:
        """Explain an id that `agent installed` did not list. Never raises; unknown stays unknown."""
        try:
            info = self.model_catalog(agent, timeout=AGENT_INSTALLED_TIMEOUT_SECONDS)
        except AgentDiscoveryError as error:
            return {"status": "unconfirmed", **error.as_dict()}
        if info.get("recognized_by_orca") is False:
            return {"status": "not_recognized_by_orca", "reason": info.get("reason")}
        if info.get("installed") is False:
            return {"status": "recognized_not_installed", "reason": info.get("reason")}
        return {
            "status": "recognized_not_startable",
            "reason": "Orca knows this agent but does not list it as startable here (turned off in Orca Settings -> Agents, or not detected).",
        }


def verify_launch_receipt(requested: dict, start) -> dict:
    """Compare what Bridge sent to worker-start with what Orca's start receipt reports. Missing fields stay unknown."""
    out: dict[str, object] = {}
    mismatch = False
    for field in ("agent", "model", "effort"):
        value = start.get(field) if isinstance(start, dict) else None
        reported = value.strip() if isinstance(value, str) and value.strip() else None
        wanted = requested.get(field)
        if reported is None:
            check = "not_reported"
        elif wanted is None:
            check = "agent_default"
        elif reported == wanted:
            check = "match"
        else:
            check = "mismatch"
            mismatch = True
        out[field] = {"requested": wanted, "reported_by_orca": reported, "check": check}
    agent_check = out["agent"]["check"]  # type: ignore[index]
    out["status"] = "mismatch" if mismatch else ("verified" if agent_check == "match" else "unverified")
    return out


class WorkspaceMismatchError(RuntimeError):
    """Orca worker-start returned a workspace that disagrees with the order's pinned workspace."""


def normalize_worker_start(start: dict) -> dict:
    """Expose the same verified fields for flat and structured Orca launch receipts."""
    receipt = dict(start)
    effects = start.get("effects")
    if isinstance(effects, list):
        for effect in effects:
            if not isinstance(effect, dict):
                continue
            if effect.get("kind") == "worktree" and effect.get("action") in ("reused", "created"):
                key = "workspace"
            elif effect.get("kind") == "terminal" and effect.get("role") == "agent":
                key = "terminal"
            else:
                continue
            identity = effect.get("id")
            if not isinstance(identity, str) or not identity.strip():
                raise WorkspaceMismatchError(f"Missing Orca {key} identity in worker-start effects.")
            prior = receipt.get(key)
            if prior is not None and prior != identity and not (
                key == "workspace" and _normalize_workspace_id(prior) == _normalize_workspace_id(identity)
            ):
                raise WorkspaceMismatchError(f"Conflicting Orca {key} identities in worker-start receipt.")
            receipt[key] = identity
    launch = start.get("launch")
    if isinstance(launch, dict):
        # Never use requested options as evidence of the effective launch.
        effective = launch.get("effective")
        for field in ("agent", "model", "effort"):
            receipt[field] = effective.get(field) if isinstance(effective, dict) else None
    return receipt


class PreLaunchIdentityMismatchError(WorkspaceMismatchError):
    """Pinned Orca project/workspace identity failed verification strictly before worker launch."""


def _conversation_has_selection(conv_row) -> bool:
    if conv_row is None:
        return False
    return any(
        isinstance(conv_row[col], str) and bool(conv_row[col].strip())
        for col in (
            "orca_repo_id",
            "orca_project_id",
            "orca_setup_id",
            "orca_workspace_id",
            "orca_workspace_identity_key",
            "target_workspace_selector",
            "target_workspace_path",
        )
    )


def _row_has_pinned_orca_identity(row) -> bool:
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    for col in (
        "orca_repo_id",
        "orca_project_id",
        "orca_setup_id",
        "orca_workspace_id",
        "orca_workspace_identity_key",
    ):
        if col in keys and isinstance(row[col], str) and row[col].strip():
            return True
    return False


def _snapshot_has_same_path_or_repo(snapshot: dict, *, path: str | None, repo_id: str | None) -> bool:
    projects = snapshot.get("projects") if isinstance(snapshot.get("projects"), list) else []
    target_path_key = canonical_windows_path_key(path) if path else ""
    for entry in projects:
        if not isinstance(entry, dict):
            continue
        if repo_id and entry.get("repo_id") == repo_id:
            return True
        if target_path_key and entry.get("path") and canonical_windows_path_key(str(entry["path"])) == target_path_key:
            return True
    return False


def _git(path: Path, *args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """Run a Git primitive only inside a recorded job repository, without shell evaluation."""
    if not path.is_absolute():
        raise ToolError("Recorded Git workspace path must be absolute.")
    git_env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "GIT_CEILING_DIRECTORIES": str(path.parent),
    }
    for unsafe in (
        "ORCA_MCP_BEARER_TOKEN",
        "PYTHONPATH",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
    ):
        git_env.pop(unsafe, None)
    if env:
        git_env.update(env)
    try:
        git_exe = resolve_git_executable(
            "git",
            base_env=git_env,
            cwd=path,
            runtime_root=Path(__file__).resolve().parent,
            timeout=10.0,
        )
    except GitUnavailableError as error:
        raise ToolError(f"Git CLI is unavailable for recorded-repository review: {error}") from None
    try:
        result = subprocess.run(
            [git_exe, *args],
            cwd=str(path),
            env=git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=60,
        )
    except FileNotFoundError:
        raise ToolError(
            f"Git CLI executable was not found ({git_exe}). Install or restore Git on PATH and refresh or restart Agent Bridge."
        ) from None
    except subprocess.TimeoutExpired:
        raise ToolError(
            f"Recorded-repository Git command timed out after 60s ({' '.join(args[:3])}). Verify local Git responsiveness and retry."
        ) from None
    except OSError as error:
        raise ToolError(
            f"Git CLI executable could not be launched ({type(error).__name__}: {error}). Repair or reinstall Git and restart Agent Bridge."
        ) from None
    if check and result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip() or result.stdout.decode(
            "utf-8", "replace"
        ).strip()
        raise ToolError(f"Recorded-repository Git operation failed: {detail[:800]}")
    return result


class LeaseBusyError(ToolError):
    """A per-job or review lease is held by another live thread or process."""


@contextmanager
def _sqlite_lease(path: Path, *, wait_seconds: float, busy_message: str):
    """Hold an OS-released SQLite write lock as a cross-thread / cross-process lease.

    A crashed holder releases it automatically, so the next holder can detect and reconcile
    any durable `in_flight` record left behind instead of replaying its side effect.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=0, isolation_level=None)
    try:
        db.execute("PRAGMA busy_timeout=0")
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            try:
                db.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if time.monotonic() >= deadline:
                    raise LeaseBusyError(busy_message) from exc
                time.sleep(0.05)
        try:
            yield db
        finally:
            try:
                db.execute("ROLLBACK")
            except sqlite3.Error:
                pass
    finally:
        db.close()


def _review_action_lease(path: Path, wait_seconds: float | None = None):
    """Serialize target-affecting review side effects across MCP processes without adding a scheduler."""
    return _sqlite_lease(
        path,
        wait_seconds=REVIEW_LEASE_WAIT_SECONDS if wait_seconds is None else wait_seconds,
        busy_message="Another review action is already in progress; nothing was changed. Retry the same request later.",
    )


class ChildWorkspaceError(ToolError):
    """The recorded Orca child worktree is missing, replaced, ambiguous or not owned by this job."""

    def __init__(self, state: str, reason: str, action: str):
        super().__init__(f"{reason} {action}")
        self.state = state
        self.reason = reason
        self.action = action


class TextOrders:
    def __init__(
        self,
        directory: Path,
        workspace: Path | None,
        executable: Path,
        *,
        delivery_config=None,
        projects_config_path: Path | None = None,
        config_root_guard: Path | None = None,
        allowed_config_roots: tuple[Path, ...] | list[Path] | None = None,
        runtime_root: Path | None = None,
        state_root: Path | None = None,
        agent_catalog: "OrcaAgentCatalog | None" = None,
    ):
        if _path_reparse_segment(directory) is not None or _is_reparse_entry(directory):
            raise IncompatibleOrdersDatabaseError("Orders directory cannot traverse a symlink or reparse point.")
        resolved_workspace, resolved_executable = validate_workspace_and_orca_paths(workspace, executable)
        resolved_dir = directory.resolve()
        database = resolved_dir / "orders.sqlite3"
        validate_orders_database_readonly(database)
        from text_continuation import init_continuation_schema

        if delivery_config is not None:
            from automatic_delivery import AutomaticDelivery

        self.directory = resolved_dir
        self.directory.mkdir(parents=True, exist_ok=True)
        self.database = database
        self.workspace = resolved_workspace
        self.executable = resolved_executable
        # Agent discovery and launch validation always come from the installed Orca (see OrcaAgentCatalog).
        self.agent_catalog = agent_catalog if agent_catalog is not None else OrcaAgentCatalog(self._orca_query)
        self.runtime_root = (runtime_root or Path(__file__).resolve().parent).resolve()
        self.state_root = Path(state_root).resolve(strict=False) if state_root is not None else None
        self.config_root_guard = config_root_guard
        self.allowed_config_roots = (
            tuple(Path(r).resolve(strict=False) for r in allowed_config_roots)
            if allowed_config_roots is not None
            else None
        )
        self.projects_config_path = (
            Path(projects_config_path) if projects_config_path is not None else (self.directory / "projects-config.json")
        )
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS real_job (
                job_id TEXT PRIMARY KEY, project TEXT NOT NULL, request_key TEXT UNIQUE NOT NULL,
                body TEXT NOT NULL, status TEXT NOT NULL, result_json TEXT)""")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(real_job)")}
            if "origin_proof" not in columns:
                db.execute("ALTER TABLE real_job ADD COLUMN origin_proof TEXT")
            if "launch_json" not in columns:
                db.execute("ALTER TABLE real_job ADD COLUMN launch_json TEXT")
            if "agent" not in columns:
                db.execute("ALTER TABLE real_job ADD COLUMN agent TEXT NOT NULL DEFAULT 'antigravity'")
                db.execute("ALTER TABLE real_job ADD COLUMN model TEXT")
                db.execute("ALTER TABLE real_job ADD COLUMN effort TEXT")
                # Every order accepted by the previous schema requested this model.
                db.execute("UPDATE real_job SET model='gemini-4-hydrogen-low'")
            if "delivery_mode" not in columns:
                db.execute("ALTER TABLE real_job ADD COLUMN delivery_mode TEXT NOT NULL DEFAULT 'pull'")
                # Preserve Mammouth origin-chat delivery for previously persisted orders holding an origin proof.
                db.execute(
                    "UPDATE real_job SET delivery_mode='mammouth_origin_chat' WHERE origin_proof IS NOT NULL"
                )
            if "orca_project_id" not in columns:
                for col_name in (
                    "orca_project_id",
                    "orca_repo_id",
                    "orca_setup_id",
                    "orca_workspace_id",
                    "orca_workspace_identity_key",
                    "target_workspace_selector",
                    "target_workspace_path",
                    "target_display_name",
                    "target_mcp_slug",
                    "target_kind",
                    "routing_source",
                    "conversation_id",
                    "legacy_workspace_status",
                ):
                    db.execute(f"ALTER TABLE real_job ADD COLUMN {col_name} TEXT")
                self._migrate_legacy_rows_in_tx(db)
            if "isolation_mode" not in columns:
                db.execute("ALTER TABLE real_job ADD COLUMN isolation_mode TEXT NOT NULL DEFAULT 'shared'")
                for col_name in (
                    "target_branch",
                    "base_branch",
                    "base_commit",
                    "work_branch",
                    "child_workspace_id",
                    "child_workspace_identity_key",
                    "child_workspace_selector",
                    "child_workspace_path",
                    "review_status",
                    "review_revision",
                    "approved_revision",
                ):
                    db.execute(f"ALTER TABLE real_job ADD COLUMN {col_name} TEXT")
            if "worktree_detail_json" not in columns:
                db.execute("ALTER TABLE real_job ADD COLUMN worktree_detail_json TEXT")
            db.execute(CONVERSATION_DEFAULTS_SCHEMA)
            self._migrate_review_actions_in_tx(db)
            init_continuation_schema(db)
        self.delivery = None
        self._delivery_lock = threading.Lock()
        self._orca_exe_lock = threading.Lock()
        self.user_config_path: Path | None = None
        self._allow_delivery_reload: bool = True
        self._allow_orca_reload: bool = True
        self._user_config_stamp: tuple[int, int] | None = None
        self._orca_config_stamp: tuple[int, int] | None = None
        self._delivery_config_stamp: tuple[str, int, int] | None = None
        if delivery_config is not None:
            self.delivery = AutomaticDelivery(self, delivery_config)

    def configure_user_config(
        self,
        user_config_path: Path,
        *,
        allow_delivery_reload: bool = True,
        allow_orca_reload: bool = True,
    ) -> None:
        """Bind a per-user `user-config.json` so Mammouth delivery switches and Orca path recovery reload dynamically."""
        resolved = Path(user_config_path).resolve(strict=False)
        with self._delivery_lock, self._orca_exe_lock:
            self.user_config_path = resolved
            self._allow_delivery_reload = bool(allow_delivery_reload)
            self._allow_orca_reload = bool(allow_orca_reload)
            try:
                st = resolved.stat()
                stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
            except OSError:
                stamp = None
            self._user_config_stamp = stamp
            self._orca_config_stamp = stamp
            self._delivery_config_stamp = None
            if self.delivery is not None and self._allow_delivery_reload:
                try:
                    from user_config import load_user_config_readonly

                    ucfg = load_user_config_readonly(resolved, must_exist=False)
                    if ucfg is not None and ucfg.delivery_config_path:
                        dst = Path(ucfg.delivery_config_path).stat()
                        self._delivery_config_stamp = (ucfg.delivery_config_path, dst.st_mtime_ns, dst.st_size)
                except Exception:
                    self._delivery_config_stamp = None

    def _refresh_orca_executable(self) -> Path:
        """Hot-reload `self.executable` when `user-config.json` changes or auto-discovered `orca.exe` moved/reinstalled."""
        if self.user_config_path is None or not self._allow_orca_reload:
            return self.executable
        with self._orca_exe_lock:
            cfg_path = self.user_config_path
            if cfg_path is None or not self._allow_orca_reload:
                return self.executable
            try:
                st = cfg_path.stat()
                cfg_stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
            except OSError:
                cfg_stamp = None

            exe_present = self.executable.is_file() and not _is_reparse_entry(self.executable)
            if exe_present and cfg_stamp is not None and cfg_stamp == self._orca_config_stamp:
                return self.executable

            try:
                from user_config import load_user_config_readonly, resolve_effective_orca_executable

                ucfg = load_user_config_readonly(cfg_path, must_exist=False)
                if ucfg is None:
                    return self.executable
                orca_res = resolve_effective_orca_executable(
                    ucfg,
                    env=os.environ,
                    runtime_root=self.runtime_root,
                    workspace=self.workspace,
                )
                self._orca_config_stamp = cfg_stamp
                eff_str = orca_res.get("effective_path")
                if eff_str:
                    new_exe = Path(eff_str).resolve(strict=True)
                    if os.path.normcase(str(new_exe)) != os.path.normcase(str(self.executable)):
                        self.executable = new_exe
                        with self.agent_catalog._lock:
                            self.agent_catalog._models.clear()
                            self.agent_catalog._version = None
                elif ucfg.orca_selection_mode == "manual" and ucfg.orca_exe:
                    # Point self.executable to the configured manual path so callers report the exact missing path
                    self.executable = Path(ucfg.orca_exe)
            except Exception:
                pass
            return self.executable

    def origin_delivery_status(self, row) -> dict | None:
        """Why an origin-chat notice for this job is still waiting, as last published by the delivery loop."""
        job_id = row["job_id"]
        with self.connection() as db:
            if row["isolation_mode"] == "worktree":
                sent = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_notifications'"
                ).fetchone() and db.execute(
                    "SELECT 1 FROM review_notifications WHERE job_id=? AND revision=? AND state='sent'",
                    (job_id, row["review_revision"]),
                ).fetchone()
            else:
                sent = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='completion_notifications'"
                ).fetchone() and db.execute(
                    "SELECT 1 FROM completion_notifications WHERE job_id=? AND state='sent'", (job_id,)
                ).fetchone()
        if sent:
            return None
        path = self.directory / "delivery-status.json"
        try:
            with path.open("rb") as handle:
                raw = handle.read(262145)
            status = json.loads(raw.decode("utf-8")) if len(raw) <= 262144 else None
        except (OSError, ValueError):
            return None
        if not isinstance(status, dict) or not isinstance(status.get("jobs"), dict):
            return None
        entry = status["jobs"].get(job_id)
        if not isinstance(entry, dict) or not entry.get("reason"):
            return None
        result = {key: entry.get(key) for key in ("state", "reason", "detail", "chat_url", "updated_at")}
        result["service_pid"] = status.get("pid")
        result["never_redirected"] = True
        return result

    def refresh_delivery_config(self, *, raise_on_error: bool = False):
        """Reload Mammouth delivery toggle/config from `user-config.json` when changed on disk."""
        if self.user_config_path is None or not self._allow_delivery_reload:
            return self.delivery
        with self._delivery_lock:
            cfg_path = self.user_config_path
            if cfg_path is None:
                return self.delivery
            try:
                st = cfg_path.stat()
                cfg_stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
            except OSError:
                cfg_stamp = None

            if cfg_stamp is not None and cfg_stamp == self._user_config_stamp:
                if self._delivery_config_stamp is None:
                    return self.delivery
                # A missing or invalid delivery file keeps its own stamp, so fixing it is noticed
                # on the next cycle without touching user-config.json.
                deliv_path_str, exp_mtime, exp_size = self._delivery_config_stamp
                try:
                    dst = Path(deliv_path_str).stat()
                    current = (dst.st_mtime_ns, dst.st_size)
                except OSError:
                    current = (None, None)
                if current == (exp_mtime, exp_size):
                    return self.delivery

            try:
                from user_config import load_user_config_readonly

                ucfg = load_user_config_readonly(cfg_path, must_exist=True)
            except Exception as error:
                if raise_on_error:
                    raise ToolError(f"Invalid user configuration while checking delivery mode: {error}") from None
                log.warning("Could not reload user-config.json (%s)", type(error).__name__)
                return self.delivery

            self._user_config_stamp = cfg_stamp
            assert ucfg is not None
            if not ucfg.delivery_enabled or not ucfg.delivery_config_path:
                self.delivery = None
                self._delivery_config_stamp = None
                return None

            deliv_file = Path(ucfg.delivery_config_path)
            try:
                dst = deliv_file.stat()
                new_deliv_stamp = (ucfg.delivery_config_path, dst.st_mtime_ns, dst.st_size)
            except OSError as error:
                self.delivery = None
                self._delivery_config_stamp = (ucfg.delivery_config_path, None, None)
                if raise_on_error:
                    raise ToolError("Automatic Mammouth delivery configuration file is missing.") from None
                log.warning("Mammouth delivery configuration file unavailable (%s)", type(error).__name__)
                return None

            if self.delivery is not None and new_deliv_stamp == self._delivery_config_stamp:
                return self.delivery

            try:
                from automatic_delivery import AutomaticDelivery, DeliveryConfig

                loaded_dcfg = DeliveryConfig.load(ucfg.delivery_config_path, state_root=self.state_root)
                self.delivery = AutomaticDelivery(self, loaded_dcfg)
                self._delivery_config_stamp = new_deliv_stamp
            except ImportError as error:
                self.delivery = None
                self._delivery_config_stamp = None
                if raise_on_error:
                    raise ToolError(
                        "Automatic Mammouth delivery dependencies are not installed (install requirements-browser.txt)."
                    ) from None
                log.warning("Mammouth delivery disabled: missing dependency (%s)", type(error).__name__)
            except Exception as error:
                self.delivery = None
                self._delivery_config_stamp = new_deliv_stamp
                if raise_on_error:
                    raise ToolError(f"Invalid automatic Mammouth delivery configuration: {error}") from None
                log.warning("Mammouth delivery configuration invalid (%s)", type(error).__name__)
            return self.delivery

    def configure_projects_config(
        self,
        projects_config_path: Path,
        *,
        config_root_guard: Path | None = None,
        allowed_config_roots: tuple[Path, ...] | list[Path] | None = None,
        runtime_root: Path | None = None,
        state_root: Path | None = None,
    ) -> None:
        self.projects_config_path = Path(projects_config_path)
        self.config_root_guard = config_root_guard
        if allowed_config_roots is not None:
            self.allowed_config_roots = tuple(Path(r).resolve(strict=False) for r in allowed_config_roots)
        if runtime_root is not None:
            self.runtime_root = Path(runtime_root).resolve()
        if state_root is not None:
            self.state_root = Path(state_root).resolve(strict=False)
            if self.delivery is not None:
                import browser_delivery

                browser_delivery.configure_state_root(self.state_root)

    def _load_trusted_legacy_launch(self, row) -> dict | None:
        raw = row["launch_json"]
        if not raw:
            folder = self.directory / row["job_id"]
            if _is_reparse_entry(folder):
                return None
            legacy_launch = folder / "launch.json"
            if _is_reparse_entry(legacy_launch) or not legacy_launch.is_file():
                return None
            try:
                raw = legacy_launch.read_text(encoding="utf-8")
            except OSError:
                return None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        ids = tuple(parsed.get(k) for k in ("runId", "taskId", "dispatchId"))
        if not all(isinstance(v, str) and v for v in ids):
            return None
        return parsed

    def _migrate_legacy_rows_in_tx(self, db: sqlite3.Connection) -> None:
        """Reconcile pre-Gen 6 rows from trusted launch receipts and hold ambiguous queued legacy rows."""
        legacy_rows = db.execute("SELECT job_id, status, launch_json FROM real_job").fetchall()
        for row in legacy_rows:
            launch = self._load_trusted_legacy_launch(row)
            launch_ws = launch.get("workspace") if isinstance(launch, dict) else None
            if isinstance(launch_ws, str) and launch_ws.strip():
                parsed = _parse_receipt_workspace(launch_ws)
                db.execute(
                    """UPDATE real_job
                       SET orca_project_id=?, orca_repo_id=?, orca_workspace_id=?,
                           target_workspace_selector=?, target_workspace_path=?,
                           target_display_name=?, routing_source='legacy_migrated_receipt',
                           legacy_workspace_status='verified_receipt'
                       WHERE job_id=?""",
                    (
                        parsed["orca_project_id"],
                        parsed["orca_repo_id"],
                        parsed["orca_workspace_id"],
                        parsed["target_workspace_selector"],
                        parsed["target_workspace_path"],
                        parsed["target_display_name"],
                        row["job_id"],
                    ),
                )
            elif row["status"] == "queued":
                db.execute(
                    """UPDATE real_job
                       SET routing_source='legacy_ambiguous',
                           legacy_workspace_status='ambiguous_hold'
                       WHERE job_id=?""",
                    (row["job_id"],),
                )
            elif row["status"] == "running":
                db.execute(
                    """UPDATE real_job
                       SET routing_source='legacy_migrated_unverified_running',
                           legacy_workspace_status='unverified_running'
                       WHERE job_id=?""",
                    (row["job_id"],),
                )
            else:
                db.execute(
                    """UPDATE real_job
                       SET routing_source='legacy_migrated_terminal',
                           legacy_workspace_status='legacy_terminal_unverified'
                       WHERE job_id=?""",
                    (row["job_id"],),
                )

    @staticmethod
    def _migrate_review_actions_in_tx(db: sqlite3.Connection) -> None:
        """Create or widen the review action ledger, copying every stored receipt unchanged."""
        existing = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='worktree_review_actions'"
        ).fetchone()
        if existing is None:
            db.execute(WORKTREE_REVIEW_ACTION_SCHEMA)
            return
        columns = {row[1] for row in db.execute("PRAGMA table_info(worktree_review_actions)")}
        if "plan_json" in columns and "'cleanup'" in (existing[0] or ""):
            return
        # SQLite cannot widen a CHECK constraint in place; rebuild inside the caller's transaction.
        db.execute(
            WORKTREE_REVIEW_ACTION_SCHEMA.replace(
                "IF NOT EXISTS worktree_review_actions", "worktree_review_actions_next"
            )
        )
        copied = ", ".join(WORKTREE_REVIEW_ACTION_COLUMNS)
        db.execute(
            f"INSERT INTO worktree_review_actions_next ({copied}) SELECT {copied} FROM worktree_review_actions"
        )
        db.execute("DROP TABLE worktree_review_actions")
        db.execute("ALTER TABLE worktree_review_actions_next RENAME TO worktree_review_actions")

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _project_registry(self) -> ProjectRegistry:
        exe = self._refresh_orca_executable()
        if _is_reparse_entry(exe) or not exe.is_file():
            from orca_projects import InvalidProjectPathError

            raise InvalidProjectPathError(
                f"Orca CLI executable disappeared or was not found at '{exe}'. "
                "Reinstall Orca from https://orca.dev/download or update the orca.exe path in Agent Bridge Tray Settings / "
                "'user_config.py set-orca', then retry."
            )
        return ProjectRegistry(
            exe,
            config_path=self.projects_config_path,
            runtime_root=self.runtime_root,
            config_root_guard=self.config_root_guard,
            allowed_config_roots=self.allowed_config_roots,
            state_root=self.state_root,
            active_workspace=self.workspace,
            orders_db=self.database,
            routing_accepted=True,
        )

    def _load_projects_config(self):
        return load_projects_config_readonly(
            self.projects_config_path,
            root=None if self.allowed_config_roots is not None else self.config_root_guard,
            allowed_roots=self.allowed_config_roots,
        )

    def _list_orca_snapshot(self) -> dict:
        return self._project_registry().list_projects()

    def _pinned_from_entry(self, entry: dict, routing_source: str) -> dict:
        return {
            "orca_project_id": entry.get("project_id"),
            "orca_repo_id": entry.get("repo_id"),
            "orca_setup_id": entry.get("setup_id"),
            "orca_workspace_id": entry.get("workspace_id"),
            "orca_workspace_identity_key": entry.get("workspace_identity_key"),
            "target_workspace_selector": entry.get("workspace_selector"),
            "target_workspace_path": entry.get("path"),
            "target_display_name": entry.get("display_name"),
            "target_mcp_slug": entry.get("mcp_project_slug"),
            "target_kind": entry.get("kind"),
            "routing_source": routing_source,
            "branch": entry.get("branch"),
            "git_head": entry.get("git_head"),
            "worktree_branching_ready": entry.get("worktree_branching_ready"),
        }

    def _legacy_workspace_pinned(self) -> dict:
        return {
            "orca_project_id": None,
            "orca_repo_id": None,
            "orca_setup_id": None,
            "orca_workspace_id": None,
            "orca_workspace_identity_key": None,
            "target_workspace_selector": "path:" + self.workspace.as_posix(),
            "target_workspace_path": str(self.workspace),
            "target_display_name": self.workspace.name or None,
            "target_mcp_slug": None,
            "target_kind": None,
            "routing_source": "legacy_workspace_default",
        }

    def _get_conversation_row(self, conversation_id: str | None):
        if conversation_id is None:
            return None
        if not isinstance(conversation_id, str) or CONVERSATION_ID_RE.fullmatch(conversation_id) is None:
            raise ToolError(
                "Invalid conversation_id; omit conversation_id to use an explicit target_project or user default, "
                "or call select_conversation_project first."
            )
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM conversation_defaults WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
        if row is None:
            raise ToolError(
                "Unknown or unverified conversation_id; omit conversation_id to use an explicit target_project or "
                "user default, or call select_conversation_project first."
            )
        return row

    def _resolve_order_target(
        self,
        caller_project: str,
        *,
        server_project: str,
        target_project: str | None,
        conversation_id: str | None,
    ) -> tuple[dict, bool]:
        """Resolve order target using strict precedence: explicit > conversation_local > user_default.

        Returns `(pinned_target_dict, was_explicit_override)`. Never infers from MCP connection and
        never accepts raw filesystem paths.
        """
        conv_row = self._get_conversation_row(conversation_id)

        explicit_selector: str | None = None
        if target_project is not None:
            try:
                explicit_selector = validate_mcp_project_selector(target_project)
            except ProjectOperationError as error:
                raise ToolError(str(error)) from None
            if caller_project != server_project:
                try:
                    alt_selector = validate_mcp_project_selector(caller_project)
                except ProjectOperationError as error:
                    raise ToolError(str(error)) from None
                try:
                    snapshot = self._list_orca_snapshot()
                    e_target = resolve_registered_project_from_snapshot(snapshot, explicit_selector)
                    e_proj = resolve_registered_project_from_snapshot(snapshot, alt_selector)
                except ProjectOperationError as error:
                    raise ToolError(str(error)) from None
                if (
                    e_target.get("repo_id"),
                    e_target.get("project_id"),
                    e_target.get("setup_id"),
                    _normalize_workspace_id(e_target.get("workspace_id")),
                    e_target.get("workspace_identity_key"),
                ) != (
                    e_proj.get("repo_id"),
                    e_proj.get("project_id"),
                    e_proj.get("setup_id"),
                    _normalize_workspace_id(e_proj.get("workspace_id")),
                    e_proj.get("workspace_identity_key"),
                ):
                    raise ToolError(
                        f"Conflicting project ('{caller_project}') and target_project ('{target_project}'); "
                        "specify only one target project."
                    )
                return self._pinned_from_entry(e_target, "explicit_order"), True
        elif caller_project != server_project:
            try:
                explicit_selector = validate_mcp_project_selector(caller_project)
            except ProjectOperationError as error:
                raise ToolError(str(error)) from None

        # 1. Explicit per-order choice (never falls back to conversation or user default on error).
        if explicit_selector is not None:
            try:
                snapshot = self._list_orca_snapshot()
            except ProjectOperationError as error:
                if target_project is None:
                    raise ToolError("Unknown project.") from None
                raise ToolError(f"Could not verify target project with Orca: {error}") from None
            try:
                entry = resolve_registered_project_from_snapshot(snapshot, explicit_selector)
            except ProjectOperationError as error:
                raise ToolError(str(error)) from None
            return self._pinned_from_entry(entry, "explicit_order"), True

        # 2. Trustworthy conversation-local choice (never falls back if pinned project disappeared or changed ID).
        if _conversation_has_selection(conv_row):
            try:
                snapshot = self._list_orca_snapshot()
            except ProjectOperationError as error:
                raise ToolError(f"Could not verify conversation project with Orca: {error}") from None
            matched = match_project_by_pinned_identity(
                snapshot,
                repo_id=conv_row["orca_repo_id"],
                project_id=conv_row["orca_project_id"],
                setup_id=conv_row["orca_setup_id"],
                workspace_id=conv_row["orca_workspace_id"],
                workspace_identity_key=conv_row["orca_workspace_identity_key"],
                workspace_selector=conv_row["target_workspace_selector"],
                path=conv_row["target_workspace_path"],
                kind=conv_row["target_kind"],
            )
            if matched is None:
                label = conv_row["target_display_name"] or conv_row["orca_project_id"] or conv_row["orca_repo_id"]
                stored_id = conv_row["orca_project_id"] or conv_row["orca_repo_id"] or "unknown"
                if _snapshot_has_same_path_or_repo(
                    snapshot,
                    path=conv_row["target_workspace_path"],
                    repo_id=conv_row["orca_repo_id"],
                ):
                    raise ToolError(
                        f"Conversation's selected project '{label}' ({stored_id}) no longer matches the current "
                        "Orca registration or workspace identity (stale/replaced registration). "
                        "Call list_orca_projects and select_conversation_project to re-select a registered project, "
                        "or pass an explicit target_project."
                    )
                raise ToolError(
                    f"Conversation's selected project '{label}' ({stored_id}) is no longer registered in Orca; "
                    "call list_orca_projects and select_conversation_project to re-select an available project, "
                    "or pass an explicit target_project."
                )
            if matched.get("availability") == "tool_unavailable":
                raise ToolError(
                    matched.get("unavailable_prompt")
                    or f"Conversation's selected Git project '{matched.get('display_name')}' cannot be verified because Git CLI is unavailable. "
                       "Restore Git availability on PATH (or check any explicit Git override) and refresh or restart Agent Bridge; do not relocate the project."
                )
            if matched.get("availability") != "available" or not matched.get("workspace_selector"):
                raise ToolError(
                    matched.get("relocation_prompt")
                    or f"Conversation's selected project '{matched.get('display_name')}' disappeared on disk; "
                       "relocate it in Orca or call select_conversation_project to re-select another project."
                )
            return self._pinned_from_entry(matched, "conversation_local"), False

        # 3. User global default (`projects-config.json` default_project, else legacy single-workspace fallback).
        try:
            cfg = self._load_projects_config()
        except ProjectOperationError as error:
            raise ToolError(f"Invalid projects configuration: {error}") from None

        if cfg.default_project is not None:
            try:
                snapshot = self._list_orca_snapshot()
            except ProjectOperationError as error:
                raise ToolError(f"Could not verify default project with Orca: {error}") from None
            matched = match_project_by_pinned_identity(
                snapshot,
                repo_id=cfg.default_project.repo_id,
                project_id=cfg.default_project.project_id,
                setup_id=cfg.default_project.setup_id,
                workspace_id=cfg.default_project.workspace_id,
                workspace_identity_key=cfg.default_project.workspace_identity_key,
                workspace_selector=cfg.default_project.workspace_selector,
                path=cfg.default_project.path,
                kind=cfg.default_project.kind,
            )
            if matched is None:
                if _snapshot_has_same_path_or_repo(
                    snapshot,
                    path=cfg.default_project.path,
                    repo_id=cfg.default_project.repo_id,
                ):
                    raise ToolError(
                        f"Configured default project '{cfg.default_project.display_name}' "
                        f"({cfg.default_project.project_id}) no longer matches the current Orca registration or "
                        "workspace identity (stale/replaced registration). Call list_orca_projects and explicitly "
                        "re-select a default project (set_default_project or select_conversation_project), "
                        "or pass an explicit target_project."
                    )
                raise ToolError(
                    f"Configured default project '{cfg.default_project.display_name}' "
                    f"({cfg.default_project.project_id}) is no longer registered in Orca; "
                    "call list_orca_projects and explicitly re-select or relocate a default project, "
                    "or pass an explicit target_project."
                )
            if matched.get("availability") == "tool_unavailable":
                raise ToolError(
                    matched.get("unavailable_prompt")
                    or f"Configured default Git project '{cfg.default_project.display_name}' cannot be verified because Git CLI is unavailable. "
                       "Restore Git availability on PATH (or check any explicit Git override) and refresh or restart Agent Bridge; do not relocate the project."
                )
            if matched.get("availability") != "available" or not matched.get("workspace_selector"):
                raise ToolError(
                    matched.get("relocation_prompt")
                    or f"Configured default project '{cfg.default_project.display_name}' disappeared on disk; "
                       "relocate it in Orca or explicitly re-select another default project."
                )
            return self._pinned_from_entry(matched, "user_default"), False

        # Legacy single-project fallback (`BRIDGE_TEXT_WORKSPACE` with no `projects-config.json` default).
        if self.workspace is None:
            raise ToolError(
                "No default project is selected yet. Call list_orca_projects to inspect registered Orca projects, "
                "pass target_project, call select_conversation_project, or select a default project via orca_projects.py."
            )
        if self.executable.suffix.lower() != ".py":
            try:
                snapshot = self._list_orca_snapshot()
            except ProjectOperationError:
                return self._legacy_workspace_pinned(), False
            matched = match_project_by_pinned_identity(snapshot, path=str(self.workspace))
            if matched is not None:
                if matched.get("availability") == "tool_unavailable":
                    raise ToolError(
                        matched.get("unavailable_prompt")
                        or f"Configured Git workspace '{matched.get('display_name')}' cannot be verified because Git CLI is unavailable. "
                           "Restore Git availability on PATH and refresh or restart Agent Bridge; do not relocate the project."
                    )
                if matched.get("availability") != "available":
                    raise ToolError(
                        matched.get("relocation_prompt")
                        or f"Configured workspace '{matched.get('display_name')}' disappeared on disk; relocate it in Orca."
                    )
                return self._pinned_from_entry(matched, "legacy_workspace_default"), False
        return self._legacy_workspace_pinned(), False

    def _target_matches_row(self, row, pinned: dict, *, explicit_override: bool) -> bool:
        """Verify replay target identity matches ALL durable Orca project/workspace fields pinned on the order."""
        if row["legacy_workspace_status"] == "legacy_terminal_unverified":
            return (
                not explicit_override
                and row["conversation_id"] is None
                and pinned.get("routing_source") == "legacy_workspace_default"
            )

        is_legacy_workspace_row = row["routing_source"] == "legacy_workspace_default"

        for exact_col in ("orca_repo_id", "orca_project_id", "orca_setup_id", "orca_workspace_identity_key"):
            row_val = row[exact_col].strip() if isinstance(row[exact_col], str) else ""
            pin_val = pinned.get(exact_col).strip() if isinstance(pinned.get(exact_col), str) else ""
            if row_val:
                if pin_val != row_val:
                    return False
            elif pin_val and exact_col in ("orca_repo_id", "orca_project_id"):
                if not is_legacy_workspace_row or explicit_override:
                    return False

        row_ws = _normalize_workspace_id(row["orca_workspace_id"])
        pin_ws = _normalize_workspace_id(pinned.get("orca_workspace_id"))
        if row_ws:
            if pin_ws != row_ws:
                return False
        elif pin_ws and (not is_legacy_workspace_row or explicit_override):
            return False

        row_kind = row["target_kind"].strip().lower() if isinstance(row["target_kind"], str) else ""
        pin_kind = pinned.get("target_kind").strip().lower() if isinstance(pinned.get("target_kind"), str) else ""
        if row_kind and pin_kind != row_kind:
            return False

        if row["target_workspace_path"] and pinned.get("target_workspace_path"):
            if canonical_windows_path_key(row["target_workspace_path"]) != canonical_windows_path_key(
                pinned["target_workspace_path"]
            ):
                return False
        elif bool(row["target_workspace_path"]) != bool(pinned.get("target_workspace_path")):
            return False
        elif row["target_workspace_selector"] and pinned.get("target_workspace_selector"):
            if _normalize_selector(row["target_workspace_selector"]) != _normalize_selector(
                pinned["target_workspace_selector"]
            ):
                return False
        elif bool(row["target_workspace_selector"]) != bool(pinned.get("target_workspace_selector")):
            return False
        return True

    def _caller_project_matches_row(self, caller_project: str, row, *, server_project: str) -> bool:
        if caller_project == server_project or caller_project == row["project"]:
            return True
        keys = set(row.keys())
        if "orca_project_id" not in keys:
            return False
        q = caller_project.strip()
        q_low = q.lower()
        for exact_col in ("orca_project_id", "orca_repo_id", "orca_setup_id", "orca_workspace_identity_key"):
            if row[exact_col] and row[exact_col] == q:
                return True
        for ci_col in ("target_mcp_slug", "target_display_name"):
            if row[ci_col] and str(row[ci_col]).lower() == q_low:
                return True
        return False

    def resolve_existing_order(self, caller_project: str, job_id: str, *, server_project: str):
        """Look up an existing order by unique job_id, keeping its original pinned project/workspace identity."""
        if caller_project != server_project:
            try:
                validate_mcp_project_selector(caller_project)
            except ProjectOperationError as error:
                raise ToolError(str(error)) from None
        with self.connection() as db:
            row = db.execute("SELECT * FROM real_job WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            if caller_project != server_project:
                # Preserve `Unknown project.` when caller passes an unknown project name.
                try:
                    snapshot = self._list_orca_snapshot()
                    resolve_registered_project_from_snapshot(snapshot, caller_project)
                except GitUnavailableError:
                    pass
                except ProjectOperationError:
                    raise ToolError("Unknown project.") from None
            raise ToolError("Unknown job.")
        if not self._caller_project_matches_row(caller_project, row, server_project=server_project):
            label = (
                row["target_display_name"]
                or row["target_mcp_slug"]
                or row["orca_project_id"]
                or row["project"]
            )
            try:
                snapshot = self._list_orca_snapshot()
                resolve_registered_project_from_snapshot(snapshot, caller_project)
            except GitUnavailableError:
                pass
            except ProjectOperationError:
                raise ToolError("Unknown project.") from None
            raise ToolError(
                f"Job '{job_id}' belongs to project '{label}', not '{caller_project}'. "
                f"Query or continue it using connector scope '{server_project}' or its own project '{label}'."
            )
        return row

    def confirm_legacy_order(
        self,
        *,
        job_id: str,
        human_confirmed: bool,
        target_project: str | None = None,
        action: Literal["confirm", "cancel"] = "confirm",
        caller_project: str | None = None,
        server_project: str | None = None,
    ) -> dict:
        """Explicitly confirm a target project for, or cancel, an ambiguous held legacy queued order."""
        if human_confirmed is not True:
            raise ToolError("Explicit human confirmation (human_confirmed=true) is required.")
        if action not in {"confirm", "cancel"}:
            raise ToolError("Invalid action; expected 'confirm' or 'cancel'.")

        with self.connection() as db:
            row = db.execute("SELECT * FROM real_job WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise ToolError("Unknown job.")
        if caller_project is not None and server_project is not None:
            if not self._caller_project_matches_row(caller_project, row, server_project=server_project):
                raise ToolError("Unknown project.")

        if action == "cancel":
            if row["legacy_workspace_status"] == "cancelled_legacy":
                return {
                    "job_id": job_id,
                    "status": row["status"],
                    "action": "cancel",
                    "confirmed": True,
                    "replayed": True,
                    "legacy_workspace_status": row["legacy_workspace_status"],
                }
            if row["status"] != "queued" or row["legacy_workspace_status"] != "ambiguous_hold":
                raise ToolError(
                    f"Job '{job_id}' is not a held ambiguous legacy queued order "
                    f"(status={row['status']}, legacy_workspace_status={row['legacy_workspace_status']})."
                )
            cancel_result = {
                "outcome": "failed",
                "reason": "cancelled_ambiguous_legacy_order",
            }
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                fresh = db.execute("SELECT status, legacy_workspace_status FROM real_job WHERE job_id=?", (job_id,)).fetchone()
                if fresh is None or fresh["status"] != "queued" or fresh["legacy_workspace_status"] != "ambiguous_hold":
                    raise ToolError("Legacy order state changed before cancellation.")
                db.execute(
                    """UPDATE real_job
                       SET status='failed', legacy_workspace_status='cancelled_legacy', result_json=?
                       WHERE job_id=?""",
                    (json.dumps(cancel_result, ensure_ascii=False), job_id),
                )
            return {
                "job_id": job_id,
                "status": "failed",
                "action": "cancel",
                "confirmed": True,
                "replayed": False,
                "legacy_workspace_status": "cancelled_legacy",
                "result": cancel_result,
            }

        # Confirm action: resolve verified target project (explicit target_project > user default / legacy workspace).
        eff_server = server_project or row["project"]
        pinned, explicit_override = self._resolve_order_target(
            eff_server,
            server_project=eff_server,
            target_project=target_project,
            conversation_id=None,
        )

        if row["legacy_workspace_status"] == "verified_confirmed":
            if not self._target_matches_row(row, pinned, explicit_override=explicit_override):
                raise ToolError(
                    f"Legacy job '{job_id}' was already confirmed for a different target project/workspace."
                )
            return {
                "job_id": job_id,
                "status": row["status"],
                "action": "confirm",
                "confirmed": True,
                "replayed": True,
                "legacy_workspace_status": row["legacy_workspace_status"],
                "target": target_summary_from_row(row),
            }

        if row["status"] != "queued" or row["legacy_workspace_status"] != "ambiguous_hold":
            raise ToolError(
                f"Job '{job_id}' is not a held ambiguous legacy queued order "
                f"(status={row['status']}, legacy_workspace_status={row['legacy_workspace_status']})."
            )

        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            fresh = db.execute("SELECT * FROM real_job WHERE job_id=?", (job_id,)).fetchone()
            if fresh is None or fresh["status"] != "queued" or fresh["legacy_workspace_status"] != "ambiguous_hold":
                raise ToolError("Legacy order state changed before confirmation.")
            db.execute(
                """UPDATE real_job
                   SET orca_project_id=?, orca_repo_id=?, orca_setup_id=?, orca_workspace_id=?,
                       orca_workspace_identity_key=?, target_workspace_selector=?, target_workspace_path=?,
                       target_display_name=?, target_mcp_slug=?, target_kind=?,
                       routing_source='legacy_confirmed', legacy_workspace_status='verified_confirmed'
                   WHERE job_id=?""",
                (
                    pinned["orca_project_id"],
                    pinned["orca_repo_id"],
                    pinned["orca_setup_id"],
                    pinned["orca_workspace_id"],
                    pinned["orca_workspace_identity_key"],
                    pinned["target_workspace_selector"],
                    pinned["target_workspace_path"],
                    pinned["target_display_name"],
                    pinned["target_mcp_slug"],
                    pinned["target_kind"],
                    job_id,
                ),
            )
            updated = db.execute("SELECT * FROM real_job WHERE job_id=?", (job_id,)).fetchone()
        return {
            "job_id": job_id,
            "status": updated["status"],
            "action": "confirm",
            "confirmed": True,
            "replayed": False,
            "legacy_workspace_status": "verified_confirmed",
            "target": target_summary_from_row(updated),
        }

    def register(self, mcp, project):
        configured_project = project

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
        def list_orca_projects(
            conversation_id: Annotated[str, Field(pattern=CONVERSATION_ID_PATTERN)] | None = None,
            ctx: Context | None = None,
        ) -> dict:
            """List registered local Orca projects, their canonical IDs, availability/relocation status,
            user global default, and (when conversation_id is supplied) this conversation's bound project.
            Never infers a conversation from the MCP connection."""
            reject_unexpected_arguments(ctx, frozenset({"conversation_id"}))
            conv_row = self._get_conversation_row(conversation_id)
            try:
                snapshot = self._list_orca_snapshot()
            except ProjectOperationError as error:
                raise ToolError(f"Could not list Orca projects: {error}") from None

            public_projects = [_public_project_entry(p) for p in snapshot.get("projects", [])]
            cfg = self._load_projects_config()
            global_default = None
            global_source = "none"
            if cfg.default_project is not None:
                matched_def = match_project_by_pinned_identity(
                    snapshot,
                    repo_id=cfg.default_project.repo_id,
                    project_id=cfg.default_project.project_id,
                    setup_id=cfg.default_project.setup_id,
                    workspace_id=cfg.default_project.workspace_id,
                    workspace_identity_key=cfg.default_project.workspace_identity_key,
                    workspace_selector=cfg.default_project.workspace_selector,
                    path=cfg.default_project.path,
                    kind=cfg.default_project.kind,
                )
                if matched_def is not None:
                    global_default = _public_project_entry(matched_def)
                else:
                    global_default = {
                        "project_id": cfg.default_project.project_id,
                        "repo_id": cfg.default_project.repo_id,
                        "setup_id": cfg.default_project.setup_id,
                        "workspace_id": cfg.default_project.workspace_id,
                        "workspace_identity_key": cfg.default_project.workspace_identity_key,
                        "workspace_selector": cfg.default_project.workspace_selector,
                        "display_name": cfg.default_project.display_name,
                        "mcp_project_slug": cfg.default_project.mcp_project_slug,
                        "kind": cfg.default_project.kind,
                        "availability": "disappeared",
                        "needs_relocation": True,
                        "relocation_prompt": (
                            snapshot.get("default_project_relocation_prompt")
                            or f"Configured default project '{cfg.default_project.display_name}' "
                               f"({cfg.default_project.project_id}) no longer matches a registered Orca project; "
                               "explicitly re-select a default project or relocate it."
                        ),
                        "is_configured_default": True,
                    }
                global_source = "user_default"
            elif self.workspace is not None:
                matched_ws = match_project_by_pinned_identity(snapshot, path=str(self.workspace))
                if matched_ws is not None:
                    global_default = _public_project_entry(matched_ws)
                    global_source = "legacy_workspace_default"

            conv_project = None
            if _conversation_has_selection(conv_row):
                matched_conv = match_project_by_pinned_identity(
                    snapshot,
                    repo_id=conv_row["orca_repo_id"],
                    project_id=conv_row["orca_project_id"],
                    setup_id=conv_row["orca_setup_id"],
                    workspace_id=conv_row["orca_workspace_id"],
                    workspace_identity_key=conv_row["orca_workspace_identity_key"],
                    workspace_selector=conv_row["target_workspace_selector"],
                    path=conv_row["target_workspace_path"],
                    kind=conv_row["target_kind"],
                )
                if matched_conv is not None:
                    conv_project = _public_project_entry(matched_conv)
                else:
                    label = conv_row["target_display_name"] or conv_row["orca_project_id"] or conv_row["orca_repo_id"]
                    stored_id = conv_row["orca_project_id"] or conv_row["orca_repo_id"] or "unknown"
                    replaced = _snapshot_has_same_path_or_repo(
                        snapshot,
                        path=conv_row["target_workspace_path"],
                        repo_id=conv_row["orca_repo_id"],
                    )
                    conv_prompt = (
                        f"Conversation's bound project '{label}' ({stored_id}) no longer matches the current "
                        "Orca registration or workspace identity (stale/replaced registration); "
                        "call select_conversation_project to re-select a registered project or pass an explicit target_project."
                        if replaced
                        else f"Conversation's bound project '{label}' ({stored_id}) is no longer registered in Orca; "
                             "call select_conversation_project to re-select an available project or pass an explicit target_project."
                    )
                    conv_project = {
                        "project_id": conv_row["orca_project_id"],
                        "repo_id": conv_row["orca_repo_id"],
                        "setup_id": conv_row["orca_setup_id"],
                        "workspace_id": conv_row["orca_workspace_id"],
                        "workspace_identity_key": conv_row["orca_workspace_identity_key"],
                        "workspace_selector": conv_row["target_workspace_selector"],
                        "display_name": conv_row["target_display_name"],
                        "mcp_project_slug": conv_row["target_mcp_slug"],
                        "kind": conv_row["target_kind"],
                        "availability": "disappeared",
                        "needs_relocation": True,
                        "relocation_prompt": conv_prompt,
                        "is_configured_default": False,
                    }

            effective_default = conv_project if conv_project is not None else global_default
            effective_source = "conversation_local" if conv_project is not None else global_source
            disappeared_count = sum(1 for p in public_projects if p.get("availability") == "disappeared")
            tool_unavailable_count = sum(1 for p in public_projects if p.get("availability") == "tool_unavailable")
            out = {
                "connector_project": configured_project,
                "projects": public_projects,
                "global_default_project": global_default,
                "conversation_id": conversation_id,
                "conversation_project": conv_project,
                "effective_default_project": effective_default,
                "effective_default_source": effective_source,
            }
            if disappeared_count > 0 or tool_unavailable_count > 0 or effective_default is None:
                diag: dict[str, object] = {"disappeared_projects_count": disappeared_count}
                if disappeared_count > 0:
                    diag["relocation_action"] = (
                        "One or more registered Orca projects disappeared or moved on disk; "
                        "restore them or run 'orca_projects.py relocate' to re-bind them."
                    )
                if tool_unavailable_count > 0:
                    diag["tool_unavailable_projects_count"] = tool_unavailable_count
                    diag["git_tooling_action"] = (
                        "One or more registered Git projects could not be verified because Git CLI is unavailable "
                        "or timed out in this Agent Bridge process. Do not relocate or re-register them; "
                        "make Git available on PATH (or check any explicit Git override), then refresh or restart Agent Bridge."
                    )
                if effective_default is None:
                    diag["project_selection_action"] = (
                        "No default project is selected yet. Adopt or create a project via orca_projects.py, "
                        "call select_conversation_project, or pass target_project on dispatch_orca_job."
                    )
                out["diagnostics"] = diag
            return out

        @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=False, openWorldHint=False))
        def select_conversation_project(
            target_project: Annotated[str, Field(min_length=1, max_length=160)] | None = None,
            conversation_id: Annotated[str, Field(pattern=CONVERSATION_ID_PATTERN)] | None = None,
            clear: StrictBool = False,
            ctx: Context | None = None,
        ) -> dict:
            """Bind or switch the conversation-local default Orca project for subsequent new orders in this conversation.
            Omit conversation_id on the first selection in a conversation to receive a server-issued conversation_id;
            reuse that exact conversation_id in later calls within the same conversation. Never changes the global user
            default or already-queued/running orders, never guesses from the MCP connection, and never accepts filesystem paths."""
            reject_unexpected_arguments(ctx, frozenset({"target_project", "conversation_id", "clear"}))
            if clear:
                if target_project is not None:
                    raise ToolError("Do not supply target_project when clear=true.")
                if conversation_id is None:
                    raise ToolError("Provide the existing conversation_id to clear its conversation-local project.")
                self._get_conversation_row(conversation_id)
                now = time.time()
                with self.connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        """UPDATE conversation_defaults
                           SET orca_project_id=NULL, orca_repo_id=NULL, orca_setup_id=NULL,
                               orca_workspace_id=NULL, orca_workspace_identity_key=NULL,
                               target_workspace_selector=NULL, target_workspace_path=NULL,
                               target_display_name=NULL, target_mcp_slug=NULL, target_kind=NULL,
                               updated_at=?
                           WHERE conversation_id=?""",
                        (now, conversation_id),
                    )
                return {
                    "conversation_id": conversation_id,
                    "scope": "conversation_local",
                    "applies_to": "subsequent_new_orders_only",
                    "global_default_changed": False,
                    "cleared": True,
                    "selected_project": None,
                }

            if target_project is None:
                raise ToolError("Provide target_project (a registered Orca project_id, repo_id, workspace_identity_key, or name).")
            if conversation_id is not None:
                self._get_conversation_row(conversation_id)

            try:
                validate_mcp_project_selector(target_project)
                snapshot = self._list_orca_snapshot()
                entry = resolve_registered_project_from_snapshot(snapshot, target_project)
            except ProjectOperationError as error:
                raise ToolError(str(error)) from None

            pinned = self._pinned_from_entry(entry, "conversation_local")
            now = time.time()
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                if conversation_id is None:
                    conv_id = "conv_" + secrets.token_hex(16)
                    db.execute(
                        """INSERT INTO conversation_defaults (
                               conversation_id, orca_project_id, orca_repo_id, orca_setup_id,
                               orca_workspace_id, orca_workspace_identity_key,
                               target_workspace_selector, target_workspace_path,
                               target_display_name, target_mcp_slug, target_kind,
                               created_at, updated_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            conv_id,
                            pinned["orca_project_id"],
                            pinned["orca_repo_id"],
                            pinned["orca_setup_id"],
                            pinned["orca_workspace_id"],
                            pinned["orca_workspace_identity_key"],
                            pinned["target_workspace_selector"],
                            pinned["target_workspace_path"],
                            pinned["target_display_name"],
                            pinned["target_mcp_slug"],
                            pinned["target_kind"],
                            now,
                            now,
                        ),
                    )
                else:
                    conv_id = conversation_id
                    updated = db.execute(
                        """UPDATE conversation_defaults
                           SET orca_project_id=?, orca_repo_id=?, orca_setup_id=?,
                               orca_workspace_id=?, orca_workspace_identity_key=?,
                               target_workspace_selector=?, target_workspace_path=?,
                               target_display_name=?, target_mcp_slug=?, target_kind=?,
                               updated_at=?
                           WHERE conversation_id=?""",
                        (
                            pinned["orca_project_id"],
                            pinned["orca_repo_id"],
                            pinned["orca_setup_id"],
                            pinned["orca_workspace_id"],
                            pinned["orca_workspace_identity_key"],
                            pinned["target_workspace_selector"],
                            pinned["target_workspace_path"],
                            pinned["target_display_name"],
                            pinned["target_mcp_slug"],
                            pinned["target_kind"],
                            now,
                            conv_id,
                        ),
                    ).rowcount
                    if updated == 0:
                        raise ToolError("Unknown or unverified conversation_id.")

            return {
                "conversation_id": conv_id,
                "scope": "conversation_local",
                "applies_to": "subsequent_new_orders_only",
                "global_default_changed": False,
                "cleared": False,
                "selected_project": {
                    "project_id": pinned["orca_project_id"],
                    "repo_id": pinned["orca_repo_id"],
                    "setup_id": pinned["orca_setup_id"],
                    "workspace_id": pinned["orca_workspace_id"],
                    "workspace_identity_key": pinned["orca_workspace_identity_key"],
                    "workspace_selector": pinned["target_workspace_selector"],
                    "display_name": pinned["target_display_name"],
                    "mcp_project_slug": pinned["target_mcp_slug"],
                    "kind": pinned["target_kind"],
                },
            }

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
        def list_orca_agents(
            agent: AgentId | None = None,
            include_models: StrictBool = False,
            ctx: Context | None = None,
        ) -> dict:
            """List the agents this Orca host can start now, read live from the installed Orca (`orca agent installed`).
            Use a listed id as dispatch_orca_job agent. Pass agent=<id> to check a single id, including whether Orca
            recognizes an id that is not startable here. include_models=true adds the model ids and effort levels Orca
            accepts for each listed agent at worker launch (model_selection='unsupported' means omit model and effort).
            Read-only; works the same for every MCP client, with or without Mammouth delivery."""
            reject_unexpected_arguments(ctx, frozenset({"agent", "include_models"}))
            catalog = self.agent_catalog
            response: dict[str, object] = {
                "source": {
                    "kind": "orca_cli",
                    "orca_version": catalog.orca_version(),
                    "agents_command": "orca agent installed --json",
                    "models_command": "orca agent models --agent <id> --json",
                },
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "bridge_default_agent": None,
                "limits": [
                    "Lists agents Orca reports as installed and enabled on this host; Orca has no command that "
                    "enumerates every agent it recognizes, so pass agent=<id> to check one id.",
                    "startable_on_host does not prove sign-in or quota; those are only known when Orca launches the worker.",
                    "Omitting model and effort keeps the agent's own configured default; Bridge never picks one.",
                ],
            }
            try:
                installed = catalog.installed()
            except AgentDiscoveryError as error:
                response.update({"discovery": "unavailable", "agents": [], **error.as_dict()})
                return response
            response["discovery"] = "available"
            listed = [{**entry, "status": "startable_on_host"} for entry in installed]
            if agent is not None:
                match = next((entry for entry in listed if entry["id"] == agent), None)
                if match is None:
                    response["checked_agent"] = {"id": agent, **catalog.recognition(agent)}
                else:
                    response["checked_agent"] = dict(match)
                listed = [match] if match is not None else []
            if include_models:
                for entry in listed:
                    try:
                        entry["model_options"] = catalog.model_catalog(entry["id"])
                    except AgentDiscoveryError as error:
                        entry["model_options"] = {"model_selection": "unconfirmed", **error.as_dict()}
                if agent is not None and listed:
                    response["checked_agent"] = dict(listed[0])
            response["agents"] = listed
            return response

        @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=True))
        def dispatch_orca_job(
            project: str,
            idempotency_key: Annotated[str, Field(pattern=KEY_PATTERN)],
            agent: AgentId,
            task_body: Annotated[str, Field(min_length=1, max_length=3000)],
            model: LaunchOption | None = None,
            effort: LaunchOption | None = None,
            delivery_mode: DeliveryMode = DELIVERY_MODE_PULL,
            target_project: Annotated[str, Field(min_length=1, max_length=160)] | None = None,
            conversation_id: Annotated[str, Field(pattern=CONVERSATION_ID_PATTERN)] | None = None,
            isolation_mode: Literal["shared", "worktree"] = "shared",
            target_branch: Annotated[str, Field(min_length=1, max_length=160)] | None = None,
            ctx: Context | None = None,
        ) -> dict:
            """Queue the exact task body through Orca, pinning the verified Orca project and workspace to the order.
            Project precedence: explicit target_project (or non-connector project) > trustworthy conversation_id choice > user global default.
            One-off explicit overrides never modify conversation or global defaults; invalid explicit selections fail closed without fallback.
            Generic clients without a server-issued conversation_id must pass target_project or omit it to use the user default.
            Client-supplied filesystem paths are rejected. Reuse the key and all choices (including target_project, conversation_id, and delivery_mode) on retry.
            Use delivery_mode='pull' (default) to retrieve status and full report by job_id via get_orca_job with no browser work.
            Use delivery_mode='mammouth_origin_chat' only from a configured Mammouth chat on a Mammouth-enabled server to emit a one-time origin_proof for single original-chat notification.
            isolation_mode='worktree' explicitly opts this confirmed dispatch into an Orca-owned child worktree and server-generated work branch; shared remains the backward-compatible default.
            target_branch may name only the branch already checked out in the original workspace; Bridge never accepts a repository path or silently checks out another target.
            agent must be an id that list_orca_agents reports as startable on this Orca host; omit model and effort to use the
            agent's own default, or pass a model (and optionally effort) listed by list_orca_agents(include_models=true).
            Unavailable agents, models or efforts are refused; Bridge never substitutes another agent or model."""
            reject_unexpected_arguments(
                ctx,
                frozenset(
                    {
                        "project",
                        "idempotency_key",
                        "agent",
                        "task_body",
                        "model",
                        "effort",
                        "delivery_mode",
                        "target_project",
                        "conversation_id",
                        "isolation_mode",
                        "target_branch",
                    }
                ),
            )
            if effort and not model:
                raise ToolError("An explicit effort requires a model.")
            if not task_body.strip() or "\x00" in task_body:
                raise ToolError("Empty or invalid work order.")
            if delivery_mode not in VALID_DELIVERY_MODES:
                raise ToolError("Invalid delivery_mode; expected 'pull' or 'mammouth_origin_chat'.")
            if isolation_mode not in VALID_ISOLATION_MODES:
                raise ToolError("Invalid isolation_mode; expected 'shared' or 'worktree'.")
            if isolation_mode == "shared" and target_branch is not None:
                raise ToolError("target_branch is valid only with isolation_mode='worktree'.")
            active_delivery = self.refresh_delivery_config(
                raise_on_error=(delivery_mode == DELIVERY_MODE_MAMMOUTH)
            )
            if delivery_mode == DELIVERY_MODE_MAMMOUTH and active_delivery is None:
                raise ToolError(
                    "Automatic Mammouth origin-chat delivery is disabled on this server; use delivery_mode='pull'."
                )
            pinned, explicit_override = self._resolve_order_target(
                project,
                server_project=configured_project,
                target_project=target_project,
                conversation_id=conversation_id,
            )
            with self.connection() as db:
                replay = db.execute("SELECT 1 FROM real_job WHERE request_key=?", (idempotency_key,)).fetchone()
            if replay is None:
                # New orders only: a replay of an accepted key stays readable even if the agent was removed later.
                self._validate_agent_selection(agent, model, effort)
            job_id = uuid4().hex
            base_branch = base_commit = work_branch = review_status = None
            if isolation_mode == "worktree":
                current_branch = str(pinned.get("branch") or "").removeprefix("refs/heads/")
                try:
                    if pinned.get("target_kind") != "git" or not pinned.get("orca_repo_id"):
                        raise ToolError(
                            "Isolated worktree jobs require a registered Git project with a stable Orca repo ID."
                        )
                    if not pinned.get("worktree_branching_ready"):
                        raise ToolError(
                            "The original Orca workspace is not ready for isolated branching; inspect its Git and branch identity."
                        )
                    if not current_branch:
                        raise ToolError("The original workspace has no identifiable current branch.")
                    validate_branch_name(current_branch)
                    if target_branch is not None:
                        validate_branch_name(target_branch)
                        if target_branch != current_branch:
                            raise ToolError(
                                "target_branch must be the branch already checked out in the original workspace; "
                                "Bridge will not silently check out another target."
                            )
                    base_branch = target_branch or current_branch
                    base_commit = str(pinned.get("git_head") or "")
                    if not re.fullmatch(r"[0-9a-fA-F]{40}", base_commit):
                        raise ToolError("The original workspace has no valid pinned base commit.")
                    base_commit = base_commit.lower()
                except ProjectOperationError as exc:
                    raise ToolError(str(exc)) from exc
                work_branch = f"agent-bridge/job-{job_id}"
                review_status = "created"
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                proof = secrets.token_hex(32) if delivery_mode == DELIVERY_MODE_MAMMOUTH else None
                created = db.execute(
                    """INSERT INTO real_job (
                           job_id, project, request_key, body, status, origin_proof,
                           agent, model, effort, delivery_mode,
                           orca_project_id, orca_repo_id, orca_setup_id, orca_workspace_id,
                           orca_workspace_identity_key, target_workspace_selector, target_workspace_path,
                           target_display_name, target_mcp_slug, target_kind,
                           routing_source, conversation_id, legacy_workspace_status,
                           isolation_mode, target_branch, base_branch, base_commit, work_branch, review_status
                       ) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL,
                                 ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(request_key) DO NOTHING""",
                    (
                        job_id,
                        project,
                        idempotency_key,
                        task_body,
                        proof,
                        agent,
                        model,
                        effort,
                        delivery_mode,
                        pinned["orca_project_id"],
                        pinned["orca_repo_id"],
                        pinned["orca_setup_id"],
                        pinned["orca_workspace_id"],
                        pinned["orca_workspace_identity_key"],
                        pinned["target_workspace_selector"],
                        pinned["target_workspace_path"],
                        pinned["target_display_name"],
                        pinned["target_mcp_slug"],
                        pinned["target_kind"],
                        pinned["routing_source"],
                        conversation_id,
                        isolation_mode,
                        base_branch if isolation_mode == "worktree" else None,
                        base_branch,
                        base_commit,
                        work_branch,
                        review_status,
                    ),
                ).rowcount
                row = db.execute("SELECT * FROM real_job WHERE request_key=?", (idempotency_key,)).fetchone()
                if created == 0:
                    if row["legacy_workspace_status"] == "ambiguous_hold":
                        raise ToolError(
                            f"Key already bound to held legacy queued job '{row['job_id']}', which requires "
                            "confirmation via confirm_legacy_orca_job before dispatch."
                        )
                    if tuple(row[k] for k in ("body", "project", "agent", "model", "effort")) != (
                        task_body, project, agent, model, effort
                    ):
                        raise ToolError("Key already bound to different work.")
                    if row["delivery_mode"] != delivery_mode:
                        raise ToolError(
                            f"Key already bound to delivery_mode '{row['delivery_mode']}', not '{delivery_mode}'."
                        )
                    if row["isolation_mode"] != isolation_mode or row["target_branch"] != (
                        base_branch if isolation_mode == "worktree" else None
                    ):
                        raise ToolError("Key already bound to a different isolation mode or target branch.")
                    if row["conversation_id"] != conversation_id:
                        raise ToolError("Key already bound to a different conversation.")
                    if not self._target_matches_row(row, pinned, explicit_override=explicit_override):
                        raise ToolError("Key already bound to a different target project/workspace.")
                receipt = {
                    "job_id": row["job_id"],
                    "status": row["status"],
                    "delivery_mode": row["delivery_mode"],
                    "target": target_summary_from_row(row),
                    "routing_source": row["routing_source"],
                    **isolation_summary_from_row(row),
                }
                if row["conversation_id"]:
                    receipt["conversation_id"] = row["conversation_id"]
                if created and proof:
                    receipt["origin_proof"] = proof
                return receipt

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
        def get_orca_job(
            project: str,
            job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
            ctx: Context | None = None,
        ) -> dict:
            """Get the worker's full report by unique job_id. Always inspects the original order's pinned
            project and workspace regardless of current default or active conversation. Return result.report
            verbatim, including the last line. Includes delivery_mode, pinned target metadata, legacy hold
            status when applicable, and truthful continuation/linked follow-up lineage."""
            reject_unexpected_arguments(ctx, frozenset({"project", "job_id"}))
            row = self.resolve_existing_order(project, job_id, server_project=configured_project)
            response = {
                "job_id": job_id,
                "project": row["project"],
                "status": row["status"],
                "delivery_mode": row["delivery_mode"],
                "target": target_summary_from_row(row),
                "routing_source": row["routing_source"],
                **isolation_summary_from_row(row),
                "result": json.loads(row["result_json"] or "null"),
            }
            response["agent_selection"] = agent_selection_from_row(row)
            if row["conversation_id"]:
                response["conversation_id"] = row["conversation_id"]
            if row["legacy_workspace_status"] == "ambiguous_hold":
                response["held_for_confirmation"] = True
                response["confirmation_required"] = True
                response["legacy_workspace_status"] = "ambiguous_hold"
                response["confirmation_reason"] = (
                    "Legacy queued order lacks verified workspace provenance; call confirm_legacy_orca_job "
                    "with human_confirmed=true to pin a target project or cancel before dispatch."
                )
            elif row["legacy_workspace_status"] is not None:
                response["legacy_workspace_status"] = row["legacy_workspace_status"]

            if row["status"] == "running":
                launch_obj = None
                if row["launch_json"]:
                    try:
                        parsed_launch = json.loads(row["launch_json"])
                        if isinstance(parsed_launch, dict):
                            launch_obj = parsed_launch
                    except ValueError:
                        launch_obj = None
                if launch_obj is not None:
                    worker_show_obj = None
                    if (
                        launch_obj.get("blockedReason")
                        or launch_obj.get("state") == "starting"
                    ) and isinstance(launch_obj.get("dispatchId"), str) and launch_obj["dispatchId"].strip():
                        try:
                            worker_show_obj = self.orca(
                                "orchestration", "worker-show", "--dispatch", launch_obj["dispatchId"].strip()
                            )
                        except Exception:
                            worker_show_obj = None
                    worker_diag = extract_worker_diagnostic(
                        launch_obj,
                        worker_show=worker_show_obj,
                        agent=row["agent"],
                    )
                    if worker_diag is not None:
                        response["worker_state"] = worker_diag

            from text_continuation import get_job_continuation_summary

            continuation = get_job_continuation_summary(self, row["project"], job_id)
            if continuation is not None:
                response["continuation"] = continuation
            if row["delivery_mode"] == DELIVERY_MODE_MAMMOUTH:
                origin_delivery = self.origin_delivery_status(row)
                if origin_delivery is not None:
                    response["origin_delivery"] = origin_delivery
            return response

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
        def get_orca_job_diff(
            project: str,
            job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
            ctx: Context | None = None,
        ) -> dict:
            """Return the job-ID-scoped complete Git diff and exact review revision for an isolated order.
            Orca verifies child identity; a temporary Git index includes tracked, staged, dirty, and untracked content.
            Shared and legacy jobs retain their existing behavior and return supported=false."""
            reject_unexpected_arguments(ctx, frozenset({"project", "job_id"}))
            return self.get_worktree_diff(project, job_id, configured_project)

        @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=True))
        def revise_orca_worktree_job(
            project: str,
            job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
            idempotency_key: Annotated[str, Field(pattern=KEY_PATTERN)],
            expected_revision: Annotated[str, Field(pattern=r"[0-9a-f]{64}")],
            instruction: Annotated[str, Field(min_length=1, max_length=3000)],
            human_confirmed: StrictBool = False,
            ctx: Context | None = None,
        ) -> dict:
            """Explicitly send revision instructions to the original Orca dispatch in the same owned child worktree."""
            reject_unexpected_arguments(ctx, frozenset({"project", "job_id", "idempotency_key", "expected_revision", "instruction", "human_confirmed"}))
            return self.revise_worktree_job(
                project, job_id, idempotency_key, expected_revision, instruction, human_confirmed, configured_project
            )

        @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=True))
        def approve_orca_worktree_job(
            project: str,
            job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
            idempotency_key: Annotated[str, Field(pattern=KEY_PATTERN)],
            expected_revision: Annotated[str, Field(pattern=r"[0-9a-f]{64}")],
            human_confirmed: StrictBool = False,
            ctx: Context | None = None,
        ) -> dict:
            """Explicitly approve and merge only expected_revision after fresh identity, clean-target, and conflict checks.
            A changed tree, moved/dirty target, or conflict leaves the original target unchanged; completion is never approval."""
            reject_unexpected_arguments(ctx, frozenset({"project", "job_id", "idempotency_key", "expected_revision", "human_confirmed"}))
            return self.approve_worktree_job(project, job_id, idempotency_key, expected_revision, human_confirmed, configured_project)

        @mcp.tool(annotations=ToolAnnotations(destructiveHint=True, idempotentHint=True, openWorldHint=True))
        def discard_orca_worktree_job(
            project: str,
            job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
            idempotency_key: Annotated[str, Field(pattern=KEY_PATTERN)],
            expected_revision: Annotated[str, Field(pattern=r"[0-9a-f]{64}")],
            human_confirmed: StrictBool = False,
            ctx: Context | None = None,
        ) -> dict:
            """Explicitly discard only this job's recorded Orca child worktree at expected_revision; never touch its original target."""
            reject_unexpected_arguments(ctx, frozenset({"project", "job_id", "idempotency_key", "expected_revision", "human_confirmed"}))
            return self.discard_worktree_job(project, job_id, idempotency_key, expected_revision, human_confirmed, configured_project)

        @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=True))
        def refresh_orca_worktree_job(
            project: str,
            job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
            idempotency_key: Annotated[str, Field(pattern=KEY_PATTERN)],
            expected_revision: Annotated[str, Field(pattern=r"[0-9a-f]{64}")],
            human_confirmed: StrictBool = False,
            ctx: Context | None = None,
        ) -> dict:
            """Explicitly rebase this job's reviewed content onto the target branch's current commit inside the
            same recorded Orca child worktree. Returns the new base, target and resulting diff with a new revision;
            approvals for any earlier revision are rejected. Conflicts leave the child, its work and the target unchanged.
            The target is never modified by refresh."""
            reject_unexpected_arguments(ctx, frozenset({"project", "job_id", "idempotency_key", "expected_revision", "human_confirmed"}))
            return self.refresh_worktree_job(project, job_id, idempotency_key, expected_revision, human_confirmed, configured_project)

        @mcp.tool(annotations=ToolAnnotations(destructiveHint=True, idempotentHint=True, openWorldHint=True))
        def cleanup_orca_worktree_job(
            project: str,
            job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
            idempotency_key: Annotated[str, Field(pattern=KEY_PATTERN)],
            human_confirmed: StrictBool = False,
            ctx: Context | None = None,
        ) -> dict:
            """After a merge, remove only this job's verified Orca child worktree without force.
            Refuses when the child changed since the merge (edits, untracked or ignored files, new commits) or when
            Orca's live identity differs from the recorded child. The work branch is kept; retries never repeat removal."""
            reject_unexpected_arguments(ctx, frozenset({"project", "job_id", "idempotency_key", "human_confirmed"}))
            return self.cleanup_worktree_job(project, job_id, idempotency_key, human_confirmed, configured_project)

        @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True, openWorldHint=True))
        def confirm_legacy_orca_job(
            project: str,
            job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
            human_confirmed: StrictBool,
            target_project: Annotated[str, Field(min_length=1, max_length=160)] | None = None,
            action: Literal["confirm", "cancel"] = "confirm",
            ctx: Context | None = None,
        ) -> dict:
            """Confirm a verified target Orca project for, or cancel, an ambiguous legacy queued order held
            during migration before dispatch. Requires explicit human_confirmed=true; never accepts filesystem paths."""
            reject_unexpected_arguments(
                ctx,
                frozenset({"project", "job_id", "human_confirmed", "target_project", "action"}),
            )
            return self.confirm_legacy_order(
                job_id=job_id,
                human_confirmed=human_confirmed,
                target_project=target_project,
                action=action,
                caller_project=project,
                server_project=configured_project,
            )

        from text_continuation import register_continuation_tools

        register_continuation_tools(mcp, self, configured_project)

    @staticmethod
    def _orca_env() -> dict:
        scrubbed_keys = {
            "ORCA_MCP_BEARER_TOKEN",
            "PYTHONPATH",
            "ORCA_PAIRING_CODE",
            "ORCA_REMOTE_PAIRING",
            "ORCA_ENVIRONMENT",
            "ORCA_AGENT_SESSION_ID",
            "ORCA_AGENT_SESSION_SPAWN_TOKEN",
            "ORCA_TERMINAL_HANDLE",
            "ORCA_STRUCTURED_SESSION",
        }
        return {k: v for k, v in os.environ.items() if k not in scrubbed_keys}

    def _orca_query(self, args: tuple, timeout: int) -> dict:
        """Read-only Orca CLI query for agent discovery; every failure becomes an OrcaCommandError."""
        exe = self._refresh_orca_executable()
        if _is_reparse_entry(exe) or not exe.is_file():
            raise OrcaCommandError("orca_executable_missing", message=f"Orca CLI not found at '{exe}'")
        try:
            result = subprocess.run(
                [str(exe), *args, "--environment", "local", "--json"],
                capture_output=True,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                env=self._orca_env(),
            )
        except FileNotFoundError:
            raise OrcaCommandError("orca_executable_missing", message=f"Orca CLI not found at '{exe}'") from None
        except subprocess.TimeoutExpired:
            raise OrcaCommandError("orca_timeout", message=f"No reply within {timeout}s") from None
        except OSError as error:
            raise OrcaCommandError("orca_unavailable", message=type(error).__name__) from None
        try:
            reply = json.loads(result.stdout.decode("utf-8-sig"))
        except ValueError:
            raise OrcaCommandError("orca_output_invalid", message="Orca reply was not JSON") from None
        if not isinstance(reply, dict):
            raise OrcaCommandError("orca_output_invalid", message="Orca reply was not a JSON object")
        if not reply.get("ok"):
            error = reply.get("error") if isinstance(reply.get("error"), dict) else {}
            raise OrcaCommandError(
                error.get("code") if isinstance(error.get("code"), str) else "orca_unavailable",
                message=error.get("message") if isinstance(error.get("message"), str) else None,
                data=error.get("data"),
            )
        return reply.get("result") if isinstance(reply.get("result"), dict) else {}

    def _validate_agent_selection(self, agent: str, model: str | None, effort: str | None) -> dict:
        """Accept a new order only for an agent Orca lists as startable, and model/effort only as Orca accepts them.

        Raises ToolError with an actionable reason; never substitutes another agent or model.
        """
        try:
            installed = self.agent_catalog.installed()
        except AgentDiscoveryError as error:
            raise ToolError(
                f"Cannot verify agent '{agent}' because Orca agent discovery is unavailable "
                f"({error.code}): {error.reason} {error.action} Nothing was queued."
            ) from None
        ids = [entry["id"] for entry in installed]
        if agent not in ids:
            known = self.agent_catalog.recognition(agent)
            raise ToolError(
                f"Agent '{agent}' is not startable through Orca on this host ({known['status']}: "
                f"{known.get('reason') or 'no detail'}). Startable now: {', '.join(ids) or 'none'}. "
                "Call list_orca_agents and choose one; nothing was queued and no other agent was substituted."
            )
        if model is None:
            return {"agent": agent, "model_source": "agent_default"}
        try:
            catalog = self.agent_catalog.model_catalog(agent)
        except AgentDiscoveryError as error:
            raise ToolError(
                f"Cannot verify model '{model}' for agent '{agent}' ({error.code}): {error.reason} "
                "Retry, or omit model and effort to use the agent's own default. Nothing was queued."
            ) from None
        if catalog.get("model_selection") == "unsupported":
            raise ToolError(
                f"Orca does not accept an explicit model for agent '{agent}' at worker launch. "
                "Omit model and effort to use the agent's own configured default. Nothing was queued."
            )
        models = catalog.get("models") or []
        if not models:
            raise ToolError(
                f"Orca reported no selectable models for agent '{agent}'; omit model and effort. Nothing was queued."
            )
        chosen = next((m for m in models if m["id"] == model), None)
        if chosen is None:
            listed = ", ".join(m["id"] for m in models[:20])
            raise ToolError(
                f"Model '{model}' is not in Orca's model list for agent '{agent}' ({listed}). "
                "Call list_orca_agents with include_models=true. Nothing was queued."
            )
        if effort is not None and effort not in chosen["efforts"]:
            allowed = ", ".join(chosen["efforts"]) or "none"
            raise ToolError(
                f"Effort '{effort}' is not accepted for {agent} model '{model}' (allowed: {allowed}). Nothing was queued."
            )
        return {"agent": agent, "model_source": "explicit"}

    def _verify_agent_before_launch(self, row) -> None:
        """Re-check, right before any Orca launch side effect, that the order's agent is still startable."""
        agent = row["agent"]
        try:
            ids = [entry["id"] for entry in self.agent_catalog.installed()]
        except AgentDiscoveryError as error:
            raise AgentLaunchBlocked(
                {
                    **error.as_dict(),
                    "agent": agent,
                    "worker_started": False,
                    "reason": f"Could not confirm agent '{agent}' with Orca before launch: {error.reason}",
                    "action": error.action + " Then dispatch a new order; nothing was started for this one.",
                }
            ) from None
        if agent not in ids:
            known = self.agent_catalog.recognition(agent)
            raise AgentLaunchBlocked(
                {
                    "diagnostic_code": "agent_unavailable",
                    "agent": agent,
                    "agent_status": known["status"],
                    "available_agents": ids,
                    "worker_started": False,
                    "reason": f"Agent '{agent}' is no longer startable through Orca on this host ({known['status']}).",
                    "action": "Re-enable or install the agent in Orca, or dispatch a new order with an agent from "
                              "list_orca_agents. No other agent was started for this order.",
                }
            )

    def orca(self, *args):
        exe = self._refresh_orca_executable()
        if _is_reparse_entry(exe) or not exe.is_file():
            raise OrcaCommandError("orca_executable_missing", message=f"Orca CLI not found at '{exe}'")
        try:
            result = subprocess.run(
                [str(exe), *args, "--environment", "local", "--json"],
                capture_output=True,
                timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                env=self._orca_env(),
            )
        except FileNotFoundError:
            raise OrcaCommandError("orca_executable_missing", message=f"Orca CLI not found at '{exe}'") from None
        except subprocess.TimeoutExpired:
            raise OrcaCommandError("orca_timeout", message="Timed out waiting for Orca CLI") from None
        except OSError as error:
            raise OrcaCommandError("orca_unavailable", message=type(error).__name__) from None
        try:
            reply = json.loads(result.stdout.decode("utf-8-sig"))
        except ValueError:
            raise OrcaCommandError("orca_output_invalid", message="Orca reply was not JSON") from None
        if not isinstance(reply, dict):
            raise OrcaCommandError("orca_output_invalid", message="Orca reply was not a JSON object")
        if not reply.get("ok"):
            error = reply.get("error") or {}
            if args[:2] == ("orchestration", "worker-start") and error.get("code") in {
                "invalid_argument", "capability_unsupported"
            }:
                raise LaunchRefused(str(error.get("message") or error["code"])[:500])
            code = error.get("code") if isinstance(error, dict) and isinstance(error.get("code"), str) else "orca_unavailable"
            if isinstance(error, dict) and orca_missing_git(args, error.get("message")):
                raise OrcaCommandError("orca_git_unavailable", message=ORCA_GIT_ACTION)
            raise OrcaCommandError(
                code,
                message=error.get("message") if isinstance(error, dict) and isinstance(error.get("message"), str) else None,
                data=error.get("data") if isinstance(error, dict) else None,
                result=reply.get("result"),
            )
        return reply["result"]

    def next_order(self):
        # A process crash releases this lease. The queue and inbox remain usable
        # during a CLI call because this is a separate SQLite database.
        with closing(sqlite3.connect(self.directory / "worker-lease.sqlite3", timeout=0)) as lease:
            try:
                lease.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return
                raise
            self.advance_order()

    def advance_order(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT * FROM real_job
                   WHERE status = 'running'
                      OR (
                          status = 'queued'
                          AND COALESCE(legacy_workspace_status, '') <> 'ambiguous_hold'
                          AND target_workspace_selector IS NOT NULL
                          AND TRIM(target_workspace_selector) <> ''
                      )
                   ORDER BY status = 'queued', rowid LIMIT 1"""
            ).fetchone()
            if row is None:
                return
            if row["status"] == "queued":
                db.execute("UPDATE real_job SET status='running' WHERE job_id=?", (row["job_id"],))

        folder = self.directory / row["job_id"]
        if row["status"] == "queued":
            try:
                self.launch(row, folder)
            except AgentLaunchBlocked as error:
                self.finish(row, "failed", {"outcome": "failed", "error_type": "AgentUnavailable", **error.details})
            except LaunchRefused as error:
                self.finish(row, "failed", {"outcome": "failed", "error_type": "LaunchRefused", "reason": str(error)})
            except GitUnavailableError as error:
                details: dict[str, object] = {
                    "outcome": "failed",
                    "error_type": "GitUnavailableError",
                    "diagnostic_code": error.details.get("reason") or error.code,
                    "needs_relocation": False,
                    "reason": str(error),
                    "action": error.details.get("action")
                    or (
                        "Install or restore Git CLI on PATH (or check any explicit Git override), "
                        "then refresh or restart Agent Bridge. Do not relocate existing Git projects."
                    ),
                }
                pinned_summary = target_summary_from_row(row)
                if pinned_summary is not None:
                    details["target"] = pinned_summary
                self.finish(row, "failed", details)
            except PreLaunchIdentityMismatchError as error:
                details: dict[str, object] = {
                    "outcome": "failed",
                    "error_type": "WorkspaceMismatchError",
                    "needs_relocation": True,
                    "reason": str(error),
                }
                pinned_summary = target_summary_from_row(row)
                if pinned_summary is not None:
                    details["target"] = pinned_summary
                self.finish(row, "failed", details)
            except WorkspaceMismatchError as error:
                details = {
                    "outcome": "unknown",
                    "error_type": "WorkspaceMismatchError",
                    "needs_relocation": True,
                    "reason": str(error),
                }
                pinned_summary = target_summary_from_row(row)
                if pinned_summary is not None:
                    details["target"] = pinned_summary
                self.finish(row, "unknown", details)
            except OrcaCommandError as error:
                details: dict[str, object] = {
                    "outcome": "unknown",
                    "error_type": "OrcaCommandError",
                    "error_code": error.code,
                }
                err_data = error.data if isinstance(error.data, dict) else {}
                if error.code in {"selector_not_found", "worktree_not_found", "workspace_not_found", "repo_not_found"}:
                    details["diagnostic_code"] = "workspace_missing_or_moved"
                    details["needs_relocation"] = True
                    details["reason"] = (
                        "Pinned Orca workspace is unregistered or disappeared/moved on disk; "
                        "register or relocate the project in Orca."
                    )
                    details["action"] = (
                        "Restore the project directory or relocate it via 'orca_projects.py relocate' / Orca UI, "
                        "then dispatch a new order."
                    )
                    pinned_summary = target_summary_from_row(row)
                    if pinned_summary is not None:
                        details["target"] = pinned_summary
                elif error.code == "orca_git_unavailable":
                    details.update(diagnostic_code=error.code, needs_relocation=False,
                                   reason="Orca could not start Git.", action=ORCA_GIT_ACTION)
                elif error.code == "orca_executable_missing":
                    details["diagnostic_code"] = "orca_executable_missing"
                    details["reason"] = f"Orca CLI executable disappeared or was not found at '{self.executable}'."
                    details["action"] = (
                        "Reinstall Orca from https://orca.dev/download or update the orca.exe path in Agent Bridge "
                        "Tray Settings / 'user_config.py set-orca', then dispatch a new order."
                    )
                elif error.code in {"runtime_unavailable", "remote_runtime_unavailable", "not_running", "orca_unavailable", "orca_timeout"}:
                    details["diagnostic_code"] = "orca_runtime_unavailable"
                    details["reason"] = "Local Orca runtime is not running or unreachable."
                    details["action"] = "Start Orca for this Windows user, verify 'orca status', and retry."
                elif (
                    error.code in {"agent_readiness_timeout", "agent_not_ready", "agent_not_installed"}
                    or err_data.get("failedStage") == "agent_readiness"
                    or (isinstance(err_data.get("blockedReason"), str) and err_data["blockedReason"].strip())
                ):
                    blocked_reason = (
                        err_data.get("blockedReason").strip()
                        if isinstance(err_data.get("blockedReason"), str) and err_data["blockedReason"].strip()
                        else None
                    )
                    details["diagnostic_code"] = "agent_login_or_readiness_failed"
                    if blocked_reason:
                        details["blocked_reason"] = blocked_reason
                    details["interactive_login_required"] = bool(
                        blocked_reason and "interactive" in blocked_reason.lower()
                    ) or error.code == "agent_readiness_timeout"
                    details["reason"] = (
                        f"Agent '{row['agent']}' did not become ready ({error.code}"
                        + (f", {blocked_reason}" if blocked_reason else "")
                        + ")."
                    )
                    details["action"] = (
                        f"Verify the '{row['agent']}' CLI is installed for this Windows user and complete "
                        "interactive sign-in in Orca or the agent CLI before dispatching again."
                    )
                self.finish(row, "unknown", details)
            except Exception as error:
                self.finish(row, "unknown", {"outcome": "unknown", "error_type": type(error).__name__})
            return
        try:
            # Read intact launch receipts from the original fixed-text service too.
            raw = row["launch_json"]
            if not raw:
                legacy_launch = folder / "launch.json"
                if _is_reparse_entry(legacy_launch):
                    raise ValueError("Symlink launch receipt refused")
                raw = legacy_launch.read_text(encoding="utf-8")
            launch = json.loads(raw)
            ids = tuple(launch[k] for k in ("runId", "taskId", "dispatchId"))
            if not all(isinstance(value, str) and value for value in ids):
                raise ValueError("Incomplete launch")
        except (OSError, ValueError, KeyError, TypeError):
            self.finish(row, "unknown", {"outcome": "unknown", "error_type": "UnverifiedLaunch"})
            return
        try:
            result = self.read_report(row, *ids)
        except Exception as error:
            log.warning("Orca inbox temporarily unavailable for %s (%s)", row["job_id"], type(error).__name__)
            return
        if result is not None:
            self.finish(row, "completed" if result["outcome"] == "succeeded" else "failed", result)
            if launch.get("coordinator"):
                self.close_coordinator(launch["coordinator"])

    def finish(self, row, status, result):
        # Review state is decided from the persisted row, never a caller's partial or stale copy.
        with self.connection() as db:
            stored = db.execute("SELECT * FROM real_job WHERE job_id=?", (row["job_id"],)).fetchone()
        if stored is None:
            raise ToolError("Unknown job; refusing to record a result.")
        row = stored
        review_status = row["review_status"]
        review_revision = row["review_revision"]
        if (
            row["isolation_mode"] == "worktree"
            and status in {"completed", "failed"}
            and review_status not in {"merged", "discarded"}
        ):
            try:
                snapshot = self._review_snapshot(row, include_diff=False)
            except Exception as error:
                review_status = "review_error"
                log.warning("Could not snapshot isolated job %s (%s)", row["job_id"], type(error).__name__)
            else:
                review_status = "review_pending"
                review_revision = snapshot["revision"]
        with self.connection() as db:
            db.execute(
                "UPDATE real_job SET status=?, result_json=?, review_status=?, review_revision=? WHERE job_id=?",
                (status, json.dumps(result, ensure_ascii=False), review_status, review_revision, row["job_id"]),
            )

    def _require_isolated_row(self, row) -> None:
        if row["isolation_mode"] != "worktree":
            raise ToolError("This order uses the backward-compatible shared workspace; worktree review is not applicable.")
        if not row["child_workspace_id"] or not row["child_workspace_path"]:
            raise ToolError("The isolated child worktree has not been created yet; inspect the job status first.")

    def _recorded_git_root(self, raw_path: str) -> Path:
        path = Path(raw_path)
        if not path.is_absolute() or not path.is_dir() or _path_reparse_segment(path) is not None:
            raise ToolError("Recorded job repository is missing or crosses a reparse point; refusing Git operations.")
        root_text = _git(path, "rev-parse", "--show-toplevel").stdout.decode("utf-8", "replace").strip()
        root = Path(root_text)
        if not root.is_absolute() or canonical_windows_path_key(root) != canonical_windows_path_key(path.resolve()):
            raise ToolError("Recorded job path is not the expected Git worktree root.")
        return path

    def _prepare_isolated_worktree(self, row) -> dict:
        """Create and verify one Orca-owned child; never infer or accept a child path from MCP."""
        if row["isolation_mode"] != "worktree":
            return {"selector": row["target_workspace_selector"], "workspace_id": row["orca_workspace_id"], "path": row["target_workspace_path"]}
        if row["child_workspace_id"]:
            return {"selector": row["child_workspace_selector"], "workspace_id": row["child_workspace_id"], "path": row["child_workspace_path"]}
        with self.connection() as db:
            db.execute(
                "UPDATE real_job SET review_status='creating' WHERE job_id=? AND status IN ('queued', 'running') "
                "AND child_workspace_id IS NULL",
                (row["job_id"],),
            )
        result = self.orca(
            "worktree", "create", "--repo", f"id:{row['orca_repo_id']}",
            "--name", f"agent-bridge-{row['job_id'][:12]}", "--branch", row["work_branch"],
            "--base-branch", row["base_branch"], "--parent-worktree", row["target_workspace_selector"],
            "--setup", "skip", "--json",
        )
        worktree = result.get("worktree") if isinstance(result, dict) else None
        if not isinstance(worktree, dict):
            raise OrcaBoundaryError("Orca worktree create returned no verifiable child worktree.")
        child_id = str(worktree.get("id") or worktree.get("worktreeId") or "")
        child_path = str(worktree.get("path") or "")
        identity = worktree.get("identity") if isinstance(worktree.get("identity"), dict) else {}
        identity_key = str(identity.get("key") or worktree.get("identityKey") or "")
        selector = str((worktree.get("address") or {}).get("worktree") or f"id:{child_id}")
        if not child_id or not identity_key or not child_path or not selector:
            raise OrcaBoundaryError("Orca child worktree lacks durable ID, identity, selector, or path.")
        if str(worktree.get("repoId") or worktree.get("repo_id") or "") != row["orca_repo_id"]:
            raise OrcaBoundaryError("Orca created the child under a different repo identity.")
        child_root = self._recorded_git_root(child_path)
        branch = _git(child_root, "rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
        head = _git(child_root, "rev-parse", "HEAD").stdout.decode().strip().lower()
        if branch != row["work_branch"] or head != row["base_commit"]:
            raise OrcaBoundaryError("Orca child worktree branch or base HEAD differs from the queued order.")
        if canonical_windows_path_key(child_root) == canonical_windows_path_key(Path(row["target_workspace_path"])):
            raise OrcaBoundaryError("Isolated job did not receive a distinct child worktree.")
        with self.connection() as db:
            db.execute(
                """UPDATE real_job SET child_workspace_id=?, child_workspace_identity_key=?,
                   child_workspace_selector=?, child_workspace_path=?, review_status='worktree_ready'
                   WHERE job_id=? AND status IN ('queued', 'running') AND child_workspace_id IS NULL""",
                (child_id, identity_key, selector, str(child_root), row["job_id"]),
            )
        return {"selector": selector, "workspace_id": child_id, "path": str(child_root)}

    # ---- Per-job serialization, durable review ledger and live child identity ----

    def _job_lease(self, job_id: str, *, wait_seconds: float | None = None):
        """Serialize every mutating action on one job (revise, refresh, approve, discard, cleanup) across
        threads and processes. Callers re-read the job row only after acquiring it."""
        return _sqlite_lease(
            self.directory / "job-locks" / f"{job_id}.sqlite3",
            wait_seconds=JOB_LEASE_WAIT_SECONDS if wait_seconds is None else wait_seconds,
            busy_message=(
                "Another mutating action on this job is in progress; nothing was changed. "
                "Retry the same request later."
            ),
        )

    def _fresh_row(self, job_id: str):
        with self.connection() as db:
            row = db.execute("SELECT * FROM real_job WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise ToolError("Unknown job.")
        return row

    @staticmethod
    def _merge_detail(raw: str | None, changes: dict) -> str:
        detail: dict = {}
        if raw:
            try:
                parsed = json.loads(raw)
                detail = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                detail = {}
        for name, value in changes.items():
            if value is None:
                detail.pop(name, None)
            else:
                detail[name] = value
        return json.dumps(detail, ensure_ascii=False)

    def _update_detail(self, job_id: str, **changes) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT worktree_detail_json FROM real_job WHERE job_id=?", (job_id,)).fetchone()
            if current is None:
                return
            db.execute(
                "UPDATE real_job SET worktree_detail_json=? WHERE job_id=?",
                (self._merge_detail(current[0], changes), job_id),
            )

    def _record_child_state(self, job_id: str, state: str, reason: str | None = None,
                            action: str | None = None, observed: dict | None = None) -> None:
        self._update_detail(
            job_id, child_state=state, child_reason=reason, child_action=action,
            child_observed=observed, child_checked_at=time.time(),
        )

    @staticmethod
    def _revision(base_commit: str, head: str, tree: str) -> str:
        return hashlib.sha256(f"{base_commit}\0{head}\0{tree}".encode("ascii")).hexdigest()

    @staticmethod
    def _branch_head(repo: Path, branch: str) -> str:
        return _git(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").stdout.decode().strip().lower()

    @staticmethod
    def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
        result = _git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
        if result.returncode not in (0, 1):
            raise ToolError("Git could not compare the recorded commits; nothing was changed.")
        return result.returncode == 0

    @staticmethod
    def _status_entries(repo: Path, *, ignored: bool = False) -> list[str]:
        args = ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
        if ignored:
            args.append("--ignored")
        raw = _git(repo, *args).stdout
        return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]

    @staticmethod
    def _ignored_entries(repo: Path) -> list[str]:
        """Every untracked file Git ignores in this worktree (not collapsed into directories)."""
        raw = _git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard").stdout
        return sorted(part.decode("utf-8", "replace") for part in raw.split(b"\0") if part)

    @staticmethod
    def _ignored_fingerprint(repo: Path, entries: list[str]) -> str:
        """Fingerprint ignored files by path, size and modification time; a change means unseen local data."""
        items = []
        for name in entries:
            try:
                info = (repo / name).lstat()
                items.append([name, info.st_size, info.st_mtime_ns])
            except OSError:
                items.append([name, None, None])
        return hashlib.sha256(json.dumps(items, ensure_ascii=False).encode("utf-8")).hexdigest()

    def _ignored_collisions(self, worktree: Path, old: str, new: str) -> list[str]:
        """Ignored local paths that moving `worktree` from commit `old` to `new` would overwrite or delete.

        Covers a tracked file landing on an ignored file, an ignored file where a directory is needed,
        and a tracked file replacing a directory that holds ignored files. Unrelated ignored files are fine."""
        changed_raw = _git(worktree, "diff", "--name-only", "--no-renames", "-z", old, new).stdout
        changed = [part.decode("utf-8", "replace") for part in changed_raw.split(b"\0") if part]
        if not changed:
            return []
        ignored = self._ignored_entries(worktree)
        if not ignored:
            return []
        fold = str.casefold if os.name == "nt" else (lambda value: value)
        files: dict[str, str] = {}
        directories: dict[str, list[str]] = {}
        for name in ignored:
            key = fold(name.rstrip("/"))
            files[key] = name
            parts = key.split("/")
            for depth in range(1, len(parts)):
                directories.setdefault("/".join(parts[:depth]), []).append(name)
        hits: set[str] = set()
        for path in changed:
            key = fold(path)
            if key in files:
                hits.add(files[key])
            hits.update(directories.get(key, ())[:50])
            parts = key.split("/")
            for depth in range(1, len(parts)):
                prefix = "/".join(parts[:depth])
                if prefix in files:
                    hits.add(files[prefix])
        return sorted(hits)[:200]

    def _verify_child(self, row) -> dict:
        """Bind every Git or Orca action to the live Orca child recorded at creation.

        The live identity key, ID, repo, path, branch and parent ownership must all match, and local Git
        must show the recorded path as a linked worktree of the recorded repository on the work branch.
        Missing, replaced, moved or unverifiable children are refused and the outcome is recorded."""
        self._require_isolated_row(row)
        job_id = row["job_id"]
        identity_key = row["child_workspace_identity_key"]
        recorded_path = row["child_workspace_path"]
        inspect = (
            "Bridge did not modify, merge from, or remove it. Inspect the workspace in Orca and Git; "
            "restore the recorded child or handle that workspace yourself."
        )

        def refuse(state: str, reason: str, action: str = inspect, observed: dict | None = None):
            self._record_child_state(job_id, state, reason, action, observed)
            raise ChildWorkspaceError(state, reason, action)

        if not identity_key:
            refuse("child_unverifiable", "The job has no recorded Orca child identity key.")
        try:
            shown = self.orca("worktree", "show", "--worktree", row["child_workspace_selector"], "--json")
        except OrcaCommandError as error:
            if error.code not in ORCA_NOT_FOUND_CODES:
                refuse(
                    "child_unverifiable",
                    f"Orca could not verify the recorded child worktree ({error.code}).",
                    "Nothing was changed; retry when Orca is available.",
                )
            try:
                moved = self.orca("worktree", "show", "--worktree", f"identity:{identity_key}", "--json")
            except Exception:
                moved = None
            moved_wt = moved.get("worktree") if isinstance(moved, dict) else None
            if isinstance(moved_wt, dict):
                refuse(
                    "child_ambiguous",
                    "Orca reports the recorded child identity under a different ID or path.",
                    observed={"id": moved_wt.get("id"), "path": moved_wt.get("path")},
                )
            path_exists = Path(recorded_path).exists()
            refuse(
                "child_missing",
                "Orca no longer has the recorded child worktree"
                + (" although its directory still exists." if path_exists else "."),
                observed={"path_exists": path_exists},
            )
        worktree = shown.get("worktree") if isinstance(shown, dict) else None
        if not isinstance(worktree, dict):
            refuse("child_unverifiable", "Orca returned no inspectable child worktree.")
        live_identity = worktree.get("identity") if isinstance(worktree.get("identity"), dict) else {}
        observed = {
            "id": str(worktree.get("id") or worktree.get("worktreeId") or ""),
            "identity_key": str(live_identity.get("key") or worktree.get("identityKey") or ""),
            "repo_id": str(worktree.get("repoId") or worktree.get("repo_id") or ""),
            "path": str(worktree.get("path") or ""),
            "branch": str(worktree.get("branch") or "").removeprefix("refs/heads/"),
            "is_main_worktree": worktree.get("isMainWorktree"),
            "parent_worktree_id": worktree.get("parentWorktreeId"),
        }
        mismatched: set[str] = set()
        if observed["id"] != row["child_workspace_id"]:
            mismatched.add("id")
        if observed["repo_id"] != row["orca_repo_id"]:
            mismatched.add("repo")
        if not observed["path"] or canonical_windows_path_key(Path(observed["path"])) != canonical_windows_path_key(
            Path(recorded_path)
        ):
            mismatched.add("path")
        if observed["branch"] and observed["branch"] != row["work_branch"]:
            mismatched.add("branch")
        if observed["is_main_worktree"] is True:
            mismatched.add("ownership")
        parent = observed["parent_worktree_id"]
        if (
            isinstance(parent, str) and parent.strip() and row["orca_workspace_id"]
            and _normalize_workspace_id(parent) != _normalize_workspace_id(row["orca_workspace_id"])
        ):
            mismatched.add("ownership")
        if observed["identity_key"] != identity_key:
            refuse(
                "child_replaced",
                "Orca's live workspace at the recorded child ID/path has a different identity key; "
                "it was replaced or recreated since this job created it.",
                observed={**observed, "mismatched": sorted(mismatched | {"identity_key"})},
            )
        if mismatched:
            refuse(
                "child_identity_mismatch",
                "Orca's live child does not match the recorded " + ", ".join(sorted(mismatched)) + ".",
                observed={**observed, "mismatched": sorted(mismatched)},
            )
        try:
            child = self._recorded_git_root(recorded_path)
            target = self._recorded_git_root(row["target_workspace_path"])
            child_common = _git(child, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.decode(
                "utf-8", "replace").strip()
            target_common = _git(target, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.decode(
                "utf-8", "replace").strip()
            child_branch = _git(child, "rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
        except ToolError as error:
            refuse("child_unverifiable", f"Local Git could not verify the recorded child ({str(error)[:300]}).")
        if (
            canonical_windows_path_key(Path(child_common)) != canonical_windows_path_key(Path(target_common))
            or canonical_windows_path_key(child) == canonical_windows_path_key(target)
        ):
            refuse("child_identity_mismatch", "The recorded child path is not a linked worktree of the recorded repository.")
        if child_branch != row["work_branch"]:
            refuse(
                "child_branch_changed",
                "The child work branch moved; the recorded work branch is no longer checked out.",
                "Nothing was changed; inspect and revise explicitly before approval.",
            )
        if worktree_detail_from_row(row).get("child_state") != "verified":
            self._record_child_state(job_id, "verified")
        return {"child": child, "target": target, "observed": observed}

    def _review_snapshot(self, row, *, include_diff: bool, persist_revision: bool = False) -> dict:
        """Snapshot the exact reviewed Git tree, including untracked files, without changing its real index."""
        self._require_isolated_row(row)
        verified = self._verify_child(row)
        child = verified["child"]
        target = verified["target"]
        head = _git(child, "rev-parse", "HEAD").stdout.decode().strip().lower()
        child_status_raw = _git(child, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
        target_head = _git(target, "rev-parse", "HEAD").stdout.decode().strip().lower()
        target_branch = _git(target, "rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
        target_status_raw = _git(target, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
        job_review_dir = self.directory / row["job_id"] / "review"
        job_review_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="index-", dir=str(job_review_dir)) as temp_dir:
            env = {"GIT_INDEX_FILE": str(Path(temp_dir) / "review.index")}
            _git(child, "read-tree", head, env=env)
            _git(child, "add", "-A", env=env)
            tree = _git(child, "write-tree", env=env).stdout.decode().strip().lower()
            names_raw = _git(child, "diff", "--cached", "--name-status", "-z", row["base_commit"], env=env).stdout
            patch = _git(child, "diff", "--cached", "--binary", row["base_commit"], env=env).stdout if include_diff else b""
        files = []
        parts = names_raw.split(b"\0")
        index = 0
        while index + 1 < len(parts) and parts[index]:
            status = parts[index].decode("utf-8", "replace")
            first = parts[index + 1].decode("utf-8", "replace")
            index += 2
            if status.startswith(("R", "C")) and index < len(parts):
                second = parts[index].decode("utf-8", "replace")
                index += 1
                files.append({"status": status, "path": second, "previous_path": first})
            else:
                files.append({"status": status, "path": first})
        revision = self._revision(row["base_commit"], head, tree)
        child_status = [p.decode("utf-8", "replace") for p in child_status_raw.split(b"\0") if p]
        target_status = [p.decode("utf-8", "replace") for p in target_status_raw.split(b"\0") if p]
        ignored_entries = self._ignored_entries(child)
        ignored_fingerprint = self._ignored_fingerprint(child, ignored_entries)
        if persist_revision:
            with self.connection() as db:
                db.execute(
                    """UPDATE real_job SET review_revision=? WHERE job_id=?
                       AND review_status NOT IN ('merged', 'discarded', 'revision_in_flight',
                                                 'approving', 'refreshing', 'discarding')""",
                    (revision, row["job_id"]),
                )
            # Ignored files are not part of the revision; remember which ones this inspection showed.
            seen = worktree_detail_from_row(self._fresh_row(row["job_id"])).get("ignored_seen")
            seen = dict(seen) if isinstance(seen, dict) else {}
            seen.pop(revision, None)
            seen[revision] = ignored_fingerprint
            self._update_detail(row["job_id"], ignored_seen=dict(list(seen.items())[-20:]))
        detail = worktree_detail_from_row(self._fresh_row(row["job_id"]))
        target_unchanged = target_head == row["base_commit"] and target_branch == row["target_branch"] and not target_status
        return {
            "job_id": row["job_id"], "isolation_mode": "worktree", "review_status": row["review_status"],
            "revision": revision, "base_branch": row["base_branch"], "base_commit": row["base_commit"],
            "work_branch": row["work_branch"], "head_commit": head, "tree": tree,
            "dirty": bool(child_status), "status_entries": child_status, "files": files,
            "ignored_entries": ignored_entries[:200], "ignored_count": len(ignored_entries),
            "ignored_fingerprint": ignored_fingerprint,
            "diff": patch.decode("utf-8", "replace"),
            "diff_sha256": hashlib.sha256(patch).hexdigest() if include_diff else None,
            "target_branch": target_branch, "target_head": target_head, "target_status": target_status,
            "target_unchanged": target_unchanged,
            "refresh_available": target_branch == row["target_branch"] and target_head != row["base_commit"],
            "target": target_summary_from_row(row), "child_workspace_id": row["child_workspace_id"],
            "child_workspace_path": row["child_workspace_path"],
            "child_state": detail.get("child_state"),
            "last_refresh": detail.get("last_refresh"),
            "merged_commit": detail.get("merged_commit"),
            "operation_paths": {
                "worktree": "Orca worktree show (identity key, ID, repo, path, branch, parent) plus local Git ownership",
                "diff": "local Git with an isolated temporary index",
            },
        }

    def get_worktree_diff(self, project: str, job_id: str, server_project: str) -> dict:
        row = self.resolve_existing_order(project, job_id, server_project=server_project)
        if row["isolation_mode"] != "worktree":
            return {"job_id": job_id, "isolation_mode": "shared", "review_status": None, "supported": False,
                    "message": "Shared and legacy jobs keep their existing behavior; there is no isolated diff to review."}
        action_in_progress = False
        try:
            # Reconcile a crashed holder's interrupted action, but never wait behind a live one.
            with self._job_lease(job_id, wait_seconds=0):
                row = self._recovered_row(job_id)
        except LeaseBusyError:
            action_in_progress = True
            row = self._fresh_row(job_id)
        result = self._review_snapshot(row, include_diff=True, persist_revision=True)
        result["review_status"] = self._fresh_row(job_id)["review_status"]
        result["supported"] = True
        result["action_in_progress"] = action_in_progress
        return result

    # ---- Review ledger: one durable record per (project, idempotency_key) ----

    def _review_action_replay(self, row, key: str, action: str, expected_revision: str) -> dict | None:
        with self.connection() as db:
            prior = db.execute("SELECT * FROM worktree_review_actions WHERE project=? AND idempotency_key=?",
                               (row["project"], key)).fetchone()
        if prior is None:
            return None
        if prior["job_id"] != row["job_id"] or prior["action"] != action or prior["expected_revision"] != expected_revision:
            raise ToolError("Review idempotency key is already bound to different work or reviewed content.")
        if prior["state"] == "in_flight":
            return {"job_id": row["job_id"], "review_status": "ambiguous", "status": "unknown", "replayed": True,
                    "reason": "The original review action outcome is unknown; inspect the target and child before a new request."}
        response = json.loads(prior["response_json"] or "{}")
        response["replayed"] = True
        return response

    def _start_review_action(self, row, key: str, action: str, expected_revision: str, plan: dict | None = None) -> None:
        now = time.time()
        with self.connection() as db:
            db.execute(
                """INSERT INTO worktree_review_actions (project, idempotency_key, job_id, action, expected_revision,
                   state, response_json, created_at, updated_at, plan_json)
                   VALUES (?, ?, ?, ?, ?, 'in_flight', NULL, ?, ?, ?)""",
                (row["project"], key, row["job_id"], action, expected_revision, now, now,
                 json.dumps(plan, ensure_ascii=False) if plan is not None else None),
            )

    def _update_action_plan(self, row, key: str, plan: dict) -> None:
        with self.connection() as db:
            db.execute(
                "UPDATE worktree_review_actions SET plan_json=?, updated_at=? WHERE project=? AND idempotency_key=? AND state='in_flight'",
                (json.dumps(plan, ensure_ascii=False), time.time(), row["project"], key),
            )

    def _finish_review_action(self, row, key: str, state: str, response: dict) -> None:
        self._settle_action(row["project"], key, row["job_id"], state, response)

    def _settle_action(self, project: str, key: str, job_id: str, state: str, response: dict, *,
                       job_updates: dict | None = None, detail_updates: dict | None = None,
                       only_if_review_status: str | None = None) -> dict:
        """Atomically record an action outcome together with the job state it implies."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if job_updates:
                assignments = ", ".join(f"{name}=?" for name in job_updates)
                params = [*job_updates.values(), job_id]
                sql = f"UPDATE real_job SET {assignments} WHERE job_id=?"
                if only_if_review_status is not None:
                    sql += " AND review_status=?"
                    params.append(only_if_review_status)
                db.execute(sql, params)
            if detail_updates:
                current = db.execute("SELECT worktree_detail_json FROM real_job WHERE job_id=?", (job_id,)).fetchone()
                if current is not None:
                    db.execute(
                        "UPDATE real_job SET worktree_detail_json=? WHERE job_id=?",
                        (self._merge_detail(current[0], detail_updates), job_id),
                    )
            db.execute(
                """UPDATE worktree_review_actions SET state=?, response_json=?, updated_at=?
                   WHERE project=? AND idempotency_key=? AND job_id=?""",
                (state, json.dumps(response, ensure_ascii=False), time.time(), project, key, job_id),
            )
        return response

    def _record_outcome(self, row, key: str, action: str, expected_revision: str, state: str, response: dict, *,
                        review_status: str | None = None, detail_updates: dict | None = None) -> dict:
        """Record a refusal or no-op outcome that performed no Git or Orca side effect."""
        now = time.time()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO worktree_review_actions (project, idempotency_key, job_id, action, expected_revision,
                   state, response_json, created_at, updated_at, plan_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
                (row["project"], key, row["job_id"], action, expected_revision, state,
                 json.dumps(response, ensure_ascii=False), now, now),
            )
            if review_status is not None:
                db.execute(
                    "UPDATE real_job SET review_status=? WHERE job_id=? AND review_status IS ?",
                    (review_status, row["job_id"], row["review_status"]),
                )
            if detail_updates:
                current = db.execute("SELECT worktree_detail_json FROM real_job WHERE job_id=?", (row["job_id"],)).fetchone()
                db.execute(
                    "UPDATE real_job SET worktree_detail_json=? WHERE job_id=?",
                    (self._merge_detail(current[0] if current else None, detail_updates), row["job_id"]),
                )
        return {**response, "replayed": False}

    def _transition_review(self, row, key: str, new_status: str) -> None:
        """Compare-and-set the job into a transient action state after its ledger plan is durable."""
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                """UPDATE real_job SET review_status=? WHERE job_id=? AND status=? AND review_status IS ?
                   AND base_commit IS ?""",
                (new_status, row["job_id"], row["status"], row["review_status"], row["base_commit"]),
            ).rowcount
        if changed != 1:
            response = {"job_id": row["job_id"], "status": "refused", "replayed": False,
                        "reason": "The job changed while this action was prepared; nothing was changed."}
            self._settle_action(row["project"], key, row["job_id"], "refused_changed", response)
            raise ToolError("The job changed while this action was prepared; nothing was changed. Inspect it again.")

    def _merged_commit(self, row) -> str | None:
        detail = worktree_detail_from_row(row)
        if isinstance(detail.get("merged_commit"), str):
            return detail["merged_commit"]
        with self.connection() as db:
            records = db.execute(
                "SELECT response_json FROM worktree_review_actions WHERE job_id=? AND action='approve' AND state='merged'",
                (row["job_id"],),
            ).fetchall()
        for record in records:
            try:
                commit = json.loads(record[0] or "{}").get("reviewed_commit")
            except ValueError:
                commit = None
            if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit):
                return commit
        return None

    # ---- Crash and uncertain-side-effect reconciliation (inspects only; never replays) ----

    def _recovered_row(self, job_id: str):
        """Return the current row after reconciling actions orphaned by a crashed lease holder.

        Must be called while holding this job's lease, so any `in_flight` ledger record belongs to a
        process that no longer runs."""
        with self.connection() as db:
            records = db.execute(
                "SELECT * FROM worktree_review_actions WHERE job_id=? AND state='in_flight' ORDER BY created_at",
                (job_id,),
            ).fetchall()
        row = self._fresh_row(job_id)
        unknown = {"approval_unknown": ("approve", "approving"), "discard_unknown": ("discard", "discarding")}
        retry_action = unknown.get(row["review_status"])
        if retry_action is None and worktree_detail_from_row(row).get("child_state") == "cleanup_unknown":
            retry_action = ("cleanup", None)
        if retry_action is not None:
            # An earlier reconciliation could not inspect the outcome; inspect again (never replay).
            with self.connection() as db:
                latest = db.execute(
                    """SELECT * FROM worktree_review_actions WHERE job_id=? AND action=? AND state='ambiguous'
                       AND plan_json IS NOT NULL ORDER BY updated_at DESC LIMIT 1""",
                    (job_id, retry_action[0]),
                ).fetchone()
                if latest is not None and retry_action[1] is not None:
                    db.execute("UPDATE real_job SET review_status=? WHERE job_id=?", (retry_action[1], job_id))
            if latest is not None:
                records = [*records, latest]
        for record in records:
            row = self._fresh_row(job_id)
            try:
                self._reconcile_action(row, record)
            except Exception as error:
                log.warning("Could not reconcile %s action for %s (%s)", record["action"], job_id, type(error).__name__)
                self._settle_ambiguous(row, record, f"Reconciliation could not inspect the outcome ({type(error).__name__}).")
        row = self._fresh_row(job_id)
        if row["review_status"] in REVIEW_TRANSIENT_STATES:
            # A transient state without a ledger record cannot be explained; require human inspection.
            with self.connection() as db:
                db.execute(
                    "UPDATE real_job SET review_status='review_error' WHERE job_id=? AND review_status=?",
                    (job_id, row["review_status"]),
                )
            row = self._fresh_row(job_id)
        return row

    def _settle_ambiguous(self, row, record, reason: str) -> dict:
        action = record["action"]
        unknown_status = {"approve": "approval_unknown", "discard": "discard_unknown"}.get(action)
        response = {"job_id": row["job_id"], "action": action, "status": "ambiguous", "recovered": True,
                    "replayed": False, "side_effect_uncertain": True, "reason": reason + " Inspect the target and child; "
                    "Bridge will not repeat the operation."}
        job_updates = None
        if unknown_status and row["review_status"] in REVIEW_TRANSIENT_STATES:
            job_updates = {"review_status": unknown_status}
        elif action == "refresh" and row["review_status"] == "refreshing":
            job_updates = {"review_status": "review_error"}
        detail = {"child_state": "cleanup_unknown", "child_reason": reason} if action in {"cleanup", "discard"} else None
        return self._settle_action(row["project"], record["idempotency_key"], row["job_id"], "ambiguous", response,
                                   job_updates=job_updates, detail_updates=detail)

    def _reconcile_action(self, row, record) -> dict:
        try:
            plan = json.loads(record["plan_json"] or "null")
        except ValueError:
            plan = None
        if not isinstance(plan, dict):
            return self._settle_ambiguous(row, record, "A review action from an earlier version was interrupted.")
        action = record["action"]
        key = record["idempotency_key"]
        base = {"job_id": row["job_id"], "action": action, "idempotency_key": key, "recovered": True, "replayed": False}
        prior_status = plan.get("prior_review_status") or "review_pending"
        if action == "approve":
            target = self._recorded_git_root(row["target_workspace_path"])
            reviewed = plan.get("reviewed_commit")
            branch_head = self._branch_head(target, row["target_branch"])
            if reviewed and self._is_ancestor(target, reviewed, branch_head):
                response = {**isolation_summary_from_row(row), **base, "status": "merged", "review_status": "merged",
                            "approved_revision": record["expected_revision"], "reviewed_commit": reviewed,
                            "target_head": branch_head, "target_changed": True,
                            "reason": "The interrupted approval had already merged the reviewed commit; it was recorded, not repeated."}
                return self._settle_action(
                    row["project"], key, row["job_id"], "merged", response,
                    job_updates={"review_status": "merged", "approved_revision": record["expected_revision"],
                                 "review_revision": record["expected_revision"]},
                    detail_updates={"merged_commit": reviewed},
                )
            response = {**base, "status": "interrupted", "review_status": prior_status, "target_changed": False,
                        "reason": "The approval was interrupted before the target changed. The child may now hold the "
                                  "reviewed content as a commit; inspect get_orca_job_diff and approve again with a new key."}
            return self._settle_action(row["project"], key, row["job_id"], "interrupted", response,
                                       job_updates={"review_status": prior_status}, only_if_review_status="approving")
        if action == "refresh":
            child = self._recorded_git_root(row["child_workspace_path"])
            head = _git(child, "rev-parse", "HEAD").stdout.decode().strip().lower()
            clean = not self._status_entries(child)
            if head == plan.get("refreshed_commit") and clean:
                revision = self._revision(plan["new_base"], head, plan["new_tree"])
                refresh_record = {"previous_base": plan["prior_base"], "new_base": plan["new_base"],
                                  "refreshed_commit": head, "revision": revision, "recovered": True}
                response = {**base, "status": "refreshed", "review_status": "review_pending",
                            "previous_base": plan["prior_base"], "base_commit": plan["new_base"],
                            "refreshed_commit": head, "revision": revision, "target_changed": False,
                            "reason": "The interrupted refresh had completed in the child; it was recorded, not repeated. "
                                      "Inspect get_orca_job_diff before approving."}
                return self._settle_action(
                    row["project"], key, row["job_id"], "refreshed", response,
                    job_updates={"base_commit": plan["new_base"], "review_status": "review_pending",
                                 "review_revision": revision, "approved_revision": None},
                    detail_updates={"last_refresh": refresh_record},
                    only_if_review_status="refreshing",
                )
            response = {**base, "status": "interrupted", "review_status": prior_status, "target_changed": False,
                        "reason": "The refresh was interrupted before the child reached the refreshed commit. Reviewed "
                                  "content is kept in the child (possibly as a materialized commit); inspect "
                                  "get_orca_job_diff and refresh again with a new key."}
            return self._settle_action(row["project"], key, row["job_id"], "interrupted", response,
                                       job_updates={"review_status": prior_status}, only_if_review_status="refreshing")
        if action in {"discard", "cleanup"}:
            return self._settle_removal(row, key, action, plan, orca_error="interrupted before Bridge recorded the outcome",
                                        recovered=True)
        return self._settle_ambiguous(row, record, "Unknown interrupted action.")

    def _orca_identity_present(self, identity_key: str) -> bool | None:
        try:
            shown = self.orca("worktree", "show", "--worktree", f"identity:{identity_key}", "--json")
        except OrcaCommandError as error:
            return False if error.code in ORCA_NOT_FOUND_CODES else None
        except Exception:
            return None
        return isinstance(shown, dict) and isinstance(shown.get("worktree"), dict)

    def _assess_removal(self, plan: dict) -> tuple[str, dict]:
        present = self._orca_identity_present(plan["identity_key"])
        path = Path(plan["child_path"])
        exists = path.exists()
        entries = None
        if exists:
            try:
                entries = sum(1 for _ in path.iterdir())
            except OSError:
                entries = None
        facts = {"orca_tracks_child": present, "directory_exists": exists, "directory_entries": entries}
        if present is None:
            return "unverifiable", facts
        if not present and not exists:
            return "removed", facts
        if present and exists:
            return "not_applied", facts
        return "partial", facts

    def _settle_removal(self, row, key: str, action: str, plan: dict, *, orca_error: str | None,
                        recovered: bool = False, expect_review_status: str | None = "discarding") -> dict:
        """Record what a discard or cleanup removal actually did, judged from Orca and disk, never from the reply."""
        state, facts = self._assess_removal(plan)
        summary = isolation_summary_from_row(row)
        base = {**summary, "job_id": row["job_id"], "action": action, "replayed": False, "recovered": recovered,
                "removal": facts, "target_changed": False, "branch_retained": row["work_branch"],
                "child_workspace_id": plan["child_id"], "child_workspace_path": plan["child_path"]}
        if orca_error:
            base["orca_error"] = orca_error[:500]
        discard = action == "discard"
        prior_status = plan.get("prior_review_status") or "review_pending"
        transient = expect_review_status if discard else None
        if state == "removed":
            response = {**base, "status": "discarded" if discard else "cleaned", "removed": True,
                        "review_status": "discarded" if discard else "merged", "child_state": "removed",
                        "operation_path": "Orca worktree rm --worktree identity:<recorded key> for the recorded owned child only"}
            if discard:
                response.update({"discarded_workspace_id": plan["child_id"],
                                 "forced_owned_dirty_cleanup": bool(plan.get("forced"))})
            return self._settle_action(
                row["project"], key, row["job_id"], "discarded" if discard else "cleaned", response,
                job_updates={"review_status": "discarded"} if discard else None,
                detail_updates={"child_state": "removed", "child_reason": None, "child_action": None,
                                "child_observed": None, "child_checked_at": time.time()},
                only_if_review_status=transient,
            )
        if state == "not_applied":
            response = {**base, "status": "not_removed", "removed": False,
                        "review_status": prior_status if discard else "merged",
                        "child_state": "verified" if discard else "cleanup_blocked",
                        "reason": "Orca did not remove the child; nothing was deleted. "
                                  + (f"Orca reported: {orca_error[:300]}" if orca_error else "")}
            detail = ({"child_state": "cleanup_blocked", "child_reason": response["reason"],
                       "child_action": "Resolve the reported problem, then retry cleanup with a new key."}
                      if not discard else None)
            return self._settle_action(
                row["project"], key, row["job_id"], "not_applied", response,
                job_updates={"review_status": prior_status} if discard else None,
                detail_updates=detail, only_if_review_status=transient,
            )
        if state == "partial":
            if facts["directory_exists"]:
                reason = (f"Orca no longer tracks the child, but its directory remains at {plan['child_path']} "
                          f"({facts['directory_entries']} entries). Bridge will not delete it or force removal; "
                          "inspect it and remove it yourself if nothing there is needed.")
            else:
                reason = ("The child directory is gone but Orca still lists the workspace. Bridge will not force "
                          "anything; remove the stale entry in Orca after checking it.")
            response = {**base, "status": "partial", "removed": False, "child_state": "cleanup_partial",
                        "review_status": "discard_partial" if discard else "merged", "reason": reason}
            return self._settle_action(
                row["project"], key, row["job_id"], "partial", response,
                job_updates={"review_status": "discard_partial"} if discard else None,
                detail_updates={"child_state": "cleanup_partial", "child_reason": reason,
                                "child_action": "Retry cleanup or discard with a new key after inspection; it only re-checks."},
                only_if_review_status=transient,
            )
        reason = "Orca could not confirm whether the child still exists; Bridge will not repeat or force removal."
        response = {**base, "status": "ambiguous", "removed": None, "child_state": "cleanup_unknown",
                    "review_status": "discard_unknown" if discard else "merged", "side_effect_uncertain": True,
                    "reason": reason}
        return self._settle_action(
            row["project"], key, row["job_id"], "ambiguous", response,
            job_updates={"review_status": "discard_unknown"} if discard else None,
            detail_updates={"child_state": "cleanup_unknown", "child_reason": reason,
                            "child_action": "Retry with a new key when Orca is available; it only re-checks."},
            only_if_review_status=transient,
        )

    def _removal_plan(self, row, **extra) -> dict:
        return {"child_id": row["child_workspace_id"], "identity_key": row["child_workspace_identity_key"],
                "child_path": row["child_workspace_path"], "work_branch": row["work_branch"],
                "prior_review_status": row["review_status"], **extra}

    def _candidate_commit(self, child: Path, snapshot: dict, job_id: str) -> str:
        """Return a commit object for the exact reviewed tree without moving any branch or touching files."""
        if not snapshot["dirty"]:
            return snapshot["head_commit"]
        return _git(
            child, *BRIDGE_GIT_IDENTITY, "commit-tree", snapshot["tree"], "-p", snapshot["head_commit"],
            "-m", f"Agent Bridge review candidate for job {job_id}",
        ).stdout.decode().strip().lower()

    def _materialize_reviewed_content(self, child: Path, snapshot: dict, job_id: str, message: str) -> str | None:
        """Commit exactly the reviewed tree on the work branch; return None if the child changed since review."""
        if snapshot["dirty"]:
            _git(child, "add", "-A")
            _git(child, *BRIDGE_GIT_IDENTITY, "commit", "-m", message)
        commit = _git(child, "rev-parse", "HEAD").stdout.decode().strip().lower()
        tree = _git(child, "rev-parse", f"{commit}^{{tree}}").stdout.decode().strip().lower()
        if tree != snapshot["tree"] or self._status_entries(child):
            return None
        if not snapshot["dirty"] and commit != snapshot["head_commit"]:
            return None
        return commit

    def revise_worktree_job(
        self, project: str, job_id: str, key: str, expected_revision: str,
        instruction: str, human_confirmed: bool, server_project: str,
    ) -> dict:
        """Send one confirmed revision to the original Dispatch in the recorded child worktree."""
        if human_confirmed is not True:
            raise ToolError("Revision requires human_confirmed=true and the exact reviewed revision.")
        if not instruction.strip() or "\x00" in instruction:
            raise ToolError("Revision instruction is empty or invalid.")
        row = self.resolve_existing_order(project, job_id, server_project=server_project)
        self._require_isolated_row(row)
        from text_continuation import (
            _classify_send_error,
            _continuation_lease,
            _parse_send_receipt,
        )

        instruction_sha256 = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
        # Lock order everywhere: per-job lease, then the shared continuation or review lease.
        with self._job_lease(job_id), _continuation_lease(self) as acquired:
            if not acquired:
                return {"job_id": job_id, "status": "blocked", "sent": False, "replayed": False,
                        "reason": "Another revision or continuation send is in flight."}
            row = self._recovered_row(job_id)
            with self.connection() as db:
                prior = db.execute(
                    "SELECT * FROM continuation_attempts WHERE project=? AND idempotency_key=?",
                    (row["project"], key),
                ).fetchone()
            if prior is not None:
                if prior["job_id"] != job_id:
                    raise ToolError("Revision idempotency key is already bound to another job.")
                prior_response = json.loads(prior["response_json"] or "{}")
                if (
                    prior_response.get("expected_revision") != expected_revision
                    or prior_response.get("instruction_sha256") != instruction_sha256
                ):
                    raise ToolError("Revision idempotency key is bound to different instructions or reviewed content.")
                if prior["state"] == "in_flight":
                    response = {
                        **prior_response,
                        "status": "ambiguous", "job_status": "unknown", "sent": False,
                        "replayed": True, "side_effect_uncertain": True,
                        "reason": "The original revision outcome is unknown after restart; it was not resent.",
                    }
                    with self.connection() as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute(
                            "UPDATE continuation_attempts SET state='ambiguous', error_code='orphaned_in_flight', response_json=?, updated_at=? WHERE project=? AND idempotency_key=?",
                            (json.dumps(response, ensure_ascii=False), time.time(), row["project"], key),
                        )
                        db.execute(
                            "UPDATE real_job SET status='unknown', review_status='revision_unknown' WHERE job_id=?",
                            (job_id,),
                        )
                    return response
                return {**prior_response, "replayed": True}
            if row["status"] not in {"completed", "failed"} or row["review_status"] in REVIEW_BLOCKED_STATES:
                raise ToolError("Only a settled, retained isolated review can be revised.")
            snapshot = self._review_snapshot(row, include_diff=False)
            if snapshot["revision"] != expected_revision:
                raise ToolError("Review revision is outdated; call get_orca_job_diff before revising changed content.")
            launch = json.loads(row["launch_json"] or "{}")
            ids = tuple(launch.get(k) for k in ("runId", "taskId", "dispatchId"))
            if not all(isinstance(value, str) and value for value in ids):
                raise ToolError("Original launch receipt is incomplete; revision cannot be sent safely.")
            if launch.get("workspace") != row["child_workspace_id"]:
                raise ToolError("Original launch is not bound to the recorded child worktree.")
            run_id, task_id, dispatch_id = ids
            request_id = str(uuid4())
            previous_status = row["status"]
            previous_review_status = row["review_status"]
            folder = self.directory / job_id
            folder.mkdir(exist_ok=True)
            spec = folder / f"revision-{key}.txt"
            spec.write_text(
                f"Revise isolated Agent Bridge job {job_id} in this same worktree.\n"
                f"Reviewed revision: {expected_revision}\n\n{instruction}",
                encoding="utf-8",
            )
            base_response = {
                "job_id": job_id,
                "idempotency_key": key,
                "status": "in_flight",
                "job_status": "running",
                "dispatch_id": dispatch_id,
                "run_id": run_id,
                "task_id": task_id,
                "child_workspace_id": row["child_workspace_id"],
                "child_workspace_selector": row["child_workspace_selector"],
                "expected_revision": expected_revision,
                "instruction_sha256": instruction_sha256,
                "orca_request_id": request_id,
                "sent": False,
                "replayed": False,
                "followup_created": False,
            }
            now = time.time()
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """INSERT INTO continuation_attempts (
                           idempotency_key, project, job_id, orca_request_id,
                           original_run_id, original_task_id, original_dispatch_id, target_dispatch_id,
                           state, response_json, created_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'in_flight', ?, ?, ?)""",
                    (key, row["project"], job_id, request_id, run_id, task_id, dispatch_id, dispatch_id,
                     json.dumps(base_response, ensure_ascii=False), now, now),
                )
                # Compare-and-set against the state read under the lease; raising rolls back the attempt row.
                changed = db.execute(
                    """UPDATE real_job SET status='running', review_status='revision_in_flight'
                       WHERE job_id=? AND status=? AND review_status IS ? AND base_commit IS ?""",
                    (job_id, previous_status, previous_review_status, row["base_commit"]),
                ).rowcount
                if changed != 1:
                    raise ToolError("The job changed while the revision was prepared; nothing was sent.")
            try:
                receipt = self.orca(
                    "orchestration", "send", "--to", f"dispatch:{dispatch_id}", "--run", run_id,
                    "--subject", f"Revise Agent Bridge job {job_id}", "--body-file", str(spec),
                    "--retry-request", request_id, "--full",
                )
                outcome = _parse_send_receipt(
                    receipt, original_run_id=run_id, original_dispatch_id=dispatch_id
                )
            except Exception as error:
                outcome = _classify_send_error(
                    error, original_run_id=run_id, original_dispatch_id=dispatch_id
                )
            kind = outcome["kind"]
            now = time.time()
            if kind == "followup_created":
                followup = outcome["followup"]
                response = {
                    **base_response,
                    "status": "followup_created", "sent": True, "followup_created": True,
                    "delivery_mode": "linked_followup", "linked_followup": followup,
                    "side_effect_uncertain": outcome["side_effect_uncertain"],
                }
                with self.connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        """UPDATE continuation_attempts SET state='followup_created', delivery_mode='linked_followup',
                           followup_run_id=?, followup_task_id=?, followup_dispatch_id=?, followup_of_dispatch_id=?,
                           followup_delivery=?, followup_state=?, receipt_json=?, response_json=?, updated_at=?
                           WHERE project=? AND idempotency_key=?""",
                        (followup["run_id"], followup["task_id"], followup["dispatch_id"], followup["follow_up_of"],
                         followup["delivery"], followup["state"], json.dumps(outcome["safe_receipt"], ensure_ascii=False),
                         json.dumps(response, ensure_ascii=False), now, row["project"], key),
                    )
                return response
            if kind == "refused":
                response = {
                    **base_response, "status": "refused", "job_status": previous_status,
                    "review_status": previous_review_status, "error_code": outcome["error_code"],
                    "reason": outcome["reason_detail"], "side_effect_uncertain": False,
                }
                with self.connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "UPDATE continuation_attempts SET state='refused', error_code=?, response_json=?, updated_at=? WHERE project=? AND idempotency_key=?",
                        (outcome["error_code"], json.dumps(response, ensure_ascii=False), now, row["project"], key),
                    )
                    db.execute(
                        "UPDATE real_job SET status=?, review_status=? WHERE job_id=?",
                        (previous_status, previous_review_status, job_id),
                    )
                return response
            response = {
                **base_response, "status": "ambiguous", "job_status": "unknown",
                "review_status": "revision_unknown", "side_effect_uncertain": True,
                "error_code": outcome.get("error_code", "active_send_requires_inspection"),
                "reason": outcome.get("reason_detail", "An active-dispatch send has no linked follow-up; inspect before retrying."),
            }
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE continuation_attempts SET state='ambiguous', error_code=?, response_json=?, updated_at=? WHERE project=? AND idempotency_key=?",
                    (response["error_code"], json.dumps(response, ensure_ascii=False), now, row["project"], key),
                )
                db.execute(
                    "UPDATE real_job SET status='unknown', review_status='revision_unknown' WHERE job_id=?",
                    (job_id,),
                )
            return response

    def approve_worktree_job(self, project: str, job_id: str, key: str, expected_revision: str,
                             human_confirmed: bool, server_project: str) -> dict:
        if human_confirmed is not True:
            raise ToolError("Approval requires human_confirmed=true; worker completion never authorizes a merge.")
        row = self.resolve_existing_order(project, job_id, server_project=server_project)
        self._require_isolated_row(row)
        with self._job_lease(job_id), _review_action_lease(self.directory / "review-lease.sqlite3"):
            row = self._recovered_row(job_id)
            replay = self._review_action_replay(row, key, "approve", expected_revision)
            if replay is not None:
                return replay
            if row["review_status"] == "merged":
                raise ToolError("This job is already merged; reuse the original approval key or inspect the target.")
            if row["review_status"] in REVIEW_BLOCKED_STATES or row["status"] in {"queued", "running", "unknown"}:
                raise ToolError("Only a settled, retained isolated job can be approved.")
            snapshot = self._review_snapshot(row, include_diff=False)
            if snapshot["revision"] != expected_revision:
                raise ToolError("Review revision is outdated; call get_orca_job_diff and approve the new exact content.")
            target = self._recorded_git_root(row["target_workspace_path"])
            child = self._recorded_git_root(row["child_workspace_path"])
            summary = isolation_summary_from_row(row)
            if snapshot["target_status"]:
                response = {**summary, "review_status": "target_dirty", "target_changed": False,
                            "reason": "The original target has dirty or untracked content; nothing was merged."}
                return self._record_outcome(row, key, "approve", expected_revision, "target_dirty", response,
                                            review_status="target_dirty")
            if snapshot["target_head"] != row["base_commit"] or snapshot["target_branch"] != row["target_branch"]:
                return self._refuse_moved_target(row, key, expected_revision, snapshot, child, target, summary)
            if not self._is_ancestor(child, row["base_commit"], snapshot["head_commit"]):
                raise ToolError("The child work branch no longer descends from the recorded base; nothing was merged.")
            collisions = self._ignored_collisions(
                target, snapshot["target_head"], self._candidate_commit(child, snapshot, job_id))
            if collisions:
                return self._record_outcome(row, key, "approve", expected_revision, "ignored_collision",
                                            self._ignored_collision_response(summary, collisions, "target"),
                                            review_status="ignored_collision")
            plan = {"prior_review_status": row["review_status"], "target_pre_head": snapshot["target_head"],
                    "pre_head": snapshot["head_commit"], "reviewed_tree": snapshot["tree"], "reviewed_commit": None}
            self._start_review_action(row, key, "approve", expected_revision, plan)
            self._transition_review(row, key, "approving")
            try:
                reviewed_commit = self._materialize_reviewed_content(
                    child, snapshot, job_id, f"Agent Bridge reviewed job {job_id}")
                if reviewed_commit is None:
                    response = {**summary, "status": "content_changed", "review_status": plan["prior_review_status"],
                                "target_changed": False,
                                "reason": "Reviewed content changed while materializing its commit; target was not modified."}
                    self._settle_action(row["project"], key, job_id, "content_changed", response,
                                        job_updates={"review_status": plan["prior_review_status"]},
                                        only_if_review_status="approving")
                    raise ToolError(response["reason"])
                plan["reviewed_commit"] = reviewed_commit
                self._update_action_plan(row, key, plan)
                # Final re-check immediately before the only target mutation.
                current_status = self._status_entries(target)
                current_head = _git(target, "rev-parse", "HEAD").stdout.decode().strip().lower()
                current_branch = _git(target, "rev-parse", "--abbrev-ref", "HEAD").stdout.decode().strip()
                if current_head != row["base_commit"] or current_branch != row["target_branch"] or current_status:
                    status = "target_dirty" if current_status else "target_moved"
                    response = {**summary, "review_status": status, "target_changed": False, "replayed": False,
                                "reason": "The target changed during approval; nothing was merged. "
                                          "Inspect it, then refresh or approve again."}
                    return self._settle_action(row["project"], key, job_id, status, response,
                                               job_updates={"review_status": status}, only_if_review_status="approving")
                collisions = self._ignored_collisions(target, current_head, reviewed_commit)
                if collisions:
                    response = {**self._ignored_collision_response(summary, collisions, "target"), "replayed": False}
                    return self._settle_action(row["project"], key, job_id, "ignored_collision", response,
                                               job_updates={"review_status": "ignored_collision"},
                                               only_if_review_status="approving")
                # Git's own guard as well: abort instead of silently overwriting ignored files.
                _git(target, "merge", "--ff-only", "--no-overwrite-ignore", reviewed_commit)
                merged_head = _git(target, "rev-parse", "HEAD").stdout.decode().strip().lower()
                merged_tree = _git(target, "rev-parse", "HEAD^{tree}").stdout.decode().strip().lower()
                if merged_head != reviewed_commit or merged_tree != snapshot["tree"]:
                    raise ToolError("Post-merge verification differs from reviewed content; inspect the target immediately.")
            except ToolError as error:
                if self._action_still_in_flight(row, key):
                    outcome = self._reconcile_action(self._fresh_row(job_id), self._action_record(row, key))
                    if outcome.get("status") == "merged":
                        return {**outcome, "warning": str(error)[:500]}
                raise
            except Exception as error:
                outcome = self._reconcile_action(self._fresh_row(job_id), self._action_record(row, key))
                if outcome.get("status") == "merged":
                    return outcome
                raise ToolError(f"Approval was interrupted ({type(error).__name__}); recorded outcome: "
                                f"{outcome.get('status')}. {outcome.get('reason', '')}") from error
            response = {**summary, "review_status": "merged", "approved_revision": expected_revision,
                        "reviewed_commit": reviewed_commit, "target_head": merged_head, "target_changed": True,
                        "replayed": False,
                        "operation_path": "local Git ff-only merge after Orca identity checks and an unchanged-target check"}
            return self._settle_action(
                row["project"], key, job_id, "merged", response,
                job_updates={"review_status": "merged", "approved_revision": expected_revision,
                             "review_revision": expected_revision},
                detail_updates={"merged_commit": reviewed_commit},
                only_if_review_status="approving",
            )

    @staticmethod
    def _ignored_collision_response(summary: dict, collisions: list[str], where: str) -> dict:
        place = "original workspace" if where == "target" else "child worktree"
        return {
            **summary, "review_status": "ignored_collision", "status": "ignored_collision",
            "target_changed": False, "child_changed": False, "colliding_ignored_paths": collisions,
            "reason": (f"The change would overwrite or delete ignored local files in the {place}: "
                       + ", ".join(collisions[:20]) + ("..." if len(collisions) > 20 else "")
                       + ". Nothing was changed."),
            "resolution": (f"Move or back up those ignored files in the {place} yourself, then retry with a new "
                           "idempotency key; the reviewed revision stays valid."),
        }

    def _action_record(self, row, key: str):
        with self.connection() as db:
            return db.execute("SELECT * FROM worktree_review_actions WHERE project=? AND idempotency_key=?",
                              (row["project"], key)).fetchone()

    def _action_still_in_flight(self, row, key: str) -> bool:
        record = self._action_record(row, key)
        return record is not None and record["state"] == "in_flight"

    def _refuse_moved_target(self, row, key, expected_revision, snapshot, child, target, summary) -> dict:
        """Classify a moved target as refreshable or conflicting without changing child or target."""
        conflicted: list[str] = []
        if snapshot["target_branch"] != row["target_branch"]:
            status = "target_moved"
            reason = ("The original workspace has another branch checked out; nothing was merged. "
                      f"Check out '{row['target_branch']}' before refreshing or approving.")
        else:
            candidate = self._candidate_commit(child, snapshot, row["job_id"])
            preview = _git(target, "merge-tree", "--write-tree", "--name-only", snapshot["target_head"], candidate,
                           check=False)
            if preview.returncode not in (0, 1):
                raise ToolError("Git merge preflight failed; nothing was changed.")
            if preview.returncode == 1:
                status = "conflict"
                conflicted = self._conflicted_names(preview.stdout)
                reason = "Git merge preflight reported conflicts; the original target was not modified."
            else:
                status = "target_moved"
                reason = ("The target branch moved after this revision was reviewed; nothing was merged. "
                          "Call refresh_orca_worktree_job to rebase this job onto the new target, inspect the "
                          "resulting diff, and approve its new revision.")
        response = {**summary, "review_status": status, "target_changed": False, "target_moved": True,
                    "refresh_available": status == "target_moved" and snapshot["target_branch"] == row["target_branch"],
                    "base_commit": row["base_commit"], "target_head": snapshot["target_head"],
                    "conflicted_files": conflicted, "conflict": "\n".join(conflicted)[:4000], "reason": reason}
        return self._record_outcome(row, key, "approve", expected_revision, status, response, review_status=status)

    @staticmethod
    def _conflicted_names(stdout: bytes) -> list[str]:
        lines = stdout.decode("utf-8", "replace").splitlines()
        names = []
        for line in lines[1:]:
            if not line.strip():
                break
            names.append(line.strip())
        return names[:200]

    def refresh_worktree_job(self, project: str, job_id: str, key: str, expected_revision: str,
                             human_confirmed: bool, server_project: str) -> dict:
        """Rebase the exact reviewed content onto the target branch's current commit in the same child.

        Path: Orca identity verification, then local Git limited to the recorded repository: an in-memory
        `merge-tree` against the recorded base, a new commit object, and `reset --keep` on the clean child.
        The target is only read. Conflicts change nothing."""
        if human_confirmed is not True:
            raise ToolError("Refresh requires human_confirmed=true and the exact reviewed revision.")
        row = self.resolve_existing_order(project, job_id, server_project=server_project)
        self._require_isolated_row(row)
        with self._job_lease(job_id), _review_action_lease(self.directory / "review-lease.sqlite3"):
            row = self._recovered_row(job_id)
            replay = self._review_action_replay(row, key, "refresh", expected_revision)
            if replay is not None:
                return replay
            if row["review_status"] in REVIEW_BLOCKED_STATES or row["status"] not in {"completed", "failed"}:
                raise ToolError("Only a settled, retained, unmerged isolated job can be refreshed.")
            snapshot = self._review_snapshot(row, include_diff=False)
            if snapshot["revision"] != expected_revision:
                raise ToolError("Review revision is outdated; call get_orca_job_diff before refreshing changed content.")
            child = self._recorded_git_root(row["child_workspace_path"])
            target = self._recorded_git_root(row["target_workspace_path"])
            summary = isolation_summary_from_row(row)
            old_base = row["base_commit"]
            if snapshot["target_branch"] != row["target_branch"]:
                raise ToolError(
                    f"The original workspace has another branch checked out; Bridge refreshes only onto "
                    f"'{row['target_branch']}'. Nothing was changed."
                )
            new_base = self._branch_head(target, row["target_branch"])
            common = {**summary, "previous_base": old_base, "target_branch": row["target_branch"],
                      "target_head": new_base, "target_changed": False, "old_revision": expected_revision}
            if new_base == old_base:
                response = {**common, "status": "already_current", "review_status": row["review_status"],
                            "revision": expected_revision, "base_commit": old_base, "child_changed": False,
                            "reason": "The target branch has not moved; nothing was changed."}
                return self._record_outcome(row, key, "refresh", expected_revision, "already_current", response)
            if not self._is_ancestor(target, old_base, new_base):
                response = {**common, "status": "refused", "review_status": row["review_status"], "child_changed": False,
                            "reason": "The target branch no longer contains the recorded base (history was rewritten); "
                                      "Bridge will not rebase onto it. Nothing was changed."}
                return self._record_outcome(row, key, "refresh", expected_revision, "refused", response)
            if not self._is_ancestor(child, old_base, snapshot["head_commit"]):
                raise ToolError("The child work branch no longer descends from the recorded base; nothing was changed.")
            candidate = self._candidate_commit(child, snapshot, job_id)
            preview = _git(target, "merge-tree", "--write-tree", "--name-only", f"--merge-base={old_base}",
                           new_base, candidate, check=False)
            if preview.returncode not in (0, 1):
                raise ToolError("Git merge preflight failed; nothing was changed.")
            if preview.returncode == 1:
                conflicted = self._conflicted_names(preview.stdout)
                response = {**common, "status": "conflict", "review_status": "conflict", "child_changed": False,
                            "base_commit": old_base, "revision": expected_revision, "conflicted_files": conflicted,
                            "reason": "Rebasing onto the target's current commit conflicts. The child worktree, its "
                                      "uncommitted work and the target were left unchanged; revise or discard the job."}
                return self._record_outcome(row, key, "refresh", expected_revision, "conflict", response,
                                            review_status="conflict")
            new_tree = preview.stdout.decode("utf-8", "replace").splitlines()[0].strip().lower()
            refreshed_commit = _git(
                child, *BRIDGE_GIT_IDENTITY, "commit-tree", new_tree, "-p", new_base,
                "-m", f"Agent Bridge job {job_id} refreshed onto {new_base}",
            ).stdout.decode().strip().lower()
            collisions = self._ignored_collisions(child, candidate, refreshed_commit)
            if collisions:
                response = {**common, **self._ignored_collision_response(summary, collisions, "child"),
                            "review_status": row["review_status"], "base_commit": old_base,
                            "revision": expected_revision}
                return self._record_outcome(row, key, "refresh", expected_revision, "ignored_collision", response)
            plan = {"prior_review_status": row["review_status"], "prior_base": old_base,
                    "prior_head": snapshot["head_commit"], "prior_tree": snapshot["tree"],
                    "new_base": new_base, "new_tree": new_tree, "refreshed_commit": refreshed_commit,
                    "child_was_dirty": snapshot["dirty"]}
            self._start_review_action(row, key, "refresh", expected_revision, plan)
            self._transition_review(row, key, "refreshing")
            try:
                materialized = self._materialize_reviewed_content(
                    child, snapshot, job_id, f"Agent Bridge reviewed content for job {job_id} before refresh")
                if materialized is None:
                    response = {**common, "status": "content_changed", "review_status": plan["prior_review_status"],
                                "reason": "The child changed after review; it was not refreshed. Inspect get_orca_job_diff."}
                    self._settle_action(row["project"], key, job_id, "content_changed", response,
                                        job_updates={"review_status": plan["prior_review_status"]},
                                        only_if_review_status="refreshing")
                    raise ToolError(response["reason"])
                # The child is clean here, so --keep only moves the branch and files the refresh changes.
                _git(child, "reset", "--keep", refreshed_commit)
                head = _git(child, "rev-parse", "HEAD").stdout.decode().strip().lower()
                if head != refreshed_commit or self._status_entries(child):
                    raise ToolError("The child did not reach the refreshed commit cleanly.")
            except ToolError as error:
                if self._action_still_in_flight(row, key):
                    outcome = self._reconcile_action(self._fresh_row(job_id), self._action_record(row, key))
                    if outcome.get("status") == "refreshed":
                        return {**outcome, "warning": str(error)[:500]}
                raise
            except Exception as error:
                outcome = self._reconcile_action(self._fresh_row(job_id), self._action_record(row, key))
                if outcome.get("status") == "refreshed":
                    return outcome
                raise ToolError(f"Refresh was interrupted ({type(error).__name__}); recorded outcome: "
                                f"{outcome.get('status')}. {outcome.get('reason', '')}") from error
            revision = self._revision(new_base, refreshed_commit, new_tree)
            refresh_record = {"previous_base": old_base, "new_base": new_base, "refreshed_commit": refreshed_commit,
                              "revision": revision, "previous_revision": expected_revision, "at": time.time()}
            response = {**common, "status": "refreshed", "review_status": "review_pending", "base_commit": new_base,
                        "refreshed_commit": refreshed_commit, "revision": revision, "child_changed": True,
                        "approved_revision": None, "replayed": False,
                        "reason": "Approve only this new revision after inspecting the diff; approvals of earlier "
                                  "revisions are rejected.",
                        "operation_path": "Orca identity checks, then local Git merge-tree, commit-tree and reset --keep "
                                          "in the recorded child; the target was only read"}
            self._settle_action(
                row["project"], key, job_id, "refreshed", response,
                job_updates={"base_commit": new_base, "review_status": "review_pending", "review_revision": revision,
                             "approved_revision": None},
                detail_updates={"last_refresh": refresh_record},
                only_if_review_status="refreshing",
            )
            fresh = self._review_snapshot(self._fresh_row(job_id), include_diff=True)
            return {**response, "diff": fresh["diff"], "diff_sha256": fresh["diff_sha256"], "files": fresh["files"],
                    "revision_matches_inspection": fresh["revision"] == revision}

    def discard_worktree_job(self, project: str, job_id: str, key: str, expected_revision: str,
                             human_confirmed: bool, server_project: str) -> dict:
        if human_confirmed is not True:
            raise ToolError("Discard requires human_confirmed=true and affects only this job's child worktree.")
        row = self.resolve_existing_order(project, job_id, server_project=server_project)
        self._require_isolated_row(row)
        with self._job_lease(job_id), _review_action_lease(self.directory / "review-lease.sqlite3"):
            row = self._recovered_row(job_id)
            replay = self._review_action_replay(row, key, "discard", expected_revision)
            if replay is not None:
                return replay
            if row["review_status"] == "merged":
                raise ToolError("A merged job cannot be discarded; use cleanup_orca_worktree_job to remove its child safely.")
            if row["review_status"] in {"discard_partial", "discard_unknown"}:
                # Re-check only: an earlier removal already ran, so never remove or force again here.
                plan = {**self._removal_plan(row), "prior_review_status": "review_pending"}
                self._start_review_action(row, key, "discard", expected_revision, plan)
                return self._settle_removal(row, key, "discard", plan, orca_error=None,
                                            expect_review_status=row["review_status"])
            if row["review_status"] in REVIEW_BLOCKED_STATES or row["status"] in {"queued", "running", "unknown"}:
                raise ToolError("A merged or active isolated job cannot be discarded.")
            snapshot = self._review_snapshot(row, include_diff=False)
            if snapshot["revision"] != expected_revision:
                raise ToolError("Review revision is outdated; inspect the changed content before discarding it.")
            seen = worktree_detail_from_row(row).get("ignored_seen")
            seen_fingerprint = seen.get(expected_revision) if isinstance(seen, dict) else None
            if snapshot["ignored_count"] and snapshot["ignored_fingerprint"] != seen_fingerprint:
                listed = ", ".join(snapshot["ignored_entries"][:20])
                raise ToolError(
                    f"The child holds ignored local files that the inspection of this revision did not show "
                    f"({listed}); nothing was discarded. Move them out of the child to keep them, or call "
                    "get_orca_job_diff to review them and then discard again."
                )
            forced = snapshot["dirty"] or bool(snapshot["ignored_count"])
            plan = self._removal_plan(row, forced=forced)
            self._start_review_action(row, key, "discard", expected_revision, plan)
            self._transition_review(row, key, "discarding")
            args = ["worktree", "rm", "--worktree", f"identity:{row['child_workspace_identity_key']}"]
            if forced:
                # Only the exact reviewed, human-confirmed content and inspected ignored files are discarded.
                args.append("--force")
            orca_error = None
            try:
                self.orca(*args, "--json")
            except Exception as error:
                orca_error = getattr(error, "error_message", None) or getattr(error, "code", None) or type(error).__name__
            return self._settle_removal(row, key, "discard", plan, orca_error=orca_error)

    def cleanup_worktree_job(self, project: str, job_id: str, key: str, human_confirmed: bool,
                             server_project: str) -> dict:
        """Remove a merged job's verified child without force, only if nothing changed there since the merge."""
        if human_confirmed is not True:
            raise ToolError("Cleanup requires human_confirmed=true and affects only this job's child worktree.")
        row = self.resolve_existing_order(project, job_id, server_project=server_project)
        self._require_isolated_row(row)
        with self._job_lease(job_id), _review_action_lease(self.directory / "review-lease.sqlite3"):
            row = self._recovered_row(job_id)
            bound = row["approved_revision"] or ""
            replay = self._review_action_replay(row, key, "cleanup", bound)
            if replay is not None:
                return replay
            if row["review_status"] != "merged":
                raise ToolError("Only a merged isolated job can be cleaned up; use discard_orca_worktree_job for unmerged work.")
            summary = isolation_summary_from_row(row)
            detail = worktree_detail_from_row(row)
            if detail.get("child_state") == "removed":
                response = {**summary, "status": "already_removed", "removed": False, "target_changed": False,
                            "reason": "This job's child was already removed; nothing was done."}
                return self._record_outcome(row, key, "cleanup", bound, "already_removed", response)
            merged_commit = self._merged_commit(row)
            if not merged_commit:
                raise ToolError("Bridge cannot prove which commit was merged; it will not remove the child.")
            plan = self._removal_plan(row, merged_commit=merged_commit, prior_child_state=detail.get("child_state"))
            try:
                verified = self._verify_child(row)
            except ChildWorkspaceError as error:
                if error.state != "child_missing":
                    raise
                # Orca no longer tracks the child: only re-check; never delete a leftover directory.
                self._start_review_action(row, key, "cleanup", bound, plan)
                return self._settle_removal(row, key, "cleanup", plan, orca_error=None)
            child = verified["child"]
            head = _git(child, "rev-parse", "HEAD").stdout.decode().strip().lower()
            entries = self._status_entries(child, ignored=True)
            blockers: dict = {}
            if head != merged_commit:
                if self._is_ancestor(child, merged_commit, head):
                    later = _git(child, "rev-list", f"{merged_commit}..{head}").stdout.decode().split()
                    blockers["commits_since_merge"] = later[:50]
                else:
                    blockers["work_branch_rewritten"] = head
            if entries:
                blockers["changed_untracked_or_ignored"] = entries[:100]
            if blockers:
                reason = ("The child changed after the merge; Bridge will not remove it or force removal. Commit, move "
                          "or delete those changes yourself, then retry cleanup with a new key.")
                response = {**summary, "status": "cleanup_blocked", "removed": False, "target_changed": False,
                            "child_state": "cleanup_blocked", "blockers": blockers, "merged_commit": merged_commit,
                            "reason": reason}
                return self._record_outcome(
                    row, key, "cleanup", bound, "cleanup_blocked", response,
                    detail_updates={"child_state": "cleanup_blocked", "child_reason": reason,
                                    "child_action": "Resolve the listed changes, then retry with a new key."},
                )
            self._start_review_action(row, key, "cleanup", bound, plan)
            self._update_detail(job_id, child_state="removing")
            orca_error = None
            try:
                self.orca("worktree", "rm", "--worktree", f"identity:{row['child_workspace_identity_key']}", "--json")
            except Exception as error:
                orca_error = getattr(error, "error_message", None) or getattr(error, "code", None) or type(error).__name__
            return self._settle_removal(row, key, "cleanup", plan, orca_error=orca_error)

    def launch(self, row, folder):
        selector = row["target_workspace_selector"]
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError("Order has no pinned target_workspace_selector; refusing to launch.")
        if _row_has_pinned_orca_identity(row) and self.executable.suffix.lower() != ".py":
            snapshot = self._list_orca_snapshot()
            matched = match_project_by_pinned_identity(
                snapshot,
                repo_id=row["orca_repo_id"],
                project_id=row["orca_project_id"],
                setup_id=row["orca_setup_id"],
                workspace_id=row["orca_workspace_id"],
                workspace_identity_key=row["orca_workspace_identity_key"],
                workspace_selector=selector,
                path=row["target_workspace_path"],
                kind=row["target_kind"],
            )
            if matched is None:
                label = row["target_display_name"] or row["orca_project_id"] or row["orca_repo_id"] or selector
                raise PreLaunchIdentityMismatchError(
                    f"Pinned Orca project '{label}' no longer matches a registered Orca project/workspace identity "
                    "(unregistered, replaced, or workspace identity changed); refusing to launch."
                )
            if matched.get("availability") == "tool_unavailable":
                reason = str(matched.get("unavailable_reason") or "git_unavailable")
                raise GitUnavailableError(
                    matched.get("unavailable_prompt")
                    or f"Pinned Git project '{matched.get('display_name') or selector}' cannot be verified because Git CLI is unavailable; refusing to launch.",
                    details={"reason": reason, "project": matched},
                )
            if matched.get("availability") != "available" or not matched.get("workspace_selector"):
                raise PreLaunchIdentityMismatchError(
                    matched.get("relocation_prompt")
                    or f"Pinned Orca project '{matched.get('display_name') or selector}' disappeared on disk; refusing to launch."
                )
            if row["isolation_mode"] == "worktree" and (
                str(matched.get("git_head") or "").lower() != row["base_commit"]
                or str(matched.get("branch") or "").removeprefix("refs/heads/") != row["target_branch"]
            ):
                raise PreLaunchIdentityMismatchError(
                    "The original target branch or HEAD moved before isolated launch; no child worktree was created."
                )
        # Before any side effect (child worktree, terminal, worker): the agent must still be startable in Orca.
        self._verify_agent_before_launch(row)
        launch_target = self._prepare_isolated_worktree(row)
        selector = launch_target["selector"]
        folder.mkdir()
        spec = folder / "task.txt"
        spec.write_bytes(row["body"].encode("utf-8"))
        term_reply = self.orca("terminal", "create", "--worktree", selector, "--shell", "cmd.exe",
                               "--title", "Agent Bridge text order", "--keep-open")
        term_obj = term_reply.get("terminal") if isinstance(term_reply, dict) and isinstance(term_reply.get("terminal"), dict) else {}
        coordinator = term_obj["handle"]
        try:
            pinned_ws = launch_target["workspace_id"]
            pinned_repo = row["orca_repo_id"]
            term_ws = term_obj.get("worktreeId")
            if isinstance(term_ws, str) and term_ws.strip():
                if (
                    isinstance(pinned_ws, str)
                    and pinned_ws.strip()
                    and _normalize_workspace_id(pinned_ws) != _normalize_workspace_id(term_ws)
                ):
                    raise PreLaunchIdentityMismatchError(
                        f"Orca coordinator terminal opened in workspace '{term_ws}' instead of pinned workspace '{pinned_ws}'; refusing to launch worker."
                    )
                if isinstance(pinned_repo, str) and pinned_repo.strip() and "::" in term_ws:
                    term_repo = term_ws.split("::", 1)[0].strip()
                    if term_repo and term_repo != pinned_repo.strip():
                        raise PreLaunchIdentityMismatchError(
                            f"Orca coordinator terminal opened for repo '{term_repo}' instead of pinned repo '{pinned_repo}'; refusing to launch worker."
                        )
            options = ["--agent", row["agent"]]
            for field in ("model", "effort"):
                if row[field] is not None:
                    options.extend(["--" + field, row[field]])
            start = normalize_worker_start(self.orca(
                "orchestration", "worker-start", "--from", coordinator, "--worktree", selector,
                *options, "--spec-file", str(spec), "--task-title", "Agent Bridge text order", "--full",
            ))
            returned_ws = start.get("workspace") if isinstance(start, dict) else None
            if isinstance(pinned_ws, str) and pinned_ws.strip():
                if (
                    not isinstance(returned_ws, str)
                    or not returned_ws.strip()
                    or _normalize_workspace_id(pinned_ws) != _normalize_workspace_id(returned_ws)
                ):
                    raise WorkspaceMismatchError(
                        f"Orca launched into workspace '{returned_ws}' instead of pinned workspace '{pinned_ws}'."
                    )
            if (
                isinstance(pinned_repo, str)
                and pinned_repo.strip()
                and isinstance(returned_ws, str)
                and "::" in returned_ws
            ):
                ret_repo = returned_ws.split("::", 1)[0].strip()
                if ret_repo and ret_repo != pinned_repo.strip():
                    raise WorkspaceMismatchError(
                        f"Orca launched for repo '{ret_repo}' instead of pinned repo '{pinned_repo}'."
                    )
            requested = {"agent": row["agent"], "model": row["model"], "effort": row["effort"]}
            receipt = {
                **start,
                "coordinator": coordinator,
                "bridge_launch_request": requested,
                "bridge_launch_verification": verify_launch_receipt(requested, start),
            }
            with self.connection() as db:
                db.execute("UPDATE real_job SET launch_json=?, review_status=CASE WHEN isolation_mode='worktree' THEN 'active' ELSE review_status END WHERE job_id=?",
                           (json.dumps(receipt), row["job_id"]))
        except Exception:
            self.close_coordinator(coordinator)
            raise

    def close_coordinator(self, coordinator):
        try:
            self.orca("terminal", "close", "--terminal", coordinator)
        except Exception:
            log.warning("Could not close a text-order coordinator")

    def read_report(self, row, run, task, dispatch):
        inbox = self.orca("orchestration", "inbox", "--run", run, "--full")
        from text_continuation import resolve_job_report_from_inbox

        return resolve_job_report_from_inbox(
            self, row, inbox, run, task, dispatch,
            await_linked_followup=row["review_status"] == "revision_in_flight",
        )
