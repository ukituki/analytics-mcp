"""Token-efficient GA report compaction helpers (no Google imports)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any


def estimate_json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, default=str).encode("utf-8"))


def _header_names(headers: list | None, key: str = "name") -> list[str]:
    if not headers:
        return []
    names = []
    for h in headers:
        if isinstance(h, dict):
            names.append(str(h.get(key) or h.get("name") or ""))
        else:
            names.append(str(h))
    return names


def _row_as_dict(
    row: dict,
    dim_names: list[str],
    metric_names: list[str],
) -> dict[str, Any]:
    dims = row.get("dimensionValues") or row.get("dimension_values") or []
    mets = row.get("metricValues") or row.get("metric_values") or []
    out: dict[str, Any] = {}
    for i, name in enumerate(dim_names):
        if i < len(dims):
            val = dims[i]
            out[name] = val.get("value") if isinstance(val, dict) else val
    for i, name in enumerate(metric_names):
        if i < len(mets):
            val = mets[i]
            out[name] = val.get("value") if isinstance(val, dict) else val
    return out


def flatten_rows(report: dict) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    dim_names = _header_names(
        report.get("dimensionHeaders") or report.get("dimension_headers")
    )
    metric_names = _header_names(
        report.get("metricHeaders") or report.get("metric_headers")
    )
    raw_rows = report.get("rows") or []
    flat = [_row_as_dict(r, dim_names, metric_names) for r in raw_rows if isinstance(r, dict)]
    return dim_names, metric_names, flat


def summarize_report(
    report: dict,
    *,
    sample_rows: int = 5,
    report_id: str | None = None,
) -> dict[str, Any]:
    """Build a small, LLM-friendly summary of a GA RunReport-like dict."""
    dim_names, metric_names, flat = flatten_rows(report)
    row_count = int(report.get("rowCount") or report.get("row_count") or len(flat))
    totals = report.get("totals") or report.get("maximums") or None
    totals_flat = None
    if isinstance(totals, list) and totals:
        totals_flat = _row_as_dict(totals[0], dim_names, metric_names)

    sample = flat[: max(0, sample_rows)]
    payload_bytes = estimate_json_bytes(report)

    summary: dict[str, Any] = {
        "report_id": report_id,
        "row_count": row_count,
        "returned_rows": len(flat),
        "dimensions": dim_names,
        "metrics": metric_names,
        "totals": totals_flat,
        "sample_rows": sample,
        "approx_json_bytes": payload_bytes,
        "approx_json_chars": payload_bytes,
        "hint": (
            "Full row data is NOT included. Use get_report_rows(report_id, offset, limit) "
            "for slices, or get_report_full(report_id) only if you truly need everything "
            "(large payloads fill the model context)."
        ),
    }
    if report_id is None:
        summary["hint"] = (
            "This summary was not stored. Call run_report_compact to persist "
            "the full payload server-side and page it with get_report_rows."
        )
    return summary


def new_report_id() -> str:
    return f"rpt_{uuid.uuid4().hex[:16]}"


def cache_entry(report: dict, summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "created_at": time.time(),
        "approx_json_bytes": summary.get("approx_json_bytes"),
        "row_count": summary.get("row_count"),
        "dimensions": summary.get("dimensions"),
        "metrics": summary.get("metrics"),
        "report": report,
    }
