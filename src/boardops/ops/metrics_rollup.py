"""实时运营时序聚合纯函数（对齐 SQLite 与 PostgreSQL 16 双后端，消除方言分叉）。"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any


def parse_utc_iso(raw: str | datetime | None) -> datetime | None:
    """稳健解析存储层 ISO-8601 UTC 时间戳字符串或 datetime 对象。"""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo else raw.replace(tzinfo=UTC)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _floor_bucket(dt: datetime, bucket: str) -> datetime:
    utc = dt.astimezone(UTC)
    if bucket == "day":
        return utc.replace(hour=0, minute=0, second=0, microsecond=0)
    return utc.replace(minute=0, second=0, microsecond=0)


def _bucket_label(dt: datetime, bucket: str) -> str:
    if bucket == "day":
        return dt.strftime("%Y-%m-%d")
    return dt.strftime("%m-%d %H:00")


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    idx = min(len(sorted_vals) - 1, max(0, round(p * (len(sorted_vals) - 1))))
    return round(sorted_vals[idx], 2)


def build_ops_timeseries_rollup(
    *,
    traces: list[dict[str, Any]],
    approvals: list[dict[str, Any]],
    session_events: list[dict[str, Any]],
    ingest_jobs: list[dict[str, Any]],
    window_hours: int = 24,
    bucket: str = "hour",
    now: datetime | None = None,
) -> dict[str, Any]:
    """将实时库表原始行聚合为连续无断档的时序数组、模型分布与审批/入库积压摘要。"""
    eff_bucket = "day" if bucket == "day" or window_hours > 72 else "hour"
    eff_hours = max(1, min(int(window_hours), 24 * 90))
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    end_slot = _floor_bucket(now_utc, eff_bucket)

    if eff_bucket == "day":
        num_slots = max(1, min(90, (eff_hours + 23) // 24))
        step = timedelta(days=1)
    else:
        num_slots = max(1, min(72, eff_hours))
        step = timedelta(hours=1)

    start_slot = end_slot - step * (num_slots - 1)
    slots: list[datetime] = [start_slot + step * i for i in range(num_slots)]
    bucket_map: dict[str, dict[str, Any]] = {}
    bucket_latencies: dict[str, list[float]] = defaultdict(list)

    for dt in slots:
        iso = dt.isoformat()
        bucket_map[iso] = {
            "bucket_start": iso,
            "label": _bucket_label(dt, eff_bucket),
            "requests": 0,
            "cache_hits": 0,
            "verified_pass": 0,
            "verified_fail": 0,
            "total_tokens": 0,
            "avg_latency_ms": 0.0,
            "p50_latency_ms": 0.0,
            "p95_latency_ms": 0.0,
            "approvals_created": 0,
            "approvals_pending": 0,
            "tool_calls": 0,
            "tool_errors": 0,
        }

    model_agg: dict[str, dict[str, Any]] = {}
    endpoint_agg: dict[str, dict[str, Any]] = {}
    all_latencies: list[float] = []
    total_requests = 0
    total_tokens = 0
    total_cache_hits = 0
    total_ver_pass = 0
    total_ver_fail = 0

    for row in traces:
        dt = parse_utc_iso(row.get("created_at"))
        if dt is None:
            continue
        slot_key = _floor_bucket(dt, eff_bucket).isoformat()
        lat = float(row.get("latency_ms") or 0.0)
        toks = int(row.get("total_tokens") or 0)
        c_hit = bool(row.get("cache_hit"))
        ver = row.get("verified")

        if slot_key in bucket_map:
            b = bucket_map[slot_key]
            b["requests"] += 1
            b["total_tokens"] += toks
            if c_hit:
                b["cache_hits"] += 1
            if ver is True or ver == 1:
                b["verified_pass"] += 1
            elif ver is False or ver == 0:
                b["verified_fail"] += 1
            bucket_latencies[slot_key].append(lat)

            total_requests += 1
            total_tokens += toks
            if c_hit:
                total_cache_hits += 1
            if ver is True or ver == 1:
                total_ver_pass += 1
            elif ver is False or ver == 0:
                total_ver_fail += 1
            all_latencies.append(lat)

            prov = str(row.get("provider") or "unknown")
            mod = str(row.get("model") or "unknown")
            m_key = f"{prov}:{mod}"
            m_entry = model_agg.setdefault(
                m_key,
                {
                    "provider": prov,
                    "model": mod,
                    "requests": 0,
                    "total_tokens": 0,
                    "latencies": [],
                },
            )
            m_entry["requests"] += 1
            m_entry["total_tokens"] += toks
            m_entry["latencies"].append(lat)

            ep = str(row.get("endpoint") or "unknown")
            e_entry = endpoint_agg.setdefault(
                ep,
                {"endpoint": ep, "requests": 0, "total_tokens": 0, "latencies": []},
            )
            e_entry["requests"] += 1
            e_entry["total_tokens"] += toks
            e_entry["latencies"].append(lat)

    pending_approvals_now = 0
    approvals_by_status: dict[str, int] = defaultdict(int)
    for ap in approvals:
        st = str(ap.get("status") or "unknown")
        approvals_by_status[st] += 1
        if st == "pending":
            pending_approvals_now += 1
        dt = parse_utc_iso(ap.get("created_at"))
        if dt is None:
            continue
        slot_key = _floor_bucket(dt, eff_bucket).isoformat()
        if slot_key in bucket_map:
            bucket_map[slot_key]["approvals_created"] += 1
            if st == "pending":
                bucket_map[slot_key]["approvals_pending"] += 1

    total_tool_calls = 0
    total_tool_errors = 0
    for ev in session_events:
        dt = parse_utc_iso(ev.get("created_at"))
        if dt is None:
            continue
        slot_key = _floor_bucket(dt, eff_bucket).isoformat()
        if slot_key not in bucket_map:
            continue
        ev_type = str(ev.get("event_type") or "")
        if ev_type in ("tool_call", "tool_result"):
            if ev_type == "tool_call":
                bucket_map[slot_key]["tool_calls"] += 1
                total_tool_calls += 1
            payload = ev.get("payload") or {}
            if isinstance(payload, dict) and (
                payload.get("ok") is False or payload.get("status") in ("error", "denied", "blocked")
            ):
                bucket_map[slot_key]["tool_errors"] += 1
                total_tool_errors += 1
        elif ev_type == "error":
            bucket_map[slot_key]["tool_errors"] += 1
            total_tool_errors += 1

    ingest_by_status: dict[str, int] = defaultdict(int)
    for job in ingest_jobs:
        st = str(job.get("status") or "unknown")
        ingest_by_status[st] += 1

    series: list[dict[str, Any]] = []
    for dt in slots:
        key = dt.isoformat()
        b = bucket_map[key]
        lats = sorted(bucket_latencies.get(key, []))
        if lats:
            b["avg_latency_ms"] = round(sum(lats) / len(lats), 2)
            b["p50_latency_ms"] = _percentile(lats, 0.50)
            b["p95_latency_ms"] = _percentile(lats, 0.95)
        series.append(b)

    all_lat_sorted = sorted(all_latencies)
    by_model = sorted(
        [
            {
                "provider": item["provider"],
                "model": item["model"],
                "requests": item["requests"],
                "total_tokens": item["total_tokens"],
                "avg_latency_ms": round(sum(item["latencies"]) / len(item["latencies"]), 2)
                if item["latencies"]
                else 0.0,
                "p95_latency_ms": _percentile(sorted(item["latencies"]), 0.95),
            }
            for item in model_agg.values()
        ],
        key=lambda x: x["requests"],
        reverse=True,
    )[:12]

    by_endpoint = sorted(
        [
            {
                "endpoint": item["endpoint"],
                "requests": item["requests"],
                "total_tokens": item["total_tokens"],
                "avg_latency_ms": round(sum(item["latencies"]) / len(item["latencies"]), 2)
                if item["latencies"]
                else 0.0,
            }
            for item in endpoint_agg.values()
        ],
        key=lambda x: x["requests"],
        reverse=True,
    )[:12]

    ver_total = total_ver_pass + total_ver_fail
    return {
        "window_hours": eff_hours,
        "bucket": eff_bucket,
        "generated_at": now_utc.isoformat(),
        "summary": {
            "total_requests": total_requests,
            "total_tokens": total_tokens,
            "cache_hits": total_cache_hits,
            "cache_hit_rate_pct": round(total_cache_hits / total_requests * 100.0, 1)
            if total_requests
            else 0.0,
            "avg_latency_ms": round(sum(all_lat_sorted) / len(all_lat_sorted), 2)
            if all_lat_sorted
            else 0.0,
            "p50_latency_ms": _percentile(all_lat_sorted, 0.50),
            "p95_latency_ms": _percentile(all_lat_sorted, 0.95),
            "verified_total": ver_total,
            "verifier_pass_rate_pct": round(total_ver_pass / ver_total * 100.0, 1)
            if ver_total
            else 100.0,
            "tool_calls": total_tool_calls,
            "tool_errors": total_tool_errors,
            "pending_approvals": pending_approvals_now,
            "approvals_by_status": dict(approvals_by_status),
            "ingest_jobs_by_status": dict(ingest_by_status),
        },
        "series": series,
        "by_model": by_model,
        "by_endpoint": by_endpoint,
    }
