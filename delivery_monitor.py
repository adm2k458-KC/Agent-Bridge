"""Read-only monitor for one job's Mammouth origin-chat notice.

Shared (generic) jobs are notified through ``completion_notifications``; isolated
worktree jobs are notified per review revision through ``review_notifications``.
The monitor picks the table from the job row (or ``--kind``), follows the job's
current review revision unless ``--revision`` pins one, and stops as soon as the
corresponding notice is ``sent``.

Exit codes (also in the final JSON line and ``--out``):
  0 sent              the expected notice was sent (exactly once to one chat)
  2 timeout           the time limit passed first
  3 error             job not found, not a Mammouth job, unreadable database, bad arguments
  4 no_notice         the job reached a state that never produces this notice
  5 blocked           the origin binding was blocked (ambiguous proof); no notice will be sent
  6 duplicate         more than one sent notice exists for the job/revision

It opens the database read-only, never writes, never prints origin proofs or claim tokens.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / ".state" / "fixed-text" / "orders.sqlite3"
EXIT = {"sent": 0, "timeout": 2, "error": 3, "no_notice": 4, "blocked": 5, "duplicate": 6}
TERMINAL_STATUSES = frozenset({"completed", "failed", "unknown", "cancelled"})
# A worktree job only produces a review notice while its revision waits for review.
REVIEW_FINAL = frozenset({"merged", "discarded", "cleaned", "approved"})


class MonitorError(Exception):
    pass


def _connect(database: Path) -> sqlite3.Connection:
    if not database.is_file():
        raise MonitorError(f"orders database not found: {database}")
    db = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _tables(db) -> set[str]:
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _read_status(database: Path, job_id: str) -> dict | None:
    path = database.parent / "delivery-status.json"
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(status, dict):
        return None
    entry = (status.get("jobs") or {}).get(job_id)
    config = status.get("config") or {}
    return {
        "service_pid": status.get("pid"),
        "config_generation": config.get("generation"),
        "config_state": config.get("state"),
        "job": {k: entry.get(k) for k in ("state", "reason", "detail")} if isinstance(entry, dict) else None,
    }


def snapshot(database: Path, *, job_id: str | None, request_key: str | None, kind: str,
             revision: str | None) -> dict:
    with closing(_connect(database)) as db:
        tables = _tables(db)
        if "real_job" not in tables:
            raise MonitorError("database has no real_job table")
        if job_id:
            job = db.execute("SELECT * FROM real_job WHERE job_id=?", (job_id,)).fetchone()
        else:
            rows = db.execute("SELECT * FROM real_job WHERE request_key=?", (request_key,)).fetchall()
            if len(rows) > 1:
                raise MonitorError("request key matches more than one job")
            job = rows[0] if rows else None
        if job is None:
            return {"job": None}
        job = dict(job)
        isolation = job.get("isolation_mode") or "shared"
        effective_kind = kind if kind != "auto" else ("review" if isolation == "worktree" else "completion")
        watched_revision = revision or job.get("review_revision")
        binding = None
        if "chat_binding" in tables:
            row = db.execute("SELECT chat_url, blocked FROM chat_binding WHERE job_id=?", (job["job_id"],)).fetchone()
            binding = dict(row) if row else None
        completion = []
        if "completion_notifications" in tables:
            completion = [dict(r) for r in db.execute(
                "SELECT chat_url, state FROM completion_notifications WHERE job_id=?", (job["job_id"],))]
        review = []
        if "review_notifications" in tables:
            review = [dict(r) for r in db.execute(
                "SELECT chat_url, revision, state FROM review_notifications WHERE job_id=?", (job["job_id"],))]
    watched = (completion if effective_kind == "completion"
               else [n for n in review if watched_revision and n["revision"] == watched_revision])
    return {
        "job": {
            "job_id": job["job_id"],
            "request_key": job.get("request_key"),
            "status": job.get("status"),
            "delivery_mode": job.get("delivery_mode"),
            "isolation_mode": isolation,
            "review_status": job.get("review_status"),
            "review_revision": job.get("review_revision"),
            "agent": job.get("agent"),
            "model": job.get("model"),
            "effort": job.get("effort"),
        },
        "kind": effective_kind,
        "watched_revision": watched_revision if effective_kind == "review" else None,
        "binding": binding,
        "watched_notices": watched,
        "other_table_notices": len(review if effective_kind == "completion" else completion),
        "delivery_status": _read_status(database, job["job_id"]),
    }


def verdict(snap: dict, *, kind_pinned: bool, revision_pinned: bool, by_job_id: bool = True) -> tuple[str | None, str]:
    job = snap["job"]
    if job is None:
        if by_job_id:
            return "error", "job_id not found in the orders database"
        return None, "no job for this request key yet"
    if job["delivery_mode"] != "mammouth_origin_chat":
        return "error", f"job delivery_mode is {job['delivery_mode']!r}; no origin-chat notice is sent"
    sent = [n for n in snap["watched_notices"] if n["state"] == "sent"]
    if len(sent) > 1 or len({n["chat_url"] for n in snap["watched_notices"]}) > 1:
        return "duplicate", f"{len(sent)} sent notice(s) across {len({n['chat_url'] for n in snap['watched_notices']})} chat(s)"
    if sent:
        label = "review notice" if snap["kind"] == "review" else "completion notice"
        return "sent", f"{label} sent" + (f" for revision {snap['watched_revision']}" if snap["kind"] == "review" else "")
    if snap["binding"] and snap["binding"].get("blocked"):
        return "blocked", "origin binding blocked (ambiguous origin proof)"
    if snap["kind"] == "review":
        if job["isolation_mode"] != "worktree" and not kind_pinned:
            return "error", "review notices exist only for worktree jobs"
        if job["status"] in TERMINAL_STATUSES and job["status"] != "completed":
            return "no_notice", f"worktree job ended {job['status']}; review notices are sent only for review_pending"
        if job["review_status"] in REVIEW_FINAL:
            return "no_notice", f"review_status is {job['review_status']} without a sent notice for this revision"
        if revision_pinned and job["review_revision"] and job["review_revision"] != snap["watched_revision"]:
            return "no_notice", "the pinned revision is no longer the job's current review revision"
    else:
        if job["isolation_mode"] == "worktree" and not kind_pinned:
            return "error", "completion notices are not sent for worktree jobs"
    return None, "waiting"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--job-id")
    target.add_argument("--request-key")
    parser.add_argument("--orders-db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--kind", choices=("auto", "completion", "review"), default="auto")
    parser.add_argument("--revision")
    parser.add_argument("--timeout-seconds", type=float, default=1800)
    parser.add_argument("--interval-seconds", type=float, default=5)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.revision and args.kind == "completion":
        parser.error("--revision applies only to review notices")
    if not 0 < args.interval_seconds <= 300 or not 0 < args.timeout_seconds <= 86400:
        parser.error("use an interval of 0-300 s and a timeout of 0-86400 s")

    started = time.monotonic()
    timeline: list[dict] = []
    last_key = None
    last = None
    result, reason, errors = None, "", 0

    def emit(entry):
        print(json.dumps(entry, ensure_ascii=False), flush=True)

    while True:
        try:
            last = snapshot(args.orders_db, job_id=args.job_id, request_key=args.request_key,
                            kind=args.kind, revision=args.revision)
            errors = 0
            result, reason = verdict(last, kind_pinned=args.kind != "auto", revision_pinned=bool(args.revision),
                                     by_job_id=bool(args.job_id))
        except MonitorError as error:
            result, reason = "error", str(error)
        except sqlite3.Error as error:
            errors += 1
            reason = f"database read failed ({type(error).__name__}: {error})"
            if errors >= 5:
                result = "error"
        elapsed = round(time.monotonic() - started, 1)
        key = json.dumps([last, result, reason], sort_keys=True, default=str)
        if key != last_key:
            entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "t": elapsed, "result": result, "reason": reason}
            if last is not None:
                entry.update(job=last.get("job"), kind=last.get("kind"), revision=last.get("watched_revision"),
                             binding=last.get("binding"), notices=last.get("watched_notices"),
                             other_table_notices=last.get("other_table_notices"),
                             delivery_status=last.get("delivery_status"))
            timeline.append(entry)
            emit(entry)
            last_key = key
        if result is not None:
            break
        if time.monotonic() - started >= args.timeout_seconds:
            result, reason = "timeout", f"no {(last or {}).get('kind') or 'expected'} notice within {args.timeout_seconds:g} s ({reason})"
            break
        time.sleep(args.interval_seconds)

    summary = {
        "result": result,
        "exit_code": EXIT[result],
        "reason": reason,
        "elapsed_seconds": round(time.monotonic() - started, 1),
        "final": last,
        "timeline": timeline,
    }
    if args.out:
        args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    emit({"final": result, "exit_code": EXIT[result], "reason": reason})
    return EXIT[result]


if __name__ == "__main__":
    sys.exit(main())
