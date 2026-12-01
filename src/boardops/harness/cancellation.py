"""跨副本级联停止生成（CancellationToken + Redis 分布式取消信号广播）。"""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)


class CancellationToken:
    """单次运行的取消令牌：支持本进程即时中断 + Redis 跨副本轮询感知。"""

    def __init__(self, run_id: str, redis_layer: Any | None = None) -> None:
        self.run_id = run_id
        self._event = threading.Event()
        self._redis = redis_layer

    def cancel(self) -> None:
        self._event.set()
        if self._redis is not None and getattr(self._redis, "enabled", False):
            try:
                self._redis._client.setex(f"boardops:cancel:{self.run_id}", 300, "1")
            except Exception as exc:  # noqa: BLE001
                logger.debug("Redis cancel broadcast skipped: %s", exc)

    def is_cancelled(self) -> bool:
        if self._event.is_set():
            return True
        if self._redis is not None and getattr(self._redis, "enabled", False):
            try:
                val = self._redis._client.get(f"boardops:cancel:{self.run_id}")
                if val:
                    self._event.set()
                    return True
            except Exception as exc:  # noqa: BLE001
                logger.debug("Redis cancel poll skipped: %s", exc)
        return False


class CancellationRegistry:
    """进程内活动运行表，配合 Redis 实现多副本级联取消（主循环 + 并发子代理共享同一令牌）。"""

    def __init__(self, redis_layer: Any | None = None) -> None:
        self._redis = redis_layer
        self._lock = threading.Lock()
        self._tokens: dict[str, tuple[str, str, CancellationToken]] = {}  # run_id -> (tenant_id, user_id, token)

    def create(self, run_id: str, *, tenant_id: str, user_id: str) -> CancellationToken:
        tok = CancellationToken(run_id, self._redis)
        with self._lock:
            self._tokens[run_id] = (tenant_id, user_id, tok)
        return tok

    def release(self, run_id: str) -> None:
        with self._lock:
            self._tokens.pop(run_id, None)

    def cancel(
        self,
        run_id: str,
        *,
        tenant_id: str,
        user_id: str,
        is_admin: bool = False,
    ) -> bool:
        with self._lock:
            entry = self._tokens.get(run_id)
        if entry is not None:
            owner_tid, owner_uid, tok = entry
            if owner_tid != tenant_id or (not is_admin and owner_uid != user_id):
                raise PermissionError("Cannot cancel another user's active run")
            tok.cancel()
            return True
        # 跨副本场景：即便不在当前副本内存，也向 Redis 广播取消信号
        if self._redis is not None and getattr(self._redis, "enabled", False):
            try:
                self._redis._client.setex(f"boardops:cancel:{run_id}", 300, "1")
                return True
            except Exception:  # noqa: BLE001
                return False
        return False
