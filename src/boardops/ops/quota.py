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

    @staticmethod
    def _day_bucket() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%d")

    def _prune_stale_local_buckets(self, current_day: str) -> None:
        if len(self._local_usage) > 1024:
            suffix = f":{current_day}"
            self._local_usage = {k: v for k, v in self._local_usage.items() if k.endswith(suffix)}

    def _get_count(self, key: str) -> int:
        if self.redis is not None and getattr(self.redis, "enabled", False):
            if hasattr(self.redis, "get_int"):
                val = self.redis.get_int(key)
                if val is not None:
                    return val
            else:
                try:
                    raw = self.redis._client.get(key)
                    if raw is not None:
                        return int(raw)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Redis quota read fail-open: %s", exc)
        with self._lock:
            return int(self._local_usage.get(key, 0))

    def _incr_count(self, key: str, delta: int) -> int:
        if delta <= 0:
            return self._get_count(key)
        if self.redis is not None and getattr(self.redis, "enabled", False):
            if hasattr(self.redis, "incr_with_ttl"):
                res_val = self.redis.incr_with_ttl(key, int(delta), ttl_sec=90_000)
                if res_val is not None:
                    return res_val
            else:
                try:
                    pipe = self.redis._client.pipeline()
                    pipe.incrby(key, int(delta))
                    pipe.expire(key, 90_000)
                    res = pipe.execute()
                    return int(res[0])
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Redis quota incr fail-open: %s", exc)
        with self._lock:
            self._prune_stale_local_buckets(self._day_bucket())
            new_val = int(self._local_usage.get(key, 0)) + int(delta)
            self._local_usage[key] = new_val
            return new_val

    def get_limits(self, principal: Principal) -> tuple[int, int]:
        tenant_limit = self.settings.default_tenant_daily_tokens
        if self.store is not None:
            t_row = self.store.get_tenant(principal.tenant_id)
            if t_row and t_row.get("quota_daily_tokens"):
                tenant_limit = int(t_row["quota_daily_tokens"])
        user_limit = (
            int(principal.quota_daily_tokens)
            if principal.quota_daily_tokens is not None
            else self.settings.default_user_daily_tokens
        )
        return tenant_limit, user_limit

    def check_pre_request(self, principal: Principal) -> dict[str, Any]:
        """请求前预检租户与用户当日 Token 预算；超额抛出 QuotaExceededError。"""
        day = self._day_bucket()
        tenant_limit, user_limit = self.get_limits(principal)
        t_key = f"boardops:quota:tenant:{principal.tenant_id}:{day}"
        u_key = f"boardops:quota:user:{principal.tenant_id}:{principal.user_id}:{day}"
        t_used = self._get_count(t_key)
        u_used = self._get_count(u_key)
        if t_used >= tenant_limit:
            from boardops.ops.audit_sink import get_audit_sink

            get_audit_sink().emit(
                "quota_exceeded",
                {"tenant_id": principal.tenant_id, "actor": principal.username, "scope": "tenant", "used": t_used, "limit": tenant_limit},
                severity="high",
            )
            raise QuotaExceededError(f"tenant:{principal.tenant_id}", t_used, tenant_limit)
        if u_used >= user_limit:
            from boardops.ops.audit_sink import get_audit_sink

            get_audit_sink().emit(
                "quota_exceeded",
                {"tenant_id": principal.tenant_id, "actor": principal.username, "scope": "user", "used": u_used, "limit": user_limit},
                severity="high",
            )
            raise QuotaExceededError(f"user:{principal.username}", u_used, user_limit)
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
            if t_row and t_row.get("quota_daily_tokens"):
                tenant_limit = int(t_row["quota_daily_tokens"])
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
