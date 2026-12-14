"""Immutable CSV/JSON export package builder and SHA-256 manifest verifier (Phase 3 Task 5).

Schema: ``desk-export/1`` (documented in ``docs/data_contract.md``; no vendor or core-system
format compatibility is claimed).

Invariants:
- UTF-8 without BOM, LF line endings (``\\n``), standard CSV quoting, deterministic exchange/ticker
  and account ordering, canonical JSON with sorted keys and finite numbers only.
- Ratios stay in percentage points (``50`` stays ``50``); VND amounts stay exact integer VND
  (``25000000`` stays ``25000000``); null LTV is empty CSV cell / ``null`` JSON.
- Every string cell passes ``risk.book_analyzer.validate_no_formula_injection`` to reject
  spreadsheet formula triggers (``=``, ``+``, ``-``, ``@``, tab, CR, including after whitespace).
- ``manifest.json`` hashes the final bytes of every payload file and excludes itself from its
  own hash list.
- Approved-batch packages require a checker-approved ``PolicySnapshot`` (never ``bootstrap``)
  matching ``batch_id``, ``policy_id``, ``workspace_id``, and ``as_of`` on the ``CallSnapshot``.
- Call-only packages omit ``policy.csv`` and ``policy.json`` and require no batch approval.
"""
from __future__ import annotations

import base64
from collections.abc import Mapping
import csv
from datetime import datetime
from decimal import Decimal
import hashlib
import io
import json
import math
import re
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from risk.book_analyzer import validate_no_formula_injection
from risk.desk.contracts import (
    UTC,
    CallDataQuality,
    CallRow,
    CallSnapshot,
    CallStatus,
    EXPORT_SCHEMA_VERSION,
    ExportArtifact,
    ExportPackageKind,
    LtvBasis,
    PolicyItem,
    PolicySnapshot,
    PolicySourceKind,
    ensure_utc,
)

APPROVED_BATCH_FILENAMES: tuple[str, ...] = (
    "calls.csv",
    "calls.json",
    "manifest.json",
    "policy.csv",
    "policy.json",
)
CALL_ONLY_FILENAMES: tuple[str, ...] = (
    "calls.csv",
    "calls.json",
    "manifest.json",
)
ALLOWED_EXPORT_FILENAMES: frozenset[str] = frozenset(APPROVED_BATCH_FILENAMES)

POLICY_CSV_COLUMNS: tuple[str, ...] = (
    "schema_version",
    "workspace_id",
    "batch_id",
    "policy_id",
    "policy_version",
    "as_of",
    "exchange",
    "ticker",
    "ratio_pct",
)

CALLS_CSV_COLUMNS: tuple[str, ...] = (
    "schema_version",
    "workspace_id",
    "snapshot_id",
    "policy_id",
    "as_of",
    "account_id",
    "loan_vnd",
    "approved_collateral_now_vnd",
    "approved_collateral_stress_vnd",
    "ltv_now",
    "ltv_stress",
    "status_now",
    "status_stress",
    "shortfall_vnd",
    "zero_capacity",
    "data_quality",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class ExportGateError(ValueError):
    """Raised when an export violates approval, snapshot-binding, or workspace gate rules."""


class ExportVerificationError(ValueError):
    """Raised when stored or downloaded export bytes fail manifest SHA-256 verification."""


def content_type_for_filename(filename: str) -> str:
    """Return the strict MIME content-type for an allowlisted desk export filename."""
    if filename not in ALLOWED_EXPORT_FILENAMES:
        raise KeyError(f"Export filename {filename!r} is not allowlisted")
    if filename.endswith(".csv"):
        return "text/csv; charset=utf-8"
    return "application/json; charset=utf-8"


def _safe_str(value: str, field: str) -> str:
    """Validate that a string cell/metadata value is safe against CSV formula injection."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string, got {type(value).__name__}")
    validate_no_formula_injection(value, field=field)
    if "\r" in value or "\n" in value:
        raise ValueError(f"Control newline characters are rejected in {field}")
    return value


def _safe_optional_str(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    return _safe_str(value, field)


def _format_ratio_value(ratio_pct: Decimal) -> tuple[str, int | float]:
    """Return ``(csv_cell, json_number)`` keeping integer percentage points exact (50 -> '50', 50)."""
    if not isinstance(ratio_pct, Decimal) or not ratio_pct.is_finite():
        raise ValueError(f"ratio_pct must be a finite Decimal, got {ratio_pct!r}")
    if ratio_pct == ratio_pct.to_integral_value():
        iv = int(ratio_pct)
        return str(iv), iv
    norm = ratio_pct.normalize()
    text = format(norm, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text, float(norm)


def _format_int_vnd(value: int, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer VND amount, got {value!r}")
    return value


def _format_ltv(value: float | None, field: str) -> tuple[str, float | None]:
    """Format an optional finite non-negative LTV metric as ``(csv_cell, json_value)``."""
    if value is None:
        return "", None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{field} must be a finite number or None, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{field} must be finite (NaN/Infinity prohibited)")
    if fval < 0.0:
        raise ValueError(f"{field} must be non-negative, got {fval}")
    if fval == 0.0:
        return "0", 0.0
    text = f"{fval:.8f}".rstrip("0").rstrip(".")
    if not text or text == "-0":
        text = "0"
    return text, fval


def _format_utc_z(ts: datetime) -> str:
    return ensure_utc(ts).astimezone(UTC).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(payload: Any) -> bytes:
    """Serialize strict canonical JSON: UTF-8 without BOM, LF, sorted keys, finite numbers only."""
    text = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ) + "\n"
    return text.encode("utf-8")


def _write_csv_bytes(headers: tuple[str, ...], rows: list[list[str]]) -> bytes:
    """Serialize RFC-4180 CSV with UTF-8 (no BOM), LF line endings, and formula-injection check."""
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=",", quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    checked_headers = [_safe_str(h, "csv_header") for h in headers]
    writer.writerow(checked_headers)
    for row in rows:
        checked_row = [
            _safe_str(cell, f"csv_cell[{headers[idx]}]") if cell != "" else ""
            for idx, cell in enumerate(row)
        ]
        writer.writerow(checked_row)
    raw = buf.getvalue().encode("utf-8")
    if raw.startswith(b"\xef\xbb\xbf"):  # pragma: no cover - defensive invariant
        raise ValueError("CSV output must never contain a UTF-8 BOM")
    return raw


def _severity_rank(status: CallStatus) -> int:
    if status == CallStatus.FORCE_SELL:
        return 0
    if status == CallStatus.MARGIN_CALL:
        return 1
    return 2


def _call_row_sort_key(row: CallRow) -> tuple[int, int, int, str]:
    """Match Task 3 deterministic call ordering without importing heavy data libraries."""
    if row.data_quality == CallDataQuality.DATA_MISSING:
        return (1, 0, 0, row.account_id)
    is_warning = row.status_stress != CallStatus.OK or row.status_now != CallStatus.OK
    if is_warning:
        worst_rank = min(_severity_rank(row.status_stress), _severity_rank(row.status_now))
        return (0, -row.shortfall_vnd, worst_rank, row.account_id)
    return (2, 0, 0, row.account_id)


def _policy_item_sort_key(item: PolicyItem) -> tuple[str, str]:
    return (item.exchange, item.ticker)


def _resolve_snapshot_timestamp(
    policy: PolicySnapshot | None,
    calls: CallSnapshot,
    created_at: datetime | None,
) -> datetime:
    if created_at is not None:
        return ensure_utc(created_at)
    if calls.created_at is not None:
        return ensure_utc(calls.created_at)
    if policy is not None:
        return ensure_utc(policy.version.approved_at)
    return datetime(calls.as_of.year, calls.as_of.month, calls.as_of.day, 0, 0, 0, tzinfo=UTC)


def build_export(
    policy: PolicySnapshot | None,
    calls: CallSnapshot,
    *,
    batch_id: UUID | None,
    schema_version: str = EXPORT_SCHEMA_VERSION,
    config_hash: str | None = None,
    model_version: str | None = None,
    ltv_basis: str = LtvBasis.APPROVED_COLLATERAL.value,
    synthetic: bool = True,
    historical_policy: bool = False,
    created_at: datetime | None = None,
    artifact_id: UUID | None = None,
) -> ExportArtifact:
    """Build an immutable ``ExportArtifact`` (exact UTF-8 payload bytes + SHA-256 manifest).

    - When ``batch_id`` is provided, produces an ``approved_batch`` package containing
      ``policy.csv``, ``policy.json``, ``calls.csv``, ``calls.json``, and ``manifest.json``.
      Requires a checker-approved ``PolicySnapshot`` matching ``batch_id``, ``policy_id``,
      ``workspace_id``, and ``as_of`` on ``calls``.
    - When ``batch_id`` is ``None``, produces a ``call_only`` operational package containing
      ``calls.csv``, ``calls.json``, and ``manifest.json`` (omitting policy files).
    """
    if not isinstance(calls, CallSnapshot):
        raise TypeError(f"calls must be a CallSnapshot, got {type(calls).__name__}")

    schema_ver = _safe_str(schema_version, "schema_version").strip()
    if not schema_ver:
        raise ValueError("schema_version must be non-empty")
    basis = _safe_str(str(ltv_basis), "ltv_basis").strip()
    if not basis:
        raise ValueError("ltv_basis must be non-empty")
    data_mode = _safe_str(calls.data_mode, "data_mode")
    cfg_hash = _safe_optional_str(config_hash, "config_hash")
    mod_ver = _safe_optional_str(model_version, "model_version")

    package_kind = ExportPackageKind.APPROVED_BATCH if batch_id is not None else ExportPackageKind.CALL_ONLY

    if package_kind == ExportPackageKind.APPROVED_BATCH:
        if policy is None or not isinstance(policy, PolicySnapshot):
            raise ExportGateError("Approved batch export requires a PolicySnapshot")
        if policy.version.source_kind != PolicySourceKind.APPROVED_BATCH:
            raise ExportGateError(
                f"Policy version {policy.version.id} (source_kind={policy.version.source_kind.value}) "
                "cannot be exported as an approved batch"
            )
        if policy.version.workspace_id != calls.workspace_id:
            raise ExportGateError("PolicySnapshot and CallSnapshot workspace_id must match")
        if policy.version.batch_id != batch_id:
            raise ExportGateError("PolicySnapshot batch_id does not match requested batch_id")
        if policy.version.id != calls.policy_id:
            raise ExportGateError(
                f"CallSnapshot policy_id ({calls.policy_id}) does not match approved policy ({policy.version.id})"
            )
        if policy.version.as_of != calls.as_of:
            raise ExportGateError(
                f"CallSnapshot as_of ({calls.as_of.isoformat()}) does not match policy as_of ({policy.version.as_of.isoformat()})"
            )
    elif policy is not None:
        if not isinstance(policy, PolicySnapshot):
            raise TypeError(f"policy must be a PolicySnapshot or None, got {type(policy).__name__}")
        if policy.version.workspace_id != calls.workspace_id:
            raise ExportGateError("PolicySnapshot and CallSnapshot workspace_id must match")
        if policy.version.id != calls.policy_id:
            raise ExportGateError("CallSnapshot policy_id does not match PolicySnapshot id")

    snap_ts = _resolve_snapshot_timestamp(policy, calls, created_at)
    snap_ts_iso = _format_utc_z(snap_ts)
    ws_str = str(calls.workspace_id)
    pol_str = str(calls.policy_id)
    snap_str = str(calls.id)
    book_str = str(calls.book_id)
    run_str = str(calls.run_id)
    as_of_str = calls.as_of.isoformat()
    batch_str = str(batch_id) if batch_id is not None else None
    policy_version_num = policy.version.version if policy is not None else None
    policy_source_kind = policy.version.source_kind.value if policy is not None else None

    payload_files: dict[str, bytes] = {}

    # 1. Policy payloads (approved_batch packages only).
    if package_kind == ExportPackageKind.APPROVED_BATCH:
        assert policy is not None and batch_str is not None and policy_version_num is not None
        sorted_items = sorted(policy.items, key=_policy_item_sort_key)
        policy_csv_rows: list[list[str]] = []
        policy_json_records: list[dict[str, Any]] = []
        for item in sorted_items:
            ex_str = _safe_str(item.exchange, "exchange")
            tk_str = _safe_str(item.ticker, "ticker")
            ratio_csv, ratio_json = _format_ratio_value(item.ratio_pct)
            policy_csv_rows.append(
                [
                    schema_ver,
                    ws_str,
                    batch_str,
                    pol_str,
                    str(policy_version_num),
                    as_of_str,
                    ex_str,
                    tk_str,
                    ratio_csv,
                ]
            )
            policy_json_records.append(
                {
                    "as_of": as_of_str,
                    "batch_id": batch_str,
                    "exchange": ex_str,
                    "policy_id": pol_str,
                    "policy_version": policy_version_num,
                    "ratio_pct": ratio_json,
                    "schema_version": schema_ver,
                    "ticker": tk_str,
                    "workspace_id": ws_str,
                }
            )

        payload_files["policy.csv"] = _write_csv_bytes(POLICY_CSV_COLUMNS, policy_csv_rows)
        policy_envelope = {
            "approved_at": _format_utc_z(policy.version.approved_at),
            "approved_by": str(policy.version.approved_by) if policy.version.approved_by else None,
            "as_of": as_of_str,
            "batch_id": batch_str,
            "book_id": book_str,
            "config_hash": cfg_hash,
            "data_mode": data_mode,
            "historical_policy": bool(historical_policy),
            "ltv_basis": basis,
            "model_version": mod_ver,
            "package_kind": package_kind.value,
            "policy_id": pol_str,
            "policy_version": policy_version_num,
            "records": policy_json_records,
            "run_id": run_str,
            "schema_version": schema_ver,
            "snapshot_id": snap_str,
            "snapshot_timestamp": snap_ts_iso,
            "source_kind": policy.version.source_kind.value,
            "synthetic": bool(synthetic),
            "workspace_id": ws_str,
        }
        payload_files["policy.json"] = _canonical_json_bytes(policy_envelope)

    # 2. Call payloads (both approved_batch and call_only packages).
    sorted_call_rows = sorted(calls.rows, key=_call_row_sort_key)
    calls_csv_rows: list[list[str]] = []
    calls_json_records: list[dict[str, Any]] = []
    for row in sorted_call_rows:
        acc_id = _safe_str(row.account_id, "account_id")
        loan_vnd = _format_int_vnd(row.loan_vnd, "loan_vnd")
        coll_now = _format_int_vnd(row.approved_collateral_now_vnd, "approved_collateral_now_vnd")
        coll_stress = _format_int_vnd(row.approved_collateral_stress_vnd, "approved_collateral_stress_vnd")
        shortfall = _format_int_vnd(row.shortfall_vnd, "shortfall_vnd")
        ltv_now_csv, ltv_now_json = _format_ltv(row.ltv_now, "ltv_now")
        ltv_stress_csv, ltv_stress_json = _format_ltv(row.ltv_stress, "ltv_stress")
        status_now = _safe_str(row.status_now.value, "status_now")
        status_stress = _safe_str(row.status_stress.value, "status_stress")
        data_quality = _safe_str(row.data_quality.value, "data_quality")
        zero_cap = bool(row.zero_capacity)
        zero_cap_csv = "true" if zero_cap else "false"
        for mt in row.missing_tickers:
            _safe_str(mt, "missing_tickers")

        calls_csv_rows.append(
            [
                schema_ver,
                ws_str,
                snap_str,
                pol_str,
                as_of_str,
                acc_id,
                str(loan_vnd),
                str(coll_now),
                str(coll_stress),
                ltv_now_csv,
                ltv_stress_csv,
                status_now,
                status_stress,
                str(shortfall),
                zero_cap_csv,
                data_quality,
            ]
        )
        calls_json_records.append(
            {
                "account_id": acc_id,
                "approved_collateral_now_vnd": coll_now,
                "approved_collateral_stress_vnd": coll_stress,
                "as_of": as_of_str,
                "data_quality": data_quality,
                "loan_vnd": loan_vnd,
                "ltv_now": ltv_now_json,
                "ltv_stress": ltv_stress_json,
                "policy_id": pol_str,
                "schema_version": schema_ver,
                "shortfall_vnd": shortfall,
                "snapshot_id": snap_str,
                "status_now": status_now,
                "status_stress": status_stress,
                "workspace_id": ws_str,
                "zero_capacity": zero_cap,
            }
        )

    payload_files["calls.csv"] = _write_csv_bytes(CALLS_CSV_COLUMNS, calls_csv_rows)
    calls_envelope = {
        "as_of": as_of_str,
        "batch_id": batch_str,
        "book_id": book_str,
        "call_snapshot_id": snap_str,
        "config_hash": cfg_hash,
        "data_mode": data_mode,
        "historical_policy": bool(historical_policy),
        "ltv_basis": basis,
        "model_version": mod_ver,
        "package_kind": package_kind.value,
        "policy_id": pol_str,
        "policy_source_kind": policy_source_kind,
        "policy_version": policy_version_num,
        "records": calls_json_records,
        "run_id": run_str,
        "schema_version": schema_ver,
        "snapshot_id": snap_str,
        "snapshot_timestamp": snap_ts_iso,
        "synthetic": bool(synthetic),
        "workspace_id": ws_str,
    }
    payload_files["calls.json"] = _canonical_json_bytes(calls_envelope)

    # 3. Manifest (hashes final bytes of every payload file; excludes manifest.json itself).
    manifest_entries = [
        {
            "byte_count": len(raw),
            "filename": fname,
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
        for fname, raw in sorted(payload_files.items())
    ]
    manifest: dict[str, Any] = {
        "as_of": as_of_str,
        "batch_id": batch_str,
        "call_snapshot_id": snap_str,
        "files": manifest_entries,
        "historical_policy": bool(historical_policy),
        "package_kind": package_kind.value,
        "policy_id": pol_str,
        "policy_version": policy_version_num,
        "schema_version": schema_ver,
        "snapshot_id": snap_str,
        "snapshot_timestamp": snap_ts_iso,
        "workspace_id": ws_str,
    }
    manifest_bytes = _canonical_json_bytes(manifest)

    all_files = dict(sorted({**payload_files, "manifest.json": manifest_bytes}.items()))
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    resolved_artifact_id = (
        artifact_id
        if artifact_id is not None
        else uuid5(
            NAMESPACE_URL,
            f"desk:export:{ws_str}:{package_kind.value}:{batch_str or 'none'}:{pol_str}:{snap_str}:{schema_ver}:{manifest_digest}",
        )
    )

    return ExportArtifact(
        workspace_id=calls.workspace_id,
        id=resolved_artifact_id,
        package_kind=package_kind,
        batch_id=batch_id,
        policy_id=calls.policy_id,
        call_snapshot_id=calls.id,
        schema_version=schema_ver,
        files=all_files,
        manifest=manifest,
        created_at=snap_ts,
    )


def _validate_manifest_entries(manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(manifest, Mapping):
        raise ExportVerificationError("Export manifest must be a JSON object")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise ExportVerificationError("Export manifest must include a non-empty 'files' list")
    by_name: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ExportVerificationError("Each manifest file entry must be an object")
        fname = entry.get("filename")
        byte_count = entry.get("byte_count")
        digest = entry.get("sha256")
        if not isinstance(fname, str) or fname not in ALLOWED_EXPORT_FILENAMES or fname == "manifest.json":
            raise ExportVerificationError(
                f"Invalid filename in manifest hash list: {fname!r} (manifest.json must be excluded)"
            )
        if fname in by_name:
            raise ExportVerificationError(f"Duplicate filename in manifest hash list: {fname!r}")
        if isinstance(byte_count, bool) or not isinstance(byte_count, int) or byte_count < 0:
            raise ExportVerificationError(f"Invalid byte_count for {fname!r}: {byte_count!r}")
        if not isinstance(digest, str) or not _SHA256_HEX_RE.fullmatch(digest):
            raise ExportVerificationError(f"Invalid 64-char SHA-256 hex digest for {fname!r}: {digest!r}")
        by_name[fname] = {"filename": fname, "byte_count": byte_count, "sha256": digest}
    return by_name


def _verify_json_historical_label(
    filename: str,
    raw_bytes: bytes,
    manifest: Mapping[str, Any],
) -> None:
    """Verify JSON payload envelopes carry the exact same historical_policy boolean as manifest."""
    if filename not in ("policy.json", "calls.json"):
        return
    if "historical_policy" not in manifest:
        return
    expected = manifest.get("historical_policy")
    if not isinstance(expected, bool):
        raise ExportVerificationError("Export manifest historical_policy must be a boolean")
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ExportVerificationError(f"Stored {filename!r} is not valid UTF-8 JSON") from exc
    if not isinstance(parsed, Mapping) or parsed.get("historical_policy") is not expected:
        raise ExportVerificationError(
            f"{filename!r} historical_policy label ({parsed.get('historical_policy') if isinstance(parsed, Mapping) else None!r}) "
            f"does not match manifest ({expected!r})"
        )


def verify_export_artifact(
    artifact_or_files: ExportArtifact | Mapping[str, bytes],
    manifest: Mapping[str, Any] | None = None,
) -> None:
    """Verify every payload file against the manifest's byte counts and SHA-256 hex digests."""
    if isinstance(artifact_or_files, ExportArtifact):
        files = artifact_or_files.files
        resolved_manifest = artifact_or_files.manifest if manifest is None else manifest
    else:
        files = artifact_or_files
        if manifest is None:
            raw_m = files.get("manifest.json")
            if not isinstance(raw_m, (bytes, bytearray)):
                raise ExportVerificationError("Missing manifest.json bytes for verification")
            try:
                resolved_manifest = json.loads(bytes(raw_m).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ExportVerificationError("Corrupted manifest.json payload") from exc
        else:
            resolved_manifest = manifest

    by_name = _validate_manifest_entries(resolved_manifest)
    payload_names = {k for k in files.keys() if k != "manifest.json"}
    if payload_names != set(by_name.keys()):
        raise ExportVerificationError(
            f"Payload file set mismatch: expected {sorted(by_name.keys())}, got {sorted(payload_names)}"
        )

    for fname, entry in by_name.items():
        raw = files.get(fname)
        if not isinstance(raw, (bytes, bytearray)):
            raise ExportVerificationError(f"Missing or non-bytes payload for {fname!r}")
        raw_bytes = bytes(raw)
        if len(raw_bytes) != entry["byte_count"]:
            raise ExportVerificationError(
                f"Byte count mismatch for {fname!r}: expected {entry['byte_count']}, got {len(raw_bytes)}"
            )
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_sha != entry["sha256"]:
            raise ExportVerificationError(
                f"SHA-256 digest mismatch for {fname!r}: expected {entry['sha256']}, got {actual_sha}"
            )
        _verify_json_historical_label(fname, raw_bytes, resolved_manifest)

    if "manifest.json" in files:
        raw_manifest = files["manifest.json"]
        if not isinstance(raw_manifest, (bytes, bytearray)):
            raise ExportVerificationError("manifest.json must be bytes")
        try:
            parsed_manifest = json.loads(bytes(raw_manifest).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ExportVerificationError("manifest.json is not valid UTF-8 JSON") from exc
        if parsed_manifest != dict(resolved_manifest):
            raise ExportVerificationError("manifest.json bytes do not match manifest object")


def encode_artifact_files(files: Mapping[str, bytes]) -> dict[str, dict[str, str]]:
    """Encode exact artifact bytes into JSONB-safe base64 envelopes for ``export_artifacts.files``."""
    encoded: dict[str, dict[str, str]] = {}
    for fname, raw in sorted(files.items()):
        if fname not in ALLOWED_EXPORT_FILENAMES:
            raise ValueError(f"Export filename {fname!r} is not allowlisted")
        if not isinstance(raw, (bytes, bytearray)):
            raise TypeError(f"Export payload for {fname!r} must be bytes")
        encoded[fname] = {
            "content_type": content_type_for_filename(fname),
            "data": base64.b64encode(bytes(raw)).decode("ascii"),
            "encoding": "base64",
        }
    return encoded


def _decode_stored_entry(entry: Any, filename: str) -> bytes:
    if isinstance(entry, (bytes, bytearray)):
        return bytes(entry)
    if isinstance(entry, Mapping):
        encoding = str(entry.get("encoding") or "").strip().lower()
        data = entry.get("data")
        if encoding == "base64" and isinstance(data, str):
            try:
                return base64.b64decode(data.encode("ascii"), validate=True)
            except Exception as exc:  # noqa: BLE001
                raise ExportVerificationError(f"Corrupted base64 encoding for {filename!r}") from exc
        if encoding == "utf-8" and isinstance(data, str):
            return data.encode("utf-8")
    raise ExportVerificationError(f"Unsupported stored file representation for {filename!r}")


def decode_and_verify_artifact_file(
    files_json: Mapping[str, Any],
    manifest: Mapping[str, Any],
    filename: str,
) -> tuple[bytes, str]:
    """Decode one allowlisted file from ``export_artifacts`` and verify its integrity against ``manifest``.

    Raises ``KeyError`` if ``filename`` is not allowlisted for this artifact (route maps to 404).
    Raises ``ExportVerificationError`` if stored bytes are missing, corrupted, or tampered.
    """
    if not isinstance(filename, str) or filename not in ALLOWED_EXPORT_FILENAMES:
        raise KeyError(f"Export filename {filename!r} is not allowlisted")

    by_name = _validate_manifest_entries(manifest)
    allowed_for_artifact = set(by_name.keys()) | {"manifest.json"}
    if filename not in allowed_for_artifact:
        raise KeyError(f"Export filename {filename!r} is not part of this export package")

    if not isinstance(files_json, Mapping) or filename not in files_json:
        raise ExportVerificationError(f"Stored artifact is missing file {filename!r}")

    raw_bytes = _decode_stored_entry(files_json[filename], filename)
    content_type = content_type_for_filename(filename)

    if filename == "manifest.json":
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ExportVerificationError("Stored manifest.json is not valid UTF-8 JSON") from exc
        if parsed != dict(manifest):
            raise ExportVerificationError("Stored manifest.json bytes do not match artifact manifest")
        return raw_bytes, content_type

    entry = by_name[filename]
    if len(raw_bytes) != entry["byte_count"]:
        raise ExportVerificationError(
            f"Byte count mismatch for {filename!r}: expected {entry['byte_count']}, got {len(raw_bytes)}"
        )
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if actual_sha != entry["sha256"]:
        raise ExportVerificationError(
            f"SHA-256 digest mismatch for {filename!r}: expected {entry['sha256']}, got {actual_sha}"
        )
    _verify_json_historical_label(filename, raw_bytes, manifest)
    return raw_bytes, content_type
