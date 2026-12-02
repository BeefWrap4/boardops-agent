"""Redpanda / Kafka 实时告警风暴窗口去噪聚合 Worker（alarm-worker）。

核心职责：
1. 消费 `board.alarms.raw`（4 分区，按 board_id 分区路由保障同单板事件顺序性）；
2. 在内存执行按 board_id 隔离的时间窗口确定性告警去噪（aggregate_alarm_storm）与寄存器位域解码；
3. 按 `incident_id` 幂等落盘至 PostgreSQL `incident_records`，避免告警风暴重复拉起 LLM 诊断；
4. 向 `board.incidents.deduped` 推送去噪后的事故事件，并在 `:9101/metrics` 暴露 Prometheus 吞吐指标。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from boardops.config import get_settings
from boardops.ops.pg_store import create_trace_store
from boardops.ops.telemetry import (
    init_telemetry,
    record_alarm_events,
    record_incident_created,
    trace_span,
)
from boardops.simulator.board_sim import AlarmEvent, aggregate_alarm_storm
from boardops.tools.fault_tree import query_fault_tree
from boardops.tools.register_tools import parse_register_hex
from boardops.workers import ensure_kafka_topics

logging.basicConfig(level=logging.INFO, format="%(asctime)s [alarm-worker] %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


class AlarmStormWindowBuffer:
    """按 board_id 隔离的实时告警风暴窗口聚合与确定性初诊引擎（支持离线单测与线上高频消费）。"""

    def __init__(
        self,
        *,
        window_sec: float = 1.5,
        max_events_per_board: int = 500,
        dedup_bucket_sec: int = 30,
    ) -> None:
        self.window_sec = window_sec
        self.max_events_per_board = max_events_per_board
        self.dedup_bucket_sec = dedup_bucket_sec
        self._buffers: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._first_seen_ts: dict[str, float] = {}
        self._last_seen_ts: dict[str, float] = {}

    def add_event(self, board_id: str, event_dict: dict[str, Any], *, now: float | None = None) -> bool:
        """向指定单板窗口追加原始告警；若触发批量上限则返回 True 提示立即刷盘。"""
        ts = now if now is not None else time.monotonic()
        if board_id not in self._first_seen_ts:
            self._first_seen_ts[board_id] = ts
        self._last_seen_ts[board_id] = ts
        self._buffers[board_id].append(event_dict)
        return len(self._buffers[board_id]) >= self.max_events_per_board

    def due_boards(self, *, now: float | None = None, force_all: bool = False) -> list[str]:
        """返回已达到窗口时间或静默间隙的单板列表。"""
        ts = now if now is not None else time.monotonic()
        ready: list[str] = []
        for board_id, events in list(self._buffers.items()):
            if not events:
                continue
            age = ts - self._first_seen_ts.get(board_id, ts)
            idle = ts - self._last_seen_ts.get(board_id, ts)
            if (
                force_all
                or len(events) >= self.max_events_per_board
                or age >= self.window_sec
                or (idle >= 0.4 and len(events) >= 5)
            ):
                ready.append(board_id)
        return ready

    def flush_board(
        self,
        board_id: str,
        *,
        store: Any | None = None,
    ) -> dict[str, Any] | None:
        """对指定单板窗口内积累的原始告警执行确定性去噪、寄存器解码、故障树初诊并幂等落盘。"""
        raw_items = self._buffers.pop(board_id, [])
        self._first_seen_ts.pop(board_id, None)
        self._last_seen_ts.pop(board_id, None)
        if not raw_items:
            return None

        t0 = time.perf_counter()
        with trace_span(
            "worker.alarm.flush_window",
            {"board_id": board_id, "raw_count": len(raw_items)},
        ):
            events: list[AlarmEvent] = []
            for item in raw_items:
                try:
                    events.append(AlarmEvent.model_validate(item))
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Skipping malformed alarm event on %s: %s", board_id, exc)
            if not events:
                return None

            summary = aggregate_alarm_storm(events)
            first = summary.first_abnormal_event
            primary_device = first.device if first else "UNKNOWN"
            primary_alarm = first.alarm_code if first else "UNKNOWN"

            decoded_anomalies: list[str] = []
            mode_pin_meaning = ""
            decoded_regs: list[dict[str, Any]] = []
            for cluster in summary.clusters:
                if cluster.register_schema and cluster.register_hex:
                    try:
                        parsed = parse_register_hex(cluster.register_schema, cluster.register_hex)
                        decoded_regs.append(parsed.model_dump(mode="json"))
                        if cluster.device == primary_device:
                            decoded_anomalies.extend(parsed.anomalies)
                            for f in parsed.fields:
                                if f.name == "MODE_PINS":
                                    mode_pin_meaning = f.meaning
                    except ValueError:
                        pass

            hint = query_fault_tree(
                primary_device=primary_device,
                primary_alarm_code=primary_alarm,
                decoded_anomalies=decoded_anomalies,
                mode_pin_meaning=mode_pin_meaning,
            )

            # 基于首条告警事件时间戳分桶（而非 flush 墙上时钟），保证重放幂等且不随消费延迟漂移
            event_ts = time.time()
            if first is not None and getattr(first, "timestamp", None):
                try:
                    dt = datetime.fromisoformat(str(first.timestamp))
                    event_ts = dt.timestamp()
                except ValueError:
                    pass
            bucket = int(event_ts // max(1, self.dedup_bucket_sec))
            incident_id = f"inc_{board_id}_{primary_device}_{primary_alarm}_{bucket}"
            agg_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            diagnosis_payload = {
                "incident_id": incident_id,
                "board_id": board_id,
                "suspected_root_device": hint.suspected_root_device,
                "suspected_category": hint.suspected_category,
                "matched_rule_id": hint.matched_rule_id,
                "sufficient_evidence": hint.sufficient_evidence,
                "decoded_registers": decoded_regs,
                "hardware_check_steps": hint.hardware_check_steps,
                "aggregation_latency_ms": agg_ms,
                "processed_at": datetime.now(UTC).isoformat(),
            }

            created = True
            if store is not None and hasattr(store, "save_incident_record"):
                created = bool(
                    store.save_incident_record(
                        incident_id=incident_id,
                        board_id=board_id,
                        primary_device=primary_device,
                        primary_alarm_code=primary_alarm,
                        raw_event_count=summary.raw_event_count,
                        unique_cluster_count=summary.unique_cluster_count,
                        noise_reduction_pct=summary.noise_reduction_pct,
                        status="DIAGNOSED",
                        diagnosis=diagnosis_payload,
                    )
                )

            record_alarm_events(board_id, summary.raw_event_count)
            if created:
                record_incident_created(primary_device)

            return {
                "incident_id": incident_id,
                "board_id": board_id,
                "created": created,
                "raw_event_count": summary.raw_event_count,
                "unique_cluster_count": summary.unique_cluster_count,
                "noise_reduction_pct": summary.noise_reduction_pct,
                "primary_device": primary_device,
                "primary_alarm_code": primary_alarm,
                "aggregation_latency_ms": agg_ms,
                "diagnosis": diagnosis_payload,
            }


async def run_alarm_worker() -> None:
    """持续运行 Redpanda 实时告警风暴消费与去噪聚合循环。"""
    from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
    from prometheus_client import start_http_server

    settings = get_settings()
    bootstrap = settings.kafka_bootstrap_servers.strip() or os.getenv(
        "KAFKA_BOOTSTRAP_SERVERS", "redpanda:9092"
    )
    metrics_port = int(os.getenv("WORKER_METRICS_PORT", "9101"))
    start_http_server(metrics_port)
    init_telemetry(service_name="boardops-alarm-worker", settings=settings)

    store = create_trace_store(settings)
    await ensure_kafka_topics(bootstrap)

    consumer = AIOKafkaConsumer(
        "board.alarms.raw",
        bootstrap_servers=bootstrap,
        group_id="boardops-alarm-workers",
        auto_offset_reset="earliest",
        enable_auto_commit=False,
        max_poll_records=500,
    )
    producer = AIOKafkaProducer(bootstrap_servers=bootstrap)

    await consumer.start()
    await producer.start()
    logger.info(
        "alarm-worker started (bootstrap=%s, metrics=:%d)",
        bootstrap,
        metrics_port,
    )

    window_buf = AlarmStormWindowBuffer(
        window_sec=float(os.getenv("ALARM_WINDOW_SEC", "1.0")),
        max_events_per_board=int(os.getenv("ALARM_MAX_BATCH", "500")),
    )

    try:
        while True:
            batch = await consumer.getmany(timeout_ms=250, max_records=1000)
            flushed_any = False
            flush_failed = False
            for records in batch.values():
                for rec in records:
                    try:
                        payload = json.loads(rec.value.decode("utf-8"))
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Skipping undecodable Kafka record: %s", exc)
                        continue
                    board_id = str(
                        payload.get("board_id")
                        or (rec.key.decode("utf-8") if rec.key else "board-default")
                    )
                    should_flush = window_buf.add_event(board_id, payload)
                    if should_flush:
                        try:
                            inc = await asyncio.to_thread(window_buf.flush_board, board_id, store=store)
                            if inc is not None:
                                await producer.send_and_wait(
                                    "board.incidents.deduped",
                                    key=board_id.encode("utf-8"),
                                    value=json.dumps(inc, ensure_ascii=False).encode("utf-8"),
                                )
                                flushed_any = True
                        except Exception as exc:  # noqa: BLE001
                            flush_failed = True
                            logger.error("Failed to flush/publish alarm incident for %s: %s", board_id, exc)

            for board_id in window_buf.due_boards():
                try:
                    inc = await asyncio.to_thread(window_buf.flush_board, board_id, store=store)
                    if inc is not None:
                        await producer.send_and_wait(
                            "board.incidents.deduped",
                            key=board_id.encode("utf-8"),
                            value=json.dumps(inc, ensure_ascii=False).encode("utf-8"),
                        )
                        flushed_any = True
                        logger.info(
                            "Flushed incident %s (board=%s, raw=%d -> clusters=%d, noise_reduction=%.1f%%, %.2fms)",
                            inc["incident_id"],
                            board_id,
                            inc["raw_event_count"],
                            inc["unique_cluster_count"],
                            inc["noise_reduction_pct"],
                            inc["aggregation_latency_ms"],
                        )
                except Exception as exc:  # noqa: BLE001
                    flush_failed = True
                    logger.error("Failed to flush due alarm incident for %s: %s", board_id, exc)

            # 仅当窗口事件已成功持久化并确认送达下游 Kafka 后才手动提交偏移量（At-Least-Once，零静默丢事件）
            if flushed_any and not flush_failed and not any(window_buf._buffers.values()):
                await consumer.commit()
    finally:
        await consumer.stop()
        await producer.stop()


if __name__ == "__main__":
    asyncio.run(run_alarm_worker())
