"""Phase 3 分布式异步事件驱动 Worker 包（Redpanda Kafka 协议兼容）。"""

from __future__ import annotations

import asyncio
import logging
import os

logger = logging.getLogger(__name__)

DEFAULT_TOPICS: tuple[tuple[str, int], ...] = (
    ("board.alarms.raw", 4),
    ("board.alarms.dlq", 1),
    ("board.incidents.deduped", 4),
    ("rag.ingest.tasks", 2),
    ("rag.ingest.dlq", 1),
)


async def ensure_kafka_topics(
    bootstrap_servers: str,
    *,
    max_attempts: int = 8,
    base_delay_sec: float = 1.5,
) -> None:
    """幂等创建 Phase 3 所需核心 Topic 与分区配置（含启动重试退避，兼容 Redpanda / Apache Kafka）。"""
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic
    from aiokafka.errors import TopicAlreadyExistsError

    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap_servers)
        try:
            await admin.start()
            existing = set(await admin.list_topics())
            rf = max(1, int(os.getenv("KAFKA_TOPIC_REPLICATION_FACTOR", "1")))
            to_create = [
                NewTopic(name=name, num_partitions=parts, replication_factor=rf)
                for name, parts in DEFAULT_TOPICS
                if name not in existing
            ]
            if to_create:
                try:
                    await admin.create_topics(to_create)
                    logger.info("Created Kafka topics: %s", [t.name for t in to_create])
                except TopicAlreadyExistsError:
                    pass
            return
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt >= max_attempts:
                break
            wait_s = min(15.0, base_delay_sec * attempt)
            logger.warning(
                "Kafka topic bootstrap attempt %d/%d failed (%s); retrying in %.1fs...",
                attempt,
                max_attempts,
                exc,
                wait_s,
            )
            await asyncio.sleep(wait_s)
        finally:
            try:
                await admin.close()
            except Exception as close_exc:  # noqa: BLE001
                logger.debug("Kafka admin close skipped: %s", close_exc)
    if last_exc is not None:
        raise last_exc
