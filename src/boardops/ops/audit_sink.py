"""企业级审计外发抽象层（AuditSink）：内置数据库落盘，预留 SIEM / WORM Webhook 异步外发扩展口。"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class AuditSink(ABC):
    """审计事件落盘/外发标准接口（可对接 ELK / Splunk / Datadog / WORM 对象存储）。"""

    @abstractmethod
    def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        """发出一条不可篡改审计事件。"""


class WebhookSIEMAuditSink(AuditSink):
    """可选异步/尽力而为 SIEM Webhook 外发器（Fail-Open，绝不阻塞主业务链路）。"""

    def __init__(self, webhook_url: str = "", *, timeout_sec: float = 2.0) -> None:
        self.webhook_url = webhook_url.strip()
        self.timeout_sec = timeout_sec

    @property
    def configured(self) -> bool:
        return bool(self.webhook_url)

    def emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if not self.configured:
            return
        try:
            httpx.post(
                self.webhook_url,
                json={"event_type": event_type, "payload": payload},
                timeout=self.timeout_sec,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("SIEM audit sink emit skipped (%s): %s", event_type, exc)
