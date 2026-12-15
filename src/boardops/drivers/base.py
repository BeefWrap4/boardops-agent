"""南向驱动抽象协议（SouthboundDriver）、并发会话短租约槽位池与只读命令白名单安全护栏。"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

DEFAULT_SSH_READONLY_WHITELIST: tuple[str, ...] = (
    "uname",
    "uptime",
    "hostname",
    "df -h",
    "free -m",
    "cat /proc/meminfo",
    "cat /proc/loadavg",
    "cat /proc/uptime",
    "ip addr",
    "ip route",
    "ss -tuln",
    "systemctl status",
    "journalctl -n",
    "dmesg",
    "ethtool",
    "lsmod",
)

DEFAULT_HTTP_READONLY_PATHS: tuple[str, ...] = (
    "/health",
    "/status",
    "/metrics",
    "/api/v1/status",
    "/api/v1/alarms",
    "/api/v1/topology",
)

# 严格拦截任何 Shell 元字符与换行注入（绝不经由 bash -c 拼接执行）
_SHELL_META_RE = re.compile(r"[;&|`$><\r\n\x00\\]")
_SAFE_ARG_TOKEN_RE = re.compile(r"^[A-Za-z0-9_./:@=+,%-]+$")


@dataclass(slots=True)
class DriverHealthResult:
    ok: bool
    driver_type: str
    target: str
    latency_ms: float
    message: str = ""
    error: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "driver_type": self.driver_type,
            "target": self.target,
            "latency_ms": round(self.latency_ms, 2),
            "message": self.message,
            "error": self.error,
            "details": self.details,
        }


@dataclass(slots=True)
class DriverCommandResult:
    ok: bool
    driver_type: str
    target: str
    command: str
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    latency_ms: float = 0.0
    error: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "driver_type": self.driver_type,
            "target": self.target,
            "command": self.command,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "exit_code": self.exit_code,
            "latency_ms": round(self.latency_ms, 2),
            "error": self.error,
            "metadata": self.metadata,
        }


class SessionLeasePool:
    """线程安全有界并发会话短租约池（防多人/多并发 Agent 占满跳板机或设备管理面槽位）。"""

    def __init__(self, *, max_sessions: int = 3, lease_ttl_sec: float = 30.0) -> None:
        self.max_sessions = max(1, min(int(max_sessions), 20))
        self.lease_ttl_sec = max(2.0, float(lease_ttl_sec))
        self._lock = threading.Lock()
        self._active: dict[str, tuple[str, float]] = {}

    def _evict_expired_locked(self, now: float) -> None:
        expired = [k for k, (_, exp) in self._active.items() if exp <= now]
        for k in expired:
            self._active.pop(k, None)

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now)
            return {
                "active_count": len(self._active),
                "max_sessions": self.max_sessions,
                "owners": [owner for owner, _ in self._active.values()],
            }

    @contextmanager
    def acquire(self, owner: str) -> Iterator[str]:
        now = time.monotonic()
        lease_id = f"lease_{int(now * 1000)}_{id(threading.current_thread())}"
        with self._lock:
            self._evict_expired_locked(now)
            if len(self._active) >= self.max_sessions:
                raise RuntimeError(
                    f"南向连接并发会话槽位已满（{len(self._active)}/{self.max_sessions}），"
                    "请稍后重试以防挤占设备管理面连接。"
                )
            self._active[lease_id] = (owner or "agent", now + self.lease_ttl_sec)
        try:
            yield lease_id
        finally:
            with self._lock:
                self._active.pop(lease_id, None)


def validate_readonly_command(command: str, whitelist: list[str] | tuple[str, ...]) -> list[str]:
    """严格校验只读运维命令：阻断 Shell 元字符、路径穿越与非白名单前缀，返回规范化 token 列表。"""
    clean = (command or "").strip()
    if not clean:
        raise ValueError("只读命令不能为空。")
    if len(clean) > 256:
        raise ValueError("只读命令长度超出 256 字符安全上限。")
    if _SHELL_META_RE.search(clean):
        raise ValueError("安全拦截：只读命令包含禁止的 Shell 元字符（; | & ` $ > < \\ 或换行）。")
    if ".." in clean:
        raise ValueError("安全拦截：只读命令禁止包含路径穿越段 '..'。")

    tokens = clean.split()
    if not tokens:
        raise ValueError("只读命令不能为空。")
    for tok in tokens:
        if not _SAFE_ARG_TOKEN_RE.fullmatch(tok):
            raise ValueError(f"安全拦截：命令参数 '{tok}' 包含非法字符。")

    eff_whitelist = [w.strip() for w in whitelist if w.strip()] or list(DEFAULT_SSH_READONLY_WHITELIST)
    matched = False
    for allowed in eff_whitelist:
        allowed_toks = allowed.split()
        if len(tokens) >= len(allowed_toks) and tokens[: len(allowed_toks)] == allowed_toks:
            matched = True
            break
    if not matched:
        raise ValueError(
            f"安全拦截：命令 '{clean}' 不在当前连接的只读白名单中（允许前缀：{', '.join(eff_whitelist[:8])}）。"
        )
    return tokens


@runtime_checkable
class SouthboundDriver(Protocol):
    """统一南向设备/服务器驱动端口协议（SSH / HTTP Webhook / SimulatedLab）。"""

    driver_type: str

    def health_check(self) -> DriverHealthResult: ...

    def query_status(self, target: str | None = None) -> dict[str, Any]: ...

    def run_readonly_cmd(
        self, command: str, target: str | None = None, *, owner: str = "agent"
    ) -> DriverCommandResult: ...

    def execute_approved_action(
        self,
        action: str,
        params: dict[str, Any],
        *,
        approver: str,
        comment: str = "",
    ) -> DriverCommandResult: ...
