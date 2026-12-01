"""标准化插件注册表与渐进式 Skill 披露引擎（对齐 Antigravity / Claude Code 插件目录规范）。

核心职责：
1. 扫描 `plugins/*/plugin.json`，解析 `rules/*.md`、`skills/*/SKILL.md`、`mcp_config.json`、`hooks.json`；
2. 渐进式披露（Progressive Disclosure）：Layer 0 仅注入轻量元数据（Skill 名称/触发词/简介），
   只有用户意图命中某 Skill 时才在 Layer 2 展开完整 `SKILL.md` 正文，最大限度控制上下文体积；
3. KV Cache 稳定前缀构造：按字母序稳定拼接已启用插件的 Rules 与 Skill 目录并产出确定性 `prefix_hash`，
   杜绝动态时间戳/UUID 污染前缀，最大化 vLLM / Ollama / Gemini Prefix KV Cache 命中率。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

BASE_HARNESS_SYSTEM_PROMPT = (
    "你是 BoardOps-Agent，一名资深硬件单板故障诊断与芯片手册检索工程师助手。"
    "请严格遵守当前会话已启用插件提供的 Rules、Skills SOP 和工具权限边界。"
    "回答务必简洁清晰、面向工程可执行性，绝不编造未观测的寄存器十六进制值或芯片手册页码。"
)


class SkillSpec(BaseModel):
    """单个渐进式披露 Skill 定义。"""

    plugin: str
    name: str
    description: str
    triggers: list[str] = Field(default_factory=list)
    path: str
    body: str


class RuleSpec(BaseModel):
    """插件常驻硬约束 Rule 文档。"""

    plugin: str
    rule_id: str
    priority: str = "high"
    content: str


class HookSpec(BaseModel):
    """插件声明的确定性 Hook 契约。"""

    plugin: str
    event: str
    id: str
    handler: str
    mode: str = "blocking"
    matcher: str = "*"
    description: str = ""


class PluginSpec(BaseModel):
    """完整标准插件包元数据模型（对齐 plugin.json）。"""

    name: str
    display_name: str
    version: str
    category: str
    access_mode: str  # "read-only" | "read-write-guarded"
    description: str
    recommends: list[str] = Field(default_factory=list)
    read_tools: list[str] = Field(default_factory=list)
    write_tools: list[str] = Field(default_factory=list)
    slash_commands: list[dict[str, str]] = Field(default_factory=list)
    rules: list[RuleSpec] = Field(default_factory=list)
    skills: list[SkillSpec] = Field(default_factory=list)
    hooks: list[HookSpec] = Field(default_factory=list)
    mcp_servers: dict[str, Any] = Field(default_factory=dict)


def _split_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    text = raw.lstrip("\ufeff")
    if not text.startswith("---"):
        return {}, text.strip()
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text.strip()
    meta = yaml.safe_load(parts[1]) or {}
    return (meta if isinstance(meta, dict) else {}), parts[2].strip()


class PluginRegistry:
    """动态加载与管理 `plugins/*` 标准插件包的 Harness 注册表。"""

    def __init__(self, plugins_dir: Path | None = None) -> None:
        self.plugins_dir = plugins_dir or (Path(__file__).resolve().parents[3] / "plugins")
        self._plugins: dict[str, PluginSpec] = {}
        self.reload()

    def reload(self) -> None:
        self._plugins = {}
        if not self.plugins_dir.exists():
            return
        for manifest_path in sorted(self.plugins_dir.glob("*/plugin.json")):
            plugin_root = manifest_path.parent
            raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            name = str(raw_manifest["name"])

            rules: list[RuleSpec] = []
            for rel_rule in raw_manifest.get("rules") or []:
                rp = plugin_root / rel_rule
                if rp.exists():
                    meta, body = _split_frontmatter(rp.read_text(encoding="utf-8"))
                    rules.append(
                        RuleSpec(
                            plugin=name,
                            rule_id=str(meta.get("id", rp.stem)),
                            priority=str(meta.get("priority", "high")),
                            content=body,
                        )
                    )

            skills: list[SkillSpec] = []
            for rel_skill in raw_manifest.get("skills") or []:
                sp = plugin_root / rel_skill
                if sp.exists():
                    meta, body = _split_frontmatter(sp.read_text(encoding="utf-8"))
                    skills.append(
                        SkillSpec(
                            plugin=name,
                            name=str(meta.get("name", sp.parent.name)),
                            description=str(meta.get("description", "")),
                            triggers=[str(t).lower() for t in (meta.get("triggers") or [])],
                            path=str(rel_skill),
                            body=body,
                        )
                    )

            hooks: list[HookSpec] = []
            hooks_rel = raw_manifest.get("hooksConfig")
            if hooks_rel and (plugin_root / hooks_rel).exists():
                hdata = json.loads((plugin_root / hooks_rel).read_text(encoding="utf-8"))
                for h in hdata.get("hooks") or []:
                    hooks.append(
                        HookSpec(
                            plugin=name,
                            event=str(h.get("event", "")),
                            id=str(h.get("id", "")),
                            handler=str(h.get("handler", "")),
                            mode=str(h.get("mode", "blocking")),
                            matcher=str(h.get("matcher", "*")),
                            description=str(h.get("description", "")),
                        )
                    )

            mcp_servers: dict[str, Any] = {}
            mcp_rel = raw_manifest.get("mcpConfig")
            if mcp_rel and (plugin_root / mcp_rel).exists():
                mdata = json.loads((plugin_root / mcp_rel).read_text(encoding="utf-8"))
                mcp_servers = dict(mdata.get("mcpServers") or {})

            self._plugins[name] = PluginSpec(
                name=name,
                display_name=str(raw_manifest.get("displayName", name)),
                version=str(raw_manifest.get("version", "1.0.0")),
                category=str(raw_manifest.get("category", "general")),
                access_mode=str(raw_manifest.get("accessMode", "read-only")),
                description=str(raw_manifest.get("description", "")),
                recommends=list(raw_manifest.get("recommends") or []),
                read_tools=list(raw_manifest.get("readTools") or []),
                write_tools=list(raw_manifest.get("writeTools") or []),
                slash_commands=list(raw_manifest.get("slashCommands") or []),
                rules=rules,
                skills=skills,
                hooks=hooks,
                mcp_servers=mcp_servers,
            )

    def default_enabled_plugins(self) -> list[str]:
        return sorted(self._plugins.keys())

    def get_plugin(self, name: str) -> PluginSpec | None:
        return self._plugins.get(name)

    def resolve_enabled(self, enabled_plugins: list[str] | None) -> list[PluginSpec]:
        names = (
            self.default_enabled_plugins()
            if enabled_plugins is None
            else [p for p in enabled_plugins if p in self._plugins]
        )
        return [self._plugins[n] for n in sorted(set(names))]

    def list_public_metadata(self) -> list[dict[str, Any]]:
        """返回供前台插件热开关与只读监控后台展示的完整插件元数据（不含冗长 SKILL 正文）。"""
        out: list[dict[str, Any]] = []
        for p in self._plugins.values():
            out.append(
                {
                    "name": p.name,
                    "display_name": p.display_name,
                    "version": p.version,
                    "category": p.category,
                    "access_mode": p.access_mode,
                    "description": p.description,
                    "recommends": p.recommends,
                    "read_tools": p.read_tools,
                    "write_tools": p.write_tools,
                    "slash_commands": p.slash_commands,
                    "rules": [{"id": r.rule_id, "priority": r.priority} for r in p.rules],
                    "skills": [
                        {
                            "name": s.name,
                            "description": s.description,
                            "triggers": s.triggers,
                        }
                        for s in p.skills
                    ],
                    "hooks": [h.model_dump() for h in p.hooks],
                    "mcp_servers": p.mcp_servers,
                }
            )
        return out

    def get_allowed_tools(self, enabled_plugins: list[str] | None) -> dict[str, list[str]]:
        active = self.resolve_enabled(enabled_plugins)
        read_tools: list[str] = []
        write_tools: list[str] = []
        for p in active:
            read_tools.extend(p.read_tools)
            write_tools.extend(p.write_tools)
        return {
            "read": sorted(set(read_tools)),
            "write": sorted(set(write_tools)),
        }

    def match_skills(
        self,
        message: str,
        enabled_plugins: list[str] | None,
        *,
        has_image: bool = False,
    ) -> list[SkillSpec]:
        """渐进式披露：仅当用户消息触发对应关键词或上传图片时，才按需加载对应 Skill 全文。"""
        low = message.lower()
        matched: list[SkillSpec] = []
        for p in self.resolve_enabled(enabled_plugins):
            for sk in p.skills:
                if has_image and sk.name == "diagram-waveform-qa":
                    matched.append(sk)
                    continue
                if any(trig in low for trig in sk.triggers):
                    matched.append(sk)
        return matched

    def build_stable_kv_prefix(self, enabled_plugins: list[str] | None) -> tuple[str, str]:
        """构造 Layer 0 字节级不可变系统前缀，并返回 (prefix_text, prefix_sha256_12)。

        工程规范（KV Cache Hygiene）：
        - 按插件名排序后固定拼接 Rules 与轻量 Skill 索引目录；
        - 绝不混入时间、session_id 或动态检索结果，确保 vLLM / Ollama / Gemini Prefix KV Cache 最大化复用。
        """
        active = self.resolve_enabled(enabled_plugins)
        parts = [BASE_HARNESS_SYSTEM_PROMPT]
        for p in active:
            parts.append(f"\n[PLUGIN ENABLED: {p.name} ({p.access_mode})]")
            for r in p.rules:
                parts.append(r.content)
            if p.skills:
                skill_index = "\n".join(f"- {s.name}: {s.description}" for s in p.skills)
                parts.append(f"可用技能目录（按需加载）：\n{skill_index}")
        prefix = "\n".join(parts).strip()
        prefix_hash = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]
        return prefix, prefix_hash
