"""南向连接注册表（SouthboundDriverRegistry）：AES-GCM 信封加密凭据、驱动工厂与连通性探测。"""

from __future__ import annotations

import uuid
from typing import Any

from boardops.auth.crypto import decrypt_secret_json, encrypt_secret_json
from boardops.config import Settings, get_settings
from boardops.drivers.base import (
    DEFAULT_HTTP_READONLY_PATHS,
    DEFAULT_SSH_READONLY_WHITELIST,
    DriverHealthResult,
    SouthboundDriver,
)
from boardops.drivers.http_driver import HTTPWebhookDriver
from boardops.drivers.sim_driver import SimulatedLabDriver
from boardops.drivers.ssh_driver import SSHCommandDriver


def southbound_secret_aad(tenant_id: str, connection_id: str) -> str:
    return f"southbound_conn:{tenant_id}:{connection_id}"


def mask_secret_preview(secret: str) -> str:
    clean = (secret or "").strip()
    if not clean:
        return ""
    if "BEGIN" in clean and "PRIVATE KEY" in clean:
        return "PEM••••KEY"
    if len(clean) <= 8:
        return "••••"
    return f"{clean[:4]}••••{clean[-4:]}"


class SouthboundDriverRegistry:
    """管理租户/项目级真实南向设备连接（SSH / HTTP Webhook / 可选沙箱），密文存储凭据并动态构建驱动实例。"""

    def __init__(self, store: Any, settings: Settings | None = None) -> None:
        self.store = store
        self.settings = settings or get_settings()

    def _enc_key(self) -> str:
        return self.settings.secret_encryption_key

    def create_connection(
        self,
        *,
        tenant_id: str,
        project_id: str,
        name: str,
        driver_type: str,
        host: str = "",
        port: int = 22,
        username: str = "",
        auth_kind: str = "private_key",
        secret_plaintext: str = "",
        readonly_whitelist: list[str] | None = None,
        max_sessions: int = 3,
        timeout_sec: float = 15.0,
        created_by: str = "",
    ) -> dict[str, Any]:
        dtype = (driver_type or "ssh").strip().lower()
        if dtype not in ("ssh", "http_webhook", "simulated_lab"):
            raise ValueError(f"不支持的南向驱动类型 '{driver_type}'，仅支持 ssh / http_webhook / simulated_lab。")

        if dtype == "ssh":
            eff_wl = (
                [w.strip() for w in readonly_whitelist if w.strip()]
                if readonly_whitelist
                else list(DEFAULT_SSH_READONLY_WHITELIST)
            )
            # 先实例化一次进行严格主机名/用户名/端口校验
            SSHCommandDriver(
                host=host,
                port=port,
                username=username or "root",
                readonly_whitelist=eff_wl,
                max_sessions=max_sessions,
                timeout_sec=timeout_sec,
            )
        elif dtype == "http_webhook":
            eff_wl = (
                [w.strip() for w in readonly_whitelist if w.strip()]
                if readonly_whitelist
                else list(DEFAULT_HTTP_READONLY_PATHS)
            )
            HTTPWebhookDriver(
                base_url=host,
                readonly_paths=eff_wl,
                max_sessions=max_sessions,
                timeout_sec=timeout_sec,
            )
        else:
            eff_wl = ["DSP TOPO", "DSP MODSTAT", "DSP OPTLINK", "DSP DBGINFO", "DSP SESSIONS"]

        conn_id = f"conn_{uuid.uuid4().hex[:10]}"
        enc_secret = ""
        masked = ""
        if secret_plaintext.strip():
            enc_secret = encrypt_secret_json(
                {"secret": secret_plaintext.strip()},
                self._enc_key(),
                aad=southbound_secret_aad(tenant_id, conn_id),
            )
            masked = mask_secret_preview(secret_plaintext)

        return self.store.upsert_southbound_connection(
            connection_id=conn_id,
            tenant_id=tenant_id,
            project_id=project_id,
            name=name.strip(),
            driver_type=dtype,
            host=host.strip(),
            port=int(port),
            username=username.strip(),
            auth_kind=auth_kind.strip() or "private_key",
            secret_encrypted=enc_secret,
            secret_masked=masked,
            readonly_whitelist=eff_wl,
            max_sessions=max_sessions,
            timeout_sec=timeout_sec,
            enabled=True,
            created_by=created_by,
        )

    def build_driver(
        self,
        connection_id: str,
        *,
        tenant_id: str,
        allow_private_http: bool = False,
        ssh_runner: Any | None = None,
    ) -> tuple[dict[str, Any], SouthboundDriver]:
        rec = self.store.get_southbound_connection(
            connection_id, tenant_id=tenant_id, include_secret=True
        )
        if rec is None:
            raise KeyError(f"南向连接 '{connection_id}' 不存在。")
        if not rec.get("enabled", True):
            raise PermissionError(f"南向连接 '{connection_id}' 已被停用。")

        secret_plain = ""
        enc = str(rec.get("secret_encrypted") or "").strip()
        if enc:
            dec = decrypt_secret_json(
                enc,
                self._enc_key(),
                aad=southbound_secret_aad(tenant_id, connection_id),
            )
            secret_plain = str(dec.get("secret") or "")

        dtype = str(rec.get("driver_type") or "ssh")
        if dtype == "ssh":
            driver: SouthboundDriver = SSHCommandDriver(
                host=str(rec.get("host") or ""),
                port=int(rec.get("port") or 22),
                username=str(rec.get("username") or "root"),
                private_key_pem=secret_plain if rec.get("auth_kind") == "private_key" else "",
                readonly_whitelist=list(rec.get("readonly_whitelist") or []),
                max_sessions=int(rec.get("max_sessions") or 3),
                timeout_sec=float(rec.get("timeout_sec") or 15.0),
                runner=ssh_runner,
            )
        elif dtype == "http_webhook":
            driver = HTTPWebhookDriver(
                base_url=str(rec.get("host") or ""),
                bearer_token=secret_plain,
                readonly_paths=list(rec.get("readonly_whitelist") or []),
                max_sessions=int(rec.get("max_sessions") or 4),
                timeout_sec=float(rec.get("timeout_sec") or 12.0),
                allow_private=allow_private_http,
            )
        elif dtype == "simulated_lab":
            driver = SimulatedLabDriver(site_label=str(rec.get("name") or "SIM-LAB"))
        else:
            raise ValueError(f"未知的南向驱动类型：{dtype}")

        safe_rec = {k: v for k, v in rec.items() if k != "secret_encrypted"}
        return safe_rec, driver

    def test_connection(
        self,
        connection_id: str,
        *,
        tenant_id: str,
        allow_private_http: bool = False,
        ssh_runner: Any | None = None,
    ) -> dict[str, Any]:
        _rec, driver = self.build_driver(
            connection_id,
            tenant_id=tenant_id,
            allow_private_http=allow_private_http,
            ssh_runner=ssh_runner,
        )
        health: DriverHealthResult = driver.health_check()
        updated = self.store.update_southbound_connection_health(
            connection_id,
            tenant_id=tenant_id,
            status="ok" if health.ok else "error",
            latency_ms=health.latency_ms,
            error=health.error,
        )
        return {**health.to_dict(), "connection": updated}
