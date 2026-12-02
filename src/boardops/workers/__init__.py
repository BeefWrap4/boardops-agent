"""Phase 3 分布式异步事件驱动 Worker 包（Redpanda Kafka 协议兼容）。"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

DEFAULT_TOPICS: tuple[tuple[str, int], ...] = (
    ("board.alarms.raw", 4),
    ("board.incidents.deduped", 4),
    ("rag.ingest.tasks", 2),
    ("rag.ingest.dlq", 1),
)


async def ensure_kafka_topics(bootstrap_servers: str) -> None:
    """幂等创建 Phase 3 所需核心 Topic 与分区配置（兼容 Redpanda / Apache Kafka）。"""
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic
    from aiokafka.errors import TopicAlreadyExistsError

    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap_servers)
    await admin.start()
    try:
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
                logger.info("Created Redpanda topics: %s", [t.name for t in to_create])
            except TopicAlreadyExistsError:
                pass
    finally:
        await admin.close()
