#!/usr/bin/env python3
"""Automated offline smoke and release hygiene verifier for Agent Bridge ZIP archives."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile

sys.dont_write_bytecode = True

_RELEASE_DIR = Path(__file__).resolve().parent
if str(_RELEASE_DIR) not in sys.path:
    sys.path.insert(0, str(_RELEASE_DIR))

import build_release as builder  # noqa: E402

FIXTURE_README_TEXT = (
    "# Agent Bridge (Windows Per-User Release)\n\n"
    f"Version: {builder.RELEASE_VERSION}\n\n"
    "## Quick Start\n\n"
    "1. Extract all files into a normal local folder.\n"
    "2. Install Python 3.12+ for the current Windows user from https://www.python.org/downloads/windows/\n"
    "   and create `%LOCALAPPDATA%\\AgentBridge\\.venv` with `requirements.txt`.\n"
    "3. Run `AgentBridge.cmd` to open the Tray Status UI and Guided Orca Setup.\n"
    "4. Run `start-user.cmd` to start the loopback MCP server on `http://127.0.0.1:18765/mcp`.\n"
)

LAUNCHER_FILES: tuple[str, ...] = (
    "AgentBridge.cmd",
    "start-user.cmd",
    "init-user.ps1",
    "start-user.ps1",
    "start-tray.ps1",
)

FORBIDDEN_ARCHIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(^|/)\.state(/|$)"),
    re.compile(r"(?i)(^|/)\.venv(/|$)"),
    re.compile(r"(?i)(^|/)__pycache__(/|$)"),
    re.compile(r"(?i)(^|/)release(/|$)"),
    re.compile(r"(?i)(^|/)secrets(/|$)"),
    re.compile(r"(?i)\.(pyc|pyo|pyd|sqlite3|db|wal|shm|log|err|out|dpapi|env|exe|msi|iso|zip|whl|tar|gz)$"),
    re.compile(r"(?i)^(user-config|projects-config|delivery-config)\.json$"),
    re.compile(r"(?i)(fixture|^verify|^test|https_smoke|real_server|recover_pickup|verification\.txt)"),
)

DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]:(?:\\\\|\\|/)[^\r\n\"'`<>|*?)\]]*)")
URL_RE = re.compile(r"https?://[^\s\"'`<>)\]]+")

ALLOWED_PLACEHOLDER_USERS: frozenset[str] = frozenset({"alice", "bob", "example"})
ALLOWED_OFFICIAL_GITHUB_PREFIXES: tuple[str, ...] = (
    "/stablyai/orca/",
    "/git-for-windows/git/",
)

PRIVATE_RUNBOOK_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("scheduled_task_marker", re.compile(r"\\AgentBridge-MCP\b", re.IGNORECASE)),
    ("cloudflared_service_marker", re.compile(r"\bCloudflared\b", re.IGNORECASE)),
    ("internal_host_service_marker", re.compile(r"\bAgentBridge(?:Proxy|Runtime)\b")),
    ("internal_deploy_dir_marker", re.compile(r"orca-projects[\\/]+agentbridge-mcp", re.IGNORECASE)),
    ("internal_evidence_marker", re.compile(r"\.state[\\/]+(?:runtime-stage2|qa9-repair|vm-1216|closeout-)", re.IGNORECASE)),
    ("dpapi_blob_header", re.compile(r"AQAAANCMnd8BFdERjHoAwE/")),
    ("hardcoded_bearer_env", re.compile(r"ORCA_MCP_BEARER_TOKEN\s*=\s*[A-Za-z0-9._~+/-]{16,}")),
    ("unc_network_share_path", re.compile(r"(?<![A-Za-z0-9_:])\\\\[A-Za-z0-9._-]{2,}\\[A-Za-z0-9$._-]{2,}")),
)

LAUNCHER_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("uac_runas", re.compile(r"(?i)\b(?:runas(?:\.exe)?|-Verb\s+RunAs|requireAdministrator|SeDebugPrivilege)\b")),
    ("startup_task_or_service", re.compile(
        r"(?i)\b(?:schtasks(?:\.exe)?|Register-ScheduledTask|New-ScheduledTask|"
        r"New-Service|sc\.exe\s+create|CurrentVersion\\Run(?:Once)?)\b"
    )),
    ("auto_network_or_download", re.compile(
        r"(?i)\b(?:Invoke-WebRequest|Invoke-RestMethod|Start-BitsTransfer|"
        r"DownloadFile|DownloadString|curl(?:\.exe)?\s+|wget(?:\.exe)?\s+|"
        r"bitsadmin(?:\.exe)?|certutil(?:\.exe)?\s+-urlcache)\b"
    )),
)

BUILDER_FORBIDDEN_IMPORTS: frozenset[str] = frozenset({
    "ftplib",
    "http",
    "poplib",
    "smtplib",
    "socket",
    "ssl",
    "telnetlib",
    "urllib",
    "webbrowser",
    "xmlrpc",
})


class VerificationFailure(AssertionError):
    """Raised when one or more release verification checks fail."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _normalize_win_path(raw: str) -> str:
    cleaned = raw.rstrip(".,;:!?)")
    cleaned = re.sub(r"[\\/]+", r"\\", cleaned)
    return cleaned


def _is_allowed_drive_path(raw_match: str) -> bool:
    norm = _normalize_win_path(raw_match)
    low = norm.lower()
    if len(low) < 3 or low[1:3] != ":\\":
        return True
    rest = norm[3:]
    if not rest:
        return True
    parts = [p for p in rest.split("\\") if p]
    if not parts:
        return True

    first = parts[0].lower()
    if first.startswith("<") or first.startswith("%") or first.startswith("{"):
        return True

    if first == "users":
        if len(parts) < 2:
            return False
        acct = parts[1]
        acct_low = acct.lower()
        if acct_low in ALLOWED_PLACEHOLDER_USERS:
            return True
        if acct.startswith("<") or acct.startswith("%") or acct.startswith("{"):
            return True
        return False

    # Generic documentation examples only (never developer workspace subpaths).
    if low == "d:\\projects":
        return True
    if low == "e:\\my bridge" or low.startswith("e:\\my bridge\\"):
        return True
    if first in ("agentbridge", "example", "sample"):
        return True
    if len(parts) >= 2 and first == "tools" and parts[1].lower() == "agentbridge":
        return True
    return False


def _is_allowed_url(raw_url: str) -> bool:
    cleaned = raw_url.rstrip(".,;:'\"`)")
    # Escaped regex pattern in source code
    if cleaned.startswith(r"https://mammouth\.ai/app/a/"):
        return True
    # Dynamic loopback f-string expressions in Python source
    if cleaned.startswith(("http://127.0.0.1", "http://localhost", "http://{HOST}")):
        return True

    parsed = urllib.parse.urlsplit(cleaned)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    if host in ("127.0.0.1", "localhost", "example.com", "example.org"):
        return True
    if host in ("www.python.org", "python.org"):
        return parsed.scheme == "https"
    if host == "orca.dev":
        return parsed.scheme == "https"
    if host == "github.com":
        return parsed.scheme == "https" and any(path.startswith(pref) for pref in ALLOWED_OFFICIAL_GITHUB_PREFIXES)
    if host == "mammouth.ai":
        if parsed.scheme != "https":
            return False
        if path in ("/app/a/", "/app/a/default/c/10001"):
            return True
        if "<workspace>" in urllib.parse.unquote(path) or "<" in cleaned:
            return True
        return False
    return False


def scan_text_for_hygiene_issues(
    file_label: str,
    text: str,
    *,
    forbidden_runtime_paths: tuple[str, ...] = (),
    forbidden_host_tokens: tuple[str, ...] = (),
) -> list[str]:
    """Scan decoded file text for static personal paths, non-allowlisted endpoints, or private markers."""
    issues: list[str] = []
    text_low = text.lower()

    for forbidden_path in forbidden_runtime_paths:
        if not forbidden_path:
            continue
        variants = {
            forbidden_path.lower(),
            forbidden_path.replace("\\", "\\\\").lower(),
            forbidden_path.replace("\\", "/").lower(),
        }
        for variant in variants:
            if len(variant) >= 4 and variant in text_low:
                issues.append(f"{file_label}: contains local workspace/host path reference")
                break

    for host_tok in forbidden_host_tokens:
        if host_tok and re.search(rf"\b{re.escape(host_tok)}\b", text, flags=re.IGNORECASE):
            issues.append(f"{file_label}: contains local machine hostname identifier")

    for line_no, line in enumerate(text.splitlines(), start=1):
        for match in DRIVE_PATH_RE.finditer(line):
            candidate = match.group(1)
            if not _is_allowed_drive_path(candidate):
                issues.append(f"{file_label}:{line_no}: disallowed static drive path")

        for match in URL_RE.finditer(line):
            candidate_url = match.group(0)
            if not _is_allowed_url(candidate_url):
                issues.append(f"{file_label}:{line_no}: non-allowlisted URL or endpoint")

        for marker_name, marker_re in PRIVATE_RUNBOOK_MARKERS:
            if marker_re.search(line):
                issues.append(f"{file_label}:{line_no}: matched forbidden marker '{marker_name}'")

    return issues


def _run_scanner_self_tests() -> None:
    """Prove the static scanner catches personal paths, tunnel URLs, real chats, and private markers."""
    samples = (
        ("synthetic_user_path", "Config at C:\\Users\\SampleOwner\\AppData\\Local\\AgentBridge\n"),
        ("synthetic_repo_subpath", "Root is D:\\Projects\\PersonalWorkspace\\server.py\n"),
        ("synthetic_custom_endpoint", "Connect to https://bridge-custom-endpoint.invalid/mcp\n"),
        ("synthetic_real_chat", "Chat https://mammouth.ai/app/a/team_alpha/c/99887766\n"),
        ("synthetic_private_task", "Task \\AgentBridge-MCP runs daily\n"),
    )
    for label, content in samples:
        detected = scan_text_for_hygiene_issues(label, content)
        if not detected:
            raise VerificationFailure(f"Scanner self-test failed to reject {label}")

    valid_sample = (
        'Example: --user-config "E:\\My Bridge\\user-config.json"\n'
        "Example user path: C:\\Users\\Alice\\AppData\\Local\\AgentBridge\n"
        "Official: https://www.python.org/downloads/windows/ and https://orca.dev/download\n"
        "Loopback: http://127.0.0.1:18765/mcp\n"
        "Template: https://mammouth.ai/app/a/<workspace>/c/<id>\n"
    )
    false_positives = scan_text_for_hygiene_issues("valid_sample", valid_sample)
    if false_positives:
        raise VerificationFailure(f"Scanner self-test produced false positives: {false_positives}")


def _snapshot_tree(folder: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for item in sorted(folder.rglob("*")):
        rel = item.relative_to(folder).as_posix()
        if item.is_file():
            snap[rel] = _sha256_bytes(item.read_bytes())
        else:
            snap[f"{rel}/"] = "dir"
    return snap


def _collect_dynamic_host_guards(source_root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    resolved_src = source_root.resolve()
    runtime_paths: list[str] = [str(resolved_src)]
    if resolved_src.parent != resolved_src:
        runtime_paths.append(str(resolved_src.parent))
    user_profile = os.environ.get("USERPROFILE", "").strip()
    if user_profile:
        runtime_paths.append(user_profile)

    common_words = {
        "AGENT",
        "BRIDGE",
        "CLIENT",
        "DEFAULT",
        "DESKTOP",
        "LOCAL",
        "LOCALHOST",
        "ORCA",
        "PC",
        "PUBLIC",
        "SERVER",
        "SYSTEM",
        "USER",
        "WINDOWS",
    }
    host_tokens: list[str] = []
    comp = os.environ.get("COMPUTERNAME", "").strip()
    if len(comp) >= 4 and comp.upper() not in common_words:
        host_tokens.append(comp)
    return tuple(runtime_paths), tuple(host_tokens)


def verify_release(
    *,
    source_root: Path,
    zip_path: Path | None = None,
    output_dir: Path | None = None,
    readme_path: Path | None = None,
    use_fixture_readme: bool = False,
    offline_python: Path | None = None,
) -> dict[str, object]:
    """Run all QA13 release verification checks and return a structured report."""
    root = source_root.resolve()
    checks: list[dict[str, object]] = []

    with tempfile.TemporaryDirectory(prefix="ab_qa13_verify_") as tmp_base_str:
        tmp_base = Path(tmp_base_str)

        # Resolve README source (using temp fixture README when release/README.md is pending or requested).
        default_release_readme = root / "release" / "README.md"
        had_release_readme_before = default_release_readme.exists()
        release_readme_digest_before = (
            _sha256_bytes(default_release_readme.read_bytes()) if had_release_readme_before else None
        )

        if readme_path is not None:
            active_readme = readme_path.resolve()
            readme_mode = "explicit"
        elif use_fixture_readme or not had_release_readme_before:
            active_readme = tmp_base / "fixture_readme" / "README.md"
            active_readme.parent.mkdir(parents=True, exist_ok=True)
            active_readme.write_text(FIXTURE_README_TEXT, encoding="utf-8", newline="\n")
            readme_mode = "temp_fixture"
        else:
            active_readme = default_release_readme
            readme_mode = "release/README.md"

        # Build or locate target archive.
        if zip_path is not None:
            target_zip = zip_path.resolve()
            target_sha_file = Path(f"{target_zip}.sha256")
            if not target_zip.is_file():
                raise VerificationFailure(f"Specified ZIP archive does not exist: {target_zip.name}")
            if not target_sha_file.is_file():
                raise VerificationFailure(f"Missing companion SHA-256 file: {target_sha_file.name}")
        else:
            build_out = output_dir.resolve() if output_dir is not None else (tmp_base / "candidate_out")
            receipt = builder.build_release(
                output_dir=build_out,
                source_root=root,
                readme_path=active_readme,
            )
            target_zip = build_out / str(receipt["archive_name"])
            target_sha_file = build_out / str(receipt["sha256_name"])

        zip_bytes = target_zip.read_bytes()
        zip_sha = _sha256_bytes(zip_bytes)

        # 1. Exact contents & allowlist check
        qa11_bridge_dir = root / ".state" / "qa9-repair-1217" / "vm-qa11-1218" / "payload" / "bridge"
        qa11_matched: bool | None = None
        if qa11_bridge_dir.is_dir():
            qa11_names = tuple(
                sorted(
                    p.relative_to(qa11_bridge_dir).as_posix()
                    for p in qa11_bridge_dir.rglob("*")
                    if p.is_file() and p.name != "README.md"
                )
            )
            if qa11_names != tuple(sorted(builder.PRODUCTION_ALLOWLIST)):
                raise VerificationFailure(
                    f"Allowlist mismatch against QA11 payload/bridge: expected {qa11_names}, "
                    f"got {tuple(sorted(builder.PRODUCTION_ALLOWLIST))}"
                )
            qa11_matched = True

        expected_entries = sorted([*builder.PRODUCTION_ALLOWLIST, builder.README_ARCHIVE_NAME])
        with zipfile.ZipFile(target_zip, "r") as zf:
            actual_entries = zf.namelist()
            if actual_entries != expected_entries:
                raise VerificationFailure(
                    f"Archive entries do not match exact sorted 20-file allowlist: {actual_entries}"
                )
            if builder.ROOT_ENTRYPOINT not in actual_entries:
                raise VerificationFailure("Root entrypoint AgentBridge.cmd missing from archive root.")
            for name in actual_entries:
                for bad_pat in FORBIDDEN_ARCHIVE_PATTERNS:
                    if bad_pat.search(name):
                        raise VerificationFailure(f"Forbidden file pattern present in archive: {name}")

        checks.append({
            "name": "exact_contents_and_allowlist",
            "passed": True,
            "file_count": len(actual_entries),
            "production_files": len(builder.PRODUCTION_ALLOWLIST),
            "root_entry": builder.ROOT_ENTRYPOINT,
            "qa11_allowlist_matched": qa11_matched,
        })

        # 2. Archive integrity, SHA-256 sidecar, byte preservation, and clean ZipInfo metadata
        sha_text = target_sha_file.read_text(encoding="ascii")
        expected_sha_line = f"{zip_sha}  {target_zip.name}\n"
        if sha_text != expected_sha_line:
            raise VerificationFailure("SHA-256 sidecar file format or digest mismatch.")

        private_runbook = root / "README.md"
        private_runbook_bytes = private_runbook.read_bytes() if private_runbook.is_file() else None

        with zipfile.ZipFile(target_zip, "r") as zf:
            corrupt_member = zf.testzip()
            if corrupt_member is not None:
                raise VerificationFailure(f"ZIP CRC/stream integrity failure on entry: {corrupt_member}")

            for zinfo in zf.infolist():
                if zinfo.date_time != builder.DETERMINISTIC_ZIP_DATETIME:
                    raise VerificationFailure(f"Non-deterministic timestamp on {zinfo.filename}: {zinfo.date_time}")
                if (
                    zinfo.external_attr != builder.DETERMINISTIC_EXTERNAL_ATTR
                    or zinfo.internal_attr != 0
                    or zinfo.create_system != 0
                ):
                    raise VerificationFailure(f"Host attribute leak in ZipInfo metadata for {zinfo.filename}")
                if zinfo.extra != b"" or zinfo.comment != b"":
                    raise VerificationFailure(f"Unexpected extra/comment metadata in ZipInfo for {zinfo.filename}")

                member_bytes = zf.read(zinfo.filename)
                if zinfo.filename == builder.README_ARCHIVE_NAME:
                    if member_bytes != active_readme.read_bytes():
                        raise VerificationFailure("Packaged README.md bytes do not match release README source.")
                    if private_runbook_bytes is not None and member_bytes == private_runbook_bytes:
                        raise VerificationFailure("Packaged README.md matches private root runbook!")
                else:
                    src_bytes = (root / zinfo.filename).read_bytes()
                    if member_bytes != src_bytes:
                        raise VerificationFailure(f"Packaged file bytes differ from source: {zinfo.filename}")

        checks.append({
            "name": "integrity_and_byte_preservation",
            "passed": True,
            "sha256": zip_sha,
            "size_bytes": len(zip_bytes),
        })

        # 3. Deterministic reproducibility (across altered source mtimes) & negative runbook guard
        build_script = _RELEASE_DIR / "build_release.py"
        repro_src = tmp_base / "copied_source"
        repro_src.mkdir(parents=True, exist_ok=True)
        shifted_mtime = 1710000000.0
        for idx, rel_name in enumerate(builder.PRODUCTION_ALLOWLIST):
            dst = repro_src / rel_name
            shutil.copyfile(root / rel_name, dst)
            os.utime(dst, (shifted_mtime + idx * 60, shifted_mtime + idx * 60))

        repro_readme = tmp_base / "copied_readme" / "README.md"
        repro_readme.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(active_readme, repro_readme)
        os.utime(repro_readme, (shifted_mtime + 3600, shifted_mtime + 3600))

        repro_out_a = tmp_base / "repro_a"
        repro_out_b = tmp_base / "repro_b"
        cmd_a = [
            sys.executable,
            "-B",
            str(build_script),
            "--source-root",
            str(root),
            "--readme",
            str(active_readme),
            "--output-dir",
            str(repro_out_a),
            "--archive-name",
            target_zip.name,
        ]
        cmd_b = [
            sys.executable,
            "-B",
            str(build_script),
            "--source-root",
            str(repro_src),
            "--readme",
            str(repro_readme),
            "--output-dir",
            str(repro_out_b),
            "--archive-name",
            target_zip.name,
        ]
        proc_a = subprocess.run(cmd_a, capture_output=True, text=True, check=False)
        proc_b = subprocess.run(cmd_b, capture_output=True, text=True, check=False)
        if proc_a.returncode != 0 or proc_b.returncode != 0:
            raise VerificationFailure(
                f"Reproducibility subprocess build failed: rc_a={proc_a.returncode}, rc_b={proc_b.returncode}"
            )

        bytes_a = (repro_out_a / target_zip.name).read_bytes()
        bytes_b = (repro_out_b / target_zip.name).read_bytes()
        if bytes_a != zip_bytes or bytes_b != zip_bytes:
            raise VerificationFailure("Archive build is not byte-for-byte reproducible across runs/mtimes.")

        # Also verify temp fixture README mode when release/README.md is absent in copied_source.
        missing_readme_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(build_script),
                "--source-root",
                str(repro_src),
                "--output-dir",
                str(tmp_base / "missing_readme_out"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if missing_readme_proc.returncode == 0:
            raise VerificationFailure("Builder failed to reject missing release/README.md without --readme.")

        fixture_file = tmp_base / "temp_fixture_only.md"
        fixture_file.write_text(FIXTURE_README_TEXT, encoding="utf-8", newline="\n")
        fixture_out = tmp_base / "fixture_out"
        fixture_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(build_script),
                "--source-root",
                str(repro_src),
                "--readme",
                str(fixture_file),
                "--output-dir",
                str(fixture_out),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if fixture_proc.returncode != 0:
            raise VerificationFailure("Temp fixture README build failed.")
        if (repro_src / "release" / "README.md").exists():
            raise VerificationFailure("Temp fixture build unexpectedly wrote release/README.md.")

        # Verify private root README.md is strictly rejected.
        private_rejected = False
        if private_runbook.is_file():
            priv_proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(build_script),
                    "--source-root",
                    str(root),
                    "--readme",
                    str(private_runbook),
                    "--output-dir",
                    str(tmp_base / "priv_reject_out"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if priv_proc.returncode == 0:
                raise VerificationFailure("Builder failed to reject private root README.md!")
            private_rejected = True

        # Confirm release/README.md in workspace was never created or modified by verification.
        if default_release_readme.exists() != had_release_readme_before:
            raise VerificationFailure("Workspace release/README.md existence changed during verification.")
        if had_release_readme_before:
            after_digest = _sha256_bytes(default_release_readme.read_bytes())
            if after_digest != release_readme_digest_before:
                raise VerificationFailure("Workspace release/README.md content changed during verification.")

        checks.append({
            "name": "reproducibility_and_guards",
            "passed": True,
            "byte_identical_across_mtimes": True,
            "fixture_readme_verified": True,
            "private_runbook_rejected": private_rejected,
        })

        # 4. Static paths & no personal data scan across all 20 packaged files
        _run_scanner_self_tests()
        forbidden_paths, forbidden_hosts = _collect_dynamic_host_guards(root)
        hygiene_issues: list[str] = []

        extracted_dir = tmp_base / "extracted"
        extracted_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target_zip, "r") as zf:
            zf.extractall(extracted_dir)

        for entry_name in expected_entries:
            extracted_file = extracted_dir / entry_name
            try:
                decoded = extracted_file.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise VerificationFailure(f"Non-UTF-8 binary data found in {entry_name}: {exc}") from exc
            hygiene_issues.extend(
                scan_text_for_hygiene_issues(
                    entry_name,
                    decoded,
                    forbidden_runtime_paths=forbidden_paths,
                    forbidden_host_tokens=forbidden_hosts,
                )
            )

        if hygiene_issues:
            raise VerificationFailure("Static path / personal data scan failed: " + "; ".join(hygiene_issues))

        checks.append({
            "name": "static_paths_and_no_personal_data",
            "passed": True,
            "scanned_files": len(expected_entries),
            "scanner_self_test_passed": True,
        })

        # 5. No automatic installer privileges, startup tasks, or network/downloading
        builder_src = build_script.read_text(encoding="utf-8")
        builder_tree = ast.parse(builder_src, filename="build_release.py")
        imported_roots: set[str] = set()
        for node in ast.walk(builder_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])

        non_stdlib = imported_roots - set(sys.stdlib_module_names)
        if non_stdlib:
            raise VerificationFailure(f"build_release.py imports non-stdlib modules: {sorted(non_stdlib)}")
        banned_imports = imported_roots & BUILDER_FORBIDDEN_IMPORTS
        if banned_imports:
            raise VerificationFailure(f"build_release.py imports network/download modules: {sorted(banned_imports)}")

        for launcher_name in LAUNCHER_FILES:
            launcher_txt = (extracted_dir / launcher_name).read_text(encoding="utf-8")
            for rule_name, rule_re in LAUNCHER_FORBIDDEN_PATTERNS:
                if rule_re.search(launcher_txt):
                    raise VerificationFailure(f"{launcher_name} failed no-{rule_name} check.")

        checks.append({
            "name": "no_privileges_startup_or_network",
            "passed": True,
            "builder_imports": sorted(imported_roots),
            "checked_launchers": list(LAUNCHER_FILES),
        })

        # 6. Local extraction & isolated offline smoke checks
        extracted_entrypoint = extracted_dir / builder.ROOT_ENTRYPOINT
        if not extracted_entrypoint.is_file():
            raise VerificationFailure("Extracted root entrypoint AgentBridge.cmd is missing.")

        py_files = sorted(p for p in extracted_dir.iterdir() if p.suffix == ".py")
        for py_file in py_files:
            src_code = py_file.read_text(encoding="utf-8")
            compile(src_code, py_file.name, "exec", dont_inherit=True)

        snap_before = _snapshot_tree(extracted_dir)
        isolated_home = tmp_base / "isolated_user"
        isolated_localappdata = isolated_home / "AppData" / "Local"
        isolated_localappdata.mkdir(parents=True, exist_ok=True)

        def _isolated_env(python_exe_value: str) -> dict[str, str]:
            env = {
                "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
                "COMSPEC": os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe"),
                "PATHEXT": os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
                "PATH": os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32"),
                "TEMP": str(tmp_base),
                "TMP": str(tmp_base),
                "USERPROFILE": str(isolated_home),
                "LOCALAPPDATA": str(isolated_localappdata),
                "APPDATA": str(isolated_home / "AppData" / "Roaming"),
                "BRIDGE_USER_CONFIG": str(isolated_localappdata / "AgentBridge" / "user-config.json"),
                "BRIDGE_STATE_DIR": str(isolated_localappdata / "AgentBridge" / "state"),
                "BRIDGE_PYTHON_EXE": python_exe_value,
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            return env

        comspec = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")

        # 6a. Missing Python runtime preflight check (pure cmd.exe, no UI, non-interactive --help).
        missing_py_proc = subprocess.run(
            [comspec, "/d", "/c", str(extracted_entrypoint), "--help"],
            cwd=str(extracted_dir),
            env=_isolated_env(str(tmp_base / "nonexistent_python.exe")),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if missing_py_proc.returncode != 2 or "requirements.txt" not in missing_py_proc.stderr:
            raise VerificationFailure(
                f"AgentBridge.cmd missing-Python preflight check failed: rc={missing_py_proc.returncode}"
            )

        # 6b. Isolated offline venv console --help checks (no UI, no live state, no network, no Orca call).
        resolved_offline_py = (
            offline_python
            if offline_python is not None
            else (root / ".state" / "vm-1216-1554" / "offline-venv" / "Scripts" / "python.exe")
        )
        offline_venv_tested = False
        if resolved_offline_py.is_file():
            tray_help_proc = subprocess.run(
                [comspec, "/d", "/c", str(extracted_entrypoint), "--help"],
                cwd=str(extracted_dir),
                env=_isolated_env(str(resolved_offline_py)),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if tray_help_proc.returncode != 0 or "--snapshot-json" not in tray_help_proc.stdout:
                raise VerificationFailure(
                    f"Extracted AgentBridge.cmd --help failed (rc={tray_help_proc.returncode})."
                )

            server_help_proc = subprocess.run(
                [comspec, "/d", "/c", str(extracted_dir / "start-user.cmd"), "--help"],
                cwd=str(extracted_dir),
                env=_isolated_env(str(resolved_offline_py)),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if server_help_proc.returncode != 0 or "--user-config" not in server_help_proc.stdout:
                raise VerificationFailure(
                    f"Extracted start-user.cmd --help failed (rc={server_help_proc.returncode})."
                )
            offline_venv_tested = True

        snap_after = _snapshot_tree(extracted_dir)
        if snap_after != snap_before:
            raise VerificationFailure("Extracted program directory was mutated during smoke execution.")
        if (isolated_localappdata / "AgentBridge").exists():
            raise VerificationFailure("Isolated console --help smoke unexpectedly created user state.")

        checks.append({
            "name": "local_extract_and_isolated_smoke",
            "passed": True,
            "compiled_python_modules": len(py_files),
            "missing_python_preflight_rc": missing_py_proc.returncode,
            "offline_venv_console_help_verified": offline_venv_tested,
            "extracted_tree_clean_after_smoke": True,
        })

        return {
            "ok": True,
            "version": builder.RELEASE_VERSION,
            "archive_name": target_zip.name,
            "archive_path": builder.display_path(target_zip, root),
            "sha256_path": builder.display_path(target_sha_file, root),
            "sha256": zip_sha,
            "size_bytes": len(zip_bytes),
            "file_count": len(expected_entries),
            "root_entry": builder.ROOT_ENTRYPOINT,
            "readme_mode": readme_mode,
            "checks": checks,
        }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=f"Verify Agent Bridge {builder.RELEASE_VERSION} per-user release ZIP integrity and hygiene."
    )
    parser.add_argument(
        "--source-root",
        default="",
        help="Optional pilots/mammouth-orca source root (defaults to parent of release/).",
    )
    parser.add_argument(
        "--zip",
        dest="zip_path",
        default="",
        help="Optional path to an already-built release .zip archive to verify.",
    )
    parser.add_argument(
        "--output-dir",
        default="",
        help="Optional output directory to build and verify a candidate release archive.",
    )
    parser.add_argument(
        "--readme",
        default="",
        help="Optional explicit README path (defaults to release/README.md, or temp fixture if missing).",
    )
    parser.add_argument(
        "--use-fixture-readme",
        action="store_true",
        help="Force building with a temporary fixture README without touching release/README.md.",
    )
    parser.add_argument(
        "--offline-python",
        default="",
        help="Optional isolated Python interpreter for console --help smoke checks.",
    )
    parser.add_argument(
        "--report-json",
        default="",
        help="Optional file path to write the JSON verification report.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    src_root = Path(args.source_root) if args.source_root else Path(__file__).resolve().parents[1]
    zip_arg = Path(args.zip_path) if args.zip_path else None
    out_arg = Path(args.output_dir) if args.output_dir else None
    readme_arg = Path(args.readme) if args.readme else None
    offline_py_arg = Path(args.offline_python) if args.offline_python else None

    try:
        report = verify_release(
            source_root=src_root,
            zip_path=zip_arg,
            output_dir=out_arg,
            readme_path=readme_arg,
            use_fixture_readme=args.use_fixture_readme,
            offline_python=offline_py_arg,
        )
    except (VerificationFailure, builder.ReleaseBuildError, OSError) as exc:
        err_payload = {"ok": False, "version": builder.RELEASE_VERSION, "error": str(exc)}
        sys.stderr.write(json.dumps(err_payload, ensure_ascii=True) + "\n")
        return 1

    rendered = json.dumps(report, indent=2, ensure_ascii=True) + "\n"
    if args.report_json:
        report_file = Path(args.report_json)
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text(rendered, encoding="utf-8", newline="\n")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
