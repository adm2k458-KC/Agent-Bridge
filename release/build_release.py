#!/usr/bin/env python3
"""Deterministic per-user Windows release ZIP builder for Agent Bridge."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import zipfile

sys.dont_write_bytecode = True

RELEASE_VERSION = "1.0.0-rc.2"
DEFAULT_ARCHIVE_NAME = f"AgentBridge-{RELEASE_VERSION}.zip"
ROOT_ENTRYPOINT = "AgentBridge.cmd"
README_ARCHIVE_NAME = "README.md"
DETERMINISTIC_ZIP_DATETIME = (2026, 1, 1, 0, 0, 0)
DETERMINISTIC_EXTERNAL_ATTR = 0o644 << 16

# Exact 19 production runtime files (matching QA11 payload/bridge excluding personal README).
PRODUCTION_ALLOWLIST: tuple[str, ...] = (
    "AgentBridge.cmd",
    "automatic_delivery.py",
    "browser_delivery.py",
    "completion_outbox.py",
    "delivery_monitor.py",
    "init-user.ps1",
    "orca_projects.py",
    "quota_status.py",
    "requirements-browser.txt",
    "requirements.txt",
    "result_receipt.py",
    "server.py",
    "start-tray.ps1",
    "start-user.cmd",
    "start-user.ps1",
    "text_continuation.py",
    "text_orders.py",
    "tray_status_ui.py",
    "user_config.py",
)


class ReleaseBuildError(ValueError):
    """Raised when release inputs or constraints fail validation."""


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path itself is a symlink or Windows reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(file_attrs & reparse_flag)


def display_path(path: Path, base: Path) -> str:
    """Format path relative to base without leaking host-specific outer paths."""
    try:
        rel = path.resolve().relative_to(base.resolve())
        text = rel.as_posix()
        return "." if text == "" else text
    except ValueError:
        return f"<external>/{path.name}"


def _validate_archive_entry_name(name: str) -> None:
    if not name or name.strip() != name:
        raise ReleaseBuildError(f"Invalid archive entry name: {name!r}")
    if "\\" in name or name.startswith("/") or name.endswith("/"):
        raise ReleaseBuildError(f"Archive entry must be a clean POSIX relative file path: {name!r}")
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ReleaseBuildError(f"Archive entry contains disallowed path segment: {name!r}")


def _validate_regular_file(path: Path, label: str) -> None:
    if not path.exists():
        raise ReleaseBuildError(f"Missing required {label}: {path.name}")
    if is_reparse_or_symlink(path):
        raise ReleaseBuildError(f"Refusing symlink or reparse point for {label}: {path.name}")
    if not path.is_file():
        raise ReleaseBuildError(f"Expected regular file for {label}: {path.name}")
    if path.stat().st_size <= 0:
        raise ReleaseBuildError(f"Refusing empty file for {label}: {path.name}")


def _same_target(a: Path, b: Path) -> bool:
    if a.exists() and b.exists():
        try:
            return os.path.samefile(a, b)
        except OSError:
            pass
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def _atomic_write_bytes(dest: Path, payload: bytes) -> None:
    tmp_path = dest.with_name(f".{dest.name}.tmp-{os.getpid()}")
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def build_release(
    *,
    output_dir: Path,
    source_root: Path | None = None,
    readme_path: Path | None = None,
    archive_name: str = DEFAULT_ARCHIVE_NAME,
) -> dict[str, object]:
    """Build a deterministic clean per-user release ZIP and SHA-256 sidecar."""
    root = (source_root if source_root is not None else Path(__file__).resolve().parents[1]).resolve()
    if not root.exists() or not root.is_dir():
        raise ReleaseBuildError("Source root directory does not exist.")
    if is_reparse_or_symlink(root):
        raise ReleaseBuildError("Refusing symlink or reparse-point source root.")

    if not archive_name or "/" in archive_name or "\\" in archive_name or not archive_name.lower().endswith(".zip"):
        raise ReleaseBuildError(f"Invalid archive filename (must be a plain .zip filename): {archive_name!r}")

    if len(PRODUCTION_ALLOWLIST) != 19 or len(set(PRODUCTION_ALLOWLIST)) != 19:
        raise ReleaseBuildError("Internal allowlist integrity error: expected exactly 19 unique production files.")
    if ROOT_ENTRYPOINT not in PRODUCTION_ALLOWLIST:
        raise ReleaseBuildError(f"Root entrypoint {ROOT_ENTRYPOINT} is missing from allowlist.")
    if README_ARCHIVE_NAME in PRODUCTION_ALLOWLIST:
        raise ReleaseBuildError("Private root README.md must not appear in PRODUCTION_ALLOWLIST.")

    resolved_readme = (readme_path if readme_path is not None else (root / "release" / "README.md"))
    if not resolved_readme.exists():
        raise ReleaseBuildError(
            "Missing release README (expected release/README.md or explicit --readme fixture path)."
        )
    _validate_regular_file(resolved_readme, "release README")

    private_runbook = root / "README.md"
    if _same_target(resolved_readme, private_runbook):
        raise ReleaseBuildError("Refusing to package private root runbook README.md as release README.")

    out_dir = Path(output_dir)
    if out_dir.exists() and is_reparse_or_symlink(out_dir):
        raise ReleaseBuildError("Refusing symlink or reparse-point output directory.")
    if _same_target(out_dir, root):
        raise ReleaseBuildError("Refusing to write release artifacts directly into production source root.")

    entry_sources: dict[str, Path] = {}
    for rel_name in PRODUCTION_ALLOWLIST:
        _validate_archive_entry_name(rel_name)
        src_file = root / Path(rel_name)
        _validate_regular_file(src_file, f"production file {rel_name}")
        entry_sources[rel_name] = src_file

    _validate_archive_entry_name(README_ARCHIVE_NAME)
    entry_sources[README_ARCHIVE_NAME] = resolved_readme

    sorted_names = sorted(entry_sources.keys())
    if len(sorted_names) != 20:
        raise ReleaseBuildError(f"Expected exactly 20 archive entries, got {len(sorted_names)}.")

    buf = io.BytesIO()
    entry_digests: dict[str, str] = {}
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, allowZip64=False) as zf:
        for arcname in sorted_names:
            raw_bytes = entry_sources[arcname].read_bytes()
            entry_digests[arcname] = hashlib.sha256(raw_bytes).hexdigest().lower()

            zinfo = zipfile.ZipInfo(filename=arcname, date_time=DETERMINISTIC_ZIP_DATETIME)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zinfo.create_system = 0
            zinfo.create_version = 20
            zinfo.extract_version = 20
            zinfo.flag_bits = 0 if arcname.isascii() else 0x800
            zinfo.internal_attr = 0
            zinfo.external_attr = DETERMINISTIC_EXTERNAL_ATTR
            zinfo.extra = b""
            zinfo.comment = b""
            zf.writestr(zinfo, raw_bytes, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)

    zip_bytes = buf.getvalue()
    zip_sha256 = hashlib.sha256(zip_bytes).hexdigest().lower()

    out_dir.mkdir(parents=True, exist_ok=True)
    if is_reparse_or_symlink(out_dir):
        raise ReleaseBuildError("Refusing symlink or reparse-point output directory.")

    archive_path = out_dir / archive_name
    sha256_name = f"{archive_name}.sha256"
    sha256_path = out_dir / sha256_name
    sha256_line = f"{zip_sha256}  {archive_name}\n".encode("ascii")

    _atomic_write_bytes(archive_path, zip_bytes)
    _atomic_write_bytes(sha256_path, sha256_line)

    return {
        "ok": True,
        "version": RELEASE_VERSION,
        "archive_name": archive_name,
        "archive_path": display_path(archive_path, root),
        "sha256_name": sha256_name,
        "sha256_path": display_path(sha256_path, root),
        "sha256": zip_sha256,
        "size_bytes": len(zip_bytes),
        "file_count": len(sorted_names),
        "root_entry": ROOT_ENTRYPOINT,
        "readme_source": display_path(resolved_readme, root),
        "entries": sorted_names,
        "entry_sha256": entry_digests,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=f"Build deterministic Windows per-user Agent Bridge {RELEASE_VERSION} release ZIP and SHA-256."
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Target directory for the release .zip archive and .sha256 file.",
    )
    parser.add_argument(
        "--source-root",
        default="",
        help="Optional pilots/mammouth-orca source root (defaults to parent of release/).",
    )
    parser.add_argument(
        "--readme",
        default="",
        help="Optional release README path mapped to README.md (defaults to release/README.md).",
    )
    parser.add_argument(
        "--archive-name",
        default=DEFAULT_ARCHIVE_NAME,
        help=f"Output ZIP filename (default: {DEFAULT_ARCHIVE_NAME}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    src_root = Path(args.source_root) if args.source_root else Path(__file__).resolve().parents[1]
    readme_override = Path(args.readme) if args.readme else None
    try:
        receipt = build_release(
            output_dir=Path(args.output_dir),
            source_root=src_root,
            readme_path=readme_override,
            archive_name=args.archive_name,
        )
    except (ReleaseBuildError, OSError) as exc:
        err_payload = {"ok": False, "version": RELEASE_VERSION, "error": str(exc)}
        sys.stderr.write(json.dumps(err_payload, ensure_ascii=True) + "\n")
        return 2

    sys.stdout.write(json.dumps(receipt, indent=2, ensure_ascii=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
