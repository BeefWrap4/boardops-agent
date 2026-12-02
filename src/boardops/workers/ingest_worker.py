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
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from boardops.config import get_settings
from boardops.ops.pg_store import create_trace_store
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.telemetry import init_telemetry, record_dlq_message, trace_span
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.workers import ensure_kafka_topics

logging.basicConfig(level=logging.INFO, format="%(asctime)s [ingest-worker] %(levelname)s %(message)s")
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
    filename = str(event.get("filename", "unknown"))
    file_path = Path(str(event.get("file_path", "")))
    allowed_depts = list(event.get("allowed_depts") or ["rf_hw", "admin"])
    security_level = int(event.get("security_level", 1))

    with trace_span("worker.ingest.process", {"job_id": job_id, "filename": filename}):
        if hasattr(store, "get_ingest_job") and job_id:
            existing_job = await asyncio.to_thread(store.get_ingest_job, job_id)
            if existing_job and existing_job.get("status") == "COMPLETED":
                return {"job_id": job_id, "status": "COMPLETED", "attempts": 0, "skipped_duplicate": True}

        await asyncio.to_thread(store.update_ingest_job, job_id, status="PROCESSING", retry_count=0)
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
                    "attempts": 0,
                    "error": err_msg,
                    "failed_at": datetime.now(UTC).isoformat(),
                    "original_event": event,
                }
                await publish_dlq(dlq_envelope)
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
                )
                await asyncio.to_thread(
                    store.update_ingest_job,
                    job_id,
                    status="COMPLETED",
                    retry_count=attempt - 1,
                    chunk_count=int(result["chunk_count"]),
                    error_message=None,
                )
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
                    status="PROCESSING" if attempt < max_retries else "DLQ_FAILED",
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
            "attempts": max_retries,
            "error": last_err,
            "failed_at": datetime.now(UTC).isoformat(),
            "original_event": event,
        }
        await publish_dlq(dlq_envelope)
        record_dlq_message("rag.ingest.dlq")
        await asyncio.to_thread(
            store.update_ingest_job,
            job_id,
            status="DLQ_FAILED",
            retry_count=max_retries,
            error_message=last_err[:500],
        )
        return {"job_id": job_id, "status": "DLQ_FAILED", "attempts": max_retries, "error": last_err}


async def _outbox_relay_loop(store: Any, producer: Any, *, poll_interval_sec: float = 0.5) -> None:
    """轮询 PostgreSQL outbox_events 并将未发布事件可靠投递至 Redpanda（单条失败不阻断整批）。"""
    while True:
        try:
            events = await asyncio.to_thread(store.fetch_unpublished_outbox, 20)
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
                    logger.error("Outbox event %s relay failed: %s", ev.get("event_id"), ev_exc)
        except Exception as exc:  # noqa: BLE001
            logger.error("Outbox relay error: %s", exc)
        await asyncio.sleep(poll_interval_sec)


async def _ingest_consumer_loop(
    consumer: Any,
    producer: Any,
    rag_engine: HybridRAGv2,
    store: Any,
    *,
    allowed_staging_dir: Path | None = None,
) -> None:
    """持续消费 rag.ingest.tasks 执行文档向量化入库，手动提交偏移量，毒丸文档 3 次失败后转入 rag.ingest.dlq。"""

    async def _send_dlq(envelope: dict[str, Any]) -> None:
        await producer.send_and_wait(
            "rag.ingest.dlq",
            key=str(envelope.get("job_id", "dlq")).encode("utf-8"),
            value=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
        )

    async for msg in consumer:
        try:
            event = json.loads(msg.value.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.error("Malformed JSON in rag.ingest.tasks: %s", exc)
            await consumer.commit()
            continue
        res = await process_ingest_event(
            event,
            rag_engine=rag_engine,
            store=store,
            publish_dlq=_send_dlq,
            max_retries=3,
            backoff_base_sec=0.3,
            allowed_staging_dir=allowed_staging_dir,
        )
        await consumer.commit()
        logger.info("Ingest task finished: %s", res)


async def run_ingest_worker() -> None:
    """并行启动 Outbox Relay 与异步文档入库消费者。"""
    from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
    from prometheus_client import start_http_server

    settings = get_settings()
    bootstrap = settings.kafka_bootstrap_servers.strip() or os.getenv(
        "KAFKA_BOOTSTRAP_SERVERS", "redpanda:9092"
    )
    metrics_port = int(os.getenv("WORKER_METRICS_PORT", "9102"))
    start_http_server(metrics_port)
    init_telemetry(service_name="boardops-ingest-worker", settings=settings)

    store = create_trace_store(settings)
    redis_layer = RedisDistributedLayer(
        settings.redis_url,
        socket_timeout_sec=settings.redis_socket_timeout_sec,
    )
    rag_engine = HybridRAGv2(settings=settings, redis_layer=redis_layer)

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
    logger.info(
        "ingest-worker started (bootstrap=%s, metrics=:%d, collection=%s)",
        bootstrap,
        metrics_port,
        rag_engine.collection,
    )
    try:
        await asyncio.gather(
            _outbox_relay_loop(store, producer),
            _ingest_consumer_loop(
                consumer,
                producer,
                rag_engine,
                store,
                allowed_staging_dir=settings.upload_staging_dir,
            ),
        )
    finally:
        await consumer.stop()
        await producer.stop()


if __name__ == "__main__":
    asyncio.run(run_ingest_worker())
