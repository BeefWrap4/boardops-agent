"""企业级双通道审计外发层（AuditSink）：SIEM 异步微批全量留痕 + 防风暴收敛告警通道（阈值/冷却窗折叠/令牌桶限流）。"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from boardops.config import Settings, get_settings
from boardops.ops.guardrails import redact_sensitive_info
from boardops.ops.net_guard import (
    build_pinned_httpx_client,
    sanitize_url_for_log,
    validate_and_resolve_url,
)

RedactionFilterFn = Callable[[dict[str, Any]], dict[str, Any]]


def _redact_recursive(value: Any) -> Any:
    if isinstance(value, str):
        clean, _ = redact_sensitive_info(value)
        return clean
    if isinstance(value, list):
        return [_redact_recursive(v) for v in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_low = str(k).lower()
            if any(
                sec in key_low
                for sec in ("password", "secret", "token", "api_key", "authorization", "cookie")
            ):
                out[k] = "[REDACTED_SECRET_FIELD]"
            else:
                out[k] = _redact_recursive(v)
        return out
    return value


def default_outbound_redaction_filter(envelope: dict[str, Any]) -> dict[str, Any]:
    """默认外发脱敏过滤器：仅作用于深拷贝副本，递归屏蔽凭据字段与内网敏感信息，永不改写原始账本。"""
    cloned = copy.deepcopy(envelope)
    if "payload" in cloned:
        cloned["payload"] = _redact_recursive(cloned["payload"])
    return cloned


logger = logging.getLogger(__name__)

_SEVERITY_RANK: dict[str, int] = {"info": 1, "low": 1, "medium": 2, "high": 3, "critical": 4}
_EVENT_DEFAULT_SEVERITY: dict[str, str] = {
    "login": "info",
    "demo_switch": "info",
    "oidc_login": "info",
    "api_key_created": "medium",
    "api_key_revoked": "medium",
    "user_created": "medium",
    "user_updated": "medium",
    "role_elevated_admin": "critical",
    "rbac_denied": "medium",
    "ssrf_blocked": "high",
    "prompt_injection_detected": "high",
    "quota_exceeded": "high",
    "llm_fallback": "medium",
    "hitl_write_executed": "info",
}


class AuditSink(ABC):
    """审计事件落盘/外发标准接口（可对接 ELK / Splunk / Datadog / WORM 对象存储及聚合告警通道）。"""

    @abstractmethod
    def emit(
        self, event_type: str, payload: dict[str, Any], *, severity: str | None = None
    ) -> None:
        """发出一条不可篡改审计事件。"""


def sign_webhook_body(body_bytes: bytes, secret: str) -> str:
    """计算 HMAC-SHA256 签名，供接收端防伪验签（`X-BoardOps-Signature: sha256=...`）。"""
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class WebhookSIEMAuditSink(AuditSink):
    """企业级人机分流双通道外发器：

    1. **SIEM 机器通道 (`siem_webhook_url`)**：接收 100% 原始审计事件，按微批打包异步推送（HMAC 签名 + 3 次重试），绝不扰民。
    2. **IM 人类告警通道 (`alert_webhook_url`)**：只读通报、严禁交互审批按钮；内置三层防刷屏收敛：
       - 仅 `HIGH/CRITICAL` 直接入站，或 `MEDIUM` 在 60s 内同键连续触发 ≥ `burst_threshold` 次才升级；
       - 滑动冷却窗 (`cooldown_sec`) 内同类异常折叠计数，冷却结束后仅输出 1 条带频次与样本 Trace 的聚合摘要；
       - 全局每分钟令牌桶硬上限 (`max_alerts_per_min`) 兜底，物理杜绝群消息风暴。
    """

    def __init__(
        self,
        webhook_url: str = "",
        *,
        webhook_secret: str = "",
        batch_size: int = 20,
        flush_interval_sec: float = 5.0,
        alert_webhook_url: str = "",
        alert_format: str = "generic_json",
        alert_min_severity: str = "high",
        alert_cooldown_sec: float = 300.0,
        alert_burst_threshold: int = 5,
        alert_max_per_min: int = 5,
        timeout_sec: float = 3.0,
        max_retries: int = 3,
        start_background_flusher: bool = False,
        http_post_fn: Any | None = None,
    ) -> None:
        self.webhook_url = webhook_url.strip()
        self.webhook_secret = webhook_secret
        self.batch_size = max(1, int(batch_size))
        self.flush_interval_sec = max(0.2, float(flush_interval_sec))

        self.alert_webhook_url = alert_webhook_url.strip()
        self.alert_format = alert_format.strip().lower() or "generic_json"
        self.alert_min_severity = alert_min_severity.strip().lower() or "high"
        self.alert_cooldown_sec = max(1.0, float(alert_cooldown_sec))
        self.alert_burst_threshold = max(1, int(alert_burst_threshold))
        self.alert_max_per_min = max(1, int(alert_max_per_min))

        self.timeout_sec = timeout_sec
        self.max_retries = max(1, int(max_retries))
        self._http_post = http_post_fn or self._default_post

        self._lock = threading.Lock()
        self._siem_buffer: list[dict[str, Any]] = []
        self._pending_batches: deque[list[dict[str, Any]]] = deque(maxlen=128)
        self._pending_alerts: deque[dict[str, Any]] = deque(maxlen=128)
        self._dead_letter: deque[dict[str, Any]] = deque(maxlen=64)
        self._burst_tracker: dict[tuple[str, str, str], deque[float]] = {}
        self._cooldown_state: dict[tuple[str, str], dict[str, Any]] = {}
        self._alert_timestamps: deque[float] = deque()
        self._async_mode = bool(start_background_flusher)
        self._wake_event = threading.Event()

        self._stats: dict[str, int] = {
            "events_received": 0,
            "siem_batches_sent": 0,
            "siem_events_sent": 0,
            "siem_failed": 0,
            "alerts_sent": 0,
            "alerts_coalesced_folded": 0,
            "alerts_rate_limited": 0,
            "alerts_below_threshold": 0,
            "alerts_failed": 0,
            "redaction_withheld": 0,
        }
        self._redaction_filters: list[RedactionFilterFn] = [default_outbound_redaction_filter]

        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        if start_background_flusher and (self.configured or self.alert_configured):
            self._worker = threading.Thread(
                target=self._flush_loop, daemon=True, name="boardops-audit-sink"
            )
            self._worker.start()

    @property
    def configured(self) -> bool:
        return bool(self.webhook_url)

    @property
    def alert_configured(self) -> bool:
        return bool(self.alert_webhook_url)

    def _default_post(self, url: str, body_bytes: bytes, headers: dict[str, str]) -> int:
        # 始终经 net_guard 阻断云元数据/链路本地/NAT64 并执行 DNS 钉扎直连（允许内网 SIEM/企业 Webhook）
        ok, reason, pinned_ip = validate_and_resolve_url(url, allow_private=True)
        if not ok:
            raise ValueError(f"Audit webhook URL blocked by SSRF policy: {reason}")
        with build_pinned_httpx_client(
            url, pinned_ip=pinned_ip, timeout=self.timeout_sec, follow_redirects=False
        ) as client:
            resp = client.post(url, content=body_bytes, headers=headers)
            resp.raise_for_status()
            return resp.status_code

    def _post_with_retry(self, url: str, payload_obj: dict[str, Any]) -> bool:
        body_bytes = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        ts_str = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "BoardOps-AuditSink/4.2",
            "X-BoardOps-Timestamp": ts_str,
        }
        if self.webhook_secret:
            headers["X-BoardOps-Signature"] = sign_webhook_body(body_bytes, self.webhook_secret)
            # 防重放时间戳签名（t=<ts>,v1=<hmac>）
            ts_sig = hmac.new(
                self.webhook_secret.encode("utf-8"),
                f"{ts_str}.".encode("ascii") + body_bytes,
                hashlib.sha256,
            ).hexdigest()
            headers["X-BoardOps-Signature-V2"] = f"t={ts_str},v1={ts_sig}"

        for attempt in range(self.max_retries):
            try:
                self._http_post(url, body_bytes, headers)
                return True
            except Exception as exc:  # noqa: BLE001
                if attempt + 1 >= self.max_retries:
                    logger.warning(
                        "Audit webhook delivery failed after %d attempts (%s): %s",
                        self.max_retries,
                        sanitize_url_for_log(url),
                        exc,
                    )
                    return False
                time.sleep(min(1.5, 0.1 * (2**attempt)))
        return False

    def register_redaction_filter(self, filter_fn: RedactionFilterFn) -> None:
        """挂载外发遥测脱敏管道（参考 DSH `session-telemetry/record` waterfall，任意过滤器异常即 fail-closed 扣下该条）。"""
        with self._lock:
            self._redaction_filters.append(filter_fn)

    def _run_redaction_waterfall(self, envelope: dict[str, Any]) -> dict[str, Any] | None:
        """对深拷贝副本依次执行脱敏规则；任一规则抛错则 fail-closed 丢弃该条外发，绝不泄漏原始数据或拖垮主循环。"""
        with self._lock:
            filters = list(self._redaction_filters)
        current = copy.deepcopy(envelope)
        for fn in filters:
            try:
                nxt = fn(current)
                if not isinstance(nxt, dict):
                    raise TypeError("Redaction filter must return a dict")
                current = nxt
            except Exception as exc:  # noqa: BLE001
                logger.warning("AuditSink redaction filter failed (fail-closed withheld): %s", exc)
                with self._lock:
                    self._stats["redaction_withheld"] += 1
                return None
        return current

    def emit(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        severity: str | None = None,
        now_ts: float | None = None,
    ) -> None:
        """写入双通道：外发前先经 fail-closed 脱敏瀑布；SIEM 全量进微批队列；IM 人类告警通道经三层收敛过滤。"""
        ts_mono = time.monotonic() if now_ts is None else now_ts
        sev = (severity or _EVENT_DEFAULT_SEVERITY.get(event_type, "info")).lower()
        raw_envelope = {
            "event_type": event_type,
            "severity": sev,
            "timestamp": datetime.now(UTC).isoformat(),
            "tenant_id": str(payload.get("tenant_id") or "default"),
            "actor": str(
                payload.get("actor")
                or payload.get("actor_user_id")
                or payload.get("username")
                or "system"
            ),
            "trace_id": str(payload.get("trace_id") or ""),
            "payload": copy.deepcopy(payload),
        }
        envelope = self._run_redaction_waterfall(raw_envelope)
        if envelope is None:
            return

        batch_to_send: list[dict[str, Any]] | None = None
        alert_to_send: dict[str, Any] | None = None

        with self._lock:
            self._stats["events_received"] += 1
            if self.configured:
                self._siem_buffer.append(envelope)
                if len(self._siem_buffer) >= self.batch_size:
                    batch_to_send = list(self._siem_buffer)
                    self._siem_buffer.clear()

            if self.alert_configured:
                alert_to_send = self._evaluate_human_alert_locked(envelope, ts_mono)

        if self._async_mode and self._worker is not None and self._worker.is_alive():
            # 生产异步模式：绝不在业务请求线程同步发起阻塞 HTTP 外发，入有界队列并唤醒后台线程；队列溢出时记入死信与失败统计
            with self._lock:
                if batch_to_send:
                    if len(self._pending_batches) >= (self._pending_batches.maxlen or 128):
                        dropped = self._pending_batches.popleft()
                        self._stats["siem_failed"] += 1
                        self._dead_letter.append(
                            {
                                "channel": "siem_overflow",
                                "count": len(dropped),
                                "batch": dropped[:2],
                            }
                        )
                    self._pending_batches.append(batch_to_send)
                if alert_to_send is not None:
                    if len(self._pending_alerts) >= (self._pending_alerts.maxlen or 128):
                        self._pending_alerts.popleft()
                        self._stats["alerts_failed"] += 1
                    self._pending_alerts.append(alert_to_send)
            if batch_to_send or alert_to_send is not None:
                self._wake_event.set()
            return

        if batch_to_send:
            self._deliver_siem_batch(batch_to_send)
        if alert_to_send is not None:
            self._deliver_human_alert(alert_to_send)

    def _evaluate_human_alert_locked(
        self, envelope: dict[str, Any], now_ts: float
    ) -> dict[str, Any] | None:
        """三层防风暴判定：严重级别/突发阈值 → 冷却窗去重折叠 → 全局每分钟令牌桶硬上限。"""
        sev = envelope["severity"]
        min_rank = _SEVERITY_RANK.get(self.alert_min_severity, 3)
        ev_rank = _SEVERITY_RANK.get(sev, 1)

        escalated_burst = False
        if ev_rank < min_rank:
            if ev_rank < _SEVERITY_RANK["medium"]:
                self._stats["alerts_below_threshold"] += 1
                return None
            # 插入前即执行有界淘汰，杜绝大量低频 unique-actor 喷洒引发 _burst_tracker 内存泄漏
            if len(self._burst_tracker) >= 4096:
                stale_b = [
                    k
                    for k, d in list(self._burst_tracker.items())
                    if not d or now_ts - d[-1] > 60.0
                ]
                for k in stale_b:
                    self._burst_tracker.pop(k, None)
                while len(self._burst_tracker) >= 4096:
                    self._burst_tracker.pop(next(iter(self._burst_tracker)))
            # MEDIUM 事件（如 rbac_denied / llm_fallback）：仅同用户 60s 内连续触发 >= burst_threshold 才升级
            bkey = (envelope["tenant_id"], envelope["event_type"], envelope["actor"])
            dq = self._burst_tracker.setdefault(bkey, deque())
            dq.append(now_ts)
            while dq and now_ts - dq[0] > 60.0:
                dq.popleft()
            if len(dq) < self.alert_burst_threshold:
                self._stats["alerts_below_threshold"] += 1
                return None
            escalated_burst = True
            dq.clear()

        # 第二层：按 (tenant_id, event_type) 滑动冷却窗折叠（有界淘汰防长时运行内存膨胀）
        if len(self._burst_tracker) > 4096:
            stale_b = [
                k for k, dq in list(self._burst_tracker.items()) if not dq or now_ts - dq[-1] > 60.0
            ]
            for k in stale_b:
                self._burst_tracker.pop(k, None)
            while len(self._burst_tracker) > 4096:
                self._burst_tracker.pop(next(iter(self._burst_tracker)))
        if len(self._cooldown_state) > 4096:
            stale_c = [
                k
                for k, st in list(self._cooldown_state.items())
                if st.get("folded_count", 0) == 0
                and (now_ts - float(st.get("last_sent_at", 0.0))) >= self.alert_cooldown_sec
            ]
            for k in stale_c:
                self._cooldown_state.pop(k, None)
            while len(self._cooldown_state) > 4096:
                self._cooldown_state.pop(next(iter(self._cooldown_state)))
        ckey = (envelope["tenant_id"], envelope["event_type"])
        state = self._cooldown_state.get(ckey)
        if state is not None and (now_ts - state["last_sent_at"]) < self.alert_cooldown_sec:
            state["folded_count"] += 1
            if len(state["actors"]) < 50:
                state["actors"].add(envelope["actor"])
            if envelope["trace_id"] and len(state["sample_traces"]) < 5:
                state["sample_traces"].append(envelope["trace_id"])
            state["latest_payload"] = envelope["payload"]
            self._stats["alerts_coalesced_folded"] += 1
            return None

        # 第三层：全局令牌桶硬限流（每 60s 最多发出 alert_max_per_min 条人类可见告警）
        while self._alert_timestamps and now_ts - self._alert_timestamps[0] >= 60.0:
            self._alert_timestamps.popleft()
        if len(self._alert_timestamps) >= self.alert_max_per_min:
            self._stats["alerts_rate_limited"] += 1
            if state is None:
                self._cooldown_state[ckey] = {
                    "last_sent_at": now_ts - self.alert_cooldown_sec,
                    "folded_count": 1,
                    "actors": {envelope["actor"]},
                    "sample_traces": [envelope["trace_id"]] if envelope["trace_id"] else [],
                    "severity": sev,
                    "latest_payload": envelope["payload"],
                }
            else:
                state["folded_count"] += 1
                if len(state["actors"]) < 50:
                    state["actors"].add(envelope["actor"])
            return None

        prior_folded = int(state["folded_count"]) if state is not None else 0
        prior_actors = sorted(state["actors"]) if state is not None else []
        self._cooldown_state[ckey] = {
            "last_sent_at": now_ts,
            "folded_count": 0,
            "actors": set(),
            "sample_traces": [],
            "severity": "high" if escalated_burst else sev,
            "latest_payload": envelope["payload"],
        }
        self._alert_timestamps.append(now_ts)
        return {
            "kind": "escalated_burst" if escalated_burst else "alert",
            "event_type": envelope["event_type"],
            "severity": "high" if escalated_burst else sev,
            "tenant_id": envelope["tenant_id"],
            "actor": envelope["actor"],
            "trace_id": envelope["trace_id"],
            "timestamp": envelope["timestamp"],
            "coalesced_count": 1 + prior_folded,
            "distinct_actors": sorted({envelope["actor"], *prior_actors}),
            "payload": envelope["payload"],
        }

    def format_human_alert(self, alert: dict[str, Any]) -> dict[str, Any]:
        """按渠道格式化只读安全通报（严禁包含任何交互式审批/执行按钮）。"""
        title = f"[BoardOps 安全审计 · {alert['severity'].upper()}] {alert['event_type']}"
        summary_lines = [
            f"租户: {alert['tenant_id']} | 触发者: {', '.join(alert.get('distinct_actors') or [alert['actor']])}",
            f"累计合并次数: {alert.get('coalesced_count', 1)} | 样本 Trace: {alert.get('trace_id') or '-'}",
            f"时间: {alert['timestamp']}（只读告警通报，运行态审批仅限对话工作台）",
        ]
        summary_text = "\n".join(summary_lines)

        if self.alert_format == "feishu":
            return {"msg_type": "text", "content": {"text": f"{title}\n{summary_text}"}}
        if self.alert_format == "wecom":
            return {"msgtype": "markdown", "markdown": {"content": f"**{title}**\n{summary_text}"}}
        if self.alert_format == "slack":
            return {"text": f"*{title}*\n{summary_text}"}
        return {"schema": "boardops.alert.v1", "title": title, "summary": summary_text, **alert}

    def _deliver_siem_batch(self, batch: list[dict[str, Any]]) -> bool:
        body = {
            "schema": "boardops.audit.batch.v1",
            "sent_at": datetime.now(UTC).isoformat(),
            "count": len(batch),
            "events": batch,
        }
        ok = self._post_with_retry(self.webhook_url, body)
        with self._lock:
            if ok:
                self._stats["siem_batches_sent"] += 1
                self._stats["siem_events_sent"] += len(batch)
            else:
                self._stats["siem_failed"] += 1
                self._dead_letter.append(
                    {"channel": "siem", "failed_at": datetime.now(UTC).isoformat(), "body": body}
                )
        return ok

    def _deliver_human_alert(self, alert: dict[str, Any]) -> bool:
        body = self.format_human_alert(alert)
        ok = self._post_with_retry(self.alert_webhook_url, body)
        with self._lock:
            if ok:
                self._stats["alerts_sent"] += 1
            else:
                self._stats["alerts_failed"] += 1
                self._dead_letter.append(
                    {"channel": "alert", "failed_at": datetime.now(UTC).isoformat(), "body": body}
                )
        return ok

    def flush(self, *, now_ts: float | None = None) -> dict[str, int]:
        """立即刷出 SIEM 缓冲微批与已过冷却窗的折叠汇总告警。"""
        ts_mono = time.monotonic() if now_ts is None else now_ts
        batch_to_send: list[dict[str, Any]] | None = None
        summaries_to_send: list[dict[str, Any]] = []

        queued_batches: list[list[dict[str, Any]]] = []
        queued_alerts: list[dict[str, Any]] = []
        with self._lock:
            while self._pending_batches:
                queued_batches.append(self._pending_batches.popleft())
            while self._pending_alerts:
                queued_alerts.append(self._pending_alerts.popleft())
            if self.configured and self._siem_buffer:
                batch_to_send = list(self._siem_buffer)
                self._siem_buffer.clear()

            if self.alert_configured:
                while self._alert_timestamps and ts_mono - self._alert_timestamps[0] >= 60.0:
                    self._alert_timestamps.popleft()
                for (tid, ev_type), st in self._cooldown_state.items():
                    if (
                        st["folded_count"] > 0
                        and (ts_mono - st["last_sent_at"]) >= self.alert_cooldown_sec
                    ):
                        if len(self._alert_timestamps) >= self.alert_max_per_min:
                            self._stats["alerts_rate_limited"] += 1
                            continue
                        summaries_to_send.append(
                            {
                                "kind": "coalesced_summary",
                                "event_type": ev_type,
                                "severity": st["severity"],
                                "tenant_id": tid,
                                "actor": ", ".join(sorted(st["actors"])) or "multiple",
                                "trace_id": (st["sample_traces"][0] if st["sample_traces"] else ""),
                                "timestamp": datetime.now(UTC).isoformat(),
                                "coalesced_count": st["folded_count"],
                                "distinct_actors": sorted(st["actors"]),
                                "payload": st["latest_payload"],
                            }
                        )
                        st["last_sent_at"] = ts_mono
                        st["folded_count"] = 0
                        st["actors"] = set()
                        st["sample_traces"] = []
                        self._alert_timestamps.append(ts_mono)

        for qb in queued_batches:
            self._deliver_siem_batch(qb)
        if batch_to_send:
            self._deliver_siem_batch(batch_to_send)
        for qa in queued_alerts:
            self._deliver_human_alert(qa)
        for summary in summaries_to_send:
            self._deliver_human_alert(summary)
        return self.get_stats()

    def _flush_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.wait(timeout=self.flush_interval_sec)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            try:
                self.flush()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Background audit sink flush error: %s", exc)

    def close(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        self.flush()

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "siem_configured": self.configured,
                "alert_configured": self.alert_configured,
                "alert_format": self.alert_format,
                "alert_min_severity": self.alert_min_severity,
                "alert_cooldown_sec": self.alert_cooldown_sec,
                "alert_burst_threshold": self.alert_burst_threshold,
                "alert_max_per_min": self.alert_max_per_min,
                "pending_siem_events": len(self._siem_buffer),
                "dead_letter_count": len(self._dead_letter),
                **self._stats,
            }


@lru_cache
def get_audit_sink() -> WebhookSIEMAuditSink:
    """获取进程级单例双通道审计外发器（默认按环境变量决定是否启动后台微批刷新线程）。"""
    cfg: Settings = get_settings()
    return WebhookSIEMAuditSink(
        webhook_url=cfg.siem_webhook_url,
        webhook_secret=cfg.siem_webhook_secret,
        batch_size=cfg.siem_batch_size,
        flush_interval_sec=cfg.siem_flush_interval_sec,
        alert_webhook_url=cfg.alert_webhook_url,
        alert_format=cfg.alert_webhook_format,
        alert_min_severity=cfg.alert_min_severity,
        alert_cooldown_sec=cfg.alert_cooldown_sec,
        alert_burst_threshold=cfg.alert_burst_threshold,
        alert_max_per_min=cfg.alert_max_per_min,
        start_background_flusher=bool(cfg.siem_webhook_url or cfg.alert_webhook_url),
    )
