#!/usr/bin/env python3
"""CLI privacy guard checking for real VINs and personal Bluetooth MAC addresses."""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys


def _resolve_repo_root() -> Path:
    fallback = Path(__file__).resolve().parents[1]
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
        top = proc.stdout.strip()
        if top:
            return Path(top)
    except Exception:
        pass
    return fallback


REPO_ROOT = _resolve_repo_root()
SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from obd2_mcp.pii_guard import PIIFinding, _is_excluded_path, scan_file, scan_repo, scan_text  # noqa: E402


def _scan_staged() -> list[PIIFinding]:
    proc = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        check=True,
    )
    findings: list[PIIFinding] = []
    for raw_rel in proc.stdout.split(b"\x00"):
        if not raw_rel:
            continue
        rel_str = raw_rel.decode("utf-8", errors="ignore")
        if _is_excluded_path(Path(rel_str)):
            continue
        blob = subprocess.run(
            ["git", "show", f":{rel_str}"],
            cwd=str(REPO_ROOT),
            capture_output=True,
        )
        if blob.returncode != 0 or b"\x00" in blob.stdout[:8192]:
            continue
        text = blob.stdout.decode("utf-8", errors="ignore")
        respect_allow = Path(rel_str).suffix.lower() != ".json"
        findings.extend(
            scan_text(text, path=rel_str, respect_allow_markers=respect_allow)
        )
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check-pii",
        description="Block real 17-char VINs and personal Bluetooth MAC addresses from entering the repo.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="Scan staged git blobs (for pre-commit hook).")
    mode.add_argument("--all", action="store_true", help="Scan all git-tracked files.")
    parser.add_argument("files", nargs="*", help="Specific file paths to scan.")
    args = parser.parse_args(argv)

    findings: list[PIIFinding] = []
    if args.staged:
        findings = _scan_staged()
    elif args.all or not args.files:
        findings = scan_repo(REPO_ROOT)
    else:
        for fp in args.files:
            p = Path(fp)
            findings.extend(scan_file(p, display_path=fp, check_excluded=False))

    if findings:
        print("PII guard failed — potential personal vehicle identifiers detected:", file=sys.stderr)
        for f in findings:
            print(f"  {f.path}:{f.line}: [{f.kind}] {f.message}", file=sys.stderr)
        print(
            "\nIf a finding is a verified non-PII false positive, add an inline comment: pii-guard: allow",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
