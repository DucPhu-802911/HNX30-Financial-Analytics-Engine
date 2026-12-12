"""Decide whether rebuilt site artifacts differ *meaningfully* from the committed version.

`dashboard_bundle.json` carries a wall-clock `meta.generated_at`; comparing raw bytes would create a
no-op commit (and a Render redeploy) every single day. This script ignores volatile fields and
prints the paths whose substantive content changed, one per line. Exit code is always 0.

Usage (GitHub Actions):  CHANGED=$(python scripts/detect_artifact_changes.py)
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ARTIFACTS = [
    # ohlcv_live dataset: advances only when ingestion/update_ohlcv_incremental.py spliced verified sessions
    "data/vn_market_ohlcv.csv.gz",
    "data/vn_market_ohlcv_audit.json",
    "data/vn_market_ohlcv_quarantine.csv",
    "data/constituents",  # directory: dated VN30/HNX30 constituents snapshots (written only on change)
    # Phase 1 point-in-time datasets (margin lists, full-market OHLCV, disclosures/financials, corporate actions)
    "data/margin_ineligible_lists.csv",
    "data/margin_lists_audit.json",
    "data/full_market",  # directory: universe_history.csv + monthly year=YYYY/month=MM.parquet
    "data/full_market_audit.json",
    "data/full_market_quarantine.csv",
    "data/disclosure_events.csv",
    "data/financials_pit.csv",
    "data/disclosures_audit.json",
    "data/status_snapshots",  # directory: dated SSI adminStatus snapshots (written only on change)
    "data/corporate_actions.csv",
    "data/corporate_actions_audit.json",
    "web/public/data/dashboard_bundle.json",
    "web/public/data/tickers",  # directory: lazily-fetched per-ticker history files
    "docs/validation_report.md",
    "output_reports/briefs/latest_brief.html",
]
VOLATILE_META_KEYS = {"generated_at", "build_run_id", "is_stale", "last_completed_session"}
VOLATILE_BRIEF_KEYS = {"is_stale", "status"}
# Crawl audit wall-clock fields (top level and inside nested audit sections).
VOLATILE_AUDIT_KEYS = {"generated_at_utc", "crawl_seconds", "ran_at_utc", "seconds"}
BINARY_EXTENSIONS = (".gz", ".parquet")
_STALE_BANNER_RE = re.compile(r'[ \t]*<div class="stale-banner">.*?</div>[ \t]*\n?', re.DOTALL)
_BRIEF_STATUS_RE = re.compile(r"Status:\s*(?:FRESH|STALE)\b")
_MULTI_BLANK_RE = re.compile(r"\n(?:[ \t]*\n)+")


def normalize_brief_html(html: str) -> str:
    """Ignore wall-clock FRESH/STALE status & stale-banner diffs in rendered morning brief HTML."""
    text = html.replace("\r\n", "\n")
    text = _BRIEF_STATUS_RE.sub("Status: <STATUS>", text)
    text = _STALE_BANNER_RE.sub("", text)
    text = _MULTI_BLANK_RE.sub("\n\n", text)
    return text


def _committed_bytes(rel_path: str, ref: str = "HEAD") -> Optional[bytes]:
    proc = subprocess.run(["git", "show", f"{ref}:{rel_path}"], cwd=REPO_ROOT, capture_output=True)
    return proc.stdout if proc.returncode == 0 else None


def _committed_dir_files(rel_dir: str, ref: str = "HEAD") -> List[str]:
    proc = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", ref, "--", rel_dir],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()] if proc.returncode == 0 else []


def _committed_text(rel_path: str, ref: str = "HEAD") -> Optional[str]:
    proc = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.stdout if proc.returncode == 0 else None


def normalize_bundle(text: str) -> Any:
    """Drop wall-clock fields (build timestamp, measured step durations) that change on every run."""
    data = json.loads(text)
    if not isinstance(data, dict):
        return data
    for k in VOLATILE_AUDIT_KEYS & set(data):
        data.pop(k, None)
    for nested_key in ("last_incremental_update", "last_daily_update", "last_incremental_check"):
        if isinstance(data.get(nested_key), dict):
            for k in VOLATILE_AUDIT_KEYS:
                data[nested_key].pop(k, None)
            data[nested_key].pop("as_of", None)
            data[nested_key].pop("until", None)
    if isinstance(data.get("hose"), dict):
        for k in VOLATILE_AUDIT_KEYS:
            data["hose"].pop(k, None)
        data["hose"].pop("as_of", None)
    if isinstance(data.get("ssi_snapshot"), dict) and not data["ssi_snapshot"].get("written", False):
        data["ssi_snapshot"].pop("snapshot_date", None)
        data.pop("until", None)
    if data.get("mode") == "incremental":
        data.pop("as_of", None)
    meta = data.get("meta")
    if isinstance(meta, dict):
        for k in VOLATILE_META_KEYS:
            meta.pop(k, None)
    pipeline = data.get("pipeline")
    if isinstance(pipeline, dict):
        for run in pipeline.get("runs", []) or []:
            if isinstance(run, dict):
                run.pop("duration_s", None)
                run.pop("run_id", None)
        if isinstance(pipeline.get("summary"), dict):
            pipeline["summary"].pop("avg_duration_s", None)
        if isinstance(pipeline.get("audit"), dict):
            pipeline["audit"].pop("build_run_id", None)
    briefs = data.get("briefs")
    if isinstance(briefs, list):
        for brief in briefs:
            if isinstance(brief, dict):
                for k in VOLATILE_BRIEF_KEYS:
                    brief.pop(k, None)
                if isinstance(brief.get("html"), str):
                    brief["html"] = normalize_brief_html(brief["html"])
    return data


def is_meaningful_change(rel_path: str, old_text: Optional[str], new_text: str) -> bool:
    if old_text is None:
        return True
    if rel_path.endswith(".json"):
        try:
            return normalize_bundle(old_text) != normalize_bundle(new_text)
        except ValueError:
            return old_text != new_text
    if rel_path.endswith(".html"):
        return normalize_brief_html(old_text) != normalize_brief_html(new_text)
    return old_text.replace("\r\n", "\n") != new_text.replace("\r\n", "\n")


def _file_changed(rel: str, ref: str) -> bool:
    fp = REPO_ROOT / rel
    if rel.endswith(BINARY_EXTENSIONS):
        # Deterministic binary artifacts (gzip mtime=0, zstd parquet): identical content -> identical bytes.
        return _committed_bytes(rel, ref) != fp.read_bytes()
    return is_meaningful_change(rel, _committed_text(rel, ref), fp.read_text(encoding="utf-8"))


def changed_artifacts(paths: Sequence[str] = DEFAULT_ARTIFACTS, ref: str = "HEAD") -> List[str]:
    changed: List[str] = []
    for rel in paths:
        fp = REPO_ROOT / rel
        if fp.is_dir():
            local = sorted(p.relative_to(REPO_ROOT).as_posix() for p in fp.rglob("*") if p.is_file())
            committed = sorted(_committed_dir_files(rel, ref))
            if local != committed or any(_file_changed(f, ref) for f in local):
                changed.append(rel)
            continue
        if not fp.exists():
            continue
        if _file_changed(rel, ref):
            changed.append(rel)
    return changed


if __name__ == "__main__":
    for p in changed_artifacts(sys.argv[1:] or DEFAULT_ARTIFACTS):
        print(p)
