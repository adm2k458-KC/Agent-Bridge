"""Deliver one allowlisted completion notification through an isolated Mammouth profile."""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time

from playwright.sync_api import Error as BrowserError, Page, sync_playwright

ROOT = Path(__file__).resolve().parent


def _load_local_sibling(module_name: str):
    existing = sys.modules.get(module_name)
    existing_file = getattr(existing, "__file__", None) if existing is not None else None
    if existing is not None and existing_file and Path(existing_file).resolve().parent == ROOT:
        return existing
    candidate = ROOT / f"{module_name}.py"
    if not candidate.is_file() or candidate.is_symlink():
        raise ModuleNotFoundError(
            f"No module named '{module_name}' in runtime directory '{ROOT}'",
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


_outbox_mod = _load_local_sibling("completion_outbox")
CHAT_PATTERN = _outbox_mod.CHAT_URL
JOB_ID = _outbox_mod.JOB_ID
MAX_WAIT_SECONDS = _outbox_mod.MAX_WAIT_SECONDS
MOCK_KEY = _outbox_mod.MOCK_KEY
PROJECT_PATTERN = _outbox_mod.PROJECT
completion_prompt = _outbox_mod.completion_prompt


STATE_ROOT: Path | None = None
STATE = ROOT / ".state" / "browser-delivery"
PROFILE = STATE / "profile"
CHROME_PROFILE = STATE / "chrome-profile"
BROWSERS = STATE / "playwright-browsers"
OUTBOX_CLI = ROOT / "completion_outbox.py"
COMPOSER = 'textarea[aria-label="Ask your question"]'
USER_MESSAGE = "span.user-content-span"
STOP = "Stop generation"
ENTER_MARKER = "__mammouthOrcaPermittedEnter"
HEX_ID = re.compile(r"[a-f0-9]{32}\Z")


def _path_has_reparse_segment(path: Path) -> bool:
    candidate = path if path.is_absolute() else Path.cwd() / path
    if not candidate.anchor:
        return False
    current = Path(candidate.anchor)
    for part in candidate.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if stat.S_ISLNK(info.st_mode) or reparse:
            return True
    return False


def configure_state_root(state_root: Path | None) -> None:
    """Configure an external writable per-user state root for browser delivery (or reset to ROOT/.state)."""
    global STATE_ROOT, STATE, PROFILE, CHROME_PROFILE, BROWSERS
    if state_root is None:
        STATE_ROOT = None
        STATE = ROOT / ".state" / "browser-delivery"
    else:
        candidate = Path(state_root)
        if not candidate.is_absolute() or candidate.drive.startswith("\\\\") or ".." in candidate.parts:
            raise DeliveryError("plan_path_outside_pilot")
        if _path_has_reparse_segment(candidate):
            raise DeliveryError("scoped_path_redirect")
        resolved = candidate.resolve(strict=False)
        if _path_has_reparse_segment(resolved):
            raise DeliveryError("scoped_path_redirect")
        STATE_ROOT = resolved
        STATE = STATE_ROOT / "browser-delivery"
    PROFILE = STATE / "profile"
    CHROME_PROFILE = STATE / "chrome-profile"
    BROWSERS = STATE / "playwright-browsers"


def _effective_allowed_roots(allowed_roots: tuple[Path, ...] | None = None) -> tuple[Path, ...]:
    if allowed_roots is not None:
        return tuple(Path(r).resolve(strict=False) for r in allowed_roots)
    if STATE_ROOT is not None:
        return (STATE_ROOT, ROOT)
    return (ROOT,)


class DeliveryError(Exception):
    """A browser or outbox operation failed without a usable delivery receipt."""


@dataclass(frozen=True)
class Step:
    kind: str
    value: str

    @property
    def tool(self) -> str:
        return "get_mock_job" if self.kind == "mock_key" else "get_orca_job"


@dataclass(frozen=True)
class Plan:
    chat_url: str
    source_db: Path
    outbox: Path
    project: str
    steps: tuple[Step, ...]


def scoped_path(value: str, *, allowed_roots: tuple[Path, ...] | None = None) -> Path:
    path = Path(value)
    if ".." in path.parts or (path.drive and not path.is_absolute()):
        raise DeliveryError("plan_path_outside_pilot")
    roots = _effective_allowed_roots(allowed_roots)
    if not path.is_absolute():
        path = ROOT / path
    if not any(path.is_relative_to(root) and path != root for root in roots):
        raise DeliveryError("plan_path_outside_pilot")
    return path


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate plan field.")
    return fields


def load_plan(filename: str) -> Plan:
    path = scoped_path(filename)
    local_path(path, directory=False)
    try:
        with path.open("rb") as handle:
            data = handle.read(16385)
        if len(data) > 16384:
            raise ValueError("Plan too large.")
        document = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_fields)
        required = {"chat_url", "source_db", "outbox", "steps"}
        if not isinstance(document, dict) or not required <= document.keys() <= (required | {"project"}):
            raise ValueError("Unexpected plan fields.")
        chat_url = document["chat_url"]
        project = document.get("project", "orca-pilot")
        if not re.fullmatch(CHAT_PATTERN, chat_url) or not re.fullmatch(PROJECT_PATTERN, project):
            raise ValueError("Invalid plan chat or project.")
        source = scoped_path(document["source_db"])
        outbox = scoped_path(document["outbox"])
        if source == outbox:
            raise ValueError("Source and outbox must be separate.")
        steps = []
        if not isinstance(document["steps"], list) or not document["steps"]:
            raise ValueError("Missing steps.")
        for item in document["steps"]:
            if not isinstance(item, dict) or len(item) != 1:
                raise ValueError("Expected one identifier per step.")
            kind, value = next(iter(item.items()))
            pattern = {"mock_key": MOCK_KEY, "real_job_id": JOB_ID}.get(kind)
            if pattern is None or not re.fullmatch(pattern, value):
                raise ValueError("Invalid step.")
            steps.append(Step(kind, value))
    except (TypeError, ValueError, UnicodeError) as exc:
        raise DeliveryError("plan_invalid") from exc
    return Plan(chat_url, source, outbox, project, tuple(steps))


def local_path(
    path: Path,
    *,
    directory: bool,
    create: bool = False,
    allowed_roots: tuple[Path, ...] | None = None,
) -> None:
    """Reject redirects into a different browser profile or a different database."""
    roots = _effective_allowed_roots(allowed_roots)
    matched_root = next((root for root in roots if path.is_relative_to(root)), None)
    if matched_root is None:
        raise DeliveryError("plan_path_outside_pilot")
    if _path_has_reparse_segment(path):
        raise DeliveryError("scoped_path_redirect")
    relative = path.relative_to(matched_root)
    current = matched_root
    for name in relative.parts:
        current /= name
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        if stat.S_ISLNK(info.st_mode) or reparse:
            raise DeliveryError("scoped_path_redirect")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if path.exists() and (path.is_dir() if directory else path.is_file()):
        return
    raise DeliveryError("scoped_path_missing")


@contextmanager
def profile_lease():
    local_path(STATE, directory=True, create=True)
    lock = STATE / "profile-lease.sqlite3"
    if lock.exists() or lock.is_symlink():
        local_path(lock, directory=False)
    connection = sqlite3.connect(lock, timeout=0, isolation_level=None)
    try:
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise DeliveryError("profile_busy") from exc
        yield
    finally:
        connection.close()


class Outbox:
    def __init__(self, plan: Plan):
        self.plan = plan

    def command(self, action: str, options: list[str], timeout: int) -> dict:
        outbox = self.plan.outbox
        local_path(outbox.parent, directory=True, create=True)
        if outbox.exists() or outbox.is_symlink():
            local_path(outbox, directory=False)
        command = [sys.executable, "-B", "-P", str(OUTBOX_CLI), "--outbox", str(outbox), action,
                   "--chat-url", self.plan.chat_url, *options]
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"ORCA_MCP_BEARER_TOKEN", "PYTHONPATH"}
        }
        try:
            result = subprocess.run(command, check=True, capture_output=True, text=True,
                                    encoding="utf-8", timeout=timeout, env=clean_env,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            reply = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise DeliveryError("outbox_unavailable") from exc
        if not isinstance(reply, dict) or reply.get("chat_url") != self.plan.chat_url:
            raise DeliveryError("outbox_binding_mismatch")
        return reply

    def watch(self, step: Step, wait: int) -> dict:
        if step not in self.plan.steps:
            raise DeliveryError("step_not_allowlisted")
        local_path(self.plan.source_db, directory=False)
        flag = "--" + step.kind.replace("_", "-")
        return self.command("watch", ["--source-db", str(self.plan.source_db), "--project", self.plan.project,
                                      flag, step.value, "--wait-seconds", str(wait)], wait + 3)

    def claim(self, job_id: str) -> dict:
        return self.delivery("claim", job_id)

    def ack(self, job_id: str, token: str) -> dict:
        return self.delivery("ack", job_id, ["--claim-token", token])

    def delivery(self, action: str, job_id: str, options: list[str] | None = None) -> dict:
        if not HEX_ID.fullmatch(job_id):
            raise DeliveryError("outbox_binding_mismatch")
        reply = self.command(action, ["--job-id", job_id, *(options or [])], 8)
        if reply.get("job_id") != job_id:
            raise DeliveryError("outbox_binding_mismatch")
        return reply


def state_on_page(page: Page, chat_url: str, *, empty: bool) -> str:
    if page.url != chat_url:
        return "wrong_chat"
    composer = page.locator(COMPOSER)
    if composer.count() != 1 or not composer.is_visible() or not composer.is_editable():
        return "login_or_composer_required"
    if any(item.is_visible() for item in page.get_by_role("button", name=STOP, exact=True).all()):
        return "generating"
    if empty and composer.input_value() != "":
        return "draft_present"
    return "ready"


def visible_message(page: Page, prompt: str) -> bool:
    return page.locator(USER_MESSAGE).evaluate_all(
        """(elements, text) => elements.some(el => el.innerText === text
            && el.getClientRects().length && getComputedStyle(el).visibility === 'visible')""",
        prompt,
    )


def fill_empty_composer(page: Page, chat_url: str, prompt: str) -> bool:
    # Preserve an asynchronously restored draft in the same browser event loop
    # where the textarea is updated. Guard the actual Enter against later changes.
    return page.locator(COMPOSER).evaluate(
        """(el, {url, prompt, composer, stop, userMessage, marker}) => {
            const visible = item => item.getClientRects().length
                && getComputedStyle(item).visibility === 'visible';
            const generating = () => [...document.querySelectorAll('button, [role="button"]')]
                .some(button => visible(button) &&
                    (button.getAttribute('aria-label') === stop ||
                     (button.innerText ?? button.textContent ?? '').trim() === stop));
            const canUse = () => location.href === url && el.isConnected && visible(el)
                && document.querySelectorAll(composer).length === 1
                && !el.disabled && !el.readOnly && !generating();
            const duplicate = () => [...document.querySelectorAll(userMessage)]
                .some(item => visible(item) && item.innerText === prompt);
            if (!canUse() || el.value !== '' || duplicate()) return false;
            Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(el, prompt);
            el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: prompt}));
            window[marker] = false;
            function guard(event) {
                if (event.key !== 'Enter' || event.target !== el) return;
                window.removeEventListener('keydown', guard, true);
                if (!canUse() || el.value !== prompt || duplicate()) {
                    event.preventDefault();
                    event.stopImmediatePropagation();
                } else {
                    window[marker] = true;
                }
            }
            window.addEventListener('keydown', guard, true);
            return true;
        }""",
        {"url": chat_url, "prompt": prompt, "composer": COMPOSER, "stop": STOP,
         "userMessage": USER_MESSAGE, "marker": ENTER_MARKER},
    )


def confirm_in_reopened_chat(page: Page, chat_url: str, prompt: str, deadline: float) -> bool:
    # Keep the sending tab alive while Mammouth saves the message and starts its reply.
    reader = page.context.new_page()
    try:
        while page.url == chat_url and time.monotonic() < deadline:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            reader.goto(chat_url, wait_until="domcontentloaded", timeout=remaining_ms)
            if reader.url != chat_url:
                return False
            refresh_at = min(deadline, time.monotonic() + 5)
            while time.monotonic() < refresh_at:
                if reader.url != chat_url or page.url != chat_url:
                    return False
                if visible_message(reader, prompt):
                    return True
                time.sleep(0.2)
        return False
    finally:
        reader.close()


def deliver_page(page: Page, outbox: Outbox, step: Step, job_id: str, timeout: float,
                 outcome: str = "success", *, release_unsubmitted=None, expected_prompt: str | None = None) -> str:
    chat_url = outbox.plan.chat_url
    if step not in outbox.plan.steps:
        raise DeliveryError("step_not_allowlisted")
    expected = expected_prompt or completion_prompt(step.tool, outbox.plan.project, job_id, outcome)
    safety = state_on_page(page, chat_url, empty=True)
    if safety != "ready":
        return safety
    if visible_message(page, expected):
        return "same_message_already_visible"

    # The claim commits unknown before returning the token. A caller can release
    # it only on the explicit paths below, before modifying the composer.
    try:
        claim = outbox.claim(job_id)
        token = claim.get("claim_token")
        if claim.get("state") != "unknown" or not isinstance(token, str) or not HEX_ID.fullmatch(token):
            return "sent" if claim.get("state") == "sent" else "unknown"
        prompt = claim.get("prompt")
        if prompt != expected:
            return "unknown"
        if (state_on_page(page, chat_url, empty=True) != "ready" or visible_message(page, prompt)
                or not fill_empty_composer(page, chat_url, prompt)):
            if release_unsubmitted is not None:
                release_unsubmitted(job_id, token)
                return "ready"
            return "unknown"
        if (state_on_page(page, chat_url, empty=False) != "ready" or
                page.locator(COMPOSER).input_value() != prompt or visible_message(page, prompt)):
            return "unknown"
        page.locator(COMPOSER).press("Enter", timeout=3000, no_wait_after=True)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and page.url == chat_url:
            permitted = page.evaluate("marker => window[marker] === true", ENTER_MARKER)
            if permitted and visible_message(page, prompt) and page.url == chat_url:
                if not confirm_in_reopened_chat(page, chat_url, prompt, deadline):
                    return "unknown"
                return "sent" if outbox.ack(job_id, token).get("state") == "sent" else "unknown"
            time.sleep(0.2)
    except (BrowserError, DeliveryError, KeyboardInterrupt):
        return "unknown"
    return "unknown"


def browser_budget(deadline: float, ceiling: int) -> int:
    left = int((deadline - time.monotonic()) * 1000)
    if left < 1:
        raise DeliveryError("timeout")
    return min(ceiling, left)


@contextmanager
def browser_page(chat_url: str, *, headless: bool, deadline: float, browser_channel: str):
    with profile_lease():
        profile = CHROME_PROFILE if browser_channel == "chrome" else PROFILE
        local_path(profile, directory=True, create=True)
        if browser_channel == "chromium":
            local_path(BROWSERS, directory=True)
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(BROWSERS)
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=profile, headless=headless, timeout=browser_budget(deadline, 15000),
                channel="chrome" if browser_channel == "chrome" else None, accept_downloads=False,
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(browser_budget(deadline, 3000))
                page.goto(chat_url, wait_until="domcontentloaded", timeout=browser_budget(deadline, 15000))
                yield page
            finally:
                context.close()


def prepare(plan: Plan, timeout: int, browser_channel: str) -> str:
    # Manual login happens in this fresh headful profile. No credential input
    # or browser session import is performed here.
    deadline = time.monotonic() + timeout
    with browser_page(plan.chat_url, headless=False, deadline=deadline, browser_channel=browser_channel) as page:
        app_home = plan.chat_url.rsplit("/c/", 1)[0]
        returned_to_chat = False
        while time.monotonic() < deadline and not page.is_closed():
            if state_on_page(page, plan.chat_url, empty=False) == "ready":
                return "profile_ready"
            if not returned_to_chat and state_on_page(page, app_home, empty=False) == "ready":
                returned_to_chat = True
                page.goto(plan.chat_url, wait_until="domcontentloaded", timeout=browser_budget(deadline, 15000))
            time.sleep(0.5)
    return "profile_not_ready"


def run_step(outbox: Outbox, step: Step, deadline: float, confirmation_seconds: int, browser_channel: str) -> dict:
    snapshot = outbox.watch(step, max(0, int(deadline - time.monotonic())))
    state = snapshot.get("state")
    job_id = snapshot.get("job_id")
    if state == "ready":
        if not isinstance(job_id, str) or not HEX_ID.fullmatch(job_id):
            raise DeliveryError("outbox_binding_mismatch")
        if step.kind == "real_job_id" and job_id != step.value:
            raise DeliveryError("outbox_binding_mismatch")
        if time.monotonic() >= deadline:
            return {"state": "timeout", "step": step.kind, "id": step.value, "job_id": job_id}
        url = outbox.plan.chat_url
        with browser_page(url, headless=True, deadline=deadline, browser_channel=browser_channel) as page:
            composer_deadline = min(deadline, time.monotonic() + 20)
            state = state_on_page(page, url, empty=True)
            while ((state == "generating" and time.monotonic() < deadline) or
                   (state == "login_or_composer_required" and time.monotonic() < composer_deadline)):
                time.sleep(min(0.25, max(0, deadline - time.monotonic())))
                state = state_on_page(page, url, empty=True)
            if time.monotonic() >= deadline:
                state = "timeout"
            elif state == "ready":
                remaining = min(confirmation_seconds, deadline - time.monotonic())
                state = deliver_page(page, outbox, step, job_id, remaining, snapshot["outcome"])
    elif state not in {"watching", "job_failed", "job_unknown", "unknown", "sent"}:
        raise DeliveryError("outbox_binding_mismatch")
    entry = {"state": state, "step": step.kind, "id": step.value, "job_id": job_id}
    if snapshot.get("outcome") in {"job_unknown", "job_failed"}:
        entry["outcome"] = snapshot["outcome"]
    return entry


def run_plan(plan: Plan, timeout: int, confirmation_seconds: int, browser_channel: str = "chromium") -> dict:
    outbox = Outbox(plan)
    deadline = time.monotonic() + timeout
    steps = []
    for step in plan.steps:
        if time.monotonic() >= deadline:
            return {"state": "timeout", "steps": steps}
        entry = run_step(outbox, step, deadline, confirmation_seconds, browser_channel)
        steps.append(entry)
        if entry["state"] == "sent" and "outcome" in entry:
            return {"state": entry["outcome"], "steps": steps}
        if entry["state"] != "sent":
            return {"state": entry["state"], "steps": steps}
    return {"state": "sent", "steps": steps}


def bounded(minimum: int, maximum: int):
    def parse(value: str) -> int:
        parsed = int(value)
        if not minimum <= parsed <= maximum:
            raise argparse.ArgumentTypeError(f"Use {minimum} to {maximum} seconds.")
        return parsed
    return parse


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("prepare", help="Open the dedicated profile for manual sign-in")
    setup.add_argument("--plan", required=True)
    setup.add_argument("--browser-channel", choices=("chromium", "chrome"), default="chromium")
    setup.add_argument("--timeout-seconds", type=bounded(1, 600), default=180)
    delivery = commands.add_parser("run-plan", help="Wait for and deliver each approved step in order")
    delivery.add_argument("--plan", required=True)
    delivery.add_argument("--browser-channel", choices=("chromium", "chrome"), default="chromium")
    delivery.add_argument("--timeout-seconds", type=bounded(1, MAX_WAIT_SECONDS), default=300)
    delivery.add_argument("--confirmation-seconds", type=bounded(1, 120), default=20)
    args = parser.parse_args()
    try:
        plan = load_plan(args.plan)
        result = ({"state": prepare(plan, args.timeout_seconds, args.browser_channel)} if args.command == "prepare"
                  else run_plan(plan, args.timeout_seconds, args.confirmation_seconds, args.browser_channel))
    except DeliveryError as exc:
        result = {"state": str(exc)}
    except (BrowserError, OSError, sqlite3.Error):
        result = {"state": "browser_unavailable"}
    except KeyboardInterrupt:
        result = {"state": "interrupted"}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
