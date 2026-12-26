"""Watch one bound pilot job and hand a durable notification to a separate UI driver."""

import argparse
import json
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4


CHAT_URL = r"https://mammouth\.ai/app/a/[A-Za-z0-9_-]+/c/[0-9]+"
JOB_ID = r"[a-f0-9]{32}"
PROJECT = r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}"
MOCK_KEY = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}"
SCHEMA = """
    CREATE TABLE IF NOT EXISTS completion_notifications (
        chat_url TEXT NOT NULL,
        job_id TEXT NOT NULL,
        project TEXT NOT NULL,
        tool TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('ready', 'unknown', 'sent')),
        claim_token TEXT,
        PRIMARY KEY (chat_url, job_id),
        CHECK ((state = 'ready') = (claim_token IS NULL))
    )
"""
OUTCOMES_SCHEMA = """CREATE TABLE IF NOT EXISTS notification_outcomes (
    chat_url TEXT, job_id TEXT, outcome TEXT NOT NULL, PRIMARY KEY(chat_url,job_id))"""
REVIEW_SCHEMA = """
    CREATE TABLE IF NOT EXISTS review_notifications (
        chat_url TEXT NOT NULL,
        job_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        project TEXT NOT NULL,
        tool TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('ready', 'unknown', 'sent')),
        claim_token TEXT,
        PRIMARY KEY (chat_url, job_id, revision),
        CHECK ((state = 'ready') = (claim_token IS NULL))
    )
"""


def connect(path: Path, mode: str) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True)
    db.row_factory = sqlite3.Row
    return db


def poll_source(args: argparse.Namespace) -> tuple[str, str | None]:
    with closing(connect(args.source_db, "ro")) as db:
        if args.mock_key is not None:
            row = db.execute(
                """
                SELECT job_id, CASE
                    WHEN completed_at IS NULL THEN 'watching'
                    WHEN result IS NOT NULL THEN 'success'
                    ELSE 'job_unknown'
                END AS outcome
                FROM jobs WHERE project = ? AND idempotency_key = ?
                """,
                (args.project, args.mock_key),
            ).fetchone()
        else:
            row = db.execute(
                """
                SELECT job_id, CASE
                    WHEN status IN ('queued', 'running', 'waiting_quota') THEN 'watching'
                    WHEN status = 'failed' THEN 'job_failed'
                    WHEN status = 'completed' AND json_valid(result_json) THEN CASE
                        WHEN json_extract(result_json, '$.outcome') = 'succeeded' THEN 'success'
                        ELSE 'invalid_receipt'
                    END
                    WHEN status = 'unknown' THEN 'job_unknown'
                    ELSE 'invalid_receipt'
                END AS outcome
                FROM real_job WHERE project = ? AND job_id = ?
                """,
                (args.project, args.real_job_id),
            ).fetchone()
    if row is None:
        return "watching", None
    return row["outcome"], identifier(JOB_ID, row["job_id"])


def notification(db: sqlite3.Connection, chat_url: str, job_id: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM completion_notifications WHERE chat_url = ? AND job_id = ?",
        (chat_url, job_id),
    ).fetchone()


def completion_prompt(tool: str, project: str, job_id: str, outcome: str = "success") -> str:
    if outcome in {"job_failed", "job_unknown"}:
        status = "執行失敗" if outcome == "job_failed" else "未取得可驗證的完成回報，結果待確認"
        return (f"Agent Bridge 本機通知：專案 {project} 的 Orca 工作 {job_id} {status}。"
                "請在原對話告知使用者此狀態並停止本輪。請勿重派或宣告成功。")
    if outcome != "success":
        raise ValueError("Invalid notification outcome.")
    tool_args = json.dumps({"project": project, "job_id": job_id})
    return (f"Orca 工作已完成。請實際呼叫 {tool}，參數為 {tool_args}。"
            "勿重派此 job，依本對話原定計畫決定續行或結束。")


def enqueue(db, chat_url, job_id, project, tool, outcome):
    prior = notification(db, chat_url, job_id)
    if prior is None and outcome != "success":
        db.execute("INSERT INTO notification_outcomes VALUES (?,?,?)", (chat_url, job_id, outcome))
    stored = db.execute("SELECT outcome FROM notification_outcomes WHERE chat_url=? AND job_id=?",
                        (chat_url, job_id)).fetchone()
    if (stored[0] if stored else "success") != outcome:
        raise ValueError("The job outcome changed after its notification was bound.")
    db.execute(
        """INSERT INTO completion_notifications (chat_url, job_id, project, tool, state)
           VALUES (?, ?, ?, ?, 'ready') ON CONFLICT (chat_url, job_id) DO NOTHING""",
        (chat_url, job_id, project, tool),
    )
    row = notification(db, chat_url, job_id)
    if (row["project"], row["tool"]) != (project, tool):
        raise ValueError("An existing notification differs from the configured binding.")
    return row


def review_notification(db: sqlite3.Connection, chat_url: str, job_id: str, revision: str):
    return db.execute(
        "SELECT * FROM review_notifications WHERE chat_url=? AND job_id=? AND revision=?",
        (chat_url, job_id, revision),
    ).fetchone()


def review_prompt(project: str, job_id: str, revision: str) -> str:
    """Ask the origin to use the same generic review tools; the notice itself grants no approval."""
    args = json.dumps({"project": project, "job_id": job_id})
    return (
        f"Orca 隔離工作 {job_id} 有版本待審，revision={revision}。"
        f"請先實際呼叫 get_orca_job_diff，參數為 {args}，向使用者報告差異。"
        "續修、核准或放棄時，必須依使用者明確指示與目前 revision，呼叫同一套通用工具 "
        "revise_orca_worktree_job、approve_orca_worktree_job 或 discard_orca_worktree_job。"
        "本通知與自動取件都不是合併授權；未收到明確核准前不得合併。"
    )


def enqueue_review(db, chat_url: str, job_id: str, project: str, tool: str, revision: str):
    db.execute(
        """INSERT INTO review_notifications (chat_url, job_id, revision, project, tool, state)
           VALUES (?, ?, ?, ?, ?, 'ready') ON CONFLICT (chat_url, job_id, revision) DO NOTHING""",
        (chat_url, job_id, revision, project, tool),
    )
    row = review_notification(db, chat_url, job_id, revision)
    if (row["project"], row["tool"]) != (project, tool):
        raise ValueError("An existing review notification differs from its generic tool binding.")
    return row


def review_delivery(args: argparse.Namespace) -> dict:
    """Claim/ack a per-revision review notice using the existing outbox state machine."""
    mode = "ro" if args.command == "status" else "rw"
    result = {"chat_url": args.chat_url, "job_id": args.job_id, "revision": args.revision}
    if not args.outbox.exists() and args.command != "ack":
        return {**result, "state": "absent"}
    with closing(connect(args.outbox, mode)) as db, db:
        if mode == "rw":
            db.execute("BEGIN IMMEDIATE")
        table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_notifications'"
        ).fetchone()
        row = review_notification(db, args.chat_url, args.job_id, args.revision) if table is not None else None
        state = row["state"] if row is not None else "absent"
        if args.command == "claim" and state == "ready":
            token = uuid4().hex
            db.execute(
                "UPDATE review_notifications SET state='unknown', claim_token=? WHERE chat_url=? AND job_id=? AND revision=?",
                (token, args.chat_url, args.job_id, args.revision),
            )
            result.update(
                claim_token=token,
                prompt=review_prompt(row["project"], args.job_id, args.revision),
            )
            state = "unknown"
        if args.command == "ack":
            if state not in {"unknown", "sent"} or row["claim_token"] != args.claim_token:
                raise ValueError("No matching review delivery claim to acknowledge.")
            if state == "unknown":
                db.execute(
                    "UPDATE review_notifications SET state='sent' WHERE chat_url=? AND job_id=? AND revision=?",
                    (args.chat_url, args.job_id, args.revision),
                )
            state = "sent"
    return {**result, "state": state}


def watch(args: argparse.Namespace) -> dict:
    if args.outbox.resolve() == args.source_db.resolve() or (
        args.outbox.exists() and args.source_db.exists() and args.outbox.samefile(args.source_db)
    ):
        raise ValueError("The outbox and job source must be separate databases.")
    deadline = time.monotonic() + args.wait_seconds
    while True:
        state, job_id = poll_source(args)
        if state != "watching" or time.monotonic() >= deadline:
            break
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    result = {"chat_url": args.chat_url, "job_id": job_id, "state": state}
    exceptional = args.mock_key is None and state in {"job_unknown", "job_failed"}
    if state != "success" and not exceptional:
        return result

    tool = "get_mock_job" if args.mock_key is not None else "get_orca_job"
    args.outbox.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(args.outbox, "rwc")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(SCHEMA)
        db.execute(OUTCOMES_SCHEMA)
        row = enqueue(db, args.chat_url, job_id, args.project, tool, state)
        result["state"] = row["state"]
        result["outcome"] = state
    return result


def delivery(args: argparse.Namespace) -> dict:
    mode = "ro" if args.command == "status" else "rw"
    result = {"chat_url": args.chat_url, "job_id": args.job_id}
    if not args.outbox.exists() and args.command != "ack":
        return {**result, "state": "absent"}
    with closing(connect(args.outbox, mode)) as db, db:
        if mode == "rw":
            db.execute("BEGIN IMMEDIATE")
        table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'completion_notifications'"
        ).fetchone()
        row = notification(db, args.chat_url, args.job_id) if table is not None else None
        state = row["state"] if row is not None else "absent"
        if args.command == "claim" and state == "ready":
            has_outcomes = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notification_outcomes'").fetchone()
            stored = db.execute("SELECT outcome FROM notification_outcomes WHERE chat_url=? AND job_id=?",
                                (args.chat_url, args.job_id)).fetchone() if has_outcomes else None
            token = uuid4().hex
            db.execute(
                """
                UPDATE completion_notifications SET state = 'unknown', claim_token = ?
                WHERE chat_url = ? AND job_id = ?
                """,
                (token, args.chat_url, args.job_id),
            )
            result.update(
                claim_token=token,
                prompt=completion_prompt(row["tool"], row["project"], args.job_id, stored[0] if stored else "success"),
            )
            state = "unknown"
        if args.command == "ack":
            if state not in {"unknown", "sent"} or row["claim_token"] != args.claim_token:
                raise ValueError("No matching delivery claim to acknowledge.")
            if state == "unknown":
                db.execute(
                    """
                    UPDATE completion_notifications SET state = 'sent'
                    WHERE chat_url = ? AND job_id = ?
                    """,
                    (args.chat_url, args.job_id),
                )
            state = "sent"
    return {**result, "state": state}


def identifier(pattern: str, value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise argparse.ArgumentTypeError("Value does not match the expected identifier format.")
    return value


MAX_WAIT_SECONDS = 24 * 60 * 60


def wait_seconds(value: str) -> int:
    seconds = int(value)
    if not 0 <= seconds <= MAX_WAIT_SECONDS:
        raise argparse.ArgumentTypeError(f"The wait must be between 0 and {MAX_WAIT_SECONDS} seconds.")
    return seconds


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outbox", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    watcher = commands.add_parser("watch", help="Wait for one bound job and enqueue its notification")
    watcher.add_argument("--source-db", required=True, type=Path)
    watcher.add_argument("--chat-url", required=True, type=lambda value: identifier(CHAT_URL, value))
    watcher.add_argument("--project", required=True, type=lambda value: identifier(PROJECT, value))
    selector = watcher.add_mutually_exclusive_group(required=True)
    selector.add_argument("--mock-key", type=lambda value: identifier(MOCK_KEY, value))
    selector.add_argument("--real-job-id", type=lambda value: identifier(JOB_ID, value))
    watcher.add_argument("--wait-seconds", type=wait_seconds, default=0, metavar=f"0-{MAX_WAIT_SECONDS}")
    for name in ("status", "claim", "ack"):
        command = commands.add_parser(name)
        command.add_argument("--chat-url", required=True, type=lambda value: identifier(CHAT_URL, value))
        command.add_argument("--job-id", required=True, type=lambda value: identifier(JOB_ID, value))
        if name == "ack":
            command.add_argument("--claim-token", required=True, type=lambda value: identifier(JOB_ID, value))
    args = parser.parse_args()
    try:
        result = watch(args) if args.command == "watch" else delivery(args)
    except (argparse.ArgumentTypeError, OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
