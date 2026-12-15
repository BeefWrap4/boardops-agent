"""FinOps 多级 Token 预算配额与单次循环熔断器（Redis 原子计数 + Fail-Open 内存降级）。"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from typing import Any

from boardops.auth.models import Principal
from boardops.config import Settings, get_settings
from boardops.ops.telemetry import record_finops_tokens

logger = logging.getLogger(__name__)


class QuotaExceededError(RuntimeError):
    """租户或用户当日 Token 预算耗尽时抛出（映射 HTTP 429）。"""

    def __init__(self, scope: str, used: int, limit: int) -> None:
        self.scope = scope
        self.used = used
        self.limit = limit
        super().__init__(f"Quota exceeded ({scope}): used {used} / limit {limit} tokens today")


class FinOpsQuotaManager:
    """管理租户级与用户级日 Token 配额及只读消耗统计。"""

    def __init__(
        self,
        store: Any | None = None,
        redis_layer: Any | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.store = store
        self.redis = redis_layer
        self.settings = settings or get_settings()
        self._lock = threading.Lock()
        self._local_usage: dict[str, int] = {}
        self._inflight_usage: dict[str, int] = {}

    @staticmethod
    def _day_bucket() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%d")

    def _prune_stale_local_buckets(self, current_day: str) -> None:
        suffix = f":{current_day}"
        if len(self._inflight_usage) > 256:
            self._inflight_usage = {
                k: v for k, v in self._inflight_usage.items() if k.endswith(suffix) and v > 0
            }
        if len(self._local_usage) > 1024:
            self._local_usage = {k: v for k, v in self._local_usage.items() if k.endswith(suffix)}
            while len(self._local_usage) > 1024:
                # 优先淘汰非租户级且用量最小的用户键，防止活跃租户级计数被 FIFO 误逐出
                user_keys = [k for k in self._local_usage if ":tenant:" not in k]
                victim = (
                    min(user_keys, key=lambda k: self._local_usage[k])
                    if user_keys
                    else min(self._local_usage, key=lambda k: self._local_usage[k])
                )
                self._local_usage.pop(victim, None)

    def _get_count(self, key: str) -> int:
        redis_val: int | None = None
        if self.redis is not None and getattr(self.redis, "enabled", False):
            if hasattr(self.redis, "get_int"):
                redis_val = self.redis.get_int(key)
            else:
                try:
                    raw = self.redis._client.get(key)
                    if raw is not None:
                        redis_val = int(raw)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Redis quota read fail-open: %s", exc)
        with self._lock:
            local_val = int(self._local_usage.get(key, 0))
        return max(redis_val if redis_val is not None else 0, local_val)

    def _get_inflight_count(self, key: str) -> int:
        redis_val: int | None = None
        inf_key = key.replace("boardops:quota:", "boardops:quota:inflight:", 1)
        if (
            self.redis is not None
            and getattr(self.redis, "enabled", False)
            and hasattr(self.redis, "get_int")
        ):
            redis_val = self.redis.get_int(inf_key)
        with self._lock:
            local_val = int(self._inflight_usage.get(key, 0))
        return max(redis_val if redis_val is not None else 0, local_val)

    def reserve_inflight(
        self, principal: Principal, est_tokens: int, *, day: str | None = None
    ) -> str:
        """请求入站并发预占位，返回预占时的 UTC 日期桶以防跨零点释放错桶。"""
        eff_day = day or self._day_bucket()
        if est_tokens <= 0:
            return eff_day
        t_key = f"boardops:quota:tenant:{principal.tenant_id}:{eff_day}"
        u_key = f"boardops:quota:user:{principal.tenant_id}:{principal.user_id}:{eff_day}"
        with self._lock:
            self._prune_stale_local_buckets(eff_day)
            self._inflight_usage[t_key] = self._inflight_usage.get(t_key, 0) + est_tokens
            self._inflight_usage[u_key] = self._inflight_usage.get(u_key, 0) + est_tokens
        if (
            self.redis is not None
            and getattr(self.redis, "enabled", False)
            and hasattr(self.redis, "incr_with_ttl")
        ):
            self.redis.incr_with_ttl(
                t_key.replace("boardops:quota:", "boardops:quota:inflight:", 1),
                est_tokens,
                ttl_sec=300,
            )
            self.redis.incr_with_ttl(
                u_key.replace("boardops:quota:", "boardops:quota:inflight:", 1),
                est_tokens,
                ttl_sec=300,
            )
        return eff_day

    def release_inflight(
        self, principal: Principal, est_tokens: int, *, day: str | None = None
    ) -> None:
        if est_tokens <= 0:
            return
        eff_day = day or self._day_bucket()
        t_key = f"boardops:quota:tenant:{principal.tenant_id}:{eff_day}"
        u_key = f"boardops:quota:user:{principal.tenant_id}:{principal.user_id}:{eff_day}"
        with self._lock:
            for k in (t_key, u_key):
                rem = self._inflight_usage.get(k, 0) - est_tokens
                if rem <= 0:
                    self._inflight_usage.pop(k, None)
                else:
                    self._inflight_usage[k] = rem
        if (
            self.redis is not None
            and getattr(self.redis, "enabled", False)
            and hasattr(self.redis, "decr_floor_zero")
        ):
            self.redis.decr_floor_zero(
                t_key.replace("boardops:quota:", "boardops:quota:inflight:", 1),
                est_tokens,
                ttl_sec=300,
            )
            self.redis.decr_floor_zero(
                u_key.replace("boardops:quota:", "boardops:quota:inflight:", 1),
                est_tokens,
                ttl_sec=300,
            )

    def check_and_reserve_inflight(self, principal: Principal, est_tokens: int) -> tuple[str, int]:
        """原子预检当日 Token 预算并立刻在途预占（单锁无 TOCTOU），返回 `(day, reserved_tokens)`。"""
        day = self._day_bucket()
        tenant_limit, user_limit = self.get_limits(principal)
        t_key = f"boardops:quota:tenant:{principal.tenant_id}:{day}"
        u_key = f"boardops:quota:user:{principal.tenant_id}:{principal.user_id}:{day}"
        t_used = self._get_count(t_key)
        u_used = self._get_count(u_key)
        t_redis_inf = 0
        u_redis_inf = 0
        if (
            self.redis is not None
            and getattr(self.redis, "enabled", False)
            and hasattr(self.redis, "get_int")
        ):
            t_redis_inf = (
                self.redis.get_int(t_key.replace("boardops:quota:", "boardops:quota:inflight:", 1))
                or 0
            )
            u_redis_inf = (
                self.redis.get_int(u_key.replace("boardops:quota:", "boardops:quota:inflight:", 1))
                or 0
            )
        reserved = max(0, int(est_tokens))
        with self._lock:
            self._prune_stale_local_buckets(day)
            t_inflight = max(int(self._inflight_usage.get(t_key, 0)), t_redis_inf)
            u_inflight = max(int(self._inflight_usage.get(u_key, 0)), u_redis_inf)
            if t_used + t_inflight >= tenant_limit:
                from boardops.ops.audit_sink import get_audit_sink

                get_audit_sink().emit(
                    "quota_exceeded",
                    {
                        "tenant_id": principal.tenant_id,
                        "actor": principal.username,
                        "scope": "tenant",
                        "used": t_used,
                        "limit": tenant_limit,
                    },
                    severity="high",
                )
                raise QuotaExceededError(
                    f"tenant:{principal.tenant_id}", t_used + t_inflight, tenant_limit
                )
            if u_used + u_inflight >= user_limit:
                from boardops.ops.audit_sink import get_audit_sink

                get_audit_sink().emit(
                    "quota_exceeded",
                    {
                        "tenant_id": principal.tenant_id,
                        "actor": principal.username,
                        "scope": "user",
                        "used": u_used,
                        "limit": user_limit,
                    },
                    severity="high",
                )
                raise QuotaExceededError(
                    f"user:{principal.username}", u_used + u_inflight, user_limit
                )
            if reserved > 0:
                self._inflight_usage[t_key] = self._inflight_usage.get(t_key, 0) + reserved
                self._inflight_usage[u_key] = self._inflight_usage.get(u_key, 0) + reserved
        if (
            reserved > 0
            and self.redis is not None
            and getattr(self.redis, "enabled", False)
            and hasattr(self.redis, "incr_with_ttl")
        ):
            self.redis.incr_with_ttl(
                t_key.replace("boardops:quota:", "boardops:quota:inflight:", 1),
                reserved,
                ttl_sec=300,
            )
            self.redis.incr_with_ttl(
                u_key.replace("boardops:quota:", "boardops:quota:inflight:", 1),
                reserved,
                ttl_sec=300,
            )
        return day, reserved

    def _incr_count(self, key: str, delta: int) -> int:
        if delta <= 0:
            return self._get_count(key)
        redis_val: int | None = None
        if self.redis is not None and getattr(self.redis, "enabled", False):
            if hasattr(self.redis, "incr_with_ttl"):
                redis_val = self.redis.incr_with_ttl(key, int(delta), ttl_sec=90_000)
            else:
                try:
                    pipe = self.redis._client.pipeline()
                    pipe.incrby(key, int(delta))
                    pipe.expire(key, 90_000)
                    res = pipe.execute()
                    redis_val = int(res[0])
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Redis quota incr fail-open: %s", exc)
        # 始终镜像更新本地近似计数，避免 Redis 瞬断时额度瞬间归零绕过预算上限
        with self._lock:
            self._prune_stale_local_buckets(self._day_bucket())
            local_next = max(int(self._local_usage.get(key, 0)) + int(delta), int(redis_val or 0))
            self._local_usage[key] = local_next
            return redis_val if redis_val is not None else local_next

    def get_limits(self, principal: Principal) -> tuple[int, int]:
        tenant_limit = self.settings.default_tenant_daily_tokens
        if self.store is not None:
            t_row = self.store.get_tenant(principal.tenant_id)
            if t_row and t_row.get("quota_daily_tokens") is not None:
                tenant_limit = max(0, int(t_row["quota_daily_tokens"]))
        user_limit = (
            max(0, int(principal.quota_daily_tokens))
            if principal.quota_daily_tokens is not None
            else self.settings.default_user_daily_tokens
        )
        return tenant_limit, user_limit

    def get_tenant_policy(self, tenant_id: str) -> dict[str, Any]:
        """读取租户级 RPM 限额、日 Token 预算及允许模型白名单（显式支持 0 停机配额）。"""
        rpm = self.settings.distributed_rate_limit_per_min
        daily_tokens = self.settings.default_tenant_daily_tokens
        allowed_models = ["*"]
        if self.store is not None:
            t_row = self.store.get_tenant(tenant_id)
            if t_row:
                if t_row.get("quota_rpm") is not None:
                    rpm = max(0, int(t_row["quota_rpm"]))
                if t_row.get("quota_daily_tokens") is not None:
                    daily_tokens = max(0, int(t_row["quota_daily_tokens"]))
                raw_allowed = t_row.get("allowed_models")
                if raw_allowed is not None:
                    allowed_models = [str(m).strip() for m in raw_allowed if str(m).strip()]
        return {
            "quota_rpm": rpm,
            "quota_daily_tokens": daily_tokens,
            "allowed_models": allowed_models,
        }

    def is_model_allowed(self, principal: Principal, model: str | None) -> bool:
        """校验目标模型是否在租户 allowed_models 白名单内（若租户限制白名单且 model 为空则 Fail-Closed 拒绝）。"""
        allowed = self.get_tenant_policy(principal.tenant_id)["allowed_models"]
        if "*" in allowed:
            return True
        if not model or not model.strip():
            return False
        target = model.strip()
        return target in allowed

    def get_principal_quota_snapshot(self, principal: Principal) -> dict[str, Any]:
        """非抛异常读取当前主体配额快照（供 /auth/login、/auth/me 等页面状态展示，避免超额锁死登录）。"""
        day = self._day_bucket()
        tenant_limit, user_limit = self.get_limits(principal)
        t_key = f"boardops:quota:tenant:{principal.tenant_id}:{day}"
        u_key = f"boardops:quota:user:{principal.tenant_id}:{principal.user_id}:{day}"
        t_used = self._get_count(t_key)
        u_used = self._get_count(u_key)
        return {
            "day": day,
            "tenant_used": t_used,
            "tenant_limit": tenant_limit,
            "user_used": u_used,
            "user_limit": user_limit,
            "quota_exceeded": bool(t_used >= tenant_limit or u_used >= user_limit),
        }

    def check_pre_request(self, principal: Principal) -> dict[str, Any]:
        """请求前预检租户与用户当日 Token 预算；超额抛出 QuotaExceededError。"""
        day = self._day_bucket()
        tenant_limit, user_limit = self.get_limits(principal)
        t_key = f"boardops:quota:tenant:{principal.tenant_id}:{day}"
        u_key = f"boardops:quota:user:{principal.tenant_id}:{principal.user_id}:{day}"
        t_used = self._get_count(t_key)
        u_used = self._get_count(u_key)
        t_inflight = self._get_inflight_count(t_key)
        u_inflight = self._get_inflight_count(u_key)
        if t_used + t_inflight >= tenant_limit:
            from boardops.ops.audit_sink import get_audit_sink

            get_audit_sink().emit(
                "quota_exceeded",
                {
                    "tenant_id": principal.tenant_id,
                    "actor": principal.username,
                    "scope": "tenant",
                    "used": t_used,
                    "limit": tenant_limit,
                },
                severity="high",
            )
            raise QuotaExceededError(
                f"tenant:{principal.tenant_id}", t_used + t_inflight, tenant_limit
            )
        if u_used + u_inflight >= user_limit:
            from boardops.ops.audit_sink import get_audit_sink

            get_audit_sink().emit(
                "quota_exceeded",
                {
                    "tenant_id": principal.tenant_id,
                    "actor": principal.username,
                    "scope": "user",
                    "used": u_used,
                    "limit": user_limit,
                },
                severity="high",
            )
            raise QuotaExceededError(f"user:{principal.username}", u_used + u_inflight, user_limit)
        return {
            "day": day,
            "tenant_used": t_used,
            "tenant_limit": tenant_limit,
            "user_used": u_used,
            "user_limit": user_limit,
        }

    def record_usage(
        self,
        principal: Principal,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
    ) -> dict[str, Any]:
        """请求后原子记账（KV Cache 复用 Token 按 25% 折算计入预算以鼓励前缀复用）。"""
        billable_in = max(0, input_tokens - cached_tokens) + int(cached_tokens * 0.25)
        billable = max(0, billable_in + output_tokens)
        day = self._day_bucket()
        t_key = f"boardops:quota:tenant:{principal.tenant_id}:{day}"
        u_key = f"boardops:quota:user:{principal.tenant_id}:{principal.user_id}:{day}"
        t_used = self._incr_count(t_key, billable)
        u_used = self._incr_count(u_key, billable)
        record_finops_tokens(principal.tenant_id, model, input_tokens, output_tokens)
        tenant_limit, user_limit = self.get_limits(principal)
        return {
            "day": day,
            "billable_tokens": billable,
            "tenant_used": t_used,
            "tenant_limit": tenant_limit,
            "user_used": u_used,
            "user_limit": user_limit,
        }

    def get_tenant_snapshot(self, tenant_id: str = "default") -> dict[str, Any]:
        """供 /admin 只读监控大盘展示的当日 FinOps 预算快照。"""
        day = self._day_bucket()
        tenant_limit = self.settings.default_tenant_daily_tokens
        users_usage: list[dict[str, Any]] = []
        if self.store is not None:
            t_row = self.store.get_tenant(tenant_id)
            if t_row and t_row.get("quota_daily_tokens") is not None:
                tenant_limit = max(0, int(t_row["quota_daily_tokens"]))
            for u in self.store.list_users(tenant_id):
                ulim = (
                    int(u["quota_daily_tokens"])
                    if u.get("quota_daily_tokens") is not None
                    else self.settings.default_user_daily_tokens
                )
                uused = self._get_count(f"boardops:quota:user:{tenant_id}:{u['user_id']}:{day}")
                users_usage.append(
                    {
                        "user_id": u["user_id"],
                        "username": u["username"],
                        "role": u["role"],
                        "used_tokens": uused,
                        "limit_tokens": ulim,
                        "usage_pct": round(uused / ulim * 100.0, 2) if ulim else 0.0,
                    }
                )
        t_used = self._get_count(f"boardops:quota:tenant:{tenant_id}:{day}")
        return {
            "day": day,
            "tenant_id": tenant_id,
            "tenant_used_tokens": t_used,
            "tenant_limit_tokens": tenant_limit,
            "tenant_usage_pct": round(t_used / tenant_limit * 100.0, 2) if tenant_limit else 0.0,
            "users": users_usage,
        }
