"""BoardOps-Agent v3.1 统一多轮对话编排器（Plugin Harness + 轻量多 Agent 并发 + 对话内 HITL 审批 + KV Cache 稳定前缀）。

设计要点：
1. 真正尊重插件开关：`boardops-rag` 控制手册检索与多模态读图，`boardops-diagnostics` 控制告警去噪、位域解码、故障树与受控写审批；
2. 模型判断 + Hook 硬拦截：常规故障排查默认只读；仅当用户表达修复意图（或追问要求解锁/复位）时由 PreToolUse Hook 在对话内原地弹审批卡；
3. 按需轻量多 Agent：单点问题走极速单链路；复合请求（/multi、双根因并发、或“排障 + ECN/复盘深度研报”）自动并行拉起 `rag-researcher` + `hw-triage-agent` 隔离上下文子代理；
4. KV Cache 友好与 5 维缓存防串台：Layer 0 稳定前缀跨轮次不变；独立提问命中 5 维缓存，强依赖上文的短指代追问自动旁路缓存走多轮历史。
"""

from __future__ import annotations

import base64
import binascii
import re
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from boardops.agent.graph import BoardDiagnosisAgent
from boardops.agent.state import DiagnosisReport
from boardops.config import get_settings
from boardops.harness.cancellation import CancellationRegistry
from boardops.harness.context import build_context_telemetry, is_context_dependent_query
from boardops.harness.hooks import HarnessHookRunner
from boardops.harness.registry import PluginRegistry
from boardops.llm.client import LLMGateway, ProviderName, is_cloud_provider
from boardops.ops.redis_layer import RedisDistributedLayer
from boardops.ops.security import ACLContext, get_remediation_plan
from boardops.ops.telemetry import (
    observe_llm_ttft,
    record_multi_agent_fanout,
    record_plugin_execution,
    start_detached_span,
)
from boardops.rag.hybrid_v2 import HybridRAGv2
from boardops.rag.multimodal import (
    DATASHEET_DIAGRAM_PRESETS,
    MultimodalHardwareAnalyzer,
    validate_image_magic_bytes,
)
from boardops.simulator.board_sim import BoardScenario
from boardops.tools.mcp_client import MCPHardwareToolClient
from boardops.tools.register_tools import REGISTER_SCHEMAS, parse_register_hex

HEX_VAL_RE = re.compile(r"\b0x[0-9a-fA-F]{1,8}\b")
REPAIR_INTENT_RE = re.compile(
    r"(?:修复|解锁|复位|重训|自愈|清理锁存|执行写|帮我解|帮我复|--approve|\bunlock\b|\breset\b|\bretrain\b|\brepair\b)",
    re.IGNORECASE,
)
MULTI_AGENT_RESEARCH_RE = re.compile(
    r"(?:ecn|勘误|复盘|整改|历史工单|sop|深度对比|联合会诊|多\s*agent)",
    re.IGNORECASE,
)
ALLOWED_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"})
CHIP_SCHEMA_HINTS: tuple[tuple[str, str], ...] = (
    ("lmk04828", "TI_LMK04828_PLL_STATUS"),
    ("tps546d24", "TI_TPS546D24A_STATUS_WORD"),
    ("dp83867", "TI_DP83867IR_PHYSTS"),
    ("ds125df1610", "TI_DS125DF1610_CH_STATUS"),
    ("ina226", "TI_INA226_MASK_ENABLE"),
    ("tmp117", "TI_TMP117_CONFIG"),
    ("fpga", "XILINX_7SERIES_CONFIG_STAT"),
    ("xc7k", "XILINX_7SERIES_CONFIG_STAT"),
)


class UnifiedChatOrchestrator:
    """统一多轮对话编排引擎：连接标准双插件、确定性 Hooks、v3.0 分布式存储/缓存/MCP 与前端富事件流。"""

    def __init__(
        self,
        *,
        registry: PluginRegistry,
        hook_runner: HarnessHookRunner,
        scenarios: dict[str, BoardScenario],
        rag_engine: HybridRAGv2,
        diagnosis_agent: BoardDiagnosisAgent,
        trace_store: Any,
        redis_layer: RedisDistributedLayer,
        mcp_client: MCPHardwareToolClient,
        llm_gateway: LLMGateway | None = None,
        cancel_registry: CancellationRegistry | None = None,
    ) -> None:
        self.registry = registry
        self.hooks = hook_runner
        self.scenarios = scenarios
        self.rag = rag_engine
        self.agent = diagnosis_agent
        self.store = trace_store
        self.redis = redis_layer
        self.mcp = mcp_client
        self.llm = llm_gateway or LLMGateway()
        self.cancel_registry = cancel_registry

    def _detect_scenario_id(
        self,
        message: str,
        explicit_scenario_id: str | None,
        history_text: str,
    ) -> str | None:
        if explicit_scenario_id and explicit_scenario_id in self.scenarios:
            return explicit_scenario_id
        low = message.lower()
        for sid in self.scenarios:
            if sid.lower() in low:
                return sid
        # 自然语言关键词映射到高频典型场景
        if (
            "spi" in low
            and ("锁" in low or "lock" in low)
            and ("排查" in low or "诊断" in low or REPAIR_INTENT_RE.search(message))
        ):
            return "spi_bus_lockout"
        if ("双故障" in low or "乱序" in low) and (
            "排查" in low or "诊断" in low or "/multi" in low
        ):
            return "dual_fault_out_of_order_pwr_first"
        if ("过流锁存" in low or "tps546d24" in low) and ("排查" in low or "诊断" in low):
            return "tps546d24a_core_oc_latch"
        if ("上电超时" in low or "ucd90120" in low) and ("排查" in low or "诊断" in low):
            return "ucd90120a_power_seq_timeout"
        if ("sda" in low or "i2c" in low) and "死锁" in low and ("排查" in low or "诊断" in low):
            return "tca9548a_i2c_sda_deadlock"
        if ("告警风暴" in low or "级联失锁" in low) and ("排查" in low or "诊断" in low):
            return "pll_unlock_cascade"

        # 若是承接上文的修复追问（如“帮我把它的 SPI 锁解开”），从会话历史里提取最近诊断的场景 ID
        if REPAIR_INTENT_RE.search(message) and history_text:
            h_low = history_text.lower()
            for sid in self.scenarios:
                if sid.lower() in h_low:
                    return sid
        return None

    def _infer_register_decode_target(
        self, message: str, history_text: str
    ) -> tuple[str, str] | None:
        """从用户输入或最近上下文识别寄存器位域解码请求（返回 (schema_id, hex_value)）。"""
        hex_matches = HEX_VAL_RE.findall(message)
        if not hex_matches:
            return None
        # 跳过只是询问寄存器地址定义的问题（例如“0x182 位域是什么”而不是“读出 0x01 代表什么”）
        if not any(
            k in message.lower()
            for k in ("/decode", "解码", "读出", "读到", "值为", "状态为", "parse")
        ):
            return None

        hex_val = hex_matches[-1]
        for schema_id in REGISTER_SCHEMAS:
            if schema_id.lower() in message.lower():
                return schema_id, hex_val

        combined = f"{message}\n{history_text}".lower()
        for chip_kw, schema_id in CHIP_SCHEMA_HINTS:
            if chip_kw in combined and schema_id in REGISTER_SCHEMAS:
                return schema_id, hex_val
        return None

    def _resolve_active_provider_model(
        self,
        provider: ProviderName | None,
        model: str | None,
    ) -> tuple[ProviderName, str]:
        cfg = get_settings()
        active_provider: ProviderName = provider or (
            "gemini" if (cfg.demo_mode and cfg.gemini_api_key) else cfg.default_llm_provider
        )
        active_model = model or cfg.resolve_default_model(active_provider)
        return active_provider, active_model

    def compact_session(
        self,
        session_id: str,
        *,
        provider: ProviderName | None = None,
        model: str | None = None,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        role: str | None = None,
    ) -> dict[str, Any]:
        """将当前多轮会话历史浓缩为精炼上下文锚点，释放窗口预算。"""
        history = self.store.get_trimmed_history(
            session_id,
            max_chars=8000,
            max_recent_turns=24,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            role=role,
        )
        if not history:
            return {
                "session_id": session_id,
                "compacted_turns_removed": 0,
                "summary_chars": 0,
                "summary_text": "当前会话尚无历史轮次，无需压缩。",
            }

        raw_blob = "\n".join(f"[{t.role.upper()}] {t.content[:400]}" for t in history)
        summary = ""
        try:
            active_provider, active_model = self._resolve_active_provider_model(provider, model)
            resp = self.llm.generate(
                f"请将以下多轮硬件排查对话浓缩为 250 字以内的结构化上下文锚点（保留芯片名、场景 ID、已解码异常位域、已定根因与待处理动作）：\n\n{raw_blob}",
                system_instruction="你是精准的技术会话摘要器，严格保留所有客观寄存器值、场景 ID 与器件名。",
                provider=active_provider,
                model=active_model,
                temperature=0.05,
                max_tokens=400,
                disable_thinking=True,
            )
            summary = resp.text.strip()
        except Exception:  # noqa: BLE001
            # 离线或无模型时采用确定性摘要降级
            summary = " | ".join(f"{t.role}: {t.content[:120]}" for t in history[-4:])[:600]

        return self.store.compact_chat_session(
            session_id,
            summary,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
        )

    def stream_chat(
        self,
        *,
        session_id: str | None,
        message: str,
        enabled_plugins: list[str] | None = None,
        provider: ProviderName | None = None,
        model: str | None = None,
        use_cache: bool = True,
        acl_context: ACLContext | None = None,
        scenario_id: str | None = None,
        image_base64: str | None = None,
        image_mime: str = "image/png",
        preset_diagram_id: str | None = None,
        run_id: str | None = None,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """统一多轮流式对话生成器（SSE 富事件协议）。"""
        t0 = time.perf_counter()
        sid = (session_id or "").strip() or f"sess_{uuid.uuid4().hex[:10]}"
        rid = (run_id or "").strip() or f"run_{uuid.uuid4().hex[:12]}"
        active_plugins = [p.name for p in self.registry.resolve_enabled(enabled_plugins)]
        rag_on = "boardops-rag" in active_plugins
        diag_on = "boardops-diagnostics" in active_plugins
        acl = acl_context or ACLContext()
        eff_tenant = tenant_id or acl.tenant_id
        eff_owner = owner_user_id or "u_oncall"
        active_provider, active_model = self._resolve_active_provider_model(provider, model)
        cancel_token = (
            self.cancel_registry.create(rid, tenant_id=eff_tenant, user_id=eff_owner)
            if self.cancel_registry is not None
            else None
        )
        try:
            yield from self._stream_chat_inner(
                t0=t0,
                sid=sid,
                rid=rid,
                message=message,
                active_plugins=active_plugins,
                rag_on=rag_on,
                diag_on=diag_on,
                acl=acl,
                eff_tenant=eff_tenant,
                eff_owner=eff_owner,
                active_provider=active_provider,
                active_model=active_model,
                use_cache=use_cache,
                scenario_id=scenario_id,
                image_base64=image_base64,
                image_mime=image_mime,
                preset_diagram_id=preset_diagram_id,
                cancel_token=cancel_token,
            )
        finally:
            if self.cancel_registry is not None:
                self.cancel_registry.release(rid)

    def _stream_chat_inner(
        self,
        *,
        t0: float,
        sid: str,
        rid: str,
        message: str,
        active_plugins: list[str],
        rag_on: bool,
        diag_on: bool,
        acl: ACLContext,
        eff_tenant: str,
        eff_owner: str,
        active_provider: ProviderName,
        active_model: str,
        use_cache: bool,
        scenario_id: str | None,
        image_base64: str | None,
        image_mime: str,
        preset_diagram_id: str | None,
        cancel_token: Any | None,
    ) -> Iterator[dict[str, Any]]:
        # 1. 读取会话污点态并初始化/更新持久化会话（显式绑定租户、归属用户与角色）
        existing_sess = self.store.get_chat_session(
            sid,
            tenant_id=eff_tenant,
            owner_user_id=eff_owner,
            role=acl.role,
        )
        session_tainted = bool(existing_sess and existing_sess.get("tainted"))
        auto_title = message.strip().splitlines()[0][:36] if message.strip() else "新对话"
        self.store.upsert_chat_session(
            session_id=sid,
            title=auto_title,
            enabled_plugins=active_plugins,
            model_provider=active_provider,
            model_name=active_model,
            acl=acl.model_dump(),
            tenant_id=eff_tenant,
            owner_user_id=eff_owner,
            role=acl.role,
        )
        user_blocks: list[dict[str, Any]] = []
        if preset_diagram_id:
            user_blocks.append({"type": "diagram_preset", "preset_id": preset_diagram_id})
        if image_base64:
            user_blocks.append({"type": "uploaded_image", "mime_type": image_mime})
        self.store.append_chat_message(
            sid,
            "user",
            message,
            blocks=user_blocks,
            tenant_id=eff_tenant,
            owner_user_id=eff_owner,
        )

        # 2. Layer 0 字节级稳定前缀（KV Cache 友好） + 按需 Skill 渐进披露
        stable_prefix, prefix_hash = self.registry.build_stable_kv_prefix(active_plugins)
        matched_skills = self.registry.match_skills(
            message,
            active_plugins,
            has_image=bool(image_base64 or preset_diagram_id),
        )
        loaded_skill_names = [f"{s.plugin}/{s.name}" for s in matched_skills]

        yield {
            "event": "session",
            "session_id": sid,
            "run_id": rid,
            "enabled_plugins": active_plugins,
            "provider": active_provider,
            "model": active_model,
            "acl": acl.model_dump(),
            "stable_prefix_hash": prefix_hash,
            "loaded_skills": loaded_skill_names,
        }

        # 3. PreInput 确定性安全护栏 Hook
        blocked, safe_message, pre_hooks = self.hooks.run_pre_input(
            message,
            active_plugins,
            redact_for_cloud=is_cloud_provider(active_provider),
        )
        for hk in pre_hooks:
            yield {"event": "hook", **hk.model_dump()}
        if blocked:
            block_text = f"请求已被插件安全护栏拦截：{pre_hooks[-1].message}"
            self.store.append_chat_message(
                sid,
                "assistant",
                block_text,
                meta={"blocked": True},
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            yield {"event": "token", "delta": block_text}
            yield {"event": "done", "session_id": sid, "answer": block_text, "blocked": True}
            return

        history = self.store.get_trimmed_history(
            sid,
            max_chars=3600,
            max_recent_turns=10,
            tenant_id=eff_tenant,
            owner_user_id=eff_owner,
            role=acl.role,
        )
        history_text = "\n".join(
            f"[{t.role}] {t.content}" for t in history if (not session_tainted or t.role == "user")
        )

        # 4. 快捷命令：/compact 上下文压缩
        if safe_message.strip().lower().startswith("/compact"):
            comp = self.compact_session(
                sid,
                provider=active_provider,
                model=active_model,
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
                role=acl.role,
            )
            ans = (
                f"已完成会话上下文压缩（清理 `{comp['compacted_turns_removed']}` 条历史轮次，"
                f"生成 `{comp['summary_chars']}` 字符精炼锚点）：\n\n> {comp['summary_text']}"
            )
            new_hist = self.store.get_trimmed_history(
                sid,
                max_chars=3600,
                max_recent_turns=10,
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
                role=acl.role,
            )
            ctx_tel = build_context_telemetry(
                stable_prefix=stable_prefix,
                stable_prefix_hash=prefix_hash,
                history=new_hist,
                loaded_skills=[],
            )
            self.store.append_chat_message(
                sid,
                "assistant",
                ans,
                blocks=[{"type": "compact_summary", **comp}],
                meta={"context_telemetry": ctx_tel},
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            yield {"event": "token", "delta": ans}
            yield {
                "event": "context_telemetry",
                "telemetry": ctx_tel,
            }
            yield {"event": "done", "session_id": sid, "answer": ans, "context_telemetry": ctx_tel}
            return

        # 5. 路由 A：多模态示波器波形 / 芯片手册时序图解读（归属 boardops-rag 插件）
        if image_base64 or preset_diagram_id or safe_message.strip().lower().startswith("/diagram"):
            if not rag_on:
                msg_off = (
                    "当前会话已关闭 **`boardops-rag`**（知识与视觉只读插件），无法调用多模态读图能力。"
                    "请在左侧「已安装插件」中开启 `boardops-rag` 后重试。"
                )
                self.store.append_chat_message(
                    sid,
                    "assistant",
                    msg_off,
                    meta={"plugin_blocked": "boardops-rag"},
                    tenant_id=eff_tenant,
                    owner_user_id=eff_owner,
                )
                yield {"event": "token", "delta": msg_off}
                yield {"event": "done", "session_id": sid, "answer": msg_off}
                return

            record_plugin_execution("boardops-rag", "diagram-waveform-qa")
            yield {
                "event": "step",
                "plugin": "boardops-rag",
                "skill": "diagram-waveform-qa",
                "tool": "analyze_hardware_diagram",
                "status": "running",
                "summary": "正在调用多模态视觉引擎解析硬件时序图 / 波形截图...",
            }
            analyzer = MultimodalHardwareAnalyzer()
            q_clean = re.sub(r"^/diagram\s*", "", safe_message, flags=re.IGNORECASE).strip() or None
            if image_base64:
                norm_mime = (image_mime or "image/png").split(";", 1)[0].strip().lower()
                if norm_mime not in ALLOWED_IMAGE_MIMES:
                    err_msg = f"不支持的图片 MIME 类型：`{norm_mime}`（仅支持 PNG/JPEG/GIF/WEBP）。"
                    self.store.append_chat_message(
                        sid,
                        "assistant",
                        err_msg,
                        meta={"error": "unsupported_image_mime"},
                        tenant_id=eff_tenant,
                        owner_user_id=eff_owner,
                    )
                    yield {"event": "error", "code": 400, "message": err_msg}
                    yield {"event": "token", "delta": err_msg}
                    yield {"event": "done", "session_id": sid, "answer": err_msg}
                    return
                raw_b64 = image_base64.split(",", 1)[-1].strip()
                try:
                    img_bytes = base64.b64decode(raw_b64, validate=True)
                except (binascii.Error, ValueError):
                    err_msg = (
                        "上传的图片 Base64 编码格式无效，请重新选择有效的 PNG/JPEG/WEBP 图片。"
                    )
                    err_mid = self.store.append_chat_message(
                        sid,
                        "assistant",
                        err_msg,
                        meta={"error": "invalid_image_base64"},
                        tenant_id=eff_tenant,
                        owner_user_id=eff_owner,
                    )
                    yield {"event": "error", "code": 400, "message": err_msg}
                    yield {"event": "token", "delta": err_msg}
                    yield {
                        "event": "done",
                        "session_id": sid,
                        "message_id": err_mid,
                        "answer": err_msg,
                    }
                    return
                if len(img_bytes) > 10 * 1024 * 1024:
                    err_msg = "上传图片体积超过 10 MiB 上限，请压缩后重新上传。"
                    err_mid = self.store.append_chat_message(
                        sid,
                        "assistant",
                        err_msg,
                        meta={"error": "image_too_large"},
                        tenant_id=eff_tenant,
                        owner_user_id=eff_owner,
                    )
                    yield {"event": "error", "code": 413, "message": err_msg}
                    yield {"event": "token", "delta": err_msg}
                    yield {
                        "event": "done",
                        "session_id": sid,
                        "message_id": err_mid,
                        "answer": err_msg,
                    }
                    return
                if not validate_image_magic_bytes(img_bytes, norm_mime):
                    err_msg = (
                        f"上传图片二进制魔数与声明类型 `{norm_mime}` 不符，已拦截非合法光栅图像。"
                    )
                    err_mid = self.store.append_chat_message(
                        sid,
                        "assistant",
                        err_msg,
                        meta={"error": "invalid_image_magic_bytes"},
                        tenant_id=eff_tenant,
                        owner_user_id=eff_owner,
                    )
                    yield {"event": "error", "code": 400, "message": err_msg}
                    yield {"event": "token", "delta": err_msg}
                    yield {
                        "event": "done",
                        "session_id": sid,
                        "message_id": err_mid,
                        "answer": err_msg,
                    }
                    return
                if cancel_token is not None and cancel_token.is_cancelled():
                    yield {"event": "done", "session_id": sid, "status": "cancelled", "answer": ""}
                    return
                mm_res = analyzer.analyze_image_bytes(
                    img_bytes,
                    mime_type=norm_mime,
                    question=q_clean
                    or "请提取图中的关键信号特征、建立/保持时间参数、潜在异常与排查建议。",
                    provider=active_provider,
                    model=active_model,
                    source_label="chat_uploaded_image",
                )
            else:
                pid = preset_diagram_id or DATASHEET_DIAGRAM_PRESETS[0].preset_id
                mm_res, _ = analyzer.analyze_datasheet_preset(
                    pid,
                    question=q_clean,
                    provider=active_provider,
                    model=active_model,
                )

            mm_text = mm_res.analysis_markdown
            yield {
                "event": "step",
                "plugin": "boardops-rag",
                "skill": "diagram-waveform-qa",
                "tool": "analyze_hardware_diagram",
                "status": "ok",
                "latency_ms": mm_res.latency_ms,
                "summary": f"多模态解析完成（{mm_res.model}，耗时 {mm_res.latency_ms}ms）",
            }
            yield {"event": "token", "delta": mm_text}
            self.store.append_turn(
                sid, "user", safe_message, tenant_id=eff_tenant, owner_user_id=eff_owner
            )
            self.store.append_turn(
                sid, "assistant", mm_text, tenant_id=eff_tenant, owner_user_id=eff_owner
            )
            ctx_tel = build_context_telemetry(
                stable_prefix=stable_prefix,
                stable_prefix_hash=prefix_hash,
                history=self.store.get_trimmed_history(
                    sid,
                    max_chars=3600,
                    max_recent_turns=10,
                    tenant_id=eff_tenant,
                    owner_user_id=eff_owner,
                    role=acl.role,
                ),
                loaded_skills=loaded_skill_names or ["boardops-rag/diagram-waveform-qa"],
            )
            mm_msg_id = self.store.append_chat_message(
                sid,
                "assistant",
                mm_text,
                blocks=[
                    {"type": "multimodal", "source": mm_res.source_label, "model": mm_res.model}
                ],
                meta={
                    "provider": mm_res.provider,
                    "model": mm_res.model,
                    "latency_ms": mm_res.latency_ms,
                },
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            yield {"event": "context_telemetry", "telemetry": ctx_tel}
            yield {
                "event": "done",
                "session_id": sid,
                "message_id": mm_msg_id,
                "provider": mm_res.provider,
                "model": mm_res.model,
                "latency_ms": mm_res.latency_ms,
                "answer": mm_text,
                "context_telemetry": ctx_tel,
            }
            return

        explicit_rag = bool(re.match(r"^/rag(?:\s+|$)", safe_message.strip(), flags=re.IGNORECASE))

        # 6. 路由 B：确定性寄存器十六进制位域解码（/decode 或上下文继承解码，归属 boardops-diagnostics）
        reg_target = (
            None if explicit_rag else self._infer_register_decode_target(safe_message, history_text)
        )
        if reg_target is not None:
            if not diag_on:
                msg_off = (
                    "根据 `no-mental-bitmath` 规则禁止大模型心算十六进制位域，而当前会话已关闭 **`boardops-diagnostics`** 插件。"
                    "请开启 `boardops-diagnostics` 以调用确定性工具 `parse_register_bits`。"
                )
                self.store.append_chat_message(
                    sid,
                    "assistant",
                    msg_off,
                    meta={"plugin_blocked": "boardops-diagnostics"},
                    tenant_id=eff_tenant,
                    owner_user_id=eff_owner,
                )
                yield {"event": "token", "delta": msg_off}
                yield {"event": "done", "session_id": sid, "answer": msg_off}
                return

            schema_id, hex_val = reg_target
            record_plugin_execution("boardops-diagnostics", "board-alarm-triage")
            t_dec = time.perf_counter()
            parsed = (
                dict(
                    self.mcp.call_tool(
                        "parse_register_bits",
                        {"schema_id": schema_id, "hex_value": hex_val},
                    )
                )
                if self.mcp.is_remote
                else parse_register_hex(schema_id, hex_val).model_dump(mode="json")
            )
            dec_ms = round((time.perf_counter() - t_dec) * 1000.0, 2)
            step_obj = {
                "plugin": "boardops-diagnostics",
                "skill": "board-alarm-triage",
                "tool": "parse_register_bits",
                "status": "ok",
                "latency_ms": dec_ms,
                "summary": f"MCP 确定性解码 {schema_id}({hex_val}) -> 检出 {len(parsed.get('anomalies') or [])} 项异常位域",
            }
            yield {"event": "step", **step_obj}
            yield {"event": "register_table", "registers": [parsed]}

            anomalies = parsed.get("anomalies") or []
            ans_lines = [
                f"已完成确定性寄存器位域解码：**`{parsed.get('device')}` · `{parsed.get('register_name')}`**（地址 `{parsed.get('address')}`，原始值 `{parsed.get('input_hex')}` / 二进制 `{parsed.get('binary_padded')}`）。",
                "",
                "**异常位域判定**："
                + ("；".join(anomalies) if anomalies else "当前所有关键状态位均正常，无异常标志。"),
                f"\n参考手册依据：`{parsed.get('datasheet_ref')}`",
            ]
            answer = "\n".join(ans_lines)
            yield {"event": "token", "delta": answer}
            self.store.append_turn(
                sid, "user", safe_message, tenant_id=eff_tenant, owner_user_id=eff_owner
            )
            self.store.append_turn(
                sid, "assistant", answer, tenant_id=eff_tenant, owner_user_id=eff_owner
            )
            ctx_tel = build_context_telemetry(
                stable_prefix=stable_prefix,
                stable_prefix_hash=prefix_hash,
                history=self.store.get_trimmed_history(
                    sid,
                    max_chars=3600,
                    max_recent_turns=10,
                    tenant_id=eff_tenant,
                    owner_user_id=eff_owner,
                    role=acl.role,
                ),
                loaded_skills=["boardops-diagnostics/board-alarm-triage"],
            )
            dec_msg_id = self.store.append_chat_message(
                sid,
                "assistant",
                answer,
                blocks=[
                    {"type": "steps", "items": [step_obj]},
                    {"type": "register_table", "registers": [parsed]},
                ],
                meta={
                    "provider": "deterministic-mcp",
                    "model": "parse_register_bits",
                    "latency_ms": dec_ms,
                },
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            yield {"event": "context_telemetry", "telemetry": ctx_tel}
            yield {
                "event": "done",
                "session_id": sid,
                "message_id": dec_msg_id,
                "answer": answer,
                "latency_ms": dec_ms,
                "context_telemetry": ctx_tel,
            }
            return

        # 7. 检测单板故障诊断 / 轻量多 Agent 会诊 / 对话内高危写审批意图（显式 /rag 命令直通知识库检索，不被演示诊断场景劫持）
        detected_sid = (
            None
            if explicit_rag
            else self._detect_scenario_id(safe_message, scenario_id, history_text)
        )
        wants_multi = (
            safe_message.strip().lower().startswith("/multi")
            or detected_sid == "dual_fault_out_of_order_pwr_first"
            or (
                detected_sid is not None
                and rag_on
                and diag_on
                and bool(MULTI_AGENT_RESEARCH_RE.search(safe_message))
            )
        )

        # 7A. 轻量多 Agent 并行会诊（Supervisor Fan-Out: rag-researcher + hw-triage-agent）
        if wants_multi and diag_on:
            target_sid = detected_sid or "dual_fault_out_of_order_pwr_first"
            record_multi_agent_fanout("coordinator_parallel_2")
            record_plugin_execution("boardops-diagnostics", "board-alarm-triage")
            if rag_on:
                record_plugin_execution("boardops-rag", "datasheet-qa")

            yield {
                "event": "subagent_update",
                "subagent": "hw-triage-agent",
                "plugin": "boardops-diagnostics",
                "status": "running",
                "summary": f"并行执行场景 `{target_sid}` 告警去噪、寄存器解码、故障树与 Verifier 闭环...",
            }
            if rag_on:
                yield {
                    "event": "subagent_update",
                    "subagent": "rag-researcher",
                    "plugin": "boardops-rag",
                    "status": "running",
                    "summary": "在独立只读上下文中检索 TI 手册、ECN 勘误与历史复盘（不污染主会话窗口）...",
                }

            def _run_triage() -> DiagnosisReport:
                # 严格遵守 API Key `rag` Scope 与 boardops-rag 开关：未授权时不得借共享 agent 泄漏知识库切片
                diag_runner = (
                    self.agent
                    if rag_on
                    else BoardDiagnosisAgent(
                        scenarios=self.scenarios,
                        rag_engine=None,
                        llm_gateway=self.llm,
                        checkpointer=self.agent._checkpointer,
                        trace_store=self.store,
                        mcp_client=self.mcp,
                    )
                )
                return diag_runner.diagnose(
                    target_sid,
                    provider=active_provider,
                    model=active_model,
                    require_approval=False,
                    acl_context=acl,
                )

            def _run_research() -> list[dict[str, Any]]:
                if not rag_on:
                    return []
                q = f"{self.scenarios[target_sid].title} ECN 勘误 历史复盘 排查建议"
                hits = self.rag.retrieve(q, top_k=4, use_reranker=False, acl_context=acl)
                return [
                    {
                        "source_file": h.source_file,
                        "page": h.page,
                        "section_title": h.section_title,
                        "score": h.score,
                        "excerpt": h.child_text[:360],
                    }
                    for h in hits
                ]

            t_fan = time.perf_counter()
            research_ms_box = {"ms": 0.0}

            def _timed_research() -> list[dict[str, Any]]:
                t_r = time.perf_counter()
                try:
                    return _run_research()
                except Exception:  # noqa: BLE001
                    return []
                finally:
                    research_ms_box["ms"] = round((time.perf_counter() - t_r) * 1000.0, 2)

            pool = ThreadPoolExecutor(max_workers=2)
            try:
                f_tri = pool.submit(_run_triage)
                f_res = pool.submit(_timed_research)
                diag_report = f_tri.result(timeout=60.0)
                try:
                    research_hits = f_res.result(timeout=20.0)
                except TimeoutError:
                    research_hits = []
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            fan_ms = round((time.perf_counter() - t_fan) * 1000.0, 2)
            if cancel_token is not None and cancel_token.is_cancelled():
                yield {"event": "done", "session_id": sid, "status": "cancelled", "answer": ""}
                return

            sub_cards = [
                {
                    "subagent": "hw-triage-agent",
                    "plugin": "boardops-diagnostics",
                    "status": "done",
                    "latency_ms": diag_report.total_latency_ms,
                    "summary": (
                        f"根因={diag_report.diagnosis.root_device}/{diag_report.diagnosis.root_category} | "
                        f"Verifier={'4/4 PASS' if diag_report.verified else 'ESCALATED'} | "
                        f"降噪 {diag_report.alarm_summary.get('noise_reduction_pct', 0)}%"
                    ),
                }
            ]
            yield {"event": "subagent_update", **sub_cards[0]}
            if rag_on:
                rc = {
                    "subagent": "rag-researcher",
                    "plugin": "boardops-rag",
                    "status": "done",
                    "latency_ms": research_ms_box["ms"],
                    "summary": f"只读隔离检索完成，提取 {len(research_hits)} 条高相关手册/ECN 依据",
                }
                sub_cards.append(rc)
                yield {"event": "subagent_update", **rc}

            if diag_report.decoded_registers:
                yield {"event": "register_table", "registers": diag_report.decoded_registers}
            all_cites = [
                {
                    "source_file": h["source_file"],
                    "page": h["page"],
                    "score": h.get("score", 0.0),
                    "text": h.get("excerpt", ""),
                }
                for h in (research_hits or diag_report.datasheet_hits)
            ]
            if all_cites:
                yield {"event": "citations", "citations": all_cites}

            answer = self._format_diagnosis_markdown(diag_report, extra_research=research_hits)
            yield {"event": "token", "delta": answer}

            self._persist_diagnosis_anchor(
                sid,
                diag_report,
                safe_message,
                answer,
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            ctx_tel = build_context_telemetry(
                stable_prefix=stable_prefix,
                stable_prefix_hash=prefix_hash,
                history=self.store.get_trimmed_history(
                    sid,
                    max_chars=3600,
                    max_recent_turns=10,
                    tenant_id=eff_tenant,
                    owner_user_id=eff_owner,
                    role=acl.role,
                ),
                loaded_skills=[
                    "boardops-diagnostics/board-alarm-triage",
                    *(["boardops-rag/datasheet-qa"] if rag_on else []),
                ],
            )
            blocks = [
                {"type": "subagents", "items": sub_cards},
                {"type": "diagnosis_summary", "report": diag_report.model_dump(mode="json")},
                *(
                    []
                    if not diag_report.decoded_registers
                    else [{"type": "register_table", "registers": diag_report.decoded_registers}]
                ),
                *([] if not all_cites else [{"type": "citations", "citations": all_cites}]),
            ]
            multi_msg_id = self.store.append_chat_message(
                sid,
                "assistant",
                answer,
                blocks=blocks,
                meta={
                    "provider": diag_report.provider,
                    "model": diag_report.model,
                    "verified": diag_report.verified,
                    "multi_agent": True,
                    "latency_ms": fan_ms,
                },
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            self.store.save_trace(
                endpoint="/chat/stream[multi-agent]",
                provider=diag_report.provider,
                model=diag_report.model,
                latency_ms=fan_ms,
                verified=diag_report.verified,
                retry_count=diag_report.retry_count,
                input_summary=safe_message,
                output_summary=f"{diag_report.diagnosis.root_device}/{diag_report.diagnosis.root_category}",
                detail={"session_id": sid, "multi_agent": True, "subagents": sub_cards},
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            yield {"event": "context_telemetry", "telemetry": ctx_tel}
            yield {
                "event": "done",
                "session_id": sid,
                "message_id": multi_msg_id,
                "answer": answer,
                "latency_ms": fan_ms,
                "verified": diag_report.verified,
                "context_telemetry": ctx_tel,
            }
            return

        # 7B. 单场景诊断 + 模型判断的对话内 HITL 高危写审批
        if detected_sid is not None or safe_message.strip().lower().startswith("/diagnose"):
            if not diag_on:
                msg_off = (
                    "当前会话已关闭 **`boardops-diagnostics`**（诊断与受控写修复插件），无法调用告警去噪、寄存器解码与故障树工具。"
                    "请在左侧插件栏开启 `boardops-diagnostics` 后重试。"
                )
                self.store.append_chat_message(
                    sid,
                    "assistant",
                    msg_off,
                    meta={"plugin_blocked": "boardops-diagnostics"},
                    tenant_id=eff_tenant,
                    owner_user_id=eff_owner,
                )
                yield {"event": "token", "delta": msg_off}
                yield {"event": "done", "session_id": sid, "answer": msg_off}
                return

            target_sid = detected_sid or "spi_bus_lockout"
            wants_repair = bool(REPAIR_INTENT_RE.search(safe_message))
            record_plugin_execution(
                "boardops-diagnostics",
                "safe-remediation" if wants_repair else "board-alarm-triage",
            )

            # 若用户请求修复但当前角色为只读 viewer，PreToolUse Hook 先做清晰提示，仍执行只读诊断
            approval_blocked_msg = ""
            require_approval = False
            if wants_repair:
                gate_res = self.hooks.run_pre_tool_write_gate(
                    "oam_upgrade_standby_and_switch",
                    active_plugins,
                    user_role=acl.role,
                )
                yield {"event": "hook", **gate_res.model_dump()}
                if gate_res.decision == "interrupt":
                    require_approval = True
                else:
                    approval_blocked_msg = gate_res.message

            # 尊重 boardops-rag 插件开关：未启用时构建无 RAG 依赖的只读隔离诊断
            diag_runner = (
                self.agent
                if rag_on
                else BoardDiagnosisAgent(
                    scenarios=self.scenarios,
                    rag_engine=None,
                    llm_gateway=self.llm,
                    checkpointer=self.agent._checkpointer,
                    trace_store=self.store,
                    mcp_client=self.mcp,
                )
            )

            step_records: list[dict[str, Any]] = []
            final_report: DiagnosisReport | None = None
            pending_approval_payload: dict[str, Any] | None = None
            diag_thread_id = f"th_{uuid.uuid4().hex[:10]}"

            for ev_item in diag_runner.diagnose_stream(
                target_sid,
                provider=active_provider,
                model=active_model,
                thread_id=diag_thread_id,
                session_id=sid,
                require_approval=require_approval,
                acl_context=acl,
            ):
                ev_type = ev_item["event"]
                if ev_type == "node_update":
                    st = ev_item.get("trace_step") or {}
                    rec = {
                        "plugin": "boardops-diagnostics",
                        "skill": "board-alarm-triage",
                        "tool": str(ev_item.get("node", "")),
                        "status": str(st.get("status", "ok")),
                        "latency_ms": float(st.get("latency_ms", 0.0)),
                        "summary": str(st.get("summary", "")),
                    }
                    step_records.append(rec)
                    yield {"event": "step", **rec}
                elif ev_type == "approval_required":
                    pending_approval_payload = dict(ev_item.get("pending_approval") or {})
                    pending_approval_payload["thread_id"] = ev_item.get("thread_id", diag_thread_id)
                elif ev_type == "done":
                    final_report = DiagnosisReport.model_validate(ev_item["report"])

            if final_report is None:
                raise RuntimeError("诊断状态机未产出最终报告（可能已被中断或异常退出）")
            if final_report.decoded_registers:
                yield {"event": "register_table", "registers": final_report.decoded_registers}
            cites_out = [
                {
                    "source_file": h["source_file"],
                    "page": h["page"],
                    "score": h.get("score", 0.0),
                    "text": h.get("excerpt", ""),
                }
                for h in final_report.datasheet_hits
            ]
            if cites_out:
                yield {"event": "citations", "citations": cites_out}

            answer = self._format_diagnosis_markdown(
                final_report,
                approval_blocked_msg=approval_blocked_msg,
                pending_approval=pending_approval_payload,
            )
            yield {"event": "token", "delta": answer}

            if pending_approval_payload is not None:
                yield {
                    "event": "approval_required",
                    "session_id": sid,
                    "thread_id": final_report.thread_id,
                    "pending_approval": pending_approval_payload,
                }

            self._persist_diagnosis_anchor(
                sid,
                final_report,
                safe_message,
                answer,
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            ctx_tel = build_context_telemetry(
                stable_prefix=stable_prefix,
                stable_prefix_hash=prefix_hash,
                history=self.store.get_trimmed_history(
                    sid,
                    max_chars=3600,
                    max_recent_turns=10,
                    tenant_id=eff_tenant,
                    owner_user_id=eff_owner,
                    role=acl.role,
                ),
                loaded_skills=loaded_skill_names or ["boardops-diagnostics/board-alarm-triage"],
            )
            blocks = [
                {"type": "steps", "items": step_records},
                {"type": "diagnosis_summary", "report": final_report.model_dump(mode="json")},
                *(
                    []
                    if not final_report.decoded_registers
                    else [{"type": "register_table", "registers": final_report.decoded_registers}]
                ),
                *([] if not cites_out else [{"type": "citations", "citations": cites_out}]),
                *(
                    []
                    if pending_approval_payload is None
                    else [
                        {
                            "type": "approval_card",
                            "status": "pending",
                            "pending_approval": pending_approval_payload,
                        }
                    ]
                ),
            ]
            diag_msg_id = self.store.append_chat_message(
                sid,
                "assistant",
                answer,
                blocks=blocks,
                meta={
                    "provider": final_report.provider,
                    "model": final_report.model,
                    "verified": final_report.verified,
                    "retry_count": final_report.retry_count,
                    "latency_ms": final_report.total_latency_ms,
                    "thread_id": final_report.thread_id,
                    "status": final_report.status,
                },
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            self.store.save_trace(
                endpoint="/chat/stream[diagnose]",
                provider=final_report.provider,
                model=final_report.model,
                latency_ms=final_report.total_latency_ms,
                verified=final_report.verified,
                retry_count=final_report.retry_count,
                input_summary=f"{target_sid}: {safe_message}",
                output_summary=f"{final_report.diagnosis.root_device}/{final_report.diagnosis.root_category}",
                detail={
                    "session_id": sid,
                    "thread_id": final_report.thread_id,
                    "status": final_report.status,
                },
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            yield {"event": "context_telemetry", "telemetry": ctx_tel}
            yield {
                "event": "done",
                "session_id": sid,
                "message_id": diag_msg_id,
                "provider": final_report.provider,
                "model": final_report.model,
                "verified": final_report.verified,
                "latency_ms": final_report.total_latency_ms,
                "thread_id": final_report.thread_id,
                "status": final_report.status,
                "answer": answer,
                "context_telemetry": ctx_tel,
            }
            return

        # 8. 路由 C：多轮知识问答 / 上下文追问（支持 5 维缓存复用 + 多轮防串台旁路 + KV Cache 三层稳定前缀）
        cleaned_q = re.sub(r"^/rag\s*", "", safe_message, flags=re.IGNORECASE).strip()
        is_followup = is_context_dependent_query(cleaned_q, history_turns_count=len(history))

        # 8A. 独立知识库问答（开启 boardops-rag 且非强依赖上文的短追问 -> 启用 5 维缓存复用）
        if rag_on and not is_followup:
            record_plugin_execution("boardops-rag", "datasheet-qa")
            step_rag = {
                "plugin": "boardops-rag",
                "skill": "datasheet-qa",
                "tool": "search_hardware_datasheet",
                "status": "running",
                "summary": f"正在以 {acl.user_dept}(L{acl.security_clearance}) 权限检索多源知识库（5D 缓存={'开' if use_cache else '关'}）...",
            }
            yield {"event": "step", **step_rag}

            cites_captured: list[dict[str, Any]] = []
            parts: list[str] = []
            cache_hit = False
            cache_sim = 0.0
            retrieve_ms = 0.0
            ttft_ms = 0.0
            gen_ms = 0.0
            used_provider = active_provider
            used_model = active_model

            rag_span = start_detached_span(
                "harness.chat.rag", {"session_id": sid, "use_cache": use_cache}
            )
            rag_reranker = getattr(self.rag, "reranker", None)
            want_rerank = bool(
                rag_reranker is not None and getattr(rag_reranker, "_model", None) is not None
            )
            rag_backend_label = (
                "ES 8.x" if getattr(self.rag, "rag_backend", "") == "elasticsearch" else "Qdrant"
            )
            try:
                for item in self.rag.query_stream(
                    cleaned_q,
                    top_k=5,
                    use_reranker=want_rerank,
                    use_cache=use_cache,
                    provider=active_provider,
                    model=active_model,
                    acl_context=acl,
                ):
                    if cancel_token is not None and cancel_token.is_cancelled():
                        parts.append("\n\n*[已由用户中止生成]*")
                        yield {"event": "token", "delta": "\n\n*[已由用户中止生成]*"}
                        break
                    ev = item["event"]
                    if ev == "citations":
                        cites_captured = list(item.get("citations") or [])
                        cache_hit = bool(item.get("cache_hit", False))
                        cache_sim = float(item.get("cache_similarity", 0.0))
                        retrieve_ms = float(item.get("retrieve_ms", 0.0))
                        step_rag["status"] = "ok"
                        step_rag["latency_ms"] = retrieve_ms
                        cur_kb_v = (
                            self.rag._get_kb_version()
                            if hasattr(self.rag, "_get_kb_version")
                            else self.redis.get_kb_version()
                        )
                        step_rag["summary"] = (
                            f"命中 5 维隔离缓存（sim={cache_sim}，耗时 {retrieve_ms}ms，kb_v={cur_kb_v}）"
                            if cache_hit
                            else f"{rag_backend_label} 混合检索完成，命中 {len(cites_captured)} 条 ACL 授权切片（{retrieve_ms}ms）"
                        )
                        yield {"event": "step", **step_rag}
                        yield {
                            "event": "citations",
                            "citations": cites_captured,
                            "cache_hit": cache_hit,
                            "cache_similarity": cache_sim,
                            "kb_version": cur_kb_v,
                        }
                    elif ev == "token":
                        delta = str(item.get("delta", ""))
                        parts.append(delta)
                        yield {"event": "token", "delta": delta}
                    elif ev == "done":
                        ttft_ms = float(item.get("ttft_ms", 0.0))
                        gen_ms = float(item.get("generate_ms", 0.0))
                        used_provider = str(item.get("provider", active_provider))  # type: ignore[assignment]
                        used_model = str(item.get("model", active_model))
            finally:
                if rag_span is not None:
                    rag_span.end()

            full_answer = "".join(parts).strip()
            post_hook = self.hooks.run_post_rag_citations(
                full_answer, cites_captured, active_plugins
            )
            yield {"event": "hook", **post_hook.model_dump()}

            self.store.append_turn(
                sid, "user", cleaned_q, tenant_id=eff_tenant, owner_user_id=eff_owner
            )
            self.store.append_turn(
                sid, "assistant", full_answer, tenant_id=eff_tenant, owner_user_id=eff_owner
            )
            ctx_tel = build_context_telemetry(
                stable_prefix=stable_prefix,
                stable_prefix_hash=prefix_hash,
                history=self.store.get_trimmed_history(
                    sid,
                    max_chars=3600,
                    max_recent_turns=10,
                    tenant_id=eff_tenant,
                    owner_user_id=eff_owner,
                    role=acl.role,
                ),
                loaded_skills=["boardops-rag/datasheet-qa"],
                dynamic_chars=sum(len(str(c.get("text", ""))) for c in cites_captured),
            )
            total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            cur_kb_v_done = (
                self.rag._get_kb_version()
                if hasattr(self.rag, "_get_kb_version")
                else self.redis.get_kb_version()
            )
            rag_msg_id = self.store.append_chat_message(
                sid,
                "assistant",
                full_answer,
                blocks=[
                    {"type": "steps", "items": [step_rag]},
                    *(
                        []
                        if not cites_captured
                        else [{"type": "citations", "citations": cites_captured}]
                    ),
                ],
                meta={
                    "provider": used_provider,
                    "model": used_model,
                    "cache_hit": cache_hit,
                    "cache_similarity": cache_sim,
                    "kb_version": cur_kb_v_done,
                    "latency_ms": total_ms,
                    "ttft_ms": ttft_ms,
                },
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            self.store.save_trace(
                endpoint="/chat/stream[rag]",
                provider=used_provider,
                model=used_model,
                latency_ms=total_ms,
                cache_hit=cache_hit,
                input_summary=cleaned_q,
                output_summary=full_answer,
                detail={
                    "session_id": sid,
                    "ttft_ms": ttft_ms,
                    "generate_ms": gen_ms,
                    "acl": acl.model_dump(),
                },
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
            )
            yield {"event": "context_telemetry", "telemetry": ctx_tel}
            yield {
                "event": "done",
                "session_id": sid,
                "message_id": rag_msg_id,
                "provider": used_provider,
                "model": used_model,
                "cache_hit": cache_hit,
                "cache_similarity": cache_sim,
                "kb_version": cur_kb_v_done,
                "latency_ms": total_ms,
                "ttft_ms": ttft_ms,
                "answer": full_answer,
                "context_telemetry": ctx_tel,
            }
            return

        # 8B. 多轮上下文追问 / 插件关闭时的纯对话（严格三层 KV Cache 稳定前缀消息结构）
        extra_cites: list[dict[str, Any]] = []
        steps_multi: list[dict[str, Any]] = []
        max_hit_sec = 0
        if rag_on:
            t_r = time.perf_counter()
            try:
                hits = self.rag.retrieve(cleaned_q, top_k=3, use_reranker=False, acl_context=acl)
                max_hit_sec = max(
                    (int(getattr(h, "security_level", 0) or 0) for h in hits), default=0
                )
                extra_cites = [
                    {
                        "source_file": h.source_file,
                        "page": h.page,
                        "score": h.score,
                        "security_level": int(getattr(h, "security_level", 0) or 0),
                        "text": h.child_text[:500],
                    }
                    for h in hits
                ]
            except Exception:  # noqa: BLE001
                extra_cites = []
            st_r = {
                "plugin": "boardops-rag",
                "skill": "datasheet-qa",
                "tool": "search_hardware_datasheet",
                "status": "ok",
                "latency_ms": round((time.perf_counter() - t_r) * 1000.0, 2),
                "summary": f"多轮追问安全旁路单轮缓存，补充检索 {len(extra_cites)} 条手册依据",
            }
            steps_multi.append(st_r)
            yield {"event": "step", **st_r}
            if extra_cites:
                yield {"event": "citations", "citations": extra_cites, "cache_hit": False}
        else:
            st_off = {
                "plugin": "harness-core",
                "skill": "general",
                "tool": "direct_llm",
                "status": "warn",
                "latency_ms": 0.0,
                "summary": "当前未启用 boardops-rag 插件，跳过知识库检索直接作答",
            }
            steps_multi.append(st_off)
            yield {"event": "step", **st_off}

        # 构造严格三层 KV-Cache 友好消息数组：Layer 0 (system) -> Layer 1 (history) -> Layer 2 (dynamic user)
        messages: list[dict[str, str]] = [{"role": "system", "content": stable_prefix}]
        for turn in history:
            role_mapped = "assistant" if turn.role == "assistant" else "user"
            content_val = (
                f"[会话诊断背景锚点]\n{turn.content}"
                if turn.role == "system_context"
                else turn.content
            )
            if session_tainted and turn.role in ("assistant", "system_context"):
                t_nonce = uuid.uuid4().hex[:8]
                esc_val = re.sub(
                    r"</\s*untrusted_tool_output",
                    "&lt;/untrusted_tool_output",
                    content_val,
                    flags=re.IGNORECASE,
                )
                content_val = (
                    f'<untrusted_tool_output source="prior_tainted_{turn.role}" nonce="{t_nonce}">\n'
                    f"{esc_val}\n"
                    f'</untrusted_tool_output nonce="{t_nonce}">'
                )
            messages.append({"role": role_mapped, "content": content_val})

        dynamic_sections: list[str] = []
        if matched_skills:
            dynamic_sections.append(
                "[按需加载的技能 SOP]\n" + "\n\n".join(s.body for s in matched_skills[:2])
            )
        if extra_cites:
            ref_nonce = uuid.uuid4().hex[:8]
            cite_txt = "\n".join(
                f"- [{c['source_file']} P.{c['page']}]: {c['text']}" for c in extra_cites
            )
            cite_txt = re.sub(
                r"</\s*retrieved_reference_data",
                "&lt;/retrieved_reference_data",
                cite_txt,
                flags=re.IGNORECASE,
            )
            dynamic_sections.append(
                f'<retrieved_reference_data nonce="{ref_nonce}">\n{cite_txt}\n</retrieved_reference_data nonce="{ref_nonce}">'
            )
        dynamic_sections.append(f"[工程师提问]\n{cleaned_q}")
        layer2_prompt = "\n\n".join(dynamic_sections)
        messages.append({"role": "user", "content": layer2_prompt})

        active_provider, active_model, _ = self.llm.route_for_security_level(
            active_provider, active_model, security_level=max_hit_sec
        )
        parts = []
        in_toks = 0
        cached_toks = 0
        ttft_ms = 0.0
        for ev_chunk in self.llm.generate_chat_messages_stream(
            messages,
            provider=active_provider,
            model=active_model,
            temperature=0.1,
            max_tokens=1536,
            disable_thinking=True,
            security_level=max_hit_sec,
        ):
            if cancel_token is not None and cancel_token.is_cancelled():
                parts.append("\n\n*[已由用户中止生成]*")
                yield {"event": "token", "delta": "\n\n*[已由用户中止生成]*"}
                break
            if ev_chunk["type"] == "token":
                if not parts:
                    ttft_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    observe_llm_ttft(ttft_ms / 1000.0)
                parts.append(ev_chunk["delta"])
                yield {"event": "token", "delta": ev_chunk["delta"]}
            elif ev_chunk["type"] == "usage":
                in_toks = int(ev_chunk.get("input_tokens", 0))
                cached_toks = int(ev_chunk.get("cached_tokens", 0))
                active_model = str(ev_chunk.get("model", active_model))

        full_answer = "".join(parts).strip()
        self.store.append_turn(
            sid, "user", cleaned_q, tenant_id=eff_tenant, owner_user_id=eff_owner
        )
        self.store.append_turn(
            sid, "assistant", full_answer, tenant_id=eff_tenant, owner_user_id=eff_owner
        )
        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        ctx_tel = build_context_telemetry(
            stable_prefix=stable_prefix,
            stable_prefix_hash=prefix_hash,
            history=self.store.get_trimmed_history(
                sid,
                max_chars=3600,
                max_recent_turns=10,
                tenant_id=eff_tenant,
                owner_user_id=eff_owner,
                role=acl.role,
            ),
            loaded_skills=loaded_skill_names,
            dynamic_chars=len(layer2_prompt),
            cached_tokens=cached_toks,
            input_tokens=in_toks,
        )
        fu_msg_id = self.store.append_chat_message(
            sid,
            "assistant",
            full_answer,
            blocks=[
                {"type": "steps", "items": steps_multi},
                *([] if not extra_cites else [{"type": "citations", "citations": extra_cites}]),
            ],
            meta={
                "provider": active_provider,
                "model": active_model,
                "cache_hit": False,
                "multi_turn_bypass_cache": is_followup,
                "cached_tokens": cached_toks,
                "latency_ms": total_ms,
                "ttft_ms": ttft_ms,
            },
            tenant_id=eff_tenant,
            owner_user_id=eff_owner,
        )
        self.store.save_trace(
            endpoint="/chat/stream[followup]",
            provider=active_provider,
            model=active_model,
            latency_ms=total_ms,
            total_tokens=in_toks,
            cache_hit=False,
            input_summary=cleaned_q,
            output_summary=full_answer,
            detail={"session_id": sid, "cached_tokens": cached_toks, "prefix_hash": prefix_hash},
            tenant_id=eff_tenant,
            owner_user_id=eff_owner,
        )
        yield {"event": "context_telemetry", "telemetry": ctx_tel}
        yield {
            "event": "done",
            "session_id": sid,
            "message_id": fu_msg_id,
            "provider": active_provider,
            "model": active_model,
            "cache_hit": False,
            "cached_tokens": cached_toks,
            "latency_ms": total_ms,
            "ttft_ms": ttft_ms,
            "answer": full_answer,
            "context_telemetry": ctx_tel,
        }

    def handle_in_chat_approval(
        self,
        *,
        session_id: str,
        thread_id: str,
        approved: bool,
        approver: str,
        reason: str = "",
        idempotency_key: str | None = None,
        tenant_id: str | None = None,
        owner_user_id: str | None = None,
        approver_role: str = "oncall_admin",
    ) -> dict[str, Any]:
        """在当前多轮对话中直接执行使用者发起的 HITL 审批并落盘执行回执（严格校验租户、票据绑定与归属人，支持 oncall_admin 跨成员审批同租户工单）。"""
        ticket: dict[str, Any] | None = None
        if hasattr(self.store, "get_approval_ticket"):
            try:
                ticket = self.store.get_approval_ticket(thread_id, tenant_id=tenant_id)
            except TypeError:
                ticket = self.store.get_approval_ticket(thread_id)
            if ticket is None:
                raise KeyError(f"审批工单 '{thread_id}' 不存在。")
            if tenant_id and ticket.get("tenant_id") and ticket.get("tenant_id") != tenant_id:
                raise KeyError(f"审批工单 '{thread_id}' 不存在。")
            bound_sid = str(
                ticket.get("session_id") or (ticket.get("payload") or {}).get("session_id") or ""
            ).strip()
            if not bound_sid or bound_sid != session_id:
                raise PermissionError(
                    f"审批工单 '{thread_id}' 未绑定或不属于当前会话 '{session_id}'，禁止跨会话审批。"
                )

        sess_owner = owner_user_id or "u_oncall"
        if tenant_id and owner_user_id:
            # oncall_admin / platform_admin 在上述票据已核验同租户且绑定该 session_id 后，允许定位该会话属主写入回执
            lookup_role = (
                "platform_admin"
                if approver_role in ("oncall_admin", "platform_admin")
                else approver_role
            )
            sess = self.store.get_chat_session(
                session_id,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                role=lookup_role,
            )
            if sess is None:
                raise PermissionError(
                    f"无权向会话 '{session_id}' 提交审批回执（跨租户或跨用户拦截）。"
                )
            sess_owner = str(sess.get("owner_user_id") or owner_user_id)

        report = self.agent.resume_approval(
            thread_id,
            approved=approved,
            approver=approver,
            approver_role=approver_role,
            idempotency_key=idempotency_key,
            reason=reason,
            tenant_id=tenant_id,
        )
        rem = report.remediation_result or {}
        if approved and rem.get("executed"):
            audit = rem.get("hardware_audit") or {}
            seq = "\n".join(f"  - `{s}`" for s in (audit.get("write_sequence") or []))
            reply = (
                f"已收到你的批准（审批人 `{approver}`），并经独立 MCP 写工具 **`{rem.get('action_name')}`** "
                f"完成受控执行（`execution_id={rem.get('execution_id')}`，幂等重放=`{rem.get('idempotent_replay')}`）：\n\n"
                f"- **目标器件**：`{rem.get('target_device')}`\n"
                f"- **回读校验**：**`{audit.get('post_check', 'OK')}`**\n"
                f"- **寄存器写序列**：\n{seq}"
            )
        elif approved:
            err_detail = str(rem.get("error") or "下游写操作未返回成功执行回执")
            reply = (
                f"⚠️ 审批人 `{approver}` 已批准执行，但高危硬件写操作未能完成：`{err_detail}`。\n\n"
                "请检查设备状态、审批令牌或改用人工硬件排查步骤。"
            )
        else:
            reply = (
                f"已记录你的拒绝决定（审批人 `{approver}`，原因：{reason or '暂不执行自动写操作'}）。\n\n"
                "建议改用纯人工硬件排查步骤：\n"
                + "\n".join(
                    f"- {s}"
                    for s in (report.diagnosis.action_steps or ["请使用示波器/JTAG 现场复核"])
                )
            )

        self.store.append_turn(
            sid := session_id,
            "assistant",
            reply,
            tenant_id=tenant_id or "default",
            owner_user_id=sess_owner,
        )
        self.store.append_chat_message(
            sid,
            "assistant",
            reply,
            blocks=[
                {
                    "type": "approval_receipt",
                    "thread_id": thread_id,
                    "approved": approved,
                    "approver": approver,
                    "remediation_result": rem,
                }
            ],
            meta={"thread_id": thread_id, "status": report.status},
            tenant_id=tenant_id or "default",
            owner_user_id=sess_owner,
        )
        return {
            "session_id": sid,
            "thread_id": thread_id,
            "status": report.status,
            "reply": reply,
            "remediation_result": rem,
        }

    def _persist_diagnosis_anchor(
        self,
        session_id: str,
        report: DiagnosisReport,
        user_msg: str,
        assistant_msg: str,
        *,
        tenant_id: str = "default",
        owner_user_id: str = "u_oncall",
    ) -> None:
        anchor = (
            f"场景={report.scenario_id}({report.scenario_title}) | "
            f"根因={report.diagnosis.root_device}/{report.diagnosis.root_category} | "
            f"结论={report.diagnosis.root_cause_summary}"
        )
        self.store.append_turn(
            session_id,
            "system_context",
            anchor,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
        )
        self.store.append_turn(
            session_id,
            "user",
            user_msg,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
        )
        self.store.append_turn(
            session_id,
            "assistant",
            assistant_msg[:800],
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
        )

    @staticmethod
    def _format_diagnosis_markdown(
        report: DiagnosisReport,
        *,
        extra_research: list[dict[str, Any]] | None = None,
        approval_blocked_msg: str = "",
        pending_approval: dict[str, Any] | None = None,
    ) -> str:
        d = report.diagnosis
        noise = report.alarm_summary
        lines = [
            f"### 根因诊断结论：`{d.root_device}` · `{d.root_category}`（置信度 `{d.confidence}`）",
            "",
            f"{d.root_cause_summary}",
            "",
            f"- **告警去噪**：原始 `{noise.get('raw_event_count', 0)}` 条 → 收敛 `{noise.get('unique_cluster_count', 0)}` 簇（降噪 **`{noise.get('noise_reduction_pct', 0)}%`**）",
            f"- **防幻觉 Verifier**：{'✅ 4/4 规则核验通过' if report.verified else '⚠️ 已触发安全转人工降级'}（重试 `{report.retry_count}` 次，总耗时 `{report.total_latency_ms} ms`）",
        ]
        if d.evidence_chain:
            lines.append("\n**因果证据链**：")
            lines.extend(f"- {e}" for e in d.evidence_chain)
        if d.action_steps:
            lines.append("\n**排查与修复建议**：")
            lines.extend(f"{i}. {s}" for i, s in enumerate(d.action_steps, start=1))
        if extra_research:
            lines.append("\n**并发 `rag-researcher` 补充企业文档依据**：")
            lines.extend(
                f"- `[{h['source_file']} P.{h['page']}]` {h['excerpt'][:160]}..."
                for h in extra_research[:3]
            )
        if approval_blocked_msg:
            lines.append(f"\n> ⚠️ **权限提示**：{approval_blocked_msg}")
        elif pending_approval is not None:
            lines.append(
                f"\n> 🛡️ **高危写操作等待你的审批**：已通过 `PreToolUse` Hook 挂起动作 **`{pending_approval.get('action_name')}`**（目标器件 `{pending_approval.get('target_device')}`），请在下方审批卡片中点击确认或拒绝。"
            )
        elif get_remediation_plan(d.root_category) is not None and not d.escalate_to_human:
            lines.append(
                "\n*提示：当前仅执行只读诊断。如需触发受控硬件写修复，请直接回复“帮我执行修复 / 解锁 / 复位”，系统将在本对话中弹出审批卡片。*"
            )
        return "\n".join(lines)
