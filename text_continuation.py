"""Manual user-confirmed continuation for fixed text orders using public Orca orchestration.

Policy (verified on Orca 1.4.280):
- Manual continuation is allowed ONLY for a verified active original Dispatch after explicit
  human confirmation (`human_confirmed=True`), exact job-to-dispatch identity recheck, and
  durable idempotency/concurrency fencing.
- Completed jobs return their existing verified success result without sending.
- Known closed/settled/failed, unverified, identity-mismatched, or missing targets never
  send and never silently create a job.
- Active continuation invokes ONLY public `orca orchestration send --to dispatch:<id>` with
  a fixed, bounded continuation instruction and a durable `--retry-request` UUID.
- Earlier strict no-followup assumption applies everywhere EXCEPT when a verified active
  original Dispatch races with settlement during a confirmed send and upstream Orca creates
  a linked follow-up (`followUpOf`). When that happens, verified follow-up IDs are returned,
  strictly distinguished from the original Dispatch, and linked to the original job for
  truthful status/result retrieval and Mammouth completion reporting.
- Ambiguous sends (timeout, transport failure, crash/restart mid-send, or unverified receipt)
  are persisted durably as `ambiguous` and are NEVER automatically resent.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import re
import sqlite3
import time
from typing import Annotated
from uuid import uuid4

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, StrictBool

from orca_projects import canonical_windows_path_key
from server import JOB_ID_PATTERN, KEY_PATTERN
from text_orders import (
    reject_unexpected_arguments,
    target_summary_from_row,
)


CONTINUATION_SUBJECT = "Manual continuation: finish remaining original acceptance criteria"
CONTINUATION_BODY = (
    "Human-confirmed manual continuation for this job. "
    "Only finish the remaining original acceptance criteria. "
    "If already complete, return completed via worker_done and stop immediately. "
    "Do not repeat completed steps, do not widen scope, and do not start unrelated work."
)

CONTINUATION_INSTRUCTION_SCOPE = {
    "finish_remaining_original_criteria_only": True,
    "return_completed_and_stop_if_already_done": True,
    "do_not_repeat_completed_steps": True,
    "do_not_widen_scope": True,
}

ALLOWED_ORCA_READ_COMMANDS = frozenset({
    ("orchestration", "worker-show"),
    ("orchestration", "inbox"),
})
ALLOWED_ORCA_SEND_COMMAND = ("orchestration", "send")

DISPATCH_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# Error codes that prove upstream refused before applying any delivery/follow-up effect
# (when effectsApplied is not explicitly True).
DEFINITIVE_NO_EFFECT_CODES = frozenset({
    "invalid_argument",
    "no_active_sender_terminal",
    "dispatch_not_found",
    "dispatch_inactive",
    "worker_workspace_gone",
})

UNKNOWN_OUTCOME_CODES = frozenset({
    "runtime_unavailable",
    "remote_runtime_unavailable",
    "runtime_timeout",
    "invalid_runtime_response",
    "delivery_in_progress",
    "orca_unavailable",
})

ORCA_CONTINUATION_POLICY = {
    "delivery_supported": True,
    "verified_orca_version": "1.4.280",
    "send_primitive": "orca orchestration send --to dispatch:<original_dispatch_id>",
    "race_followup_policy": (
        "Allowed only when a verified active original Dispatch races with settlement during a "
        "human-confirmed send and upstream Orca creates a linked follow-up (followUpOf). "
        "Known settled, closed, failed, unverified, or missing targets never send."
    ),
    "ambiguous_send_policy": (
        "Ambiguous sends (timeout, runtime error, crash/restart mid-send, or unverified receipt) "
        "are recorded durably and never automatically resent."
    ),
}

CONTINUATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS continuation_attempts (
    idempotency_key TEXT NOT NULL,
    project TEXT NOT NULL,
    job_id TEXT NOT NULL,
    orca_request_id TEXT NOT NULL,
    original_run_id TEXT,
    original_task_id TEXT,
    original_dispatch_id TEXT,
    target_dispatch_id TEXT,
    state TEXT NOT NULL CHECK (state IN (
        'in_flight',
        'sent',
        'followup_created',
        'ambiguous',
        'refused',
        'already_completed',
        'blocked'
    )),
    delivery_mode TEXT,
    message_id TEXT,
    followup_run_id TEXT,
    followup_task_id TEXT,
    followup_dispatch_id TEXT,
    followup_of_dispatch_id TEXT,
    followup_delivery TEXT,
    followup_state TEXT,
    error_code TEXT,
    receipt_json TEXT,
    response_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (project, idempotency_key)
)
"""

CONTINUATION_INDEX = """
CREATE INDEX IF NOT EXISTS idx_continuation_attempts_job
ON continuation_attempts (project, job_id, created_at)
"""


def init_continuation_schema(db: sqlite3.Connection) -> None:
    """Create durable continuation tracking tables inside orders.sqlite3."""
    db.execute(CONTINUATION_SCHEMA)
    db.execute(CONTINUATION_INDEX)


def _orca_read(orders, *args):
    """Run strictly read-only public Orca CLI inspection commands."""
    if len(args) < 2 or (args[0], args[1]) not in ALLOWED_ORCA_READ_COMMANDS:
        raise RuntimeError("Mutating or non-whitelisted Orca command refused.")
    return orders.orca(*args)


def _orca_send_dispatch(
    orders,
    *,
    dispatch_id: str,
    run_id: str,
    coordinator: str | None,
    orca_request_id: str,
):
    """Send the single bounded manual continuation instruction to one verified Dispatch ID.

    Refuses freeform destinations, group addresses, terminal handles, session IDs, or
    arbitrary message bodies.
    """
    if not isinstance(dispatch_id, str) or DISPATCH_ID_PATTERN.fullmatch(dispatch_id) is None:
        raise RuntimeError("Invalid target dispatch identifier.")
    if not isinstance(run_id, str) or not run_id.strip():
        raise RuntimeError("Invalid target run identifier.")
    if not isinstance(orca_request_id, str) or UUID_PATTERN.fullmatch(orca_request_id) is None:
        raise RuntimeError("Invalid orchestration request identifier.")

    send_args = [
        *ALLOWED_ORCA_SEND_COMMAND,
        "--to",
        f"dispatch:{dispatch_id}",
        "--run",
        run_id,
    ]
    if isinstance(coordinator, str) and coordinator.strip():
        send_args.extend(["--from", coordinator.strip()])
    send_args.extend([
        "--subject",
        CONTINUATION_SUBJECT,
        "--body",
        CONTINUATION_BODY,
        "--retry-request",
        orca_request_id,
        "--full",
    ])
    return orders.orca(*send_args)


@contextmanager
def _continuation_lease(orders):
    """Acquire a non-blocking cross-thread / cross-process SQLite lease for sending.

    Stored in a dedicated SQLite file so holding it during an Orca CLI send never blocks
    reads/writes on orders.sqlite3, while an abrupt process crash releases the OS lock
    automatically so a restarted process can detect and fence any orphaned `in_flight` row.
    """
    lease_path = orders.directory / "continuation-lease.sqlite3"
    with closing(sqlite3.connect(lease_path, timeout=0, isolation_level=None)) as lease:
        acquired = False
        try:
            lease.execute("BEGIN IMMEDIATE")
            acquired = True
        except sqlite3.OperationalError as error:
            msg = str(error).lower()
            if (
                error.sqlite_errorcode in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                or "locked" in msg
                or "busy" in msg
            ):
                acquired = False
            else:
                raise
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    lease.execute("ROLLBACK")
                except sqlite3.Error:
                    pass


def _parse_json_object(raw) -> dict | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _load_launch_receipt(orders, row) -> dict | None:
    """Load the durable original launch receipt from SQLite or intact legacy launch.json."""
    raw = row["launch_json"]
    if not raw:
        legacy = orders.directory / row["job_id"] / "launch.json"
        if legacy.is_symlink():
            return None
        try:
            raw = legacy.read_text(encoding="utf-8")
        except OSError:
            return None
    launch = _parse_json_object(raw)
    if launch is None:
        return None
    ids = tuple(launch.get(k) for k in ("runId", "taskId", "dispatchId"))
    if not all(isinstance(value, str) and value for value in ids):
        return None
    return launch


def _normalize_workspace_id(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("\\", "/").strip().lower()


def _verify_identity(
    launch: dict,
    worker_show,
    *,
    pinned_workspace_id: str | None = None,
    pinned_repo_id: str | None = None,
    pinned_project_id: str | None = None,
    pinned_setup_id: str | None = None,
    pinned_workspace_identity_key: str | None = None,
    pinned_workspace_path: str | None = None,
) -> tuple[bool, str | None]:
    """Verify exact original job-to-dispatch identity across launch receipt, all pinned Orca IDs, and worker-show."""
    if not isinstance(worker_show, dict):
        return False, "Invalid worker-show payload."
    dispatch = worker_show.get("dispatch")
    if not isinstance(dispatch, dict):
        return False, "Missing dispatch record in worker-show."

    run_id = launch["runId"]
    task_id = launch["taskId"]
    dispatch_id = launch["dispatchId"]

    if (
        dispatch.get("id") != dispatch_id
        or dispatch.get("taskId") != task_id
        or dispatch.get("runId") != run_id
    ):
        return False, "Dispatch identifiers do not match the job launch receipt."

    if dispatch.get("followUpOf") is not None:
        return False, "Dispatch unexpectedly references a follow-up lineage."

    worker = worker_show.get("worker")
    if isinstance(worker, dict) and worker.get("dispatchId") is not None:
        if worker.get("dispatchId") != dispatch_id:
            return False, "Worker record dispatchId does not match the launch receipt."

    projection = worker_show.get("projection")
    if isinstance(projection, dict):
        for field, expected in (("dispatchId", dispatch_id), ("taskId", task_id), ("runId", run_id)):
            actual = projection.get(field)
            if actual is not None and actual != expected:
                return False, f"Projection {field} does not match the launch receipt."

    terminal_resource = worker_show.get("terminalResource")
    if isinstance(terminal_resource, dict):
        owner = terminal_resource.get("ownerDispatchId")
        if isinstance(owner, str) and owner and owner != dispatch_id:
            return False, "Terminal resource is now owned by a different Dispatch."

    expected_handle = launch.get("terminal")
    if isinstance(expected_handle, str) and expected_handle:
        observed_handles = []
        for candidate in (
            dispatch.get("assigneeHandle"),
            worker.get("agentTerminalHandle") if isinstance(worker, dict) else None,
            terminal_resource.get("terminalHandle") if isinstance(terminal_resource, dict) else None,
        ):
            if isinstance(candidate, str) and candidate:
                observed_handles.append(candidate)
        if not observed_handles or any(handle != expected_handle for handle in observed_handles):
            return False, "Observed worker handle does not match the launch receipt."

    proj_ws_obj = (
        projection.get("workspace")
        if isinstance(projection, dict) and isinstance(projection.get("workspace"), dict)
        else {}
    )
    proj_ws = proj_ws_obj.get("id")
    observed_workspaces = [
        candidate
        for candidate in (
            worker.get("worktreeId") if isinstance(worker, dict) else None,
            proj_ws,
            terminal_resource.get("worktreeId") if isinstance(terminal_resource, dict) else None,
        )
        if isinstance(candidate, str) and candidate
    ]

    expected_workspace = launch.get("workspace")
    if isinstance(expected_workspace, str) and expected_workspace:
        if not observed_workspaces or any(ws != expected_workspace for ws in observed_workspaces):
            return False, "Observed worker workspace does not match the launch receipt."

    if isinstance(pinned_workspace_id, str) and pinned_workspace_id.strip():
        expected_pinned = _normalize_workspace_id(pinned_workspace_id)
        if isinstance(expected_workspace, str) and expected_workspace.strip():
            if _normalize_workspace_id(expected_workspace) != expected_pinned:
                return False, "Launch receipt workspace does not match the order's pinned Orca workspace."
        if not observed_workspaces or any(
            _normalize_workspace_id(ws) != expected_pinned for ws in observed_workspaces
        ):
            return False, "Observed worker workspace does not match the order's pinned Orca workspace."

    if isinstance(pinned_repo_id, str) and pinned_repo_id.strip():
        exp_repo = pinned_repo_id.strip()
        observed_repo_ids: list[str] = []
        for candidate in (
            worker.get("repoId") if isinstance(worker, dict) else None,
            proj_ws_obj.get("repoId"),
            terminal_resource.get("repoId") if isinstance(terminal_resource, dict) else None,
        ):
            if isinstance(candidate, str) and candidate.strip():
                observed_repo_ids.append(candidate.strip())
        for ws in (expected_workspace, *observed_workspaces):
            if isinstance(ws, str) and "::" in ws:
                repo_prefix = ws.split("::", 1)[0].strip()
                if repo_prefix:
                    observed_repo_ids.append(repo_prefix)
        if any(rid != exp_repo for rid in observed_repo_ids):
            return False, "Observed worker repo ID does not match the order's pinned Orca repo ID."

    if isinstance(pinned_project_id, str) and pinned_project_id.strip():
        exp_proj = pinned_project_id.strip()
        for candidate in (
            worker.get("projectId") if isinstance(worker, dict) else None,
            proj_ws_obj.get("projectId"),
        ):
            if isinstance(candidate, str) and candidate.strip() and candidate.strip() != exp_proj:
                return False, "Observed worker project ID does not match the order's pinned Orca project ID."

    if isinstance(pinned_setup_id, str) and pinned_setup_id.strip():
        exp_setup = pinned_setup_id.strip()
        for candidate in (
            worker.get("setupId") if isinstance(worker, dict) else None,
            worker.get("projectHostSetupId") if isinstance(worker, dict) else None,
            proj_ws_obj.get("setupId"),
            proj_ws_obj.get("projectHostSetupId"),
        ):
            if isinstance(candidate, str) and candidate.strip() and candidate.strip() != exp_setup:
                return False, "Observed worker setup ID does not match the order's pinned Orca setup ID."

    if isinstance(pinned_workspace_identity_key, str) and pinned_workspace_identity_key.strip():
        exp_key = pinned_workspace_identity_key.strip()
        proj_ident = proj_ws_obj.get("identity") if isinstance(proj_ws_obj.get("identity"), dict) else {}
        worker_ident = worker.get("identity") if isinstance(worker, dict) and isinstance(worker.get("identity"), dict) else {}
        for candidate in (
            launch.get("workspaceIdentityKey"),
            worker.get("workspaceIdentityKey") if isinstance(worker, dict) else None,
            worker_ident.get("key"),
            proj_ws_obj.get("identityKey"),
            proj_ws_obj.get("workspaceIdentityKey"),
            proj_ident.get("key"),
        ):
            if isinstance(candidate, str) and candidate.strip() and candidate.strip() != exp_key:
                return False, "Observed worker workspace identity key does not match the order's pinned workspace identity."

    if (
        isinstance(pinned_workspace_path, str)
        and pinned_workspace_path.strip()
        and any(
            isinstance(v, str) and v.strip()
            for v in (
                pinned_workspace_id,
                pinned_repo_id,
                pinned_project_id,
                pinned_setup_id,
                pinned_workspace_identity_key,
            )
        )
    ):
        exp_path_key = canonical_windows_path_key(pinned_workspace_path)
        observed_paths: list[str] = []
        for candidate in (
            worker.get("path") if isinstance(worker, dict) else None,
            proj_ws_obj.get("path"),
        ):
            if isinstance(candidate, str) and candidate.strip():
                observed_paths.append(candidate.strip())
        for ws in observed_workspaces:
            if "::" in ws:
                path_part = ws.split("::", 1)[1].strip()
                if path_part and re.match(r"^[A-Za-z]:[/\\]", path_part):
                    observed_paths.append(path_part)
        if any(canonical_windows_path_key(p) != exp_path_key for p in observed_paths):
            return False, "Observed worker workspace path does not match the order's pinned workspace path."

    return True, None


def _has_worker_done(inbox, run_id: str, task_id: str, dispatch_id: str) -> bool | None:
    """Return True when Orca's inbox already contains a worker_done for this Dispatch."""
    if not isinstance(inbox, dict):
        return None
    messages = inbox.get("messages")
    if not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("type") != "worker_done" or message.get("run_id") != run_id:
            continue
        receipt = _parse_json_object(message.get("payload"))
        if receipt is not None and (
            receipt.get("taskId") == task_id and receipt.get("dispatchId") == dispatch_id
        ):
            return True
    return False


def find_dispatch_report(inbox, row, run_id: str, task_id: str, dispatch_id: str) -> dict | None:
    """Extract a valid worker_done report for (run_id, task_id, dispatch_id) from Orca inbox."""
    if not isinstance(inbox, dict):
        return None
    messages = inbox.get("messages")
    if not isinstance(messages, list):
        return None
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("type") != "worker_done" or message.get("run_id") != run_id:
            continue
        receipt = _parse_json_object(message.get("payload"))
        if receipt is None:
            continue
        body = message.get("body")
        if (
            receipt.get("taskId") == task_id
            and receipt.get("dispatchId") == dispatch_id
            and receipt.get("outcome") in {"succeeded", "failed"}
            and isinstance(body, str)
            and body.strip()
        ):
            return {
                "outcome": receipt["outcome"],
                "message_id": message["id"],
                "dispatch_id": dispatch_id,
                "task_sha256": hashlib.sha256(row["body"].encode("utf-8")).hexdigest(),
                "report": body,
            }
    return None


def _followup_dict_from_row(attempt) -> dict | None:
    if attempt is None or attempt["state"] != "followup_created":
        return None
    run_id = attempt["followup_run_id"]
    task_id = attempt["followup_task_id"]
    dispatch_id = attempt["followup_dispatch_id"]
    follow_up_of = attempt["followup_of_dispatch_id"]
    if not all(isinstance(v, str) and v for v in (run_id, task_id, dispatch_id, follow_up_of)):
        return None
    return {
        "run_id": run_id,
        "task_id": task_id,
        "dispatch_id": dispatch_id,
        "follow_up_of": follow_up_of,
        "delivery": attempt["followup_delivery"],
        "state": attempt["followup_state"],
    }


def get_verified_followup(
    orders,
    project: str,
    job_id: str,
    *,
    original_run_id: str | None = None,
    original_dispatch_id: str | None = None,
) -> dict | None:
    """Return the verified linked follow-up record for a job, if upstream created one."""
    with orders.connection() as db:
        row = db.execute(
            """
            SELECT * FROM continuation_attempts
            WHERE project=? AND job_id=? AND state='followup_created'
            ORDER BY created_at DESC, rowid DESC LIMIT 1
            """,
            (project, job_id),
        ).fetchone()
    fu = _followup_dict_from_row(row)
    if fu is None:
        return None
    if original_run_id is not None and fu["run_id"] != original_run_id:
        return None
    if original_dispatch_id is not None:
        if fu["follow_up_of"] != original_dispatch_id or fu["dispatch_id"] == original_dispatch_id:
            return None
    return fu


def _attempt_summary(attempt) -> dict | None:
    if attempt is None:
        return None
    original = None
    if all(
        isinstance(attempt[k], str) and attempt[k]
        for k in ("original_run_id", "original_task_id", "original_dispatch_id")
    ):
        original = {
            "run_id": attempt["original_run_id"],
            "task_id": attempt["original_task_id"],
            "dispatch_id": attempt["original_dispatch_id"],
        }
    linked = _followup_dict_from_row(attempt)
    state = attempt["state"]
    side_effect_uncertain = state in {"ambiguous", "in_flight"} or (
        linked is not None and linked.get("state") == "outcome_unknown"
    )
    return {
        "idempotency_key": attempt["idempotency_key"],
        "orca_request_id": attempt["orca_request_id"],
        "state": state,
        "delivery_mode": attempt["delivery_mode"],
        "message_id": attempt["message_id"],
        "original": original,
        "linked_followup": linked,
        "side_effect_uncertain": side_effect_uncertain,
        "error_code": attempt["error_code"],
    }


def _select_significant_attempt(db: sqlite3.Connection, project: str, job_id: str):
    """Select the highest-priority send-related continuation attempt for a job."""
    rows = db.execute(
        """
        SELECT * FROM continuation_attempts
        WHERE project=? AND job_id=?
          AND state IN ('in_flight', 'ambiguous', 'followup_created', 'sent', 'refused')
        ORDER BY created_at DESC, rowid DESC
        """,
        (project, job_id),
    ).fetchall()
    if not rows:
        return None
    priority = {"in_flight": 0, "ambiguous": 1, "followup_created": 2, "sent": 3, "refused": 4}
    return min(rows, key=lambda r: priority.get(r["state"], 99))


def get_job_continuation_summary(orders, project: str, job_id: str) -> dict | None:
    """Return truthful, redacted continuation metadata for get_orca_job when present."""
    with orders.connection() as db:
        attempt = _select_significant_attempt(db, project, job_id)
    return _attempt_summary(attempt)


def resolve_job_report_from_inbox(
    orders,
    row,
    inbox,
    run_id: str,
    task_id: str,
    dispatch_id: str,
    *,
    await_linked_followup: bool = False,
) -> dict | None:
    """Resolve the truthful settling report for a running job from Orca inbox.

    When no linked follow-up exists, returns the exact original report shape.
    When a verified linked follow-up exists (created during a confirmed continuation race):
    - If original Dispatch already emitted a valid succeeded worker_done, returns it with
      `result_source='original_dispatch'` and truthful `linked_followup` metadata.
    - Else if the verified linked follow-up emitted a valid succeeded/failed worker_done,
      returns it with `result_source='linked_followup'`, `dispatch_id=<followup_dispatch_id>`,
      `task_id=<followup_task_id>`, `original_dispatch_id=<original_dispatch_id>`,
      `original_task_id=<original_task_id>`, and `follow_up_of=<original_dispatch_id>`.
    - Else if original Dispatch failed AND the linked follow-up failed to start, returns the
      original failure report with `linked_followup` metadata.
    - Otherwise returns None so polling continues until the active follow-up reports.
    """
    orig_report = find_dispatch_report(inbox, row, run_id, task_id, dispatch_id)
    fu = get_verified_followup(
        orders,
        row["project"],
        row["job_id"],
        original_run_id=run_id,
        original_dispatch_id=dispatch_id,
    )
    if fu is None:
        return None if await_linked_followup else orig_report

    fu_report = find_dispatch_report(inbox, row, run_id, fu["task_id"], fu["dispatch_id"])
    if await_linked_followup:
        if fu_report is None:
            return None
        return {
            **fu_report,
            "run_id": run_id,
            "task_id": fu["task_id"],
            "original_dispatch_id": dispatch_id,
            "original_task_id": task_id,
            "original_message_id": orig_report.get("message_id") if orig_report else None,
            "result_source": "linked_followup",
            "follow_up_of": dispatch_id,
            "followup_delivery": fu["delivery"],
        }

    if orig_report is not None and orig_report["outcome"] == "succeeded":
        linked_meta = dict(fu)
        if fu_report is not None:
            linked_meta["settled_outcome"] = fu_report["outcome"]
            linked_meta["settled_message_id"] = fu_report["message_id"]
        return {
            **orig_report,
            "run_id": run_id,
            "task_id": task_id,
            "original_dispatch_id": dispatch_id,
            "original_task_id": task_id,
            "result_source": "original_dispatch",
            "linked_followup": linked_meta,
        }

    if fu_report is not None:
        enriched = {
            **fu_report,
            "run_id": run_id,
            "task_id": fu["task_id"],
            "original_dispatch_id": dispatch_id,
            "original_task_id": task_id,
            "result_source": "linked_followup",
            "follow_up_of": dispatch_id,
            "followup_delivery": fu["delivery"],
        }
        if orig_report is not None:
            enriched["original_dispatch_outcome"] = orig_report["outcome"]
            enriched["original_message_id"] = orig_report["message_id"]
        return enriched

    if orig_report is not None and fu.get("state") == "failed":
        return {
            **orig_report,
            "run_id": run_id,
            "task_id": task_id,
            "original_dispatch_id": dispatch_id,
            "original_task_id": task_id,
            "result_source": "original_dispatch",
            "linked_followup": dict(fu),
        }

    return None


def _extract_worker_mode(launch: dict, worker_show) -> str | None:
    worker = worker_show.get("worker") if isinstance(worker_show, dict) else None
    if isinstance(worker, dict):
        start_opts = worker.get("startOptions")
        if isinstance(start_opts, dict):
            mode_info = start_opts.get("mode")
            if isinstance(mode_info, dict) and isinstance(mode_info.get("mode"), str):
                return mode_info["mode"]
            if isinstance(mode_info, str):
                return mode_info
    mode = launch.get("mode")
    return mode if isinstance(mode, str) and mode else None


def _parse_send_receipt(
    raw_receipt,
    *,
    original_run_id: str,
    original_dispatch_id: str,
) -> dict:
    """Parse and strictly validate an Orca 1.4.280 `orchestration send` receipt.

    Handles both `--full` and concise `--json` shapes:
    - Active dispatch message: `{"message": {"id": ...}}` or `{"messageId": ...}`
    - Active dispatch relay: `{"relay": {"messageId": ..., "dispatchId": ...}}`
    - Race linked follow-up: `{"delivery": ..., "followUpOf": ..., "dispatchId": ..., "taskId": ..., ...}`
    Any malformed, missing, or mismatched identity fails closed as `ambiguous`.
    """
    if not isinstance(raw_receipt, dict):
        return {
            "kind": "ambiguous",
            "error_code": "unrecognized_send_receipt",
            "reason_detail": "Orca send returned a non-object receipt; side effect is uncertain and will not be resent.",
        }

    if "delivery" in raw_receipt and isinstance(raw_receipt.get("delivery"), str) and raw_receipt["delivery"].strip():
        delivery = raw_receipt["delivery"].strip()
        follow_up_of = raw_receipt.get("followUpOf")
        followup_dispatch_id = raw_receipt.get("dispatchId")
        followup_task_id = raw_receipt.get("taskId")
        raw_run = raw_receipt.get("runId")
        if raw_run is None and isinstance(raw_receipt.get("run"), dict):
            raw_run = raw_receipt["run"].get("id")
        followup_state = raw_receipt.get("state") if isinstance(raw_receipt.get("state"), str) else None
        turn_start = raw_receipt.get("turnStart") if isinstance(raw_receipt.get("turnStart"), str) else None

        if (
            not isinstance(follow_up_of, str)
            or follow_up_of != original_dispatch_id
            or not isinstance(followup_dispatch_id, str)
            or not followup_dispatch_id.strip()
            or followup_dispatch_id == original_dispatch_id
            or not isinstance(followup_task_id, str)
            or not followup_task_id.strip()
            or (raw_run is not None and raw_run != original_run_id)
        ):
            return {
                "kind": "ambiguous",
                "error_code": "unverified_followup_receipt",
                "reason_detail": (
                    "Orca returned a follow-up receipt whose lineage or identifiers could not be "
                    "verified against the original Dispatch; refusing to link or resend."
                ),
            }

        followup_run_id = raw_run if isinstance(raw_run, str) and raw_run else original_run_id
        safe_receipt = {
            "delivery": delivery,
            "followUpOf": follow_up_of,
            "runId": followup_run_id,
            "taskId": followup_task_id,
            "dispatchId": followup_dispatch_id,
            "state": followup_state,
            "turnStart": turn_start,
        }
        return {
            "kind": "followup_created",
            "delivery_mode": "linked_followup",
            "followup": {
                "run_id": followup_run_id,
                "task_id": followup_task_id,
                "dispatch_id": followup_dispatch_id,
                "follow_up_of": follow_up_of,
                "delivery": delivery,
                "state": followup_state,
                "turn_start": turn_start,
            },
            "side_effect_uncertain": followup_state == "outcome_unknown",
            "safe_receipt": safe_receipt,
        }

    message_id = None
    observed_dispatch = None
    message_obj = raw_receipt.get("message")
    relay_obj = raw_receipt.get("relay")
    if isinstance(message_obj, dict) and isinstance(message_obj.get("id"), str) and message_obj["id"].strip():
        message_id = message_obj["id"].strip()
    elif isinstance(relay_obj, dict) and isinstance(relay_obj.get("messageId"), str) and relay_obj["messageId"].strip():
        message_id = relay_obj["messageId"].strip()
        if isinstance(relay_obj.get("dispatchId"), str):
            observed_dispatch = relay_obj["dispatchId"]
    elif isinstance(raw_receipt.get("messageId"), str) and raw_receipt["messageId"].strip():
        message_id = raw_receipt["messageId"].strip()
        if isinstance(raw_receipt.get("dispatchId"), str):
            observed_dispatch = raw_receipt["dispatchId"]

    if not message_id:
        return {
            "kind": "ambiguous",
            "error_code": "unrecognized_send_receipt",
            "reason_detail": (
                "Orca send returned a receipt without a verified message ID or follow-up lineage; "
                "side effect is uncertain and will not be resent."
            ),
        }

    if observed_dispatch is not None and observed_dispatch != original_dispatch_id:
        return {
            "kind": "ambiguous",
            "error_code": "send_receipt_dispatch_mismatch",
            "reason_detail": (
                "Orca send receipt named a different Dispatch without follow-up lineage; "
                "side effect is uncertain and will not be resent."
            ),
        }

    warnings = raw_receipt.get("warnings")
    warning_count = len(warnings) if isinstance(warnings, list) else 0
    lifecycle = raw_receipt.get("lifecycle")
    lifecycle_action = (
        lifecycle.get("action")
        if isinstance(lifecycle, dict) and isinstance(lifecycle.get("action"), str)
        else (lifecycle if isinstance(lifecycle, str) else None)
    )
    safe_receipt = {
        "messageId": message_id,
        "dispatchId": original_dispatch_id,
        "lifecycle": lifecycle_action,
        "warningCount": warning_count,
    }
    return {
        "kind": "sent",
        "delivery_mode": "active_dispatch",
        "message_id": message_id,
        "warning_count": warning_count,
        "lifecycle": lifecycle_action,
        "safe_receipt": safe_receipt,
    }


def _classify_send_error(
    error: Exception,
    *,
    original_run_id: str,
    original_dispatch_id: str,
) -> dict:
    """Classify an exception raised by `_orca_send_dispatch` conservatively.

    Recovers concise Orca 1.4.280 follow-up receipts attached to `error.result` (when
    follow-up start returned `ok: false` with `delivery` fields). Marks errors as `refused`
    ONLY when effect-free refusal is provable; all other failures fail closed as `ambiguous`.
    """
    attached_result = getattr(error, "result", None)
    if isinstance(attached_result, dict) and "delivery" in attached_result:
        return _parse_send_receipt(
            attached_result,
            original_run_id=original_run_id,
            original_dispatch_id=original_dispatch_id,
        )

    code = getattr(error, "code", None)
    if not isinstance(code, str) or not code:
        code = str(error) if isinstance(error, RuntimeError) and str(error) else type(error).__name__
    data = getattr(error, "data", None)
    if not isinstance(data, dict):
        data = {}
    recovery = data.get("recovery") if isinstance(data.get("recovery"), dict) else {}
    effects_applied = data.get("effectsApplied")
    disposition = recovery.get("disposition")

    provably_unsent = (
        effects_applied is False
        or disposition == "not_sent"
        or (code in DEFINITIVE_NO_EFFECT_CODES and effects_applied is not True)
    )
    if provably_unsent and code not in UNKNOWN_OUTCOME_CODES:
        return {
            "kind": "refused",
            "error_code": code,
            "reason_detail": f"Orca refused the continuation send before applying effects ({code}).",
        }

    return {
        "kind": "ambiguous",
        "error_code": code if len(code) <= 80 else "ambiguous_send_error",
        "reason_detail": (
            f"Continuation send ended with an ambiguous outcome ({code}); "
            "the send may already have taken effect and will never be automatically resent."
        ),
    }


def evaluate_continuation_eligibility(
    orders,
    project: str,
    job_id: str,
    previous_confirmation_key: str | None = None,
    *,
    server_project: str | None = None,
) -> dict:
    """Read-only evaluation of fixed text order continuation eligibility.

    Inspects local durable job/continuation state and (for running jobs) public Orca
    `worker-show` and `inbox`. Always targets the order's own pinned project/workspace
    regardless of current default or caller conversation. Never sends input, never mutates
    SQLite, never creates a job/task/dispatch, and never parses terminal or private logs.
    """
    eff_server = server_project if server_project is not None else project
    row = orders.resolve_existing_order(project, job_id, server_project=eff_server)
    order_project = row["project"]
    with orders.connection() as db:
        prior_attempt = _select_significant_attempt(db, order_project, job_id)

    row_keys = set(row.keys())
    pinned_target = target_summary_from_row(row)
    routing_source = row["routing_source"] if "routing_source" in row_keys else None
    pinned_workspace_id = row["orca_workspace_id"] if "orca_workspace_id" in row_keys else None
    pinned_repo_id = row["orca_repo_id"] if "orca_repo_id" in row_keys else None
    pinned_project_id = row["orca_project_id"] if "orca_project_id" in row_keys else None
    pinned_setup_id = row["orca_setup_id"] if "orca_setup_id" in row_keys else None
    pinned_workspace_identity_key = row["orca_workspace_identity_key"] if "orca_workspace_identity_key" in row_keys else None
    pinned_workspace_path = row["target_workspace_path"] if "target_workspace_path" in row_keys else None
    prior_summary = _attempt_summary(prior_attempt)
    linked_followup = _followup_dict_from_row(prior_attempt) if prior_attempt is not None else None
    stored_result = _parse_json_object(row["result_json"])
    local_launch = _load_launch_receipt(orders, row)
    local_run_id = local_launch["runId"] if local_launch is not None else None
    local_task_id = local_launch["taskId"] if local_launch is not None else None
    local_dispatch_id = local_launch["dispatchId"] if local_launch is not None else None
    prior_uncertain = bool(prior_summary and prior_summary.get("side_effect_uncertain"))

    def response(
        target_state: str,
        reason_detail: str,
        *,
        status: str = "blocked",
        can_send: bool = False,
        target_verified: bool = False,
        block_reason: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        dispatch_id: str | None = None,
        dispatch_status: str | None = None,
        liveness: str | None = None,
        activity: str | None = None,
        worker_mode: str | None = None,
        result: dict | None = None,
        side_effect_uncertain: bool = False,
        followup: dict | None = None,
    ) -> dict:
        eff_run = run_id if run_id is not None else local_run_id
        eff_task = task_id if task_id is not None else local_task_id
        eff_dispatch = dispatch_id if dispatch_id is not None else local_dispatch_id
        original = (
            {"run_id": eff_run, "task_id": eff_task, "dispatch_id": eff_dispatch}
            if all(isinstance(v, str) and v for v in (eff_run, eff_task, eff_dispatch))
            else None
        )
        effective_block_reason = None if can_send else (block_reason or target_state)
        effective_uncertain = side_effect_uncertain or (prior_uncertain and status != "already_completed")
        return {
            "project": order_project,
            "job_id": job_id,
            "job_status": row["status"],
            "agent": row["agent"],
            "target": pinned_target,
            "routing_source": routing_source,
            "run_id": eff_run,
            "task_id": eff_task,
            "dispatch_id": eff_dispatch,
            "original": original,
            "linked_followup": followup if followup is not None else linked_followup,
            "dispatch_status": dispatch_status,
            "liveness": liveness,
            "activity": activity,
            "worker_mode": worker_mode,
            "target_state": target_state,
            "target_verified": target_verified,
            "status": status,
            "can_send": can_send,
            "delivery_supported": True,
            "block_reason": effective_block_reason,
            "side_effect_uncertain": effective_uncertain,
            "result": result,
            "prior_continuation": prior_summary,
            "reason_detail": reason_detail,
            "orca_continuation_policy": ORCA_CONTINUATION_POLICY,
        }

    job_status = row["status"]
    if job_status == "completed":
        if stored_result is not None and stored_result.get("outcome") == "succeeded":
            return response(
                "job_completed",
                "Job is already completed; returning the existing verified success result without sending.",
                status="already_completed",
                can_send=False,
                block_reason="job_completed",
                result=stored_result,
            )
        return response(
            "job_completed_unverified",
            "Job is marked completed locally without a verified succeeded result and cannot be continued.",
            result=stored_result,
        )
    if job_status == "queued":
        if "legacy_workspace_status" in row_keys and row["legacy_workspace_status"] == "ambiguous_hold":
            return response(
                "job_queued",
                "Legacy queued job is held awaiting workspace confirmation and has not been launched yet.",
            )
        return response("job_queued", "Job is queued and has not been launched yet.")
    if job_status in {"failed", "unknown"}:
        return response(
            f"job_{job_status}",
            f"Job is already in terminal local status '{job_status}' and cannot be continued.",
            result=stored_result,
        )
    if job_status != "running":
        return response(
            "job_not_running",
            f"Job is in non-running local status '{job_status}'.",
            result=stored_result,
        )

    launch = _load_launch_receipt(orders, row)
    if launch is None:
        return response(
            "unverified_launch",
            "Running job has no verified durable launch receipt (runId/taskId/dispatchId).",
        )

    run_id = launch["runId"]
    task_id = launch["taskId"]
    dispatch_id = launch["dispatchId"]

    try:
        worker_show = _orca_read(orders, "orchestration", "worker-show", "--dispatch", dispatch_id, "--full")
    except RuntimeError as error:
        if str(error) == "dispatch_not_found":
            return response(
                "dispatch_not_found",
                "Recorded Orca Dispatch was not found in the local Orca runtime.",
                run_id=run_id,
                task_id=task_id,
                dispatch_id=dispatch_id,
            )
        return response(
            "orca_unavailable",
            "Could not inspect the recorded Orca Dispatch through public Orca CLI.",
            run_id=run_id,
            task_id=task_id,
            dispatch_id=dispatch_id,
        )
    except Exception:
        return response(
            "orca_unavailable",
            "Could not inspect the recorded Orca Dispatch through public Orca CLI.",
            run_id=run_id,
            task_id=task_id,
            dispatch_id=dispatch_id,
        )

    identity_ok, mismatch_detail = _verify_identity(
        launch,
        worker_show,
        pinned_workspace_id=pinned_workspace_id,
        pinned_repo_id=pinned_repo_id,
        pinned_project_id=pinned_project_id,
        pinned_setup_id=pinned_setup_id,
        pinned_workspace_identity_key=pinned_workspace_identity_key,
        pinned_workspace_path=pinned_workspace_path,
    )
    if not identity_ok:
        return response(
            "dispatch_identity_mismatch",
            mismatch_detail or "Observed Orca Dispatch does not match the job's launch receipt.",
            target_verified=False,
            run_id=run_id,
            task_id=task_id,
            dispatch_id=dispatch_id,
        )

    try:
        inbox = _orca_read(orders, "orchestration", "inbox", "--run", run_id, "--full")
    except Exception:
        return response(
            "orca_unavailable",
            "Could not inspect the Run inbox through public Orca CLI.",
            target_verified=False,
            run_id=run_id,
            task_id=task_id,
            dispatch_id=dispatch_id,
        )

    worker_done_seen = _has_worker_done(inbox, run_id, task_id, dispatch_id)
    if worker_done_seen is None:
        return response(
            "orca_unavailable",
            "Run inbox response had an unexpected format.",
            target_verified=False,
            run_id=run_id,
            task_id=task_id,
            dispatch_id=dispatch_id,
        )

    dispatch = worker_show["dispatch"]
    projection = worker_show.get("projection") if isinstance(worker_show.get("projection"), dict) else {}
    observation = worker_show.get("observation") if isinstance(worker_show.get("observation"), dict) else {}
    terminal_resource = (
        worker_show.get("terminalResource") if isinstance(worker_show.get("terminalResource"), dict) else {}
    )

    dispatch_status = dispatch.get("status") if isinstance(dispatch.get("status"), str) else None
    outcome = projection.get("outcome") if isinstance(projection.get("outcome"), str) else None
    liveness_obj = projection.get("liveness") if isinstance(projection.get("liveness"), dict) else {}
    liveness = liveness_obj.get("verdict") if isinstance(liveness_obj.get("verdict"), str) else None
    stage_obj = projection.get("stage") if isinstance(projection.get("stage"), dict) else {}
    activity = stage_obj.get("activity") if isinstance(stage_obj.get("activity"), str) else None
    obs_status = observation.get("status") if isinstance(observation.get("status"), str) else None
    exact_worker = observation.get("exactWorker")
    addressable = observation.get("addressable")
    release_state = (
        terminal_resource.get("releaseState")
        if isinstance(terminal_resource.get("releaseState"), str)
        else None
    )
    worker_mode = _extract_worker_mode(launch, worker_show)

    common = dict(
        target_verified=True,
        run_id=run_id,
        task_id=task_id,
        dispatch_id=dispatch_id,
        dispatch_status=dispatch_status,
        liveness=liveness,
        activity=activity,
        worker_mode=worker_mode,
    )

    # Check if the original Dispatch or a verified linked follow-up already produced a settling report.
    resolved_report = resolve_job_report_from_inbox(orders, row, inbox, run_id, task_id, dispatch_id)
    if resolved_report is not None and resolved_report.get("outcome") == "succeeded":
        from_followup = resolved_report.get("result_source") == "linked_followup"
        return response(
            "followup_worker_done_received" if from_followup else "worker_done_received",
            (
                "Verified linked follow-up already reported succeeded in Orca inbox; "
                "returning the existing result without sending."
                if from_followup
                else "Original Dispatch already reported succeeded in Orca inbox; "
                "returning the existing result without sending."
            ),
            status="already_completed",
            can_send=False,
            result=resolved_report,
            **common,
        )

    if resolved_report is not None and resolved_report.get("outcome") == "failed":
        from_followup = resolved_report.get("result_source") == "linked_followup"
        return response(
            "followup_worker_done_failed" if from_followup else "worker_done_received",
            (
                "Verified linked follow-up already reported failed in Orca inbox; cannot continue."
                if from_followup
                else "Orca inbox already contains a failed worker_done report for this Dispatch."
            ),
            result=resolved_report,
            **common,
        )

    if prior_attempt is not None:
        prior_state = prior_attempt["state"]
        if prior_state == "ambiguous":
            return response(
                "ambiguous_prior_send",
                (
                    "A prior continuation send for this job had an ambiguous outcome and will "
                    "never be automatically resent; inspect Orca state before taking further action."
                ),
                status="ambiguous",
                side_effect_uncertain=True,
                **common,
            )
        if prior_state == "in_flight":
            return response(
                "continuation_in_flight",
                "A continuation send for this job is currently in flight or interrupted; refusing duplicate send.",
                side_effect_uncertain=True,
                **common,
            )
        if prior_state == "followup_created" and linked_followup is not None:
            return response(
                "followup_already_created",
                (
                    "A verified linked follow-up Dispatch was already created during an earlier "
                    "confirmed continuation race; waiting for its completion instead of sending again."
                ),
                side_effect_uncertain=(linked_followup.get("state") == "outcome_unknown"),
                **common,
            )
        if prior_state == "sent" and previous_confirmation_key != prior_attempt["idempotency_key"]:
            return response(
                "continuation_already_sent",
                "Already sent. Only after a new explicit user confirmation, submit a new key with previous_confirmation_key from prior_continuation.idempotency_key.",
                **common,
            )

    if worker_done_seen:
        return response(
            "worker_done_received",
            "Orca inbox already contains a worker_done report for this Dispatch.",
            **common,
        )

    if (
        dispatch_status != "dispatched"
        or dispatch.get("completedAt") is not None
        or dispatch.get("terminationReason") is not None
        or (outcome is not None and outcome != "in_progress")
    ):
        return response(
            "dispatch_settled",
            "Recorded Orca Dispatch is no longer active/in-progress.",
            **common,
        )

    if release_state == "released" or liveness == "exited" or obs_status == "exited":
        return response(
            "worker_closed",
            "Worker session or terminal is exited or released.",
            **common,
        )

    if liveness != "live" or (obs_status is not None and obs_status != "live"):
        return response(
            "worker_liveness_unverifiable",
            "Worker liveness is not verified live; unverifiable liveness never authorizes continuation.",
            **common,
        )

    if exact_worker is not True or addressable is not True:
        return response(
            "worker_not_addressable",
            "Worker is not verified as an exact addressable active target.",
            **common,
        )

    return response(
        "active_observed",
        (
            "Bound original Dispatch is verified live, exact, and active. Manual continuation "
            "with explicit human_confirmed=true will send one scoped instruction to this Dispatch "
            "(if settlement races during the send, upstream Orca may create a linked follow-up "
            "whose verified IDs will be returned and tracked under this job)."
        ),
        status="eligible",
        can_send=True,
        block_reason=None,
        **common,
    )


def _promote_crashed_in_flight(db: sqlite3.Connection, row) -> dict:
    """Promote an orphaned `in_flight` row (detected while holding send lease) to `ambiguous`."""
    now = time.time()
    original = (
        {
            "run_id": row["original_run_id"],
            "task_id": row["original_task_id"],
            "dispatch_id": row["original_dispatch_id"],
        }
        if all(
            isinstance(row[k], str) and row[k]
            for k in ("original_run_id", "original_task_id", "original_dispatch_id")
        )
        else None
    )
    payload = {
        "project": row["project"],
        "job_id": row["job_id"],
        "idempotency_key": row["idempotency_key"],
        "human_confirmed": True,
        "status": "ambiguous",
        "sent": False,
        "replayed": False,
        "delivery_mode": None,
        "followup_created": False,
        "side_effect_uncertain": True,
        "block_reason": "ambiguous_prior_send",
        "error_code": "process_restarted_during_send",
        "orca_request_id": row["orca_request_id"],
        "run_id": row["original_run_id"],
        "task_id": row["original_task_id"],
        "dispatch_id": row["original_dispatch_id"],
        "original": original,
        "linked_followup": None,
        "message_id": None,
        "result": None,
        "reason_detail": (
            "A previous continuation send was interrupted before completion (process restart/crash). "
            "Its side effect is uncertain and it will never be automatically resent."
        ),
        "orca_continuation_policy": ORCA_CONTINUATION_POLICY,
    }
    db.execute(
        """
        UPDATE continuation_attempts
        SET state='ambiguous', error_code='process_restarted_during_send',
            response_json=?, updated_at=?
        WHERE project=? AND idempotency_key=? AND state='in_flight'
        """,
        (json.dumps(payload, ensure_ascii=False), now, row["project"], row["idempotency_key"]),
    )
    return payload


def _record_non_send_attempt(
    orders,
    *,
    project: str,
    job_id: str,
    idempotency_key: str,
    state: str,
    payload: dict,
    run_id: str | None = None,
    task_id: str | None = None,
    dispatch_id: str | None = None,
    error_code: str | None = None,
) -> None:
    now = time.time()
    with orders.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """
            INSERT INTO continuation_attempts (
                idempotency_key, project, job_id, orca_request_id,
                original_run_id, original_task_id, original_dispatch_id, target_dispatch_id,
                state, error_code, response_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project, idempotency_key) DO NOTHING
            """,
            (
                idempotency_key,
                project,
                job_id,
                str(uuid4()),
                run_id,
                task_id,
                dispatch_id,
                dispatch_id,
                state,
                error_code,
                json.dumps(payload, ensure_ascii=False),
                now,
                now,
            ),
        )


def _replay_from_row(existing, current_job_row) -> dict:
    stored = _parse_json_object(existing["response_json"]) or {}
    payload = {
        **stored,
        "project": existing["project"],
        "job_id": existing["job_id"],
        "idempotency_key": existing["idempotency_key"],
        "human_confirmed": True,
        "replayed": True,
    }
    if current_job_row is not None:
        payload["job_status"] = current_job_row["status"]
        if "target" not in payload:
            payload["target"] = target_summary_from_row(current_job_row)
        if payload.get("result") is None and current_job_row["status"] == "completed":
            parsed = _parse_json_object(current_job_row["result_json"])
            if parsed is not None and parsed.get("outcome") == "succeeded":
                payload["result"] = parsed
    return payload


def continue_orca_job_impl(
    orders,
    project: str,
    job_id: str,
    idempotency_key: str,
    human_confirmed: bool,
    previous_confirmation_key: str | None = None,
    *,
    server_project: str | None = None,
) -> dict:
    """Execute explicit human-confirmed manual continuation with durable guards."""
    if human_confirmed is not True:
        raise ToolError("Explicit human confirmation (human_confirmed=true) is required.")

    eff_server = server_project if server_project is not None else project
    job_row = orders.resolve_existing_order(project, job_id, server_project=eff_server)
    order_project = job_row["project"]
    if "isolation_mode" in set(job_row.keys()) and job_row["isolation_mode"] == "worktree":
        raise ToolError(
            "Isolated worktree jobs require revise_orca_worktree_job with an exact reviewed revision."
        )
    pinned_target = target_summary_from_row(job_row)
    routing_source = job_row["routing_source"] if "routing_source" in set(job_row.keys()) else None
    with orders.connection() as db:
        existing = db.execute(
            "SELECT * FROM continuation_attempts WHERE project=? AND idempotency_key=?",
            (order_project, idempotency_key),
        ).fetchone()

    if existing is not None:
        if existing["job_id"] != job_id:
            raise ToolError("Idempotency key already bound to a different job.")
        if existing["state"] != "in_flight":
            return _replay_from_row(existing, job_row)
        # Existing row for this exact key is `in_flight`: probe lease to distinguish live vs crash.
        with _continuation_lease(orders) as acquired:
            if not acquired:
                return {
                    "project": order_project,
                    "job_id": job_id,
                    "job_status": job_row["status"],
                    "target": pinned_target,
                    "routing_source": routing_source,
                    "idempotency_key": idempotency_key,
                    "human_confirmed": True,
                    "status": "blocked",
                    "sent": False,
                    "replayed": True,
                    "delivery_mode": None,
                    "followup_created": False,
                    "side_effect_uncertain": True,
                    "block_reason": "continuation_in_flight",
                    "orca_request_id": existing["orca_request_id"],
                    "result": None,
                    "reason_detail": (
                        "A continuation send for this idempotency key is currently in flight; "
                        "refusing to send a duplicate."
                    ),
                    "orca_continuation_policy": ORCA_CONTINUATION_POLICY,
                }
            with orders.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                fresh = db.execute(
                    "SELECT * FROM continuation_attempts WHERE project=? AND idempotency_key=?",
                    (order_project, idempotency_key),
                ).fetchone()
                if fresh is not None and fresh["state"] != "in_flight":
                    return _replay_from_row(fresh, job_row)
                if fresh is not None:
                    promoted = _promote_crashed_in_flight(db, fresh)
                    return {**promoted, "job_status": job_row["status"], "target": pinned_target, "replayed": True}

    # Fast local-terminal/non-running path (no send lease contention, zero Orca calls).
    if job_row["status"] != "running":
        verdict = evaluate_continuation_eligibility(
            orders, order_project, job_id, previous_confirmation_key, server_project=order_project
        )
        payload = {
            **verdict,
            "idempotency_key": idempotency_key,
            "human_confirmed": True,
            "sent": False,
            "replayed": False,
            "delivery_mode": None,
            "followup_created": False,
            "message_id": None,
        }
        record_state = "already_completed" if verdict["status"] == "already_completed" else "blocked"
        _record_non_send_attempt(
            orders,
            project=order_project,
            job_id=job_id,
            idempotency_key=idempotency_key,
            state=record_state,
            payload=payload,
            error_code=verdict["block_reason"],
        )
        return payload

    # Acquire cross-thread / cross-process send lease before rechecking and sending.
    with _continuation_lease(orders) as acquired:
        if not acquired:
            with orders.connection() as db:
                raced = db.execute(
                    "SELECT * FROM continuation_attempts WHERE project=? AND idempotency_key=?",
                    (order_project, idempotency_key),
                ).fetchone()
            if raced is not None:
                if raced["job_id"] != job_id:
                    raise ToolError("Idempotency key already bound to a different job.")
                if raced["state"] != "in_flight":
                    return _replay_from_row(raced, job_row)
            return {
                "project": order_project,
                "job_id": job_id,
                "job_status": job_row["status"],
                "target": pinned_target,
                "routing_source": routing_source,
                "idempotency_key": idempotency_key,
                "human_confirmed": True,
                "status": "blocked",
                "sent": False,
                "replayed": raced is not None,
                "delivery_mode": None,
                "followup_created": False,
                "side_effect_uncertain": True,
                "block_reason": "continuation_in_flight",
                "result": None,
                "reason_detail": (
                    "Another continuation send is currently in flight; refusing concurrent duplicate send."
                ),
                "orca_continuation_policy": ORCA_CONTINUATION_POLICY,
            }

        # Lease acquired: no other live thread/process is sending.
        # Re-check key replay and promote any orphaned `in_flight` rows from crashed processes.
        with orders.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            raced = db.execute(
                "SELECT * FROM continuation_attempts WHERE project=? AND idempotency_key=?",
                (order_project, idempotency_key),
            ).fetchone()
            if raced is not None:
                if raced["job_id"] != job_id:
                    raise ToolError("Idempotency key already bound to a different job.")
                if raced["state"] == "in_flight":
                    promoted = _promote_crashed_in_flight(db, raced)
                    return {**promoted, "job_status": job_row["status"], "target": pinned_target, "replayed": True}
                return _replay_from_row(raced, job_row)

            orphaned = db.execute(
                """
                SELECT * FROM continuation_attempts
                WHERE project=? AND job_id=? AND state='in_flight'
                """,
                (order_project, job_id),
            ).fetchall()
            for orphan in orphaned:
                _promote_crashed_in_flight(db, orphan)

        # Fresh read-only recheck of original job identity, inbox completion, and active liveness.
        verdict = evaluate_continuation_eligibility(
            orders, order_project, job_id, previous_confirmation_key, server_project=order_project
        )
        if verdict["status"] == "already_completed":
            payload = {
                **verdict,
                "idempotency_key": idempotency_key,
                "human_confirmed": True,
                "sent": False,
                "replayed": False,
                "delivery_mode": None,
                "followup_created": False,
                "message_id": None,
            }
            _record_non_send_attempt(
                orders,
                project=order_project,
                job_id=job_id,
                idempotency_key=idempotency_key,
                state="already_completed",
                payload=payload,
                run_id=verdict["run_id"],
                task_id=verdict["task_id"],
                dispatch_id=verdict["dispatch_id"],
                error_code=verdict["block_reason"],
            )
            return payload

        if not verdict["can_send"]:
            payload = {
                **verdict,
                "idempotency_key": idempotency_key,
                "human_confirmed": True,
                "sent": False,
                "replayed": False,
                "delivery_mode": None,
                "followup_created": False,
                "message_id": None,
            }
            _record_non_send_attempt(
                orders,
                project=order_project,
                job_id=job_id,
                idempotency_key=idempotency_key,
                state="blocked",
                payload=payload,
                run_id=verdict["run_id"],
                task_id=verdict["task_id"],
                dispatch_id=verdict["dispatch_id"],
                error_code=verdict["block_reason"],
            )
            return payload

        # Re-read local row and durably fence `in_flight` BEFORE calling Orca `send`.
        orca_request_id = str(uuid4())
        run_id = verdict["run_id"]
        task_id = verdict["task_id"]
        dispatch_id = verdict["dispatch_id"]
        coordinator = None

        with orders.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            latest_job = db.execute(
                "SELECT * FROM real_job WHERE project=? AND job_id=?",
                (order_project, job_id),
            ).fetchone()
            if latest_job is None:
                raise ToolError("Unknown job.")
            if latest_job["status"] != "running":
                # Settled locally between precheck and commit; never send.
                parsed_res = _parse_json_object(latest_job["result_json"])
                is_done = (
                    latest_job["status"] == "completed"
                    and parsed_res is not None
                    and parsed_res.get("outcome") == "succeeded"
                )
                payload = {
                    **verdict,
                    "job_status": latest_job["status"],
                    "status": "already_completed" if is_done else "blocked",
                    "can_send": False,
                    "block_reason": f"job_{latest_job['status']}",
                    "result": parsed_res,
                    "idempotency_key": idempotency_key,
                    "human_confirmed": True,
                    "sent": False,
                    "replayed": False,
                    "delivery_mode": None,
                    "followup_created": False,
                    "message_id": None,
                    "reason_detail": (
                        "Job completed locally before send was issued; returning existing result without sending."
                        if is_done
                        else f"Job transitioned to '{latest_job['status']}' before send was issued."
                    ),
                }
                now = time.time()
                db.execute(
                    """
                    INSERT INTO continuation_attempts (
                        idempotency_key, project, job_id, orca_request_id,
                        original_run_id, original_task_id, original_dispatch_id, target_dispatch_id,
                        state, error_code, response_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(project, idempotency_key) DO NOTHING
                    """,
                    (
                        idempotency_key,
                        order_project,
                        job_id,
                        orca_request_id,
                        run_id,
                        task_id,
                        dispatch_id,
                        dispatch_id,
                        "already_completed" if is_done else "blocked",
                        payload["block_reason"],
                        json.dumps(payload, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                return payload

            launch = _load_launch_receipt(orders, latest_job)
            if (
                launch is None
                or launch["runId"] != run_id
                or launch["taskId"] != task_id
                or launch["dispatchId"] != dispatch_id
            ):
                raise ToolError("Launch receipt changed before continuation send.")
            raw_coord = launch.get("coordinator")
            coordinator = raw_coord if isinstance(raw_coord, str) and raw_coord.strip() else None

            now = time.time()
            db.execute(
                """
                INSERT INTO continuation_attempts (
                    idempotency_key, project, job_id, orca_request_id,
                    original_run_id, original_task_id, original_dispatch_id, target_dispatch_id,
                    state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'in_flight', ?, ?)
                """,
                (
                    idempotency_key,
                    order_project,
                    job_id,
                    orca_request_id,
                    run_id,
                    task_id,
                    dispatch_id,
                    dispatch_id,
                    now,
                    now,
                ),
            )

        # Execute the single public Orca send while holding the lease.
        try:
            raw_receipt = _orca_send_dispatch(
                orders,
                dispatch_id=dispatch_id,
                run_id=run_id,
                coordinator=coordinator,
                orca_request_id=orca_request_id,
            )
            outcome = _parse_send_receipt(
                raw_receipt,
                original_run_id=run_id,
                original_dispatch_id=dispatch_id,
            )
        except Exception as error:
            outcome = _classify_send_error(
                error,
                original_run_id=run_id,
                original_dispatch_id=dispatch_id,
            )

        # Persist final outcome durably before releasing the send lease.
        kind = outcome["kind"]
        now = time.time()
        base = {
            "project": order_project,
            "job_id": job_id,
            "job_status": "running",
            "agent": verdict["agent"],
            "target": pinned_target,
            "routing_source": routing_source,
            "idempotency_key": idempotency_key,
            "human_confirmed": True,
            "replayed": False,
            "orca_request_id": orca_request_id,
            "run_id": run_id,
            "task_id": task_id,
            "dispatch_id": dispatch_id,
            "original": {"run_id": run_id, "task_id": task_id, "dispatch_id": dispatch_id},
            "worker_mode": verdict["worker_mode"],
            "target_state": verdict["target_state"],
            "target_verified": True,
            "delivery_supported": True,
            "instruction_scope": CONTINUATION_INSTRUCTION_SCOPE,
            "orca_continuation_policy": ORCA_CONTINUATION_POLICY,
        }

        if kind == "sent":
            payload = {
                **base,
                "status": "sent",
                "sent": True,
                "can_send": False,
                "block_reason": None,
                "delivery_mode": "active_dispatch",
                "followup_created": False,
                "side_effect_uncertain": False,
                "message_id": outcome["message_id"],
                "linked_followup": None,
                "result": None,
                "reason_detail": (
                    "Sent one scoped manual continuation instruction to the verified active "
                    "original Dispatch."
                ),
            }
            with orders.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """
                    UPDATE continuation_attempts
                    SET state='sent', delivery_mode='active_dispatch', message_id=?,
                        receipt_json=?, response_json=?, updated_at=?
                    WHERE project=? AND idempotency_key=?
                    """,
                    (
                        outcome["message_id"],
                        json.dumps(outcome["safe_receipt"], ensure_ascii=False),
                        json.dumps(payload, ensure_ascii=False),
                        now,
                        order_project,
                        idempotency_key,
                    ),
                )
            return payload

        if kind == "followup_created":
            fu = outcome["followup"]
            payload = {
                **base,
                "status": "followup_created",
                "sent": True,
                "can_send": False,
                "block_reason": None,
                "delivery_mode": "linked_followup",
                "followup_created": True,
                "side_effect_uncertain": outcome["side_effect_uncertain"],
                "message_id": None,
                "linked_followup": fu,
                "result": None,
                "reason_detail": (
                    "Original Dispatch settled during the confirmed send race and upstream Orca "
                    "created a linked follow-up Dispatch. Its verified IDs are returned separately "
                    "from the original Dispatch and linked to this job for status and result pickup."
                ),
            }
            with orders.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """
                    UPDATE continuation_attempts
                    SET state='followup_created', delivery_mode='linked_followup',
                        followup_run_id=?, followup_task_id=?, followup_dispatch_id=?,
                        followup_of_dispatch_id=?, followup_delivery=?, followup_state=?,
                        receipt_json=?, response_json=?, updated_at=?
                    WHERE project=? AND idempotency_key=?
                    """,
                    (
                        fu["run_id"],
                        fu["task_id"],
                        fu["dispatch_id"],
                        fu["follow_up_of"],
                        fu["delivery"],
                        fu["state"],
                        json.dumps(outcome["safe_receipt"], ensure_ascii=False),
                        json.dumps(payload, ensure_ascii=False),
                        now,
                        order_project,
                        idempotency_key,
                    ),
                )
            return payload

        if kind == "refused":
            payload = {
                **base,
                "status": "refused",
                "sent": False,
                "can_send": False,
                "block_reason": outcome["error_code"],
                "error_code": outcome["error_code"],
                "delivery_mode": None,
                "followup_created": False,
                "side_effect_uncertain": False,
                "message_id": None,
                "linked_followup": None,
                "result": None,
                "reason_detail": outcome["reason_detail"],
            }
            with orders.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    """
                    UPDATE continuation_attempts
                    SET state='refused', error_code=?, response_json=?, updated_at=?
                    WHERE project=? AND idempotency_key=?
                    """,
                    (
                        outcome["error_code"],
                        json.dumps(payload, ensure_ascii=False),
                        now,
                        order_project,
                        idempotency_key,
                    ),
                )
            return payload

        # Fail closed: ambiguous send outcome. Never automatically resent.
        payload = {
            **base,
            "status": "ambiguous",
            "sent": False,
            "can_send": False,
            "block_reason": "ambiguous_send",
            "error_code": outcome["error_code"],
            "delivery_mode": None,
            "followup_created": False,
            "side_effect_uncertain": True,
            "message_id": None,
            "linked_followup": None,
            "result": None,
            "reason_detail": outcome["reason_detail"],
        }
        with orders.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                UPDATE continuation_attempts
                SET state='ambiguous', error_code=?, response_json=?, updated_at=?
                WHERE project=? AND idempotency_key=?
                """,
                (
                    outcome["error_code"],
                    json.dumps(payload, ensure_ascii=False),
                    now,
                    order_project,
                    idempotency_key,
                ),
            )
        return payload


def register_continuation_tools(mcp, orders, project: str) -> None:
    """Register read-only continuation eligibility and human-confirmed continuation tools."""
    configured_project = project

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    def check_orca_job_continuation(
        project: str,
        job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
        ctx: Context | None = None,
    ) -> dict:
        """Read-only check of a fixed text order's original Dispatch binding and manual
        continuation eligibility. Always inspects the original order's pinned project and
        workspace regardless of current default or active conversation. Never sends input or
        creates a new job."""
        reject_unexpected_arguments(ctx, frozenset({"project", "job_id"}))
        return evaluate_continuation_eligibility(orders, project, job_id, server_project=configured_project)

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        )
    )
    def continue_orca_job(
        project: str,
        job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)],
        idempotency_key: Annotated[str, Field(pattern=KEY_PATTERN)],
        human_confirmed: StrictBool,
        previous_confirmation_key: Annotated[str, Field(pattern=KEY_PATTERN)] | None = None,
        ctx: Context | None = None,
    ) -> dict:
        """Human-confirmed manual continuation for a verified active fixed text order.
        Always targets the original order's pinned project, workspace, and Dispatch regardless
        of current default or active conversation. Requires explicit human_confirmed=true and
        a caller idempotency_key. Returns the existing verified success result without sending if
        already complete, refuses closed, failed, unverified, or missing targets without creating
        a job, and sends one bounded instruction to the original Dispatch when verified active.
        If settlement races during the send and upstream creates a linked follow-up, returns its
        verified IDs separately from the original Dispatch and links it for status/result retrieval.
        Reuse the same idempotency_key on retry. Only for a NEW explicit user confirmation after a
        successful send, use a fresh key and pass the latest prior_continuation.idempotency_key as
        previous_confirmation_key. Never retry ambiguous sends."""
        reject_unexpected_arguments(
            ctx,
            frozenset(
                {
                    "project",
                    "job_id",
                    "idempotency_key",
                    "human_confirmed",
                    "previous_confirmation_key",
                }
            ),
        )
        return continue_orca_job_impl(
            orders,
            project,
            job_id,
            idempotency_key,
            human_confirmed,
            previous_confirmation_key,
            server_project=configured_project,
        )
