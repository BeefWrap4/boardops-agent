"""跨副本级联停止生成（CancellationToken + Redis 分布式取消信号广播）。"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)


class CancellationToken:
    """单次运行的取消令牌：支持本进程即时中断 + 节流式 Redis 跨副本感知。"""

    def __init__(
        self, run_id: str, redis_layer: Any | None = None, *, poll_interval_sec: float = 0.2
    ) -> None:
        self.run_id = run_id
        self._event = threading.Event()
        self._redis = redis_layer
        self._poll_interval_sec = poll_interval_sec
        self._last_poll_ts = 0.0
        self._poll_lock = threading.Lock()

    def cancel(self) -> None:
        self._event.set()
        if self._redis is not None and getattr(self._redis, "enabled", False):
            try:
                if hasattr(self._redis, "mark_run_cancelled"):
                    self._redis.mark_run_cancelled(self.run_id, ttl_sec=300)
                else:
                    self._redis._client.setex(f"boardops:cancel:{self.run_id}", 300, "1")
            except Exception as exc:  # noqa: BLE001
                logger.debug("Redis cancel broadcast skipped: %s", exc)

    def is_cancelled(self) -> bool:
        if self._event.is_set():
            return True
        if self._redis is not None and getattr(self._redis, "enabled", False):
            with self._poll_lock:
                now = time.monotonic()
                if now - self._last_poll_ts < self._poll_interval_sec:
                    return False
                self._last_poll_ts = now
            try:
                if hasattr(self._redis, "is_run_cancelled"):
                    cancelled = bool(self._redis.is_run_cancelled(self.run_id))
                else:
                    cancelled = bool(self._redis._client.get(f"boardops:cancel:{self.run_id}"))
                if cancelled:
                    self._event.set()
                    return True
            except Exception as exc:  # noqa: BLE001
                logger.debug("Redis cancel poll skipped: %s", exc)
        return False


class CancellationRegistry:
    """进程内活动运行表，配合 Redis 归属元信息实现安全多副本级联取消。"""

    def __init__(self, redis_layer: Any | None = None) -> None:
        self._redis = redis_layer
        self._lock = threading.Lock()
        self._tokens: dict[
            str, tuple[str, str, CancellationToken]
        ] = {}  # run_id -> (tenant_id, user_id, token)

    def create(self, run_id: str, *, tenant_id: str, user_id: str) -> CancellationToken:
        tok = CancellationToken(run_id, self._redis)
        with self._lock:
            self._tokens[run_id] = (tenant_id, user_id, tok)
        if self._redis is not None and getattr(self._redis, "enabled", False):
            try:
                self._redis._client.setex(
                    f"boardops:run_owner:{run_id}",
                    360,
                    json.dumps({"tenant_id": tenant_id, "user_id": user_id}),
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Redis run owner publish skipped: %s", exc)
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
        # 跨副本场景：必须先校验 Redis 中的归属元信息，严禁跨租户/跨用户取消他人运行
        if self._redis is not None and getattr(self._redis, "enabled", False):
            try:
                raw_owner = self._redis._client.get(f"boardops:run_owner:{run_id}")
                if not raw_owner:
                    return False
                owner = json.loads(raw_owner)
                if owner.get("tenant_id") != tenant_id or (
                    not is_admin and owner.get("user_id") != user_id
                ):
                    raise PermissionError("Cannot cancel another user's active run")
                if hasattr(self._redis, "mark_run_cancelled"):
                    self._redis.mark_run_cancelled(run_id, ttl_sec=300)
                else:
                    self._redis._client.setex(f"boardops:cancel:{run_id}", 300, "1")
                return True
            except PermissionError:
                raise
            except Exception:  # noqa: BLE001
                return False
        return False
