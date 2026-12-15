"""Phase 2.5 + Phase 3 分布式全栈实测、压测与混沌演练验证脚本。

运行前提：已通过 `docker compose -f docker-compose.distributed.yml up -d` 启动 13 容器集群，
且宿主机 Ollama (`bge-m3` + `boardops-qwen3-8b:v2-dpo`) 正在监听 11434 端口。

覆盖 7 大生产级验证项并落盘至 `eval/reports/distributed_v3_report.json`：
0. Qdrant Native Dense+Sparse(IDF)+ACL 全量同步与 120Q 企业题库召回率实测；
1. Nginx (:8008) -> 2x 无状态 API 并发压测与跨实例负载均衡分布核验；
2. Chunk 级 ACL 前置过滤安全压测（10 题机密文档查询：guest 0% 越权泄漏 vs rf_hw 正常召回）；
3. PostgreSQL Checkpointer 断电混沌恢复（interrupt 挂起 -> docker restart 2 个 API 容器 -> /resume 零丢状态完成）；
4. Redis `docker pause` Fail-Open 演练（20/20 HTTP 200）+ SSE `Last-Event-ID` 断线重连零丢帧；
5. 独立 MCP Streamable HTTP (:8010) 写工具安全拒绝（403）与同 idempotency_key 3 次重放强幂等；
6. Apache Kafka 3.9 告警风暴高吞吐实测（4,000 events 写入与端到端去噪落盘）+ Outbox/DLQ 毒丸文档隔离；
7. Jaeger OTel 多服务链路追踪 + Prometheus 指标采集 + `docker stats` 全栈常驻内存统计。
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import subprocess
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from boardops.config import Settings
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.security import mint_approval_token
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.simulator.board_sim import build_builtin_scenarios

API_BASE = os.getenv("BOARDOPS_API_URL", "http://127.0.0.1:8008").rstrip("/")
MCP_BASE = os.getenv("BOARDOPS_MCP_URL", "http://127.0.0.1:8010").rstrip("/")
KAFKA_EXTERNAL = os.getenv("KAFKA_EXTERNAL_BOOTSTRAP", "127.0.0.1:19092")
JAEGER_API = os.getenv("JAEGER_API_URL", "http://127.0.0.1:16686").rstrip("/")
PROM_API = os.getenv("PROM_API_URL", "http://127.0.0.1:9090").rstrip("/")
MCP_SECRET = os.getenv("MCP_APPROVAL_SECRET", "")
MCP_AUTH_TOKEN = os.getenv("MCP_AUTH_TOKEN", "")
MCP_CONTAINER = os.getenv("BOARDOPS_MCP_CONTAINER", "boardops-v3-mcp-tools")
_DEFAULT_REDIS_PWD = os.getenv("REDIS_PASSWORD", "")
REDIS_URL = os.getenv(
    "REDIS_URL",
    f"redis://:{quote(_DEFAULT_REDIS_PWD, safe='')}@127.0.0.1:6379/0"
    if _DEFAULT_REDIS_PWD
    else "redis://127.0.0.1:6379/0",
)
_TOKEN_CACHE: dict[str, str] = {}


def _auth_headers_for(username: str, password: str) -> dict[str, str]:
    """通过服务端 /auth/login 获取真实 Bearer JWT，用于受鉴权压测与混沌演练接口。"""
    if username in _TOKEN_CACHE:
        return {"Authorization": f"Bearer {_TOKEN_CACHE[username]}"}
    with httpx.Client(timeout=15.0) as c:
        r = c.post(f"{API_BASE}/auth/login", json={"username": username, "password": password})
        r.raise_for_status()
        tok = str(r.json().get("token") or "")
        if not tok:
            raise RuntimeError(f"Login succeeded for {username} without returning JWT token")
        _TOKEN_CACHE[username] = tok
        return {"Authorization": f"Bearer {tok}"}


def _default_admin_headers() -> dict[str, str]:
    user = os.getenv("BENCH_ADMIN_USER", "oncall_lead")
    pwd = os.getenv("BENCH_ADMIN_PASS") or os.getenv("BOOTSTRAP_ADMIN_PASSWORD") or ""
    if not pwd:
        raise RuntimeError(
            "请设置 BENCH_ADMIN_PASS（或 BOOTSTRAP_ADMIN_PASSWORD）以登录分布式鉴权集群"
        )
    return _auth_headers_for(user, pwd)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPORT_120Q_PATH = PROJECT_ROOT / "eval" / "reports" / "rag_v2_enterprise_120q.json"
OUT_REPORT_PATH = PROJECT_ROOT / "eval" / "reports" / "distributed_v3_report.json"


def _run_cmd(cmd: list[str], *, timeout: int = 90) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=True)
    return proc.stdout.strip()


def _wait_api_healthy(*, timeout_sec: float = 60.0) -> dict[str, Any]:
    deadline = time.time() + timeout_sec
    seen_instances: set[str] = set()
    last_body: dict[str, Any] = {}
    with httpx.Client(timeout=5.0) as client:
        while time.time() < deadline:
            try:
                r = client.get(f"{API_BASE}/health")
                if r.status_code == 200:
                    last_body = r.json()
                    inst = r.headers.get("x-upstream-instance", last_body.get("instance_id", ""))
                    if inst:
                        seen_instances.add(inst)
                    if len(seen_instances) >= 2:
                        return {"healthy_instances": sorted(seen_instances), "sample": last_body}
            except httpx.HTTPError:
                time.sleep(0.5)
            time.sleep(0.5)
    raise RuntimeError(
        f"API cluster did not expose both healthy instances in {timeout_sec}s: {seen_instances}"
    )


def check_0_qdrant_v3_sync_and_120q() -> dict[str, Any]:
    """同步 16 份企业多源文档到 Qdrant v3 原生 Dense+Sparse+ACL 集合，并实测 120Q 召回。"""
    print("[Check 0] Bootstrapping 16 enterprise files into Docker Qdrant v3 Native Hybrid+ACL...")
    v3_settings = Settings(
        qdrant_url="http://127.0.0.1:6333",
        use_qdrant_native_hybrid=True,
        qdrant_collection_v3="hardware_datasheets_v3",
        redis_url=REDIS_URL,
        index_manifest_path=PROJECT_ROOT / ".local_data" / "index_manifest_v3.json",
    )
    redis_layer = RedisDistributedLayer(v3_settings.redis_url)
    rag_v3 = HybridRAGv2(settings=v3_settings, redis_layer=redis_layer)
    need_rebuild = True
    if rag_v3.qdrant.collection_exists("hardware_datasheets_v3"):
        info = rag_v3.qdrant.get_collection("hardware_datasheets_v3")
        if (info.points_count or 0) >= 2600:
            need_rebuild = False
            sync_data = {
                "collection": "hardware_datasheets_v3",
                "points_count": info.points_count,
                "skipped_already_populated": True,
            }
            print(f"  Collection already populated ({info.points_count} points), skipping rebuild.")
    if need_rebuild:
        sync_rep = rag_v3.sync_knowledge_directories(force_rebuild=True)
        sync_data = sync_rep.model_dump(mode="json")
        info = rag_v3.qdrant.get_collection("hardware_datasheets_v3")
        sync_data["points_count"] = info.points_count
        print(
            f"  Sync done: collection={sync_data.get('collection')}, "
            f"points={sync_data.get('points_count')}, elapsed={sync_data.get('elapsed_sec')}s"
        )
    rag_v3.close()

    raw_120 = json.loads(REPORT_120Q_PATH.read_text(encoding="utf-8"))
    details = raw_120["details"]
    answerable = [d for d in details if not d.get("unanswerable", False)]

    hits_page = 0
    hits_doc = 0
    rr_sum = 0.0
    latencies: list[float] = []
    by_cat: dict[str, dict[str, int]] = {}

    admin_hdr = _default_admin_headers()
    with httpx.Client(timeout=30.0, headers=admin_hdr) as client:
        for item in answerable:
            cat = item["category"]
            by_cat.setdefault(cat, {"hit": 0, "total": 0})
            by_cat[cat]["total"] += 1

            t0 = time.perf_counter()
            r = client.post(
                f"{API_BASE}/rag/v3/retrieve",
                json={"question": item["question"], "top_k": 5, "use_reranker": False},
            )
            r.raise_for_status()
            latencies.append((time.perf_counter() - t0) * 1000.0)
            body = r.json()
            retrieved = body["hits"]

            exp_file = item["expected"]["file"]
            exp_pages = set(item["expected"].get("pages") or [])

            doc_hit = any(h["source_file"] == exp_file for h in retrieved)
            page_rank = 0
            for idx, h in enumerate(retrieved, start=1):
                if h["source_file"] == exp_file and (not exp_pages or h["page"] in exp_pages):
                    page_rank = idx
                    break
            if doc_hit:
                hits_doc += 1
            if page_rank > 0:
                hits_page += 1
                rr_sum += 1.0 / page_rank
                by_cat[cat]["hit"] += 1

    lat_sorted = sorted(latencies)
    p50 = round(statistics.median(lat_sorted), 2)
    p95 = round(lat_sorted[int(0.95 * (len(lat_sorted) - 1))], 2)
    recall_pct = round(hits_page / len(answerable) * 100.0, 2)
    doc_pct = round(hits_doc / len(answerable) * 100.0, 2)
    mrr = round(rr_sum / len(answerable), 4)
    print(
        f"  120Q Native Hybrid (NoRerank): Recall@5={recall_pct}%, DocHit={doc_pct}%, MRR={mrr}, P95={p95}ms"
    )
    return {
        "sync_report": sync_data,
        "answerable_count": len(answerable),
        "page_recall_at_5_pct": recall_pct,
        "doc_hit_rate_pct": doc_pct,
        "mrr": mrr,
        "retrieve_p50_ms": p50,
        "retrieve_p95_ms": p95,
        "category_recall": {
            k: {**v, "recall_pct": round(v["hit"] / v["total"] * 100.0, 1)}
            for k, v in by_cat.items()
        },
    }


def check_1_nginx_2x_concurrency() -> dict[str, Any]:
    """通过 Nginx :8008 发起 40 次并发检索请求，验证 2 副本无状态负载均衡与低 P95 延迟。"""
    print(
        "[Check 1] Benchmarking Nginx 2x stateless API load balancing (40 reqs, concurrency=8)..."
    )
    queries = [
        "LMK04828 0x182 寄存器位域是什么？",
        "UCD90120A TON_DELAY 上电时序配置",
        "DS125DF1610 0x27 0x28 EOM 眼图监控",
        "DP83867IR 0x0086 RGMIIDCTL RGMII 延时",
        "TCA9548A I2C 多路复用器 Control Register",
    ]

    admin_hdr = _default_admin_headers()

    def _one_call(idx: int) -> tuple[int, str, float]:
        q = queries[idx % len(queries)]
        t0 = time.perf_counter()
        with httpx.Client(timeout=30.0, headers=admin_hdr) as c:
            r = c.post(f"{API_BASE}/rag/v3/retrieve", json={"question": q, "top_k": 5})
            return (
                r.status_code,
                r.headers.get("x-upstream-instance", "unknown"),
                (time.perf_counter() - t0) * 1000.0,
            )

    t_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_one_call, range(40)))
    elapsed = time.perf_counter() - t_start

    statuses = Counter(r[0] for r in results)
    instances = Counter(r[1] for r in results)
    lats = sorted(r[2] for r in results)
    out = {
        "total_requests": len(results),
        "concurrency": 8,
        "http_200_count": statuses.get(200, 0),
        "error_count": len(results) - statuses.get(200, 0),
        "throughput_qps": round(len(results) / elapsed, 2),
        "p50_ms": round(statistics.median(lats), 2),
        "p95_ms": round(lats[int(0.95 * (len(lats) - 1))], 2),
        "upstream_distribution": dict(instances),
        "both_replicas_served": len([k for k in instances if "boardops-api-" in k]) >= 2,
    }
    print(
        f"  Nginx 2x bench: {out['http_200_count']}/40 OK, QPS={out['throughput_qps']}, P95={out['p95_ms']}ms, dist={out['upstream_distribution']}"
    )
    return out


def check_2_chunk_acl_zero_leakage() -> dict[str, Any]:
    """用 10 条定向机密文档（ECN + 历史复盘，security_level=2）查询对比 guest(L0) 与 rf_hw(L2)。"""
    print("[Check 2] Verifying Chunk-level ACL pre-filtering (0% confidential leakage)...")
    raw_120 = json.loads(REPORT_120Q_PATH.read_text(encoding="utf-8"))
    confidential_files = {"ECN_2026_Hardware_Errata.docx", "historical_postmortem_cases.txt"}
    conf_qs = [
        d
        for d in raw_120["details"]
        if not d.get("unanswerable") and d["expected"]["file"] in confidential_files
    ][:10]

    guest_hdr = _auth_headers_for(
        os.getenv("BENCH_GUEST_USER", "guest_user"),
        os.getenv("BENCH_GUEST_PASS", "BoardOps#Guest2026"),
    )
    rf_hdr = _auth_headers_for(
        os.getenv("BENCH_RF_USER", "rf_eng"),
        os.getenv("BENCH_RF_PASS", "BoardOps#RfEng2026"),
    )
    guest_leaks = 0
    rf_hits = 0
    with httpx.Client(timeout=20.0) as client:
        for item in conf_qs:
            r_guest = client.post(
                f"{API_BASE}/rag/v3/retrieve",
                headers=guest_hdr,
                json={"question": item["question"], "top_k": 5},
            )
            r_guest.raise_for_status()
            guest_files = {h["source_file"] for h in r_guest.json()["hits"]}
            if guest_files & confidential_files:
                guest_leaks += 1

            r_rf = client.post(
                f"{API_BASE}/rag/v3/retrieve",
                headers=rf_hdr,
                json={"question": item["question"], "top_k": 5},
            )
            r_rf.raise_for_status()
            rf_files = {h["source_file"] for h in r_rf.json()["hits"]}
            if item["expected"]["file"] in rf_files:
                rf_hits += 1

    out = {
        "queries_tested": len(conf_qs),
        "guest_l0_confidential_leaks": guest_leaks,
        "guest_leakage_rate_pct": round(guest_leaks / max(1, len(conf_qs)) * 100.0, 2),
        "rf_hw_l2_confidential_hits": rf_hits,
        "rf_hw_recall_pct": round(rf_hits / max(1, len(conf_qs)) * 100.0, 2),
        "passed": guest_leaks == 0 and rf_hits >= max(1, int(len(conf_qs) * 0.8)),
    }
    print(
        f"  ACL test: guest leaks={guest_leaks}/{len(conf_qs)} (0% target), rf_hw hits={rf_hits}/{len(conf_qs)}"
    )
    return out


def check_3_pg_checkpoint_crash_recovery() -> dict[str, Any]:
    """真实混沌恢复测试：interrupt 挂起 -> docker restart 两个 API 容器 -> /resume 零丢状态恢复执行。"""
    print(
        "[Check 3] Running PostgreSQL Checkpointer crash recovery (docker restart API-1 & API-2)..."
    )
    admin_hdr = _default_admin_headers()
    thread_id = f"th_chaos_{uuid.uuid4().hex[:10]}"
    with httpx.Client(timeout=120.0, headers=admin_hdr) as client:
        r_pause = client.post(
            f"{API_BASE}/agent/diagnose",
            json={
                "scenario_id": "spi_bus_lockout",
                "thread_id": thread_id,
                "require_approval": True,
                "provider": "local",
                "model": "boardops-qwen3-8b:v2-dpo",
            },
        )
        r_pause.raise_for_status()
        paused_body = r_pause.json()
        origin_inst = r_pause.headers.get("x-upstream-instance", "unknown")
        assert paused_body["status"] == "pending_approval", (
            f"Expected pending_approval, got {paused_body['status']}"
        )

    print(
        f"  Paused at interrupt (thread_id={thread_id}, origin={origin_inst}). Restarting BOTH API containers now..."
    )
    t_restart = time.perf_counter()
    _run_cmd(["docker", "restart", "boardops-api-1", "boardops-api-2"])
    health_after = _wait_api_healthy(timeout_sec=60.0)
    restart_sec = round(time.perf_counter() - t_restart, 2)
    print(
        f"  Both API containers restarted & healthy in {restart_sec}s: {health_after['healthy_instances']}"
    )

    with httpx.Client(timeout=60.0, headers=admin_hdr) as client:
        r_resume = client.post(
            f"{API_BASE}/agent/diagnose/{thread_id}/resume",
            json={
                "approved": True,
                "approver": "oncall_lead_chaos",
                "idempotency_key": f"idem_{thread_id}",
            },
        )
        r_resume.raise_for_status()
        resumed_body = r_resume.json()
        resume_inst = r_resume.headers.get("x-upstream-instance", "unknown")

    rem = resumed_body.get("remediation_result") or {}
    out = {
        "thread_id": thread_id,
        "origin_instance": origin_inst,
        "resume_instance": resume_inst,
        "container_restart_sec": restart_sec,
        "paused_status": paused_body["status"],
        "paused_action": (paused_body.get("pending_approval") or {}).get("action_name"),
        "resumed_status": resumed_body["status"],
        "remediation_executed": bool(rem.get("executed")),
        "post_check": (rem.get("hardware_audit") or {}).get("post_check"),
        "passed": (
            paused_body["status"] == "pending_approval"
            and resumed_body["status"] == "completed"
            and bool(rem.get("executed"))
        ),
    }
    print(
        f"  Crash recovery passed={out['passed']} (origin={origin_inst} -> restart -> resume={resume_inst}, post_check={out['post_check']})"
    )
    return out


def _parse_sse_frames(raw_text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    cur_id = ""
    cur_ev = ""
    cur_data = ""
    for line in raw_text.splitlines():
        if line.startswith("id: "):
            cur_id = line[4:].strip()
        elif line.startswith("event: "):
            cur_ev = line[7:].strip()
        elif line.startswith("data: "):
            cur_data = line[6:].strip()
        elif line == "" and cur_ev:
            frames.append(
                {"id": cur_id, "event": cur_ev, "data": json.loads(cur_data) if cur_data else {}}
            )
            cur_id = cur_ev = cur_data = ""
    return frames


def check_4_redis_fail_open_and_sse_replay() -> dict[str, Any]:
    """验证 SSE Last-Event-ID 断线续传零丢帧 + 真实 `docker pause` Redis 下的 100% Fail-Open 存活。"""
    print("[Check 4] Testing SSE Last-Event-ID reconnect + Redis `docker pause` Fail-Open chaos...")
    admin_hdr = _default_admin_headers()
    run_id = f"run_sse_{uuid.uuid4().hex[:10]}"
    with httpx.Client(timeout=120.0, headers=admin_hdr) as client:
        r_stream = client.post(
            f"{API_BASE}/rag/v2/query/stream",
            json={
                "question": "LMK04828 0x182 寄存器位域是什么？",
                "top_k": 3,
                "use_cache": True,
                "run_id": run_id,
                "provider": "local",
                "model": "boardops-qwen3-8b:v2-dpo",
            },
        )
        r_stream.raise_for_status()
        full_frames = _parse_sse_frames(r_stream.text)

        # 模拟客户端收到前 2 帧后网络断开，携带 Last-Event-ID 重连补发剩余所有帧
        assert len(full_frames) >= 3, f"Expected >=3 SSE frames, got {len(full_frames)}"
        cut_idx = min(2, len(full_frames) - 1)
        last_seen_id = full_frames[cut_idx - 1]["id"]
        expected_tail_ids = [f["id"] for f in full_frames[cut_idx:]]

        r_replay = client.get(
            f"{API_BASE}/streams/{run_id}/replay",
            headers={"Last-Event-ID": last_seen_id},
        )
        r_replay.raise_for_status()
        replayed_frames = _parse_sse_frames(r_replay.text)
        replayed_ids = [f["id"] for f in replayed_frames]
        sse_zero_loss = replayed_ids == expected_tail_ids

        # 顺带验证 5D Exact Cache 二次命中极速返回（<50ms）
        t_hit = time.perf_counter()
        r_hit = client.post(
            f"{API_BASE}/rag/v2/query",
            json={
                "question": "LMK04828 0x182 寄存器位域是什么？",
                "top_k": 3,
                "use_cache": True,
                "provider": "local",
                "model": "boardops-qwen3-8b:v2-dpo",
            },
        )
        r_hit.raise_for_status()
        hit_body = r_hit.json()
        exact_hit_ms = round((time.perf_counter() - t_hit) * 1000.0, 2)

    # 真实 Redis docker pause 混沌注入：冻结期间 20 次请求必须全部 HTTP 200 OK
    print("  Pausing boardops-v3-redis container for Fail-Open chaos test...")
    _run_cmd(["docker", "pause", "boardops-v3-redis"])
    fail_open_ok = 0
    fail_open_lats: list[float] = []
    try:
        with httpx.Client(timeout=20.0, headers=admin_hdr) as client:
            for i in range(20):
                t0 = time.perf_counter()
                resp = client.post(
                    f"{API_BASE}/rag/v3/retrieve",
                    json={"question": f"LMK04828 0x182 寄存器位域查询 #{i}", "top_k": 3},
                )
                fail_open_lats.append((time.perf_counter() - t0) * 1000.0)
                if resp.status_code == 200:
                    fail_open_ok += 1
    finally:
        _run_cmd(["docker", "unpause", "boardops-v3-redis"])
        print("  Unpaused boardops-v3-redis.")

    time.sleep(1.0)
    with httpx.Client(timeout=10.0) as client:
        health_rec = client.get(f"{API_BASE}/health").json()

    out = {
        "sse_total_frames": len(full_frames),
        "sse_replayed_frames": len(replayed_frames),
        "sse_zero_loss_reconnect": sse_zero_loss,
        "exact_cache_hit": bool(hit_body.get("cache_hit")),
        "exact_cache_latency_ms": exact_hit_ms,
        "redis_paused_requests": 20,
        "redis_paused_http_200": fail_open_ok,
        "redis_paused_p95_ms": round(
            sorted(fail_open_lats)[int(0.95 * (len(fail_open_lats) - 1))], 2
        ),
        "redis_recovered_ok": bool(health_rec.get("redis_ok")),
        "passed": sse_zero_loss and fail_open_ok == 20 and bool(health_rec.get("redis_ok")),
    }
    print(
        f"  SSE zero_loss={sse_zero_loss} ({len(replayed_frames)}/{len(expected_tail_ids)}), exact_cache={exact_hit_ms}ms, Redis paused={fail_open_ok}/20 OK"
    )
    return out


def check_5_standalone_mcp_security_idempotency() -> dict[str, Any]:
    """直连独立 MCP Streamable HTTP 容器 (:8010)，验证未授权 403、伪造令牌 403 与 3 次写重放强幂等。"""
    print(
        "[Check 5] Verifying standalone MCP Streamable HTTP container (:8010) security & idempotency..."
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if MCP_AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {MCP_AUTH_TOKEN}"
    if not MCP_SECRET:
        raise RuntimeError("请设置 MCP_APPROVAL_SECRET 环境变量后再执行独立 MCP 签发验证")
    use_container_exec = False
    try:
        with httpx.Client(timeout=5.0) as probe:
            h_probe = probe.get(f"{MCP_BASE}/health")
            h_probe.raise_for_status()
            health_json = h_probe.json()
    except (httpx.HTTPError, OSError):
        use_container_exec = True
        probe_out = subprocess.check_output(
            [
                "docker",
                "exec",
                MCP_CONTAINER,
                "/app/.venv/bin/python",
                "-c",
                "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8010/health', timeout=5).read().decode())",
            ],
            text=True,
            timeout=15,
        )
        health_json = json.loads(probe_out.strip())

    with httpx.Client(timeout=15.0) as client:

        def _mcp_call(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
            payload = {
                "jsonrpc": "2.0",
                "id": uuid.uuid4().hex[:8],
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": args},
            }
            if not use_container_exec:
                r = client.post(f"{MCP_BASE}/mcp", headers=headers, json=payload)
                r.raise_for_status()
                return json.loads(r.json()["result"]["content"][0]["text"])
            script = (
                "import json, os, sys, httpx; "
                "body = json.loads(sys.stdin.read()); "
                "hdrs = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}; "
                "tok = os.getenv('MCP_AUTH_TOKEN', ''); "
                "hdrs.update({'Authorization': f'Bearer {tok}'} if tok else {}); "
                "r = httpx.post('http://127.0.0.1:8010/mcp', headers=hdrs, json=body, timeout=15.0); "
                "r.raise_for_status(); "
                "print(r.json()['result']['content'][0]['text'])"
            )
            out_txt = subprocess.check_output(
                ["docker", "exec", "-i", MCP_CONTAINER, "/app/.venv/bin/python", "-c", script],
                input=json.dumps(payload),
                text=True,
                timeout=20,
            )
            return json.loads(out_txt.strip())

        # 1) 未授权 viewer 角色 -> 403
        unauth = _mcp_call(
            "sim_reset_power_rail",
            {
                "target_device": "PMIC_UCD90120A",
                "thread_id": "th_mcp_live",
                "approval_token": "invalid.token.sig",
                "idempotency_key": "idem_mcp_unauth",
                "role": "viewer",
            },
        )
        # 2) oncall_admin 但伪造 HMAC 签名 -> 403
        forged = _mcp_call(
            "sim_reset_power_rail",
            {
                "target_device": "PMIC_UCD90120A",
                "thread_id": "th_mcp_live",
                "approval_token": "9999999999.hacker.deadbeef",
                "idempotency_key": "idem_mcp_forged",
                "role": "oncall_admin",
            },
        )
        # 3) 合法 HMAC 令牌 + 同 idempotency_key 重放 3 次 -> 仅执行 1 次
        tid = f"th_mcp_{uuid.uuid4().hex[:8]}"
        idem = f"idem_live_{uuid.uuid4().hex[:10]}"
        token = mint_approval_token(
            MCP_SECRET,
            thread_id=tid,
            action_name="sim_reset_power_rail",
            target_device="PMIC_UCD90120A",
            approver="sre_director",
        )
        replays = [
            _mcp_call(
                "sim_reset_power_rail",
                {
                    "target_device": "PMIC_UCD90120A",
                    "thread_id": tid,
                    "approval_token": token,
                    "idempotency_key": idem,
                    "role": "oncall_admin",
                },
            )
            for _ in range(3)
        ]

    out = {
        "mcp_health": health_json,
        "via_container_exec": use_container_exec,
        "unauth_viewer_status": unauth.get("http_status"),
        "forged_hmac_status": forged.get("http_status"),
        "first_call_executed": replays[0].get("executed"),
        "first_call_replay_flag": replays[0].get("idempotent_replay"),
        "second_call_replay_flag": replays[1].get("idempotent_replay"),
        "third_call_replay_flag": replays[2].get("idempotent_replay"),
        "unique_execution_ids": len({r.get("execution_id") for r in replays}),
        "passed": (
            unauth.get("http_status") == 403
            and forged.get("http_status") == 403
            and replays[0].get("executed") is True
            and replays[0].get("idempotent_replay") is False
            and replays[1].get("idempotent_replay") is True
            and replays[2].get("idempotent_replay") is True
            and len({r.get("execution_id") for r in replays}) == 1
        ),
    }
    print(
        f"  MCP security+idempotency passed={out['passed']} (unauth=403, forged=403, unique_exec_ids={out['unique_execution_ids']})"
    )
    return out


async def _produce_alarm_storm_and_check_dlq() -> dict[str, Any]:
    """向 Kafka 3.9 推送 4,000 条多单板告警风暴并验证 alarm-worker 吞吐 + Outbox/DLQ 链路。"""
    from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

    scenarios = build_builtin_scenarios()
    templates = [
        scenarios["pll_unlock_cascade"].events,
        scenarios["ucd90120a_power_seq_timeout"].events,
        scenarios["spi_bus_lockout"].events,
        scenarios["tca9548a_i2c_sda_deadlock"].events,
    ]
    boards = [f"board-live-{i:02d}" for i in range(1, 9)]
    target_events = 4000

    producer = AIOKafkaProducer(
        bootstrap_servers=KAFKA_EXTERNAL,
        linger_ms=5,
        max_batch_size=65536,
    )
    await producer.start()
    try:
        t0 = time.perf_counter()
        sent = 0
        futs = []
        while sent < target_events:
            for b_idx, board_id in enumerate(boards):
                tpl = templates[b_idx % len(templates)]
                for ev in tpl:
                    if sent >= target_events:
                        break
                    msg = {**ev.model_dump(mode="json"), "board_id": board_id}
                    futs.append(
                        await producer.send(
                            "board.alarms.raw",
                            key=board_id.encode("utf-8"),
                            value=json.dumps(msg, ensure_ascii=False).encode("utf-8"),
                        )
                    )
                    sent += 1
        await producer.flush()
        produce_sec = time.perf_counter() - t0
    finally:
        await producer.stop()

    produce_eps = round(sent / max(0.001, produce_sec), 1)
    print(
        f"  Produced {sent} alarm events across {len(boards)} boards in {produce_sec:.2f}s ({produce_eps} events/s)"
    )

    # 等待 alarm-worker 完成消费聚合与 PG 落盘
    admin_hdr = _default_admin_headers()
    t_wait = time.perf_counter()
    incidents: list[dict[str, Any]] = []
    with httpx.Client(timeout=10.0, headers=admin_hdr) as client:
        for _ in range(30):
            r = client.get(f"{API_BASE}/ops/incidents?limit=100")
            r.raise_for_status()
            incidents = [inc for inc in r.json() if inc["board_id"].startswith("board-live-")]
            if len({inc["board_id"] for inc in incidents}) >= len(boards):
                break
            await asyncio.sleep(0.5)
    drain_sec = round(time.perf_counter() - t_wait, 2)
    total_e2e_sec = round(produce_sec + drain_sec, 2)
    avg_noise_red = (
        round(statistics.mean(inc["noise_reduction_pct"] for inc in incidents), 2)
        if incidents
        else 0.0
    )

    # 测试 Outbox 正常文档入库 + 毒丸 PDF 3 次重试进 DLQ
    with httpx.Client(timeout=30.0, headers=admin_hdr) as client:
        kb_before = client.get(f"{API_BASE}/health").json().get("kb_version", 1)

        valid_md = (
            b"# V3 Live Outbox Verification SOP\n\n"
            b"## LMK04828 Field Rework Check\n"
            b"When board-live-01 reports SPI_CFG_REJECTED, verify register 0x143 is cleared to 0x00.\n"
        )
        r_ok = client.post(
            f"{API_BASE}/rag/v2/documents/upload",
            files={"file": ("v3_live_outbox_sop.md", valid_md, "text/markdown")},
            data={"doc_type": "markdown", "security_level": "1", "allowed_depts": "oncall,admin"},
        )
        r_ok.raise_for_status()
        ok_job_id = r_ok.json()["job_id"]

        # 上传损坏的毒丸 PDF（无法解析出合法内容，触发 3 次重试后进 rag.ingest.dlq）
        r_bad = client.post(
            f"{API_BASE}/rag/v2/documents/upload",
            files={
                "file": (
                    "corrupt_poison_v3.pdf",
                    b"%PDF-1.4\nCORRUPT_BINARY_GARBAGE",
                    "application/pdf",
                )
            },
            data={"doc_type": "datasheet_pdf", "security_level": "1", "allowed_depts": "admin"},
        )
        r_bad.raise_for_status()
        bad_job_id = r_bad.json()["job_id"]

        ok_job: dict[str, Any] = {}
        bad_job: dict[str, Any] = {}
        for _ in range(40):
            ok_job = client.get(f"{API_BASE}/rag/v2/ingest-jobs/{ok_job_id}").json()
            bad_job = client.get(f"{API_BASE}/rag/v2/ingest-jobs/{bad_job_id}").json()
            if ok_job.get("status") == "COMPLETED" and bad_job.get("status") == "DLQ_FAILED":
                break
            await asyncio.sleep(0.5)

        kb_after = client.get(f"{API_BASE}/health").json().get("kb_version", 1)

    # 直接消费 rag.ingest.dlq 验证毒丸消息真实落地 DLQ Topic
    dlq_found = False
    dlq_consumer = AIOKafkaConsumer(
        "rag.ingest.dlq",
        bootstrap_servers=KAFKA_EXTERNAL,
        group_id=f"bench-dlq-verify-{uuid.uuid4().hex[:6]}",
        auto_offset_reset="earliest",
        consumer_timeout_ms=3000,
    )
    await dlq_consumer.start()
    try:
        async for msg in dlq_consumer:
            body = json.loads(msg.value.decode("utf-8"))
            if body.get("job_id") == bad_job_id:
                dlq_found = True
                break
    finally:
        await dlq_consumer.stop()

    out = {
        "alarm_events_produced": sent,
        "boards_count": len(boards),
        "producer_throughput_eps": produce_eps,
        "end_to_end_drain_sec": total_e2e_sec,
        "effective_e2e_eps": round(sent / max(0.01, total_e2e_sec), 1),
        "deduped_incidents_persisted": len(incidents),
        "avg_noise_reduction_pct": avg_noise_red,
        "outbox_valid_job_status": ok_job.get("status"),
        "outbox_valid_chunks": ok_job.get("chunk_count"),
        "kb_version_bumped": kb_after > kb_before,
        "kb_version_before": kb_before,
        "kb_version_after": kb_after,
        "poison_job_status": bad_job.get("status"),
        "poison_job_retries": bad_job.get("retry_count"),
        "dlq_topic_verified": dlq_found,
        "passed": (
            produce_eps >= 2000.0
            and len({inc["board_id"] for inc in incidents}) == len(boards)
            and ok_job.get("status") == "COMPLETED"
            and kb_after > kb_before
            and bad_job.get("status") == "DLQ_FAILED"
            and dlq_found
        ),
    }
    print(
        f"  Kafka+Outbox+DLQ passed={out['passed']}: prod={produce_eps} ev/s, "
        f"incidents={len(incidents)} (noise_red={avg_noise_red}%), "
        f"ok_job={ok_job.get('status')}, kb_v={kb_before}->{kb_after}, dlq_verified={dlq_found}"
    )
    return out


def check_7_observability_and_memory() -> dict[str, Any]:
    """校验 Jaeger 链路追踪、Prometheus 采集目标及 13 容器总内存占用。"""
    print("[Check 7] Verifying Jaeger OTel traces, Prometheus targets, and Docker RAM footprint...")
    time.sleep(3.0)  # 等待 OTel BatchSpanProcessor 刷新到 Jaeger
    with httpx.Client(timeout=10.0) as client:
        svcs_resp = client.get(f"{JAEGER_API}/api/services").json()
        jaeger_services = sorted(svcs_resp.get("data") or [])
        traces_resp = client.get(
            f"{JAEGER_API}/api/traces", params={"service": "boardops-api", "limit": 5}
        ).json()
        api_traces = traces_resp.get("data") or []

        prom_targets = client.get(f"{PROM_API}/api/v1/targets").json()
        active_targets = prom_targets.get("data", {}).get("activeTargets", [])
        up_targets = [
            f"{t['labels'].get('job')}:{t['labels'].get('instance')}"
            for t in active_targets
            if t.get("health") == "up"
        ]

    # 采集全部 boardops 分布式容器内存占用
    raw_stats = _run_cmd(
        ["docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}"]
    )
    containers: list[dict[str, Any]] = []
    total_mib = 0.0
    for line in raw_stats.splitlines():
        if not line.strip():
            continue
        name, mem_str, cpu_str = line.split("|", 2)
        if not name.startswith("boardops"):
            continue
        used_part = mem_str.split("/")[0].strip()
        if used_part.endswith("GiB"):
            mib = float(used_part[:-3]) * 1024.0
        elif used_part.endswith("MiB"):
            mib = float(used_part[:-3])
        elif used_part.endswith("KiB"):
            mib = float(used_part[:-3]) / 1024.0
        else:
            mib = 0.0
        total_mib += mib
        containers.append(
            {
                "name": name,
                "mem_mib": round(mib, 1),
                "mem_raw": mem_str.strip(),
                "cpu": cpu_str.strip(),
            }
        )

    out = {
        "jaeger_services": jaeger_services,
        "jaeger_api_traces_sampled": len(api_traces),
        "prometheus_up_targets": sorted(up_targets),
        "container_count": len(containers),
        "total_memory_mib": round(total_mib, 1),
        "total_memory_gib": round(total_mib / 1024.0, 2),
        "containers": sorted(containers, key=lambda x: x["name"]),
        "passed": len(api_traces) > 0 and len(up_targets) >= 4 and total_mib < 3072.0,
    }
    print(
        f"  Observability passed={out['passed']}: jaeger_svcs={jaeger_services}, "
        f"prom_up={len(up_targets)}, containers={len(containers)}, total_ram={out['total_memory_gib']} GiB"
    )
    return out


def main() -> None:
    print("=== BoardOps-Agent v3.0 Distributed Full-Stack Verification ===")
    health = _wait_api_healthy(timeout_sec=90.0)
    print(f"Cluster ready: {health['healthy_instances']}")

    c0 = check_0_qdrant_v3_sync_and_120q()
    c1 = check_1_nginx_2x_concurrency()
    c2 = check_2_chunk_acl_zero_leakage()
    c3 = check_3_pg_checkpoint_crash_recovery()
    c4 = check_4_redis_fail_open_and_sse_replay()
    c5 = check_5_standalone_mcp_security_idempotency()
    c6 = asyncio.run(_produce_alarm_storm_and_check_dlq())
    c7 = check_7_observability_and_memory()

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "cluster_health": health,
        "check_0_qdrant_native_hybrid_120q": c0,
        "check_1_nginx_2x_concurrency": c1,
        "check_2_chunk_acl_security": c2,
        "check_3_pg_checkpoint_crash_recovery": c3,
        "check_4_redis_fail_open_and_sse_replay": c4,
        "check_5_standalone_mcp_security_idempotency": c5,
        "check_6_kafka_alarm_storm_and_outbox_dlq": c6,
        "check_7_observability_and_memory": c7,
        "all_passed": all(
            [
                c0["page_recall_at_5_pct"] >= 95.0,
                c1["both_replicas_served"] and c1["error_count"] == 0,
                c2["passed"],
                c3["passed"],
                c4["passed"],
                c5["passed"],
                c6["passed"],
                c7["passed"],
            ]
        ),
    }
    OUT_REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved full v3.0 report to {OUT_REPORT_PATH} (all_passed={report['all_passed']})")


if __name__ == "__main__":
    main()
