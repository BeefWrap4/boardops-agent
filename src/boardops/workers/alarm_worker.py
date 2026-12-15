"""Redpanda / Kafka 实时告警风暴窗口去噪聚合 Worker（alarm-worker）。

核心职责：
1. 消费 `board.alarms.raw`（4 分区，按 board_id 分区路由保障同单板事件顺序性）；
2. 在内存执行按 board_id 隔离的时间窗口确定性告警去噪（aggregate_alarm_storm）与寄存器位域解码；
3. 按 `incident_id` 幂等落盘至 PostgreSQL `incident_records`，避免告警风暴重复拉起 LLM 诊断；
4. 向 `board.incidents.deduped` 推送去噪后的事故事件，并在 `:9101/metrics` 暴露 Prometheus 吞吐指标。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import signal
import time
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from boardops.config import get_settings
from boardops.ops.pg_store import create_trace_store
from boardops.ops.telemetry import (
    init_telemetry,
    record_alarm_events,
    record_dlq_message,
    record_incident_created,
    shutdown_telemetry,
    start_internal_metrics_server,
    trace_span,
)
from boardops.simulator.board_sim import AlarmEvent, aggregate_alarm_storm
from boardops.tools.fault_tree import query_fault_tree
from boardops.tools.register_tools import parse_register_hex
from boardops.workers import ensure_kafka_topics

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [alarm-worker] %(levelname)s %(message)s"
)
logger = logging.getLogger(__name__)


WindowKey = tuple[str, str]


class AlarmStormWindowBuffer:
    """按 (tenant_id, board_id) 严格隔离的实时告警风暴窗口聚合与确定性初诊引擎（支持离线单测与线上高频消费）。"""

    def __init__(
        self,
        *,
        window_sec: float = 1.5,
        max_events_per_board: int = 500,
        dedup_bucket_sec: int = 30,
        max_active_boards: int = 2000,
        max_total_buffered_events: int = 50_000,
    ) -> None:
        self.window_sec = window_sec
        self.max_events_per_board = max_events_per_board
        self.dedup_bucket_sec = dedup_bucket_sec
        self.max_active_boards = max(16, int(max_active_boards))
        self.max_total_buffered_events = max(max_events_per_board, int(max_total_buffered_events))
        self._buffers: dict[WindowKey, list[dict[str, Any]]] = defaultdict(list)
        self._key_offsets: dict[WindowKey, list[tuple[Any, int]]] = defaultdict(list)
        self._first_seen_ts: dict[WindowKey, float] = {}
        self._last_seen_ts: dict[WindowKey, float] = {}
        self._fail_counts: dict[WindowKey, int] = defaultdict(int)
        self._next_retry_ts: dict[WindowKey, float] = {}
        self._total_buffered: int = 0

    def _resolve_key(
        self,
        board_or_key: str | WindowKey,
        *,
        tenant_id: str | None = None,
    ) -> WindowKey:
        if isinstance(board_or_key, tuple):
            return (str(board_or_key[0] or "default").strip() or "default", str(board_or_key[1]))
        raw_board = str(board_or_key)
        if tenant_id is not None:
            return (str(tenant_id or "default").strip() or "default", raw_board)
        if ("default", raw_board) in self._buffers:
            return ("default", raw_board)
        matches = [k for k in self._buffers if k[1] == raw_board]
        if len(matches) == 1:
            return matches[0]
        return ("default", raw_board)

    def discard_board(self, board_id: str | WindowKey, *, tenant_id: str | None = None) -> None:
        """显式清理已完成持久化与 Kafka ACK 的 (tenant_id, board_id) 窗口缓冲。"""
        key = self._resolve_key(board_id, tenant_id=tenant_id)
        removed = self._buffers.pop(key, None)
        if removed:
            self._total_buffered = max(0, self._total_buffered - len(removed))
        self._key_offsets.pop(key, None)
        self._first_seen_ts.pop(key, None)
        self._last_seen_ts.pop(key, None)
        self._fail_counts.pop(key, None)
        self._next_retry_ts.pop(key, None)

    def purge_partitions(self, revoked_tps: set[Any]) -> None:
        """Kafka Rebalance 分区撤销时清理对应分区的未刷盘偏移记录，防提交已失权分区报错。"""
        if not revoked_tps:
            return
        for key in list(self._key_offsets.keys()):
            kept = [(tp, off) for tp, off in self._key_offsets[key] if tp not in revoked_tps]
            if not kept:
                self.discard_board(key)
            else:
                self._key_offsets[key] = kept

    def is_over_capacity(self) -> bool:
        return (
            len(self._buffers) >= self.max_active_boards
            or self._total_buffered >= self.max_total_buffered_events
        )

    def peek_raw_events(
        self, board_id: str | WindowKey, *, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        key = self._resolve_key(board_id, tenant_id=tenant_id)
        return list(self._buffers.get(key) or [])

    def record_flush_failure(
        self, board_id: str | WindowKey, *, tenant_id: str | None = None, now: float | None = None
    ) -> int:
        key = self._resolve_key(board_id, tenant_id=tenant_id)
        self._fail_counts[key] += 1
        fails = self._fail_counts[key]
        ts = now if now is not None else time.monotonic()
        self._next_retry_ts[key] = ts + min(16.0, 0.5 * (2 ** (fails - 1)))
        return fails

    def get_min_uncommitted_offsets(self) -> dict[Any, int]:
        """返回每个分区当前仍在内存缓冲中未刷盘的最小偏移量（用于分区级安全推进 commit）。"""
        mins: dict[Any, int] = {}
        for offsets in self._key_offsets.values():
            for tp, off in offsets:
                if tp not in mins or off < mins[tp]:
                    mins[tp] = off
        return mins

    def add_event(
        self,
        board_id: str,
        event_dict: dict[str, Any],
        *,
        tenant_id: str | None = None,
        now: float | None = None,
        tp: Any = None,
        offset: int | None = None,
    ) -> bool:
        """向指定 (tenant_id, board_id) 窗口追加原始告警；若触发批量上限则返回 True 提示立即刷盘。"""
        eff_tenant = str(tenant_id or event_dict.get("tenant_id") or "default").strip() or "default"
        key: WindowKey = (eff_tenant, str(board_id))
        ts = now if now is not None else time.monotonic()
        if key not in self._first_seen_ts:
            self._first_seen_ts[key] = ts
        self._last_seen_ts[key] = ts
        self._buffers[key].append(event_dict)
        self._total_buffered += 1
        if tp is not None and offset is not None:
            self._key_offsets[key].append((tp, int(offset)))
        # 严格遵守失败退避期，防止高频告警风暴在数毫秒内绕过指数退避耗尽全部重试次数
        return len(
            self._buffers[key]
        ) >= self.max_events_per_board and ts >= self._next_retry_ts.get(key, 0.0)

    def due_boards(
        self,
        *,
        now: float | None = None,
        force_all: bool = False,
        respect_backoff: bool = False,
    ) -> list[WindowKey]:
        """返回已达到窗口时间或静默间隙的 (tenant_id, board_id) 列表（自动遵守失败退避期）。"""
        ts = now if now is not None else time.monotonic()
        ready: list[WindowKey] = []
        for key, events in list(self._buffers.items()):
            if not events:
                continue
            if (not force_all or respect_backoff) and ts < self._next_retry_ts.get(key, 0.0):
                continue
            age = ts - self._first_seen_ts.get(key, ts)
            idle = ts - self._last_seen_ts.get(key, ts)
            if (
                force_all
                or len(events) >= self.max_events_per_board
                or age >= self.window_sec
                or (idle >= 0.4 and len(events) >= 5)
            ):
                ready.append(key)
        return ready

    def flush_board(
        self,
        board_id: str | WindowKey,
        *,
        tenant_id: str | None = None,
        store: Any | None = None,
        remove_on_success: bool = True,
        emit_metrics: bool = True,
        malformed_out: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """对指定 (tenant_id, board_id) 窗口内积累的原始告警执行确定性去噪、寄存器解码、故障树初诊并幂等落盘。

        采用 peek-then-pop 语义：仅在落盘成功后才清空内存缓冲，杜绝瞬时 PG 故障静默丢失事件。
        """
        key = self._resolve_key(board_id, tenant_id=tenant_id)
        eff_tenant, raw_board_id = key
        raw_items = list(self._buffers.get(key) or [])
        if not raw_items:
            return None

        t0 = time.perf_counter()
        with trace_span(
            "worker.alarm.flush_window",
            {"tenant_id": eff_tenant, "board_id": raw_board_id, "raw_count": len(raw_items)},
        ):
            events: list[AlarmEvent] = []
            for item in raw_items:
                try:
                    events.append(AlarmEvent.model_validate(item))
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "Skipping malformed alarm event on %s/%s: %s", eff_tenant, raw_board_id, exc
                    )
                    if malformed_out is not None:
                        malformed_out.append(
                            {
                                "tenant_id": eff_tenant,
                                "board_id": raw_board_id,
                                "error": str(exc),
                                "item": item,
                            }
                        )
            if not events:
                if remove_on_success:
                    self.discard_board(key)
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

            # 基于首条异常告警簇的 first_seen 时间戳分桶（而非 flush 墙上时钟），保证重放幂等且不随消费延迟漂移
            event_ts = time.time()
            if first is not None and getattr(first, "first_seen", None) is not None:
                try:
                    first_dt = first.first_seen
                    if isinstance(first_dt, datetime):
                        event_ts = (
                            first_dt if first_dt.tzinfo else first_dt.replace(tzinfo=UTC)
                        ).timestamp()
                    else:
                        parsed_dt = datetime.fromisoformat(str(first_dt))
                        event_ts = (
                            parsed_dt if parsed_dt.tzinfo else parsed_dt.replace(tzinfo=UTC)
                        ).timestamp()
                except ValueError:
                    pass
            bucket = int(event_ts // max(1, self.dedup_bucket_sec))
            # incident_id 纳入 tenant_id 与 (tenant_id, board_id) 哈希消歧，彻底杜绝跨租户同名或下划线分隔符碰撞
            pair_sig = hashlib.sha256(f"{eff_tenant}\x00{raw_board_id}".encode()).hexdigest()[:6]
            incident_id = f"inc_{eff_tenant}_{raw_board_id}_{pair_sig}_{primary_device}_{primary_alarm}_{bucket}"
            agg_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            diagnosis_payload = {
                "incident_id": incident_id,
                "board_id": raw_board_id,
                "tenant_id": eff_tenant,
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
                        board_id=raw_board_id,
                        primary_device=primary_device,
                        primary_alarm_code=primary_alarm,
                        raw_event_count=summary.raw_event_count,
                        unique_cluster_count=summary.unique_cluster_count,
                        noise_reduction_pct=summary.noise_reduction_pct,
                        status="DIAGNOSED",
                        diagnosis=diagnosis_payload,
                        tenant_id=eff_tenant,
                    )
                )

            if remove_on_success:
                self.discard_board(key)

            if emit_metrics:
                record_alarm_events(raw_board_id, summary.raw_event_count)
                if created:
                    record_incident_created(primary_device)

            return {
                "incident_id": incident_id,
                "board_id": raw_board_id,
                "tenant_id": eff_tenant,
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
    """持续运行 Redpanda 实时告警风暴消费与去噪聚合循环（含 Rebalance 感知、安全水位提交与背压保护）。"""
    from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, ConsumerRebalanceListener

    settings = get_settings()
    bootstrap = settings.kafka_bootstrap_servers.strip() or os.getenv(
        "KAFKA_BOOTSTRAP_SERVERS", "redpanda:9092"
    )
    metrics_port = int(os.getenv("WORKER_METRICS_PORT", "9101"))
    start_internal_metrics_server(metrics_port)
    init_telemetry(service_name="boardops-alarm-worker", settings=settings)

    store = create_trace_store(settings)
    await ensure_kafka_topics(bootstrap)

    window_buf = AlarmStormWindowBuffer(
        window_sec=float(os.getenv("ALARM_WINDOW_SEC", "1.0")),
        max_events_per_board=int(os.getenv("ALARM_MAX_BATCH", "500")),
    )
    partition_last_offset: dict[Any, int] = {}
    partition_committed: dict[Any, int] = {}

    class _AlarmRebalanceListener(ConsumerRebalanceListener):
        async def on_partitions_revoked(self, revoked: Any) -> None:
            revoked_set = set(revoked or ())
            if not revoked_set:
                return
            window_buf.purge_partitions(revoked_set)
            for tp in revoked_set:
                partition_last_offset.pop(tp, None)
                partition_committed.pop(tp, None)
            logger.info("alarm-worker purged state for revoked partitions: %s", revoked_set)

        async def on_partitions_assigned(self, assigned: Any) -> None:
            for tp in assigned or ():
                partition_last_offset.pop(tp, None)
                partition_committed.pop(tp, None)
            logger.info("alarm-worker assigned partitions: %s", assigned)

    consumer = AIOKafkaConsumer(
        bootstrap_servers=bootstrap,
        group_id="boardops-alarm-workers",
        auto_offset_reset="earliest",
        enable_auto_commit=False,
        max_poll_records=500,
    )
    consumer.subscribe(topics=["board.alarms.raw"], listener=_AlarmRebalanceListener())
    producer = AIOKafkaProducer(bootstrap_servers=bootstrap)

    await consumer.start()
    await producer.start()
    logger.info(
        "alarm-worker started (bootstrap=%s, metrics=:%d)",
        bootstrap,
        metrics_port,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    async def _send_alarm_dlq(key_label: str, envelope: dict[str, Any]) -> bool:
        try:
            await producer.send_and_wait(
                "board.alarms.dlq",
                key=key_label.encode("utf-8"),
                value=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
            )
            record_dlq_message("board.alarms.dlq")
            return True
        except Exception as dlq_exc:  # noqa: BLE001
            logger.error("Failed to publish alarm DLQ for %s: %s", key_label, dlq_exc)
            return False

    async def _commit_safe_offsets() -> None:
        min_uncommitted = window_buf.get_min_uncommitted_offsets()
        to_commit: dict[Any, int] = {}
        for tp, last_off in list(partition_last_offset.items()):
            safe_next = min_uncommitted[tp] if tp in min_uncommitted else (last_off + 1)
            if safe_next > partition_committed.get(tp, -1):
                to_commit[tp] = safe_next
        if to_commit:
            try:
                await consumer.commit(to_commit)
                partition_committed.update(to_commit)
            except Exception as commit_exc:  # noqa: BLE001
                logger.warning(
                    "alarm-worker offset commit deferred (transient/rebalance): %s", commit_exc
                )

    pending_dedup_publish: set[str] = set()

    async def _flush_and_publish(window_key: WindowKey) -> bool:
        eff_tenant, raw_board_id = window_key
        malformed: list[dict[str, Any]] = []
        try:
            inc = await asyncio.to_thread(
                window_buf.flush_board,
                window_key,
                store=store,
                remove_on_success=False,
                emit_metrics=False,
                malformed_out=malformed,
            )
            if malformed:
                dlq_ok = await _send_alarm_dlq(
                    f"{eff_tenant}:{raw_board_id}",
                    {
                        "dlq_topic": "board.alarms.dlq",
                        "tenant_id": eff_tenant,
                        "board_id": raw_board_id,
                        "reason": "malformed_alarm_event",
                        "count": len(malformed),
                        "samples": malformed[:10],
                        "failed_at": datetime.now(UTC).isoformat(),
                    },
                )
                if not dlq_ok:
                    raise RuntimeError(
                        "Failed to persist malformed alarm events to board.alarms.dlq"
                    )
            if inc is not None:
                inc_id = str(inc["incident_id"])
                if inc.get("created", True):
                    if len(pending_dedup_publish) >= 2048:
                        pending_dedup_publish.pop()
                    pending_dedup_publish.add(inc_id)
                # 首次创建或前次 PG 落库后 Kafka 发送失败的重试均保证补发 board.incidents.deduped
                if inc_id in pending_dedup_publish:
                    await producer.send_and_wait(
                        "board.incidents.deduped",
                        key=f"{eff_tenant}:{raw_board_id}".encode(),
                        value=json.dumps(inc, ensure_ascii=False).encode(),
                    )
                    pending_dedup_publish.discard(inc_id)
                    record_incident_created(str(inc["primary_device"]))
                record_alarm_events(raw_board_id, int(inc["raw_event_count"]))
                logger.info(
                    "Flushed incident %s (tenant=%s, board=%s, created=%s, raw=%d -> clusters=%d, noise_reduction=%.1f%%, %.2fms)",
                    inc["incident_id"],
                    eff_tenant,
                    raw_board_id,
                    inc.get("created", True),
                    inc["raw_event_count"],
                    inc["unique_cluster_count"],
                    inc["noise_reduction_pct"],
                    inc["aggregation_latency_ms"],
                )
            window_buf.discard_board(window_key)
            return True
        except Exception as exc:  # noqa: BLE001
            fails = window_buf.record_flush_failure(window_key)
            logger.error(
                "Failed to flush/publish alarm incident for %s/%s (attempt %d): %s",
                eff_tenant,
                raw_board_id,
                fails,
                exc,
            )
            if fails >= 5:
                stalled_raw = window_buf.peek_raw_events(window_key)
                dlq_ok = await _send_alarm_dlq(
                    f"{eff_tenant}:{raw_board_id}",
                    {
                        "dlq_topic": "board.alarms.dlq",
                        "tenant_id": eff_tenant,
                        "board_id": raw_board_id,
                        "reason": f"flush_exhausted_after_{fails}_attempts: {exc}",
                        "event_count": len(stalled_raw),
                        "events": stalled_raw[:50],
                        "failed_at": datetime.now(UTC).isoformat(),
                    },
                )
                if dlq_ok:
                    logger.error(
                        "Routed stalled alarm window %s/%s to board.alarms.dlq after %d failures",
                        eff_tenant,
                        raw_board_id,
                        fails,
                    )
                    window_buf.discard_board(window_key)
                else:
                    logger.error(
                        "DLQ publish failed for stalled window %s/%s; retaining buffer for retry",
                        eff_tenant,
                        raw_board_id,
                    )
            return False

    try:
        while not stop_event.is_set():
            # 内存容量背压：窗口键数或总事件数达硬上限时先刷出未处于失败退避期的旧窗，避免瞬时 DB 故障在 1s 内烧尽 5 次重试
            if window_buf.is_over_capacity():
                for window_key in window_buf.due_boards(force_all=True, respect_backoff=True)[:64]:
                    await _flush_and_publish(window_key)
                await _commit_safe_offsets()
                if window_buf.is_over_capacity():
                    await asyncio.sleep(0.25)
                    continue
            batch = await consumer.getmany(timeout_ms=250, max_records=1000)
            for tp, records in batch.items():
                for rec in records:
                    try:
                        payload = json.loads(rec.value.decode("utf-8"))
                        if not isinstance(payload, dict):
                            raise TypeError(f"Expected JSON object, got {type(payload).__name__}")
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Routing undecodable Kafka alarm record to DLQ (tp=%s off=%s): %s",
                            tp,
                            rec.offset,
                            exc,
                        )
                        dlq_ok = await _send_alarm_dlq(
                            f"undecodable:{getattr(tp, 'partition', 0)}:{rec.offset}",
                            {
                                "dlq_topic": "board.alarms.dlq",
                                "reason": f"undecodable_json: {exc}",
                                "raw_preview": (rec.value or b"")[:512].decode(
                                    "utf-8", errors="replace"
                                ),
                                "failed_at": datetime.now(UTC).isoformat(),
                            },
                        )
                        if dlq_ok:
                            partition_last_offset[tp] = int(rec.offset)
                        else:
                            # DLQ 写入失败时不推进该分区偏移量，seek 回退稍后重试
                            try:
                                consumer.seek(tp, int(rec.offset))
                            except Exception as seek_exc:  # noqa: BLE001
                                logger.debug("alarm-worker seek skipped: %s", seek_exc)
                            break
                        continue
                    partition_last_offset[tp] = int(rec.offset)
                    board_id = str(
                        payload.get("board_id")
                        or (rec.key.decode("utf-8") if rec.key else "board-default")
                    )
                    eff_tenant = str(payload.get("tenant_id") or "default").strip() or "default"
                    should_flush = window_buf.add_event(
                        board_id,
                        payload,
                        tenant_id=eff_tenant,
                        tp=tp,
                        offset=int(rec.offset),
                    )
                    if should_flush:
                        await _flush_and_publish((eff_tenant, board_id))

            for window_key in window_buf.due_boards():
                await _flush_and_publish(window_key)

            # 分区级水位线安全提交：在稳态持续流下也能不断推进已落盘偏移，绝不跨越未刷盘窗口
            await _commit_safe_offsets()

        # 优雅停机：刷出所有残留内存告警窗口并提交最终安全偏移量
        for window_key in window_buf.due_boards(force_all=True):
            await _flush_and_publish(window_key)
        try:
            await _commit_safe_offsets()
        except Exception as commit_exc:  # noqa: BLE001
            logger.debug("Final Kafka offset commit skipped on shutdown: %s", commit_exc)
    finally:
        await consumer.stop()
        await producer.stop()
        if hasattr(store, "close"):
            store.close()
        shutdown_telemetry()


if __name__ == "__main__":
    asyncio.run(run_alarm_worker())
