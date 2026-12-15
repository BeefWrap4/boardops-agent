"""Transactional Outbox Relay + 异步文档入库与 DLQ 死信重试 Worker（ingest-worker）。

核心职责：
1. Outbox Relay 协程：轮询 PostgreSQL `outbox_events (published=FALSE)`，投递至 Redpanda `rag.ingest.tasks`
   并在 Broker ACK 后标记 `published=TRUE`，彻底解决“写库成功但发消息失败”的双写一致性问题；
2. Ingest Consumer 协程：消费 `rag.ingest.tasks`，执行文档解析、向量化、Qdrant V3 ACL 写入并递增 Redis
   `boardops:kb_version` 触发全局缓存 O(1) 失效；
3. 毒丸隔离（DLQ）：解析/入库失败自动退避重试 3 次，仍失败时投递 `rag.ingest.dlq` 并将任务标记为 `DLQ_FAILED`。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from boardops.config import get_settings
from boardops.ops.pg_store import create_trace_store
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.telemetry import (
    init_telemetry,
    record_dlq_message,
    shutdown_telemetry,
    start_internal_metrics_server,
    trace_span,
)
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.workers import ensure_kafka_topics

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [ingest-worker] %(levelname)s %(message)s"
)
logger = logging.getLogger(__name__)


async def process_ingest_event(
    event: dict[str, Any],
    *,
    rag_engine: HybridRAGv2,
    store: Any,
    publish_dlq: Callable[[dict[str, Any]], Awaitable[None]],
    max_retries: int = 3,
    backoff_base_sec: float = 0.2,
    allowed_staging_dir: Path | None = None,
) -> dict[str, Any]:
    """执行单条文档入库任务（目录越狱校验 + 幂等去重 + 指数退避重试 + DLQ 路由）。"""
    job_id = str(event.get("job_id", "unknown"))
    filename = Path(str(event.get("filename", "unknown"))).name or "unknown"
    file_path = Path(str(event.get("file_path", "")))
    raw_depts = event.get("allowed_depts")
    allowed_depts = ["rf_hw", "admin"] if raw_depts is None else list(raw_depts)
    security_level = int(event.get("security_level", 1))
    tenant_id = str(event.get("tenant_id") or "default").strip() or "default"

    def _cleanup_staged_file() -> None:
        if allowed_staging_dir is None:
            return
        try:
            staging_resolved = allowed_staging_dir.resolve()
            target_resolved = file_path.resolve()
            if target_resolved.is_relative_to(staging_resolved) and target_resolved.is_file():
                target_resolved.unlink(missing_ok=True)
        except Exception as clean_exc:  # noqa: BLE001
            logger.debug("Staged file cleanup skipped for %s: %s", file_path, clean_exc)

    with trace_span(
        "worker.ingest.process", {"job_id": job_id, "filename": filename, "tenant_id": tenant_id}
    ):
        if hasattr(store, "get_ingest_job") and job_id:
            existing_job = await asyncio.to_thread(store.get_ingest_job, job_id)
            if existing_job and existing_job.get("status") == "COMPLETED":
                return {
                    "job_id": job_id,
                    "status": "COMPLETED",
                    "attempts": 0,
                    "skipped_duplicate": True,
                }

        # 原子抢占入库作业（QUEUED -> PROCESSING），防止多 Worker 并发重复向量化
        if hasattr(store, "claim_ingest_job") and job_id:
            claimed = await asyncio.to_thread(store.claim_ingest_job, job_id)
            if not claimed:
                existing_job = (
                    await asyncio.to_thread(store.get_ingest_job, job_id)
                    if hasattr(store, "get_ingest_job")
                    else None
                )
                cur_status = (existing_job or {}).get("status", "UNKNOWN")
                if existing_job is not None and cur_status in (
                    "COMPLETED",
                    "PROCESSING",
                    "DLQ_FAILED",
                ):
                    return {
                        "job_id": job_id,
                        "status": cur_status,
                        "attempts": 0,
                        "skipped_duplicate": cur_status in ("COMPLETED", "DLQ_FAILED"),
                        "skipped_in_progress": cur_status == "PROCESSING",
                    }
                # 兼容测试未预先写入 ingest_jobs 记录直接调用 process_ingest_event 的场景
                await asyncio.to_thread(
                    store.update_ingest_job, job_id, status="PROCESSING", retry_count=0
                )
        else:
            await asyncio.to_thread(
                store.update_ingest_job, job_id, status="PROCESSING", retry_count=0
            )
        last_err = ""

        # 目录越狱防护：拒绝消费指向 upload_staging_dir 之外的容器任意路径（如 /app/.env）
        if allowed_staging_dir is not None:
            staging_resolved = allowed_staging_dir.resolve()
            target_resolved = file_path.resolve()
            if not target_resolved.is_relative_to(staging_resolved):
                err_msg = f"PermissionError: file_path '{file_path}' escapes upload_staging_dir"
                dlq_envelope = {
                    "dlq_topic": "rag.ingest.dlq",
                    "job_id": job_id,
                    "filename": filename,
                    "tenant_id": tenant_id,
                    "attempts": 0,
                    "error": err_msg,
                    "failed_at": datetime.now(UTC).isoformat(),
                    "original_event": event,
                }
                try:
                    await publish_dlq(dlq_envelope)
                except Exception:
                    await asyncio.to_thread(
                        store.update_ingest_job,
                        job_id,
                        status="RETRYING",
                        retry_count=0,
                        error_message=err_msg[:500],
                    )
                    raise
                record_dlq_message("rag.ingest.dlq")
                await asyncio.to_thread(
                    store.update_ingest_job,
                    job_id,
                    status="DLQ_FAILED",
                    retry_count=0,
                    error_message=err_msg[:500],
                )
                return {"job_id": job_id, "status": "DLQ_FAILED", "attempts": 0, "error": err_msg}

        for attempt in range(1, max_retries + 1):
            try:
                if not file_path.exists():
                    raise FileNotFoundError(f"待入库文件不存在: {file_path}")
                result = await asyncio.to_thread(
                    rag_engine.ingest_single_file_v3,
                    file_path,
                    allowed_depts=allowed_depts,
                    security_level=security_level,
                    tenant_id=tenant_id,
                    logical_source_file=filename,
                )
                await asyncio.to_thread(
                    store.update_ingest_job,
                    job_id,
                    status="COMPLETED",
                    retry_count=attempt - 1,
                    chunk_count=int(result["chunk_count"]),
                    error_message=None,
                )
                _cleanup_staged_file()
                return {
                    "job_id": job_id,
                    "status": "COMPLETED",
                    "attempts": attempt,
                    **result,
                }
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
                await asyncio.to_thread(
                    store.update_ingest_job,
                    job_id,
                    status="PROCESSING",
                    retry_count=attempt,
                    error_message=last_err[:500],
                )
                logger.warning(
                    "Ingest job %s (%s) attempt %d/%d failed: %s",
                    job_id,
                    filename,
                    attempt,
                    max_retries,
                    last_err,
                )
                if attempt < max_retries:
                    await asyncio.sleep(backoff_base_sec * attempt)

        dlq_envelope = {
            "dlq_topic": "rag.ingest.dlq",
            "job_id": job_id,
            "filename": filename,
            "tenant_id": tenant_id,
            "attempts": max_retries,
            "error": last_err,
            "failed_at": datetime.now(UTC).isoformat(),
            "original_event": event,
        }
        try:
            await publish_dlq(dlq_envelope)
        except Exception:
            # 死信发送瞬断时重置为 RETRYING 并释放租约，确保消费回退重试可重新认领并补发 DLQ
            await asyncio.to_thread(
                store.update_ingest_job,
                job_id,
                status="RETRYING",
                retry_count=max_retries,
                error_message=last_err[:500],
            )
            raise
        record_dlq_message("rag.ingest.dlq")
        await asyncio.to_thread(
            store.update_ingest_job,
            job_id,
            status="DLQ_FAILED",
            retry_count=max_retries,
            error_message=last_err[:500],
        )
        # 保留暂存文件以支持运维排查与 DLQ 重放（仅 COMPLETED 成功后才清理暂存文件）
        return {
            "job_id": job_id,
            "status": "DLQ_FAILED",
            "attempts": max_retries,
            "error": last_err,
        }


def _gc_expired_staged_files(staging_dir: Path | None, *, max_age_sec: float = 86_400.0) -> int:
    """定期清理超过 TTL 的失败遗留上传暂存文件，杜绝长期运行下的磁盘空间耗尽。"""
    if staging_dir is None or not staging_dir.exists():
        return 0
    now = time.time()
    removed = 0
    try:
        for entry in staging_dir.iterdir():
            if entry.is_symlink() or not entry.is_file():
                continue
            try:
                if now - entry.stat().st_mtime > max_age_sec:
                    entry.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    except OSError:
        return removed
    return removed


async def _outbox_relay_loop(
    store: Any,
    producer: Any,
    *,
    poll_interval_sec: float = 0.5,
    max_attempts: int = 12,
    stop_event: asyncio.Event | None = None,
) -> None:
    """轮询 PostgreSQL outbox_events 并将未发布事件可靠投递至 Redpanda（原子租约防多副本重复投递，指数退避容忍 Broker 重启）。"""
    while stop_event is None or not stop_event.is_set():
        had_failure = False
        try:
            events = await asyncio.to_thread(
                store.fetch_unpublished_outbox, 20, max_attempts=max_attempts
            )
            for ev in events:
                try:
                    await producer.send_and_wait(
                        ev["topic"],
                        key=str(ev["partition_key"]).encode("utf-8"),
                        value=json.dumps(ev["payload"], ensure_ascii=False).encode("utf-8"),
                    )
                    await asyncio.to_thread(store.mark_outbox_published, ev["event_id"])
                    logger.info(
                        "Outbox relayed event %s -> topic=%s (job=%s)",
                        ev["event_id"],
                        ev["topic"],
                        ev["payload"].get("job_id"),
                    )
                except Exception as ev_exc:  # noqa: BLE001
                    had_failure = True
                    attempts = int(ev.get("attempts") or 1)
                    logger.error(
                        "Outbox event %s relay failed (attempt %d/%d): %s",
                        ev.get("event_id"),
                        attempts,
                        max_attempts,
                        ev_exc,
                    )
                    if attempts >= max_attempts:
                        job_id = str((ev.get("payload") or {}).get("job_id") or "")
                        try:
                            await producer.send_and_wait(
                                "rag.ingest.dlq",
                                key=str(job_id or ev.get("event_id", "outbox")).encode("utf-8"),
                                value=json.dumps(
                                    {
                                        "dlq_topic": "rag.ingest.dlq",
                                        "job_id": job_id,
                                        "event_id": ev.get("event_id"),
                                        "error": f"Outbox relay exhausted after {attempts} attempts: {ev_exc}",
                                        "failed_at": datetime.now(UTC).isoformat(),
                                        "original_event": ev.get("payload"),
                                    },
                                    ensure_ascii=False,
                                ).encode("utf-8"),
                            )
                        except Exception as dlq_pub_exc:  # noqa: BLE001
                            logger.debug("Exhausted outbox DLQ publish skipped: %s", dlq_pub_exc)
                        if job_id and hasattr(store, "update_ingest_job"):
                            try:
                                await asyncio.to_thread(
                                    store.update_ingest_job,
                                    job_id,
                                    status="DLQ_FAILED",
                                    retry_count=attempts,
                                    error_message=f"Outbox relay exhausted after {attempts} attempts: {ev_exc}"[
                                        :500
                                    ],
                                )
                            except Exception as upd_exc:  # noqa: BLE001
                                logger.debug(
                                    "Failed to mark exhausted outbox job %s as DLQ_FAILED: %s",
                                    job_id,
                                    upd_exc,
                                )
                        record_dlq_message("rag.ingest.dlq")
                    elif hasattr(store, "release_outbox_lock"):
                        try:
                            await asyncio.to_thread(store.release_outbox_lock, ev["event_id"])
                        except Exception as rel_exc:  # noqa: BLE001
                            logger.debug("Outbox lock release skipped: %s", rel_exc)
        except Exception as exc:  # noqa: BLE001
            had_failure = True
            logger.error("Outbox relay error: %s", exc)
        await asyncio.sleep(min(5.0, poll_interval_sec * 4.0) if had_failure else poll_interval_sec)


async def _ingest_consumer_loop(
    consumer: Any,
    producer: Any,
    rag_engine: HybridRAGv2,
    store: Any,
    *,
    allowed_staging_dir: Path | None = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    """持续消费 rag.ingest.tasks 执行文档向量化入库：按分区逐偏移精确提交，失败 seek 回退严禁跳过消息。"""

    async def _send_dlq(envelope: dict[str, Any]) -> None:
        await producer.send_and_wait(
            "rag.ingest.dlq",
            key=str(envelope.get("job_id", "dlq")).encode("utf-8"),
            value=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
        )

    last_gc_ts = 0.0
    while stop_event is None or not stop_event.is_set():
        now_m = time.monotonic()
        if allowed_staging_dir is not None and now_m - last_gc_ts >= 3600.0:
            last_gc_ts = now_m
            await asyncio.to_thread(_gc_expired_staged_files, allowed_staging_dir)
        try:
            batch = await consumer.getmany(timeout_ms=500, max_records=4)
        except Exception as poll_exc:  # noqa: BLE001
            logger.error("Ingest consumer poll error: %s", poll_exc)
            await asyncio.sleep(1.0)
            continue
        for tp, records in batch.items():
            for msg in records:
                if stop_event is not None and stop_event.is_set():
                    break
                next_offset = int(msg.offset) + 1

                def _safe_seek(target_tp: Any, offset_val: int) -> None:
                    if hasattr(consumer, "seek"):
                        try:
                            consumer.seek(target_tp, offset_val)
                        except Exception as seek_exc:  # noqa: BLE001
                            logger.warning(
                                "Ingest consumer seek skipped (likely rebalanced) on %s: %s",
                                target_tp,
                                seek_exc,
                            )

                try:
                    event = json.loads(msg.value.decode("utf-8"))
                    if not isinstance(event, dict):
                        raise TypeError(f"Expected JSON object, got {type(event).__name__}")
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "Malformed JSON in rag.ingest.tasks (tp=%s offset=%s): %s",
                        tp,
                        msg.offset,
                        exc,
                    )
                    try:
                        await _send_dlq(
                            {
                                "dlq_topic": "rag.ingest.dlq",
                                "job_id": f"malformed_{getattr(tp, 'partition', 0)}_{msg.offset}",
                                "error": f"Malformed JSON: {exc}",
                                "failed_at": datetime.now(UTC).isoformat(),
                                "raw_preview": (msg.value or b"")[:512].decode(
                                    "utf-8", errors="replace"
                                ),
                            }
                        )
                        record_dlq_message("rag.ingest.dlq")
                        await consumer.commit({tp: next_offset})
                    except Exception as dlq_exc:  # noqa: BLE001
                        logger.error("Failed to route malformed ingest msg to DLQ: %s", dlq_exc)
                        _safe_seek(tp, msg.offset)
                        await asyncio.sleep(1.0)
                        break
                    continue
                try:
                    res = await process_ingest_event(
                        event,
                        rag_engine=rag_engine,
                        store=store,
                        publish_dlq=_send_dlq,
                        max_retries=3,
                        backoff_base_sec=0.3,
                        allowed_staging_dir=allowed_staging_dir,
                    )
                    if res.get("skipped_in_progress"):
                        # 另一副本持有未过期租约：严禁提前提交偏移量（防持有者崩溃后任务永久丢失），seek 回退等待租约结果
                        logger.info(
                            "Ingest job %s in progress on peer replica; seeking back tp=%s offset=%s",
                            res.get("job_id"),
                            tp,
                            msg.offset,
                        )
                        _safe_seek(tp, msg.offset)
                        await asyncio.sleep(2.0)
                        break
                    await consumer.commit({tp: next_offset})
                    logger.info("Ingest task finished: %s", res)
                except Exception as proc_exc:  # noqa: BLE001
                    logger.error(
                        "Transient ingest worker error on tp=%s offset=%s (seeking back to retry): %s",
                        tp,
                        msg.offset,
                        proc_exc,
                    )
                    _safe_seek(tp, msg.offset)
                    await asyncio.sleep(1.5)
                    break


async def run_ingest_worker() -> None:
    """并行启动 Outbox Relay 与异步文档入库消费者（支持 SIGTERM/SIGINT 优雅停机）。"""
    from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

    settings = get_settings()
    bootstrap = settings.kafka_bootstrap_servers.strip() or os.getenv(
        "KAFKA_BOOTSTRAP_SERVERS", "redpanda:9092"
    )
    metrics_port = int(os.getenv("WORKER_METRICS_PORT", "9102"))
    start_internal_metrics_server(metrics_port)
    init_telemetry(service_name="boardops-ingest-worker", settings=settings)

    store = create_trace_store(settings)
    redis_layer = RedisDistributedLayer(
        settings.redis_url,
        socket_timeout_sec=settings.redis_socket_timeout_sec,
    )
    rag_engine = HybridRAGv2(settings=settings, redis_layer=redis_layer, store=store)

    await ensure_kafka_topics(bootstrap)

    producer = AIOKafkaProducer(bootstrap_servers=bootstrap)
    consumer = AIOKafkaConsumer(
        "rag.ingest.tasks",
        bootstrap_servers=bootstrap,
        group_id="boardops-ingest-workers",
        auto_offset_reset="earliest",
        enable_auto_commit=False,
    )
    await producer.start()
    await consumer.start()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    logger.info(
        "ingest-worker started (bootstrap=%s, metrics=:%d, collection=%s)",
        bootstrap,
        metrics_port,
        rag_engine.collection,
    )
    try:
        await asyncio.gather(
            _outbox_relay_loop(store, producer, stop_event=stop_event),
            _ingest_consumer_loop(
                consumer,
                producer,
                rag_engine,
                store,
                allowed_staging_dir=settings.upload_staging_dir,
                stop_event=stop_event,
            ),
        )
    finally:
        await consumer.stop()
        await producer.stop()
        rag_engine.close()
        redis_layer.close()
        if hasattr(store, "close"):
            store.close()
        shutdown_telemetry()


if __name__ == "__main__":
    asyncio.run(run_ingest_worker())
