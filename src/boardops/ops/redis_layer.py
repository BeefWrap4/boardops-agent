"""Redis 7 分布式缓存、原子 Lua 滑动窗口限流、知识库版本号与 SSE 断线重连事件缓冲层。

核心稳定性保障（Fail-Open）：
- 所有 Redis 操作配置极短超时（默认 150ms），一旦 Redis 发生 pause / 网络抖动 / 宕机，
  立即捕获异常、递增 `boardops_redis_fail_open_total` 指标并静默放行，绝不拖垮主诊断链路。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any

from boardops.ops.telemetry import record_cache_lookup, record_redis_fail_open

logger = logging.getLogger(__name__)

try:
    import redis

    _REDIS_AVAILABLE = True
except ImportError:
    redis = None  # type: ignore[assignment]
    _REDIS_AVAILABLE = False

# 原子 Lua 滑动窗口限流脚本：清理过期时间戳 -> 判断当前计数 -> 允许则写入新事件并刷新 TTL
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local current = redis.call('ZCARD', key)
if current >= limit then
    return {0, current}
end
redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, math.ceil(window) + 5)
return {1, current + 1}
"""

_KB_VERSION_KEY = "boardops:kb_version"


class RedisDistributedLayer:
    """支持严格 Fail-Open 的分布式 Redis 基础设施封装。"""

    def __init__(
        self,
        redis_url: str = "",
        *,
        socket_timeout_sec: float = 0.15,
    ) -> None:
        self.redis_url = redis_url.strip()
        self.socket_timeout_sec = socket_timeout_sec
        self._client: Any | None = None
        self._rate_script: Any | None = None
        self._local_seq: int = 0
        self._seq_lock = threading.Lock()
        self._owner_lock = threading.Lock()
        self._local_sse_owners: dict[str, tuple[str, str, float]] = {}

        if self.redis_url and _REDIS_AVAILABLE:
            from boardops.ops.net_guard import normalize_uri_password

            self._client = redis.Redis.from_url(
                normalize_uri_password(self.redis_url),
                socket_timeout=socket_timeout_sec,
                socket_connect_timeout=socket_timeout_sec,
                decode_responses=True,
                retry_on_timeout=False,
            )
            self._rate_script = self._client.register_script(_SLIDING_WINDOW_LUA)

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception as close_exc:  # noqa: BLE001
                logger.debug("Redis client close skipped: %s", close_exc)

    def mark_run_cancelled(self, run_id: str, *, ttl_sec: int = 600) -> bool:
        if self._client is None:
            return False
        try:
            self._client.setex(f"boardops:cancel:{run_id}", max(60, int(ttl_sec)), "1")
            return True
        except Exception:  # noqa: BLE001
            record_redis_fail_open("mark_run_cancelled")
            return False

    def is_run_cancelled(self, run_id: str) -> bool:
        if self._client is None:
            return False
        try:
            return bool(self._client.get(f"boardops:cancel:{run_id}"))
        except Exception:  # noqa: BLE001
            record_redis_fail_open("is_run_cancelled")
            return False

    def ping(self) -> bool:
        if self._client is None:
            return False
        try:
            return bool(self._client.ping())
        except Exception:  # noqa: BLE001
            record_redis_fail_open("ping")
            return False

    # ==================== 1. 原子 Lua 分布式滑动窗口限流 ====================

    def check_rate_limit(
        self,
        bucket_key: str,
        *,
        limit: int,
        window_sec: int = 60,
    ) -> tuple[bool, int, bool]:
        """检查分布式限流。返回 (allowed, current_count, degraded_fail_open)。"""
        if self._client is None or self._rate_script is None:
            return True, 0, False
        now = time.time()
        member = f"{now:.6f}:{time.monotonic_ns()}"
        try:
            res = self._rate_script(
                keys=[f"boardops:rl:{bucket_key}"],
                args=[str(now), str(window_sec), str(limit), member],
            )
            allowed = bool(int(res[0]))
            count = int(res[1])
            return allowed, count, False
        except Exception:  # noqa: BLE001
            record_redis_fail_open("rate_limit")
            return True, 0, True

    def get_rate_limit_count(self, bucket_key: str, *, window_sec: int = 60) -> tuple[int, bool]:
        """只读查询分布式滑动窗口当前计数（用于多副本登录失败锁校验，不额外写入计数）。"""
        if self._client is None:
            return 0, False
        now = time.time()
        key = f"boardops:rl:{bucket_key}"
        try:
            pipe = self._client.pipeline()
            pipe.zremrangebyscore(key, "-inf", now - window_sec)
            pipe.zcard(key)
            res = pipe.execute()
            return int(res[1]), False
        except Exception:  # noqa: BLE001
            record_redis_fail_open("get_rate_limit_count")
            return 0, True

    # ==================== 2. 知识库全局版本号（缓存失效锚点） ====================

    def get_kb_version(self) -> int:
        if self._client is None:
            return 1
        try:
            val = self._client.get(_KB_VERSION_KEY)
            return int(val) if val is not None else 1
        except Exception:  # noqa: BLE001
            record_redis_fail_open("get_kb_version")
            return 1

    def bump_kb_version_checked(self, *, min_version: int = 2) -> tuple[int, bool]:
        """线程安全原子递增知识库版本号并返回 `(version, degraded)` 元组，无共享可变实例状态竞争。"""
        if self._client is None:
            return 1, True
        lua = (
            "local cur = tonumber(redis.call('GET', KEYS[1]) or '1'); "
            "local nxt = math.max(tonumber(ARGV[1]), cur + 1); "
            "redis.call('SET', KEYS[1], tostring(nxt)); "
            "return nxt"
        )
        try:
            return int(
                self._client.eval(lua, 1, _KB_VERSION_KEY, str(max(2, int(min_version))))
            ), False
        except Exception:  # noqa: BLE001
            record_redis_fail_open("bump_kb_version")
            return 1, True

    def bump_kb_version(self, *, min_version: int = 2) -> int:
        """原子递增知识库版本号：键缺失时直接跃迁至 >=2，杜绝首次入库/Redis 重启后 1 -> 1 缓存不失效。"""
        ver, degraded = self.bump_kb_version_checked(min_version=min_version)
        self.last_kb_bump_degraded = degraded
        return ver

    # ==================== 3. 5 维严格隔离 Exact Cache ====================

    @staticmethod
    def build_exact_cache_key(
        *,
        tenant_id: str,
        acl_hash: str,
        kb_version: int,
        model_id: str,
        entity_signature: list[str],
        question: str,
        use_reranker: bool,
        top_k: int = 5,
    ) -> str:
        """构造 6 维隔离精确缓存键（含 top_k），彻底杜绝跨租户/跨密级/旧知识库/错寄存器/截断召回误命中。"""
        canonical = json.dumps(
            {
                "tenant": tenant_id,
                "acl": acl_hash,
                "kb_v": kb_version,
                "model": model_id,
                "rerank": use_reranker,
                "top_k": int(top_k),
                "entities": entity_signature,
                "q": " ".join(question.strip().lower().split()),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
        return f"boardops:exact_cache:v3:{digest}"

    def get_exact_cache(self, cache_key: str) -> dict[str, Any] | None:
        if self._client is None:
            return None
        try:
            raw = self._client.get(cache_key)
            if raw:
                record_cache_lookup("exact", hit=True)
                return json.loads(raw)
            record_cache_lookup("exact", hit=False)
            return None
        except Exception:  # noqa: BLE001
            record_redis_fail_open("get_exact_cache")
            return None

    def set_exact_cache(
        self,
        cache_key: str,
        payload: dict[str, Any],
        *,
        ttl_sec: int = 1800,
    ) -> bool:
        if self._client is None:
            return False
        try:
            self._client.setex(
                cache_key,
                ttl_sec,
                json.dumps(payload, ensure_ascii=False),
            )
            return True
        except Exception:  # noqa: BLE001
            record_redis_fail_open("set_exact_cache")
            return False

    # ==================== 4. SSE 断线重连事件缓冲（Redis Streams + 归属隔离 + Last-Event-ID） ====================

    def register_sse_owner(
        self, run_id: str, *, tenant_id: str, user_id: str, ttl_sec: int = 360
    ) -> None:
        """记录 SSE run_id 归属（租户+用户），防止跨用户重放或向他人流注入伪造帧。"""
        exp = time.time() + ttl_sec
        with self._owner_lock:
            if len(self._local_sse_owners) > 2048:
                now = time.time()
                self._local_sse_owners = {
                    k: v for k, v in self._local_sse_owners.items() if v[2] > now
                }
                while len(self._local_sse_owners) >= 2048:
                    self._local_sse_owners.pop(next(iter(self._local_sse_owners)), None)
            self._local_sse_owners[run_id] = (tenant_id, user_id, exp)
        if self._client is not None:
            try:
                self._client.setex(
                    f"boardops:sse:owner:{run_id}",
                    ttl_sec,
                    json.dumps({"tenant_id": tenant_id, "user_id": user_id}),
                )
            except Exception:  # noqa: BLE001
                record_redis_fail_open("register_sse_owner")

    def verify_sse_owner(
        self,
        run_id: str,
        *,
        tenant_id: str,
        user_id: str,
        is_admin: bool = False,
    ) -> bool:
        """校验调用方是否有权读取或续传指定 run_id 的 SSE 事件流。"""
        with self._owner_lock:
            local = self._local_sse_owners.get(run_id)
        if local is not None:
            o_tid, o_uid, exp = local
            if exp > time.time():
                return o_tid == tenant_id and (is_admin or o_uid == user_id)
        if self._client is not None:
            try:
                raw = self._client.get(f"boardops:sse:owner:{run_id}")
                if not raw:
                    return False
                owner = json.loads(raw)
                return owner.get("tenant_id") == tenant_id and (
                    is_admin or owner.get("user_id") == user_id
                )
            except Exception:  # noqa: BLE001
                record_redis_fail_open("verify_sse_owner")
                return False
        return False

    # ==================== 5. 公共计数器与 JWT 吊销封装 ====================

    def get_int(self, key: str) -> int | None:
        if self._client is None:
            return None
        try:
            val = self._client.get(key)
            return int(val) if val is not None else None
        except Exception:  # noqa: BLE001
            record_redis_fail_open("get_int")
            return None

    def incr_with_ttl(self, key: str, delta: int, *, ttl_sec: int = 90_000) -> int | None:
        if self._client is None:
            return None
        try:
            pipe = self._client.pipeline()
            pipe.incrby(key, int(delta))
            pipe.expire(key, ttl_sec)
            res = pipe.execute()
            return int(res[0])
        except Exception:  # noqa: BLE001
            record_redis_fail_open("incr_with_ttl")
            return None

    def decr_floor_zero(self, key: str, delta: int, *, ttl_sec: int = 300) -> int | None:
        """原子扣减并将结果钳位在 >= 0，避免并发释放或跨日导致负值。"""
        if self._client is None:
            return None
        try:
            lua = (
                "local cur = tonumber(redis.call('GET', KEYS[1]) or '0') "
                "local nxt = cur - tonumber(ARGV[1]) "
                "if nxt <= 0 then redis.call('DEL', KEYS[1]); return 0 "
                "else redis.call('SET', KEYS[1], nxt, 'EX', tonumber(ARGV[2])); return nxt end"
            )
            res = self._client.eval(lua, 1, key, int(delta), max(30, int(ttl_sec)))
            return int(res)
        except Exception:  # noqa: BLE001
            record_redis_fail_open("decr_floor_zero")
            return None

    def revoke_jti(self, jti: str, *, ttl_sec: int = 86_400) -> bool:
        if self._client is None:
            return False
        try:
            self._client.setex(f"boardops:jwt_revoked:{jti}", max(60, int(ttl_sec)), "1")
            return True
        except Exception:  # noqa: BLE001
            record_redis_fail_open("revoke_jti")
            return False

    def consume_jti_once(self, jti: str, *, ttl_sec: int = 3600) -> tuple[bool, bool]:
        """原子 SET NX EX 一次性消费防重放键，返回 `(claimed, degraded)`。"""
        if self._client is None:
            return True, True
        try:
            ok = self._client.set(
                f"boardops:jwt_revoked:{jti}", "1", nx=True, ex=max(60, int(ttl_sec))
            )
            return bool(ok), False
        except Exception:  # noqa: BLE001
            record_redis_fail_open("consume_jti_once")
            return True, True

    def is_jti_revoked(self, jti: str) -> bool:
        if self._client is None:
            return False
        try:
            return bool(self._client.get(f"boardops:jwt_revoked:{jti}"))
        except Exception:  # noqa: BLE001
            record_redis_fail_open("is_jti_revoked")
            return False

    def publish_sse_event(
        self,
        run_id: str,
        event_name: str,
        payload: dict[str, Any],
        *,
        ttl_sec: int = 300,
    ) -> str:
        """将 SSE 帧写入 Redis Stream 并返回单调递增事件 ID，支持客户端携带 Last-Event-ID 零丢帧重连。"""
        owner_ttl = max(360, int(ttl_sec) + 60)
        with self._owner_lock:
            cur = self._local_sse_owners.get(run_id)
            if cur is not None:
                self._local_sse_owners[run_id] = (cur[0], cur[1], time.time() + owner_ttl)
        if self._client is None:
            with self._seq_lock:
                self._local_seq += 1
                return f"local-{self._local_seq}"
        stream_key = f"boardops:sse:{run_id}"
        try:
            event_id = self._client.xadd(
                stream_key,
                {
                    "event": event_name,
                    "data": json.dumps(payload, ensure_ascii=False),
                },
                maxlen=500,
                approximate=True,
            )
            self._client.expire(stream_key, ttl_sec)
            self._client.expire(f"boardops:sse:owner:{run_id}", owner_ttl)
            return str(event_id)
        except Exception:  # noqa: BLE001
            record_redis_fail_open("publish_sse_event")
            with self._seq_lock:
                self._local_seq += 1
                return f"local-{self._local_seq}"

    def replay_sse_events(
        self,
        run_id: str,
        *,
        last_event_id: str = "0-0",
    ) -> list[dict[str, Any]]:
        """按 Last-Event-ID 从 Redis Stream 补发断线期间遗漏的 SSE 帧（严格排他，不重复发送已收帧）。"""
        if self._client is None:
            return []
        stream_key = f"boardops:sse:{run_id}"
        start_id = "-" if not last_event_id or last_event_id == "0-0" else f"({last_event_id}"
        try:
            entries = self._client.xrange(stream_key, min=start_id, max="+")
            out: list[dict[str, Any]] = []
            for entry_id, fields in entries:
                raw_data = fields.get("data", "{}")
                out.append(
                    {
                        "id": str(entry_id),
                        "event": str(fields.get("event", "message")),
                        "data": json.loads(raw_data),
                    }
                )
            return out
        except Exception:  # noqa: BLE001
            record_redis_fail_open("replay_sse_events")
            return []
