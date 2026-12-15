"""可选沙箱演练驱动（SimulatedLabDriver）：将原 6 节点虚拟基站网关降级封装为按需挂载的 SouthboundDriver。"""

from __future__ import annotations

import json
import time
from typing import Any

from boardops.drivers.base import DriverCommandResult, DriverHealthResult
from boardops.tools.oam_gateway import StationOAMGateway, get_station_oam_gateway


class SimulatedLabDriver:
    """将内置 BBU-HUB-RRU 仿真台架收编至统一 SouthboundDriver SPI，仅在项目显式添加演练连接时挂载。"""

    driver_type = "simulated_lab"

    def __init__(self, gateway: StationOAMGateway | None = None, *, site_label: str = "SIM-LAB") -> None:
        self._gw = gateway or get_station_oam_gateway()
        self.site_label = site_label

    def health_check(self) -> DriverHealthResult:
        t0 = time.perf_counter()
        pool = self._gw.get_session_pool_status()
        topo = self._gw.query_station_oam("DSP TOPO", owner="health_probe")
        nodes = (topo.get("data") or {}).get("topology") or []
        return DriverHealthResult(
            ok=bool(topo.get("ok", True)),
            driver_type=self.driver_type,
            target=self.site_label,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            message=f"Sandbox online ({len(nodes)} simulated nodes)",
            details={"session_pool": pool, "node_count": len(nodes)},
        )

    def query_status(self, target: str | None = None) -> dict[str, Any]:
        return self._gw.query_station_oam("DSP TOPO", module_id=target, owner="status_query")

    def run_readonly_cmd(
        self, command: str, target: str | None = None, *, owner: str = "agent"
    ) -> DriverCommandResult:
        t0 = time.perf_counter()
        res = self._gw.query_station_oam(command=command, module_id=target, owner=owner)
        ok = bool(res.get("ok"))
        return DriverCommandResult(
            ok=ok,
            driver_type=self.driver_type,
            target=target or self.site_label,
            command=command,
            stdout=json.dumps(res.get("data") or res, ensure_ascii=False, indent=2),
            error="" if ok else str(res.get("error") or "OAM command failed"),
            exit_code=0 if ok else 1,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def execute_approved_action(
        self,
        action: str,
        params: dict[str, Any],
        *,
        approver: str,
        comment: str = "",
    ) -> DriverCommandResult:
        if not (approver or "").strip():
            raise PermissionError("沙箱写操作同样必须携带经审批的 approver 身份。")
        t0 = time.perf_counter()
        if action == "upgrade_standby_bank":
            res = self._gw.upgrade_standby_and_switch(
                module_id=str(params.get("module_id") or "HUB-01"),
                target_version=str(params.get("target_version") or "V2.4.1"),
                source_type=str(params.get("source_type") or "artifact_portal"),
                target_env=str(params.get("target_env") or "lab"),
                artifact_url=str(params.get("artifact_url") or ""),
                sha256=str(params.get("sha256") or ""),
                approver=approver,
                owner=f"approved:{approver}",
            )
            ok = bool(res.get("ok"))
            return DriverCommandResult(
                ok=ok,
                driver_type=self.driver_type,
                target=str(params.get("module_id") or self.site_label),
                command=action,
                stdout=json.dumps(res, ensure_ascii=False, indent=2),
                error="" if ok else str(res.get("error") or ""),
                exit_code=0 if ok else 1,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                metadata={"approver": approver, "comment": comment[:200]},
            )
        raise ValueError(f"SimulatedLabDriver 不支持的动作 '{action}'（支持：upgrade_standby_bank）。")
