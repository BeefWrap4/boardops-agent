"""统一大模型网关：封装本地私有化推理（Ollama/vLLM）与云端 Gemini Interactions API。"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator
from typing import Any, Literal

from google import genai
from google.genai import _interactions_errors
from openai import OpenAI
from pydantic import BaseModel, Field

from boardops.config import Settings, get_settings
from boardops.ops.guardrails import redact_sensitive_info
from boardops.ops.telemetry import observe_kv_cache_tokens

logger = logging.getLogger(__name__)

# 允许的模型后端类型枚举（类似 C 中的 enum）
ProviderName = Literal["local", "gemini"]


def extract_interaction_text(interaction: Any) -> str:
    """兼容提取 Gemini Interactions API 返回的全部正文文本。

    说明：在多模态或思考模型响应中，`ModelOutputStep.content` 可能包含多个 `TextContent` 块
    （例如正文块 + 末尾换行块 `\\n`），此时 `interaction.output_text` 可能仅反映最后一个块；
    因此优先拼接所有 `model_output` 步骤的 `text` 内容，再兜底 `interaction.output_text`。
    """
    parts: list[str] = []
    for step in getattr(interaction, "steps", None) or []:
        if getattr(step, "type", None) != "model_output":
            continue
        content = getattr(step, "content", None)
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                txt = getattr(item, "text", None)
                if txt:
                    parts.append(str(txt))
        elif content is not None:
            txt = getattr(content, "text", None)
            if txt:
                parts.append(str(txt))
    joined = "".join(parts).strip()
    if joined:
        return joined
    return (getattr(interaction, "output_text", None) or "").strip()


class LLMResponse(BaseModel):
    """统一的大模型返回结构体：抹平本地与云端 SDK 的字段差异，方便统一监控耗时、降级与 Token。"""

    text: str
    provider: ProviderName
    model: str
    latency_ms: float
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0  # 命中长上下文缓存（Context Caching）的 Token 数
    total_tokens: int = 0
    fallback_used: bool = False  # 是否触发了主备模型自动降级
    redacted_tags: list[str] = Field(default_factory=list)  # 外发云端前触发的脱敏标签


class DecisionScore(BaseModel):
    """Gemini Decisions API 返回的校准概率评分（用于自动化评测打分，无输出 Token 开销）。"""

    question_key: str
    probability_yes: float = Field(ge=0.0, le=1.0)  # 模型判定为“是”的校准概率
    confidence: float = Field(ge=0.0, le=1.0)       # 判定置信度


class LLMGateway:
    """统一模型网关：业务层只调用本类，不关心底层是本地 Ollama/vLLM 还是云端 Gemini。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        # 懒加载客户端指针：真正发请求时才初始化连接，避免无网络/未填 Key 时启动即报错
        self._local_client: OpenAI | None = None
        self._gemini_client: genai.Client | None = None
        self._gemini_beta_client: genai.Client | None = None

    def _get_local_client(self) -> OpenAI:
        """获取本地 OpenAI 兼容客户端（用于连接 Ollama 或 vLLM）。"""
        if self._local_client is None:
            self._local_client = OpenAI(
                base_url=self.settings.local_llm_base_url,
                api_key=self.settings.local_llm_api_key,
            )
        return self._local_client

    def _get_gemini_client(self) -> genai.Client:
        """获取 Gemini v1 正式版客户端（用于 Interactions API 文本/多模态调用）。"""
        if not self.settings.gemini_api_key:
            raise ValueError(
                "未配置 GEMINI_API_KEY。请在 .env 中填入 AI Studio Key，"
                "或切换 provider='local' 使用本地 Ollama/vLLM 私有化推理。"
            )
        if self._gemini_client is None:
            self._gemini_client = genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options={"timeout": 90_000},
            )
        return self._gemini_client

    def _get_gemini_beta_client(self) -> genai.Client:
        """获取 Gemini v1beta 客户端（Decisions API 校准评分接口需要 v1beta）。"""
        if not self.settings.gemini_api_key:
            raise ValueError("调用 Gemini Decisions API 需要配置 GEMINI_API_KEY。")
        if self._gemini_beta_client is None:
            self._gemini_beta_client = genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options={"api_version": "v1beta", "timeout": 60_000},
            )
        return self._gemini_beta_client

    def generate(
        self,
        prompt: str,
        *,
        system_instruction: str = "",
        provider: ProviderName | None = None,
        model: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
        cached_content: str | None = None,
        json_mode: bool = False,
        disable_thinking: bool = False,
    ) -> LLMResponse:
        """执行文本生成：支持运行时动态切换本地私有模型或云端 Gemini 模型（含结构化 JSON 模式）。"""
        active_provider: ProviderName = provider or self.settings.default_llm_provider
        t0 = time.perf_counter()

        # 分支 1：本地私有化推理（支持超时控制 + 主备模型自动降级 Fallback）
        if active_provider == "local":
            active_model = model or self.settings.local_llm_model
            messages: list[dict[str, str]] = []
            if system_instruction:
                messages.append({"role": "system", "content": system_instruction})
            messages.append({"role": "user", "content": prompt})

            def _call_local(target_model: str) -> Any:
                msgs = [dict(m) for m in messages]
                local_kwargs: dict[str, Any] = {
                    "model": target_model,
                    "messages": msgs,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "timeout": self.settings.llm_timeout_sec,
                }
                if json_mode:
                    local_kwargs["response_format"] = {"type": "json_object"}
                if disable_thinking:
                    if "qwen3" in target_model.lower():
                        msgs[-1]["content"] = f"/no_think\n{msgs[-1]['content']}"
                    local_kwargs["extra_body"] = {"think": False}
                return self._get_local_client().chat.completions.create(**local_kwargs)

            fallback_used = False
            try:
                resp = _call_local(active_model)
            except Exception as primary_exc:
                fb_model = self.settings.local_fallback_model
                if fb_model and fb_model != active_model:
                    logger.warning(
                        "主模型 %s 调用失败 (%s)，自动触发熔断降级至备用模型 %s",
                        active_model,
                        primary_exc,
                        fb_model,
                    )
                    active_model = fb_model
                    fallback_used = True
                    resp = _call_local(active_model)
                else:
                    raise

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            usage = resp.usage
            prompt_toks = getattr(usage, "prompt_tokens", 0) or 0
            details = getattr(usage, "prompt_tokens_details", None)
            cached_toks = int(getattr(details, "cached_tokens", 0) or 0) if details else 0
            observe_kv_cache_tokens(prompt_toks, cached_toks)
            raw_text = (resp.choices[0].message.content or "").strip()
            # 清理思考模型可能残留的 <think>...</think> 块，保证前端与评测看到干净正文
            text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()
            return LLMResponse(
                text=text,
                provider="local",
                model=active_model,
                latency_ms=round(elapsed_ms, 2),
                input_tokens=prompt_toks,
                output_tokens=getattr(usage, "completion_tokens", 0) or 0,
                cached_tokens=cached_toks,
                total_tokens=getattr(usage, "total_tokens", 0) or 0,
                fallback_used=fallback_used,
            )

        # 分支 2：云端 Gemini Interactions API（外发前自动执行敏感 IP/MAC/SN/密钥脱敏）
        safe_prompt, redacted_tags = redact_sensitive_info(prompt)
        active_model = model or self.settings.gemini_model
        gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            # Gemini 4 思考 token (total_thought_tokens) 也计入 max_output_tokens，预留 4096 余量防止正文被截断为空
            "max_output_tokens": max(max_tokens, 4096) if active_model.startswith("gemini-4") else max_tokens,
        }
        # Gemini 4 Hydrogen/Neon 默认 thinking_level="high"，在线低延迟 RAG/QA 下调为 "low" 显著降延迟与 Token 消耗
        if disable_thinking and active_model.startswith("gemini-4"):
            gen_cfg["thinking_level"] = "low"
        kwargs: dict[str, Any] = {
            "model": active_model,
            "input": safe_prompt,
            "store": False,
            "generation_config": gen_cfg,
        }
        if json_mode:
            # Gemini Interactions v1 要求 response_mime_type 与 response_format 成对提供；
            # 通用 JSON 模式通过指令强化 + 下游 Pydantic 强校验保证稳定性与兼容性
            kwargs["input"] = f"{safe_prompt}\n\n请仅输出单个严格合法的 JSON 对象，不要附加额外解释。"
        if system_instruction:
            kwargs["system_instruction"] = system_instruction
        if cached_content:
            kwargs["cached_content"] = cached_content

        # 针对免费/高峰期偶发 503/429 抖动做有限次指数退避重试
        gemini_client = self._get_gemini_client()
        interaction = None
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                interaction = gemini_client.interactions.create(**kwargs)
                break
            except _interactions_errors.APIStatusError as exc:
                if getattr(exc, "status_code", 0) in (429, 503) and attempt < 2:
                    last_exc = exc
                    wait_s = 3.0 * (attempt + 1)
                    logger.warning("Gemini API 瞬时限流/过载 (%s)，%.1fs 后重试...", exc.status_code, wait_s)
                    time.sleep(wait_s)
                    continue
                raise
        if interaction is None and last_exc is not None:
            raise last_exc
        assert interaction is not None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        usage = interaction.usage
        in_toks = getattr(usage, "total_input_tokens", 0) or 0
        cached_toks = getattr(usage, "total_cached_tokens", 0) or 0
        observe_kv_cache_tokens(in_toks, cached_toks)
        return LLMResponse(
            text=extract_interaction_text(interaction),
            provider="gemini",
            model=active_model,
            latency_ms=round(elapsed_ms, 2),
            input_tokens=in_toks,
            output_tokens=getattr(usage, "total_output_tokens", 0) or 0,
            cached_tokens=cached_toks,
            total_tokens=getattr(usage, "total_tokens", 0) or 0,
            redacted_tags=redacted_tags,
        )

    def generate_stream(
        self,
        prompt: str,
        *,
        system_instruction: str = "",
        provider: ProviderName | None = None,
        model: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1536,
        disable_thinking: bool = True,
    ) -> Iterator[str]:
        """真流式 Token 生成器（同时支持本地 Ollama/vLLM 与 Gemini Interactions API SSE 流式输出）。"""
        active_provider: ProviderName = provider or self.settings.default_llm_provider

        if active_provider == "local":
            active_model = model or self.settings.local_llm_model
            messages: list[dict[str, str]] = []
            if system_instruction:
                messages.append({"role": "system", "content": system_instruction})
            user_text = f"/no_think\n{prompt}" if (disable_thinking and "qwen3" in active_model.lower()) else prompt
            messages.append({"role": "user", "content": user_text})

            stream_kwargs: dict[str, Any] = {
                "model": active_model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "stream": True,
                "timeout": self.settings.llm_timeout_sec,
            }
            if disable_thinking:
                stream_kwargs["extra_body"] = {"think": False}
            stream = self._get_local_client().chat.completions.create(**stream_kwargs)
            # 流式过滤思考模型可能吐出的 <think>...</think> 标签内容
            in_think = False
            for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta.content or ""
                if not delta:
                    continue
                if "<think>" in delta:
                    in_think = True
                    delta = delta.split("<think>", 1)[0]
                if in_think:
                    if "</think>" in delta:
                        in_think = False
                        delta = delta.split("</think>", 1)[1]
                    else:
                        continue
                if delta:
                    yield delta
            return

        # 云端 Gemini Interactions API 流式输出（同样先做敏感信息脱敏）
        safe_prompt, _ = redact_sensitive_info(prompt)
        active_model = model or self.settings.gemini_model
        stream_gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "max_output_tokens": max(max_tokens, 4096) if active_model.startswith("gemini-4") else max_tokens,
        }
        if disable_thinking and active_model.startswith("gemini-4"):
            stream_gen_cfg["thinking_level"] = "low"
        kwargs: dict[str, Any] = {
            "model": active_model,
            "input": safe_prompt,
            "store": False,
            "stream": True,
            "generation_config": stream_gen_cfg,
        }
        if system_instruction:
            kwargs["system_instruction"] = system_instruction

        for event in self._get_gemini_client().interactions.create(**kwargs):
            if getattr(event, "event_type", "") == "step.delta":
                delta_obj = getattr(event, "delta", None)
                if delta_obj is not None and getattr(delta_obj, "type", "") == "text":
                    txt = getattr(delta_obj, "text", "") or ""
                    if txt:
                        yield txt

    def generate_chat_messages_stream(
        self,
        messages: list[dict[str, str]],
        *,
        provider: ProviderName | None = None,
        model: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1536,
        disable_thinking: bool = True,
    ) -> Iterator[dict[str, Any]]:
        """KV-Cache 友好型多轮消息流式生成（保持 Layer 0 系统前缀 + Layer 1 历史不可变，仅末尾追加 Layer 2）。

        事件格式：
        - {"type": "token", "delta": "..."}
        - {"type": "usage", "input_tokens": int, "output_tokens": int, "cached_tokens": int, "model": str, "provider": str}
        """
        active_provider: ProviderName = provider or self.settings.default_llm_provider
        if active_provider == "local":
            active_model = model or self.settings.local_llm_model
            prepared = [dict(m) for m in messages]
            if (
                disable_thinking
                and "qwen3" in active_model.lower()
                and prepared
                and prepared[-1]["role"] == "user"
            ):
                prepared[-1]["content"] = f"/no_think\n{prepared[-1]['content']}"

            stream_kwargs: dict[str, Any] = {
                "model": active_model,
                "messages": prepared,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "stream": True,
                "stream_options": {"include_usage": True},
                "timeout": self.settings.llm_timeout_sec,
            }
            if disable_thinking:
                stream_kwargs["extra_body"] = {"think": False}
            stream = self._get_local_client().chat.completions.create(**stream_kwargs)
            in_think = False
            in_toks = 0
            out_toks = 0
            cached_toks = 0
            for chunk in stream:
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    in_toks = getattr(usage, "prompt_tokens", 0) or in_toks
                    out_toks = getattr(usage, "completion_tokens", 0) or out_toks
                    details = getattr(usage, "prompt_tokens_details", None)
                    if details is not None:
                        cached_toks = int(getattr(details, "cached_tokens", 0) or 0)
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta.content or ""
                if not delta:
                    continue
                if "<think>" in delta:
                    in_think = True
                    delta = delta.split("<think>", 1)[0]
                if in_think:
                    if "</think>" in delta:
                        in_think = False
                        delta = delta.split("</think>", 1)[1]
                    else:
                        continue
                if delta:
                    yield {"type": "token", "delta": delta}
            observe_kv_cache_tokens(in_toks, cached_toks)
            yield {
                "type": "usage",
                "provider": "local",
                "model": active_model,
                "input_tokens": in_toks,
                "output_tokens": out_toks,
                "cached_tokens": cached_toks,
            }
            return

        # 云端 Gemini：拆分 Layer 0 system_instruction 与多轮消息体（外发前脱敏）
        sys_parts = [m["content"] for m in messages if m.get("role") == "system"]
        system_instruction = "\n".join(sys_parts).strip()
        conv_lines = []
        for m in messages:
            if m.get("role") == "system":
                continue
            safe_txt, _ = redact_sensitive_info(m.get("content", ""))
            conv_lines.append(f"[{m.get('role', 'user').upper()}] {safe_txt}")
        merged_input = "\n\n".join(conv_lines)
        active_model = model or self.settings.gemini_model
        for delta in self.generate_stream(
            merged_input,
            system_instruction=system_instruction,
            provider="gemini",
            model=active_model,
            temperature=temperature,
            max_tokens=max_tokens,
            disable_thinking=disable_thinking,
        ):
            yield {"type": "token", "delta": delta}
        yield {
            "type": "usage",
            "provider": "gemini",
            "model": active_model,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
        }


def list_available_models(settings: Settings | None = None) -> dict[str, Any]:
    """动态枚举可选模型目录（本地 Ollama 在线检测 + 云端 Gemini 配置清单），供对话台 Model Picker 使用。"""
    import httpx

    cfg = settings or get_settings()
    local_models: list[dict[str, Any]] = []
    ollama_reachable = False

    if not cfg.demo_mode:
        try:
            with httpx.Client(timeout=1.5) as client:
                r = client.get(f"{cfg.ollama_base_url.rstrip('/')}/api/tags")
                if r.status_code == 200:
                    ollama_reachable = True
                    for item in r.json().get("models") or []:
                        mname = str(item.get("name", ""))
                        if not mname or "embed" in mname or "bge-" in mname:
                            continue
                        size_gb = round(float(item.get("size", 0)) / (1024**3), 1)
                        tag = "专有 DPO 8B · 推荐" if "v2-dpo" in mname else (
                            "专有 SFT 8B" if "boardops" in mname else "本地私有模型"
                        )
                        local_models.append(
                            {
                                "provider": "local",
                                "id": mname,
                                "label": mname,
                                "size_gb": size_gb,
                                "badge": tag,
                                "available": True,
                            }
                        )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Ollama model discovery skipped: %s", exc)

    if not local_models:
        local_models = [
            {
                "provider": "local",
                "id": cfg.local_llm_model,
                "label": cfg.local_llm_model,
                "size_gb": 5.0,
                "badge": "默认本地模型",
                "available": ollama_reachable,
            }
        ]

    # 确保推荐微调模型排在最前
    local_models.sort(
        key=lambda x: (
            0 if "v2-dpo" in x["id"] else (1 if x["id"] == cfg.local_llm_model else 2),
            x["id"],
        )
    )

    cloud_models = [
        {
            "provider": "gemini",
            "id": cfg.gemini_model,
            "label": cfg.gemini_model,
            "size_gb": None,
            "badge": "云端旗舰 + 多模态",
            "available": bool(cfg.gemini_api_key),
        },
        {
            "provider": "gemini",
            "id": cfg.gemini_judge_model,
            "label": cfg.gemini_judge_model,
            "size_gb": None,
            "badge": "云端轻量快速",
            "available": bool(cfg.gemini_api_key),
        },
    ]

    default_provider = "gemini" if (cfg.demo_mode and cfg.gemini_api_key) else cfg.default_llm_provider
    default_model = cfg.gemini_model if default_provider == "gemini" else local_models[0]["id"]
    return {
        "default_provider": default_provider,
        "default_model": default_model,
        "ollama_reachable": ollama_reachable,
        "gemini_configured": bool(cfg.gemini_api_key),
        "demo_mode": cfg.demo_mode,
        "models": [*local_models, *cloud_models],
    }

    def evaluate_binary_criteria(
        self,
        context_text: str,
        questions: dict[str, str],
    ) -> list[DecisionScore]:
        """调用 gemini-decision-1 批量做校准型是/否判定（用于 RAG 忠实度与幻觉评测）。"""
        formatted_questions = {
            key: {"type": "noul", "instructions": instr}
            for key, instr in questions.items()
        }
        result = self._get_gemini_beta_client().decisions.create(
            model=self.settings.gemini_decision_model,
            input=context_text,
            questions=formatted_questions,
        )
        scores: list[DecisionScore] = []
        answers = result.answers or {}
        for key in questions:
            ans = answers.get(key)
            if ans is not None:
                scores.append(
                    DecisionScore(
                        question_key=key,
                        probability_yes=float(getattr(ans, "noul", 0.0)),
                        confidence=float(getattr(ans, "confidence", 0.0)),
                    )
                )
        return scores
