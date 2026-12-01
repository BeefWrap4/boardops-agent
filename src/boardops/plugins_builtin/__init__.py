"""内置标准插件适配器集合（与微内核 src/boardops/harness/ 彻底解耦）。"""

from __future__ import annotations

from typing import Any

from boardops.config import Settings
from boardops.harness.tool_hub import ToolHub
from boardops.plugins_builtin.boardops_adapters import register_boardops_domain_plugins
from boardops.plugins_builtin.universal_adapters import register_universal_plugins


def register_all_builtin_plugin_adapters(
    tool_hub: ToolHub,
    *,
    rag_engine: Any = None,
    diagnosis_agent: Any = None,
    mcp_client: Any = None,
    scenarios: dict[str, Any] | None = None,
    settings: Settings | None = None,
) -> None:
    """统一注册通用内置插件 + BoardOps 硬件领域插件（微内核对其一视同仁，零特权）。"""
    register_universal_plugins(tool_hub, settings=settings)
    if rag_engine is not None or diagnosis_agent is not None or mcp_client is not None:
        register_boardops_domain_plugins(
            tool_hub,
            rag_engine=rag_engine,
            diagnosis_agent=diagnosis_agent,
            mcp_client=mcp_client,
            scenarios=scenarios or {},
        )
