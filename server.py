"""Loopback-only MCP server for fixed Orca text work orders, mock pilot jobs, and optional result pickup."""

import argparse
import asyncio
import hmac
import importlib.abc
import importlib.util
import logging
import os
import re
import sqlite3
import stat
import sys
import threading
import time
from contextlib import asynccontextmanager, closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

RAW_SCRIPT_PATH = Path(__file__)
RUNTIME_ROOT = RAW_SCRIPT_PATH.resolve().parent
CORE_RUNTIME_MODULES = (
    "server",
    "result_receipt",
    "user_config",
    "orca_projects",
    "text_orders",
    "text_continuation",
    "quota_status",
)
DELIVERY_RUNTIME_MODULES = (
    "automatic_delivery",
    "browser_delivery",
    "completion_outbox",
)
OPTIONAL_UI_MODULES = ("tray_status_ui",)
RUNTIME_MODULES = CORE_RUNTIME_MODULES + DELIVERY_RUNTIME_MODULES
_RUNTIME_MODULE_SET = frozenset(RUNTIME_MODULES + OPTIONAL_UI_MODULES)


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


class _RuntimeModuleFinder(importlib.abc.MetaPathFinder):
    """Pin all 8 Agent Bridge sibling modules strictly to RUNTIME_ROOT, blocking PYTHONPATH leaks."""

    def __init__(self, root: Path):
        self.root = root

    def find_spec(self, fullname: str, path=None, target=None):
        if fullname not in _RUNTIME_MODULE_SET:
            return None
        candidate = self.root / f"{fullname}.py"
        if not candidate.is_file() or _is_reparse_entry(candidate):
            raise ModuleNotFoundError(
                f"No module named '{fullname}' in runtime directory '{self.root}'",
                name=fullname,
            )
        return importlib.util.spec_from_file_location(fullname, candidate)


def _install_runtime_import_isolation(root: Path) -> None:
    if __name__ == "__main__":
        raw_pythonpath = os.environ.pop("PYTHONPATH", "")
        leaked_dirs = {
            os.path.normcase(str(Path(entry).resolve()))
            for entry in raw_pythonpath.split(os.pathsep)
            if entry.strip()
        }
        root_norm = os.path.normcase(str(root))
        cleaned_sys_path: list[str] = [str(root)]
        for entry in sys.path:
            if not entry:
                continue
            try:
                norm = os.path.normcase(str(Path(entry).resolve()))
            except OSError:
                continue
            if norm == root_norm or norm in leaked_dirs:
                continue
            cleaned_sys_path.append(entry)
        sys.path[:] = cleaned_sys_path
        sys.modules["server"] = sys.modules[__name__]

    for mod_name in RUNTIME_MODULES:
        loaded = sys.modules.get(mod_name)
        if loaded is None:
            continue
        loaded_file = getattr(loaded, "__file__", None)
        if not loaded_file:
            continue
        try:
            same_dir = Path(loaded_file).resolve().parent == root
        except OSError:
            same_dir = False
        if not same_dir:
            sys.modules.pop(mod_name, None)

    sys.meta_path[:] = [
        finder for finder in sys.meta_path if not isinstance(finder, _RuntimeModuleFinder)
    ]
    sys.meta_path.insert(0, _RuntimeModuleFinder(root))


_install_runtime_import_isolation(RUNTIME_ROOT)

import anyio
import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from typing_extensions import TypedDict

from result_receipt import PROJECT_PATTERN, TASK_ID_PATTERN, OrcaResultReceipt, load_result_receipt

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_PROJECT = "orca-pilot"
DEFAULT_DB = RUNTIME_ROOT / ".state" / "jobs.sqlite3"
SQLITE_HEADER = b"SQLite format 3\x00"
REQUIRED_MOCK_JOBS_COLUMNS = frozenset(
    {"project", "job_id", "idempotency_key", "created_at", "due_at", "completed_at", "result"}
)
FORBIDDEN_MOCK_DB_TABLES = frozenset(
    {
        "real_job",
        "quota_resume",
        "pickup_attempt",
        "continuation_attempts",
        "chat_binding",
        "completion_notifications",
        "notification_outcomes",
        "conversation_defaults",
    }
)
KEY_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$"
JOB_ID_PATTERN = r"^[a-f0-9]{32}$"
BEARER_PATTERN = r"[a-zA-Z0-9_-]{32,256}"
MOCK_RESULT = "Synthetic Orca pilot job completed."
log = logging.getLogger(__name__)
_HELD_SERVER_LEASE_LOCK = threading.Lock()
_HELD_SERVER_LEASE_DIRS: set[str] = set()


class Job(TypedDict):
    project: str
    job_id: str
    status: Literal["queued", "completed"]
    created_at: str
    completed_at: str | None
    result: str | None


class Dispatch(Job):
    reused: bool


class StaticBearer:
    def __init__(self, app: ASGIApp, token: str, expires_at: float | None = None):
        self.app = app
        self.token = token.encode("ascii")
        self.expires_at = expires_at

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope).getlist("authorization")
            if len(headers) == 1 and (self.expires_at is None or time.monotonic() < self.expires_at):
                scheme, _, value = headers[0].partition(" ")
                if scheme.lower() == "bearer" and hmac.compare_digest(
                    value.encode("latin-1"), self.token
                ):
                    await self.app(scope, receive, send)
                    return
            response = JSONResponse(
                {"error": "Authentication required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class JobStore:
    def __init__(self, path: Path, *, completion_code: bool = False):
        self.path = path
        self.completion_code = completion_code

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    project TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    due_at REAL NOT NULL,
                    completed_at REAL,
                    result TEXT,
                    PRIMARY KEY (project, job_id),
                    UNIQUE (project, idempotency_key)
                )
                """
            )

    def dispatch(self, project: str, key: str, delay: float) -> Dispatch:
        now = time.time()
        with closing(self.connect()) as db, db:
            insert = db.execute(
                """
                INSERT INTO jobs (project, job_id, idempotency_key, created_at, due_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (project, idempotency_key) DO NOTHING
                """,
                (project, uuid4().hex, key, now, now + delay),
            )
            row = db.execute(
                "SELECT * FROM jobs WHERE project = ? AND idempotency_key = ?", (project, key)
            ).fetchone()
            return {**self.to_job(row), "reused": insert.rowcount == 0}

    def get(self, project: str, job_id: str | None) -> Job:
        with closing(self.connect()) as db:
            if job_id is None:
                latest = db.execute(
                    """
                    SELECT * FROM jobs WHERE project = ?
                    ORDER BY created_at DESC, rowid DESC LIMIT 1
                    """,
                    (project,),
                ).fetchone()
                if latest is None:
                    raise ToolError("No jobs found for this project.")
                return self.to_job(latest)
            row = db.execute(
                "SELECT * FROM jobs WHERE project = ? AND job_id = ?", (project, job_id)
            ).fetchone()
        if row is None:
            raise ToolError("Job not found.")
        return self.to_job(row)

    def complete_due_jobs(self) -> None:
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute(
                """
                UPDATE jobs SET completed_at = ?, result = CASE WHEN ? THEN lower(hex(randomblob(16))) ELSE ? END
                WHERE completed_at IS NULL AND due_at <= ?
                """,
                (now, self.completion_code, MOCK_RESULT, now),
            )

    @staticmethod
    def to_job(row: sqlite3.Row) -> Job:
        completed = row["completed_at"]
        return {
            "project": row["project"],
            "job_id": row["job_id"],
            "status": "completed" if completed is not None else "queued",
            "created_at": datetime.fromtimestamp(row["created_at"], UTC).isoformat(),
            "completed_at": datetime.fromtimestamp(completed, UTC).isoformat()
            if completed is not None
            else None,
            "result": row["result"],
        }


def create_app(
    store: JobStore,
    project: str,
    token: str,
    port: int,
    delay: float,
    result_receipt: OrcaResultReceipt | None = None,
    *, pickup_wait_seconds: float = 0, text_orders=None, quota_status=None,
) -> ASGIApp:
    async def worker() -> None:
        while True:
            await asyncio.to_thread(store.complete_due_jobs)
            await asyncio.sleep(0.2)

    async def process_orders():
        while True:
            await asyncio.to_thread(text_orders.next_order)
            await asyncio.sleep(2)

    async def deliver_orders():
        while True:
            try:
                active_delivery = (
                    await asyncio.to_thread(text_orders.refresh_delivery_config)
                    if hasattr(text_orders, "refresh_delivery_config")
                    else text_orders.delivery
                )
                if active_delivery is not None:
                    await asyncio.to_thread(active_delivery.tick)
            except Exception as error:
                log.error("Automatic Mammouth delivery check failed (%s)", type(error).__name__)
            await asyncio.sleep(5)

    @asynccontextmanager
    async def lifespan(_server: MCPServer):
        server_lease_conn = None
        if text_orders is not None:
            norm_dir = os.path.normcase(str(text_orders.directory.resolve()))
            with _HELD_SERVER_LEASE_LOCK:
                already_held = norm_dir in _HELD_SERVER_LEASE_DIRS
            if not already_held:
                lease_path = text_orders.directory / "server-lease.sqlite3"
                conn = None
                try:
                    conn = sqlite3.connect(lease_path, timeout=0, isolation_level=None)
                    conn.execute("BEGIN IMMEDIATE")
                    server_lease_conn = conn
                except (sqlite3.Error, OSError):
                    if conn is not None:
                        with suppress(sqlite3.Error, OSError):
                            conn.close()
                    raise
        try:
            await asyncio.to_thread(store.initialize)
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(worker)
                if text_orders is not None:
                    tasks.start_soon(process_orders)
                    if text_orders.delivery is not None or getattr(text_orders, "user_config_path", None) is not None:
                        tasks.start_soon(deliver_orders)
                try:
                    yield None
                finally:
                    tasks.cancel_scope.cancel()
        finally:
            if server_lease_conn is not None:
                with suppress(sqlite3.Error, OSError):
                    server_lease_conn.execute("ROLLBACK")
                with suppress(sqlite3.Error, OSError):
                    server_lease_conn.close()

    instructions = (
        f"Use the configured synthetic project '{project}'. "
        "Dispatch with a stable idempotency key and use the returned job ID to check completion."
    )
    if text_orders is not None:
        instructions += (
            " For Orca work orders, call list_orca_projects to inspect registered Orca projects, "
            "select_conversation_project to bind a conversation-local default, or pass target_project "
            "for an explicit per-order choice (precedence: explicit > conversation_id > user default; "
            "filesystem paths are never accepted over MCP). Call list_orca_agents to see which agents Orca "
            "can start on this host (and include_models=true for model/effort choices) before dispatch_orca_job."
        )

    mcp = MCPServer(
        "orca-mock-pilot",
        version="0.1.0",
        instructions=instructions,
        lifespan=lifespan,
    )

    if text_orders is not None:
        text_orders.register(mcp, project)
    if quota_status is not None:
        quota_status.register(mcp, project)

    def check_project(request_project: str) -> None:
        if request_project != project:
            raise ToolError("Project is outside the scope of this pilot.")

    @mcp.tool()
    async def dispatch_mock_job(
        project: Annotated[str, Field(pattern=PROJECT_PATTERN)],
        idempotency_key: Annotated[str, Field(pattern=KEY_PATTERN)],
    ) -> Dispatch:
        """Queue a synthetic Orca job and return its ID immediately. Reuse the same key on retry."""
        check_project(project)
        return await asyncio.to_thread(store.dispatch, project, idempotency_key, delay)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def get_mock_job(
        project: Annotated[str, Field(pattern=PROJECT_PATTERN)],
        job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)] | None = None,
    ) -> Job:
        """Find a job by ID or return the most recent job in the project when the ID is omitted."""
        check_project(project)
        deadline = time.monotonic() + pickup_wait_seconds
        job = await asyncio.to_thread(store.get, project, job_id)
        while job["status"] == "queued":
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.25, remaining))
            job = await asyncio.to_thread(store.get, project, job["job_id"])
        return job

    if result_receipt is not None:
        receipt = result_receipt

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
        def get_orca_result(
            project: Annotated[str, Field(pattern=PROJECT_PATTERN)],
            task_id: Annotated[str, Field(pattern=TASK_ID_PATTERN)],
            ctx: Context,
        ) -> OrcaResultReceipt:
            """Retrieve a verified, terminal Orca result and its evidence digests by project and task ID."""
            arguments = (ctx.request_context.params or {}).get("arguments", {})
            if set(arguments) != {"project", "task_id"}:
                raise ToolError("Provide exactly the project and task ID.")
            check_project(project)
            if task_id != receipt.task_id:
                raise ToolError("No verified Orca result for this task.")
            return receipt

    return streamable_app(mcp, token, port)


def streamable_app(
    mcp: MCPServer, token: str, port: int, expires_at: float | None = None
) -> ASGIApp:
    app = mcp.streamable_http_app(
        json_response=True,
        stateless_http=True,
        # 3,000 characters can take 36,000 bytes as escaped surrogate pairs, plus JSON-RPC fields.
        max_request_body_size=64 * 1024,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[f"{HOST}:{port}", f"localhost:{port}"],
            allowed_origins=[f"http://{HOST}:{port}", f"http://localhost:{port}"],
        ),
    )
    return StaticBearer(app, token, expires_at)


def validate_mock_database_readonly(db_path: Path, *, disallow_same_as: Path | None = None) -> None:
    """Validate --db read-only before creating directories or initializing SQLite tables."""
    if _is_reparse_entry(db_path):
        raise ValueError("Mock --db path cannot be a symlink or reparse point.")
    if disallow_same_as is not None:
        if db_path.resolve() == disallow_same_as.resolve() or (
            db_path.exists() and disallow_same_as.exists() and db_path.samefile(disallow_same_as)
        ):
            raise ValueError("Mock --db path must be separate from fixed-text orders.sqlite3.")
    if not db_path.exists():
        return
    if not db_path.is_file():
        raise ValueError(f"Mock --db path is not a regular file: {db_path.name}.")
    try:
        size = db_path.stat().st_size
        if size == 0:
            return
        with db_path.open("rb") as handle:
            header = handle.read(16)
    except OSError as error:
        raise ValueError(f"Mock --db file could not be read ({type(error).__name__}).") from error
    if header != SQLITE_HEADER:
        raise ValueError(f"Incompatible --db file '{db_path.name}': not a valid SQLite 3 database.")

    has_wal_sidecar = Path(f"{db_path}-wal").exists() or Path(f"{db_path}-shm").exists()
    uri_query = "mode=ro" if has_wal_sidecar else "mode=ro&immutable=1"
    uri = f"{db_path.resolve().as_uri()}?{uri_query}"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            tables = {
                row["name"]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            collision = tables & FORBIDDEN_MOCK_DB_TABLES
            if collision:
                found = ", ".join(sorted(collision))
                raise ValueError(
                    f"Incompatible --db database '{db_path.name}': contains fixed/legacy real-job table(s) ({found})."
                )
            if "jobs" in tables:
                cols = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
                missing = REQUIRED_MOCK_JOBS_COLUMNS - cols
                if missing:
                    raise ValueError(
                        f"Incompatible --db 'jobs' schema: missing column(s) {', '.join(sorted(missing))}."
                    )
    except sqlite3.Error as error:
        raise ValueError(f"Mock --db failed read-only SQLite validation ({type(error).__name__}).") from error


def _verify_all_runtime_files_present(root: Path, *, include_delivery: bool = True) -> str | None:
    modules = RUNTIME_MODULES if include_delivery else CORE_RUNTIME_MODULES
    for mod_name in modules:
        candidate = root / f"{mod_name}.py"
        if not candidate.is_file():
            return f"Missing required runtime module '{mod_name}.py' in {root}."
        if _is_reparse_entry(candidate):
            return f"Runtime module '{mod_name}.py' cannot be a symlink or reparse point."
    return None


def _format_delivery_import_error(error: ImportError, root: Path) -> str:
    missing_name = getattr(error, "name", None) or ""
    if missing_name == "playwright" or missing_name.startswith("playwright."):
        return "Missing automatic delivery dependency 'playwright' (install requirements-browser.txt)."
    if missing_name in _RUNTIME_MODULE_SET:
        return f"Missing automatic delivery runtime module '{missing_name}.py' in {root}."
    return f"Missing automatic delivery dependency ({missing_name or type(error).__name__})."


def main() -> None:
    os.environ.pop("PYTHONPATH", None)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--production",
        action="store_true",
        help=(
            "Canonical production startup: require Orca CLI, real non-reparse paths, core runtime "
            "dependencies, and either a workspace/default project or per-user setup (--user-config / "
            "--allow-no-workspace); enable optional Mammouth delivery when configured; fail before state mutation."
        ),
    )
    parser.add_argument(
        "--user-config",
        type=Path,
        default=None,
        help="Path to per-user user-config.json (or set BRIDGE_USER_CONFIG).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="External writable per-user state root outside a read-only program tree (or set BRIDGE_STATE_DIR).",
    )
    parser.add_argument(
        "--bearer-dpapi",
        type=Path,
        default=None,
        help="Path to per-user CurrentUser DPAPI bearer.dpapi file (or set BRIDGE_BEARER_DPAPI).",
    )
    parser.add_argument(
        "--allow-no-workspace",
        action="store_true",
        help="Allow starting real Orca mode before selecting a default project (or set BRIDGE_ALLOW_NO_DEFAULT_WORKSPACE=1).",
    )
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--delay-seconds", type=float, default=4.0)
    parser.add_argument("--result-receipt", type=Path)
    parser.add_argument("--result-receipt-sha256")
    parser.add_argument("--quota-status", action="store_true")
    options = parser.parse_args()

    user_cfg_env = os.environ.get("BRIDGE_USER_CONFIG")
    user_cfg_arg_raw = str(options.user_config) if options.user_config is not None else (
        user_cfg_env.strip() if user_cfg_env is not None else ""
    )
    if options.user_config is None and user_cfg_env is not None and user_cfg_env != "" and not user_cfg_arg_raw:
        parser.error("Invalid user configuration: BRIDGE_USER_CONFIG cannot be whitespace.")

    state_dir_env = os.environ.get("BRIDGE_STATE_DIR")
    state_dir_arg_raw = str(options.state_dir) if options.state_dir is not None else (
        state_dir_env.strip() if state_dir_env is not None else ""
    )
    if options.state_dir is None and state_dir_env is not None and state_dir_env != "" and not state_dir_arg_raw:
        parser.error("Invalid state directory: BRIDGE_STATE_DIR cannot be whitespace.")

    bearer_dpapi_env = os.environ.get("BRIDGE_BEARER_DPAPI")
    bearer_dpapi_arg_raw = str(options.bearer_dpapi) if options.bearer_dpapi is not None else (
        bearer_dpapi_env.strip() if bearer_dpapi_env is not None else ""
    )
    if options.bearer_dpapi is None and bearer_dpapi_env is not None and bearer_dpapi_env != "" and not bearer_dpapi_arg_raw:
        parser.error("Invalid bearer DPAPI path: BRIDGE_BEARER_DPAPI cannot be whitespace.")

    try:
        from user_config import (
            CredentialProtectError,
            MigrationError,
            OFFICIAL_ORCA_DOWNLOAD_PAGE_URL,
            UserConfigError,
            acquire_state_lease,
            discover_orca_executable,
            load_user_config_readonly,
            probe_directory_writable,
            probe_state_lease_if_exists,
            read_bearer_dpapi_file,
            resolve_effective_orca_executable,
            validate_local_windows_path,
        )
    except ImportError as error:
        missing_mod = getattr(error, "name", None) or type(error).__name__
        if missing_mod in _RUNTIME_MODULE_SET:
            parser.error(f"Missing required runtime module '{missing_mod}.py' in {RUNTIME_ROOT}.")
        parser.error(f"Missing required runtime dependency ({missing_mod}).")

    user_cfg = None
    if user_cfg_arg_raw:
        try:
            user_cfg = load_user_config_readonly(user_cfg_arg_raw, must_exist=True)
        except UserConfigError as error:
            parser.error(f"Invalid user configuration: {error}")

    external_state_root: Path | None = None
    if state_dir_arg_raw:
        try:
            external_state_root = validate_local_windows_path(
                state_dir_arg_raw, role="state directory", forbid_system_dirs=True
            )
        except UserConfigError as error:
            parser.error(f"Invalid state directory: {error}")
    elif user_cfg is not None:
        external_state_root = user_cfg.resolved_state_dir

    token = os.environ.get("ORCA_MCP_BEARER_TOKEN", "")
    if not token:
        dpapi_source = bearer_dpapi_arg_raw or (user_cfg.bearer_dpapi_path if user_cfg is not None else "") or ""
        if dpapi_source:
            try:
                token = read_bearer_dpapi_file(Path(dpapi_source))
            except (CredentialProtectError, UserConfigError) as error:
                parser.error(str(error))

    explicit_project_env = "ORCA_MCP_PROJECT" in os.environ
    project = os.environ.get(
        "ORCA_MCP_PROJECT",
        user_cfg.connector_project if user_cfg is not None else DEFAULT_PROJECT,
    )
    port = options.port if options.port is not None else (user_cfg.port if user_cfg is not None else DEFAULT_PORT)
    if options.db is not None:
        db_path = options.db
    elif user_cfg is not None:
        db_path = user_cfg.resolved_mock_db
    elif external_state_root is not None:
        db_path = external_state_root / "jobs.sqlite3"
    else:
        db_path = DEFAULT_DB

    if not re.fullmatch(BEARER_PATTERN, token):
        parser.error(
            "Set ORCA_MCP_BEARER_TOKEN to a dedicated random URL-safe token (32–256 characters), "
            "or configure bearer_dpapi_path via --user-config / --bearer-dpapi."
        )
    if not re.fullmatch(PROJECT_PATTERN, project):
        parser.error("ORCA_MCP_PROJECT must be a 1–64 character project identifier.")
    if not 1 <= port <= 65535 or not 0.1 <= options.delay_seconds <= 60:
        parser.error("Provide a valid port and a delay between 0.1 and 60 seconds.")
    if (options.result_receipt is None) != (options.result_receipt_sha256 is None):
        parser.error("Provide both --result-receipt and --result-receipt-sha256 to enable result pickup.")

    workspace_raw = os.environ.get("BRIDGE_TEXT_WORKSPACE", "").strip()
    orca_exe_env_raw = os.environ.get("BRIDGE_ORCA_EXE", "").strip()
    orca_exe_raw = orca_exe_env_raw or (user_cfg.orca_exe if user_cfg is not None and user_cfg.orca_exe else "")
    projects_cfg_env = os.environ.get("BRIDGE_PROJECTS_CONFIG")
    projects_cfg_file = projects_cfg_env.strip() if projects_cfg_env is not None else ""
    if projects_cfg_env is not None and projects_cfg_env != "" and not projects_cfg_file:
        parser.error("Invalid projects configuration: BRIDGE_PROJECTS_CONFIG cannot be whitespace.")
    delivery_env = os.environ.get("BRIDGE_TEXT_DELIVERY_CONFIG")
    delivery_file = delivery_env.strip() if delivery_env is not None else ""
    if delivery_env is not None and delivery_env != "" and not delivery_file:
        parser.error("Invalid automatic delivery configuration: BRIDGE_TEXT_DELIVERY_CONFIG cannot be whitespace.")
    if not delivery_file and user_cfg is not None and user_cfg.delivery_enabled and user_cfg.delivery_config_path:
        delivery_file = user_cfg.delivery_config_path

    allow_no_workspace_env = os.environ.get("BRIDGE_ALLOW_NO_DEFAULT_WORKSPACE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    allow_no_workspace = bool(
        options.allow_no_workspace
        or allow_no_workspace_env
        or (user_cfg is not None and user_cfg.allow_unselected_project)
    )

    orders_dir = (
        external_state_root / "fixed-text"
        if external_state_root is not None
        else (RUNTIME_ROOT / ".state" / "fixed-text")
    )
    allowed_config_roots: tuple[Path, ...] | None = (
        (external_state_root, RUNTIME_ROOT) if external_state_root is not None else None
    )
    if projects_cfg_file:
        projects_cfg_path = Path(projects_cfg_file)
    elif user_cfg is not None:
        projects_cfg_path = user_cfg.resolved_projects_config
    else:
        projects_cfg_path = orders_dir / "projects-config.json"

    if options.production:
        reparse_runtime = _path_reparse_segment(RAW_SCRIPT_PATH) or _path_reparse_segment(RUNTIME_ROOT)
        if reparse_runtime is not None:
            parser.error(
                f"Production startup rejects symlink or reparse-point runtime path ({reparse_runtime}); "
                "use real non-reparse local paths."
            )
        missing_runtime = _verify_all_runtime_files_present(RUNTIME_ROOT, include_delivery=bool(delivery_file))
        if missing_runtime is not None:
            parser.error(missing_runtime)

    if options.production or workspace_raw or user_cfg is not None or allow_no_workspace:
        try:
            probe_state_lease_if_exists(orders_dir)
        except MigrationError as error:
            parser.error(str(error))

    if (
        projects_cfg_file
        or workspace_raw
        or options.production
        or user_cfg is not None
        or allow_no_workspace
        or projects_cfg_path.exists()
        or _is_reparse_entry(projects_cfg_path)
    ):
        try:
            from orca_projects import (
                ProjectOperationError,
                load_projects_config_readonly,
                validate_startup_projects_config,
            )
        except ImportError as error:
            missing_mod = getattr(error, "name", None) or type(error).__name__
            if missing_mod in _RUNTIME_MODULE_SET:
                parser.error(f"Missing required runtime module '{missing_mod}.py' in {RUNTIME_ROOT}.")
            parser.error(f"Missing required runtime dependency ({missing_mod}).")
        try:
            if projects_cfg_file:
                load_projects_config_readonly(
                    projects_cfg_path,
                    root=None if allowed_config_roots is not None else RUNTIME_ROOT,
                    allowed_roots=allowed_config_roots,
                    must_exist=True,
                )
            loaded_projects_cfg, resolved_cfg_ws = validate_startup_projects_config(
                projects_cfg_path,
                runtime_root=RUNTIME_ROOT,
                configured_workspace=Path(workspace_raw) if workspace_raw else None,
                allowed_config_roots=allowed_config_roots,
            )
        except ProjectOperationError as error:
            parser.error(f"Invalid projects configuration: {error}")
        if not workspace_raw and resolved_cfg_ws is not None:
            workspace_raw = str(resolved_cfg_ws)
            if not explicit_project_env and loaded_projects_cfg.default_project is not None:
                project = loaded_projects_cfg.default_project.mcp_project_slug

    real_mode = bool(options.production or workspace_raw or user_cfg is not None or allow_no_workspace)
    if real_mode and not orca_exe_env_raw and user_cfg is not None and user_cfg.orca_selection_mode == "auto":
        orca_res = resolve_effective_orca_executable(
            user_cfg,
            env=os.environ,
            runtime_root=RUNTIME_ROOT,
            workspace=Path(workspace_raw) if workspace_raw else None,
        )
        orca_exe_raw = orca_res["effective_path"] or ""
    elif real_mode and not orca_exe_raw:
        discovered_orca = discover_orca_executable(
            env=os.environ,
            runtime_root=RUNTIME_ROOT,
            workspace=Path(workspace_raw) if workspace_raw else None,
        )
        if discovered_orca is not None:
            orca_exe_raw = str(discovered_orca)

    if options.production:
        if not workspace_raw and not allow_no_workspace:
            parser.error(
                "Production startup (--production) requires BRIDGE_TEXT_WORKSPACE "
                "(or pass --user-config / --allow-no-workspace to start setup before picking a project)."
            )
        if not orca_exe_raw:
            parser.error(
                "Production startup (--production) requires BRIDGE_ORCA_EXE "
                f"(auto-discovery found no local orca.exe; run 'start-tray.ps1' or 'init-user.ps1 -Guided' / "
                f"'user_config.py onboard-orca' to install Orca from {OFFICIAL_ORCA_DOWNLOAD_PAGE_URL}, "
                "or configure orca_exe / BRIDGE_ORCA_EXE)."
            )
        if workspace_raw:
            ws_candidate = Path(workspace_raw)
            if not ws_candidate.is_absolute() or ws_candidate.drive.startswith("\\\\"):
                parser.error("Production BRIDGE_TEXT_WORKSPACE must be an absolute local path.")
            reparse_ws = _path_reparse_segment(ws_candidate)
            if reparse_ws is not None:
                parser.error(
                    f"Production BRIDGE_TEXT_WORKSPACE traverses a symlink or reparse point ({reparse_ws}); "
                    "use real non-reparse local paths."
                )
        orca_candidate = Path(orca_exe_raw)
        if not orca_candidate.is_absolute() or orca_candidate.drive.startswith("\\\\"):
            parser.error("Production BRIDGE_ORCA_EXE must be an absolute local path.")
        reparse_orca = _path_reparse_segment(orca_candidate)
        if reparse_orca is not None:
            parser.error(
                f"Production BRIDGE_ORCA_EXE traverses a symlink or reparse point ({reparse_orca}); "
                "use real non-reparse local paths."
            )
        reparse_db = _path_reparse_segment(db_path)
        if reparse_db is not None:
            parser.error(f"Production --db path traverses a symlink or reparse point ({reparse_db}).")
    else:
        if delivery_file and not real_mode:
            parser.error("Automatic delivery requires BRIDGE_TEXT_WORKSPACE.")
        if real_mode and not orca_exe_raw:
            parser.error(
                "BRIDGE_TEXT_WORKSPACE requires BRIDGE_ORCA_EXE "
                "(auto-discovery found no local orca.exe; install Orca or pass BRIDGE_ORCA_EXE)."
            )
        if orca_exe_env_raw and not real_mode:
            parser.error("BRIDGE_ORCA_EXE requires BRIDGE_TEXT_WORKSPACE.")

    result_receipt = None
    if options.result_receipt is not None:
        try:
            result_receipt = load_result_receipt(options.result_receipt, options.result_receipt_sha256, project)
        except ValueError as error:
            parser.error(str(error))

    orders_db = orders_dir / "orders.sqlite3"
    try:
        validate_mock_database_readonly(
            db_path,
            disallow_same_as=orders_db if real_mode else None,
        )
    except ValueError as error:
        parser.error(str(error))

    orders = None
    quota = None
    if real_mode:
        try:
            from quota_status import QuotaStatus
            import text_continuation  # noqa: F401
            from text_orders import (
                TextOrders,
                validate_orders_database_readonly,
                validate_workspace_and_orca_paths,
            )
        except ImportError as error:
            missing_mod = getattr(error, "name", None) or type(error).__name__
            if missing_mod in _RUNTIME_MODULE_SET:
                parser.error(f"Missing required runtime module '{missing_mod}.py' in {RUNTIME_ROOT}.")
            parser.error(f"Missing required runtime dependency ({missing_mod}).")

        try:
            resolved_workspace, _ = validate_workspace_and_orca_paths(
                Path(workspace_raw) if workspace_raw else None,
                Path(orca_exe_raw),
            )
            validate_orders_database_readonly(
                orders_db,
                root=None if allowed_config_roots is not None else RUNTIME_ROOT,
                allowed_roots=allowed_config_roots,
            )
        except ValueError as error:
            parser.error(str(error))

        delivery_config = None
        if delivery_file:
            try:
                from automatic_delivery import DeliveryConfig
            except ImportError as error:
                parser.error(_format_delivery_import_error(error, RUNTIME_ROOT))
            try:
                delivery_config = DeliveryConfig.load(delivery_file, state_root=external_state_root)
            except (OSError, ValueError) as error:
                parser.error(f"Invalid automatic delivery configuration: {error}")

        db_writable, db_write_err = probe_directory_writable(db_path.parent, role="Mock --db directory")
        if not db_writable:
            parser.error(
                f"{db_write_err}. Pass --db or configure --state-dir / --user-config outside a read-only program directory."
            )
        orders_writable, orders_write_err = probe_directory_writable(orders_dir, role="Orders state directory")
        if not orders_writable:
            parser.error(
                f"{orders_write_err}. Program directory may be read-only; set BRIDGE_STATE_DIR or pass "
                "--state-dir / --user-config (for example under %LOCALAPPDATA%\\AgentBridge\\state) "
                "so per-user state is stored outside the program tree."
            )

        # Acquire exclusive process-lifetime state lease BEFORE TextOrders or JobStore
        # initialize/mutate state, so server startup cannot race an in-progress migration
        # and a migration cannot race server startup.
        explicit_workspace_env = bool(os.environ.get("BRIDGE_TEXT_WORKSPACE", "").strip())
        explicit_delivery_env = bool(delivery_env and delivery_env.strip())
        try:
            lease_cm = acquire_state_lease(orders_dir, owner="server")
            lease_cm.__enter__()
        except MigrationError as error:
            parser.error(str(error))

        norm_orders_dir = os.path.normcase(str(orders_dir.resolve()))
        with _HELD_SERVER_LEASE_LOCK:
            _HELD_SERVER_LEASE_DIRS.add(norm_orders_dir)
        try:
            # Re-validate state under the held lease so startup sees a consistent post-migration
            # snapshot if a migration committed immediately prior to lease acquisition.
            if user_cfg_arg_raw:
                try:
                    refreshed_cfg = load_user_config_readonly(user_cfg_arg_raw, must_exist=True)
                except UserConfigError as error:
                    parser.error(f"Invalid user configuration: {error}")
                assert refreshed_cfg is not None
                if not state_dir_arg_raw and os.path.normcase(
                    str(refreshed_cfg.resolved_orders_dir.resolve(strict=False))
                ) != norm_orders_dir:
                    parser.error("User configuration state_dir changed during server startup; retry.")
                if not projects_cfg_file:
                    projects_cfg_path = refreshed_cfg.resolved_projects_config
                if not explicit_delivery_env:
                    delivery_file = (
                        refreshed_cfg.delivery_config_path
                        if (refreshed_cfg.delivery_enabled and refreshed_cfg.delivery_config_path)
                        else ""
                    )
                    if options.production and delivery_file:
                        missing_delivery = _verify_all_runtime_files_present(RUNTIME_ROOT, include_delivery=True)
                        if missing_delivery is not None:
                            parser.error(missing_delivery)

            if projects_cfg_file or projects_cfg_path.exists() or _is_reparse_entry(projects_cfg_path):
                from orca_projects import (
                    ProjectOperationError,
                    load_projects_config_readonly,
                    validate_startup_projects_config,
                )
                try:
                    if projects_cfg_file:
                        load_projects_config_readonly(
                            projects_cfg_path,
                            root=None if allowed_config_roots is not None else RUNTIME_ROOT,
                            allowed_roots=allowed_config_roots,
                            must_exist=True,
                        )
                    loaded_projects_cfg, resolved_cfg_ws = validate_startup_projects_config(
                        projects_cfg_path,
                        runtime_root=RUNTIME_ROOT,
                        configured_workspace=Path(workspace_raw) if explicit_workspace_env else None,
                        allowed_config_roots=allowed_config_roots,
                    )
                except ProjectOperationError as error:
                    parser.error(f"Invalid projects configuration: {error}")
                if not explicit_workspace_env and resolved_cfg_ws is not None:
                    workspace_raw = str(resolved_cfg_ws)
                    if not explicit_project_env and loaded_projects_cfg.default_project is not None:
                        project = loaded_projects_cfg.default_project.mcp_project_slug

            try:
                validate_mock_database_readonly(db_path, disallow_same_as=orders_db)
                resolved_workspace, _ = validate_workspace_and_orca_paths(
                    Path(workspace_raw) if workspace_raw else None,
                    Path(orca_exe_raw),
                )
                validate_orders_database_readonly(
                    orders_db,
                    root=None if allowed_config_roots is not None else RUNTIME_ROOT,
                    allowed_roots=allowed_config_roots,
                )
            except ValueError as error:
                parser.error(str(error))

            delivery_config = None
            if delivery_file:
                try:
                    from automatic_delivery import DeliveryConfig
                except ImportError as error:
                    parser.error(_format_delivery_import_error(error, RUNTIME_ROOT))
                try:
                    delivery_config = DeliveryConfig.load(delivery_file, state_root=external_state_root)
                except (OSError, ValueError) as error:
                    parser.error(f"Invalid automatic delivery configuration: {error}")

            # Orca, Playwright and Chrome run with the service environment.
            os.environ.pop("ORCA_MCP_BEARER_TOKEN", None)
            try:
                orders = TextOrders(
                    orders_dir,
                    Path(workspace_raw) if workspace_raw else None,
                    Path(orca_exe_raw),
                    delivery_config=delivery_config,
                )
                if hasattr(orders, "configure_projects_config"):
                    orders.configure_projects_config(
                        projects_cfg_path,
                        config_root_guard=None if allowed_config_roots is not None else RUNTIME_ROOT,
                        allowed_config_roots=allowed_config_roots,
                        runtime_root=RUNTIME_ROOT,
                        state_root=external_state_root,
                    )
                if user_cfg_arg_raw and hasattr(orders, "configure_user_config"):
                    orders.configure_user_config(
                        Path(user_cfg_arg_raw),
                        allow_delivery_reload=not explicit_delivery_env,
                        allow_orca_reload=not bool(orca_exe_env_raw),
                    )
            except (ValueError, PermissionError, OSError) as error:
                parser.error(str(error))
            quota = QuotaStatus(workspace=resolved_workspace)
            app = create_app(
                JobStore(db_path), project, token, port, options.delay_seconds,
                result_receipt, text_orders=orders, quota_status=quota,
            )
            uvicorn.run(app, host=HOST, port=port, proxy_headers=False, access_log=False)
        finally:
            with _HELD_SERVER_LEASE_LOCK:
                _HELD_SERVER_LEASE_DIRS.discard(norm_orders_dir)
            lease_cm.__exit__(None, None, None)
        return
    else:
        db_writable, db_write_err = probe_directory_writable(db_path.parent, role="Mock --db directory")
        if not db_writable:
            parser.error(
                f"{db_write_err}. Pass --db or configure --state-dir / --user-config outside a read-only program directory."
            )
        log.warning(
            "Starting in mock-only mode (2 tools; real Orca tools disabled). "
            "Pass --user-config, --production, or set BRIDGE_TEXT_WORKSPACE + BRIDGE_ORCA_EXE to enable Orca tools."
        )
        if options.quota_status:
            try:
                from quota_status import QuotaStatus
            except ImportError as error:
                missing_mod = getattr(error, "name", None) or type(error).__name__
                parser.error(f"Missing quota runtime module or dependency ({missing_mod}).")

            os.environ.pop("ORCA_MCP_BEARER_TOKEN", None)
            quota = QuotaStatus()
    app = create_app(
        JobStore(db_path), project, token, port, options.delay_seconds,
        result_receipt, text_orders=orders, quota_status=quota,
    )
    uvicorn.run(app, host=HOST, port=port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
