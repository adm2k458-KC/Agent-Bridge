"""Orca-backed project base, list, explicit create, safe adopt, relocation check, and default selection.

Checklist Item 2 contract:
- Uses Orca's supported local CLI interfaces (`repo list`, `repo add` / `--kind folder`, `repo show`,
  `project list`, `project setups`, `project setup-existing-folder`, `worktree ps`, `worktree show`,
  `worktree create`, `worktree rm`) with `--environment local --json`.
- Persists user-selected `projects_base` and global `default_project` (with canonical Orca project,
  repo, setup, and workspace identifiers) in a validated local JSON file (`projects-config.json`).
- Creates a missing writable `projects_base` only on explicit initial base selection (`set_projects_base`);
  subsequent `create_project` calls fail closed if `projects_base` is unset or has disappeared.
- Safely distinguishes:
  1. Explicitly creating a brand-new Git repository under `projects_base` (`git init -b <branch>`,
     `git commit --allow-empty`, verify 40-hex `HEAD` BEFORE `orca repo add`, zero `git add`, zero
     per-agent directories, non-recursive manifest-verified rollback of only newly created files if
     pre-registration or confirmed-unregistered Orca registration fails without unrelated files added,
     and conservative preservation of directory, `HEAD`, and files with actionable recovery whenever
     registration or recheck outcome is applied-with-reply-failure, failed, malformed, incomplete, or
     otherwise uncertain).
  2. Adopting an existing Git repository (`--kind git` default, preserving existing `HEAD`, branch,
     and uncommitted/tracked files with zero modifications or commits, reusing existing Orca registry entry).
  3. Adopting an existing non-Git folder (`orca repo add --kind folder`, preventing parent `.git` walk-up,
     preserving all existing files with zero `.git` initialization, reusing existing Orca registry entry).
  4. Detecting disappeared registered projects (missing directory, missing `.git` for Git repos, or missing
     live Orca workspace) and prompting relocation rather than recreating or modifying paths.
- Enables safe global `default_project` switching once Checklist Items 3 & 4 (Routing + per-order workspace
  pinning) are active (`ROUTING_PROJECT_SWITCHING_ACCEPTED = True`), while retaining an explicit
  `routing_accepted=False` guard mode for gated callers/tests.
"""

from __future__ import annotations

import argparse
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import tempfile
from typing import Any, Callable, Literal, Mapping, Sequence

_RUNTIME_ROOT = Path(__file__).resolve().parent


def _load_sibling_module(module_name: str):
    existing = sys.modules.get(module_name)
    existing_file = getattr(existing, "__file__", None) if existing is not None else None
    if existing is not None and existing_file and Path(existing_file).resolve().parent == _RUNTIME_ROOT:
        return existing
    candidate = _RUNTIME_ROOT / f"{module_name}.py"
    if not candidate.is_file():
        raise ModuleNotFoundError(f"No module named '{module_name}' in '{_RUNTIME_ROOT}'", name=module_name)
    spec = importlib.util.spec_from_file_location(module_name, candidate)
    if spec is None or spec.loader is None:
        raise ModuleNotFoundError(f"Could not load '{module_name}'", name=module_name)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return mod


def _load_result_receipt_helpers():
    return _load_sibling_module("result_receipt")


_receipt_mod = _load_result_receipt_helpers()
PROJECT_PATTERN: str = _receipt_mod.PROJECT_PATTERN
unique_object = _receipt_mod.unique_object

# Gate: Checklist Items 3 & 4 (Routing + per-order workspace pinning) are implemented.
ROUTING_PROJECT_SWITCHING_ACCEPTED: bool = True

PROJECTS_CONFIG_SCHEMA_VERSION = 1
MAX_PROJECTS_CONFIG_BYTES = 32768
MAX_PROJECT_NAME_LENGTH = 64
MAX_NEW_REPO_PATH_LENGTH = 200
DEFAULT_INITIAL_BRANCH = "main"
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
GIT_VERSION_RE = re.compile(r"^git version \d+\.\d+", re.IGNORECASE)
_VERIFIED_GIT_EXE_CACHE: dict[tuple[str, int, int], str] = {}
BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")
WIN_INVALID_CHARS = frozenset('<>:"/\\|?*')
WIN_RESERVED_DEVICE_RE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|COM[0-9\u00b9\u00b2\u00b3]|LPT[0-9\u00b9\u00b2\u00b3])(?:\..*)?$",
    re.IGNORECASE,
)
PER_AGENT_DIR_NAMES = frozenset({"antigravity", "codex", "hermes"})

SCRUBBED_ORCA_ENV_KEYS = frozenset({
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

SCRUBBED_GIT_ENV_KEYS = frozenset({
    "ORCA_MCP_BEARER_TOKEN",
    "PYTHONPATH",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
})

ProjectKind = Literal["git", "folder"]
ExpectedKind = Literal["auto", "git", "folder"]
AvailabilityState = Literal["available", "disappeared", "tool_unavailable"]


class ProjectOperationError(ValueError):
    """Structured error for project base, create, adopt, list, relocation, and gating operations."""

    code: str = "project_operation_error"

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


class ProjectsConfigError(ProjectOperationError):
    code = "invalid_projects_config"


class ProjectsBaseNotConfiguredError(ProjectOperationError):
    code = "projects_base_not_configured"


class ProjectsBaseMissingError(ProjectOperationError):
    code = "projects_base_missing"


class InvalidProjectPathError(ProjectOperationError):
    code = "invalid_project_path"


class InvalidProjectNameError(ProjectOperationError):
    code = "invalid_project_name"


class ProjectConflictError(ProjectOperationError):
    code = "project_conflict"


class ExistingProjectNotModifiedError(ProjectConflictError):
    code = "existing_project_refused_for_create"


class ProjectKindMismatchError(ProjectOperationError):
    code = "project_kind_mismatch"


class DisappearedProjectError(ProjectOperationError):
    code = "project_disappeared_relocate_required"


class GitInitializationError(ProjectOperationError):
    code = "git_initialization_failed"


class GitUnavailableError(GitInitializationError):
    code = "git_unavailable"


ORCA_GIT_ACTION = (
    "Make Git available on Orca's PATH (Git guidance > Add to user PATH for per-user MinGit). "
    "Fully quit Orca and reopen it from the desktop. Check for an existing worktree before retrying."
)


def orca_missing_git(args, message):
    return args[:2] == ("worktree", "create") and bool(
        re.search(r"(?:^|[\\/\s])git(?:\.exe)?\s+ENOENT\b", str(message), re.IGNORECASE)
    )


class OrcaRegistryError(ProjectOperationError):
    code = "orca_registry_error"


class AmbiguousProjectRegistrationError(ProjectOperationError):
    code = "ambiguous_project_registration"


class ProjectSwitchingGatedError(ProjectOperationError):
    code = "project_switching_gated_until_routing"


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


@dataclass(frozen=True)
class _CreatedRepoManifest:
    root: Path
    verified_head: str
    files: dict[str, tuple[int, str]]
    dirs: frozenset[str]


@dataclass(frozen=True)
class _RollbackOutcome:
    performed: bool
    reason: str
    unexpected_entries: tuple[str, ...] = ()
    modified_entries: tuple[str, ...] = ()


@dataclass(frozen=True)
class _RepoRecheckResult:
    status: Literal["registered", "confirmed_unregistered", "unknown"]
    reason: str
    matched_repo: dict[str, Any] | None = None
    recheck_error: dict[str, Any] | None = None
    details: dict[str, Any] | None = None


def _sha256_file_size(path: Path) -> tuple[int, str]:
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            size += len(chunk)
            hasher.update(chunk)
    return size, hasher.hexdigest()


def _scan_created_tree(root: Path) -> tuple[dict[str, tuple[int, str]], set[str], list[str]]:
    """Scan `root` without following symlinks or Windows junctions/reparse points."""
    files: dict[str, tuple[int, str]] = {}
    dirs: set[str] = set()
    reparse_entries: list[str] = []

    def _walk(current: Path, rel_prefix: str) -> None:
        with os.scandir(current) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            entry_path = Path(entry.path)
            if _is_reparse_entry(entry_path):
                reparse_entries.append(rel)
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError:
                reparse_entries.append(rel)
                continue
            if is_dir:
                dirs.add(rel)
                _walk(entry_path, rel)
            elif is_file:
                files[rel] = _sha256_file_size(entry_path)
            else:
                reparse_entries.append(rel)

    _walk(root, "")
    return files, dirs, reparse_entries


def _capture_created_repo_manifest(project_dir: Path, verified_head: str) -> _CreatedRepoManifest:
    """Record the exact files and directories created by `git init` + initial empty commit inside `project_dir`."""
    files, dirs, reparse_entries = _scan_created_tree(project_dir)
    if reparse_entries:
        raise GitInitializationError(
            f"Unexpected symlink or reparse entry appeared inside '{project_dir}' before Orca registration.",
            details={"path": str(project_dir), "reparse_entries": sorted(reparse_entries)},
        )
    outside = [
        rel for rel in sorted(files.keys()) if not rel.startswith(".git/")
    ] + [
        rel + "/" for rel in sorted(dirs) if rel != ".git" and not rel.startswith(".git/")
    ]
    if outside:
        raise GitInitializationError(
            f"Unexpected files or directories appeared inside '{project_dir}' before Orca registration; preserving intact.",
            details={"path": str(project_dir), "unexpected_entries": outside},
        )
    if ".git" not in dirs:
        raise GitInitializationError(
            f"Expected '.git' directory is missing inside '{project_dir}' before Orca registration.",
            details={"path": str(project_dir)},
        )
    return _CreatedRepoManifest(
        root=project_dir,
        verified_head=verified_head,
        files=files,
        dirs=frozenset(dirs),
    )


def _unlink_verified_file(file_path: Path) -> None:
    if _is_reparse_entry(file_path):
        raise OSError(f"Refusing to unlink reparse entry: {file_path}")
    try:
        os.unlink(file_path)
    except PermissionError:
        os.chmod(file_path, stat.S_IWRITE)
        os.unlink(file_path)


def _safe_rollback_created_project(
    project_dir: Path,
    manifest: _CreatedRepoManifest | None = None,
) -> _RollbackOutcome:
    """Safely roll back a newly created project directory without recursively removing unrelated or modified files.

    Never invokes `shutil.rmtree`. Removes only exact verified files created by `create_project` and empty
    directories bottom-up via `os.rmdir`, aborting without deletion if any unrelated entry, reparse point,
    or post-creation modification is detected.
    """
    if not project_dir.exists() and not _is_reparse_entry(project_dir):
        return _RollbackOutcome(performed=True, reason="already_absent")
    if _is_reparse_entry(project_dir) or not project_dir.is_dir():
        return _RollbackOutcome(performed=False, reason="target_not_safe_directory")
    try:
        files, dirs, reparse_entries = _scan_created_tree(project_dir)
    except OSError as error:
        return _RollbackOutcome(performed=False, reason=f"scan_failed_{type(error).__name__}")

    if reparse_entries:
        return _RollbackOutcome(
            performed=False,
            reason="reparse_point_detected",
            unexpected_entries=tuple(sorted(reparse_entries)),
        )

    if manifest is not None:
        unexpected: list[str] = []
        modified: list[str] = []
        for rel_dir in sorted(dirs):
            if rel_dir not in manifest.dirs:
                unexpected.append(rel_dir + "/")
        for rel_file, meta in sorted(files.items()):
            if rel_file not in manifest.files:
                unexpected.append(rel_file)
            elif meta != manifest.files[rel_file]:
                modified.append(rel_file)
        for rel_file in sorted(manifest.files.keys()):
            if rel_file not in files:
                modified.append(rel_file)
        for rel_dir in sorted(manifest.dirs):
            if rel_dir not in dirs:
                modified.append(rel_dir + "/")
        if unexpected or modified:
            return _RollbackOutcome(
                performed=False,
                reason="unrelated_or_modified_entries_detected",
                unexpected_entries=tuple(unexpected),
                modified_entries=tuple(modified),
            )
        files_to_remove = sorted(manifest.files.keys())
        dirs_to_remove = sorted(manifest.dirs, key=lambda p: (p.count("/"), len(p)), reverse=True)
    else:
        outside = [
            rel for rel in sorted(files.keys()) if not rel.startswith(".git/")
        ] + [
            rel + "/" for rel in sorted(dirs) if rel != ".git" and not rel.startswith(".git/")
        ]
        if outside:
            return _RollbackOutcome(
                performed=False,
                reason="unrelated_entries_detected",
                unexpected_entries=tuple(outside),
            )
        files_to_remove = sorted(files.keys())
        dirs_to_remove = sorted(dirs, key=lambda p: (p.count("/"), len(p)), reverse=True)

    try:
        for rel_file in files_to_remove:
            _unlink_verified_file(project_dir / Path(*rel_file.split("/")))
        for rel_dir in dirs_to_remove:
            dir_path = project_dir / Path(*rel_dir.split("/"))
            if _is_reparse_entry(dir_path):
                return _RollbackOutcome(
                    performed=False,
                    reason="reparse_point_detected_during_rollback",
                    unexpected_entries=(rel_dir,),
                )
            os.rmdir(dir_path)
        if _is_reparse_entry(project_dir):
            return _RollbackOutcome(performed=False, reason="reparse_point_detected_during_rollback")
        os.rmdir(project_dir)
    except OSError as error:
        return _RollbackOutcome(performed=False, reason=f"rollback_interrupted_{type(error).__name__}")

    return _RollbackOutcome(performed=True, reason="rolled_back_created_files_only")


def _normalize_raw_windows_path_string(raw: str | Path) -> str:
    text = str(raw).strip() if isinstance(raw, Path) else (raw.strip() if isinstance(raw, str) else "")
    if not text or "\x00" in text:
        raise InvalidProjectPathError("Provide a non-empty local Windows directory path.")
    if text.startswith(("\\\\", "//")):
        raise InvalidProjectPathError("UNC, device, and extended-length network paths are not supported.")
    return text.replace("/", "\\")


def validate_windows_local_path(
    raw: str | Path,
    *,
    role: str = "project",
    missing_is_base_error: bool = False,
) -> Path:
    """Validate an absolute Windows drive-rooted local path and reject any symlink/junction segment."""
    normalized = _normalize_raw_windows_path_string(raw)
    candidate = Path(normalized)
    if not candidate.is_absolute() or not candidate.drive or candidate.drive.startswith("\\\\") or candidate.root != "\\":
        raise InvalidProjectPathError(
            f"{role.capitalize()} path must be a drive-rooted absolute local Windows path (for example 'D:\\Projects')."
        )
    # Reject ':' anywhere after drive specifier (NTFS alternate data streams).
    for part in candidate.parts[1:]:
        if ":" in part or part in {".", ".."} or any(ord(ch) < 32 or ord(ch) == 127 for ch in part):
            raise InvalidProjectPathError(f"{role.capitalize()} path contains unsupported or relative segments: {raw}")

    drive_root = Path(candidate.anchor)
    if not drive_root.exists():
        if missing_is_base_error:
            raise ProjectsBaseMissingError(
                f"Projects base drive '{candidate.drive}\\' is unavailable; choose a mounted writable local drive.",
                details={"path": str(candidate)},
            )
        raise InvalidProjectPathError(f"Drive '{candidate.drive}\\' does not exist: {candidate}")

    reparse = _path_reparse_segment(candidate)
    if reparse is not None:
        raise InvalidProjectPathError(
            f"{role.capitalize()} path traverses a symlink or reparse point ({reparse}); use real physical paths.",
            details={"path": str(candidate), "reparse_segment": str(reparse)},
        )

    resolved = candidate.resolve(strict=False)
    if resolved == Path(resolved.anchor):
        raise InvalidProjectPathError(f"{role.capitalize()} path cannot be a bare drive root ({resolved}).")

    reparse_resolved = _path_reparse_segment(resolved)
    if reparse_resolved is not None:
        raise InvalidProjectPathError(
            f"{role.capitalize()} path resolves through a symlink or reparse point ({reparse_resolved}).",
            details={"path": str(resolved), "reparse_segment": str(reparse_resolved)},
        )
    return resolved


def canonical_windows_path_key(raw: str | Path) -> str:
    """Normalize Orca POSIX-slash or Windows backslash local paths to a canonical case-folded key."""
    text = str(raw).strip()
    if not text:
        return ""
    candidate = Path(text.replace("/", "\\"))
    with suppress(OSError):
        if candidate.is_absolute() and not candidate.drive.startswith("\\\\"):
            candidate = candidate.resolve(strict=False)
    rendered = str(candidate)
    if len(rendered) > 3:
        rendered = rendered.rstrip("\\/")
    return os.path.normcase(rendered)


def _protected_roots(*, runtime_root: Path, config_path: Path | None = None, env: dict[str, str] | None = None) -> tuple[Path, ...]:
    environ = env if env is not None else os.environ
    blocked: list[Path] = []
    for name in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "TEMP", "TMP"):
        val = environ.get(name, "").strip()
        if not val:
            continue
        p = Path(val)
        if p.is_absolute() and not p.drive.startswith("\\\\"):
            with suppress(OSError):
                blocked.append(p.resolve(strict=False))
    with suppress(OSError):
        sys_tmp = Path(tempfile.gettempdir())
        if sys_tmp.is_absolute() and not sys_tmp.drive.startswith("\\\\"):
            blocked.append(sys_tmp.resolve(strict=False))
    # Never allow live operational state directories to be used as projects or projects_base.
    blocked.append((runtime_root / ".state" / "fixed-text").resolve(strict=False))
    blocked.append((runtime_root / ".state" / "browser-delivery").resolve(strict=False))
    if config_path is not None:
        blocked.append(config_path.resolve(strict=False).parent)
    return tuple(blocked)


def _ensure_safe_project_location(
    target: Path,
    *,
    role: str,
    runtime_root: Path,
    config_path: Path | None = None,
    state_root: Path | None = None,
    env: dict[str, str] | None = None,
) -> None:
    environ = env if env is not None else os.environ
    for name in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        val = environ.get(name, "").strip()
        if not val:
            continue
        sys_dir = Path(val)
        if sys_dir.is_absolute() and not sys_dir.drive.startswith("\\\\"):
            resolved_sys = sys_dir.resolve(strict=False)
            if target == resolved_sys or target.is_relative_to(resolved_sys):
                raise InvalidProjectPathError(
                    f"{role.capitalize()} path '{target}' cannot be inside protected system directory '{resolved_sys}'."
                )

    for temp_name in ("TEMP", "TMP"):
        val = environ.get(temp_name, "").strip()
        if val:
            tp = Path(val)
            if tp.is_absolute() and not tp.drive.startswith("\\\\"):
                resolved_tp = tp.resolve(strict=False)
                if target == resolved_tp:
                    raise InvalidProjectPathError(
                        f"{role.capitalize()} path '{target}' cannot be the temporary root '{resolved_tp}'."
                    )

    protected_state_dirs = [
        (runtime_root / ".state" / "fixed-text").resolve(strict=False),
        (runtime_root / ".state" / "browser-delivery").resolve(strict=False),
    ]
    if state_root is not None:
        resolved_state = Path(state_root).resolve(strict=False)
        protected_state_dirs.extend([
            resolved_state,
            (resolved_state / "fixed-text").resolve(strict=False),
            (resolved_state / "browser-delivery").resolve(strict=False),
        ])
    for state_dir in protected_state_dirs:
        if target == state_dir or target.is_relative_to(state_dir) or state_dir.is_relative_to(target):
            raise InvalidProjectPathError(
                f"{role.capitalize()} path '{target}' overlaps Agent Bridge operational state directory '{state_dir}'."
            )
    if config_path is not None:
        cfg_file = config_path.resolve(strict=False)
        if target == cfg_file or cfg_file.is_relative_to(target) and target == cfg_file.parent:
            raise InvalidProjectPathError(
                f"{role.capitalize()} path '{target}' overlaps projects configuration directory '{cfg_file.parent}'."
            )


def _probe_directory_writable(directory: Path, *, role: str) -> None:
    """Verify real Windows NTFS write permission without modifying any existing files or subdirectories."""
    probe = directory / f".agentbridge-write-probe-{secrets.token_hex(8)}"
    try:
        fd = os.open(str(probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    except OSError as error:
        raise InvalidProjectPathError(
            f"{role.capitalize()} directory is not writable ({type(error).__name__}): {directory}",
            details={"path": str(directory)},
        ) from error
    finally:
        with suppress(OSError):
            probe.unlink()


def default_projects_base_candidate(*, env: dict[str, str] | None = None) -> Path:
    """Return the per-user default projects base candidate (`%USERPROFILE%\\Projects`) without creating it."""
    environ = env if env is not None else os.environ
    user_profile = environ.get("USERPROFILE", "").strip()
    if not user_profile:
        raise ProjectsBaseNotConfiguredError(
            "USERPROFILE is not set; pass an explicit local Windows projects base directory."
        )
    profile_path = validate_windows_local_path(user_profile, role="user profile")
    return profile_path / "Projects"


def validate_project_name(name: object) -> str:
    """Validate a single Windows-safe project folder name for explicit new repository creation."""
    if not isinstance(name, str):
        raise InvalidProjectNameError("Project name must be a string.")
    if not name or not name.strip():
        raise InvalidProjectNameError("Project name cannot be empty or whitespace.")
    if name != name.strip():
        raise InvalidProjectNameError("Project name cannot have leading or trailing whitespace.")
    if len(name) > MAX_PROJECT_NAME_LENGTH:
        raise InvalidProjectNameError(f"Project name cannot exceed {MAX_PROJECT_NAME_LENGTH} characters.")
    if name in {".", ".."} or name.endswith("."):
        raise InvalidProjectNameError("Project name cannot be '.', '..', or end with a trailing dot on Windows.")
    if name.lower() == ".git":
        raise InvalidProjectNameError("Project name cannot be '.git'.")
    for ch in name:
        if ord(ch) < 32 or ord(ch) == 127 or ch in WIN_INVALID_CHARS:
            raise InvalidProjectNameError(
                f"Project name '{name}' contains path separator, control, or Windows-invalid characters."
            )
    if WIN_RESERVED_DEVICE_RE.fullmatch(name):
        raise InvalidProjectNameError(f"Project name '{name}' is a reserved Windows device name.")
    if name.lower() in PER_AGENT_DIR_NAMES:
        raise InvalidProjectNameError(
            f"Project name '{name}' is reserved; projects use one shared workspace across all agents (no per-agent project directories)."
        )
    return name


def validate_branch_name(branch: object) -> str:
    if not isinstance(branch, str) or not branch:
        raise InvalidProjectNameError("Initial branch name must be a non-empty string.")
    if (
        not BRANCH_NAME_RE.fullmatch(branch)
        or ".." in branch
        or "//" in branch
        or branch.startswith(("/", "."))
        or branch.endswith(("/", ".", ".lock"))
        or branch.upper() == "HEAD"
    ):
        raise InvalidProjectNameError(f"Invalid Git branch name: {branch!r}")
    return branch


def derive_mcp_project_slug(display_name: str, fallback_id: str = "project") -> str:
    """Derive a deterministic 1–64 char `PROJECT_PATTERN`-compatible slug from an Orca displayName."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", display_name.strip()).strip("-_")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"p-{cleaned}" if cleaned else fallback_id
    slug = cleaned[:64]
    if not re.fullmatch(PROJECT_PATTERN, slug):
        return "orca-project"
    return slug


@dataclass(frozen=True)
class LocalDirectoryInspection:
    path: Path
    state: Literal["missing", "not_a_directory", "existing_git", "existing_non_git"]
    git_head: str | None = None
    unborn_head: bool = False
    branch: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "state": self.state,
            "git_head": self.git_head,
            "unborn_head": self.unborn_head,
            "branch": self.branch,
        }


@dataclass(frozen=True)
class DefaultProjectRecord:
    project_id: str
    repo_id: str
    setup_id: str | None
    workspace_id: str
    workspace_identity_key: str | None
    workspace_selector: str
    display_name: str
    mcp_project_slug: str
    path: str
    kind: ProjectKind
    selected_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "repo_id": self.repo_id,
            "setup_id": self.setup_id,
            "workspace_id": self.workspace_id,
            "workspace_identity_key": self.workspace_identity_key,
            "workspace_selector": self.workspace_selector,
            "display_name": self.display_name,
            "mcp_project_slug": self.mcp_project_slug,
            "path": self.path,
            "kind": self.kind,
            "selected_at": self.selected_at,
        }

    @classmethod
    def from_dict(cls, data: object) -> DefaultProjectRecord:
        if not isinstance(data, dict):
            raise ProjectsConfigError("default_project must be an object.")
        allowed = {
            "project_id",
            "repo_id",
            "setup_id",
            "workspace_id",
            "workspace_identity_key",
            "workspace_selector",
            "display_name",
            "mcp_project_slug",
            "path",
            "kind",
            "selected_at",
        }
        required = {
            "project_id",
            "repo_id",
            "workspace_id",
            "workspace_selector",
            "display_name",
            "mcp_project_slug",
            "path",
            "kind",
            "selected_at",
        }
        if not required <= data.keys() <= allowed:
            raise ProjectsConfigError("default_project has missing or unexpected fields.")
        for key in required:
            val = data[key]
            if not isinstance(val, str) or not val.strip() or "\x00" in val:
                raise ProjectsConfigError(f"default_project.{key} must be a non-empty string.")
        for opt_key in ("setup_id", "workspace_identity_key"):
            opt_val = data.get(opt_key)
            if opt_val is not None and (not isinstance(opt_val, str) or not opt_val.strip() or "\x00" in opt_val):
                raise ProjectsConfigError(f"default_project.{opt_key} must be null or a non-empty string.")
        if data["kind"] not in ("git", "folder"):
            raise ProjectsConfigError("default_project.kind must be 'git' or 'folder'.")
        if not re.fullmatch(PROJECT_PATTERN, data["mcp_project_slug"]):
            raise ProjectsConfigError("default_project.mcp_project_slug is invalid.")
        # Validate path syntax & non-reparse (without requiring path to currently exist so disappeared default is detectable!).
        normalized_path = _normalize_raw_windows_path_string(data["path"])
        p = Path(normalized_path)
        if not p.is_absolute() or not p.drive or p.drive.startswith("\\\\") or p.root != "\\":
            raise ProjectsConfigError("default_project.path must be a drive-rooted absolute local Windows path.")
        if Path(p.anchor).exists():
            reparse = _path_reparse_segment(p)
            if reparse is not None:
                raise ProjectsConfigError(
                    f"default_project.path traverses a symlink or reparse point ({reparse})."
                )
        return cls(
            project_id=data["project_id"],
            repo_id=data["repo_id"],
            setup_id=data.get("setup_id"),
            workspace_id=data["workspace_id"],
            workspace_identity_key=data.get("workspace_identity_key"),
            workspace_selector=data["workspace_selector"],
            display_name=data["display_name"],
            mcp_project_slug=data["mcp_project_slug"],
            path=str(p),
            kind=data["kind"],
            selected_at=data["selected_at"],
        )


@dataclass(frozen=True)
class ProjectsConfig:
    schema_version: int = PROJECTS_CONFIG_SCHEMA_VERSION
    projects_base: str | None = None
    default_project: DefaultProjectRecord | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "projects_base": self.projects_base,
            "default_project": self.default_project.to_dict() if self.default_project is not None else None,
            "updated_at": self.updated_at,
        }


def validate_projects_config_path_readonly(
    config_path: Path,
    *,
    root: Path | None = None,
    allowed_roots: Sequence[Path] | None = None,
) -> Path:
    """Validate `projects-config.json` path (non-reparse, optional root containment) before reading."""
    base_for_relative = (
        Path(allowed_roots[0])
        if allowed_roots
        else (root or _RUNTIME_ROOT)
    )
    candidate = config_path if config_path.is_absolute() else base_for_relative / config_path
    if not candidate.is_absolute() or not candidate.drive or candidate.drive.startswith("\\\\") or candidate.root != "\\":
        raise ProjectsConfigError("Projects configuration path must be an absolute local Windows file path.")
    reparse = _path_reparse_segment(candidate)
    if reparse is not None:
        raise ProjectsConfigError(
            f"Projects configuration path traverses a symlink or reparse point ({reparse})."
        )
    resolved = candidate.resolve(strict=False)
    if allowed_roots is not None:
        resolved_allowed = [Path(r).resolve(strict=False) for r in allowed_roots]
        if not any(resolved.is_relative_to(r) for r in resolved_allowed):
            raise ProjectsConfigError(
                "Use a local projects configuration file inside the configured state directory or runtime directory."
            )
    elif root is not None:
        resolved_root = root.resolve(strict=False)
        if not resolved.is_relative_to(resolved_root):
            raise ProjectsConfigError("Use a local projects configuration file inside the runtime directory.")
    if _is_reparse_entry(resolved):
        raise ProjectsConfigError("Projects configuration file cannot be a symlink or reparse point.")
    return resolved


def load_projects_config_readonly(
    config_path: Path,
    *,
    root: Path | None = None,
    allowed_roots: Sequence[Path] | None = None,
    must_exist: bool = False,
) -> ProjectsConfig:
    """Read and strictly validate `projects-config.json` with zero filesystem mutations."""
    resolved = validate_projects_config_path_readonly(config_path, root=root, allowed_roots=allowed_roots)
    if not resolved.exists():
        if must_exist:
            raise ProjectsConfigError(f"Projects configuration file does not exist: {resolved.name}")
        return ProjectsConfig()
    if not resolved.is_file():
        raise ProjectsConfigError(f"Projects configuration path is not a regular file: {resolved.name}")
    try:
        with resolved.open("rb") as handle:
            raw = handle.read(MAX_PROJECTS_CONFIG_BYTES + 1)
    except OSError as error:
        raise ProjectsConfigError(f"Projects configuration file could not be read ({type(error).__name__}).") from error
    if not raw or len(raw) > MAX_PROJECTS_CONFIG_BYTES:
        raise ProjectsConfigError("Projects configuration file is empty or exceeds 32 KiB.")
    try:
        decoded = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ProjectsConfigError(f"Projects configuration JSON is malformed: {error}") from error
    if not isinstance(decoded, dict):
        raise ProjectsConfigError("Projects configuration root must be a JSON object.")
    allowed_keys = {"schema_version", "projects_base", "default_project", "updated_at"}
    if "schema_version" not in decoded or not set(decoded.keys()) <= allowed_keys:
        raise ProjectsConfigError("Projects configuration has missing or unexpected top-level fields.")
    if decoded["schema_version"] != PROJECTS_CONFIG_SCHEMA_VERSION or isinstance(decoded["schema_version"], bool):
        raise ProjectsConfigError("Unsupported projects configuration schema_version.")

    base_raw = decoded.get("projects_base")
    base_str: str | None = None
    if base_raw is not None:
        if not isinstance(base_raw, str) or not base_raw.strip():
            raise ProjectsConfigError("projects_base must be null or a non-empty Windows path string.")
        norm_base = _normalize_raw_windows_path_string(base_raw)
        bp = Path(norm_base)
        if not bp.is_absolute() or not bp.drive or bp.drive.startswith("\\\\") or bp.root != "\\":
            raise ProjectsConfigError("projects_base must be a drive-rooted absolute local Windows path.")
        if bp == Path(bp.anchor):
            raise ProjectsConfigError("projects_base cannot be a bare drive root.")
        if Path(bp.anchor).exists():
            rep = _path_reparse_segment(bp)
            if rep is not None:
                raise ProjectsConfigError(f"projects_base traverses a symlink or reparse point ({rep}).")
        base_str = str(bp)

    default_raw = decoded.get("default_project")
    default_rec = DefaultProjectRecord.from_dict(default_raw) if default_raw is not None else None

    updated_at = decoded.get("updated_at")
    if updated_at is not None and (not isinstance(updated_at, str) or not updated_at.strip()):
        raise ProjectsConfigError("updated_at must be null or an ISO-8601 timestamp string.")

    return ProjectsConfig(
        schema_version=PROJECTS_CONFIG_SCHEMA_VERSION,
        projects_base=base_str,
        default_project=default_rec,
        updated_at=updated_at,
    )


def _save_projects_config_atomic(
    config_path: Path,
    config: ProjectsConfig,
    *,
    root: Path | None = None,
    allowed_roots: Sequence[Path] | None = None,
) -> None:
    resolved = validate_projects_config_path_readonly(config_path, root=root, allowed_roots=allowed_roots)
    parent = resolved.parent
    reparse_parent = _path_reparse_segment(parent)
    if reparse_parent is not None:
        raise ProjectsConfigError(
            f"Projects configuration directory traverses a symlink or reparse point ({reparse_parent})."
        )
    parent.mkdir(parents=True, exist_ok=True)
    stamped = ProjectsConfig(
        schema_version=PROJECTS_CONFIG_SCHEMA_VERSION,
        projects_base=config.projects_base,
        default_project=config.default_project,
        updated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    encoded = (json.dumps(stamped.to_dict(), indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp_path = parent / f".projects-config-{secrets.token_hex(8)}.tmp"
    try:
        with tmp_path.open("wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, resolved)
    finally:
        with suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()


def _env_get_ci(environ: Mapping[str, str], name: str) -> str:
    """Case-insensitive environment variable lookup (Windows dicts may use 'Path' or 'PATH')."""
    if name in environ:
        val = environ[name]
        return val if isinstance(val, str) else ""
    target = name.upper()
    for key, val in environ.items():
        if isinstance(key, str) and key.upper() == target:
            return val if isinstance(val, str) else ""
    return ""


def _env_has_ci(environ: Mapping[str, str], name: str) -> bool:
    if name in environ:
        return True
    target = name.upper()
    return any(isinstance(key, str) and key.upper() == target for key in environ)


def _has_pe_mz_header(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(2) == b"MZ"
    except OSError:
        return False


def _git_unavailable_action(reason: str) -> str:
    if reason == "git_timeout":
        return (
            "Git CLI timed out while inspecting repository metadata. Verify local Git responsiveness "
            "(for example antivirus or disk locks) and retry or restart Agent Bridge. "
            "Do not relocate or re-register existing Git projects."
        )
    if reason == "git_unlaunchable":
        return (
            "Git CLI could not be launched cleanly. Repair or reinstall Git for Windows, then refresh or "
            "restart Agent Bridge so it picks up a working git.exe. Do not relocate or re-register existing Git projects."
        )
    if reason in {"git_override_invalid", "git_override_reparse_rejected"}:
        return (
            "Fix or unset the explicit Git override (BRIDGE_GIT_EXE or git_executable) so it points to a real, "
            "non-reparse local git.exe, then retry or restart Agent Bridge. Do not relocate existing Git projects."
        )
    return (
        "Install Git for Windows (or ensure Git's 'cmd' directory is on PATH), then refresh or restart "
        "Agent Bridge so it inherits the updated PATH. Do not relocate or re-register existing Git projects."
    )


def _build_git_unavailable_prompt(display_name: str, project_id: str, reason: str, detail: str) -> str:
    action = _git_unavailable_action(reason)
    return (
        f"Registered Git project '{display_name}' ({project_id}) is present on disk, "
        f"but Git CLI could not verify it ({reason}: {detail}). "
        f"The project did not disappear; do not relocate it. {action}"
    )


def _git_discovery_excluded_roots(
    *,
    cwd: Path | None = None,
    runtime_root: Path | None = None,
    excluded_roots: Sequence[Path] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    environ = env if env is not None else os.environ
    protected_parents: set[Path] = set()
    for var in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData", "LOCALAPPDATA", "APPDATA", "USERPROFILE"):
        raw = _env_get_ci(environ, var).strip()
        if not raw:
            continue
        p = Path(raw)
        if p.is_absolute() and not p.drive.startswith("\\\\"):
            with suppress(OSError):
                protected_parents.add(p.resolve(strict=False))

    always_excluded: list[Path] = []
    always_seen: set[str] = set()
    if cwd is not None and cwd.is_absolute() and not cwd.drive.startswith("\\\\"):
        with suppress(OSError):
            rcwd = cwd.resolve(strict=False)
            if rcwd != Path(rcwd.anchor):
                always_seen.add(os.path.normcase(str(rcwd)))
                always_excluded.append(rcwd)

    conditional: list[Path] = []
    cond_seen: set[str] = set()

    def _add_conditional(p: Path | None) -> None:
        if p is None or not p.is_absolute() or p.drive.startswith("\\\\"):
            return
        with suppress(OSError):
            rp = p.resolve(strict=False)
            if rp == Path(rp.anchor):
                return
            if any(rp == prot or prot.is_relative_to(rp) for prot in protected_parents):
                return
            key = os.path.normcase(str(rp))
            if key not in cond_seen and key not in always_seen:
                cond_seen.add(key)
                conditional.append(rp)

    for tmp_var in ("TEMP", "TMP"):
        raw_tmp = _env_get_ci(environ, tmp_var).strip()
        if raw_tmp:
            _add_conditional(Path(raw_tmp))
    if runtime_root is not None:
        _add_conditional(runtime_root)
    if excluded_roots is not None:
        for extra in excluded_roots:
            _add_conditional(Path(extra))

    return tuple(always_excluded), tuple(conditional)


def _is_under_any_root(path: Path, roots: Sequence[Path]) -> bool:
    for root in roots:
        if path == root or path.is_relative_to(root):
            return True
    return False


def _git_clean_env(ceiling_dir: Path, *, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = base_env if base_env is not None else os.environ
    env = {k: v for k, v in source.items() if k not in SCRUBBED_GIT_ENV_KEYS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_CEILING_DIRECTORIES"] = str(ceiling_dir)
    env["LC_ALL"] = "C.UTF-8"
    return env


def _verify_conventional_git_binary(
    resolved: Path,
    *,
    base_env: Mapping[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str, str]:
    """Verify a conventional Windows Git executable is a valid PE binary answering `git --version`."""
    if not _has_pe_mz_header(resolved):
        return False, "git_unlaunchable", f"Candidate Git binary is not a valid Windows PE executable: {resolved}"
    try:
        st = resolved.stat()
    except OSError as error:
        return False, "git_unlaunchable", f"Could not stat candidate Git executable ({type(error).__name__}): {resolved}"

    cache_key = (os.path.normcase(str(resolved)), st.st_mtime_ns, st.st_size)
    cached = _VERIFIED_GIT_EXE_CACHE.get(cache_key)
    if cached is not None:
        return True, "verified", cached

    probe_env = _git_clean_env(resolved.parent, base_env=base_env)
    try:
        proc = subprocess.run(
            [str(resolved), "--version"],
            cwd=str(resolved.parent),
            env=probe_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        return False, "git_not_found", f"Candidate Git executable disappeared: {resolved}"
    except subprocess.TimeoutExpired:
        return False, "git_timeout", f"Git version probe timed out after {timeout}s: {resolved}"
    except OSError as error:
        return False, "git_unlaunchable", f"Candidate Git executable could not be launched ({type(error).__name__}): {resolved}"

    if proc.returncode != 0:
        return False, "git_unlaunchable", f"Candidate Git executable exited with code {proc.returncode} on --version: {resolved}"
    first_line = next((line.strip() for line in proc.stdout.splitlines() if line.strip()), "")
    if not GIT_VERSION_RE.match(first_line):
        return False, "git_unlaunchable", f"Candidate executable did not identify as Git on --version: {resolved}"
    _VERIFIED_GIT_EXE_CACHE[cache_key] = first_line
    return True, "verified", first_line


def resolve_git_executable(
    git_executable: str = "git",
    *,
    base_env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    runtime_root: Path | None = None,
    excluded_roots: Sequence[Path] | None = None,
    timeout: float = 10.0,
) -> str:
    """Resolve an absolute, verified local Git CLI executable while preventing untrusted PATH/worktree injection.

    Priority:
    1. Explicit non-default `git_executable` argument (fails closed if invalid/missing/reparse; never falls back).
    2. Explicit `BRIDGE_GIT_EXE` environment variable when `git_executable` is the default `'git'` (fails closed).
    3. Safe process `PATH` entries containing a real non-reparse PE `git.exe` (rejects relative `.`, UNC,
       reparse segments, non-`.exe` shims, `cwd`/worktree, `TEMP`/`TMP`, `runtime_root`, and `excluded_roots`).
    4. Verified conventional Windows Git installation locations derived strictly from the effective environment
       (`%LOCALAPPDATA%\\Programs\\Git\\cmd\\git.exe`, `%ProgramFiles%\\Git\\cmd\\git.exe`,
       `%ProgramFiles(x86)%\\Git\\cmd\\git.exe`), allowing recovery on a stale process `PATH`.
    """
    environ = base_env if base_env is not None else os.environ
    raw_req = git_executable.strip() if isinstance(git_executable, str) else ""
    if not raw_req or "\x00" in raw_req:
        reason = "git_override_invalid"
        raise GitUnavailableError(
            "Configured Git executable override is empty or invalid.",
            details={"reason": reason, "git_executable": str(git_executable), "action": _git_unavailable_action(reason)},
        )

    def _resolve_explicit_path(raw_path: str, source_label: str) -> str:
        cleaned = raw_path.strip().strip('"')
        if not cleaned or "\x00" in cleaned:
            reason = "git_override_invalid"
            raise GitUnavailableError(
                f"Explicit Git override ({source_label}) is empty or invalid.",
                details={"reason": reason, "source": source_label, "action": _git_unavailable_action(reason)},
            )
        if cleaned.startswith(("\\\\", "//")):
            reason = "git_override_invalid"
            raise GitUnavailableError(
                f"Explicit Git override ({source_label}) cannot be a UNC or network path: {cleaned}",
                details={"reason": reason, "source": source_label, "git_executable": cleaned, "action": _git_unavailable_action(reason)},
            )
        cand = Path(cleaned.replace("/", "\\"))
        if not cand.is_absolute() or not cand.drive or cand.root != "\\":
            reason = "git_override_invalid"
            raise GitUnavailableError(
                f"Explicit Git override ({source_label}) must be an absolute local Windows path: {cleaned}",
                details={"reason": reason, "source": source_label, "git_executable": cleaned, "action": _git_unavailable_action(reason)},
            )
        if not Path(cand.anchor).exists():
            reason = "git_not_found"
            raise GitUnavailableError(
                f"Explicit Git override ({source_label}) was not found: {cleaned}",
                details={"reason": reason, "source": source_label, "git_executable": cleaned, "action": _git_unavailable_action(reason)},
            )
        reparse = _path_reparse_segment(cand)
        if reparse is not None:
            reason = "git_override_reparse_rejected"
            raise GitUnavailableError(
                f"Explicit Git override ({source_label}) traverses a symlink or reparse point ({reparse}): {cleaned}",
                details={
                    "reason": reason,
                    "source": source_label,
                    "git_executable": cleaned,
                    "reparse_segment": str(reparse),
                    "action": _git_unavailable_action(reason),
                },
            )
        if not cand.exists() or not cand.is_file():
            reason = "git_not_found"
            raise GitUnavailableError(
                f"Explicit Git override ({source_label}) was not found: {cleaned}",
                details={"reason": reason, "source": source_label, "git_executable": cleaned, "action": _git_unavailable_action(reason)},
            )
        try:
            resolved = cand.resolve(strict=True)
        except OSError as error:
            reason = "git_unlaunchable"
            raise GitUnavailableError(
                f"Explicit Git override ({source_label}) could not be resolved ({type(error).__name__}): {cleaned}",
                details={"reason": reason, "source": source_label, "git_executable": cleaned, "action": _git_unavailable_action(reason)},
            ) from error
        reparse_res = _path_reparse_segment(resolved)
        if reparse_res is not None:
            reason = "git_override_reparse_rejected"
            raise GitUnavailableError(
                f"Explicit Git override ({source_label}) resolves through a symlink or reparse point ({reparse_res}): {resolved}",
                details={
                    "reason": reason,
                    "source": source_label,
                    "git_executable": str(resolved),
                    "reparse_segment": str(reparse_res),
                    "action": _git_unavailable_action(reason),
                },
            )
        return str(resolved)

    always_excluded, conditional_excluded = _git_discovery_excluded_roots(
        cwd=cwd,
        runtime_root=runtime_root or _RUNTIME_ROOT,
        excluded_roots=excluded_roots,
        env=environ,
    )

    def _safe_path_lookup(exe_names: Sequence[str], *, require_pe: bool) -> str | None:
        raw_path_var = _env_get_ci(environ, "PATH")
        for raw_entry in raw_path_var.split(os.pathsep):
            entry = raw_entry.strip().strip('"')
            if not entry or entry in {".", ".."} or entry.startswith(("\\\\", "//")):
                continue
            entry_path = Path(entry.replace("/", "\\"))
            if not entry_path.is_absolute() or not entry_path.drive or entry_path.root != "\\":
                continue
            if not Path(entry_path.anchor).exists():
                continue
            for exe_name in exe_names:
                cand = entry_path / exe_name
                if _path_reparse_segment(cand) is not None:
                    continue
                if not cand.exists() or not cand.is_file():
                    continue
                try:
                    resolved = cand.resolve(strict=True)
                except OSError:
                    continue
                if _path_reparse_segment(resolved) is not None:
                    continue
                if _is_under_any_root(resolved, always_excluded) or _is_under_any_root(resolved, conditional_excluded):
                    continue
                if require_pe and (resolved.suffix.lower() != ".exe" or not _has_pe_mz_header(resolved)):
                    continue
                return str(resolved)
        return None

    is_default_name = raw_req.lower() in {"git", "git.exe"}

    # 1. Explicit non-default `git_executable` argument.
    if not is_default_name:
        if "\\" in raw_req or "/" in raw_req or ":" in raw_req:
            return _resolve_explicit_path(raw_req, "git_executable")
        names = (raw_req,) if Path(raw_req).suffix else (f"{raw_req}.exe", raw_req)
        found_explicit = _safe_path_lookup(names, require_pe=False)
        if found_explicit is not None:
            return found_explicit
        reason = "git_not_found"
        raise GitUnavailableError(
            f"Explicit Git executable '{raw_req}' was not found on safe PATH.",
            details={"reason": reason, "source": "git_executable", "git_executable": raw_req, "action": _git_unavailable_action(reason)},
        )

    # 2. Explicit `BRIDGE_GIT_EXE` environment override (when set and non-empty; whitespace fails closed).
    if _env_has_ci(environ, "BRIDGE_GIT_EXE"):
        raw_env_override = _env_get_ci(environ, "BRIDGE_GIT_EXE")
        if raw_env_override != "":
            return _resolve_explicit_path(raw_env_override, "BRIDGE_GIT_EXE")

    # 3. Safe process PATH lookup (strictly real non-reparse PE `git.exe`).
    from_path = _safe_path_lookup(("git.exe",), require_pe=True)
    if from_path is not None:
        return from_path

    # 4. Verified conventional Windows Git installation locations (stale process PATH recovery).
    conventional_candidates: list[Path] = []
    lad_raw = _env_get_ci(environ, "LOCALAPPDATA").strip()
    if lad_raw:
        conventional_candidates.append(Path(lad_raw.replace("/", "\\")) / "Programs" / "Git" / "cmd" / "git.exe")
    for pf_var in ("ProgramFiles", "ProgramFiles(x86)"):
        pf_raw = _env_get_ci(environ, pf_var).strip()
        if pf_raw:
            conventional_candidates.append(Path(pf_raw.replace("/", "\\")) / "Git" / "cmd" / "git.exe")

    last_failure: tuple[str, str] | None = None
    seen_conv: set[str] = set()
    for cand in conventional_candidates:
        if not cand.is_absolute() or not cand.drive or cand.drive.startswith("\\\\") or cand.root != "\\":
            continue
        if not Path(cand.anchor).exists():
            continue
        if _path_reparse_segment(cand) is not None:
            continue
        if not cand.exists() or not cand.is_file():
            continue
        try:
            resolved = cand.resolve(strict=True)
        except OSError:
            continue
        if _path_reparse_segment(resolved) is not None:
            continue
        if _is_under_any_root(resolved, always_excluded) or _is_under_any_root(resolved, conditional_excluded):
            continue
        if resolved.name.lower() != "git.exe":
            continue
        norm_key = os.path.normcase(str(resolved))
        if norm_key in seen_conv:
            continue
        seen_conv.add(norm_key)
        ok, probe_reason, probe_detail = _verify_conventional_git_binary(
            resolved,
            base_env=environ,
            timeout=timeout,
        )
        if ok:
            return str(resolved)
        last_failure = (probe_reason, probe_detail)

    if last_failure is not None:
        fail_reason, fail_detail = last_failure
        raise GitUnavailableError(
            fail_detail,
            details={"reason": fail_reason, "git_executable": git_executable, "action": _git_unavailable_action(fail_reason)},
        )
    reason = "git_not_found"
    raise GitUnavailableError(
        f"Git executable was not found on safe PATH or verified conventional Windows Git locations: {git_executable}",
        details={"reason": reason, "git_executable": git_executable, "action": _git_unavailable_action(reason)},
    )


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    ceiling_dir: Path,
    git_executable: str = "git",
    timeout: float = 30.0,
    base_env: dict[str, str] | None = None,
    runtime_root: Path | None = None,
    excluded_roots: Sequence[Path] | None = None,
) -> subprocess.CompletedProcess[str]:
    resolved_git = resolve_git_executable(
        git_executable,
        base_env=base_env,
        cwd=cwd,
        runtime_root=runtime_root,
        excluded_roots=excluded_roots,
        timeout=min(timeout, 10.0),
    )
    try:
        return subprocess.run(
            [resolved_git, *args],
            cwd=str(cwd),
            env=_git_clean_env(ceiling_dir, base_env=base_env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as error:
        reason = "git_not_found"
        raise GitUnavailableError(
            f"Git executable was not found: {resolved_git}",
            details={"reason": reason, "git_executable": resolved_git, "action": _git_unavailable_action(reason)},
        ) from error
    except subprocess.TimeoutExpired as error:
        reason = "git_timeout"
        raise GitUnavailableError(
            f"Git command timed out after {timeout}s: {' '.join(args[:3])}",
            details={"reason": reason, "git_executable": resolved_git, "timeout": timeout, "action": _git_unavailable_action(reason)},
        ) from error
    except OSError as error:
        reason = "git_unlaunchable"
        raise GitUnavailableError(
            f"Git executable could not be launched ({type(error).__name__}: {error}): {resolved_git}",
            details={"reason": reason, "git_executable": resolved_git, "error_type": type(error).__name__, "action": _git_unavailable_action(reason)},
        ) from error


def inspect_local_directory(
    raw_path: str | Path,
    *,
    git_executable: str = "git",
    base_env: dict[str, str] | None = None,
    timeout: float = 30.0,
    runtime_root: Path | None = None,
    excluded_roots: Sequence[Path] | None = None,
) -> LocalDirectoryInspection:
    """Read-only inspection distinguishing missing, non-dir, existing Git root, and existing non-Git folder.

    Never walks up to an ancestor `.git` directory and never modifies files or `.git` state.
    Raises `GitUnavailableError` when a `.git` entry exists on disk but the Git CLI is missing,
    timed out, or unlaunchable (never conflating unavailable tooling with invalid `.git` metadata).
    """
    resolved = validate_windows_local_path(raw_path, role="project")
    if not resolved.exists():
        return LocalDirectoryInspection(path=resolved, state="missing")
    if not resolved.is_dir():
        return LocalDirectoryInspection(path=resolved, state="not_a_directory")

    dot_git = resolved / ".git"
    if _is_reparse_entry(dot_git):
        raise InvalidProjectPathError(
            f"Project '.git' entry cannot be a symlink or reparse point: {dot_git}",
            details={"path": str(resolved)},
        )
    if not dot_git.exists():
        return LocalDirectoryInspection(path=resolved, state="existing_non_git")

    ceiling = resolved.parent
    top = _run_git(
        ["rev-parse", "--show-toplevel"],
        cwd=resolved,
        ceiling_dir=ceiling,
        git_executable=git_executable,
        timeout=timeout,
        base_env=base_env,
        runtime_root=runtime_root,
        excluded_roots=excluded_roots,
    )
    if top.returncode != 0:
        stderr_clean = top.stderr.strip()
        if (top.returncode < 0 or top.returncode >= 0x80000000) and not stderr_clean:
            reason = "git_unlaunchable"
            raise GitUnavailableError(
                f"Git process exited abnormally (exit code {top.returncode}) while inspecting '{resolved}'.",
                details={"reason": reason, "path": str(resolved), "exit_code": top.returncode, "action": _git_unavailable_action(reason)},
            )
        raise InvalidProjectPathError(
            f"Directory contains a '.git' entry that is not a valid Git repository (refusing to modify or reinitialize): {resolved}",
            details={"path": str(resolved), "git_stderr": stderr_clean[:300]},
        )
    top_str = top.stdout.strip()
    if canonical_windows_path_key(top_str) != canonical_windows_path_key(resolved):
        raise InvalidProjectPathError(
            f"Directory '{resolved}' is not the root of its Git repository (toplevel is '{top_str}').",
            details={"path": str(resolved), "git_toplevel": top_str},
        )

    sym = _run_git(
        ["symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=resolved,
        ceiling_dir=ceiling,
        git_executable=git_executable,
        timeout=timeout,
        base_env=base_env,
        runtime_root=runtime_root,
        excluded_roots=excluded_roots,
    )
    branch = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else None

    head_proc = _run_git(
        ["rev-parse", "--verify", "HEAD^{commit}"],
        cwd=resolved,
        ceiling_dir=ceiling,
        git_executable=git_executable,
        timeout=timeout,
        base_env=base_env,
        runtime_root=runtime_root,
        excluded_roots=excluded_roots,
    )
    head_sha = head_proc.stdout.strip().lower()
    if head_proc.returncode == 0 and HEX40_RE.fullmatch(head_sha):
        return LocalDirectoryInspection(
            path=resolved,
            state="existing_git",
            git_head=head_sha,
            unborn_head=False,
            branch=branch,
        )
    return LocalDirectoryInspection(
        path=resolved,
        state="existing_git",
        git_head=None,
        unborn_head=True,
        branch=branch,
    )


def assert_no_per_agent_directories(project_dir: Path) -> None:
    """Verify no per-agent subdirectories (`antigravity`, `codex`, `hermes`) exist inside a newly created project."""
    for agent_dir in PER_AGENT_DIR_NAMES:
        if (project_dir / agent_dir).exists():
            raise ProjectOperationError(
                f"Per-agent project subdirectory '{agent_dir}' is forbidden inside '{project_dir}'."
            )


def _orders_database_has_existing_jobs(orders_db: Path | None) -> bool:
    if orders_db is None or not orders_db.is_file():
        return False
    has_wal = Path(f"{orders_db}-wal").exists() or Path(f"{orders_db}-shm").exists()
    uri_query = "mode=ro" if has_wal else "mode=ro&immutable=1"
    uri = f"{orders_db.resolve().as_uri()}?{uri_query}"
    with suppress(sqlite3.Error, OSError):
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='real_job'"
            ).fetchone()
            if table is None:
                return False
            row = db.execute("SELECT 1 FROM real_job LIMIT 1").fetchone()
            return row is not None
    return True


def _build_relocation_prompt(display_name: str, project_id: str, path: str, reason: str) -> str:
    return (
        f"Registered Orca project '{display_name}' ({project_id}) disappeared at '{path}' ({reason}). "
        "Restore the directory at its original path or relocate it to its new existing directory path."
    )


class ProjectRegistry:
    """Orca-backed project manager for base setup, list, explicit create, safe adopt, relocation, and default gating."""

    def __init__(
        self,
        orca_executable: Path | str,
        config_path: Path | str | None = None,
        *,
        runtime_root: Path | None = None,
        config_root_guard: Path | None = None,
        allowed_config_roots: Sequence[Path] | None = None,
        state_root: Path | None = None,
        active_workspace: Path | str | None = None,
        orders_db: Path | str | None = None,
        git_executable: str = "git",
        git_timeout_seconds: float = 30.0,
        orca_timeout_seconds: float = 60.0,
        orca_env_overrides: dict[str, str] | None = None,
        routing_accepted: bool = ROUTING_PROJECT_SWITCHING_ACCEPTED,
        _before_orca_register_hook: Callable[[Path, str], None] | None = None,
    ):
        self.runtime_root = (runtime_root or _RUNTIME_ROOT).resolve()
        self.config_root_guard = config_root_guard
        self.allowed_config_roots = tuple(Path(r) for r in allowed_config_roots) if allowed_config_roots is not None else None
        self.state_root = Path(state_root).resolve(strict=False) if state_root is not None else None
        exe_candidate = validate_windows_local_path(orca_executable, role="Orca CLI executable")
        if not exe_candidate.is_file():
            raise InvalidProjectPathError(f"Configured Orca CLI executable does not exist: {orca_executable}")
        self.orca_executable = exe_candidate

        default_state = self.state_root if self.state_root is not None else (self.runtime_root / ".state")
        default_cfg = default_state / "fixed-text" / "projects-config.json"
        raw_cfg = Path(config_path) if config_path is not None else default_cfg
        self.config_path = validate_projects_config_path_readonly(
            raw_cfg,
            root=config_root_guard,
            allowed_roots=self.allowed_config_roots,
        )

        self.active_workspace: Path | None = None
        if active_workspace is not None and str(active_workspace).strip():
            self.active_workspace = validate_windows_local_path(active_workspace, role="active workspace")

        self.orders_db = Path(orders_db).resolve(strict=False) if orders_db is not None else None
        self.git_executable = git_executable
        self.git_timeout_seconds = float(git_timeout_seconds)
        self.orca_timeout_seconds = orca_timeout_seconds
        self.orca_env_overrides = dict(orca_env_overrides) if orca_env_overrides else None
        self.routing_accepted = bool(routing_accepted)
        self._before_orca_register_hook = _before_orca_register_hook

    def load_config(self) -> ProjectsConfig:
        return load_projects_config_readonly(
            self.config_path,
            root=self.config_root_guard,
            allowed_roots=self.allowed_config_roots,
        )

    def _orca_env(self) -> dict[str, str]:
        base = self.orca_env_overrides if self.orca_env_overrides is not None else os.environ
        return {k: v for k, v in base.items() if k not in SCRUBBED_ORCA_ENV_KEYS}

    def orca(self, *args: str) -> dict[str, Any]:
        """Invoke a supported Orca CLI command on the local environment and parse its JSON response."""
        cmd = [str(self.orca_executable), *args, "--environment", "local", "--json"]
        try:
            proc = subprocess.run(
                cmd,
                env=self._orca_env(),
                capture_output=True,
                timeout=self.orca_timeout_seconds,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except FileNotFoundError as error:
            raise OrcaRegistryError(f"Orca CLI executable not found: {self.orca_executable}") from error
        except subprocess.TimeoutExpired as error:
            raise AmbiguousProjectRegistrationError(
                f"Orca CLI command timed out after {self.orca_timeout_seconds}s: {' '.join(args[:3])}",
                details={"command": list(args[:3])},
            ) from error
        except OSError as error:
            raise OrcaRegistryError(
                f"Orca CLI invocation failed ({type(error).__name__}): {error}",
                details={"command": list(args[:3])},
            ) from error

        raw_stdout = proc.stdout.decode("utf-8-sig", errors="replace").strip()
        if not raw_stdout:
            stderr_preview = proc.stderr.decode("utf-8-sig", errors="replace").strip()[:300]
            raise OrcaRegistryError(
                f"Orca CLI returned empty JSON output for '{' '.join(args[:2])}'.",
                details={"exit_code": proc.returncode, "stderr": stderr_preview},
            )
        try:
            reply = json.loads(raw_stdout, object_pairs_hook=unique_object)
        except (ValueError, RecursionError) as error:
            raise OrcaRegistryError(
                f"Orca CLI returned invalid JSON output for '{' '.join(args[:2])}': {raw_stdout[:200]}",
                details={"exit_code": proc.returncode},
            ) from error

        if not isinstance(reply, dict):
            raise OrcaRegistryError("Orca CLI JSON response must be an object.")
        ok_flag = reply.get("ok")
        if ok_flag is False:
            err = reply.get("error") if isinstance(reply.get("error"), dict) else {}
            code = err.get("code") if isinstance(err.get("code"), str) else "orca_error"
            msg = err.get("message") if isinstance(err.get("message"), str) else code
            if orca_missing_git(args, msg):
                raise OrcaRegistryError(
                    "Orca could not start Git. " + ORCA_GIT_ACTION,
                    code="orca_git_unavailable",
                    details={"orca_error_code": code, "action": ORCA_GIT_ACTION, "needs_relocation": False},
                )
            raise OrcaRegistryError(
                f"Orca CLI '{' '.join(args[:2])}' failed ({code}): {msg}",
                code=f"orca_{code}",
                details={
                    "orca_error_code": code,
                    "orca_message": msg,
                    "orca_data": err.get("data") if isinstance(err.get("data"), dict) else {},
                    "exit_code": proc.returncode,
                },
            )
        if ok_flag is not True:
            raise OrcaRegistryError(
                f"Orca CLI JSON response for '{' '.join(args[:2])}' has missing or non-boolean 'ok' field.",
                details={"exit_code": proc.returncode, "ok_type": type(ok_flag).__name__},
            )
        if proc.returncode != 0:
            raise OrcaRegistryError(
                f"Orca CLI '{' '.join(args[:2])}' exited with code {proc.returncode} despite ok=true reply.",
                details={"exit_code": proc.returncode},
            )
        if "result" not in reply or not isinstance(reply.get("result"), dict):
            raise OrcaRegistryError(
                f"Orca CLI '{' '.join(args[:2])}' returned missing or non-object 'result' payload.",
                details={"result_type": type(reply.get("result")).__name__},
            )
        return reply["result"]

    def set_projects_base(
        self,
        base_path: Path | str | None = None,
        *,
        create_if_missing: bool = True,
    ) -> dict[str, Any]:
        """Configure the default projects base directory, creating it on initial selection when missing and writable."""
        cfg = self.load_config()
        target = (
            default_projects_base_candidate(env=self.orca_env_overrides)
            if base_path is None
            else validate_windows_local_path(base_path, role="projects base", missing_is_base_error=True)
        )
        _ensure_safe_project_location(
            target,
            role="projects base",
            runtime_root=self.runtime_root,
            config_path=self.config_path,
            state_root=self.state_root,
            env=self.orca_env_overrides,
        )

        # Ensure no existing ancestor segment is a regular file.
        probe_anc = Path(target.anchor)
        for part in target.parts[1:]:
            probe_anc /= part
            if probe_anc.exists() and not probe_anc.is_dir():
                raise InvalidProjectPathError(
                    f"Projects base path '{target}' collides with an existing non-directory file '{probe_anc}'.",
                    details={"path": str(target), "blocking_file": str(probe_anc)},
                )

        created = False
        if not target.exists():
            if not create_if_missing:
                raise ProjectsBaseMissingError(
                    f"Projects base directory does not exist: {target}",
                    details={"path": str(target)},
                )
            try:
                target.mkdir(parents=True, exist_ok=True)
                created = True
            except OSError as error:
                raise ProjectsBaseMissingError(
                    f"Could not create projects base directory '{target}' ({type(error).__name__}).",
                    details={"path": str(target)},
                ) from error

        reparse_after = _path_reparse_segment(target)
        if reparse_after is not None:
            raise InvalidProjectPathError(
                f"Projects base path traverses a symlink or reparse point ({reparse_after})."
            )
        resolved = target.resolve(strict=True)
        _probe_directory_writable(resolved, role="projects base")

        updated = ProjectsConfig(
            schema_version=PROJECTS_CONFIG_SCHEMA_VERSION,
            projects_base=str(resolved),
            default_project=cfg.default_project,
        )
        _save_projects_config_atomic(
            self.config_path,
            updated,
            root=self.config_root_guard,
            allowed_roots=self.allowed_config_roots,
        )
        return {
            "ok": True,
            "projects_base": str(resolved),
            "created": created,
            "writable": True,
            "config_path": str(self.config_path),
        }

    def _require_usable_projects_base(self, cfg: ProjectsConfig) -> Path:
        if not cfg.projects_base:
            raise ProjectsBaseNotConfiguredError(
                "Default projects base is not configured; call set_projects_base first."
            )
        base = validate_windows_local_path(
            cfg.projects_base,
            role="projects base",
            missing_is_base_error=True,
        )
        _ensure_safe_project_location(
            base,
            role="projects base",
            runtime_root=self.runtime_root,
            config_path=self.config_path,
            state_root=self.state_root,
            env=self.orca_env_overrides,
        )
        if not base.exists():
            raise ProjectsBaseMissingError(
                f"Configured projects base directory is missing: '{base}'. "
                "Restore the directory or explicitly re-select a writable projects base before creating new projects.",
                details={"projects_base": str(base)},
            )
        if not base.is_dir():
            raise InvalidProjectPathError(f"Configured projects base is not a directory: {base}")
        _probe_directory_writable(base, role="projects base")
        return base.resolve(strict=True)

    def _check_switching_gate_for_target(
        self,
        cfg: ProjectsConfig,
        target_repo_id: str,
        target_path: str,
        *,
        target_project_id: str | None = None,
        target_setup_id: str | None = None,
        target_workspace_id: str | None = None,
        target_workspace_identity_key: str | None = None,
        target_kind: str | None = None,
    ) -> None:
        """Enforce `Keep project switching gated until Routing is accepted` before mutating default_project."""
        target_key = canonical_windows_path_key(target_path)

        if cfg.default_project is not None:
            current_key = canonical_windows_path_key(cfg.default_project.path)
            same_project = cfg.default_project.repo_id == target_repo_id and current_key == target_key
            if same_project and target_project_id is not None:
                same_project = cfg.default_project.project_id == target_project_id
            if same_project and cfg.default_project.setup_id is not None and target_setup_id is not None:
                same_project = cfg.default_project.setup_id == target_setup_id
            if same_project and target_workspace_id is not None:
                same_project = (
                    _normalize_workspace_id_token(cfg.default_project.workspace_id)
                    == _normalize_workspace_id_token(target_workspace_id)
                )
            if same_project and cfg.default_project.workspace_identity_key is not None:
                same_project = (
                    target_workspace_identity_key is not None
                    and cfg.default_project.workspace_identity_key == target_workspace_identity_key
                )
            if same_project and target_kind is not None:
                same_project = cfg.default_project.kind == target_kind
            if not same_project and not self.routing_accepted:
                raise ProjectSwitchingGatedError(
                    f"Project switching from '{cfg.default_project.display_name}' ({cfg.default_project.path}) "
                    f"to '{target_path}' is gated until Checklist Items 3 & 4 (Routing) are accepted.",
                    details={
                        "current_default_project": cfg.default_project.to_dict(),
                        "requested_repo_id": target_repo_id,
                        "requested_path": target_path,
                        "routing_accepted": self.routing_accepted,
                    },
                )

        if self.active_workspace is not None:
            active_key = canonical_windows_path_key(self.active_workspace)
            if active_key != target_key and not self.routing_accepted:
                raise ProjectSwitchingGatedError(
                    f"Project switching away from active workspace '{self.active_workspace}' to '{target_path}' "
                    "is gated until Checklist Items 3 & 4 (Routing) are accepted.",
                    details={
                        "active_workspace": str(self.active_workspace),
                        "requested_path": target_path,
                        "routing_accepted": self.routing_accepted,
                    },
                )

        if (
            not self.routing_accepted
            and cfg.default_project is None
            and self.active_workspace is None
            and _orders_database_has_existing_jobs(self.orders_db)
        ):
            raise ProjectSwitchingGatedError(
                "Selecting a new default project while orders.sqlite3 already contains persisted orders "
                "is gated until Checklist Items 3 & 4 (Routing) are accepted.",
                details={"orders_db": str(self.orders_db), "requested_path": target_path},
            )

    def list_projects(self) -> dict[str, Any]:
        """List registered local Orca projects & workspaces, enriching each with live availability and relocation guidance."""
        cfg = self.load_config()
        repos_res = self.orca("repo", "list")
        projects_res = self.orca("project", "list")
        setups_res = self.orca("project", "setups")
        ps_res = self.orca("worktree", "ps", "--limit", "10000")

        raw_repos = repos_res.get("repos")
        if "repos" not in repos_res or not isinstance(raw_repos, list):
            raise OrcaRegistryError("Orca CLI 'repo list' returned missing or non-list 'repos' field.")
        raw_projects = projects_res.get("projects")
        if "projects" not in projects_res or not isinstance(raw_projects, list):
            raise OrcaRegistryError("Orca CLI 'project list' returned missing or non-list 'projects' field.")
        raw_setups = setups_res.get("setups")
        if "setups" not in setups_res or not isinstance(raw_setups, list):
            raise OrcaRegistryError("Orca CLI 'project setups' returned missing or non-list 'setups' field.")
        raw_worktrees = ps_res.get("worktrees")
        if "worktrees" not in ps_res or not isinstance(raw_worktrees, list):
            raise OrcaRegistryError("Orca CLI 'worktree ps' returned missing or non-list 'worktrees' field.")

        repos = [r for r in raw_repos if isinstance(r, dict) and isinstance(r.get("id"), str)]
        projects = [p for p in raw_projects if isinstance(p, dict) and isinstance(p.get("id"), str)]
        setups = [
            s
            for s in raw_setups
            if isinstance(s, dict) and s.get("hostId") in (None, "local")
        ]
        ps_rows = [
            w
            for w in raw_worktrees
            if isinstance(w, dict) and w.get("hostId") in (None, "local")
        ]

        project_by_repo_id: dict[str, dict[str, Any]] = {}
        for proj in projects:
            for src_repo_id in proj.get("sourceRepoIds") or []:
                if isinstance(src_repo_id, str):
                    project_by_repo_id.setdefault(src_repo_id, proj)

        setup_by_repo_id: dict[str, dict[str, Any]] = {}
        setup_by_path_key_unscoped: dict[str, dict[str, Any]] = {}
        for setup in setups:
            rid = setup.get("repoId")
            if isinstance(rid, str) and rid.strip():
                setup_by_repo_id.setdefault(rid.strip(), setup)
            else:
                spath = setup.get("path")
                if isinstance(spath, str) and spath.strip():
                    setup_by_path_key_unscoped.setdefault(canonical_windows_path_key(spath), setup)

        main_wt_by_repo_id: dict[str, dict[str, Any]] = {}
        wt_by_repo_and_path: dict[tuple[str, str], dict[str, Any]] = {}
        wt_by_path_unscoped: dict[str, dict[str, Any]] = {}
        for wt in ps_rows:
            wt_path = wt.get("path")
            wt_path_key = canonical_windows_path_key(wt_path) if isinstance(wt_path, str) and wt_path.strip() else ""
            rid = wt.get("repoId")
            rid_str = rid.strip() if isinstance(rid, str) and rid.strip() else ""
            if rid_str:
                if wt_path_key:
                    wt_by_repo_and_path.setdefault((rid_str, wt_path_key), wt)
                if wt.get("isMainWorktree") is True:
                    main_wt_by_repo_id.setdefault(rid_str, wt)
            elif wt_path_key:
                wt_by_path_unscoped.setdefault(wt_path_key, wt)

        default_key = canonical_windows_path_key(cfg.default_project.path) if cfg.default_project else ""
        active_key = canonical_windows_path_key(self.active_workspace) if self.active_workspace else ""

        entries: list[dict[str, Any]] = []

        for repo in repos:
            repo_id = str(repo["id"])
            raw_path = str(repo.get("path") or "").strip()
            kind: ProjectKind = "folder" if repo.get("kind") == "folder" else "git"
            display_name = str(repo.get("displayName") or Path(raw_path.replace("/", "\\")).name or repo_id)
            path_key = canonical_windows_path_key(raw_path)
            win_path_str = str(Path(raw_path.replace("/", "\\"))) if raw_path else ""

            setup = setup_by_repo_id.get(repo_id)
            if setup is None and path_key:
                setup = setup_by_path_key_unscoped.get(path_key)
            proj = project_by_repo_id.get(repo_id)
            project_id = (
                str(setup["projectId"])
                if setup and isinstance(setup.get("projectId"), str)
                else (str(proj["id"]) if proj and isinstance(proj.get("id"), str) else f"repo:{repo_id}")
            )
            setup_id = str(setup["id"]) if setup and isinstance(setup.get("id"), str) else None

            wt = wt_by_repo_and_path.get((repo_id, path_key)) if path_key else None
            if wt is None:
                cand_main = main_wt_by_repo_id.get(repo_id)
                if cand_main is not None:
                    cand_main_path = cand_main.get("path")
                    if (
                        not path_key
                        or not isinstance(cand_main_path, str)
                        or not cand_main_path.strip()
                        or canonical_windows_path_key(cand_main_path) == path_key
                    ):
                        wt = cand_main
            if wt is None and path_key:
                wt = wt_by_path_unscoped.get(path_key)

            # Inspect disk health and Orca workspace availability without modifying anything.
            disappeared_reason: str | None = None
            tool_unavailable_reason: str | None = None
            tool_unavailable_prompt: str | None = None
            git_head: str | None = None
            unborn_head = False
            branch: str | None = None

            if not raw_path or raw_path.startswith(("\\\\", "//")):
                disappeared_reason = "invalid_path"
            else:
                disk_candidate = Path(raw_path.replace("/", "\\"))
                if not disk_candidate.drive or not Path(disk_candidate.anchor).exists():
                    disappeared_reason = "drive_unavailable"
                elif _path_reparse_segment(disk_candidate) is not None:
                    disappeared_reason = "reparse_point"
                elif not disk_candidate.exists():
                    disappeared_reason = "path_missing"
                elif not disk_candidate.is_dir():
                    disappeared_reason = "not_a_directory"
                elif kind == "git":
                    try:
                        insp = inspect_local_directory(
                            disk_candidate,
                            git_executable=self.git_executable,
                            base_env=self.orca_env_overrides,
                            timeout=self.git_timeout_seconds,
                            runtime_root=self.runtime_root,
                            excluded_roots=(Path(cfg.projects_base),) if cfg.projects_base else None,
                        )
                    except GitUnavailableError as git_err:
                        tool_unavailable_reason = str(git_err.details.get("reason") or git_err.code)
                        tool_unavailable_prompt = _build_git_unavailable_prompt(
                            display_name,
                            project_id,
                            tool_unavailable_reason,
                            str(git_err),
                        )
                    except ProjectOperationError:
                        disappeared_reason = "git_metadata_invalid"
                    else:
                        if insp.state != "existing_git":
                            disappeared_reason = "git_metadata_missing"
                        else:
                            git_head = insp.git_head
                            unborn_head = insp.unborn_head
                            branch = insp.branch

            # Confirm live Orca workspace resolution when disk looks healthy.
            workspace_id: str | None = None
            workspace_identity_key: str | None = None
            workspace_selector: str | None = None

            if disappeared_reason is None:
                if wt is not None:
                    workspace_id = str(wt.get("worktreeId") or wt.get("id") or f"{repo_id}::{raw_path}")
                    ident = wt.get("identity") if isinstance(wt.get("identity"), dict) else {}
                    if isinstance(ident.get("key"), str) and ident["key"]:
                        workspace_identity_key = ident["key"]
                    addr = wt.get("address") if isinstance(wt.get("address"), dict) else {}
                    if isinstance(addr.get("worktree"), str) and addr["worktree"]:
                        workspace_selector = addr["worktree"]
                    else:
                        workspace_selector = "path:" + Path(win_path_str).as_posix()
                    if not branch and isinstance(wt.get("branch"), str) and wt["branch"]:
                        branch = wt["branch"]
                else:
                    # Fallback to `orca worktree show` for sleeping or unindexed main workspaces.
                    posix_selector = "path:" + Path(win_path_str).as_posix()
                    try:
                        shown = self.orca("worktree", "show", "--worktree", posix_selector)
                        wt_obj = shown.get("worktree") if isinstance(shown.get("worktree"), dict) else {}
                        shown_rid = wt_obj.get("repoId")
                        shown_wid = str(wt_obj.get("id") or "")
                        shown_wid_repo = shown_wid.split("::", 1)[0].strip() if "::" in shown_wid else ""
                        if (
                            (isinstance(shown_rid, str) and shown_rid.strip() and shown_rid.strip() != repo_id)
                            or (shown_wid_repo and shown_wid_repo != repo_id)
                        ):
                            disappeared_reason = "orca_workspace_missing"
                        else:
                            workspace_id = shown_wid or f"{repo_id}::{raw_path}"
                            ident = wt_obj.get("identity") if isinstance(wt_obj.get("identity"), dict) else {}
                            if isinstance(ident.get("key"), str) and ident["key"]:
                                workspace_identity_key = ident["key"]
                            addr = wt_obj.get("address") if isinstance(wt_obj.get("address"), dict) else {}
                            workspace_selector = (
                                str(addr["worktree"])
                                if isinstance(addr.get("worktree"), str) and addr["worktree"]
                                else posix_selector
                            )
                            if not branch and isinstance(wt_obj.get("branch"), str) and wt_obj["branch"]:
                                branch = wt_obj["branch"]
                    except OrcaRegistryError as error:
                        if error.details.get("orca_error_code") == "selector_not_found":
                            disappeared_reason = "orca_workspace_missing"
                        else:
                            raise

            if disappeared_reason is not None:
                availability: AvailabilityState = "disappeared"
                needs_relocation = True
                relocation_prompt = _build_relocation_prompt(
                    display_name, project_id, win_path_str or raw_path, disappeared_reason
                )
                tool_unavailable_reason = None
                tool_unavailable_prompt = None
            elif tool_unavailable_reason is not None:
                availability = "tool_unavailable"
                needs_relocation = False
                relocation_prompt = None
            else:
                availability = "available"
                needs_relocation = False
                relocation_prompt = None

            is_active = bool(active_key and path_key == active_key)

            entry = {
                "project_id": project_id,
                "repo_id": repo_id,
                "setup_id": setup_id,
                "workspace_id": workspace_id,
                "workspace_identity_key": workspace_identity_key,
                "workspace_selector": workspace_selector,
                "display_name": display_name,
                "mcp_project_slug": derive_mcp_project_slug(display_name, repo_id[:12]),
                "path": win_path_str,
                "kind": kind,
                "branch": branch,
                "git_head": git_head,
                "unborn_head": unborn_head,
                "worktree_branching_ready": bool(availability == "available" and kind == "git" and git_head is not None),
                "availability": availability,
                "needs_relocation": needs_relocation,
                "disappeared_reason": disappeared_reason,
                "relocation_prompt": relocation_prompt,
                "unavailable_reason": tool_unavailable_reason,
                "unavailable_prompt": tool_unavailable_prompt,
                "is_configured_default": False,
                "is_active_runtime_workspace": is_active,
            }
            if cfg.default_project is not None and entry_matches_pinned_identity(
                entry,
                repo_id=cfg.default_project.repo_id,
                project_id=cfg.default_project.project_id,
                setup_id=cfg.default_project.setup_id,
                workspace_id=cfg.default_project.workspace_id,
                workspace_identity_key=cfg.default_project.workspace_identity_key,
                workspace_selector=cfg.default_project.workspace_selector,
                path=cfg.default_project.path,
                kind=cfg.default_project.kind,
            ):
                entry["is_configured_default"] = True
            entries.append(entry)

        base_status: str = "unconfigured"
        if cfg.projects_base:
            bp = Path(cfg.projects_base)
            if bp.drive and Path(bp.anchor).exists() and _path_reparse_segment(bp) is None and bp.is_dir():
                base_status = "available"
            else:
                base_status = "missing"

        default_status: str = "unconfigured"
        default_relocation_prompt: str | None = None
        default_unavailable_prompt: str | None = None
        if cfg.default_project is not None:
            matched_entries = [e for e in entries if e["is_configured_default"]]
            if len(matched_entries) != 1:
                if len(matched_entries) > 1:
                    for e in matched_entries:
                        e["is_configured_default"] = False
                default_status = "disappeared"
                same_path_or_repo = any(
                    (default_key and canonical_windows_path_key(str(e.get("path") or "")) == default_key)
                    or e.get("repo_id") == cfg.default_project.repo_id
                    for e in entries
                )
                if same_path_or_repo:
                    default_relocation_prompt = (
                        f"Configured default Orca project '{cfg.default_project.display_name}' "
                        f"({cfg.default_project.project_id}) no longer matches the current Orca registration "
                        f"at '{cfg.default_project.path}' (stored project or workspace identity was replaced or changed). "
                        "Explicitly re-select a registered default project via set_default_project or "
                        "select_conversation_project, or relocate it."
                    )
                else:
                    default_relocation_prompt = _build_relocation_prompt(
                        cfg.default_project.display_name,
                        cfg.default_project.project_id,
                        cfg.default_project.path,
                        "unregistered_from_orca",
                    )
            elif matched_entries[0]["availability"] == "disappeared":
                default_status = "disappeared"
                default_relocation_prompt = matched_entries[0]["relocation_prompt"]
            elif matched_entries[0]["availability"] == "tool_unavailable":
                default_status = "tool_unavailable"
                default_unavailable_prompt = matched_entries[0].get("unavailable_prompt")
            else:
                default_status = "available"

        return {
            "ok": True,
            "projects_base": cfg.projects_base,
            "projects_base_status": base_status,
            "default_project": cfg.default_project.to_dict() if cfg.default_project is not None else None,
            "default_project_status": default_status,
            "default_project_relocation_prompt": default_relocation_prompt,
            "default_project_unavailable_prompt": default_unavailable_prompt,
            "active_runtime_workspace": str(self.active_workspace) if self.active_workspace is not None else None,
            "project_switching_gated": not self.routing_accepted,
            "projects": entries,
        }

    def _entry_to_default_record(self, entry: dict[str, Any]) -> DefaultProjectRecord:
        if entry.get("availability") == "tool_unavailable":
            reason = str(entry.get("unavailable_reason") or "git_unavailable")
            raise GitUnavailableError(
                entry.get("unavailable_prompt")
                or f"Git project '{entry.get('display_name')}' cannot be selected while Git CLI is unavailable.",
                details={"project": entry, "reason": reason, "action": _git_unavailable_action(reason)},
            )
        if entry.get("availability") != "available" or not entry.get("workspace_id") or not entry.get("workspace_selector"):
            raise DisappearedProjectError(
                entry.get("relocation_prompt")
                or f"Project '{entry.get('display_name')}' is disappeared and must be relocated before selection.",
                details={"project": entry},
            )
        return DefaultProjectRecord(
            project_id=str(entry["project_id"]),
            repo_id=str(entry["repo_id"]),
            setup_id=entry.get("setup_id"),
            workspace_id=str(entry["workspace_id"]),
            workspace_identity_key=entry.get("workspace_identity_key"),
            workspace_selector=str(entry["workspace_selector"]),
            display_name=str(entry["display_name"]),
            mcp_project_slug=str(entry["mcp_project_slug"]),
            path=str(entry["path"]),
            kind="folder" if entry.get("kind") == "folder" else "git",
            selected_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )

    def _recheck_repo_registration(
        self,
        target_key: str,
        *,
        pre_add_repo_ids: frozenset[str],
        expected_name_lower: str,
    ) -> _RepoRecheckResult:
        """Conservatively recheck Orca `repo list` after an uncertain `repo add` failure.

        Returns `confirmed_unregistered` ONLY when `orca repo list` succeeds cleanly with a complete,
        well-formed `repos` list containing all previously known repo IDs and zero entries matching
        `target_key`. Any failed, malformed, missing-`repos`, truncated, paginated, count-mismatched,
        or inconsistent response returns `unknown` so callers preserve the directory and HEAD intact.
        """
        try:
            recheck = self.orca("repo", "list")
        except Exception as error:
            return _RepoRecheckResult(
                status="unknown",
                reason="recheck_command_failed",
                recheck_error={
                    "type": type(error).__name__,
                    "code": getattr(error, "code", None),
                    "message": str(error),
                },
            )

        if not isinstance(recheck, dict):
            return _RepoRecheckResult(
                status="unknown",
                reason="recheck_non_object_result",
                details={"result_type": type(recheck).__name__},
            )
        if "repos" not in recheck:
            return _RepoRecheckResult(
                status="unknown",
                reason="recheck_missing_repos_field",
                details={"keys": sorted(str(k) for k in recheck.keys())},
            )
        raw_repos = recheck["repos"]
        if not isinstance(raw_repos, list):
            return _RepoRecheckResult(
                status="unknown",
                reason="recheck_invalid_repos_type",
                details={"repos_type": type(raw_repos).__name__},
            )

        matched_repo: dict[str, Any] | None = None
        suspicious_name_match: dict[str, Any] | None = None
        malformed_entries: list[dict[str, Any]] = []
        seen_repo_ids: set[str] = set()

        for idx, entry in enumerate(raw_repos):
            if not isinstance(entry, dict):
                malformed_entries.append({"index": idx, "reason": "entry_not_object", "type": type(entry).__name__})
                continue
            raw_path = entry.get("path")
            entry_key = ""
            if isinstance(raw_path, str) and raw_path.strip():
                entry_key = canonical_windows_path_key(raw_path)
                if entry_key == target_key:
                    matched_repo = dict(entry)
            raw_id = entry.get("id")
            has_valid_id = isinstance(raw_id, str) and bool(raw_id.strip())
            if has_valid_id:
                seen_repo_ids.add(raw_id)
            if not has_valid_id:
                malformed_entries.append({"index": idx, "reason": "missing_or_invalid_id"})
            if not entry_key:
                malformed_entries.append({"index": idx, "reason": "missing_or_invalid_path"})
            raw_display = entry.get("displayName")
            if (
                isinstance(raw_display, str)
                and raw_display.strip().lower() == expected_name_lower
                and (not has_valid_id or raw_id not in pre_add_repo_ids)
            ):
                suspicious_name_match = dict(entry)

        if matched_repo is not None:
            return _RepoRecheckResult(
                status="registered",
                reason="target_found_in_orca_repo_list",
                matched_repo=matched_repo,
            )

        for flag in ("truncated", "incomplete", "partial", "hasMore", "has_more"):
            if flag in recheck and recheck[flag] is not False:
                return _RepoRecheckResult(
                    status="unknown",
                    reason=f"recheck_incomplete_{flag}",
                    details={"field": flag, "value": recheck[flag]},
                )
        for cursor_key in ("nextCursor", "next_cursor", "cursor", "continuationToken", "continuation_token"):
            if cursor_key in recheck and recheck[cursor_key] not in (None, ""):
                return _RepoRecheckResult(
                    status="unknown",
                    reason=f"recheck_paginated_{cursor_key}",
                    details={"field": cursor_key},
                )
        for page_key in ("pageInfo", "page_info", "pagination"):
            if page_key in recheck and recheck[page_key] is not None:
                pi = recheck[page_key]
                if not isinstance(pi, dict):
                    return _RepoRecheckResult(
                        status="unknown",
                        reason=f"recheck_malformed_{page_key}",
                        details={"field": page_key, "type": type(pi).__name__},
                    )
                for subflag in ("hasNextPage", "has_next_page", "hasMore", "has_more", "truncated", "incomplete"):
                    if subflag in pi and pi[subflag] is not False:
                        return _RepoRecheckResult(
                            status="unknown",
                            reason=f"recheck_incomplete_{page_key}_{subflag}",
                            details={"field": f"{page_key}.{subflag}", "value": pi[subflag]},
                        )
                for subcursor in ("nextCursor", "next_cursor", "endCursor", "end_cursor"):
                    if subcursor in pi and pi[subcursor] not in (None, ""):
                        return _RepoRecheckResult(
                            status="unknown",
                            reason=f"recheck_paginated_{page_key}_{subcursor}",
                            details={"field": f"{page_key}.{subcursor}"},
                        )
        for count_key in ("totalCount", "total_count", "total", "count"):
            if count_key in recheck and recheck[count_key] is not None:
                reported = recheck[count_key]
                if isinstance(reported, bool) or not isinstance(reported, int) or reported != len(raw_repos):
                    return _RepoRecheckResult(
                        status="unknown",
                        reason=f"recheck_count_mismatch_{count_key}",
                        details={"field": count_key, "reported": reported, "actual": len(raw_repos)},
                    )
        for err_key in ("warnings", "errors", "partialErrors", "partial_errors"):
            if err_key in recheck and recheck[err_key]:
                return _RepoRecheckResult(
                    status="unknown",
                    reason=f"recheck_reported_{err_key}",
                    details={"field": err_key},
                )

        if malformed_entries:
            return _RepoRecheckResult(
                status="unknown",
                reason="recheck_malformed_repo_entries",
                details={"malformed_entries": malformed_entries[:10], "malformed_count": len(malformed_entries)},
            )
        if suspicious_name_match is not None:
            return _RepoRecheckResult(
                status="unknown",
                reason="recheck_new_repo_name_collision",
                details={"candidate_repo": suspicious_name_match},
            )
        missing_known = sorted(pre_add_repo_ids - seen_repo_ids)
        if missing_known:
            return _RepoRecheckResult(
                status="unknown",
                reason="recheck_missing_previously_known_repos",
                details={"missing_repo_ids": missing_known},
            )

        return _RepoRecheckResult(
            status="confirmed_unregistered",
            reason="recheck_confirmed_not_registered",
            details={"checked_repo_count": len(raw_repos)},
        )

    def _build_preserved_registration_error(
        self,
        *,
        validated_name: str,
        resolved_target: Path,
        verified_head: str,
        registration_outcome: Literal["unknown", "registered_after_reply_failure"],
        summary: str,
        recheck_status: str,
        recheck_reason: str,
        original_error: Exception | None = None,
        recheck_error: dict[str, Any] | None = None,
        matched_repo: dict[str, Any] | None = None,
        extra_details: dict[str, Any] | None = None,
    ) -> AmbiguousProjectRegistrationError:
        recovery_steps = [
            "Do not blindly retry create_project or 'orca repo add'.",
            "Inspect Orca registry state via list_projects ('orca repo list --environment local --json').",
            (
                f"Recover safely via adopt_project('{resolved_target}') "
                f"('orca_projects.py adopt --path \"{resolved_target}\"') to reuse an applied registration "
                "or safely register the preserved repository without modifying HEAD or files."
            ),
        ]
        recovery_action = " ".join(recovery_steps)
        if registration_outcome == "registered_after_reply_failure":
            message = (
                f"{summary} Recheck confirmed '{validated_name}' is already registered in Orca. "
                f"Preserved '{resolved_target}' and HEAD '{verified_head}' intact (no rollback, no blind retry). "
                f"Recovery: {recovery_action}"
            )
        else:
            message = (
                f"{summary} Registration outcome for '{validated_name}' is unknown ({recheck_reason}); "
                f"preserved '{resolved_target}' and HEAD '{verified_head}' intact (no rollback, no blind retry). "
                f"Recovery: {recovery_action}"
            )

        details: dict[str, Any] = {
            "registration_outcome": registration_outcome,
            "directory_preserved": True,
            "rollback_performed": False,
            "blind_retry_performed": False,
            "preserved_path": str(resolved_target),
            "verified_head": verified_head,
            "recheck_status": recheck_status,
            "recheck_reason": recheck_reason,
            "recovery_action": recovery_action,
            "recovery_steps": recovery_steps,
        }
        if original_error is not None:
            details["original_error"] = {
                "type": type(original_error).__name__,
                "code": getattr(original_error, "code", None),
                "message": str(original_error),
            }
            if isinstance(original_error, ProjectOperationError) and original_error.details:
                details["original_error"]["details"] = original_error.details
        if recheck_error is not None:
            details["recheck_error"] = recheck_error
        if matched_repo is not None:
            details["matched_repo"] = matched_repo
        if extra_details:
            details.update(extra_details)

        return AmbiguousProjectRegistrationError(message, details=details)

    def create_project(
        self,
        name: str,
        *,
        initial_branch: str = DEFAULT_INITIAL_BRANCH,
        select_as_default: bool = False,
    ) -> dict[str, Any]:
        """Explicitly create a brand-new Git repo under `projects_base`, commit & verify HEAD, then register in Orca."""
        validated_name = validate_project_name(name)
        validated_branch = validate_branch_name(initial_branch)
        cfg = self.load_config()
        base = self._require_usable_projects_base(cfg)

        target = base / validated_name
        if len(str(target)) > MAX_NEW_REPO_PATH_LENGTH:
            raise InvalidProjectNameError(
                f"Target repository path exceeds the {MAX_NEW_REPO_PATH_LENGTH}-character Windows safety budget: {target}"
            )
        resolved_target = validate_windows_local_path(target, role="new project")
        if resolved_target.parent != base:
            raise InvalidProjectPathError(
                f"New project path '{resolved_target}' must be a direct child of projects base '{base}'."
            )
        _ensure_safe_project_location(
            resolved_target,
            role="new project",
            runtime_root=self.runtime_root,
            config_path=self.config_path,
            state_root=self.state_root,
            env=self.orca_env_overrides,
        )

        # Case-insensitive disk collision check BEFORE any mutation: never touch existing Git/non-Git directories!
        wanted_lower = validated_name.lower()
        existing_child: Path | None = None
        if resolved_target.exists() or _is_reparse_entry(resolved_target):
            existing_child = resolved_target
        else:
            for item in base.iterdir():
                if item.name.lower() == wanted_lower:
                    existing_child = item
                    break

        if existing_child is not None:
            if _is_reparse_entry(existing_child):
                raise InvalidProjectPathError(
                    f"Existing entry '{existing_child}' in projects base is a symlink or reparse point; refusing to touch."
                )
            try:
                insp = inspect_local_directory(
                    existing_child,
                    git_executable=self.git_executable,
                    base_env=self.orca_env_overrides,
                    timeout=self.git_timeout_seconds,
                    runtime_root=self.runtime_root,
                    excluded_roots=(base,),
                )
            except GitUnavailableError as git_err:
                raise ExistingProjectNotModifiedError(
                    f"Cannot create new repository '{validated_name}': '{existing_child}' already exists on disk "
                    "(contains '.git', Git CLI currently unavailable). Existing files were not modified or committed.",
                    details={"path": str(existing_child), "git_unavailable": str(git_err)},
                ) from git_err
            raise ExistingProjectNotModifiedError(
                f"Cannot create new repository '{validated_name}': '{existing_child}' already exists on disk "
                f"({insp.state}). Existing files were not modified or committed; use adopt_project if you intend to adopt it.",
                details={"existing_entry": insp.to_dict()},
            )

        # Check Orca reachability & name/path conflicts BEFORE touching disk!
        snapshot = self.list_projects()
        pre_add_repo_ids = frozenset(
            str(entry["repo_id"])
            for entry in snapshot["projects"]
            if isinstance(entry.get("repo_id"), str) and entry["repo_id"]
        )
        target_key = canonical_windows_path_key(resolved_target)
        for entry in snapshot["projects"]:
            if canonical_windows_path_key(entry["path"]) == target_key:
                raise ProjectConflictError(
                    f"Target path '{resolved_target}' is already registered in Orca ({entry['project_id']}, "
                    f"availability={entry['availability']}).",
                    details={"conflicting_project": entry},
                )
            if str(entry["display_name"]).lower() == wanted_lower:
                raise ProjectConflictError(
                    f"A project named '{entry['display_name']}' is already registered in Orca at '{entry['path']}' "
                    f"({entry['project_id']}, availability={entry['availability']}). Choose a distinct name or relocate/adopt it.",
                    details={"conflicting_project": entry},
                )

        # Enforce switching gate BEFORE creating directories or registering in Orca if `select_as_default=True`.
        if select_as_default:
            self._check_switching_gate_for_target(cfg, "__new_repo__", str(resolved_target))

        # Verify Git CLI availability before creating any directory on disk.
        resolve_git_executable(
            self.git_executable,
            base_env=self.orca_env_overrides,
            cwd=base,
            runtime_root=self.runtime_root,
            excluded_roots=(base,),
            timeout=min(self.git_timeout_seconds, 10.0),
        )

        # Step 1: Create single shared project directory (no per-agent subdirectories).
        try:
            resolved_target.mkdir(parents=False, exist_ok=False)
        except FileExistsError as error:
            raise ExistingProjectNotModifiedError(
                f"Target directory '{resolved_target}' already exists; refusing to overwrite."
            ) from error
        except OSError as error:
            raise InvalidProjectPathError(
                f"Failed to create new project directory '{resolved_target}' ({type(error).__name__})."
            ) from error

        # Step 2: Initialize Git, create initial empty commit, and verify 40-hex HEAD BEFORE calling Orca.
        verified_head: str | None = None
        creation_manifest: _CreatedRepoManifest | None = None
        try:
            init_proc = _run_git(
                ["init", "-b", validated_branch],
                cwd=resolved_target,
                ceiling_dir=base,
                git_executable=self.git_executable,
                timeout=self.git_timeout_seconds,
                base_env=self.orca_env_overrides,
                runtime_root=self.runtime_root,
                excluded_roots=(base,),
            )
            if init_proc.returncode != 0:
                raise GitInitializationError(
                    f"git init failed for '{resolved_target}': {init_proc.stderr.strip()[:300]}"
                )

            name_cfg = _run_git(
                ["config", "--get", "user.name"],
                cwd=resolved_target,
                ceiling_dir=base,
                git_executable=self.git_executable,
                timeout=self.git_timeout_seconds,
                base_env=self.orca_env_overrides,
                runtime_root=self.runtime_root,
                excluded_roots=(base,),
            )
            email_cfg = _run_git(
                ["config", "--get", "user.email"],
                cwd=resolved_target,
                ceiling_dir=base,
                git_executable=self.git_executable,
                timeout=self.git_timeout_seconds,
                base_env=self.orca_env_overrides,
                runtime_root=self.runtime_root,
                excluded_roots=(base,),
            )
            commit_cmd: list[str] = ["-c", "commit.gpgsign=false"]
            if name_cfg.returncode != 0 or not name_cfg.stdout.strip():
                commit_cmd.extend(["-c", "user.name=Agent Bridge"])
            if email_cfg.returncode != 0 or not email_cfg.stdout.strip():
                commit_cmd.extend(["-c", "user.email=agent-bridge@localhost"])
            commit_cmd.extend(["commit", "--allow-empty", "-m", "Initial commit"])

            commit_proc = _run_git(
                commit_cmd,
                cwd=resolved_target,
                ceiling_dir=base,
                git_executable=self.git_executable,
                timeout=self.git_timeout_seconds,
                base_env=self.orca_env_overrides,
                runtime_root=self.runtime_root,
                excluded_roots=(base,),
            )
            if commit_proc.returncode != 0:
                raise GitInitializationError(
                    f"Initial Git commit failed for '{resolved_target}': {commit_proc.stderr.strip()[:300]}"
                )

            head_proc = _run_git(
                ["rev-parse", "--verify", "HEAD^{commit}"],
                cwd=resolved_target,
                ceiling_dir=base,
                git_executable=self.git_executable,
                timeout=self.git_timeout_seconds,
                base_env=self.orca_env_overrides,
                runtime_root=self.runtime_root,
                excluded_roots=(base,),
            )
            candidate_head = head_proc.stdout.strip().lower()
            if head_proc.returncode != 0 or not HEX40_RE.fullmatch(candidate_head):
                raise GitInitializationError(
                    f"Pre-registration HEAD verification failed for '{resolved_target}'."
                )
            branch_proc = _run_git(
                ["symbolic-ref", "--quiet", "--short", "HEAD"],
                cwd=resolved_target,
                ceiling_dir=base,
                git_executable=self.git_executable,
                timeout=self.git_timeout_seconds,
                base_env=self.orca_env_overrides,
                runtime_root=self.runtime_root,
                excluded_roots=(base,),
            )
            if branch_proc.returncode != 0 or branch_proc.stdout.strip() != validated_branch:
                raise GitInitializationError(
                    f"Pre-registration branch verification failed for '{resolved_target}'."
                )
            assert_no_per_agent_directories(resolved_target)
            verified_head = candidate_head
            creation_manifest = _capture_created_repo_manifest(resolved_target, verified_head)

            if self._before_orca_register_hook is not None:
                self._before_orca_register_hook(resolved_target, verified_head)
        except Exception as error:
            rollback = _safe_rollback_created_project(resolved_target, manifest=creation_manifest)
            if not rollback.performed:
                rollback_details: dict[str, Any] = {
                    "preserved_path": str(resolved_target),
                    "verified_head": verified_head,
                    "directory_preserved": True,
                    "rollback_performed": False,
                    "rollback_skipped_reason": rollback.reason,
                    "unexpected_entries": list(rollback.unexpected_entries),
                    "modified_entries": list(rollback.modified_entries),
                    "recovery_action": (
                        f"Inspect '{resolved_target}' before removing or adopting it; unrelated or modified files "
                        "were preserved and not recursively removed."
                    ),
                }
                if isinstance(error, ProjectOperationError):
                    raise type(error)(
                        f"{error} Rollback was skipped ({rollback.reason}); '{resolved_target}' and unrelated/modified files were preserved.",
                        code=error.code,
                        details={**error.details, **rollback_details},
                    ) from error
                raise GitInitializationError(
                    f"New repository initialization failed before Orca registration ({type(error).__name__}: {error}). "
                    f"Rollback was skipped ({rollback.reason}); '{resolved_target}' and unrelated/modified files were preserved.",
                    details=rollback_details,
                ) from error
            if isinstance(error, ProjectOperationError):
                raise
            raise GitInitializationError(
                f"New repository initialization failed before Orca registration ({type(error).__name__}: {error})"
            ) from error

        # Step 3: Register in Orca ONLY after HEAD is verified!
        try:
            added = self.orca("repo", "add", "--path", str(resolved_target))
        except AmbiguousProjectRegistrationError as add_error:
            # Timeout: registration outcome in Orca is uncertain; preserve the valid new Git repo & HEAD on disk!
            raise self._build_preserved_registration_error(
                validated_name=validated_name,
                resolved_target=resolved_target,
                verified_head=verified_head,
                registration_outcome="unknown",
                summary=str(add_error),
                recheck_status="not_attempted_after_timeout",
                recheck_reason="repo_add_timeout",
                original_error=add_error,
            ) from add_error
        except OrcaRegistryError as add_error:
            # Perform ONE conservative read-only recheck (never blindly retry `repo add`).
            # Roll back ONLY if recheck cleanly confirms the repo is NOT registered AND no unrelated/modified files exist.
            recheck = self._recheck_repo_registration(
                target_key,
                pre_add_repo_ids=pre_add_repo_ids,
                expected_name_lower=wanted_lower,
            )
            if recheck.status == "registered":
                raise self._build_preserved_registration_error(
                    validated_name=validated_name,
                    resolved_target=resolved_target,
                    verified_head=verified_head,
                    registration_outcome="registered_after_reply_failure",
                    summary=str(add_error),
                    recheck_status=recheck.status,
                    recheck_reason=recheck.reason,
                    original_error=add_error,
                    matched_repo=recheck.matched_repo,
                ) from add_error
            if recheck.status != "confirmed_unregistered":
                raise self._build_preserved_registration_error(
                    validated_name=validated_name,
                    resolved_target=resolved_target,
                    verified_head=verified_head,
                    registration_outcome="unknown",
                    summary=str(add_error),
                    recheck_status=recheck.status,
                    recheck_reason=recheck.reason,
                    original_error=add_error,
                    recheck_error=recheck.recheck_error,
                    extra_details={"recheck_details": recheck.details} if recheck.details else None,
                ) from add_error

            rollback = _safe_rollback_created_project(resolved_target, manifest=creation_manifest)
            if not rollback.performed:
                recovery_action = (
                    f"Orca confirmed '{resolved_target}' was not registered, but rollback was skipped "
                    f"({rollback.reason}) to preserve unrelated or modified files. Inspect '{resolved_target}' "
                    f"and either recover with adopt_project('{resolved_target}') or move the files before retrying."
                )
                raise OrcaRegistryError(
                    f"{add_error} {recovery_action}",
                    code=add_error.code,
                    details={
                        **add_error.details,
                        "registration_outcome": "confirmed_unregistered",
                        "recheck_status": recheck.status,
                        "recheck_reason": recheck.reason,
                        "directory_preserved": True,
                        "rollback_performed": False,
                        "rollback_skipped_reason": rollback.reason,
                        "unexpected_entries": list(rollback.unexpected_entries),
                        "modified_entries": list(rollback.modified_entries),
                        "preserved_path": str(resolved_target),
                        "verified_head": verified_head,
                        "recovery_action": recovery_action,
                    },
                ) from add_error
            raise
        except Exception as add_error:
            raise self._build_preserved_registration_error(
                validated_name=validated_name,
                resolved_target=resolved_target,
                verified_head=verified_head,
                registration_outcome="unknown",
                summary=f"Unexpected error during Orca repo add ({type(add_error).__name__}: {add_error}).",
                recheck_status="not_attempted_after_unexpected_error",
                recheck_reason=f"unexpected_{type(add_error).__name__}",
                original_error=add_error,
            ) from add_error

        repo_obj = added.get("repo") if isinstance(added.get("repo"), dict) else {}
        repo_id = str(repo_obj.get("id") or "")
        if (
            not repo_id
            or repo_obj.get("kind") != "git"
            or canonical_windows_path_key(str(repo_obj.get("path") or "")) != target_key
        ):
            raise self._build_preserved_registration_error(
                validated_name=validated_name,
                resolved_target=resolved_target,
                verified_head=verified_head,
                registration_outcome="unknown",
                summary="Orca repo add returned a malformed or mismatched repository record.",
                recheck_status="not_attempted_after_malformed_add_reply",
                recheck_reason="malformed_repo_add_reply",
                extra_details={"orca_repo": repo_obj},
            )

        # Verify HEAD is unchanged after Orca registration and resolve full workspace identifiers.
        post_insp = inspect_local_directory(
            resolved_target,
            git_executable=self.git_executable,
            base_env=self.orca_env_overrides,
            timeout=self.git_timeout_seconds,
            runtime_root=self.runtime_root,
            excluded_roots=(base,),
        )
        if post_insp.state != "existing_git" or post_insp.git_head != verified_head:
            raise GitInitializationError(
                f"Post-registration HEAD mismatch on '{resolved_target}' "
                f"(expected {verified_head}, got {post_insp.git_head})."
            )
        assert_no_per_agent_directories(resolved_target)

        try:
            refreshed = self.list_projects()
        except ProjectOperationError as refresh_error:
            raise self._build_preserved_registration_error(
                validated_name=validated_name,
                resolved_target=resolved_target,
                verified_head=verified_head,
                registration_outcome="registered_after_reply_failure",
                summary=f"Orca repo add succeeded ({repo_id}), but post-registration project listing failed: {refresh_error}",
                recheck_status="registered",
                recheck_reason="post_registration_list_failed",
                original_error=refresh_error,
                matched_repo=repo_obj,
            ) from refresh_error
        created_entry = next(
            (e for e in refreshed["projects"] if e["repo_id"] == repo_id),
            None,
        )
        if created_entry is None or created_entry["availability"] != "available":
            raise self._build_preserved_registration_error(
                validated_name=validated_name,
                resolved_target=resolved_target,
                verified_head=verified_head,
                registration_outcome="registered_after_reply_failure",
                summary=f"Newly registered project '{validated_name}' ({repo_id}) did not resolve as an available Orca workspace.",
                recheck_status="registered",
                recheck_reason="post_registration_workspace_unavailable",
                matched_repo=repo_obj,
                extra_details={"created_entry": created_entry},
            )

        selected_default = False
        if select_as_default:
            cfg_latest = self.load_config()
            self._check_switching_gate_for_target(cfg_latest, repo_id, created_entry["path"])
            rec = self._entry_to_default_record(created_entry)
            _save_projects_config_atomic(
                self.config_path,
                ProjectsConfig(
                    schema_version=PROJECTS_CONFIG_SCHEMA_VERSION,
                    projects_base=cfg_latest.projects_base,
                    default_project=rec,
                ),
                root=self.config_root_guard,
                allowed_roots=self.allowed_config_roots,
            )
            selected_default = True
            created_entry = {**created_entry, "is_configured_default": True}

        return {
            "ok": True,
            "operation": "created_new_git_repo",
            "reused_existing_registration": False,
            "verified_head_before_registration": verified_head,
            "head_after_registration": post_insp.git_head,
            "head_preserved": True,
            "selected_as_default": selected_default,
            "project": created_entry,
        }

    def adopt_project(
        self,
        path: Path | str,
        *,
        expected_kind: ExpectedKind = "auto",
        select_as_default: bool = False,
        allow_name_conflict: bool = False,
    ) -> dict[str, Any]:
        """Safely adopt an existing Git repo or non-Git folder into Orca without modifying any files or commits."""
        if expected_kind not in ("auto", "git", "folder"):
            raise InvalidProjectNameError(f"Unsupported expected_kind: {expected_kind!r}")

        resolved_path = validate_windows_local_path(path, role="existing project")
        _ensure_safe_project_location(
            resolved_path,
            role="existing project",
            runtime_root=self.runtime_root,
            config_path=self.config_path,
            state_root=self.state_root,
            env=self.orca_env_overrides,
        )

        insp = inspect_local_directory(
            resolved_path,
            git_executable=self.git_executable,
            base_env=self.orca_env_overrides,
            timeout=self.git_timeout_seconds,
            runtime_root=self.runtime_root,
        )
        target_key = canonical_windows_path_key(resolved_path)

        if insp.state == "missing":
            # Check if this missing path is a disappeared registered project in Orca!
            snap = None
            with suppress(ProjectOperationError):
                snap = self.list_projects()
            if snap is not None:
                for entry in snap["projects"]:
                    if canonical_windows_path_key(entry["path"]) == target_key:
                        raise DisappearedProjectError(
                            entry["relocation_prompt"]
                            or f"Registered project '{entry['display_name']}' is missing at '{resolved_path}'; relocate it to its new existing directory.",
                            details={"project": entry},
                        )
            raise InvalidProjectPathError(
                f"Cannot adopt non-existent directory '{resolved_path}'. To create a brand-new Git project under projects_base, use create_project.",
                details={"path": str(resolved_path)},
            )

        if insp.state == "not_a_directory":
            raise InvalidProjectPathError(
                f"Cannot adopt '{resolved_path}': path is a file, not a directory.",
                details={"path": str(resolved_path)},
            )

        actual_kind: ProjectKind = "git" if insp.state == "existing_git" else "folder"
        if expected_kind != "auto" and expected_kind != actual_kind:
            raise ProjectKindMismatchError(
                f"Directory '{resolved_path}' is '{insp.state}' (kind='{actual_kind}'), which does not match "
                f"expected_kind='{expected_kind}'. Refusing to initialize Git or modify existing files.",
                details={"inspection": insp.to_dict(), "expected_kind": expected_kind},
            )

        cfg = self.load_config()
        snapshot = self.list_projects()

        existing_entry = next(
            (e for e in snapshot["projects"] if canonical_windows_path_key(e["path"]) == target_key),
            None,
        )

        if existing_entry is not None:
            if existing_entry["kind"] != actual_kind:
                raise ProjectKindMismatchError(
                    f"Path '{resolved_path}' is already registered in Orca as kind='{existing_entry['kind']}', "
                    f"but on disk it is kind='{actual_kind}'.",
                    details={"existing_project": existing_entry, "inspection": insp.to_dict()},
                )
            if existing_entry["availability"] == "tool_unavailable":
                reason = str(existing_entry.get("unavailable_reason") or "git_unavailable")
                raise GitUnavailableError(
                    existing_entry.get("unavailable_prompt")
                    or f"Registered Git project '{existing_entry['display_name']}' cannot be verified while Git CLI is unavailable.",
                    details={"project": existing_entry, "reason": reason, "action": _git_unavailable_action(reason)},
                )
            if existing_entry["availability"] != "available":
                raise DisappearedProjectError(
                    existing_entry["relocation_prompt"]
                    or f"Registered project '{existing_entry['display_name']}' is not currently available in Orca.",
                    details={"project": existing_entry},
                )
            if select_as_default:
                self._check_switching_gate_for_target(
                    cfg,
                    existing_entry["repo_id"],
                    existing_entry["path"],
                    target_project_id=existing_entry.get("project_id"),
                    target_setup_id=existing_entry.get("setup_id"),
                    target_workspace_id=existing_entry.get("workspace_id"),
                    target_workspace_identity_key=existing_entry.get("workspace_identity_key"),
                    target_kind=existing_entry.get("kind"),
                )

            reused = True
            adopted_entry = existing_entry
        else:
            folder_name_lower = resolved_path.name.lower()
            if not allow_name_conflict:
                for entry in snapshot["projects"]:
                    if str(entry["display_name"]).lower() == folder_name_lower:
                        raise ProjectConflictError(
                            f"Another project named '{entry['display_name']}' is already registered in Orca at "
                            f"'{entry['path']}' ({entry['project_id']}, availability={entry['availability']}).",
                            details={"conflicting_project": entry},
                        )

            if select_as_default:
                self._check_switching_gate_for_target(cfg, "__adopt_project__", str(resolved_path))

            add_args = ["repo", "add", "--path", str(resolved_path)]
            if actual_kind == "folder":
                add_args.extend(["--kind", "folder"])
            added = self.orca(*add_args)
            repo_obj = added.get("repo") if isinstance(added.get("repo"), dict) else {}
            repo_id = str(repo_obj.get("id") or "")
            if (
                not repo_id
                or repo_obj.get("kind") != actual_kind
                or canonical_windows_path_key(str(repo_obj.get("path") or "")) != target_key
            ):
                raise OrcaRegistryError(
                    f"Orca repo add returned mismatched path or kind for '{resolved_path}' (preventing parent-repo walk-up).",
                    details={"orca_repo": repo_obj, "expected_path": str(resolved_path), "expected_kind": actual_kind},
                )

            refreshed = self.list_projects()
            adopted_entry = next(
                (e for e in refreshed["projects"] if e["repo_id"] == repo_id),
                None,
            )
            if adopted_entry is None or adopted_entry["availability"] != "available":
                raise OrcaRegistryError(
                    f"Adopted project '{resolved_path}' ({repo_id}) did not resolve as an available Orca workspace."
                )
            reused = False

        # Verify zero Git HEAD or non-Git folder conversion side effects after adoption!
        post_insp = inspect_local_directory(
            resolved_path,
            git_executable=self.git_executable,
            base_env=self.orca_env_overrides,
            timeout=self.git_timeout_seconds,
            runtime_root=self.runtime_root,
        )
        if post_insp.state != insp.state or post_insp.git_head != insp.git_head or post_insp.unborn_head != insp.unborn_head:
            raise ProjectOperationError(
                f"Integrity check failed after adopting '{resolved_path}': Git state changed unexpectedly.",
                details={"before": insp.to_dict(), "after": post_insp.to_dict()},
            )

        selected_default = False
        if select_as_default:
            cfg_latest = self.load_config()
            self._check_switching_gate_for_target(
                cfg_latest,
                adopted_entry["repo_id"],
                adopted_entry["path"],
                target_project_id=adopted_entry.get("project_id"),
                target_setup_id=adopted_entry.get("setup_id"),
                target_workspace_id=adopted_entry.get("workspace_id"),
                target_workspace_identity_key=adopted_entry.get("workspace_identity_key"),
                target_kind=adopted_entry.get("kind"),
            )
            rec = self._entry_to_default_record(adopted_entry)
            _save_projects_config_atomic(
                self.config_path,
                ProjectsConfig(
                    schema_version=PROJECTS_CONFIG_SCHEMA_VERSION,
                    projects_base=cfg_latest.projects_base,
                    default_project=rec,
                ),
                root=self.config_root_guard,
                allowed_roots=self.allowed_config_roots,
            )
            selected_default = True
            adopted_entry = {**adopted_entry, "is_configured_default": True}

        operation = "adopted_existing_git_repo" if actual_kind == "git" else "adopted_existing_non_git_folder"
        return {
            "ok": True,
            "operation": operation,
            "reused_existing_registration": reused,
            "head_before": insp.git_head,
            "head_after": post_insp.git_head,
            "head_preserved": post_insp.git_head == insp.git_head,
            "selected_as_default": selected_default,
            "project": adopted_entry,
        }

    def set_default_project(self, selector: str) -> dict[str, Any]:
        """Select a registered available Orca project as the global default (subject to the Routing switching gate)."""
        query = selector.strip() if isinstance(selector, str) else ""
        if not query:
            raise InvalidProjectNameError("Provide a non-empty Orca project ID, repo ID, workspace ID, display name, or path.")

        cfg = self.load_config()
        snapshot = self.list_projects()
        query_path_key = ""
        if (":" in query and len(query) >= 3 and query[1] == ":") or "\\" in query or "/" in query:
            with suppress(Exception):
                query_path_key = canonical_windows_path_key(query)

        matches: list[dict[str, Any]] = []
        for entry in snapshot["projects"]:
            if (
                entry["project_id"] == query
                or entry["repo_id"] == query
                or entry.get("workspace_id") == query
                or (entry.get("workspace_identity_key") is not None and entry.get("workspace_identity_key") == query)
                or (entry.get("setup_id") is not None and entry.get("setup_id") == query)
                or (query_path_key and canonical_windows_path_key(entry["path"]) == query_path_key)
                or str(entry["display_name"]).lower() == query.lower()
                or entry["mcp_project_slug"].lower() == query.lower()
            ):
                matches.append(entry)

        if not matches:
            raise InvalidProjectNameError(
                f"No registered Orca project matched '{query}'. Register it first via create_project or adopt_project."
            )
        if len(matches) > 1:
            raise ProjectConflictError(
                f"Project selector '{query}' matched {len(matches)} registered Orca projects; pass an exact project_id or repo_id.",
                details={"matches": [m["project_id"] for m in matches]},
            )

        chosen = matches[0]
        if chosen["availability"] == "tool_unavailable":
            reason = str(chosen.get("unavailable_reason") or "git_unavailable")
            raise GitUnavailableError(
                chosen.get("unavailable_prompt")
                or f"Git project '{chosen['display_name']}' cannot be selected while Git CLI is unavailable.",
                details={"project": chosen, "reason": reason, "action": _git_unavailable_action(reason)},
            )
        if chosen["availability"] != "available":
            raise DisappearedProjectError(
                chosen["relocation_prompt"]
                or f"Project '{chosen['display_name']}' disappeared at '{chosen['path']}' and must be relocated before selection.",
                details={"project": chosen},
            )

        self._check_switching_gate_for_target(
            cfg,
            chosen["repo_id"],
            chosen["path"],
            target_project_id=chosen.get("project_id"),
            target_setup_id=chosen.get("setup_id"),
            target_workspace_id=chosen.get("workspace_id"),
            target_workspace_identity_key=chosen.get("workspace_identity_key"),
            target_kind=chosen.get("kind"),
        )
        rec = self._entry_to_default_record(chosen)
        _save_projects_config_atomic(
            self.config_path,
            ProjectsConfig(
                schema_version=PROJECTS_CONFIG_SCHEMA_VERSION,
                projects_base=cfg.projects_base,
                default_project=rec,
            ),
            root=self.config_root_guard,
            allowed_roots=self.allowed_config_roots,
        )
        return {
            "ok": True,
            "default_project": rec.to_dict(),
            "project_switching_gated": not self.routing_accepted,
        }

    def relocate_project(self, disappeared_selector: str, new_path: Path | str) -> dict[str, Any]:
        """Relocate a disappeared registered Orca project to its existing new directory without modifying files."""
        query = disappeared_selector.strip() if isinstance(disappeared_selector, str) else ""
        if not query:
            raise InvalidProjectNameError("Provide the disappeared Orca project ID, repo ID, display name, or old path.")

        snapshot = self.list_projects()
        query_path_key = ""
        if (":" in query and len(query) >= 3 and query[1] == ":") or "\\" in query or "/" in query:
            with suppress(Exception):
                query_path_key = canonical_windows_path_key(query)

        exact_matches = [
            e
            for e in snapshot["projects"]
            if e["project_id"] == query
            or e["repo_id"] == query
            or (e.get("workspace_identity_key") is not None and e.get("workspace_identity_key") == query)
            or (e.get("setup_id") is not None and e.get("setup_id") == query)
        ]
        if len(exact_matches) == 1:
            target_entry = exact_matches[0]
        elif len(exact_matches) > 1:
            raise ProjectConflictError(
                f"Project selector '{query}' matched {len(exact_matches)} registered Orca projects; pass an exact project_id or repo_id.",
                details={"matches": [m["project_id"] for m in exact_matches]},
            )
        else:
            fallback_matches = [
                e
                for e in snapshot["projects"]
                if (query_path_key and canonical_windows_path_key(e["path"]) == query_path_key)
                or str(e["display_name"]).lower() == query.lower()
            ]
            if not fallback_matches:
                target_entry = None
            elif len(fallback_matches) > 1:
                raise ProjectConflictError(
                    f"Project selector '{query}' matched {len(fallback_matches)} registered Orca projects; pass an exact project_id or repo_id.",
                    details={"matches": [m["project_id"] for m in fallback_matches]},
                )
            else:
                target_entry = fallback_matches[0]
        if target_entry is None:
            raise InvalidProjectNameError(f"No registered Orca project matched '{query}'.")
        if target_entry["availability"] == "tool_unavailable":
            reason = str(target_entry.get("unavailable_reason") or "git_unavailable")
            raise GitUnavailableError(
                target_entry.get("unavailable_prompt")
                or (
                    f"Project '{target_entry['display_name']}' ({target_entry['project_id']}) has not disappeared; "
                    "Git CLI is currently unavailable. Restore Git availability and refresh or restart Agent Bridge "
                    "instead of relocating."
                ),
                details={"project": target_entry, "reason": reason, "action": _git_unavailable_action(reason)},
            )
        if target_entry["availability"] != "disappeared":
            raise ProjectConflictError(
                f"Project '{target_entry['display_name']}' ({target_entry['project_id']}) is still available at "
                f"'{target_entry['path']}'; relocation applies only to disappeared registered projects.",
                details={"project": target_entry},
            )

        expected: ExpectedKind = "folder" if target_entry["kind"] == "folder" else "git"
        adopted = self.adopt_project(
            new_path,
            expected_kind=expected,
            select_as_default=False,
            allow_name_conflict=True,
        )
        return {
            "ok": True,
            "operation": "relocated_disappeared_project",
            "previous_disappeared_project": {
                "project_id": target_entry["project_id"],
                "repo_id": target_entry["repo_id"],
                "old_path": target_entry["path"],
                "disappeared_reason": target_entry["disappeared_reason"],
            },
            "adopted": adopted["project"],
            "head_preserved": adopted["head_preserved"],
            "reused_existing_registration": adopted["reused_existing_registration"],
        }

    def open_branch_worktree(
        self,
        repo_id: str,
        worktree_name: str,
        *,
        base_branch: str | None = None,
        setup: Literal["run", "skip", "inherit"] = "skip",
    ) -> dict[str, Any]:
        """Open an independent Orca-managed branch worktree (`orca worktree create --repo id:<repoId> --no-parent`)."""
        rid = repo_id.strip()
        if not rid:
            raise InvalidProjectNameError("Provide a non-empty Orca repo_id.")
        wt_name = validate_project_name(worktree_name)
        args = [
            "worktree",
            "create",
            "--repo",
            f"id:{rid}",
            "--name",
            wt_name,
            "--no-parent",
            "--setup",
            setup,
        ]
        if base_branch is not None:
            args.extend(["--base-branch", validate_branch_name(base_branch)])
        res = self.orca(*args)
        wt = res.get("worktree") if isinstance(res.get("worktree"), dict) else res
        return {"ok": True, "worktree": wt}

    def remove_worktree(self, worktree_id: str, *, delete_branch: bool = True, force: bool = True) -> dict[str, Any]:
        """Remove a non-main Orca-managed Git branch worktree (`orca worktree rm`)."""
        wid = worktree_id.strip()
        if not wid or "::" not in wid:
            raise InvalidProjectNameError("Provide a full '<repoId>::<path>' Orca worktree ID.")
        args = ["worktree", "rm", "--worktree", f"id:{wid}"]
        if force:
            args.append("--force")
        if delete_branch:
            args.append("--delete-branch")
        res = self.orca(*args)
        return {"ok": True, "removed": res}


def _format_available_projects_hint(projects: Sequence[dict[str, Any]]) -> str:
    available = [p for p in projects if isinstance(p, dict) and p.get("availability") == "available"]
    if not available:
        return "No available registered Orca projects were found; register or adopt a project in Orca first."
    preview = ", ".join(
        f"{p.get('display_name') or p.get('mcp_project_slug')} ({p.get('project_id')})"
        for p in available[:10]
    )
    suffix = f" (+{len(available) - 10} more)" if len(available) > 10 else ""
    return f"Available registered Orca projects: {preview}{suffix}. Call list_orca_projects and re-select a valid project."


def validate_mcp_project_selector(raw: object) -> str:
    """Validate an MCP project selector string, strictly forbidding client-supplied filesystem paths."""
    if not isinstance(raw, str):
        raise InvalidProjectNameError("Project selector must be a non-empty string.")
    if "\x00" in raw or any(ord(ch) < 32 for ch in raw):
        raise InvalidProjectNameError("Project selector contains invalid control characters.")
    query = raw.strip()
    if not query or len(query) > 160:
        raise InvalidProjectNameError("Project selector must be 1 to 160 characters.")
    low = query.lower()
    if (
        low.startswith(("path:", "file:"))
        or re.match(r"^[a-zA-Z]:", query)
        or "\\" in query
        or "/" in query
        or query in {".", ".."}
        or ".." in query
    ):
        raise InvalidProjectPathError(
            "Filesystem paths are not accepted over MCP; choose a registered Orca project by "
            "project_id, repo_id, workspace_identity_key, or project name (call list_orca_projects)."
        )
    return query


def resolve_registered_project_from_snapshot(
    snapshot: dict[str, Any],
    selector: str,
) -> dict[str, Any]:
    """Resolve an MCP project selector against a live `list_projects()` snapshot (never accepting raw paths)."""
    query = validate_mcp_project_selector(selector)
    projects = snapshot.get("projects") if isinstance(snapshot.get("projects"), list) else []

    exact_id_matches: list[dict[str, Any]] = []
    for entry in projects:
        if not isinstance(entry, dict):
            continue
        if (
            entry.get("project_id") == query
            or entry.get("repo_id") == query
            or (entry.get("workspace_identity_key") is not None and entry.get("workspace_identity_key") == query)
            or (entry.get("setup_id") is not None and entry.get("setup_id") == query)
        ):
            exact_id_matches.append(entry)

    if len(exact_id_matches) == 1:
        chosen = exact_id_matches[0]
    elif len(exact_id_matches) > 1:
        raise ProjectConflictError(
            f"Project selector '{query}' matched multiple registered Orca projects; pass an exact project_id or repo_id.",
            details={"matches": [m.get("project_id") for m in exact_id_matches]},
        )
    else:
        q_low = query.lower()
        name_matches = [
            entry
            for entry in projects
            if isinstance(entry, dict)
            and (
                str(entry.get("mcp_project_slug") or "").lower() == q_low
                or str(entry.get("display_name") or "").lower() == q_low
            )
        ]
        if not name_matches:
            hint = _format_available_projects_hint(projects)
            raise InvalidProjectNameError(
                f"Unknown project '{query}'. {hint}",
                details={"selector": query, "available_count": sum(1 for p in projects if p.get("availability") == "available")},
            )
        if len(name_matches) > 1:
            choices = ", ".join(
                f"{m.get('display_name')} (project_id={m.get('project_id')}, repo_id={m.get('repo_id')})"
                for m in name_matches[:10]
            )
            raise ProjectConflictError(
                f"Project selector '{query}' is ambiguous ({len(name_matches)} matches: {choices}); "
                "re-select using an exact project_id or repo_id.",
                details={"matches": [m.get("project_id") for m in name_matches]},
            )
        chosen = name_matches[0]

    if chosen.get("availability") == "tool_unavailable":
        reason = str(chosen.get("unavailable_reason") or "git_unavailable")
        raise GitUnavailableError(
            chosen.get("unavailable_prompt")
            or (
                f"Git project '{chosen.get('display_name')}' ({chosen.get('project_id')}) cannot be verified "
                "because Git CLI is unavailable. Do not relocate it; restore Git availability and refresh or restart Agent Bridge."
            ),
            details={"project": chosen, "reason": reason, "action": _git_unavailable_action(reason)},
        )
    if (
        chosen.get("availability") != "available"
        or not chosen.get("workspace_selector")
        or not chosen.get("repo_id")
        or not chosen.get("workspace_id")
    ):
        raise DisappearedProjectError(
            chosen.get("relocation_prompt")
            or f"Project '{chosen.get('display_name')}' ({chosen.get('project_id')}) disappeared on disk; "
               "relocate it in Orca or select another available project.",
            details={"project": chosen},
        )
    return chosen


def _normalize_id_token(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _normalize_workspace_id_token(value: Any) -> str:
    return value.replace("\\", "/").strip().lower() if isinstance(value, str) else ""


def entry_matches_pinned_identity(
    entry: dict[str, Any],
    *,
    repo_id: str | None = None,
    project_id: str | None = None,
    setup_id: str | None = None,
    workspace_id: str | None = None,
    workspace_identity_key: str | None = None,
    workspace_selector: str | None = None,
    path: str | None = None,
    kind: str | None = None,
) -> bool:
    """Return True iff `entry` satisfies EVERY known stored Orca project/workspace identity field.

    Never allows a weaker field (such as path) to override a contradictory or missing durable ID.
    When durable IDs were genuinely never provided (for example legacy single-workspace path lookup),
    the provided fields constrain matching cleanly.
    """
    if not isinstance(entry, dict):
        return False

    exp_repo = _normalize_id_token(repo_id)
    exp_project = _normalize_id_token(project_id)
    exp_setup = _normalize_id_token(setup_id)
    exp_ws = _normalize_workspace_id_token(workspace_id)
    exp_ws_key = _normalize_id_token(workspace_identity_key)
    exp_path = canonical_windows_path_key(path) if path else ""
    exp_kind = _normalize_id_token(kind).lower()

    sel = _normalize_id_token(workspace_selector)
    if sel:
        low_sel = sel.lower()
        if low_sel.startswith("identity:"):
            sel_key = sel.split(":", 1)[1].strip()
            if sel_key:
                if exp_ws_key and exp_ws_key != sel_key:
                    return False
                if not exp_ws_key:
                    exp_ws_key = sel_key
        elif low_sel.startswith("id:"):
            sel_ws = _normalize_workspace_id_token(sel.split(":", 1)[1])
            if sel_ws:
                if exp_ws and exp_ws != sel_ws:
                    return False
                if not exp_ws:
                    exp_ws = sel_ws
        elif low_sel.startswith("path:"):
            sel_path = canonical_windows_path_key(sel.split(":", 1)[1])
            if sel_path:
                if exp_path and exp_path != sel_path:
                    return False
                if not exp_path:
                    exp_path = sel_path

    if not any((exp_repo, exp_project, exp_setup, exp_ws, exp_ws_key, exp_path, exp_kind)):
        return False

    cand_repo = _normalize_id_token(entry.get("repo_id"))
    cand_project = _normalize_id_token(entry.get("project_id"))
    cand_setup = _normalize_id_token(entry.get("setup_id"))
    cand_ws = _normalize_workspace_id_token(entry.get("workspace_id"))
    cand_ws_key = _normalize_id_token(entry.get("workspace_identity_key"))
    cand_path = canonical_windows_path_key(str(entry.get("path") or "")) if entry.get("path") else ""
    cand_kind = _normalize_id_token(entry.get("kind")).lower()
    is_available = entry.get("availability") == "available"

    if exp_repo and cand_repo != exp_repo:
        return False
    if exp_project and cand_project != exp_project:
        return False
    if exp_path and cand_path != exp_path:
        return False
    if exp_kind and cand_kind != exp_kind:
        return False

    has_repo_or_project_anchor = bool(exp_repo or exp_project)
    if exp_setup:
        if is_available or cand_setup or not has_repo_or_project_anchor:
            if cand_setup != exp_setup:
                return False
    if exp_ws:
        if is_available or cand_ws or not has_repo_or_project_anchor:
            if cand_ws != exp_ws:
                return False
    if exp_ws_key:
        if is_available or cand_ws_key or not has_repo_or_project_anchor:
            if cand_ws_key != exp_ws_key:
                return False

    return True


def match_project_by_pinned_identity(
    snapshot: dict[str, Any],
    *,
    repo_id: str | None = None,
    project_id: str | None = None,
    setup_id: str | None = None,
    workspace_id: str | None = None,
    workspace_identity_key: str | None = None,
    workspace_selector: str | None = None,
    path: str | None = None,
    kind: str | None = None,
) -> dict[str, Any] | None:
    """Locate a previously pinned Orca project inside a live `list_projects()` snapshot.

    Every known stored durable identity field constrains resolution conjunctively; a weaker
    match (such as path) never overrides a contradictory or missing stored ID. Returns None
    if zero or multiple entries satisfy the constraints.
    """
    projects = snapshot.get("projects") if isinstance(snapshot.get("projects"), list) else []
    matches = [
        entry
        for entry in projects
        if isinstance(entry, dict)
        and entry_matches_pinned_identity(
            entry,
            repo_id=repo_id,
            project_id=project_id,
            setup_id=setup_id,
            workspace_id=workspace_id,
            workspace_identity_key=workspace_identity_key,
            workspace_selector=workspace_selector,
            path=path,
            kind=kind,
        )
    ]
    return matches[0] if len(matches) == 1 else None


def validate_startup_projects_config(
    config_path: Path,
    *,
    runtime_root: Path,
    configured_workspace: Path | None,
    allowed_config_roots: Sequence[Path] | None = None,
    routing_accepted: bool = ROUTING_PROJECT_SWITCHING_ACCEPTED,
) -> tuple[ProjectsConfig, Path | None]:
    """Pre-mutation startup check for `projects-config.json` and the Routing project-switching gate.

    Returns `(loaded_config, resolved_workspace_or_none)`:
    - Validates `projects-config.json` read-only (non-reparse, valid JSON/schema) when present.
    - Refuses startup (`ProjectSwitchingGatedError` / `DisappearedProjectError`) if:
      - both `BRIDGE_TEXT_WORKSPACE` and `default_project` are set to different workspaces while
        `routing_accepted` is False; or
      - `BRIDGE_TEXT_WORKSPACE` is unset and `default_project` is configured, but its directory/Git metadata
        has disappeared on disk (prompting relocation).
    """
    cfg = load_projects_config_readonly(
        config_path,
        root=None if allowed_config_roots is not None else runtime_root,
        allowed_roots=allowed_config_roots,
    )
    if cfg.default_project is None:
        return cfg, configured_workspace

    default_path_raw = cfg.default_project.path
    default_key = canonical_windows_path_key(default_path_raw)

    if configured_workspace is not None:
        ws_key = canonical_windows_path_key(configured_workspace)
        if ws_key != default_key and not routing_accepted:
            raise ProjectSwitchingGatedError(
                f"Configured default_project '{cfg.default_project.display_name}' ({default_path_raw}) "
                f"differs from BRIDGE_TEXT_WORKSPACE ({configured_workspace}); project switching is gated "
                "until Checklist Items 3 & 4 (Routing) are accepted."
            )
        return cfg, configured_workspace

    # `BRIDGE_TEXT_WORKSPACE` omitted while `default_project` is configured in `projects-config.json`:
    # verify the configured default project has not disappeared before any state mutation!
    insp = inspect_local_directory(default_path_raw)
    if insp.state != ("existing_git" if cfg.default_project.kind == "git" else "existing_non_git"):
        reason = "path_missing" if insp.state == "missing" else insp.state
        raise DisappearedProjectError(
            _build_relocation_prompt(
                cfg.default_project.display_name,
                cfg.default_project.project_id,
                default_path_raw,
                reason,
            )
        )
    return cfg, insp.path


def _write_cli_json(payload: Any, *, indent: int | None = 2) -> None:
    """Code-page independent CLI receipt (shared `user_config.write_cli_json`)."""
    _load_sibling_module("user_config").write_cli_json(payload, indent=indent)


def _cli_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Manage Orca-backed projects base, listing, new Git repo creation, safe adoption, and default selection."
    )
    parser.add_argument(
        "--orca-exe",
        default=os.environ.get("BRIDGE_ORCA_EXE") or os.environ.get("ORCA_CLI_COMMAND") or "",
        help="Absolute local path to orca.exe (defaults to BRIDGE_ORCA_EXE, user-config, or safe auto-discovery).",
    )
    parser.add_argument(
        "--user-config",
        default=os.environ.get("BRIDGE_USER_CONFIG", ""),
        help="Optional path to per-user user-config.json.",
    )
    parser.add_argument(
        "--state-dir",
        default=os.environ.get("BRIDGE_STATE_DIR", ""),
        help="Optional per-user external state directory (stores fixed-text/projects-config.json and orders.sqlite3).",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("BRIDGE_PROJECTS_CONFIG", ""),
        help="Optional path to projects-config.json (defaults to <state-dir>/fixed-text/projects-config.json).",
    )
    parser.add_argument(
        "--active-workspace",
        default=os.environ.get("BRIDGE_TEXT_WORKSPACE", ""),
        help="Optional active runtime workspace path for project-switching gate checks.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_base = sub.add_parser("set-base", help="Configure the default projects base directory.")
    p_base.add_argument("--path", help="Absolute Windows directory path (defaults to %%USERPROFILE%%\\Projects).")
    p_base.add_argument("--no-create", action="store_true", help="Fail if the base directory does not already exist.")

    sub.add_parser("list", help="List registered local Orca projects, availability, and configured base/default.")

    p_create = sub.add_parser("create", help="Explicitly create a new Git repo under projects_base and register in Orca.")
    p_create.add_argument("--name", required=True, help="New project folder name inside projects_base.")
    p_create.add_argument("--branch", default=DEFAULT_INITIAL_BRANCH, help="Initial branch name (default: main).")
    p_create.add_argument("--select-default", action="store_true", help="Also set as initial global default project.")

    p_adopt = sub.add_parser("adopt", help="Safely adopt an existing Git repo or non-Git folder into Orca.")
    p_adopt.add_argument("--path", required=True, help="Existing local Windows directory path.")
    p_adopt.add_argument("--kind", choices=("auto", "git", "folder"), default="auto")
    p_adopt.add_argument("--select-default", action="store_true", help="Also set as initial global default project.")
    p_adopt.add_argument("--allow-name-conflict", action="store_true")

    p_def = sub.add_parser("select-default", help="Select a registered available Orca project as global default.")
    p_def.add_argument("--project", required=True, help="Orca project_id, repo_id, workspace_id, display name, or path.")

    p_rel = sub.add_parser("relocate", help="Relocate a disappeared registered Orca project to its new folder path.")
    p_rel.add_argument("--project", required=True, help="Disappeared Orca project_id, repo_id, name, or old path.")
    p_rel.add_argument("--new-path", required=True, help="Existing relocated Windows directory path.")

    args = parser.parse_args(argv)
    resolved_orca = str(args.orca_exe).strip() if args.orca_exe else ""
    resolved_state_root: Path | None = None
    resolved_cfg_path: Path | None = Path(args.config) if args.config else None

    if args.user_config and str(args.user_config).strip():
        try:
            uc_mod = _load_sibling_module("user_config")
            ucfg = uc_mod.load_user_config_readonly(args.user_config, must_exist=True)
        except Exception as error:
            err = ProjectsConfigError(f"Invalid --user-config: {error}")
            _write_cli_json(err.to_dict(), indent=None)
            return 2
        resolved_state_root = ucfg.resolved_state_dir
        if resolved_cfg_path is None:
            resolved_cfg_path = ucfg.resolved_projects_config
        if not resolved_orca and ucfg.orca_exe:
            resolved_orca = ucfg.orca_exe

    if args.state_dir and str(args.state_dir).strip():
        resolved_state_root = validate_windows_local_path(args.state_dir, role="state directory")
        if resolved_cfg_path is None:
            resolved_cfg_path = resolved_state_root / "fixed-text" / "projects-config.json"

    if not resolved_orca:
        with suppress(Exception):
            uc_mod = _load_sibling_module("user_config")
            discovered = uc_mod.discover_orca_executable(runtime_root=_RUNTIME_ROOT)
            if discovered is not None:
                resolved_orca = str(discovered)

    if not resolved_orca:
        err = InvalidProjectPathError(
            "No local Orca CLI executable was found automatically. Set --orca-exe or BRIDGE_ORCA_EXE to your local orca.exe path."
        )
        _write_cli_json(err.to_dict(), indent=None)
        return 2

    effective_orders_db = (
        (resolved_state_root / "fixed-text" / "orders.sqlite3")
        if resolved_state_root is not None
        else (_RUNTIME_ROOT / ".state" / "fixed-text" / "orders.sqlite3")
    )

    try:
        registry = ProjectRegistry(
            resolved_orca,
            config_path=resolved_cfg_path,
            state_root=resolved_state_root,
            active_workspace=args.active_workspace or None,
            orders_db=effective_orders_db,
        )
        if args.command == "set-base":
            out = registry.set_projects_base(args.path, create_if_missing=not args.no_create)
        elif args.command == "list":
            out = registry.list_projects()
        elif args.command == "create":
            out = registry.create_project(
                args.name,
                initial_branch=args.branch,
                select_as_default=args.select_default,
            )
        elif args.command == "adopt":
            out = registry.adopt_project(
                args.path,
                expected_kind=args.kind,
                select_as_default=args.select_default,
                allow_name_conflict=args.allow_name_conflict,
            )
        elif args.command == "select-default":
            out = registry.set_default_project(args.project)
        elif args.command == "relocate":
            out = registry.relocate_project(args.project, args.new_path)
        else:
            raise ProjectOperationError(f"Unsupported command: {args.command}")
        _write_cli_json(out)
        return 0
    except ProjectOperationError as error:
        _write_cli_json(error.to_dict())
        return 2


if __name__ == "__main__":
    sys.exit(_cli_main())
