"""生产级分层并发压测、SSE 首字延迟 (TTFT) 与硬件语义缓存基准测试脚本。

用于用真实压测数据回答社招高频压力面问题：
1. 确定性工具层（寄存器解析 + 告警去噪）在 1/4/8/16 并发下的真实 QPS 与 P95；
2. V2a 混合检索层（Qdrant + BM25 + RRF）在 1/4/8 并发下的吞吐与延迟；
3. 硬件实体双重门控语义缓存的真实加速比 + “0x182 vs 0x184 零误命中”实证；
4. SSE 真流式 TTFT（首字延迟）vs 完整生成耗时的感知延迟降幅；
5. 本地 Ollama 单卡 RTX 5090 D 在并发 1 vs 4 下的真实 GPU 排队延迟拐点（支撑切 vLLM 的架构结论）。

运行方式：
    uv run python eval/bench_concurrency.py
"""

from __future__ import annotations

import concurrent.futures
import json
import statistics
import time
from pathlib import Path
from typing import Any

from boardops.config import get_settings
from boardops.rag.baseline import create_qdrant_client
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.simulator.board_sim import aggregate_alarm_storm, build_builtin_scenarios
from boardops.tools.register_tools import parse_register_hex


def _p95(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return round(s[min(len(s) - 1, round(0.95 * (len(s) - 1)))], 2)


def bench_concurrent(fn, total_requests: int, concurrency: int) -> dict[str, Any]:
    """用线程池执行并发压测，返回 QPS、Avg、P50、P95 延迟。"""
    latencies: list[float] = []

    def _one(_: int) -> float:
        t0 = time.perf_counter()
        fn()
        return (time.perf_counter() - t0) * 1000.0

    t_all = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        latencies = list(pool.map(_one, range(total_requests)))
    wall_sec = max(1e-6, time.perf_counter() - t_all)

    return {
        "concurrency": concurrency,
        "requests": total_requests,
        "qps": round(total_requests / wall_sec, 2),
        "avg_ms": round(statistics.mean(latencies), 2),
        "p50_ms": round(statistics.median(latencies), 2),
        "p95_ms": _p95(latencies),
    }


def main() -> None:
    settings = get_settings()
    scenarios = build_builtin_scenarios()
    s1_events = scenarios["pll_unlock_cascade"].events
    qdrant, qdrant_mode = create_qdrant_client(settings)

    try:
        rag = HybridRAGv2(settings, qdrant_client=qdrant, qdrant_mode=qdrant_mode)

        # 1. 确定性工具层并发压测（1 / 4 / 8 / 16 并发）
        print("[1/4] 压测确定性硬件工具层（告警风暴去噪 + 寄存器位域解码）...")

        def _det_task() -> None:
            aggregate_alarm_storm(s1_events)
            parse_register_hex("TI_LMK04828_PLL_STATUS", "0x5C")
            parse_register_hex("XILINX_7SERIES_CONFIG_STAT", "0x00000103")

        det_results = {
            f"c{c}": bench_concurrent(_det_task, total_requests=max(40, c * 15), concurrency=c)
            for c in (1, 4, 8, 16)
        }
        print(
            f"      16 并发吞吐: {det_results['c16']['qps']} QPS | P95: {det_results['c16']['p95_ms']} ms"
        )

        # 2. V2a 混合检索并发压测（先做 1 次预热排除 Ollama 首次冷加载 bge-m3 显存耗时）
        print("[2/4] 压测 V2a 混合检索层（Qdrant + 硬件 BM25 + RRF，含预热）...")
        sample_q = "LMK04828 寄存器 0x184 的各个位域分别用于回读什么状态？"
        rag.retrieve(sample_q, top_k=5, use_reranker=False)
        ret_results = {
            f"c{c}": bench_concurrent(
                lambda: rag.retrieve(sample_q, top_k=5, use_reranker=False),
                total_requests=c * 3,
                concurrency=c,
            )
            for c in (1, 4, 8)
        }
        print(
            f"      1并发 P95={ret_results['c1']['p95_ms']}ms | "
            f"4并发 QPS={ret_results['c4']['qps']} P95={ret_results['c4']['p95_ms']}ms | "
            f"8并发 QPS={ret_results['c8']['qps']} P95={ret_results['c8']['p95_ms']}ms"
        )

        # 3. 硬件实体双重门控语义缓存实测 + SSE 首字延迟 (TTFT) 实测（先预热主模型排除冷启动）
        print("[3/4] 实测 SSE 真流式首字延迟 (TTFT) 与硬件实体门控语义缓存...")
        rag.llm.generate("ok", provider="local", max_tokens=8, disable_thinking=True)
        rag.semantic_cache.clear()

        sse_done: dict[str, Any] = {}
        t_cold = time.perf_counter()
        for ev in rag.query_stream(
            sample_q, top_k=5, use_reranker=False, use_cache=True, provider="local"
        ):
            if ev["event"] == "done":
                sse_done = ev
        cold_total_ms = round((time.perf_counter() - t_cold) * 1000.0, 2)
        ttft_ms = float(sse_done.get("ttft_ms", cold_total_ms))
        wait_reduction = round((1.0 - ttft_ms / max(cold_total_ms, 1.0)) * 100.0, 1)

        # 同寄存器换种问法 (0x0184 vs 0x184) -> 实测 bge-m3 相似度 ~0.92，实体门控一致 -> 精准命中！
        paraphrase_q = "请解释 LMK04828 芯片 0x0184 寄存器各 bit 位域的回读状态"
        t_hit = time.perf_counter()
        hit_ans = rag.query(
            paraphrase_q,
            top_k=5,
            use_reranker=False,
            use_cache=True,
            provider="local",
        )
        hit_ms = round((time.perf_counter() - t_hit) * 1000.0, 2)

        # 不同寄存器同句式 (0x182 vs 0x184) -> 向量相似度高达 ~0.976，但实体门控强制拦截！
        other_q = "LMK04828 寄存器 0x182 的各个位域分别用于回读什么状态？"
        other_vec = rag.embedder.embed_batch([other_q], batch_size=1)[0]
        false_hit_res, _ = rag.semantic_cache.lookup(
            other_q,
            other_vec,
            provider="local",
            use_reranker=False,
        )
        false_hit_blocked = false_hit_res is None
        speedup = round(cold_total_ms / max(hit_ms, 0.1), 1)
        print(
            f"      SSE TTFT={ttft_ms}ms vs 整句={cold_total_ms}ms (等待感知降低 {wait_reduction}%) | "
            f"语义缓存命中={hit_ans.cache_hit} (sim={hit_ans.cache_similarity}, {hit_ms}ms, 提速 {speedup}x) | "
            f"0x182高相似(0.976)防误命中={false_hit_blocked}"
        )

        # 4. 本机 Ollama GPU 排队拐点实测（并发 1 vs 并发 4）
        print("[4/4] 实测本机 Ollama 单卡 RTX 5090 D 并发 1 vs 4 推理排队拐点...")
        short_prompt = "用 20 字以内说明什么是锁相环 Holdover 模式。"
        c1_llm = bench_concurrent(
            lambda: rag.llm.generate(
                short_prompt, provider="local", max_tokens=64, disable_thinking=True
            ),
            total_requests=2,
            concurrency=1,
        )
        c4_llm = bench_concurrent(
            lambda: rag.llm.generate(
                short_prompt, provider="local", max_tokens=64, disable_thinking=True
            ),
            total_requests=4,
            concurrency=4,
        )
        print(
            f"      Ollama 1并发 P95={c1_llm['p95_ms']}ms ({c1_llm['qps']} QPS) -> "
            f"4并发 P95={c4_llm['p95_ms']}ms ({c4_llm['qps']} QPS)"
        )

        report = {
            "qdrant_mode": qdrant_mode,
            "local_model": settings.local_llm_model,
            "deterministic_tools": det_results,
            "deterministic_tools_c16": det_results["c16"],
            "v2a_hybrid_retrieval": ret_results,
            "sse_streaming": {
                "ttft_ms": ttft_ms,
                "total_ms": cold_total_ms,
                "perceived_wait_reduction_pct": wait_reduction,
            },
            "semantic_cache": {
                "cold_ms": cold_total_ms,
                "cache_hit": hit_ans.cache_hit,
                "cache_similarity": hit_ans.cache_similarity,
                "cache_hit_ms": hit_ms,
                "speedup_x": speedup,
                "false_hit_blocked": false_hit_blocked,
            },
            "ollama_gpu_queue": {
                "c1": c1_llm,
                "c4": c4_llm,
                "c1_p95_ms": c1_llm["p95_ms"],
                "c4_p95_ms": c4_llm["p95_ms"],
            },
        }
        out_path = Path("eval/reports/concurrency_bench.json")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n分层并发压测报告已保存至: {out_path}")
    finally:
        qdrant.close()


if __name__ == "__main__":
    main()
