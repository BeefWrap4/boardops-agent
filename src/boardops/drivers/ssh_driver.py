"""真实生产 SSH 南向驱动（SSHCommandDriver）：OpenSSH 非交互零 Shell 注入、临时私钥 0600 清理、白名单只读巡检与 HITL 写审批。"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from boardops.drivers.base import (
    DEFAULT_SSH_READONLY_WHITELIST,
    DriverCommandResult,
    DriverHealthResult,
    SessionLeasePool,
    validate_readonly_command,
)

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9._:-]{1,253}$")
_SAFE_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_SERVICE_RE = re.compile(r"^[A-Za-z0-9._@-]{1,80}$")

# 允许经人工 HITL 审批后执行的结构化动作模板（绝不开放任意自由 Shell 字符串）
_APPROVED_SSH_ACTION_TEMPLATES: dict[str, Callable[[dict[str, Any]], str]] = {
    "restart_service": lambda p: _build_safe_service_cmd("systemctl restart", p),
    "reload_service": lambda p: _build_safe_service_cmd("systemctl reload", p),
    "clear_journal_cache": lambda _p: "journalctl --vacuum-time=7d",
    "sync_clock": lambda _p: "chronyc makestep",
}


def _build_safe_service_cmd(prefix: str, params: dict[str, Any]) -> str:
    svc = str(params.get("service") or params.get("target") or "").strip()
    if not svc or not _SAFE_SERVICE_RE.fullmatch(svc) or svc.startswith("-"):
        raise ValueError("无效的服务名参数（仅允许字母/数字/._@- 且不可以 '-' 开头）。")
    return f"{prefix} {svc}"


SubprocessRunnerFn = Callable[[list[str], float], subprocess.CompletedProcess[str]]


def _default_ssh_runner(argv: list[str], timeout_sec: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )


class SSHCommandDriver:
    """面向真实 Linux 服务器、跳板机与嵌入式单板的 SSH 南向驱动。"""

    driver_type = "ssh"

    def __init__(
        self,
        *,
        host: str,
        port: int = 22,
        username: str = "root",
        private_key_pem: str = "",
        readonly_whitelist: list[str] | None = None,
        max_sessions: int = 3,
        timeout_sec: float = 15.0,
        strict_host_key_checking: str = "accept-new",
        runner: SubprocessRunnerFn | None = None,
    ) -> None:
        clean_host = (host or "").strip()
        clean_user = (username or "").strip() or "root"
        if not clean_host or not _SAFE_HOST_RE.fullmatch(clean_host) or clean_host.startswith("-"):
            raise ValueError(f"非法 SSH 主机地址：'{host}'")
        if not _SAFE_USER_RE.fullmatch(clean_user) or clean_user.startswith("-"):
            raise ValueError(f"非法 SSH 用户名：'{username}'")
        if not (1 <= int(port) <= 65535):
            raise ValueError(f"非法 SSH 端口：{port}")

        self.host = clean_host
        self.port = int(port)
        self.username = clean_user
        self._private_key_pem = private_key_pem or ""
        self.readonly_whitelist = list(readonly_whitelist or DEFAULT_SSH_READONLY_WHITELIST)
        self.timeout_sec = max(2.0, min(float(timeout_sec), 120.0))
        self.strict_host_key_checking = (
            strict_host_key_checking if strict_host_key_checking in ("yes", "accept-new") else "accept-new"
        )
        self.lease_pool = SessionLeasePool(
            max_sessions=max_sessions, lease_ttl_sec=self.timeout_sec + 5.0
        )
        self._runner: SubprocessRunnerFn = runner or _default_ssh_runner

    def _run_ssh_command(self, remote_cmd: str, *, owner: str = "agent") -> DriverCommandResult:
        t0 = time.perf_counter()
        target_label = f"{self.username}@{self.host}:{self.port}"
        key_file: Path | None = None
        try:
            with self.lease_pool.acquire(owner):
                argv = [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    f"ConnectTimeout={max(2, int(self.timeout_sec))}",
                    "-o",
                    f"StrictHostKeyChecking={self.strict_host_key_checking}",
                    "-o",
                    "ServerAliveInterval=5",
                    "-o",
                    "ServerAliveCountMax=2",
                    "-p",
                    str(self.port),
                ]
                if self._private_key_pem.strip():
                    fd, tmp_name = tempfile.mkstemp(prefix="boardops_ssh_", suffix=".key")
                    key_file = Path(tmp_name)
                    try:
                        os.chmod(key_file, stat.S_IRUSR | stat.S_IWUSR)
                    except OSError:
                        pass
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        pem = self._private_key_pem.strip() + "\n"
                        fh.write(pem)
                    argv.extend(["-i", str(key_file), "-o", "IdentitiesOnly=yes"])

                argv.extend(["--", f"{self.username}@{self.host}", remote_cmd])
                proc = self._runner(argv, self.timeout_sec)
                latency_ms = (time.perf_counter() - t0) * 1000.0
                return DriverCommandResult(
                    ok=proc.returncode == 0,
                    driver_type=self.driver_type,
                    target=target_label,
                    command=remote_cmd,
                    stdout=(proc.stdout or "")[:16384],
                    stderr=(proc.stderr or "")[:4096],
                    exit_code=int(proc.returncode),
                    latency_ms=latency_ms,
                    error="" if proc.returncode == 0 else (proc.stderr or f"exit={proc.returncode}")[:400],
                )
        except FileNotFoundError:
            return DriverCommandResult(
                ok=False,
                driver_type=self.driver_type,
                target=target_label,
                command=remote_cmd,
                exit_code=127,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error="本机未安装 OpenSSH 客户端 (ssh)，请安装 openssh-client。",
            )
        except subprocess.TimeoutExpired:
            return DriverCommandResult(
                ok=False,
                driver_type=self.driver_type,
                target=target_label,
                command=remote_cmd,
                exit_code=124,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"SSH 命令执行超时（>{self.timeout_sec}s）。",
            )
        finally:
            if key_file is not None:
                try:
                    # 覆写后立即删除临时私钥文件，不留私钥残片
                    key_file.write_bytes(b"\x00" * 64)
                    key_file.unlink(missing_ok=True)
                except OSError:
                    pass

    def health_check(self) -> DriverHealthResult:
        res = self.run_readonly_cmd("uname -a", owner="health_probe")
        return DriverHealthResult(
            ok=res.ok,
            driver_type=self.driver_type,
            target=res.target,
            latency_ms=res.latency_ms,
            message=res.stdout.strip()[:200] if res.ok else "",
            error=res.error,
            details={"session_pool": self.lease_pool.snapshot()},
        )

    def query_status(self, target: str | None = None) -> dict[str, Any]:
        _ = target
        res = self.run_readonly_cmd("uptime", owner="status_query")
        return {
            "ok": res.ok,
            "driver_type": self.driver_type,
            "target": res.target,
            "uptime": res.stdout.strip(),
            "error": res.error,
            "session_pool": self.lease_pool.snapshot(),
        }

    def run_readonly_cmd(
        self, command: str, target: str | None = None, *, owner: str = "agent"
    ) -> DriverCommandResult:
        _ = target
        tokens = validate_readonly_command(command, self.readonly_whitelist)
        normalized = " ".join(tokens)
        return self._run_ssh_command(normalized, owner=owner)

    def execute_approved_action(
        self,
        action: str,
        params: dict[str, Any],
        *,
        approver: str,
        comment: str = "",
    ) -> DriverCommandResult:
        clean_approver = (approver or "").strip()
        if not clean_approver:
            raise PermissionError("安全红线拦截：SSH 写操作必须携带经审批的 approver 身份。")
        clean_action = (action or "").strip().lower()
        builder = _APPROVED_SSH_ACTION_TEMPLATES.get(clean_action)
        if builder is None:
            allowed = ", ".join(sorted(_APPROVED_SSH_ACTION_TEMPLATES))
            raise ValueError(
                f"未授权的 SSH 写动作 '{action}'，仅允许预审结构化动作：{allowed}。"
            )
        remote_cmd = builder(params or {})
        res = self._run_ssh_command(remote_cmd, owner=f"approved:{clean_approver}")
        res.metadata.update(
            {
                "action": clean_action,
                "approver": clean_approver,
                "comment": (comment or "")[:200],
            }
        )
        return res
