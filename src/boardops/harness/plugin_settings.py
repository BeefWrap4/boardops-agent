"""用户级持久化插件配置与内置 Harness 参数 Schema 定义（对标 DSH 插件页详情配置与 revision 栅栏）。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

UNSET = object()

BUILTIN_CONFIG_SCHEMAS: list[dict[str, Any]] = [
    {
        "id": "harness",
        "title": "Agent 循环、溢出与压缩引擎",
        "subtitle": "控制单轮推理步数、工具输出磁盘 Spill 阈值、两阶段自动压缩触发线及默认工具超时",
        "category": "builtin",
        "fields": [
            {
                "key": "max_agent_steps",
                "label": "单轮最大推理步数",
                "type": "number",
                "min": 2,
                "max": 16,
                "step": 1,
                "unit": "步",
                "default": 8,
                "help": "限制单次对话中模型连续多步工具调用的上限，防止失控死循环。",
            },
            {
                "key": "spill_max_inline_chars",
                "label": "工具输出溢出（Spill）阈值",
                "type": "number",
                "min": 2000,
                "max": 32000,
                "step": 1000,
                "unit": "字符",
                "default": 8000,
                "help": "工具返回超过此字符数时自动落盘到租户 .spills/ 并保留头尾异常预览。",
            },
            {
                "key": "auto_compact_trigger_pct",
                "label": "自动两阶段压缩触发线",
                "type": "number",
                "min": 50,
                "max": 95,
                "step": 1,
                "unit": "%",
                "default": 82,
                "help": "当上下文工作负载超过此比例时，先零成本裁剪旧工具输出，必要时执行安全配对摘要。",
            },
            {
                "key": "default_tool_timeout_sec",
                "label": "默认单工具执行超时",
                "type": "number",
                "min": 5,
                "max": 120,
                "step": 5,
                "unit": "秒",
                "default": 30,
                "help": "每个工具调用的默认墙钟超时上限（OAM/WebLMT 专属超时可在对应插件中独立配置）。",
            },
        ],
    }
]

PLUGIN_CONFIG_SCHEMAS: dict[str, list[dict[str, Any]]] = {
    "boardops-diagnostics": [
        {
            "key": "max_anomaly_items",
            "label": "离线日志单次展示异常上限",
            "type": "number",
            "min": 5,
            "max": 100,
            "step": 5,
            "unit": "条",
            "default": 30,
            "help": "控制四类离线日志巡检卡片与摘要中最多保留的异常条数。",
        },
        {
            "key": "noise_folding_enabled",
            "label": "自动折叠心跳与周期噪音日志",
            "type": "boolean",
            "default": True,
            "help": "启用后在巡检前自动折叠心跳、常规保活等低价值周期日志。",
        },
    ],
    "boardops-rag": [
        {
            "key": "top_k",
            "label": "知识库混合检索召回条数 (Top-K)",
            "type": "number",
            "min": 1,
            "max": 15,
            "step": 1,
            "unit": "条",
            "default": 5,
            "help": "控制 BM25 + 向量混合检索向模型提供的最大文档片段数量。",
        },
        {
            "key": "rerank_enabled",
            "label": "启用重排序与引用锚点校验",
            "type": "boolean",
            "default": True,
            "help": "开启后优先返回高置信页码片段并核验引用一致性。",
        },
    ],
    "boardops-oam-ops": [
        {
            "key": "weblmt_timeout_sec",
            "label": "站级 WebLMT 通道超时",
            "type": "number",
            "min": 10,
            "max": 120,
            "step": 5,
            "unit": "秒",
            "default": 45,
            "help": "控制 BBU/HUB/RRU 主备区换包、回滚与 OAM 调试命令的串行通道超时上限。",
        },
        {
            "key": "auto_verify_after_upgrade",
            "label": "换包后自动执行健康复核",
            "type": "boolean",
            "default": True,
            "help": "主备区倒换完成后自动检查单板启动版本与告警恢复状态。",
        },
    ],
}


def get_default_plugin_configs() -> dict[str, dict[str, Any]]:
    """返回内置内核与各标准插件的完整默认参数字典。"""
    defaults: dict[str, dict[str, Any]] = {}
    for sec in BUILTIN_CONFIG_SCHEMAS:
        defaults[sec["id"]] = {f["key"]: f["default"] for f in sec["fields"]}
    for pname, fields in PLUGIN_CONFIG_SCHEMAS.items():
        defaults[pname] = {f["key"]: f["default"] for f in fields}
    return defaults


def _schema_index() -> dict[str, dict[str, dict[str, Any]]]:
    idx: dict[str, dict[str, dict[str, Any]]] = {}
    for sec in BUILTIN_CONFIG_SCHEMAS:
        idx[sec["id"]] = {f["key"]: f for f in sec["fields"]}
    for pname, fields in PLUGIN_CONFIG_SCHEMAS.items():
        idx[pname] = {f["key"]: f for f in fields}
    return idx


def normalize_plugin_configs(
    raw: dict[str, Any] | None, *, base: dict[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    """按声明式 Schema 合并并严格钳制参数范围，丢弃未知键以防止配置污染。"""
    result = deepcopy(base) if isinstance(base, dict) else get_default_plugin_configs()
    defaults = get_default_plugin_configs()
    for sec_id, sec_defs in defaults.items():
        if sec_id not in result or not isinstance(result[sec_id], dict):
            result[sec_id] = deepcopy(sec_defs)
        else:
            for k, v in sec_defs.items():
                result[sec_id].setdefault(k, v)

    if not isinstance(raw, dict):
        return result

    schema_map = _schema_index()
    for sec_id, incoming in raw.items():
        if sec_id not in schema_map or not isinstance(incoming, dict):
            continue
        sec_fields = schema_map[sec_id]
        target = result.setdefault(sec_id, deepcopy(defaults[sec_id]))
        for key, val in incoming.items():
            fspec = sec_fields.get(key)
            if not fspec:
                continue
            ftype = fspec["type"]
            if ftype == "boolean":
                target[key] = bool(val)
            elif ftype == "number":
                try:
                    num = round(float(val))
                except (TypeError, ValueError):
                    continue
                lo = int(fspec.get("min", num))
                hi = int(fspec.get("max", num))
                target[key] = max(lo, min(hi, num))
    return result


def normalize_disabled_tools(raw: list[Any] | None) -> list[str]:
    """规整用户细粒度禁用工具名单（去重排序、长度与字符安全裁剪）。"""
    if not isinstance(raw, list):
        return []
    cleaned = sorted({str(x).strip()[:128] for x in raw if str(x).strip()})
    return cleaned[:200]
