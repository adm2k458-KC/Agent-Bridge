"""Bind fixed text orders to authenticated dispatch cards in configured chats."""

import argparse
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import sys
import time

_RUNTIME_ROOT = Path(__file__).resolve().parent


def _require_local_sibling(module_name: str):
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
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


browser = _require_local_sibling("browser_delivery")
outbox = _require_local_sibling("completion_outbox")


log = logging.getLogger(__name__)
TOOL = "get_orca_job"
CARD = "div.contents"
STATUS_FILE = "delivery-status.json"
MAX_STATUS_BYTES = 262144

# Mammouth renders this page (client side, at the requested URL, without a composer)
# for a conversation that was deleted or never existed. Only this exact page counts
# as a verified deletion; any other failure to open a chat is treated as transient.
NOT_FOUND_TEXT = "does not exist or has been removed"
NOT_FOUND_PAGE = """(composer) => {
    const body = document.body;
    if (!body || document.querySelector(composer)) return false;
    const text = body.innerText || '';
    return /(^|\\n)\\s*404\\s*(\\n|$)/.test(text) && text.includes(%s);
}""" % json.dumps(NOT_FOUND_TEXT)
NOT_FOUND_CONFIRM_SECONDS = 1.0
CHAT_READY_MS = 30000
CHAT_POLL_SECONDS = 0.25

# Waiting reasons. Jobs whose origin cannot be reached are retried, never redirected. A finished
# job waiting for an unreachable origin is re-checked with backoff (reset by a configuration change);
# a queued or running job keeps the per-cycle check so its dispatch card is bound promptly.
BACKOFF_REASONS = frozenset({
    "origin_chat_deleted", "origin_chat_not_configured", "origin_chat_not_found", "origin_card_not_visible",
})
BACKOFF_FIRST_SECONDS = 30.0
BACKOFF_MAX_SECONDS = 300.0
TRANSIENT_RETRY_SECONDS = 15.0

# Read direct sections and fields from Mammouth's tool card. In particular, a
# task body, assistant message, or nested response object cannot supply a field.
READ_CARDS = """(cards, connector) => cards.flatMap(card => {
    const [header, ...sections] = card.children;
    const labels = header?.firstElementChild?.children;
    if (!card.getAttributeNames().some(name => name.startsWith('data-v-'))
        || labels?.length !== 3 || [...labels].some(el => el.tagName !== 'SPAN')
        || labels[0].textContent.trim() !== connector || labels[1].textContent.trim() !== '·'
        || labels[2].textContent.trim() !== 'Dispatch Orca Job'
        || !header.getClientRects().length || getComputedStyle(header).visibility !== 'visible') return [];

    const section = name => {
        const matches = sections.filter(el => el.firstElementChild?.textContent.trim() === name);
        return matches.length === 1 ? matches[0] : null;
    };
    const args = section('Arguments');
    const response = section('Response');
    const object = response?.children[1]?.firstElementChild;
    if (object?.firstElementChild?.tagName !== 'BUTTON') return [];
    const rows = object.children[1]?.children;
    if (!rows) return [];
    const values = (items, name, path) => [...items].flatMap(row => {
        if (row.children.length !== 2 || row.firstElementChild.tagName !== 'SPAN'
            || row.firstElementChild.textContent.trim() !== name) return [];
        let value = row.children[1];
        for (const tag of path) {
            if (value?.tagName !== tag) return [];
            value = value.firstElementChild;
        }
        return value?.tagName === 'SPAN' && value.children.length === 0 ? [value.textContent.trim()] : [];
    });
    const field = (items, name, path) => {
        const found = values(items, name, path);
        return found.length === 1 ? found[0] : null;
    };
    const argRows = args ? [...args.children].slice(1) : [];
    return values(rows, 'Origin Proof', ['DIV']).map(proof => ({
        proof,
        job_id: field(rows, 'Job Id', ['DIV']),
        status: field(rows, 'Status', ['DIV']),
        key: field(argRows, 'Idempotency Key', ['SPAN', 'DIV']),
        project: field(argRows, 'Project', ['SPAN', 'DIV']),
    }));
})"""


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class DeliveryConfig:
    chats: tuple[str, ...]
    connector: str = "Agent Bridge"
    # Where the configuration came from. A file-backed configuration is re-read by the
    # running service on each delivery cycle; an in-memory one never changes.
    source: str | None = field(default=None, compare=False)
    state_root: Path | None = field(default=None, compare=False)
    digest: str | None = field(default=None, compare=False)

    @staticmethod
    def resolve(filename, *, state_root: Path | None = None) -> Path:
        allowed_roots = (
            (Path(state_root).resolve(strict=False), browser.ROOT)
            if state_root is not None
            else (browser.ROOT,)
        )
        scope_label = (
            "the configured state directory or runtime directory"
            if state_root is not None
            else "the runtime directory"
        )
        try:
            path = browser.scoped_path(filename, allowed_roots=allowed_roots)
            browser.local_path(path, directory=False, allowed_roots=allowed_roots)
        except browser.DeliveryError as error:
            code = str(error)
            if code == "scoped_path_missing":
                raise ValueError(
                    f"Automatic delivery configuration file does not exist inside {scope_label}."
                ) from error
            if code == "scoped_path_redirect":
                raise ValueError(
                    "Automatic delivery configuration path traverses a symlink or reparse point."
                ) from error
            raise ValueError(f"Use a local configuration file inside {scope_label}.") from error
        return path

    @classmethod
    def load(cls, filename, *, state_root: Path | None = None):
        path = cls.resolve(filename, state_root=state_root)
        with path.open("rb") as handle:
            raw = handle.read(8193)
        return cls.parse(raw, source=str(filename), state_root=state_root)

    @classmethod
    def parse(cls, raw: bytes, *, source: str | None = None, state_root: Path | None = None):
        if len(raw) > 8192:
            raise ValueError("Automatic delivery configuration exceeds 8 KiB.")
        config = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=browser.unique_fields)
        if not isinstance(config, dict) or not {"chats"} <= config.keys() <= {"chats", "connector"}:
            raise ValueError("Expected chats and optional connector in the automatic delivery configuration.")
        chats = config["chats"]
        if (not isinstance(chats, list) or not 1 <= len(chats) <= 10
                or any(not isinstance(url, str) or not re.fullmatch(outbox.CHAT_URL, url) for url in chats)
                or len(set(chats)) != len(chats)):
            raise ValueError("Provide 1 to 10 distinct, canonical Mammouth conversation URLs.")
        connector = config.get("connector", "Agent Bridge")
        if not isinstance(connector, str) or not connector.strip() or connector != connector.strip():
            raise ValueError("Provide the exact Mammouth connector label.")
        return cls(
            tuple(chats), connector, source=source,
            state_root=Path(state_root) if state_root is not None else None,
            digest=hashlib.sha256(raw).hexdigest(),
        )


@dataclass(frozen=True)
class ChatScan:
    """One configured chat as seen in this delivery cycle."""
    state: str  # "ok" | "deleted" (verified Mammouth 404) | "unavailable" (transient)
    cards: tuple = ()
    reason: str | None = None


class ChatNotReady(browser.DeliveryError):
    def __init__(self, scan: ChatScan):
        super().__init__(scan.reason or scan.state)
        self.scan = scan


def read_cards(page, url, connector):
    if page.url != url:
        raise browser.DeliveryError("wrong_chat")
    cards = page.locator(CARD).evaluate_all(READ_CARDS, connector)
    if page.url != url:
        raise browser.DeliveryError("wrong_chat")
    return cards


def composer_ready(page) -> bool:
    composer = page.locator(browser.COMPOSER)
    return composer.count() == 1 and composer.is_visible()


def not_found_page(page, url) -> bool:
    if page.url != url:
        return False
    try:
        return page.evaluate(NOT_FOUND_PAGE, browser.COMPOSER) is True and page.url == url
    except Exception:  # noqa: BLE001 - any failure to prove deletion leaves the chat "unavailable"
        return False


def scan_chat(page, url, connector, deadline) -> ChatScan:
    """Open one chat and classify it without letting one chat's failure affect another."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=browser.browser_budget(deadline, 35000))
        limit = time.monotonic() + browser.browser_budget(deadline, CHAT_READY_MS) / 1000
        not_found_since = None
        while True:
            if page.url == url and composer_ready(page):
                return ChatScan("ok", tuple(read_cards(page, url, connector)))
            if not_found_page(page, url):
                not_found_since = not_found_since or time.monotonic()
                if time.monotonic() - not_found_since >= NOT_FOUND_CONFIRM_SECONDS:
                    return ChatScan("deleted", (), "mammouth_404")
            else:
                not_found_since = None
            if time.monotonic() >= limit:
                return ChatScan("unavailable", (), "redirected_or_signed_out" if page.url != url else "composer_timeout")
            time.sleep(CHAT_POLL_SECONDS)
    except browser.DeliveryError as error:
        return ChatScan("unavailable", (), str(error) or "delivery_error")
    except browser.BrowserError as error:
        return ChatScan("unavailable", (), "browser_" + type(error).__name__)


def find_origin(job, snapshots):
    matches = [(url, card) for url, cards in snapshots.items() for card in cards
               if card["proof"] == job["origin_proof"]]
    if not matches:
        return "missing", None
    if len(matches) == 1:
        url, card = matches[0]
        if ((card["project"], card["key"], card["job_id"], card["status"]) ==
                (job["project"], job["request_key"], job["job_id"], "queued")):
            return "matched", url
    return "conflict", None


class ServiceOutbox:
    def __init__(self, plan):
        self.plan = plan

    def claim(self, job_id):
        return self._delivery("claim", job_id)

    def ack(self, job_id, token):
        return self._delivery("ack", job_id, token)

    def release_unsubmitted(self, job_id, token):
        with closing(outbox.connect(self.plan.outbox, "rw")) as db, db:
            db.execute("""UPDATE completion_notifications SET state='ready', claim_token=NULL
                          WHERE chat_url=? AND job_id=? AND state='unknown' AND claim_token=?""",
                       (self.plan.chat_url, job_id, token))

    def _delivery(self, command, job_id, token=None):
        return outbox.delivery(argparse.Namespace(command=command, outbox=self.plan.outbox,
                               chat_url=self.plan.chat_url, job_id=job_id, claim_token=token))


class ReviewServiceOutbox:
    """Reuse the browser delivery protocol with per-revision generic-review prompts."""

    def __init__(self, plan, revision: str):
        self.plan = plan
        self.revision = revision

    def claim(self, job_id):
        return self._delivery("claim", job_id)

    def ack(self, job_id, token):
        return self._delivery("ack", job_id, token)

    def release_unsubmitted(self, job_id, token):
        with closing(outbox.connect(self.plan.outbox, "rw")) as db, db:
            db.execute(
                """UPDATE review_notifications SET state='ready', claim_token=NULL
                   WHERE chat_url=? AND job_id=? AND revision=? AND state='unknown' AND claim_token=?""",
                (self.plan.chat_url, job_id, self.revision, token),
            )

    def _delivery(self, command, job_id, token=None):
        return outbox.review_delivery(
            argparse.Namespace(
                command=command,
                outbox=self.plan.outbox,
                chat_url=self.plan.chat_url,
                job_id=job_id,
                revision=self.revision,
                claim_token=token,
            )
        )


def read_status(directory: Path) -> dict | None:
    """Read the service's last published delivery status (None when absent or unreadable)."""
    path = Path(directory) / STATUS_FILE
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_STATUS_BYTES + 1)
        if len(raw) > MAX_STATUS_BYTES:
            return None
        status = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    return status if isinstance(status, dict) else None


class AutomaticDelivery:
    def __init__(self, orders, config):
        self.orders = orders
        self.config = config
        external_state = getattr(orders, "state_root", None)
        if external_state is not None:
            browser.configure_state_root(external_state)
        with orders.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(outbox.SCHEMA)
            db.execute(outbox.OUTCOMES_SCHEMA)
            db.execute(outbox.REVIEW_SCHEMA)
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_chat_per_text_order
                          ON completion_notifications (job_id)""")
            db.execute("""CREATE TABLE IF NOT EXISTS chat_binding (
                job_id TEXT PRIMARY KEY, chat_url TEXT, blocked INTEGER NOT NULL DEFAULT 0)""")
        # Hot reload of a file-backed configuration (applied at the start of the next cycle).
        self._config_stamp = None
        self._paused: tuple[str, str | None] | None = None
        self._generation = 1
        self._applied_at = time.time()
        self._config_checked_at = None
        # Per-chat and per-job observations, published to delivery-status.json.
        self._chat_states: dict[str, dict] = {}
        self._job_states: dict[str, dict] = {}
        self._next_check: dict[str, float] = {}
        self._backoff: dict[str, float] = {}
        self._last_error: str | None = None
        self._published: str | None = None

    # ----- configuration -------------------------------------------------------------------
    def refresh_config(self) -> bool:
        """Apply a changed configuration file; pause (never guess) while it is missing or invalid."""
        source = self.config.source
        if source is None:
            return True
        self._config_checked_at = time.time()
        try:
            path = DeliveryConfig.resolve(source, state_root=self.config.state_root)
            before = os.stat(path)
        except (OSError, ValueError) as error:
            self._config_stamp = None
            return self._pause("config_missing", str(error))
        stamp = (before.st_mtime_ns, before.st_size)
        if stamp == self._config_stamp:
            return self._paused is None
        try:
            with path.open("rb") as handle:
                raw = handle.read(8193)
            after = os.stat(path)
        except OSError as error:
            self._config_stamp = None
            return self._pause("config_unreadable", type(error).__name__)
        if (after.st_mtime_ns, after.st_size) != stamp or len(raw) != min(after.st_size, 8193):
            # Being written right now: try again on the next cycle.
            self._config_stamp = None
            return self._pause("config_changing", None)
        try:
            loaded = DeliveryConfig.parse(raw, source=source, state_root=self.config.state_root)
        except (ValueError, TypeError) as error:
            self._config_stamp = stamp
            return self._pause("config_invalid", str(error)[:200])
        self._config_stamp = stamp
        was_paused = self._paused
        self._paused = None
        if loaded != self.config or loaded.digest != self.config.digest:
            changed = loaded != self.config
            self.config = loaded
            if changed:
                self._generation += 1
                self._applied_at = time.time()
                # Re-check every waiting job against the new set of chats right away.
                self._next_check.clear()
                self._backoff.clear()
                self._chat_states = {url: s for url, s in self._chat_states.items() if url in loaded.chats}
                log.warning("Mammouth delivery configuration applied: generation %s, %s chat(s)",
                            self._generation, len(loaded.chats))
        if was_paused is not None:
            log.warning("Mammouth delivery resumed with a valid configuration")
        self._publish()
        return True

    def _pause(self, reason: str, detail: str | None) -> bool:
        if self._paused != (reason, detail):
            log.warning("Mammouth delivery paused (%s); nothing is sent until the configuration is valid", reason)
        self._paused = (reason, detail)
        self._publish()
        return False

    # ----- jobs ----------------------------------------------------------------------------
    def candidates(self):
        with self.orders.connection() as db:
            return db.execute("""
                SELECT j.*, b.chat_url FROM real_job j
                LEFT JOIN chat_binding b USING (job_id)
                LEFT JOIN completion_notifications n USING (job_id)
                LEFT JOIN review_notifications r
                  ON r.job_id=j.job_id AND r.revision=j.review_revision AND r.chat_url=b.chat_url
                WHERE j.delivery_mode = 'mammouth_origin_chat'
                  AND j.origin_proof IS NOT NULL
                  AND COALESCE(b.blocked, 0) = 0
                  AND (
                      (COALESCE(j.isolation_mode, 'shared') <> 'worktree'
                       AND (n.state IS NULL OR n.state <> 'sent'))
                      OR
                      (j.isolation_mode='worktree' AND j.review_status='review_pending'
                       AND j.review_revision IS NOT NULL
                       AND (r.state IS NULL OR r.state <> 'sent'))
                  )
                  AND (b.chat_url IS NULL OR j.status IN ('completed', 'failed', 'unknown'))
                ORDER BY j.rowid
            """).fetchall()

    def _bind(self, job, snapshots):
        """Return (verdict, url): matched, missing, blocked or ineligible."""
        if job["delivery_mode"] != "mammouth_origin_chat" or not job["origin_proof"]:
            return "ineligible", None
        verdict, url = find_origin(job, snapshots)
        if verdict == "missing":
            return "missing", None
        with self.orders.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM chat_binding WHERE job_id=?", (job["job_id"],)).fetchone()
            if prior and prior["blocked"]:
                return "blocked", None
            if verdict == "conflict" or (prior and prior["chat_url"] != url):
                db.execute("""INSERT INTO chat_binding (job_id, blocked) VALUES (?, 1)
                              ON CONFLICT(job_id) DO UPDATE SET blocked=1""", (job["job_id"],))
                log.warning("Conflicting Mammouth dispatch proof for job %s", job["job_id"])
                return "blocked", None
            db.execute("""INSERT INTO chat_binding (job_id, chat_url) VALUES (?, ?)
                          ON CONFLICT(job_id) DO NOTHING""", (job["job_id"], url))
        return "matched", url

    def bind(self, job, snapshots):
        return self._bind(job, snapshots)[1]

    def resolve(self, job, scans: dict[str, ChatScan]):
        """Return the verified origin chat for this job, or None with a recorded reason. Never substitutes."""
        bound = job["chat_url"]
        ok = {url: list(scan.cards) for url, scan in scans.items() if scan.state == "ok"}
        if bound:
            scan = scans.get(bound)
            if scan is None:
                return self._wait(job, "origin_chat_not_configured", bound,
                                  "The bound original chat is no longer in the delivery configuration.")
            if scan.state == "deleted":
                return self._wait(job, "origin_chat_deleted", bound,
                                  "Mammouth reports the original chat does not exist (404); no other chat is used.")
            if scan.state != "ok":
                return self._wait(job, "origin_chat_unavailable", bound, scan.reason)
            verdict, url = self._bind(job, ok)
            if verdict == "matched" and url == bound:
                return self._ready(job, url)
            if verdict == "missing":
                return self._wait(job, "origin_card_not_visible", bound,
                                  "The original dispatch card is not visible in the bound chat.")
            return self._wait(job, "origin_conflict_blocked", None, "The origin proof is ambiguous; delivery blocked.")
        unavailable = sorted({scan.reason or "unavailable" for scan in scans.values() if scan.state == "unavailable"})
        verdict, url = find_origin(job, ok)
        if verdict == "conflict":
            self._bind(job, ok)
            return self._wait(job, "origin_conflict_blocked", None, "The origin proof is ambiguous; delivery blocked.")
        if unavailable:
            # A chat that could not be read might hold a second copy of the proof: do not bind yet.
            return self._wait(job, "origin_scan_incomplete", url,
                              "Configured chat(s) could not be read: " + ", ".join(unavailable))
        if verdict == "matched":
            verdict, url = self._bind(job, ok)
            if verdict == "matched":
                return self._ready(job, url)
            return self._wait(job, "origin_conflict_blocked", None, "The origin proof is ambiguous; delivery blocked.")
        deleted = sum(scan.state == "deleted" for scan in scans.values())
        return self._wait(
            job, "origin_chat_not_found", None,
            f"No configured chat shows this job's dispatch card ({len(ok)} readable, {deleted} verified deleted).",
        )

    def _ready(self, job, url):
        self._job_states[job["job_id"]] = {
            "state": "bound", "reason": None, "chat_url": url, "updated_at": _iso(time.time()),
        }
        self._backoff.pop(job["job_id"], None)
        self._next_check.pop(job["job_id"], None)
        return url

    def _wait(self, job, reason, url, detail):
        job_id = job["job_id"]
        previous = self._job_states.get(job_id, {})
        if previous.get("reason") != reason:
            log.warning("Mammouth delivery for job %s is waiting: %s", job_id, reason)
        self._job_states[job_id] = {
            "state": "blocked" if reason == "origin_conflict_blocked" else "waiting",
            "reason": reason, "detail": detail, "chat_url": url, "updated_at": _iso(time.time()),
        }
        if reason in BACKOFF_REASONS and job["status"] in ("completed", "failed", "unknown"):
            delay = min(BACKOFF_MAX_SECONDS, max(BACKOFF_FIRST_SECONDS, self._backoff.get(job_id, 0) * 2))
            self._backoff[job_id] = delay
        elif job["status"] in ("completed", "failed", "unknown"):
            delay = TRANSIENT_RETRY_SECONDS
        else:
            delay = 0
        self._next_check[job_id] = time.monotonic() + delay
        return None

    def prepare_notification(self, job, url):
        if job["isolation_mode"] == "worktree":
            if job["review_status"] != "review_pending" or not job["review_revision"]:
                return None, None
            with self.orders.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                notice = outbox.enqueue_review(
                    db, url, job["job_id"], job["project"], "get_orca_job_diff", job["review_revision"]
                )
            return notice, "review_pending"
        state = {
            "completed": "success", "failed": "job_failed", "unknown": "job_unknown"
        }.get(job["status"])
        if state is None:
            return None, None
        if state == "success" and json.loads(job["result_json"] or "{}").get("outcome") != "succeeded":
            return None, None
        with self.orders.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            notice = outbox.enqueue(db, url, job["job_id"], job["project"], TOOL, state)
        return notice, state

    def visit(self, page, url, deadline):
        """Cards of one ready chat; raises ChatNotReady (a DeliveryError) for a deleted or unavailable chat."""
        scan = scan_chat(page, url, self.config.connector, deadline)
        if scan.state != "ok":
            raise ChatNotReady(scan)
        return list(scan.cards)

    def scan(self, page, url, deadline) -> ChatScan:
        try:
            scan = ChatScan("ok", tuple(self.visit(page, url, deadline)))
        except ChatNotReady as error:
            scan = error.scan
        self._chat_states[url] = {
            "state": scan.state, "reason": scan.reason, "dispatch_cards": len(scan.cards),
            "checked_at": _iso(time.time()),
        }
        return scan

    def tick(self):
        if not self.refresh_config():
            return
        now = time.monotonic()
        jobs = self.candidates()
        live = {job["job_id"] for job in jobs}
        self._job_states = {job_id: s for job_id, s in self._job_states.items() if job_id in live}
        chats = self.config.chats
        due = []
        for job in jobs:
            if self._next_check.get(job["job_id"], 0) > now:
                continue
            if job["chat_url"] and job["chat_url"] not in chats:
                # Removed from the configuration: keep waiting without opening any chat.
                self._wait(job, "origin_chat_not_configured", job["chat_url"],
                           "The bound original chat is no longer in the delivery configuration.")
                continue
            due.append(job)
        if not due:
            self._publish()
            return
        deadline = time.monotonic() + 90 + 45 * len(chats)
        try:
            with browser.browser_page(chats[0], headless=True, deadline=deadline,
                                      browser_channel="chrome") as page:
                scans = {url: self.scan(page, url, deadline) for url in chats}
                pending = [(job, self.resolve(job, scans)) for job in due]
                for job, url in pending:
                    if url and self.notify(page, job, url, deadline):
                        break
            self._last_error = None
        except (browser.BrowserError, browser.DeliveryError) as error:
            self._last_error = type(error).__name__ + (f":{error}" if isinstance(error, browser.DeliveryError) else "")
            log.info("Mammouth delivery will be checked again (%s)", type(error).__name__)
        finally:
            self._publish()

    def notify(self, page, job, url, deadline):
        notice, outcome = self.prepare_notification(job, url)
        if notice is None or notice["state"] == "sent":
            return False
        # Use a freshly opened target view after scanning every eligible chat.
        # The target's current proof must still be unique and identical.
        scan = self.scan(page, url, deadline)
        if scan.state != "ok":
            self._wait(job, "origin_chat_deleted" if scan.state == "deleted" else "origin_chat_unavailable",
                       url, scan.reason)
            return False
        if self.bind(job, {url: list(scan.cards)}) != url:
            return False
        job_id = job["job_id"]
        step = browser.Step("real_job_id", job_id)
        database = self.orders.database
        delivery = (
            ReviewServiceOutbox(
                browser.Plan(url, database, database, job["project"], (step,)), job["review_revision"]
            )
            if outcome == "review_pending"
            else ServiceOutbox(browser.Plan(url, database, database, job["project"], (step,)))
        )
        if notice["state"] == "unknown":
            expected = (
                outbox.review_prompt(job["project"], job_id, job["review_revision"])
                if outcome == "review_pending"
                else outbox.completion_prompt(TOOL, job["project"], job_id, outcome)
            )
            if browser.visible_message(page, expected) and page.url == url:
                delivery.ack(job_id, notice["claim_token"])
            return False
        timeout = browser.browser_budget(deadline, 45000) / 1000
        state = browser.deliver_page(
            page, delivery, step, job_id, timeout, outcome,
            release_unsubmitted=delivery.release_unsubmitted,
            **(
                {"expected_prompt": outbox.review_prompt(job["project"], job_id, job["review_revision"])}
                if outcome == "review_pending"
                else {}
            ),
        )
        if state == "sent":
            self._job_states.pop(job_id, None)
        return state in {"sent", "unknown"}

    # ----- status --------------------------------------------------------------------------
    def status(self) -> dict:
        config = self.config
        return {
            "pid": os.getpid(),
            "config": {
                "state": "paused" if self._paused else "active",
                "reason": self._paused[0] if self._paused else None,
                "detail": self._paused[1] if self._paused else None,
                "source": config.source,
                "sha256": config.digest,
                "generation": self._generation,
                "applied_at": _iso(self._applied_at),
                "chats": list(config.chats),
                "connector": config.connector,
            },
            "chats": {url: self._chat_states[url] for url in config.chats if url in self._chat_states},
            "jobs": self._job_states,
            "last_error": self._last_error,
        }

    def _publish(self):
        """Atomically publish a checkable status next to the orders database (best effort)."""
        directory = getattr(self.orders, "directory", None)
        if directory is None:
            return
        body = self.status()
        text = json.dumps(body, ensure_ascii=False, sort_keys=True)
        if text == self._published:
            return
        body["updated_at"] = _iso(time.time())
        target = Path(directory) / STATUS_FILE
        temporary = target.with_name(f".{STATUS_FILE}.{os.getpid()}.tmp")
        try:
            temporary.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, target)
            self._published = text
        except OSError as error:
            log.warning("Could not publish Mammouth delivery status (%s)", type(error).__name__)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
