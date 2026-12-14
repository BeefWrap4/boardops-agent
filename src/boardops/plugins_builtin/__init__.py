"""内置标准插件适配器集合（v5.0 聚焦三大通信/嵌入式领域插件，与微内核彻底解耦）。"""

from __future__ import annotations

from typing import Any

from boardops.config import Settings
from boardops.harness.tool_hub import ToolHub
from boardops.plugins_builtin.boardops_adapters import register_boardops_domain_plugins
from boardops.plugins_builtin.oam_adapters import register_oam_ops_plugin
from boardops.plugins_builtin.rd_assist_adapters import register_rd_assist_plugin


def register_all_builtin_plugin_adapters(
    tool_hub: ToolHub,
    *,
    rag_engine: Any = None,
    diagnosis_agent: Any = None,
    mcp_client: Any = None,
    scenarios: dict[str, Any] | None = None,
    settings: Settings | None = None,
    hook_engine: Any = None,
) -> None:
    """统一注册四大核心领域插件适配器：boardops-rag、boardops-diagnostics、boardops-rd-assist、boardops-oam-ops。"""
    register_oam_ops_plugin(
        tool_hub,
        mcp_client=mcp_client,
        settings=settings,
        hook_engine=hook_engine,
    )
    register_rd_assist_plugin(tool_hub, settings=settings)
    if rag_engine is not None or diagnosis_agent is not None or mcp_client is not None:
        register_boardops_domain_plugins(
            tool_hub,
            rag_engine=rag_engine,
            diagnosis_agent=diagnosis_agent,
            mcp_client=mcp_client,
            scenarios=scenarios or {},
        )
