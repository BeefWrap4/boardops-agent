"""站级 OAM / WebLMT 维护网关仿真与主备区（Active/Standby Bank）受控换包回滚引擎。

完全脱敏建模无线基站经典三级硬件拓扑（BBU -> HUB -> RRU）与一线维护痛点：
1. 站级控制面并发会话上限池（max_sessions=3）+ 短租约自动回收，避免占坑导致全组无法登录；
2. 白名单只读 MML / CLI 调测命令与自定义回显查询（沉淀测试/硬件日常“查询脚本杂活”）；
3. 双来源固件版本包校验（内网制品库白名单 SSRF 防护 + 开发者本地自打包 SHA-256 校验与生产阻断）；
4. 主备区防变砖升级状态机：严禁覆盖 Active 主区 -> 只刷 Standby 备区 -> 切区启动健康自检 -> 失败自动回滚。
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
FIRMWARE_CATALOG_PATH = _PROJECT_ROOT / "data" / "oam" / "firmware_catalog.json"

_VERSION_RE = re.compile(r"^V\d+\.\d+\.\d+(?:-[A-Za-z0-9_.-]+)?$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_WHITELISTED_READ_COMMANDS = frozenset(
    {"DSP TOPO", "DSP MODSTAT", "DSP OPTLINK", "DSP DBGINFO", "DSP SESSIONS"}
)


def _default_station_state() -> dict[str, dict[str, Any]]:
    """构造脱敏三级基站（BBU-01 -> HUB-01/02 -> RRU-01/02/03）初始运行态与主备区状态。"""
    return {
        "BBU-01": {
            "module_id": "BBU-01",
            "module_type": "BBU",
            "parent": None,
            "children": ["HUB-01", "HUB-02"],
            "status": "ONLINE",
            "cpu_pct": 22.4,
            "mem_pct": 41.0,
            "temp_c": 46.5,
            "active_bank": "A",
            "banks": {
                "A": {"version": "V2.4.1", "state": "ACTIVE_HEALTHY", "boot_count": 12},
                "B": {"version": "V2.3.1", "state": "STANDBY_READY", "boot_count": 4},
            },
            "optical_links": [
                {
                    "port": "CPRI0",
                    "peer": "HUB-01",
                    "rx_power_dbm": -6.2,
                    "tx_power_dbm": -2.1,
                    "link_state": "UP",
                },
                {
                    "port": "CPRI1",
                    "peer": "HUB-02",
                    "rx_power_dbm": -5.8,
                    "tx_power_dbm": -2.0,
                    "link_state": "UP",
                },
            ],
            "debug_telemetry": {
                "watchdog_margin_ms": 14800,
                "active_lmt_limit": 3,
                "sync_source": "GNSS_1PPS_LOCKED",
            },
            "upgrade_history": [],
        },
        "HUB-01": {
            "module_id": "HUB-01",
            "module_type": "HUB",
            "parent": "BBU-01",
            "children": ["RRU-01", "RRU-02"],
            "status": "DEGRADED",
            "cpu_pct": 31.2,
            "mem_pct": 46.5,
            "temp_c": 51.0,
            "active_bank": "A",
            "banks": {
                "A": {"version": "V2.4.0", "state": "ACTIVE_HEALTHY", "boot_count": 5},
                "B": {"version": "V2.3.1", "state": "STANDBY_READY", "boot_count": 9},
            },
            "optical_links": [
                {
                    "port": "UPLINK0",
                    "peer": "BBU-01",
                    "rx_power_dbm": -6.0,
                    "tx_power_dbm": -2.2,
                    "link_state": "UP",
                },
                {
                    "port": "OPT1",
                    "peer": "RRU-01",
                    "rx_power_dbm": -13.1,
                    "tx_power_dbm": -2.5,
                    "link_state": "FLAPPING",
                },
                {
                    "port": "OPT2",
                    "peer": "RRU-02",
                    "rx_power_dbm": -7.4,
                    "tx_power_dbm": -2.3,
                    "link_state": "UP",
                },
            ],
            "debug_telemetry": {
                "cpri_elastic_buf_underflow_cnt": 17,
                "opt1_rx_warn_threshold_dbm": -12.5,
                "known_issue_hint": "V2.4.0 弱光门限偏紧（ISS-2026-0109）",
            },
            "upgrade_history": [],
        },
        "HUB-02": {
            "module_id": "HUB-02",
            "module_type": "HUB",
            "parent": "BBU-01",
            "children": ["RRU-03"],
            "status": "ONLINE",
            "cpu_pct": 18.0,
            "mem_pct": 38.2,
            "temp_c": 44.0,
            "active_bank": "A",
            "banks": {
                "A": {"version": "V2.4.1", "state": "ACTIVE_HEALTHY", "boot_count": 7},
                "B": {"version": "V2.4.0", "state": "STANDBY_READY", "boot_count": 3},
            },
            "optical_links": [
                {
                    "port": "UPLINK0",
                    "peer": "BBU-01",
                    "rx_power_dbm": -5.9,
                    "tx_power_dbm": -2.1,
                    "link_state": "UP",
                },
                {
                    "port": "OPT1",
                    "peer": "RRU-03",
                    "rx_power_dbm": -6.8,
                    "tx_power_dbm": -2.2,
                    "link_state": "UP",
                },
            ],
            "debug_telemetry": {"cpri_elastic_buf_underflow_cnt": 0},
            "upgrade_history": [],
        },
        "RRU-01": {
            "module_id": "RRU-01",
            "module_type": "RRU",
            "parent": "HUB-01",
            "children": [],
            "status": "DEGRADED",
            "cpu_pct": 25.0,
            "mem_pct": 48.0,
            "temp_c": 54.2,
            "active_bank": "A",
            "banks": {
                "A": {"version": "V2.4.0", "state": "ACTIVE_HEALTHY", "boot_count": 6},
                "B": {"version": "V2.3.1", "state": "STANDBY_READY", "boot_count": 11},
            },
            "optical_links": [
                {
                    "port": "UPLINK0",
                    "peer": "HUB-01",
                    "rx_power_dbm": -12.9,
                    "tx_power_dbm": -2.6,
                    "link_state": "FLAPPING",
                },
            ],
            "debug_telemetry": {
                "pll_device": "PLL_LMK04828",
                "reg_0x182": "0x05",
                "clk_mode": "HOLDOVER",
            },
            "upgrade_history": [],
        },
        "RRU-02": {
            "module_id": "RRU-02",
            "module_type": "RRU",
            "parent": "HUB-01",
            "children": [],
            "status": "WARNING",
            "cpu_pct": 29.4,
            "mem_pct": 81.2,
            "temp_c": 63.8,
            "active_bank": "A",
            "banks": {
                "A": {"version": "V2.3.1", "state": "ACTIVE_HEALTHY", "boot_count": 14},
                "B": {"version": "V2.3.0", "state": "STANDBY_READY", "boot_count": 5},
            },
            "optical_links": [
                {
                    "port": "UPLINK0",
                    "peer": "HUB-01",
                    "rx_power_dbm": -7.2,
                    "tx_power_dbm": -2.2,
                    "link_state": "UP",
                },
            ],
            "debug_telemetry": {
                "rf_telemetry_daemon_rss_mb": 71.2,
                "mem_pool_free_blocks": 19,
                "last_reset_reason": "WATCHDOG_TIMEOUT",
            },
            "upgrade_history": [],
        },
        "RRU-03": {
            "module_id": "RRU-03",
            "module_type": "RRU",
            "parent": "HUB-02",
            "children": [],
            "status": "ONLINE",
            "cpu_pct": 16.5,
            "mem_pct": 39.0,
            "temp_c": 47.0,
            "active_bank": "A",
            "banks": {
                "A": {"version": "V2.4.1", "state": "ACTIVE_HEALTHY", "boot_count": 8},
                "B": {"version": "V2.4.0", "state": "STANDBY_READY", "boot_count": 2},
            },
            "optical_links": [
                {
                    "port": "UPLINK0",
                    "peer": "HUB-02",
                    "rx_power_dbm": -6.7,
                    "tx_power_dbm": -2.1,
                    "link_state": "UP",
                },
            ],
            "debug_telemetry": {
                "rf_telemetry_daemon_rss_mb": 47.8,
                "last_reset_reason": "POWER_ON",
            },
            "upgrade_history": [],
        },
    }


class SessionPoolExhaustedError(RuntimeError):
    """站级维护终端并发会话槽位已满。"""


class StationOAMGateway:
    """线程安全的站级 OAM / WebLMT 仿真维护网关。"""

    def __init__(self, *, max_sessions: int = 3, catalog_path: Path | None = None) -> None:
        self.max_sessions = max(1, int(max_sessions))
        self._catalog_path = catalog_path or FIRMWARE_CATALOG_PATH
        self._lock = threading.RLock()
        self._modules: dict[str, dict[str, Any]] = _default_station_state()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._catalog: dict[str, Any] = self._load_catalog()

    def reset(self) -> None:
        """重置仿真站态与会话池（用于单元测试隔离）。"""
        with self._lock:
            self._modules = _default_station_state()
            self._sessions.clear()

    def _load_catalog(self) -> dict[str, Any]:
        if self._catalog_path.exists():
            return json.loads(self._catalog_path.read_text(encoding="utf-8"))
        return {
            "portal_allowlist_hosts": ["artifacts.intranet.local", "releases.oam.internal"],
            "packages": [],
        }

    def _reap_expired_sessions_locked(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, s in self._sessions.items() if now >= float(s["expires_at"])]
        for sid in expired:
            self._sessions.pop(sid, None)

    def acquire_session_lease(
        self,
        *,
        owner: str,
        purpose: str,
        ttl_sec: float = 15.0,
        exclusive: bool = False,
    ) -> dict[str, Any]:
        """申请站级 WebLMT 维护会话短租约，超上限立即拒绝并返回占用清单。"""
        with self._lock:
            self._reap_expired_sessions_locked()
            if exclusive and self._sessions:
                raise SessionPoolExhaustedError(
                    f"独占维护会话申请失败：当前仍有 {len(self._sessions)} 个活跃会话占用控制面。"
                )
            if any(bool(s.get("exclusive")) for s in self._sessions.values()):
                raise SessionPoolExhaustedError("控制面正被独占升级维护会话锁定，请稍后重试。")
            if len(self._sessions) >= self.max_sessions:
                occupants = [f"{s['owner']}({s['purpose']})" for s in self._sessions.values()]
                raise SessionPoolExhaustedError(
                    f"WebLMT 并发维护会话已达上限 ({len(self._sessions)}/{self.max_sessions})，当前占用：{', '.join(occupants)}"
                )
            sid = f"oam_sess_{uuid.uuid4().hex[:8]}"
            lease = {
                "session_id": sid,
                "owner": owner,
                "purpose": purpose,
                "exclusive": exclusive,
                "acquired_at": datetime.now(UTC).isoformat(),
                "expires_at": time.monotonic() + max(0.5, float(ttl_sec)),
            }
            self._sessions[sid] = lease
            return dict(lease)

    def release_session_lease(self, session_id: str) -> bool:
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def get_session_pool_status(self) -> dict[str, Any]:
        with self._lock:
            self._reap_expired_sessions_locked()
            return {
                "active_count": len(self._sessions),
                "max_sessions": self.max_sessions,
                "available_slots": max(0, self.max_sessions - len(self._sessions)),
                "sessions": [
                    {
                        "session_id": s["session_id"],
                        "owner": s["owner"],
                        "purpose": s["purpose"],
                        "exclusive": s["exclusive"],
                        "acquired_at": s["acquired_at"],
                    }
                    for s in self._sessions.values()
                ],
            }

    @contextmanager
    def session_scope(
        self, *, owner: str, purpose: str, ttl_sec: float = 15.0, exclusive: bool = False
    ):
        lease = self.acquire_session_lease(
            owner=owner, purpose=purpose, ttl_sec=ttl_sec, exclusive=exclusive
        )
        try:
            yield lease
        finally:
            self.release_session_lease(lease["session_id"])

    def query_station_oam(
        self,
        command: str = "DSP TOPO",
        *,
        module_id: str | None = None,
        owner: str = "oam_agent",
    ) -> dict[str, Any]:
        """执行白名单只读 MML / CLI 维护查询命令（自动申请并在 finally 归还并发会话租约）。"""
        cmd_norm = " ".join(str(command or "DSP TOPO").strip().upper().split())
        if cmd_norm not in _WHITELISTED_READ_COMMANDS:
            return {
                "ok": False,
                "error": f"命令 '{cmd_norm}' 不在只读维护命令白名单中，已拦截。允许命令：{sorted(_WHITELISTED_READ_COMMANDS)}",
            }
        try:
            with self.session_scope(owner=owner, purpose=cmd_norm, ttl_sec=10.0) as lease:
                with self._lock:
                    target_mod = str(module_id or "").strip().upper()
                    if target_mod and target_mod not in self._modules:
                        return {
                            "ok": False,
                            "error": f"未知网元模块：{target_mod}",
                            "available_modules": sorted(self._modules.keys()),
                        }
                    if cmd_norm == "DSP SESSIONS":
                        data: Any = self.get_session_pool_status()
                    elif cmd_norm == "DSP TOPO":
                        data = {
                            "site_id": "SITE-CD-LAB-01",
                            "topology": [
                                {
                                    "module_id": m["module_id"],
                                    "module_type": m["module_type"],
                                    "parent": m["parent"],
                                    "children": list(m["children"]),
                                    "status": m["status"],
                                    "active_version": m["banks"][m["active_bank"]]["version"],
                                }
                                for m in self._modules.values()
                            ],
                        }
                    elif cmd_norm == "DSP MODSTAT":
                        mods = (
                            [self._modules[target_mod]]
                            if target_mod
                            else list(self._modules.values())
                        )
                        data = [
                            {
                                "module_id": m["module_id"],
                                "module_type": m["module_type"],
                                "status": m["status"],
                                "cpu_pct": m["cpu_pct"],
                                "mem_pct": m["mem_pct"],
                                "temp_c": m["temp_c"],
                                "active_bank": m["active_bank"],
                                "active_version": m["banks"][m["active_bank"]]["version"],
                            }
                            for m in mods
                        ]
                    elif cmd_norm == "DSP OPTLINK":
                        mods = (
                            [self._modules[target_mod]]
                            if target_mod
                            else list(self._modules.values())
                        )
                        data = [
                            {
                                "module_id": m["module_id"],
                                "optical_links": copy.deepcopy(m["optical_links"]),
                            }
                            for m in mods
                        ]
                    else:  # DSP DBGINFO（标准化测试/硬件调试回显查询）
                        mods = (
                            [self._modules[target_mod]]
                            if target_mod
                            else list(self._modules.values())
                        )
                        data = [
                            {
                                "module_id": m["module_id"],
                                "active_version": m["banks"][m["active_bank"]]["version"],
                                "debug_telemetry": copy.deepcopy(m["debug_telemetry"]),
                            }
                            for m in mods
                        ]
                return {
                    "ok": True,
                    "command": cmd_norm,
                    "module_id": target_mod or "ALL",
                    "session_lease_id": lease["session_id"],
                    "session_released": True,
                    "data": data,
                }
        except SessionPoolExhaustedError as exc:
            return {"ok": False, "error": str(exc), "session_pool": self.get_session_pool_status()}

    def inspect_module_banks(self, module_id: str, *, owner: str = "oam_agent") -> dict[str, Any]:
        """查询目标模块 Active 主区与 Standby 备区固件状态。"""
        mod_key = str(module_id or "").strip().upper()
        try:
            with (
                self.session_scope(
                    owner=owner, purpose=f"INSPECT_BANKS:{mod_key}", ttl_sec=10.0
                ) as lease,
                self._lock,
            ):
                mod = self._modules.get(mod_key)
                if not mod:
                    return {
                        "ok": False,
                        "error": f"未知网元模块：{mod_key}",
                        "available_modules": sorted(self._modules.keys()),
                    }
                active_bank = mod["active_bank"]
                standby_bank = "B" if active_bank == "A" else "A"
                return {
                    "ok": True,
                    "module_id": mod_key,
                    "module_type": mod["module_type"],
                    "status": mod["status"],
                    "active_bank": active_bank,
                    "standby_bank": standby_bank,
                    "banks": copy.deepcopy(mod["banks"]),
                    "upgrade_history": copy.deepcopy(mod["upgrade_history"][-5:]),
                    "session_lease_id": lease["session_id"],
                    "session_released": True,
                }
        except SessionPoolExhaustedError as exc:
            return {"ok": False, "error": str(exc), "session_pool": self.get_session_pool_status()}

    def verify_firmware_package(
        self,
        *,
        module_id: str,
        source_type: str = "artifact_portal",
        package_id: str | None = None,
        portal_url: str | None = None,
        version: str | None = None,
        sha256: str | None = None,
        filename: str | None = None,
    ) -> dict[str, Any]:
        """校验待更换版本包（支持内网制品库白名单拉取与开发者本地自打包两种来源）。"""
        mod_key = str(module_id or "").strip().upper()
        with self._lock:
            mod = self._modules.get(mod_key)
            if not mod:
                return {
                    "ok": False,
                    "verified": False,
                    "error": f"未知目标模块：{mod_key}",
                    "available_modules": sorted(self._modules),
                }
            expected_type = str(mod["module_type"])
            allow_hosts = {
                str(h).lower() for h in (self._catalog.get("portal_allowlist_hosts") or [])
            }
            packages = list(self._catalog.get("packages") or [])

        src = str(source_type or "artifact_portal").strip().lower()
        if src == "artifact_portal":
            if portal_url:
                parsed = urlparse(portal_url.strip())
                host = (parsed.hostname or "").lower()
                if parsed.scheme not in ("https", "http") or host not in allow_hosts:
                    # 严格本地白名单拦截，严禁对非白名单外域触发同步 DNS 解析造成带外探测或阻塞
                    return {
                        "ok": False,
                        "verified": False,
                        "blocked_reason": "PORTAL_URL_NOT_IN_ALLOWLIST",
                        "error": (
                            f"制品库 URL '{portal_url}' 不在企业白名单域名 {sorted(allow_hosts)} 中，已阻断拉取。"
                        ),
                    }
            matched = None
            if package_id:
                matched = next(
                    (p for p in packages if p.get("package_id") == package_id.strip()), None
                )
            elif portal_url:
                matched = next(
                    (p for p in packages if p.get("portal_url") == portal_url.strip()), None
                )
            elif version:
                matched = next(
                    (
                        p
                        for p in packages
                        if p.get("version") == version.strip()
                        and p.get("module_type") == expected_type
                    ),
                    None,
                )
            if matched is not None:
                if portal_url and matched.get("portal_url") != portal_url.strip():
                    return {
                        "ok": False,
                        "verified": False,
                        "blocked_reason": "PACKAGE_SELECTOR_MISMATCH",
                        "error": f"制品参数冲突：package_id='{matched['package_id']}' 与 portal_url='{portal_url}' 不一致。",
                    }
                if version and matched.get("version") != version.strip():
                    return {
                        "ok": False,
                        "verified": False,
                        "blocked_reason": "PACKAGE_SELECTOR_MISMATCH",
                        "error": f"制品参数冲突：package_id='{matched['package_id']}' 版本为 {matched['version']}，与请求的 version='{version}' 不一致。",
                    }
            if matched is None:
                return {
                    "ok": False,
                    "verified": False,
                    "error": f"内网制品库中未找到匹配 {mod_key}({expected_type}) 的版本包",
                    "available_packages": [
                        {
                            "package_id": p["package_id"],
                            "module_type": p["module_type"],
                            "version": p["version"],
                        }
                        for p in packages
                    ],
                }
            if matched["module_type"] != expected_type:
                return {
                    "ok": False,
                    "verified": False,
                    "blocked_reason": "MODULE_TYPE_MISMATCH",
                    "error": f"固件型号不兼容：版本包 '{matched['package_id']}' 适用于 {matched['module_type']}，目标模块 {mod_key} 为 {expected_type}。",
                }
            if sha256 and sha256.strip().lower() != str(matched["sha256"]).lower():
                return {
                    "ok": False,
                    "verified": False,
                    "blocked_reason": "SHA256_MISMATCH",
                    "error": "SHA-256 哈希校验失败：固件包疑似损坏或被篡改。",
                }
            return {
                "ok": True,
                "verified": True,
                "origin": "artifact_portal",
                "signed": True,
                "allowed_environments": ["lab", "staging", "production"],
                "target_module": mod_key,
                "module_type": expected_type,
                "package": dict(matched),
            }

        if src == "developer_bundle":
            ver = str(version or "").strip()
            digest = str(sha256 or "").strip().lower()
            fname = str(filename or "").strip()
            if not ver or not _VERSION_RE.match(ver):
                return {
                    "ok": False,
                    "verified": False,
                    "error": f"开发者自打包版本号格式非法（需类似 V2.4.1-dev1）：{ver}",
                }
            if not _SHA256_RE.match(digest):
                return {
                    "ok": False,
                    "verified": False,
                    "error": "开发者自打包必须提供合法 64 位 SHA-256 校验和。",
                }
            if not fname or ".." in fname or "/" in fname or "\\" in fname:
                return {"ok": False, "verified": False, "error": f"非法自打包文件名：{fname}"}
            if not fname.lower().startswith(expected_type.lower()):
                return {
                    "ok": False,
                    "verified": False,
                    "blocked_reason": "MODULE_TYPE_MISMATCH",
                    "error": f"自打包文件名 '{fname}' 与目标模块型号 {expected_type} 前缀不匹配，防止错刷固件。",
                }
            return {
                "ok": True,
                "verified": True,
                "origin": "dev_unverified",
                "signed": False,
                "allowed_environments": ["lab", "staging"],
                "target_module": mod_key,
                "module_type": expected_type,
                "warning": "该版本包属于开发者未签名自打包，安全策略严格限制仅可用于 lab/staging 测试台架，禁止流入 production 生产环境。",
                "package": {
                    "package_id": f"dev_{mod_key.lower()}_{ver}",
                    "module_type": expected_type,
                    "version": ver,
                    "filename": fname,
                    "origin": "dev_unverified",
                    "sha256": digest,
                    "signed": False,
                    "self_check_outcome": "FAIL_WATCHDOG_STALL"
                    if "faulty" in ver.lower()
                    else "PASS",
                },
            }

        return {
            "ok": False,
            "verified": False,
            "error": f"不支持的版本包来源类型：{src}（仅支持 artifact_portal / developer_bundle）",
        }

    def execute_standby_upgrade_and_switch(
        self,
        *,
        module_id: str,
        target_bank: str = "standby",
        target_env: str = "lab",
        source_type: str = "artifact_portal",
        package_id: str | None = None,
        portal_url: str | None = None,
        version: str | None = None,
        sha256: str | None = None,
        filename: str | None = None,
        approver: str = "oncall_admin",
    ) -> dict[str, Any]:
        """执行防变砖主备区换包状态机：校验 -> 禁写主区 -> 独占会话刷备区 -> 切区自检 -> 失败自动回滚。"""
        mod_key = str(module_id or "").strip().upper()
        env_norm = str(target_env or "lab").strip().lower()
        req_bank = str(target_bank or "standby").strip().lower()

        with self._lock:
            mod = self._modules.get(mod_key)
            if not mod:
                return {"ok": False, "executed": False, "error": f"未知网元模块：{mod_key}"}
            cur_active = str(mod["active_bank"])
            cur_standby = "B" if cur_active == "A" else "A"

        # 防变砖硬红线 1：严禁覆盖当前 Active 主区
        if req_bank == "active" or req_bank.upper() == cur_active:
            return {
                "ok": False,
                "executed": False,
                "blocked_reason": "ACTIVE_BANK_WRITE_FORBIDDEN",
                "error": f"安全红线拦截：严禁直接覆盖 {mod_key} 当前正在运行的 Active 主区（Bank {cur_active}），必须刷写 Standby 备区（Bank {cur_standby}）！",
            }
        if req_bank not in ("standby", cur_standby.lower()):
            return {
                "ok": False,
                "executed": False,
                "error": f"非法目标分区 '{target_bank}'，请指定 'standby' 或 '{cur_standby}'。",
            }

        # 防变砖硬红线 2：版本包来源、型号兼容与哈希校验
        verify_res = self.verify_firmware_package(
            module_id=mod_key,
            source_type=source_type,
            package_id=package_id,
            portal_url=portal_url,
            version=version,
            sha256=sha256,
            filename=filename,
        )
        if not verify_res.get("verified"):
            return {
                "ok": False,
                "executed": False,
                "blocked_reason": verify_res.get("blocked_reason", "PACKAGE_VERIFY_FAILED"),
                "error": verify_res.get("error", "版本包校验失败"),
            }

        pkg = verify_res["package"]
        origin = str(verify_res["origin"])

        # 防变砖硬红线 3：未签名开发者自打包严格采用环境白名单，仅允许 lab/staging，禁止其他一切环境（含 production/prod/live）
        if origin == "dev_unverified" and env_norm not in ("lab", "staging"):
            return {
                "ok": False,
                "executed": False,
                "blocked_reason": "UNSIGNED_DEV_BUNDLE_FORBIDDEN_IN_PROD",
                "error": f"安全策略拦截：开发者未签名自打包 '{pkg['filename']}' 仅允许在 lab/staging 测试台架使用，严禁在 '{env_norm}' 环境执行换包！",
            }

        # 独占申请 OAM 维护会话，执行刷备区 -> 切区重启 -> 健康自检 -> 异常自动回滚
        try:
            with (
                self.session_scope(
                    owner=approver,
                    purpose=f"UPGRADE:{mod_key}:{pkg['version']}",
                    ttl_sec=30.0,
                    exclusive=True,
                ) as lease,
                self._lock,
            ):
                mod = self._modules[mod_key]
                prev_active_bank = mod["active_bank"]
                standby_bank = "B" if prev_active_bank == "A" else "A"
                # 独占锁内二次校验 target_bank，消除并发倒换造成的 Active-Bank TOCTOU 竞态
                if req_bank == "active" or req_bank.upper() == prev_active_bank:
                    return {
                        "ok": False,
                        "executed": False,
                        "blocked_reason": "ACTIVE_BANK_WRITE_FORBIDDEN",
                        "error": f"安全红线拦截（锁内复核）：{mod_key} 当前运行主区已变更为 Bank {prev_active_bank}，已中止覆盖写入！",
                    }
                if req_bank not in ("standby", standby_bank.lower()):
                    return {
                        "ok": False,
                        "executed": False,
                        "blocked_reason": "STALE_TARGET_BANK",
                        "error": f"并发状态变更拦截：目标分区 '{target_bank}' 不再是 {mod_key} 当前备区（Bank {standby_bank}）。",
                    }
                prev_active_version = mod["banks"][prev_active_bank]["version"]
                new_version = str(pkg["version"])

                steps = [
                    f"1. 独占锁定 OAM 维护会话 ({lease['session_id']})",
                    f"2. 校验目标 {mod_key} 当前 Active=Bank {prev_active_bank}({prev_active_version}), 目标写入 Standby=Bank {standby_bank}",
                    f"3. 写入版本包 {pkg['filename']} ({new_version}, sha256={pkg['sha256'][:12]}...) 至 Bank {standby_bank} 并完成回读校验",
                    f"4. 切换引导指针至 Bank {standby_bank} 并触发受控暖重启",
                ]

                self_check = str(pkg.get("self_check_outcome") or "PASS")
                now_iso = datetime.now(UTC).isoformat()

                if self_check == "PASS":
                    mod["banks"][standby_bank] = {
                        "version": new_version,
                        "state": "ACTIVE_HEALTHY",
                        "boot_count": int(mod["banks"][standby_bank]["boot_count"]) + 1,
                    }
                    mod["banks"][prev_active_bank]["state"] = "STANDBY_READY"
                    mod["active_bank"] = standby_bank
                    mod["status"] = "ONLINE"
                    steps.append(
                        "5. 启动健康自检通过（watchdog=OK, blackbox=CLEAN, link=UP），正式提交新主区"
                    )
                    audit_rec = {
                        "timestamp": now_iso,
                        "approver": approver,
                        "target_env": env_norm,
                        "origin": origin,
                        "from_bank": prev_active_bank,
                        "to_bank": standby_bank,
                        "from_version": prev_active_version,
                        "to_version": new_version,
                        "outcome": "COMMITTED",
                        "rolled_back": False,
                    }
                    mod["upgrade_history"].append(audit_rec)
                    return {
                        "ok": True,
                        "executed": True,
                        "outcome": "COMMITTED",
                        "rolled_back": False,
                        "module_id": mod_key,
                        "target_env": env_norm,
                        "origin": origin,
                        "previous_active_bank": prev_active_bank,
                        "active_bank": standby_bank,
                        "active_version": new_version,
                        "standby_bank": prev_active_bank,
                        "standby_version": prev_active_version,
                        "post_check": "BOOT_SELF_CHECK_PASSED",
                        "steps": steps,
                        "banks": copy.deepcopy(mod["banks"]),
                    }

                # 新版本启动健康自检失败 -> 自动触发主备区防变砖回滚！
                mod["banks"][standby_bank] = {
                    "version": new_version,
                    "state": f"ROLLED_BACK_FAULTY ({self_check})",
                    "boot_count": int(mod["banks"][standby_bank]["boot_count"]) + 1,
                }
                mod["active_bank"] = prev_active_bank
                mod["banks"][prev_active_bank]["state"] = "ACTIVE_HEALTHY"
                steps.append(
                    f"5. 启动健康自检失败（{self_check}），触发防变砖保护自动回切至原主区 Bank {prev_active_bank}({prev_active_version})"
                )
                audit_rec = {
                    "timestamp": now_iso,
                    "approver": approver,
                    "target_env": env_norm,
                    "origin": origin,
                    "from_bank": prev_active_bank,
                    "attempted_bank": standby_bank,
                    "from_version": prev_active_version,
                    "attempted_version": new_version,
                    "outcome": "AUTO_ROLLED_BACK",
                    "failure_reason": self_check,
                    "rolled_back": True,
                }
                mod["upgrade_history"].append(audit_rec)
                return {
                    "ok": True,
                    "executed": True,
                    "outcome": "AUTO_ROLLED_BACK",
                    "rolled_back": True,
                    "failure_reason": self_check,
                    "module_id": mod_key,
                    "target_env": env_norm,
                    "origin": origin,
                    "active_bank": prev_active_bank,
                    "active_version": prev_active_version,
                    "standby_bank": standby_bank,
                    "standby_version": new_version,
                    "post_check": f"AUTO_ROLLBACK_TO_BANK_{prev_active_bank}",
                    "steps": steps,
                    "banks": copy.deepcopy(mod["banks"]),
                }
        except SessionPoolExhaustedError as exc:
            return {
                "ok": False,
                "executed": False,
                "error": str(exc),
                "session_pool": self.get_session_pool_status(),
            }


_GLOBAL_OAM_GATEWAY = StationOAMGateway(max_sessions=3)


def get_station_oam_gateway() -> StationOAMGateway:
    return _GLOBAL_OAM_GATEWAY
