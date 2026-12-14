"""统一大模型网关：封装本地私有化推理（Ollama/vLLM）与云端 Gemini Interactions API。"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any, Literal

import httpx
from google import genai
from google.genai import _interactions_errors
from openai import OpenAI
from pydantic import BaseModel, Field

from boardops.config import Settings, get_settings
from boardops.ops.guardrails import redact_sensitive_info
from boardops.ops.telemetry import observe_kv_cache_tokens, record_llm_fallback

logger = logging.getLogger(__name__)

# 允许的模型后端类型枚举（类似 C 中的 enum）
ProviderName = Literal["local", "gemini", "minimax", "openai_compat"]


def is_cloud_provider(provider: str) -> bool:
    """判断 provider 是否为公有云外发通道（涉密请求受 allow_cloud_fallback_for_confidential 严格约束）。"""
    return (provider or "").strip().lower() in ("gemini", "minimax", "openai_compat")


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


class ToolCallChunk(BaseModel):
    """跨后端（Ollama/vLLM OpenAI 协议 + Gemini Interactions API）统一的原生工具调用结构体。"""

    call_id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


def _is_non_retryable_client_error(exc: Exception) -> bool:
    """区分不可降级/重试的客户端 4xx 参数/鉴权错误（429 限流除外）。"""
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and status in (400, 401, 403, 404, 422)


class _ThinkTagStreamFilter:
    """流式过滤思考模型输出的 <think>...</think> 块（兼容单块内含起止标签、前置正文与跨块切分）。"""

    _OPEN = "<think>"
    _CLOSE = "</think>"
    _OPEN_RE = re.compile(r"<think>", re.IGNORECASE)
    _CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)

    def __init__(self) -> None:
        self._in_think = False
        self._pending = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        buf = self._pending + chunk
        self._pending = ""
        out: list[str] = []
        while buf:
            if not self._in_think:
                m = self._OPEN_RE.search(buf)
                if m is not None:
                    if m.start() > 0:
                        out.append(buf[: m.start()])
                    buf = buf[m.end() :]
                    self._in_think = True
                    continue
                keep = self._partial_suffix_len(buf.lower(), self._OPEN)
                if keep:
                    out.append(buf[:-keep])
                    self._pending = buf[-keep:]
                else:
                    out.append(buf)
                break
            m = self._CLOSE_RE.search(buf)
            if m is not None:
                buf = buf[m.end() :]
                self._in_think = False
                continue
            keep = self._partial_suffix_len(buf.lower(), self._CLOSE)
            if keep:
                self._pending = buf[-keep:]
            break
        return "".join(out)

    def flush(self) -> str:
        if self._in_think:
            self._pending = ""
            return ""
        rem = self._pending
        self._pending = ""
        return rem

    @staticmethod
    def _partial_suffix_len(low: str, tag: str) -> int:
        max_len = min(len(low), len(tag) - 1)
        for length in range(max_len, 0, -1):
            if low.endswith(tag[:length]):
                return length
        return 0


def parse_fallback_chain(chain_spec: str) -> list[tuple[ProviderName, str]]:
    """解析形如 `minimax:MiniMax-M2.5,local:boardops-qwen3-8b:v2-dpo` 的主备降级链。"""
    out: list[tuple[ProviderName, str]] = []
    for raw in (chain_spec or "").split(","):
        item = raw.strip()
        if not item or ":" not in item:
            continue
        prov, model_id = item.split(":", 1)
        prov_clean = prov.strip().lower()
        model_clean = model_id.strip()
        if prov_clean in ("local", "gemini", "minimax", "openai_compat") and model_clean:
            out.append((prov_clean, model_clean))  # type: ignore[arg-type]
    return out


class LLMGateway:
    """统一模型网关：业务层只调用本类，透明调度本地私有模型（Ollama/vLLM）与云端主力（MiniMax / OpenAI 兼容 / Gemini）。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        # 懒加载客户端指针：真正发请求时才初始化连接，避免无网络/未填 Key 时启动即报错
        self._client_lock = threading.Lock()
        self._local_client: OpenAI | None = None
        self._minimax_client: OpenAI | None = None
        self._cloud_openai_client: OpenAI | None = None
        self._gemini_client: genai.Client | None = None
        self._gemini_beta_client: genai.Client | None = None

    def _is_ollama_backend(self) -> bool:
        """仅在本地推理地址指向 Ollama 时注入 `extra_body={'think': False}`，避免 vLLM/OpenAI 返回 HTTP 400。"""
        base = (self.settings.local_llm_base_url or "").lower()
        key = (self.settings.local_llm_api_key or "").lower()
        return ("11434" in base) or ("ollama" in base) or ("ollama" in key)

    def _is_cloud_provider_configured(self, provider: str) -> bool:
        if provider == "gemini":
            return bool(self.settings.gemini_api_key.strip())
        if provider == "minimax":
            return bool(self.settings.minimax_api_key.strip())
        if provider == "openai_compat":
            return bool(self.settings.cloud_llm_api_key.strip() and self.settings.cloud_llm_base_url.strip())
        return True

    def route_for_security_level(
        self,
        requested_provider: ProviderName | None,
        requested_model: str | None,
        *,
        security_level: int = 0,
    ) -> tuple[ProviderName, str, bool]:
        """数据主权硬路由：L2 涉密内容且禁出云时，强制拦截云端模型并切换本地私有小模型（如 boardops-qwen3-8b:v2-dpo）。"""
        eff_provider: ProviderName = requested_provider or self.settings.default_llm_provider
        eff_model = (requested_model or "").strip() or self.settings.resolve_default_model(eff_provider)
        if (
            security_level >= 2
            and is_cloud_provider(eff_provider)
            and not self.settings.allow_cloud_fallback_for_confidential
        ):
            logger.info(
                "数据主权路由：命中 L%d 涉密上下文，阻止发往云端 %s:%s，强制落本地私有模型 %s",
                security_level,
                eff_provider,
                eff_model,
                self.settings.local_llm_model,
            )
            return "local", self.settings.local_llm_model, True
        return eff_provider, eff_model, False

    def close(self) -> None:
        """关闭已创建的本地/云端 HTTP 连接池。"""
        with self._client_lock:
            for attr in (
                "_local_client",
                "_minimax_client",
                "_cloud_openai_client",
                "_gemini_client",
                "_gemini_beta_client",
            ):
                client = getattr(self, attr, None)
                if client is not None and hasattr(client, "close"):
                    try:
                        client.close()
                    except Exception as close_exc:  # noqa: BLE001
                        logger.debug("LLM client close skipped: %s", close_exc)
                setattr(self, attr, None)

    def _get_local_client(self) -> OpenAI:
        """获取本地 OpenAI 兼容客户端（用于连接 Ollama 或 vLLM）。"""
        if self._local_client is None:
            with self._client_lock:
                if self._local_client is None:
                    self._local_client = OpenAI(
                        base_url=self.settings.local_llm_base_url,
                        api_key=self.settings.local_llm_api_key,
                        max_retries=0,
                    )
        return self._local_client

    def _get_minimax_client(self) -> OpenAI:
        """获取 MiniMax OpenAI 兼容云端客户端（自动读取环境变量 MINIMAX_API_KEY）。"""
        if not self.settings.minimax_api_key.strip():
            raise ValueError(
                "未配置 MINIMAX_API_KEY。请在环境变量或 .env 中配置 MINIMAX_API_KEY，"
                "或切换 provider='local' 使用本地私有化推理。"
            )
        if self._minimax_client is None:
            with self._client_lock:
                if self._minimax_client is None:
                    self._minimax_client = OpenAI(
                        base_url=self.settings.minimax_base_url,
                        api_key=self.settings.minimax_api_key,
                        max_retries=0,
                    )
        return self._minimax_client

    def _get_cloud_openai_client(self) -> OpenAI:
        """获取通用云端 OpenAI 兼容客户端（DeepSeek / 百炼 Qwen / SiliconFlow 等）。"""
        if not self.settings.cloud_llm_api_key.strip() or not self.settings.cloud_llm_base_url.strip():
            raise ValueError("未配置 CLOUD_LLM_BASE_URL / CLOUD_LLM_API_KEY。")
        if self._cloud_openai_client is None:
            with self._client_lock:
                if self._cloud_openai_client is None:
                    self._cloud_openai_client = OpenAI(
                        base_url=self.settings.cloud_llm_base_url,
                        api_key=self.settings.cloud_llm_api_key,
                        max_retries=0,
                    )
        return self._cloud_openai_client

    def _get_openai_compat_client(self, provider: ProviderName) -> OpenAI:
        if provider == "minimax":
            return self._get_minimax_client()
        if provider == "openai_compat":
            return self._get_cloud_openai_client()
        return self._get_local_client()

    def _get_gemini_client(self) -> genai.Client:
        """获取 Gemini v1 正式版客户端（用于 Interactions API 文本/多模态调用）。"""
        if not self.settings.gemini_api_key:
            raise ValueError(
                "未配置 GEMINI_API_KEY。请在 .env 中填入 AI Studio Key，"
                "或切换 provider='local' 使用本地 Ollama/vLLM 私有化推理。"
            )
        if self._gemini_client is None:
            with self._client_lock:
                if self._gemini_client is None:
                    timeout_ms = max(5_000, int(self.settings.llm_timeout_sec * 1000))
                    self._gemini_client = genai.Client(
                        api_key=self.settings.gemini_api_key,
                        http_options={"timeout": timeout_ms},
                    )
        return self._gemini_client

    def _get_gemini_beta_client(self) -> genai.Client:
        """获取 Gemini v1beta 客户端（Decisions API 校准评分接口需要 v1beta）。"""
        if not self.settings.gemini_api_key:
            raise ValueError("调用 Gemini Decisions API 需要配置 GEMINI_API_KEY。")
        if self._gemini_beta_client is None:
            with self._client_lock:
                if self._gemini_beta_client is None:
                    timeout_ms = max(5_000, int(self.settings.llm_timeout_sec * 1000))
                    self._gemini_beta_client = genai.Client(
                        api_key=self.settings.gemini_api_key,
                        http_options={"api_version": "v1beta", "timeout": timeout_ms},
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

        # 分支 1：OpenAI 兼容推理（local 本地私有化 / minimax 云端主力 / openai_compat 通用云端）
        if active_provider in ("local", "minimax", "openai_compat"):
            active_model = model or self.settings.resolve_default_model(active_provider)
            redacted_tags: list[str] = []
            eff_prompt = prompt
            eff_sys = system_instruction
            if is_cloud_provider(active_provider):
                eff_prompt, redacted_tags = redact_sensitive_info(prompt)
                if system_instruction:
                    eff_sys, sys_tags = redact_sensitive_info(system_instruction)
                    for t in sys_tags:
                        if t not in redacted_tags:
                            redacted_tags.append(t)

            messages: list[dict[str, str]] = []
            if eff_sys:
                messages.append({"role": "system", "content": eff_sys})
            messages.append({"role": "user", "content": eff_prompt})

            def _call_openai_compat(target_provider: ProviderName, target_model: str) -> Any:
                msgs = [dict(m) for m in messages]
                req_kwargs: dict[str, Any] = {
                    "model": target_model,
                    "messages": msgs,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "timeout": self.settings.llm_timeout_sec,
                }
                if json_mode:
                    req_kwargs["response_format"] = {"type": "json_object"}
                if target_provider == "local" and disable_thinking:
                    if "qwen3" in target_model.lower():
                        msgs[-1]["content"] = f"/no_think\n{msgs[-1]['content']}"
                    if self._is_ollama_backend():
                        req_kwargs["extra_body"] = {"think": False}
                return self._get_openai_compat_client(target_provider).chat.completions.create(**req_kwargs)

            fallback_used = False
            try:
                resp = _call_openai_compat(active_provider, active_model)
            except Exception as primary_exc:
                if _is_non_retryable_client_error(primary_exc):
                    raise
                same_prov_fallbacks: list[str] = [
                    m
                    for p_c, m in parse_fallback_chain(self.settings.llm_fallback_chain)
                    if p_c == active_provider and m != active_model
                ]
                if active_provider == "local" and self.settings.local_fallback_model:
                    fb_m = self.settings.local_fallback_model
                    if fb_m != active_model and fb_m not in same_prov_fallbacks:
                        same_prov_fallbacks.insert(0, fb_m)
                elif active_provider == "minimax" and self.settings.minimax_fallback_model:
                    fb_m = self.settings.minimax_fallback_model
                    if fb_m != active_model and fb_m not in same_prov_fallbacks:
                        same_prov_fallbacks.insert(0, fb_m)

                resp = None
                for cand_m in same_prov_fallbacks:
                    record_llm_fallback(f"{active_provider}:{active_model}", f"{active_provider}:{cand_m}")
                    logger.warning(
                        "主模型 %s:%s 调用失败 (%s)，自动触发熔断降级至备用模型 %s:%s",
                        active_provider,
                        active_model,
                        primary_exc,
                        active_provider,
                        cand_m,
                    )
                    try:
                        resp = _call_openai_compat(active_provider, cand_m)
                        active_model = cand_m
                        fallback_used = True
                        break
                    except Exception as fb_exc:  # noqa: BLE001
                        logger.warning("备用模型 %s:%s 调用失败: %s", active_provider, cand_m, fb_exc)
                        continue
                if resp is None:
                    # 跨 Provider 降级：local -> 云端必须显式开启 allow_cloud_fallback_for_confidential
                    for cand_p, cand_m in parse_fallback_chain(self.settings.llm_fallback_chain):
                        if cand_p == active_provider:
                            continue
                        if (
                            active_provider == "local"
                            and is_cloud_provider(cand_p)
                            and not self.settings.allow_cloud_fallback_for_confidential
                        ):
                            continue
                        if is_cloud_provider(cand_p) and not self._is_cloud_provider_configured(cand_p):
                            continue
                        record_llm_fallback(f"{active_provider}:{active_model}", f"{cand_p}:{cand_m}")
                        cross_resp = self.generate(
                            prompt,
                            system_instruction=system_instruction,
                            provider=cand_p,
                            model=cand_m,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            cached_content=cached_content,
                            json_mode=json_mode,
                            disable_thinking=disable_thinking,
                        )
                        cross_resp.fallback_used = True
                        return cross_resp
                    raise

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            usage = resp.usage
            prompt_toks = getattr(usage, "prompt_tokens", 0) or 0
            details = getattr(usage, "prompt_tokens_details", None)
            cached_toks = int(getattr(details, "cached_tokens", 0) or 0) if details else 0
            observe_kv_cache_tokens(prompt_toks, cached_toks)
            raw_text = (resp.choices[0].message.content or "").strip()
            # 清理思考模型（Qwen3 / MiniMax-M2.5）可能残留的 <think>...</think> 块，保证前端与评测看到干净正文
            text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()
            return LLMResponse(
                text=text,
                provider=active_provider,
                model=active_model,
                latency_ms=round(elapsed_ms, 2),
                input_tokens=prompt_toks,
                output_tokens=getattr(usage, "completion_tokens", 0) or 0,
                cached_tokens=cached_toks,
                total_tokens=getattr(usage, "total_tokens", 0) or 0,
                fallback_used=fallback_used,
                redacted_tags=redacted_tags,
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
            safe_sys, sys_tags = redact_sensitive_info(system_instruction)
            kwargs["system_instruction"] = safe_sys
            for t in sys_tags:
                if t not in redacted_tags:
                    redacted_tags.append(t)
        if cached_content:
            kwargs["cached_content"] = cached_content

        # 针对高峰期偶发 429/5xx 与网络超时抖动做有限次指数退避重试
        gemini_client = self._get_gemini_client()
        interaction = None
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                interaction = gemini_client.interactions.create(**kwargs)
                break
            except _interactions_errors.APIStatusError as exc:
                if getattr(exc, "status_code", 0) in (429, 500, 502, 503, 504) and attempt < 2:
                    last_exc = exc
                    wait_s = 3.0 * (attempt + 1)
                    logger.warning("Gemini API 瞬时限流/过载 (%s)，%.1fs 后重试...", exc.status_code, wait_s)
                    time.sleep(wait_s)
                    continue
                raise
            except (httpx.TimeoutException, httpx.ConnectError, TimeoutError, ConnectionError) as exc:
                if attempt < 2:
                    last_exc = exc
                    wait_s = 2.0 * (attempt + 1)
                    logger.warning("Gemini API 网络超时/连接异常 (%s)，%.1fs 后重试...", exc, wait_s)
                    time.sleep(wait_s)
                    continue
                raise
        if interaction is None and last_exc is not None:
            raise last_exc
        assert interaction is not None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        usage = interaction.usage
        in_toks = getattr(usage, "total_input_tokens", 0) or 0
        thought_toks = getattr(usage, "total_thought_tokens", 0) or 0
        out_toks = (getattr(usage, "total_output_tokens", 0) or 0) + thought_toks
        cached_toks = getattr(usage, "total_cached_tokens", 0) or 0
        observe_kv_cache_tokens(in_toks, cached_toks)
        return LLMResponse(
            text=extract_interaction_text(interaction),
            provider="gemini",
            model=active_model,
            latency_ms=round(elapsed_ms, 2),
            input_tokens=in_toks,
            output_tokens=out_toks,
            cached_tokens=cached_toks,
            total_tokens=(getattr(usage, "total_tokens", 0) or (in_toks + out_toks)),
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

        if active_provider in ("local", "minimax", "openai_compat"):
            active_model = model or self.settings.resolve_default_model(active_provider)
            eff_prompt = redact_sensitive_info(prompt)[0] if is_cloud_provider(active_provider) else prompt
            eff_sys = (
                redact_sensitive_info(system_instruction)[0]
                if (system_instruction and is_cloud_provider(active_provider))
                else system_instruction
            )
            messages: list[dict[str, str]] = []
            if eff_sys:
                messages.append({"role": "system", "content": eff_sys})
            user_text = (
                f"/no_think\n{eff_prompt}"
                if (active_provider == "local" and disable_thinking and "qwen3" in active_model.lower())
                else eff_prompt
            )
            messages.append({"role": "user", "content": user_text})

            stream_kwargs: dict[str, Any] = {
                "model": active_model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "stream": True,
                "timeout": self.settings.llm_timeout_sec,
            }
            if active_provider == "local" and disable_thinking and self._is_ollama_backend():
                stream_kwargs["extra_body"] = {"think": False}
            stream = self._get_openai_compat_client(active_provider).chat.completions.create(**stream_kwargs)
            think_filter = _ThinkTagStreamFilter()
            try:
                for chunk in stream:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta.content or ""
                    if not delta:
                        continue
                    cleaned = think_filter.feed(delta)
                    if cleaned:
                        yield cleaned
                rem = think_filter.flush()
                if rem:
                    yield rem
            finally:
                if hasattr(stream, "close"):
                    stream.close()
            return

        # 云端 Gemini Interactions API 流式输出（同样先做敏感信息脱敏，含 system_instruction）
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
            safe_sys, _ = redact_sensitive_info(system_instruction)
            kwargs["system_instruction"] = safe_sys

        gemini_stream = self._get_gemini_client().interactions.create(**kwargs)
        try:
            for event in gemini_stream:
                ev_type = getattr(event, "event_type", "")
                if ev_type == "error":
                    err_obj = getattr(event, "error", None)
                    raise RuntimeError(f"Gemini stream error: {err_obj}")
                if ev_type == "step.delta":
                    delta_obj = getattr(event, "delta", None)
                    if delta_obj is not None and getattr(delta_obj, "type", "") == "text":
                        txt = getattr(delta_obj, "text", "") or ""
                        if txt:
                            yield txt
        finally:
            if hasattr(gemini_stream, "close"):
                gemini_stream.close()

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
        if active_provider in ("local", "minimax", "openai_compat"):
            active_model = model or self.settings.resolve_default_model(active_provider)
            prepared = []
            for m in messages:
                item = dict(m)
                if is_cloud_provider(active_provider) and isinstance(item.get("content"), str):
                    item["content"] = redact_sensitive_info(item["content"])[0]
                prepared.append(item)
            if (
                active_provider == "local"
                and disable_thinking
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
            if active_provider == "local" and disable_thinking and self._is_ollama_backend():
                stream_kwargs["extra_body"] = {"think": False}
            stream = self._get_openai_compat_client(active_provider).chat.completions.create(**stream_kwargs)
            think_filter = _ThinkTagStreamFilter()
            in_toks = 0
            out_toks = 0
            cached_toks = 0
            try:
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
                    cleaned = think_filter.feed(delta)
                    if cleaned:
                        yield {"type": "token", "delta": cleaned}
                rem = think_filter.flush()
                if rem:
                    yield {"type": "token", "delta": rem}
            finally:
                if hasattr(stream, "close"):
                    stream.close()
            observe_kv_cache_tokens(in_toks, cached_toks)
            yield {
                "type": "usage",
                "provider": active_provider,
                "model": active_model,
                "input_tokens": in_toks,
                "output_tokens": out_toks,
                "cached_tokens": cached_toks,
            }
            return

        # 云端 Gemini：拆分 Layer 0 system_instruction 与多轮消息体（全部外发文本含 system 均脱敏，并采集真实 usage）
        sys_parts = [redact_sensitive_info(m["content"])[0] for m in messages if m.get("role") == "system"]
        system_instruction = "\n".join(sys_parts).strip()
        conv_lines = []
        for m in messages:
            if m.get("role") == "system":
                continue
            safe_txt, _ = redact_sensitive_info(m.get("content", ""))
            conv_lines.append(f"[{m.get('role', 'user').upper()}] {safe_txt}")
        merged_input = "\n\n".join(conv_lines)
        active_model = model or self.settings.gemini_model
        stream_gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "max_output_tokens": max(max_tokens, 4096) if active_model.startswith("gemini-4") else max_tokens,
        }
        if disable_thinking and active_model.startswith("gemini-4"):
            stream_gen_cfg["thinking_level"] = "low"
        g_kwargs: dict[str, Any] = {
            "model": active_model,
            "input": merged_input,
            "store": False,
            "stream": True,
            "generation_config": stream_gen_cfg,
        }
        if system_instruction:
            g_kwargs["system_instruction"] = system_instruction

        in_toks = 0
        out_toks = 0
        cached_toks = 0
        gemini_stream = self._get_gemini_client().interactions.create(**g_kwargs)
        try:
            for event in gemini_stream:
                ev_type = getattr(event, "event_type", "")
                if ev_type == "step.delta":
                    delta_obj = getattr(event, "delta", None)
                    if delta_obj is not None and getattr(delta_obj, "type", "") == "text":
                        txt = getattr(delta_obj, "text", "") or ""
                        if txt:
                            yield {"type": "token", "delta": txt}
                elif ev_type in ("interaction.completed", "interaction.complete"):
                    inter = getattr(event, "interaction", None)
                    usage = getattr(inter, "usage", None) if inter is not None else None
                    if usage is not None:
                        in_toks = int(getattr(usage, "total_input_tokens", 0) or 0)
                        thought_toks = int(getattr(usage, "total_thought_tokens", 0) or 0)
                        out_toks = int(getattr(usage, "total_output_tokens", 0) or 0) + thought_toks
                        cached_toks = int(getattr(usage, "total_cached_tokens", 0) or 0)
                elif ev_type == "error":
                    err_obj = getattr(event, "error", None)
                    raise RuntimeError(f"Gemini stream error: {err_obj}")
        finally:
            if hasattr(gemini_stream, "close"):
                gemini_stream.close()
        observe_kv_cache_tokens(in_toks, cached_toks)
        yield {
            "type": "usage",
            "provider": "gemini",
            "model": active_model,
            "input_tokens": in_toks,
            "output_tokens": out_toks,
            "cached_tokens": cached_toks,
        }

    def generate_agent_turn_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        provider: ProviderName | None = None,
        model: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1536,
        disable_thinking: bool = True,
        fallback_chain: list[tuple[ProviderName, str]] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        model_allowed_fn: Callable[[str], bool] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """v4.0 通用微内核统一多后端 Function Calling + LLM 自动 Fallback 路由 + 级联取消生成器。

        统一产出事件：
        - {"type": "model_fallback", "from_model": str, "to_model": str, "reason": str}
        - {"type": "token", "delta": str}
        - {"type": "tool_call", "call": ToolCallChunk}
        - {"type": "cancelled"}
        - {"type": "usage", "provider": str, "model": str, "input_tokens": int, "output_tokens": int, "cached_tokens": int}
        """
        primary_provider: ProviderName = provider or self.settings.default_llm_provider
        primary_model = model or self.settings.resolve_default_model(primary_provider)
        candidates: list[tuple[ProviderName, str]] = [(primary_provider, primary_model)]
        configured_chain = fallback_chain if fallback_chain is not None else parse_fallback_chain(self.settings.llm_fallback_chain)
        for cand in configured_chain:
            if cand not in candidates:
                if model_allowed_fn is not None and not model_allowed_fn(cand[1]):
                    continue
                if is_cloud_provider(cand[0]):
                    if not self._is_cloud_provider_configured(cand[0]):
                        continue
                    # 防止私有化 local 请求在未授权情况下静默外发降级到任意公有云（Gemini / MiniMax / OpenAI兼容）
                    if (
                        primary_provider == "local"
                        and not self.settings.allow_cloud_fallback_for_confidential
                    ):
                        logger.info(
                            "已阻止从 local 静默降级至云端 %s:%s（ALLOW_CLOUD_FALLBACK_FOR_CONFIDENTIAL=false）",
                            cand[0],
                            cand[1],
                        )
                        continue
                candidates.append(cand)
        if primary_provider == "local" and self.settings.local_fallback_model:
            fb_local: tuple[ProviderName, str] = ("local", self.settings.local_fallback_model)
            if fb_local not in candidates and (model_allowed_fn is None or model_allowed_fn(fb_local[1])):
                candidates.append(fb_local)
        elif primary_provider == "minimax" and self.settings.minimax_fallback_model:
            fb_mm: tuple[ProviderName, str] = ("minimax", self.settings.minimax_fallback_model)
            if fb_mm not in candidates and (model_allowed_fn is None or model_allowed_fn(fb_mm[1])):
                candidates.append(fb_mm)

        # 按函数名字母序稳定排序工具清单，最大化 vLLM / Ollama / MiniMax / Gemini Prefix KV Cache 命中率
        sorted_tools = sorted(
            tools or [],
            key=lambda t: str((t.get("function") or {}).get("name") or t.get("name") or ""),
        )

        last_exc: Exception | None = None
        for idx, (cand_provider, cand_model) in enumerate(candidates):
            emitted_any = False
            try:
                if cand_provider in ("local", "minimax", "openai_compat"):
                    gen = self._stream_agent_turn_local(
                        messages,
                        sorted_tools,
                        active_model=cand_model,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        disable_thinking=disable_thinking,
                        cancel_check=cancel_check,
                        provider=cand_provider,
                    )
                else:
                    gen = self._stream_agent_turn_gemini(
                        messages,
                        sorted_tools,
                        active_model=cand_model,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        disable_thinking=disable_thinking,
                        cancel_check=cancel_check,
                    )
                for ev in gen:
                    if ev.get("type") in ("token", "tool_call"):
                        emitted_any = True
                    yield ev
                return
            except Exception as exc:
                last_exc = exc
                if emitted_any or _is_non_retryable_client_error(exc) or idx + 1 >= len(candidates):
                    raise
                next_provider, next_model = candidates[idx + 1]
                record_llm_fallback(f"{cand_provider}:{cand_model}", f"{next_provider}:{next_model}")
                logger.warning(
                    "Primary LLM %s:%s failed (%s), falling back to %s:%s",
                    cand_provider,
                    cand_model,
                    exc,
                    next_provider,
                    next_model,
                )
                yield {
                    "type": "model_fallback",
                    "from_model": f"{cand_provider}:{cand_model}",
                    "to_model": f"{next_provider}:{next_model}",
                    "reason": str(exc)[:180],
                }
        if last_exc is not None:
            raise last_exc

    def _stream_agent_turn_local(
        self,
        messages: list[dict[str, Any]],
        sorted_tools: list[dict[str, Any]],
        *,
        active_model: str,
        temperature: float,
        max_tokens: int,
        disable_thinking: bool,
        cancel_check: Callable[[], bool] | None,
        provider: ProviderName = "local",
    ) -> Iterator[dict[str, Any]]:
        prepared: list[dict[str, Any]] = []
        for m in messages:
            item = dict(m)
            if is_cloud_provider(provider) and isinstance(item.get("content"), str):
                item["content"] = redact_sensitive_info(item["content"])[0]
            prepared.append(item)
        if (
            provider == "local"
            and disable_thinking
            and "qwen3" in active_model.lower()
            and prepared
            and prepared[-1].get("role") == "user"
            and isinstance(prepared[-1].get("content"), str)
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
        if sorted_tools:
            stream_kwargs["tools"] = sorted_tools
            stream_kwargs["tool_choice"] = "auto"
        if provider == "local" and disable_thinking and self._is_ollama_backend():
            stream_kwargs["extra_body"] = {"think": False}

        stream = self._get_openai_compat_client(provider).chat.completions.create(**stream_kwargs)
        think_filter = _ThinkTagStreamFilter()
        in_toks = 0
        out_toks = 0
        cached_toks = 0
        tc_acc: dict[int, dict[str, str]] = {}
        raw_idx_to_slot: dict[int, int] = {}

        try:
            for chunk in stream:
                if cancel_check and cancel_check():
                    yield {"type": "cancelled"}
                    return
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    in_toks = getattr(usage, "prompt_tokens", 0) or in_toks
                    out_toks = getattr(usage, "completion_tokens", 0) or out_toks
                    details = getattr(usage, "prompt_tokens_details", None)
                    if details is not None:
                        cached_toks = int(getattr(details, "cached_tokens", 0) or 0)
                if not chunk.choices:
                    continue
                delta_obj = chunk.choices[0].delta
                tc_deltas = getattr(delta_obj, "tool_calls", None) or []
                for tcd in tc_deltas:
                    raw_idx = getattr(tcd, "index", None)
                    tcd_id = str(getattr(tcd, "id", "") or "")
                    if raw_idx is None:
                        if tcd_id:
                            existing = next((k for k, v in tc_acc.items() if v["id"] == tcd_id), None)
                            idx = existing if existing is not None else (max(tc_acc) + 1 if tc_acc else 0)
                        else:
                            idx = max(tc_acc) if tc_acc else 0
                    else:
                        cand_idx = int(raw_idx)
                        # 兼容 OpenAI/Ollama 并行工具调用重复上报 index=0 的场景：通过 raw_idx_to_slot 路由后续 id=None 分片
                        if tcd_id:
                            existing = next((k for k, v in tc_acc.items() if v["id"] == tcd_id), None)
                            if existing is not None:
                                idx = existing
                            elif cand_idx in tc_acc and tc_acc[cand_idx]["id"] and tc_acc[cand_idx]["id"] != tcd_id:
                                idx = max(tc_acc) + 1
                            else:
                                idx = cand_idx
                            raw_idx_to_slot[cand_idx] = idx
                        else:
                            idx = raw_idx_to_slot.get(cand_idx, cand_idx)
                    slot = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tcd_id:
                        slot["id"] = tcd_id
                    fn = getattr(tcd, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            slot["name"] += str(fn.name)
                        if getattr(fn, "arguments", None):
                            slot["arguments"] += str(fn.arguments)

                delta = getattr(delta_obj, "content", None) or ""
                if not delta:
                    continue
                cleaned = think_filter.feed(delta)
                if cleaned:
                    yield {"type": "token", "delta": cleaned}
            rem = think_filter.flush()
            if rem:
                yield {"type": "token", "delta": rem}
        finally:
            if hasattr(stream, "close"):
                stream.close()

        for idx in sorted(tc_acc):
            slot = tc_acc[idx]
            if not slot["name"]:
                continue
            raw_args = slot["arguments"].strip() or "{}"
            try:
                parsed_args = json.loads(raw_args)
                if not isinstance(parsed_args, dict):
                    parsed_args = {"value": parsed_args}
            except json.JSONDecodeError as exc:
                parsed_args = {"__parse_error__": str(exc), "raw_arguments": raw_args}
            yield {
                "type": "tool_call",
                "call": ToolCallChunk(
                    call_id=slot["id"] or f"call_{uuid.uuid4().hex[:10]}",
                    name=slot["name"],
                    arguments=parsed_args,
                ),
            }

        observe_kv_cache_tokens(in_toks, cached_toks)
        yield {
            "type": "usage",
            "provider": provider,
            "model": active_model,
            "input_tokens": in_toks,
            "output_tokens": out_toks,
            "cached_tokens": cached_toks,
        }

    def _stream_agent_turn_gemini(
        self,
        messages: list[dict[str, Any]],
        sorted_tools: list[dict[str, Any]],
        *,
        active_model: str,
        temperature: float,
        max_tokens: int,
        disable_thinking: bool,
        cancel_check: Callable[[], bool] | None,
    ) -> Iterator[dict[str, Any]]:
        sys_parts = [
            redact_sensitive_info(str(m.get("content", "")))[0]
            for m in messages
            if m.get("role") == "system"
        ]
        system_instruction = "\n".join(sys_parts).strip()

        # 采用确定性稳定标签（配合闭合标签转义）替代每步随机 nonce，保持 Layer-1 历史前缀字节稳定以命中 Gemini 隐式 KV Cache
        conv_lines: list[str] = []
        for m in messages:
            role = str(m.get("role") or "user")
            if role == "system":
                continue
            if role == "tool":
                tname = re.sub(r"[^A-Za-z0-9_.-]", "_", str(m.get("name") or "tool"))[:64] or "tool"
                safe_res, _ = redact_sensitive_info(str(m.get("content", "")))
                safe_res = re.sub(r"</\s*turn\s*>", "</turn_escaped>", safe_res, flags=re.IGNORECASE)
                conv_lines.append(f'<turn role="tool" name="{tname}">\n{safe_res}\n</turn>')
            elif role == "assistant" and m.get("tool_calls"):
                if m.get("content"):
                    safe_ac, _ = redact_sensitive_info(str(m.get("content", "")))
                    safe_ac = re.sub(r"</\s*turn\s*>", "</turn_escaped>", safe_ac, flags=re.IGNORECASE)
                    conv_lines.append(f'<turn role="assistant">\n{safe_ac}\n</turn>')
                calls_desc, _ = redact_sensitive_info(json.dumps(m.get("tool_calls"), ensure_ascii=False))
                calls_desc = re.sub(r"</\s*turn\s*>", "</turn_escaped>", calls_desc, flags=re.IGNORECASE)
                conv_lines.append(f'<turn role="assistant_tool_calls">\n{calls_desc}\n</turn>')
            else:
                safe_txt, _ = redact_sensitive_info(str(m.get("content", "")))
                safe_txt = re.sub(r"</\s*turn\s*>", "</turn_escaped>", safe_txt, flags=re.IGNORECASE)
                conv_lines.append(f'<turn role="{role}">\n{safe_txt}\n</turn>')

        merged_input = "\n\n".join(conv_lines)
        gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "max_output_tokens": max(max_tokens, 4096) if active_model.startswith("gemini-4") else max_tokens,
        }
        if disable_thinking and active_model.startswith("gemini-4"):
            gen_cfg["thinking_level"] = "low"

        gemini_tools: list[dict[str, Any]] = []
        for t in sorted_tools:
            fn = t.get("function") or t
            if fn.get("name"):
                safe_desc, _ = redact_sensitive_info(str(fn.get("description") or ""))
                gemini_tools.append(
                    {
                        "type": "function",
                        "name": str(fn["name"]),
                        "description": safe_desc,
                        "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                    }
                )

        kwargs: dict[str, Any] = {
            "model": active_model,
            "input": merged_input,
            "store": False,
            "stream": True,
            "generation_config": gen_cfg,
        }
        if system_instruction:
            kwargs["system_instruction"] = system_instruction
        if gemini_tools:
            kwargs["tools"] = gemini_tools

        in_toks = 0
        out_toks = 0
        cached_toks = 0
        seen_call_ids: set[str] = set()
        seen_call_sigs: set[tuple[str, str]] = set()
        pending_calls: dict[int, dict[str, Any]] = {}

        def _flush_pending(idx_key: int) -> dict[str, Any] | None:
            slot = pending_calls.pop(idx_key, None)
            if slot is None:
                return None
            cid = str(slot["id"])
            name = str(slot["name"])
            if not name or cid in seen_call_ids:
                return None
            seen_call_ids.add(cid)
            raw_json = "".join(slot["arg_chunks"]).strip()
            parsed_args: dict[str, Any] = dict(slot["init_args"])
            if raw_json:
                try:
                    loaded = json.loads(raw_json)
                    if isinstance(loaded, dict):
                        parsed_args.update(loaded)
                    else:
                        parsed_args["value"] = loaded
                except json.JSONDecodeError as exc:
                    parsed_args["__parse_error__"] = str(exc)
                    parsed_args["raw_arguments"] = raw_json
            sig = (name, json.dumps(parsed_args, sort_keys=True, ensure_ascii=False))
            if sig in seen_call_sigs:
                return None
            seen_call_sigs.add(sig)
            return {
                "type": "tool_call",
                "call": ToolCallChunk(call_id=cid, name=name, arguments=parsed_args),
            }

        gemini_stream = self._get_gemini_client().interactions.create(**kwargs)
        try:
            for event in gemini_stream:
                if cancel_check and cancel_check():
                    yield {"type": "cancelled"}
                    return
                ev_type = getattr(event, "event_type", "")
                if ev_type == "error":
                    err_obj = getattr(event, "error", None)
                    raise RuntimeError(f"Gemini stream error: {err_obj}")
                if ev_type == "step.start":
                    step_obj = getattr(event, "step", None)
                    if step_obj is not None and getattr(step_obj, "type", "") == "function_call":
                        raw_idx = getattr(event, "index", None)
                        idx = int(raw_idx) if raw_idx is not None else (max(pending_calls) + 1 if pending_calls else 0)
                        cid = str(getattr(step_obj, "id", "") or f"call_{uuid.uuid4().hex[:10]}")
                        init_args = getattr(step_obj, "arguments", None)
                        pending_calls[idx] = {
                            "id": cid,
                            "name": str(getattr(step_obj, "name", "") or ""),
                            "init_args": dict(init_args) if isinstance(init_args, dict) else {},
                            "arg_chunks": [],
                        }
                elif ev_type == "step.delta":
                    delta_obj = getattr(event, "delta", None)
                    d_type = getattr(delta_obj, "type", "") if delta_obj is not None else ""
                    if d_type == "text":
                        txt = getattr(delta_obj, "text", "") or ""
                        if txt:
                            yield {"type": "token", "delta": txt}
                    elif d_type == "arguments_delta":
                        raw_idx = getattr(event, "index", None)
                        idx = int(raw_idx) if raw_idx is not None else (max(pending_calls) if pending_calls else 0)
                        chunk = getattr(delta_obj, "arguments", None)
                        if idx in pending_calls and chunk is not None:
                            if isinstance(chunk, str):
                                pending_calls[idx]["arg_chunks"].append(chunk)
                            elif isinstance(chunk, dict):
                                pending_calls[idx]["init_args"].update(chunk)
                elif ev_type in ("step.stop", "step.complete"):
                    idx_val = getattr(event, "index", None)
                    if idx_val is not None and int(idx_val) in pending_calls:
                        emitted = _flush_pending(int(idx_val))
                        if emitted is not None:
                            yield emitted
                    step_obj = getattr(event, "step", None)
                    if step_obj is not None and getattr(step_obj, "type", "") == "function_call":
                        cid = str(getattr(step_obj, "id", "") or f"call_{uuid.uuid4().hex[:10]}")
                        s_name = str(getattr(step_obj, "name", ""))
                        args = getattr(step_obj, "arguments", None) or {}
                        norm_args = dict(args) if isinstance(args, dict) else {"value": args}
                        sig = (s_name, json.dumps(norm_args, sort_keys=True, ensure_ascii=False))
                        if cid not in seen_call_ids and sig not in seen_call_sigs:
                            seen_call_ids.add(cid)
                            seen_call_sigs.add(sig)
                            yield {
                                "type": "tool_call",
                                "call": ToolCallChunk(
                                    call_id=cid,
                                    name=s_name,
                                    arguments=norm_args,
                                ),
                            }
                elif ev_type in ("interaction.completed", "interaction.complete"):
                    for leftover_idx in sorted(pending_calls):
                        emitted = _flush_pending(leftover_idx)
                        if emitted is not None:
                            yield emitted
                    inter = getattr(event, "interaction", None)
                    if inter is not None:
                        usage = getattr(inter, "usage", None)
                        if usage is not None:
                            in_toks = int(getattr(usage, "total_input_tokens", 0) or 0)
                            thought_toks = int(getattr(usage, "total_thought_tokens", 0) or 0)
                            out_toks = int(getattr(usage, "total_output_tokens", 0) or 0) + thought_toks
                            cached_toks = int(getattr(usage, "total_cached_tokens", 0) or 0)
                        for step_obj in getattr(inter, "steps", None) or []:
                            if getattr(step_obj, "type", "") == "function_call":
                                cid = str(getattr(step_obj, "id", "") or f"call_{uuid.uuid4().hex[:10]}")
                                s_name = str(getattr(step_obj, "name", ""))
                                args = getattr(step_obj, "arguments", None) or {}
                                norm_args = dict(args) if isinstance(args, dict) else {"value": args}
                                sig = (s_name, json.dumps(norm_args, sort_keys=True, ensure_ascii=False))
                                if cid not in seen_call_ids and sig not in seen_call_sigs:
                                    seen_call_ids.add(cid)
                                    seen_call_sigs.add(sig)
                                    yield {
                                        "type": "tool_call",
                                        "call": ToolCallChunk(
                                            call_id=cid,
                                            name=s_name,
                                            arguments=norm_args,
                                        ),
                                    }
        finally:
            if hasattr(gemini_stream, "close"):
                gemini_stream.close()

        for leftover_idx in sorted(pending_calls):
            emitted = _flush_pending(leftover_idx)
            if emitted is not None:
                yield emitted

        observe_kv_cache_tokens(in_toks, cached_toks)
        yield {
            "type": "usage",
            "provider": "gemini",
            "model": active_model,
            "input_tokens": in_toks,
            "output_tokens": out_toks,
            "cached_tokens": cached_toks,
        }

    def evaluate_binary_criteria(
        self,
        context_text: str,
        questions: dict[str, str],
    ) -> list[DecisionScore]:
        """调用 gemini-decision-1 批量做校准型是/否判定（用于 RAG 忠实度与幻觉评测）。"""
        safe_context, _ = redact_sensitive_info(context_text)
        formatted_questions = {
            key: {"type": "noul", "instructions": redact_sensitive_info(instr)[0]}
            for key, instr in questions.items()
        }
        result = self._get_gemini_beta_client().decisions.create(
            model=self.settings.gemini_decision_model,
            input=safe_context,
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


def list_available_models(settings: Settings | None = None) -> dict[str, Any]:
    """动态枚举可选模型目录（本地 Ollama 在线检测 + 云端 Gemini 配置清单），供对话台 Model Picker 使用。"""
    import httpx

    from boardops.harness.context import get_model_context_window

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
                                "context_window_tokens": get_model_context_window(mname, "local"),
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
                "context_window_tokens": get_model_context_window(cfg.local_llm_model, "local"),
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

    cloud_models: list[dict[str, Any]] = []
    if cfg.minimax_api_key.strip() or cfg.default_llm_provider == "minimax":
        cloud_models.append(
            {
                "provider": "minimax",
                "id": cfg.minimax_model,
                "label": cfg.minimax_model,
                "size_gb": None,
                "badge": "MiniMax 云端主力 · 推荐",
                "context_window_tokens": get_model_context_window(cfg.minimax_model, "minimax"),
                "available": bool(cfg.minimax_api_key.strip()),
            }
        )
        if cfg.minimax_fallback_model and cfg.minimax_fallback_model != cfg.minimax_model:
            cloud_models.append(
                {
                    "provider": "minimax",
                    "id": cfg.minimax_fallback_model,
                    "label": cfg.minimax_fallback_model,
                    "size_gb": None,
                    "badge": "MiniMax 高速备用",
                    "context_window_tokens": get_model_context_window(
                        cfg.minimax_fallback_model, "minimax"
                    ),
                    "available": bool(cfg.minimax_api_key.strip()),
                }
            )
    if cfg.cloud_llm_base_url.strip() and cfg.cloud_llm_model.strip():
        cloud_models.append(
            {
                "provider": "openai_compat",
                "id": cfg.cloud_llm_model,
                "label": cfg.cloud_llm_model,
                "size_gb": None,
                "badge": "OpenAI 兼容云端",
                "context_window_tokens": get_model_context_window(cfg.cloud_llm_model, "openai_compat"),
                "available": bool(cfg.cloud_llm_api_key.strip()),
            }
        )
    cloud_models.extend(
        [
            {
                "provider": "gemini",
                "id": cfg.gemini_model,
                "label": cfg.gemini_model,
                "size_gb": None,
                "badge": "云端旗舰 + 多模态",
                "context_window_tokens": get_model_context_window(cfg.gemini_model, "gemini"),
                "available": bool(cfg.gemini_api_key),
            },
            {
                "provider": "gemini",
                "id": cfg.gemini_judge_model,
                "label": cfg.gemini_judge_model,
                "size_gb": None,
                "badge": "云端轻量快速",
                "context_window_tokens": get_model_context_window(cfg.gemini_judge_model, "gemini"),
                "available": bool(cfg.gemini_api_key),
            },
        ]
    )

    default_provider = "gemini" if (cfg.demo_mode and cfg.gemini_api_key) else cfg.default_llm_provider
    default_model = (
        local_models[0]["id"]
        if default_provider == "local"
        else cfg.resolve_default_model(default_provider)
    )
    return {
        "default_provider": default_provider,
        "default_model": default_model,
        "ollama_reachable": ollama_reachable,
        "minimax_configured": bool(cfg.minimax_api_key.strip()),
        "gemini_configured": bool(cfg.gemini_api_key),
        "demo_mode": cfg.demo_mode,
        "models": [*local_models, *cloud_models],
    }
