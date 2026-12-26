"""Read-only MCP quota and rate-limit lookup for active local Codex and Antigravity CLI accounts."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
import json
import math
import os
import platform
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Annotated, Callable, Literal, Sequence
from typing_extensions import TypedDict

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from result_receipt import PROJECT_PATTERN, unique_object

ProviderName = Literal["codex", "antigravity", "hermes"]
ProviderSelector = Literal["all", "codex", "antigravity", "hermes"]
ProviderStatus = Literal["ok", "unavailable", "unknown"]
ResetState = Literal["scheduled", "stale", "epoch_unset", "unset"]
FailureReason = Literal[
    "executable_not_found",
    "timeout",
    "cli_error",
    "output_limit_exceeded",
    "invalid_payload",
    "unsupported_provider",
]

PROVIDER_ORDER: tuple[ProviderName, ...] = ("codex", "antigravity", "hermes")
DEFAULT_TIMEOUT_SECONDS = 12.0
MAX_CLI_OUTPUT_BYTES = 65536
MAX_RESPONSE_BYTES = 16384
MAX_RPC_MESSAGES = 64
MAX_POOLS = 16
MAX_WINDOWS_PER_POOL = 16
MAX_MODELS_PER_POOL = 24
EPOCH_SENTINEL_MAX_UNIX = 86400
MAX_VALID_UNIX = 253402300799  # 9999-12-31T23:59:59Z

SCOPE_DESCRIPTION = (
    "Active local CLI account on this host at lookup time; "
    "not necessarily the account or session bound to a dispatched Orca job."
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s\"']*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"']+")
_POSIX_HOME_RE = re.compile(r"/(?:Users|home|root|private|tmp|var|etc)/[^\s\"']*")
_SECRET_RE = re.compile(
    r"(?i)\b(?:bearer\s+[A-Za-z0-9._~+/=-]+|sk-[A-Za-z0-9_-]{10,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}[A-Za-z0-9._-]*)"
)
_MODELS_PREFIX_RE = re.compile(r"^models\s+within\s+this\s+group\s*:\s*", re.IGNORECASE)

_WINDOW_MINUTES: dict[str, int] = {
    "1h": 60,
    "5h": 300,
    "24h": 1440,
    "daily": 1440,
    "weekly": 10080,
    "7d": 10080,
}


class QuotaScope(TypedDict):
    kind: Literal["active_cli_account"]
    job_bound: Literal[False]
    description: str


class QuotaWindow(TypedDict):
    id: str
    pool: str
    window: str
    duration_minutes: int | None
    remaining_percent: float
    remaining_fraction: float
    used_percent: float
    reset_at: str | None
    reset_in_seconds: int | None
    reset_state: ResetState


class QuotaPool(TypedDict):
    name: str
    models: list[str]
    windows: list[QuotaWindow]


class ProviderQuota(TypedDict):
    provider: ProviderName
    status: ProviderStatus
    scope: Literal["active_cli_account", "unsupported"]
    usage_allowed: bool | None
    limit_reached: bool | None
    reason: FailureReason | None
    windows: list[QuotaWindow]
    pools: list[QuotaPool]


class QuotaStatusReport(TypedDict):
    project: str
    timestamp: str
    scope: QuotaScope
    providers: dict[str, ProviderQuota]


def format_utc(unix_seconds: float) -> str:
    dt = datetime.fromtimestamp(int(unix_seconds), UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_label(value: object, *, max_length: int = 80) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected string label.")
    cleaned = "".join(ch if ch.isprintable() and ch not in "\r\n\t" else " " for ch in value)
    for pattern in (_SECRET_RE, _EMAIL_RE, _URL_RE, _UNC_PATH_RE, _WIN_PATH_RE, _POSIX_HOME_RE):
        cleaned = pattern.sub("[redacted]", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        raise ValueError("Empty sanitized label.")
    return cleaned[:max_length]


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _window_label_from_minutes(minutes: int | None, fallback: str) -> str:
    if minutes is None or minutes <= 0:
        return sanitize_label(fallback, max_length=32)
    if minutes == 300:
        return "5h"
    if minutes == 10080:
        return "weekly"
    if minutes == 60:
        return "1h"
    if minutes == 1440:
        return "24h"
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def normalize_reset(raw_reset: object, now_unix: float) -> tuple[str | None, int | None, ResetState]:
    if raw_reset is None or raw_reset == "":
        return None, None, "unset"

    reset_unix: float
    if _is_number(raw_reset):
        reset_unix = float(raw_reset)
    elif isinstance(raw_reset, str):
        text = raw_reset.strip()
        if not text:
            return None, None, "unset"
        iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            parsed = datetime.fromisoformat(iso_text)
        except ValueError as error:
            raise ValueError("Invalid ISO reset timestamp.") from error
        if parsed.tzinfo is None:
            raise ValueError("Timezone-naive reset timestamp.")
        reset_unix = parsed.astimezone(UTC).timestamp()
    else:
        raise ValueError("Unsupported reset timestamp type.")

    if reset_unix > MAX_VALID_UNIX or reset_unix < -EPOCH_SENTINEL_MAX_UNIX:
        raise ValueError("Reset timestamp out of bounds.")
    if reset_unix <= EPOCH_SENTINEL_MAX_UNIX:
        return None, None, "epoch_unset"
    iso_utc = format_utc(reset_unix)
    if reset_unix <= now_unix:
        return iso_utc, 0, "stale"
    return iso_utc, int(math.ceil(reset_unix - now_unix)), "scheduled"


def _unavailable_provider(provider: ProviderName, reason: FailureReason) -> ProviderQuota:
    return {
        "provider": provider,
        "status": "unavailable",
        "scope": "active_cli_account",
        "usage_allowed": None,
        "limit_reached": None,
        "reason": reason,
        "windows": [],
        "pools": [],
    }


def hermes_quota() -> ProviderQuota:
    return {
        "provider": "hermes",
        "status": "unknown",
        "scope": "unsupported",
        "usage_allowed": None,
        "limit_reached": None,
        "reason": "unsupported_provider",
        "windows": [],
        "pools": [],
    }


def _protected_system_roots() -> set[Path]:
    protected: set[Path] = set()
    for env_name in (
        "SystemRoot",
        "WINDIR",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "ProgramData",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
    ):
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            continue
        candidate = Path(raw)
        if not candidate.is_absolute() or candidate.drive.startswith("\\\\"):
            continue
        with suppress(OSError):
            resolved = candidate.resolve()
            if resolved.anchor and resolved != Path(resolved.anchor):
                protected.add(resolved)
                if env_name == "USERPROFILE" and resolved.parent != Path(resolved.anchor):
                    protected.add(resolved.parent)
    return protected


def _is_excludable_tree(candidate: Path, protected: set[Path]) -> Path | None:
    if not candidate.is_absolute() or candidate.drive.startswith("\\\\"):
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if resolved.drive.startswith("\\\\") or not resolved.anchor:
        return None
    if resolved == Path(resolved.anchor):
        return None
    for sys_root in protected:
        if resolved == sys_root or sys_root.is_relative_to(resolved):
            return None
    return resolved


def _excluded_roots(*, workspace: Path | None = None) -> tuple[Path, ...]:
    protected = _protected_system_roots()
    os_critical = {
        Path(raw).resolve()
        for name in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)")
        if (raw := os.environ.get(name, "").strip())
        and Path(raw).is_absolute()
        and not Path(raw).drive.startswith("\\\\")
    }

    seen: set[str] = set()
    roots: list[Path] = []

    def add_root(resolved: Path | None) -> None:
        if resolved is None:
            return
        key = os.path.normcase(str(resolved))
        if key not in seen:
            seen.add(key)
            roots.append(resolved)

    for temp_raw in (tempfile.gettempdir(), os.environ.get("TEMP", ""), os.environ.get("TMP", "")):
        if not temp_raw or not temp_raw.strip():
            continue
        temp_candidate = Path(temp_raw.strip())
        if not temp_candidate.is_absolute() or temp_candidate.drive.startswith("\\\\"):
            continue
        with suppress(OSError):
            resolved_temp = temp_candidate.resolve()
            if (
                resolved_temp.anchor
                and resolved_temp != Path(resolved_temp.anchor)
                and not resolved_temp.drive.startswith("\\\\")
                and not any(
                    resolved_temp == crit or crit.is_relative_to(resolved_temp) for crit in os_critical
                )
            ):
                add_root(resolved_temp)

    with suppress(OSError):
        module_path = Path(__file__).resolve()
        runtime_dir = module_path.parent
        add_root(_is_excludable_tree(runtime_dir, protected))
        if runtime_dir.name.lower() != ".state":
            for ancestor in runtime_dir.parents[:3]:
                if not ancestor.anchor or ancestor == Path(ancestor.anchor):
                    break
                if ancestor.name.lower() == ".state":
                    break
                if (ancestor / ".git").exists():
                    add_root(_is_excludable_tree(ancestor, protected))
                    break

    ws_candidates: list[Path] = []
    if workspace is not None:
        ws_candidates.append(workspace)
    ws_env = os.environ.get("BRIDGE_TEXT_WORKSPACE", "").strip()
    if ws_env:
        ws_candidates.append(Path(ws_env))
    for ws_candidate in ws_candidates:
        add_root(_is_excludable_tree(ws_candidate, protected))

    return tuple(roots)


def _is_blocked_path(target: Path, excluded: Sequence[Path]) -> bool:
    return any(target == blocked or target.is_relative_to(blocked) for blocked in excluded)


def _is_safe_install_dir(directory: Path, excluded: Sequence[Path]) -> bool:
    if not directory.is_absolute() or directory.drive.startswith("\\\\"):
        return False
    if _is_blocked_path(directory, excluded):
        return False
    try:
        resolved = directory.resolve()
    except OSError:
        return False
    if resolved.drive.startswith("\\\\"):
        return False
    if _is_blocked_path(resolved, excluded):
        return False
    return True


def _validate_exe(candidate: Path, expected_name: str, excluded: Sequence[Path]) -> Path | None:
    if candidate.name.lower() != expected_name.lower() or candidate.suffix.lower() != ".exe":
        return None
    if not candidate.is_absolute() or candidate.drive.startswith("\\\\"):
        return None
    if _is_blocked_path(candidate, excluded):
        return None
    try:
        if not candidate.is_file():
            return None
        resolved = candidate.resolve()
    except OSError:
        return None
    if (
        resolved.drive.startswith("\\\\")
        or resolved.suffix.lower() != ".exe"
        or resolved.name.lower() != expected_name.lower()
    ):
        return None
    if _is_blocked_path(resolved, excluded):
        return None
    return candidate


def _safe_path_directories(excluded: Sequence[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for raw in os.environ.get("PATH", "").split(os.pathsep):
        entry = raw.strip().strip('"')
        if not entry or entry == ".":
            continue
        candidate = Path(entry)
        key = os.path.normcase(str(candidate))
        if key in seen:
            continue
        seen.add(key)
        if _is_safe_install_dir(candidate, excluded):
            result.append(candidate)
    return result


def _codex_target_package() -> tuple[str, str]:
    arch = platform.machine().lower()
    if arch in {"arm64", "aarch64"}:
        return "@openai/codex-win32-arm64", "aarch64-pc-windows-msvc"
    return "@openai/codex-win32-x64", "x86_64-pc-windows-msvc"


def _codex_candidates_in_prefix(prefix: Path) -> list[Path]:
    pkg, triple = _codex_target_package()
    return [
        prefix / "codex.exe",
        prefix / "node_modules" / "@openai" / "codex" / "node_modules" / pkg / "vendor" / triple / "bin" / "codex.exe",
        prefix / "node_modules" / pkg / "vendor" / triple / "bin" / "codex.exe",
        prefix / "node_modules" / "@openai" / "codex" / "vendor" / triple / "bin" / "codex.exe",
    ]


def resolve_codex_executable(
    *, search_roots: Sequence[Path] | None = None, workspace: Path | None = None
) -> Path | None:
    """Resolve the native Windows codex.exe binary from fixed install locations without shell wrappers."""
    excluded = () if search_roots is not None else _excluded_roots(workspace=workspace)
    prefixes: list[Path] = []
    if search_roots is not None:
        prefixes.extend(search_roots)
    else:
        local_app = os.environ.get("LOCALAPPDATA")
        roaming_app = os.environ.get("APPDATA")
        program_files = os.environ.get("ProgramFiles")
        if local_app:
            base = Path(local_app)
            prefixes.append(base / "Programs" / "codex")
            prefixes.append(base / "codex" / "bin")
            winget = base / "Microsoft" / "WinGet" / "Packages"
            if winget.is_dir():
                with suppress(OSError):
                    for pkg_dir in sorted(winget.glob("OpenJS.NodeJS*"), reverse=True):
                        for node_dir in sorted(pkg_dir.glob("node-*-win-*"), reverse=True):
                            prefixes.append(node_dir)
        if roaming_app:
            prefixes.append(Path(roaming_app) / "npm")
        if program_files:
            prefixes.append(Path(program_files) / "nodejs")
        prefixes.extend(_safe_path_directories(excluded))

    for prefix in prefixes:
        if not _is_safe_install_dir(prefix, excluded):
            continue
        for candidate in _codex_candidates_in_prefix(prefix):
            verified = _validate_exe(candidate, "codex.exe", excluded)
            if verified is not None:
                return verified
    return None


def resolve_agy_executable(
    *, search_roots: Sequence[Path] | None = None, workspace: Path | None = None
) -> Path | None:
    """Resolve the native Windows agy.exe binary from fixed install locations."""
    excluded = () if search_roots is not None else _excluded_roots(workspace=workspace)
    prefixes: list[Path] = []
    if search_roots is not None:
        prefixes.extend(search_roots)
    else:
        local_app = os.environ.get("LOCALAPPDATA")
        program_files = os.environ.get("ProgramFiles")
        if local_app:
            base = Path(local_app)
            prefixes.append(base / "agy" / "bin")
            prefixes.append(base / "Programs" / "agy" / "bin")
        if program_files:
            prefixes.append(Path(program_files) / "agy" / "bin")
        prefixes.extend(_safe_path_directories(excluded))

    for prefix in prefixes:
        if not _is_safe_install_dir(prefix, excluded):
            continue
        verified = _validate_exe(prefix / "agy.exe", "agy.exe", excluded)
        if verified is not None:
            return verified
    return None


def _child_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"ORCA_MCP_BEARER_TOKEN", "PYTHONPATH"} and not key.upper().startswith("BRIDGE_")
    }
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    return env


def _parse_codex_window(
    raw_window: object, *, pool_name: str, slot_id: str, fallback_label: str, now_unix: float
) -> QuotaWindow:
    if not isinstance(raw_window, dict):
        raise ValueError("Invalid Codex rate-limit window.")
    used_raw = raw_window.get("usedPercent")
    if not _is_number(used_raw):
        raise ValueError("Missing Codex usedPercent.")
    used_pct = round(max(0.0, min(100.0, float(used_raw))), 2)
    rem_pct = round(max(0.0, min(100.0, 100.0 - used_pct)), 2)
    rem_frac = round(rem_pct / 100.0, 6)

    mins_raw = raw_window.get("windowDurationMins")
    duration_mins: int | None = None
    if mins_raw is not None:
        if not isinstance(mins_raw, int) or isinstance(mins_raw, bool) or mins_raw <= 0 or mins_raw > 5256000:
            raise ValueError("Invalid Codex windowDurationMins.")
        duration_mins = mins_raw

    reset_at, reset_in, reset_state = normalize_reset(raw_window.get("resetsAt"), now_unix)
    return {
        "id": sanitize_label(slot_id, max_length=64),
        "pool": pool_name,
        "window": _window_label_from_minutes(duration_mins, fallback_label),
        "duration_minutes": duration_mins,
        "remaining_percent": rem_pct,
        "remaining_fraction": rem_frac,
        "used_percent": used_pct,
        "reset_at": reset_at,
        "reset_in_seconds": reset_in,
        "reset_state": reset_state,
    }


def parse_codex_rate_limits(result: object, *, now_unix: float) -> ProviderQuota:
    if not isinstance(result, dict):
        raise ValueError("Codex rate-limit response must be an object.")

    ordinary = result.get("ordinaryUsageAllowed")
    if ordinary is not None and not isinstance(ordinary, bool):
        raise ValueError("Invalid ordinaryUsageAllowed.")

    by_id = result.get("rateLimitsByLimitId")
    snapshots: list[tuple[str, dict[str, object]]] = []
    if isinstance(by_id, dict) and by_id:
        for key, snap in list(by_id.items())[:MAX_POOLS]:
            if not isinstance(key, str) or not isinstance(snap, dict):
                raise ValueError("Invalid rateLimitsByLimitId entry.")
            snapshots.append((key, snap))
    else:
        single = result.get("rateLimits")
        if not isinstance(single, dict):
            raise ValueError("Missing Codex rateLimits snapshot.")
        key = single.get("limitId") if isinstance(single.get("limitId"), str) and single.get("limitId") else "codex"
        snapshots.append((key, single))

    all_windows: list[QuotaWindow] = []
    pools: list[QuotaPool] = []
    any_reached = False
    saw_reach_signal = ordinary is not None

    for bucket_key, snap in snapshots:
        raw_name = snap.get("limitName") or snap.get("limitId") or bucket_key
        pool_name = sanitize_label(raw_name, max_length=64)
        safe_key = sanitize_label(bucket_key, max_length=48)
        models: list[str] = []
        slug = snap.get("normalModelSlug")
        if isinstance(slug, str) and slug.strip():
            models.append(sanitize_label(slug, max_length=80))

        reached_type = snap.get("rateLimitReachedType")
        spend_reached = snap.get("spendControlReached")
        if reached_type is not None:
            if not isinstance(reached_type, str):
                raise ValueError("Invalid rateLimitReachedType.")
            any_reached = True
            saw_reach_signal = True
        if spend_reached is not None:
            if not isinstance(spend_reached, bool):
                raise ValueError("Invalid spendControlReached.")
            any_reached = any_reached or spend_reached
            saw_reach_signal = True

        pool_windows: list[QuotaWindow] = []
        for slot in ("primary", "secondary"):
            raw_win = snap.get(slot)
            if raw_win is not None:
                win = _parse_codex_window(
                    raw_win,
                    pool_name=pool_name,
                    slot_id=f"{safe_key}:{slot}",
                    fallback_label=slot,
                    now_unix=now_unix,
                )
                pool_windows.append(win)
                all_windows.append(win)

        ind = snap.get("individualLimit")
        if ind is not None:
            if not isinstance(ind, dict):
                raise ValueError("Invalid individualLimit.")
            rem_raw = ind.get("remainingPercent")
            if not _is_number(rem_raw):
                raise ValueError("Invalid individualLimit remainingPercent.")
            rem_pct = round(max(0.0, min(100.0, float(rem_raw))), 2)
            used_pct = round(max(0.0, min(100.0, 100.0 - rem_pct)), 2)
            reset_at, reset_in, reset_state = normalize_reset(ind.get("resetsAt"), now_unix)
            spend_win: QuotaWindow = {
                "id": sanitize_label(f"{safe_key}:individual_limit", max_length=64),
                "pool": pool_name,
                "window": "spend_limit",
                "duration_minutes": None,
                "remaining_percent": rem_pct,
                "remaining_fraction": round(rem_pct / 100.0, 6),
                "used_percent": used_pct,
                "reset_at": reset_at,
                "reset_in_seconds": reset_in,
                "reset_state": reset_state,
            }
            pool_windows.append(spend_win)
            all_windows.append(spend_win)

        pools.append({"name": pool_name, "models": models, "windows": pool_windows})

    limit_reached: bool | None = None
    if saw_reach_signal:
        limit_reached = bool(any_reached or (ordinary is False))

    return {
        "provider": "codex",
        "status": "ok",
        "scope": "active_cli_account",
        "usage_allowed": ordinary,
        "limit_reached": limit_reached,
        "reason": None,
        "windows": all_windows,
        "pools": pools,
    }


def _extract_agy_models(group: dict[str, object]) -> list[str]:
    explicit = group.get("models")
    if isinstance(explicit, list):
        models: list[str] = []
        for item in explicit[:MAX_MODELS_PER_POOL]:
            if isinstance(item, str) and item.strip():
                models.append(sanitize_label(item, max_length=80))
        return models

    description = group.get("description")
    if not isinstance(description, str):
        return []
    match = _MODELS_PREFIX_RE.match(description.strip())
    if not match:
        return []
    remainder = description.strip()[match.end():].splitlines()[0]
    models = []
    for part in remainder.split(",")[:MAX_MODELS_PER_POOL]:
        candidate = part.strip().rstrip(".")
        if candidate:
            models.append(sanitize_label(candidate, max_length=80))
    return models


def parse_agy_usage(payload: object, *, now_unix: float) -> ProviderQuota:
    if not isinstance(payload, dict):
        raise ValueError("Antigravity payload must be an object.")
    if payload.get("status") != "SUCCESS":
        raise PermissionError("Antigravity CLI reported unsuccessful status.")

    command = payload.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise ValueError("Unexpected Antigravity command output.")
    data = command.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        raise ValueError("Missing Antigravity usage groups.")

    groups = data["groups"]
    all_windows: list[QuotaWindow] = []
    pools: list[QuotaPool] = []

    for group in groups[:MAX_POOLS]:
        if not isinstance(group, dict):
            raise ValueError("Invalid Antigravity group.")
        pool_name = sanitize_label(group.get("name"), max_length=80)
        models = _extract_agy_models(group)
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            raise ValueError("Missing Antigravity group buckets.")

        pool_windows: list[QuotaWindow] = []
        for index, bucket in enumerate(buckets[:MAX_WINDOWS_PER_POOL]):
            if not isinstance(bucket, dict):
                raise ValueError("Invalid Antigravity bucket.")
            frac_raw = bucket.get("remaining_fraction")
            if not _is_number(frac_raw):
                raise ValueError("Invalid Antigravity remaining_fraction.")
            rem_frac = round(max(0.0, min(1.0, float(frac_raw))), 6)
            rem_pct = round(rem_frac * 100.0, 2)
            used_pct = round(max(0.0, min(100.0, 100.0 - rem_pct)), 2)

            win_raw = bucket.get("window") or bucket.get("name") or f"window_{index + 1}"
            win_label = sanitize_label(win_raw, max_length=32)
            duration_mins = _WINDOW_MINUTES.get(win_label.lower())
            bucket_id = sanitize_label(bucket.get("id") or f"{pool_name}:{win_label}", max_length=64)
            reset_at, reset_in, reset_state = normalize_reset(bucket.get("reset_time"), now_unix)

            win: QuotaWindow = {
                "id": bucket_id,
                "pool": pool_name,
                "window": win_label,
                "duration_minutes": duration_mins,
                "remaining_percent": rem_pct,
                "remaining_fraction": rem_frac,
                "used_percent": used_pct,
                "reset_at": reset_at,
                "reset_in_seconds": reset_in,
                "reset_state": reset_state,
            }
            pool_windows.append(win)
            all_windows.append(win)

        pools.append({"name": pool_name, "models": models, "windows": pool_windows})

    return {
        "provider": "antigravity",
        "status": "ok",
        "scope": "active_cli_account",
        "usage_allowed": None,
        "limit_reached": None,
        "reason": None,
        "windows": all_windows,
        "pools": pools,
    }


def _assert_safe_public_report(report: QuotaStatusReport) -> QuotaStatusReport:
    encoded = json.dumps(report, ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_RESPONSE_BYTES:
        raise ToolError("Quota report exceeded the bounded output limit.")
    text = encoded.decode("utf-8")
    for pattern in (_SECRET_RE, _EMAIL_RE, _UNC_PATH_RE, _WIN_PATH_RE):
        if pattern.search(text):
            raise ToolError("Quota report failed output safety validation.")
    return report


class QuotaStatus:
    """Fixed read-only quota lookup across Codex, Antigravity, and Hermes."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        codex_resolver: Callable[[], Path | None] | None = None,
        agy_resolver: Callable[[], Path | None] | None = None,
        clock: Callable[[], float] | None = None,
        workspace: Path | None = None,
        _codex_command: Sequence[str] | None = None,
        _agy_command: Sequence[str] | None = None,
    ):
        if timeout_seconds <= 0 or timeout_seconds > 60:
            raise ValueError("timeout_seconds must be between 0 and 60.")
        self.timeout_seconds = timeout_seconds
        self._workspace = workspace
        self._codex_resolver = codex_resolver or (lambda: resolve_codex_executable(workspace=workspace))
        self._agy_resolver = agy_resolver or (lambda: resolve_agy_executable(workspace=workspace))
        self._clock = clock or (lambda: datetime.now(UTC).timestamp())
        self._codex_command = tuple(_codex_command) if _codex_command is not None else None
        self._agy_command = tuple(_agy_command) if _agy_command is not None else None
        self._workdir = Path(__file__).resolve().parent

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.stdin is not None:
            with suppress(Exception):
                process.stdin.close()
        if process.returncode is None:
            with suppress(ProcessLookupError, OSError):
                process.kill()
        with suppress(Exception):
            await asyncio.wait_for(process.wait(), timeout=2.0)

    async def query_codex(self, now_unix: float) -> ProviderQuota:
        if self._codex_command is not None:
            argv = self._codex_command
        else:
            exe = self._codex_resolver()
            if exe is None:
                return _unavailable_provider("codex", "executable_not_found")
            argv = (str(exe), "app-server", "--listen", "stdio://")

        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self._workdir,
                env=_child_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            return _unavailable_provider("codex", "executable_not_found")

        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "agent-bridge-quota", "version": "0.1.0"}},
        }
        initialized_note = {"jsonrpc": "2.0", "method": "initialized", "params": {}}
        read_req = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "account/rateLimits/read",
            "params": {"excludeResetCreditDetails": True},
        }

        try:
            async with asyncio.timeout(self.timeout_seconds):
                assert process.stdin is not None and process.stdout is not None
                process.stdin.write((json.dumps(init_req) + "\n").encode("utf-8"))
                await process.stdin.drain()

                buffer = bytearray()
                total_bytes = 0
                messages_seen = 0
                init_ok = False
                rate_result: object = None

                while rate_result is None:
                    while b"\n" not in buffer:
                        chunk = await process.stdout.read(4096)
                        if not chunk:
                            return _unavailable_provider("codex", "cli_error")
                        total_bytes += len(chunk)
                        if total_bytes > MAX_CLI_OUTPUT_BYTES:
                            return _unavailable_provider("codex", "output_limit_exceeded")
                        buffer.extend(chunk)

                    nl = buffer.index(b"\n")
                    raw_line = bytes(buffer[:nl]).strip()
                    del buffer[: nl + 1]
                    if not raw_line:
                        continue

                    messages_seen += 1
                    if messages_seen > MAX_RPC_MESSAGES:
                        return _unavailable_provider("codex", "invalid_payload")

                    msg = json.loads(raw_line.decode("utf-8"), object_pairs_hook=unique_object)
                    if not isinstance(msg, dict):
                        return _unavailable_provider("codex", "invalid_payload")

                    msg_id = msg.get("id")
                    if msg_id == 1 and not init_ok:
                        if "error" in msg or not isinstance(msg.get("result"), dict):
                            return _unavailable_provider("codex", "cli_error")
                        init_ok = True
                        payload = json.dumps(initialized_note) + "\n" + json.dumps(read_req) + "\n"
                        process.stdin.write(payload.encode("utf-8"))
                        await process.stdin.drain()
                    elif msg_id == 2 and init_ok:
                        process.stdin.close()
                        if "error" in msg or "result" not in msg:
                            return _unavailable_provider("codex", "cli_error")
                        rate_result = msg["result"]
                        break

                return parse_codex_rate_limits(rate_result, now_unix=now_unix)
        except TimeoutError:
            return _unavailable_provider("codex", "timeout")
        except (BrokenPipeError, ConnectionResetError, OSError):
            return _unavailable_provider("codex", "cli_error")
        except (UnicodeDecodeError, ValueError, KeyError, TypeError, RecursionError):
            return _unavailable_provider("codex", "invalid_payload")
        finally:
            await self._terminate(process)

    async def query_antigravity(self, now_unix: float) -> ProviderQuota:
        if self._agy_command is not None:
            argv = self._agy_command
        else:
            exe = self._agy_resolver()
            if exe is None:
                return _unavailable_provider("antigravity", "executable_not_found")
            argv = (str(exe), "-p", "/usage", "--output-format", "json")

        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self._workdir,
                env=_child_env(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            return _unavailable_provider("antigravity", "executable_not_found")

        try:
            async with asyncio.timeout(self.timeout_seconds):
                assert process.stdout is not None
                try:
                    await process.stdout.readexactly(MAX_CLI_OUTPUT_BYTES + 1)
                except asyncio.IncompleteReadError as read:
                    stdout = read.partial
                else:
                    return _unavailable_provider("antigravity", "output_limit_exceeded")

                if await process.wait() != 0:
                    return _unavailable_provider("antigravity", "cli_error")
                if not stdout.strip():
                    return _unavailable_provider("antigravity", "invalid_payload")

                decoded = json.loads(stdout.decode("utf-8-sig"), object_pairs_hook=unique_object)
                return parse_agy_usage(decoded, now_unix=now_unix)
        except TimeoutError:
            return _unavailable_provider("antigravity", "timeout")
        except PermissionError:
            return _unavailable_provider("antigravity", "cli_error")
        except (UnicodeDecodeError, ValueError, KeyError, TypeError, RecursionError):
            return _unavailable_provider("antigravity", "invalid_payload")
        finally:
            await self._terminate(process)

    async def lookup(self, project: str, provider: ProviderSelector = "all") -> QuotaStatusReport:
        now_unix = float(self._clock())
        selected: tuple[ProviderName, ...] = PROVIDER_ORDER if provider == "all" else (provider,)

        tasks: dict[ProviderName, asyncio.Task[ProviderQuota]] = {}
        results: dict[str, ProviderQuota] = {}
        async with asyncio.TaskGroup() as group:
            for name in selected:
                if name == "codex":
                    tasks[name] = group.create_task(self.query_codex(now_unix))
                elif name == "antigravity":
                    tasks[name] = group.create_task(self.query_antigravity(now_unix))

        for name in selected:
            if name == "hermes":
                results[name] = hermes_quota()
            else:
                results[name] = tasks[name].result()

        report: QuotaStatusReport = {
            "project": project,
            "timestamp": format_utc(now_unix),
            "scope": {
                "kind": "active_cli_account",
                "job_bound": False,
                "description": SCOPE_DESCRIPTION,
            },
            "providers": results,
        }
        return _assert_safe_public_report(report)

    def register(self, mcp, project: str) -> None:
        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
        async def get_quota_status(
            project: Annotated[str, Field(pattern=PROJECT_PATTERN)],
            ctx: Context,
            provider: ProviderSelector = "all",
        ) -> QuotaStatusReport:
            """Read-only quota lookup for active local CLI accounts (codex, antigravity, hermes).
            Returns provider rate-limit windows, remaining quota, reset times/states, Antigravity model
            pools, and lookup timestamp; scope is the active local CLI login, not necessarily a job's
            account. Pair naturally with get_orca_job to inspect job progress alongside provider quota."""
            if ctx.request_context.params is not None:
                arguments = ctx.request_context.params.get("arguments") or {}
                if set(arguments) - {"project", "provider"}:
                    raise ToolError("Unsupported arguments for quota lookup.")
            if project != configured_project:
                raise ToolError("Unknown project.")
            return await self.lookup(project, provider)

        configured_project = project
