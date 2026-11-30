"""统一大模型网关：封装本地私有化推理（Ollama/vLLM）与云端 Gemini Interactions API。"""

from __future__ import annotations

import re
import time
from typing import Any, Literal

from google import genai
from openai import OpenAI
from pydantic import BaseModel, Field

from boardops.config import Settings, get_settings

# 允许的模型后端类型枚举（类似 C 中的 enum）
ProviderName = Literal["local", "gemini"]


class LLMResponse(BaseModel):
    """统一的大模型返回结构体：抹平本地与云端 SDK 的字段差异，方便统一监控耗时与 Token。"""

    text: str
    provider: ProviderName
    model: str
    latency_ms: float
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0  # 命中长上下文缓存（Context Caching）的 Token 数
    total_tokens: int = 0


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
            self._gemini_client = genai.Client(api_key=self.settings.gemini_api_key)
        return self._gemini_client

    def _get_gemini_beta_client(self) -> genai.Client:
        """获取 Gemini v1beta 客户端（Decisions API 校准评分接口需要 v1beta）。"""
        if not self.settings.gemini_api_key:
            raise ValueError("调用 Gemini Decisions API 需要配置 GEMINI_API_KEY。")
        if self._gemini_beta_client is None:
            self._gemini_beta_client = genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options={"api_version": "v1beta"},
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

        # 分支 1：本地私有化推理（数据不出本机，兼容 Ollama / vLLM）
        if active_provider == "local":
            active_model = model or self.settings.local_llm_model
            messages: list[dict[str, str]] = []
            if system_instruction:
                messages.append({"role": "system", "content": system_instruction})
            messages.append({"role": "user", "content": prompt})

            local_kwargs: dict[str, Any] = {
                "model": active_model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if json_mode:
                # 约束采样器直接输出合法 JSON，避免 Markdown 包装或截断
                local_kwargs["response_format"] = {"type": "json_object"}
            if disable_thinking:
                # Ollama OpenAI 兼容层可能忽略 extra_body.think；对 Qwen3 额外注入原生 /no_think 指令确保生效
                if "qwen3" in active_model.lower():
                    messages[-1]["content"] = f"/no_think\n{messages[-1]['content']}"
                local_kwargs["extra_body"] = {"think": False}

            resp = self._get_local_client().chat.completions.create(**local_kwargs)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            usage = resp.usage
            raw_text = (resp.choices[0].message.content or "").strip()
            # 清理思考模型可能残留的 <think>...</think> 块，保证前端与评测看到干净正文
            text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()
            return LLMResponse(
                text=text,
                provider="local",
                model=active_model,
                latency_ms=round(elapsed_ms, 2),
                input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                output_tokens=getattr(usage, "completion_tokens", 0) or 0,
                total_tokens=getattr(usage, "total_tokens", 0) or 0,
            )

        # 分支 2：云端 Gemini Interactions API（google-genai >= 3.5.0 官方推荐接口）
        active_model = model or self.settings.gemini_model
        kwargs: dict[str, Any] = {
            "model": active_model,
            "input": prompt,
            "store": False,  # 单次无状态调用，关闭服务端历史存储以减少隐私留存
            "generation_config": {
                "temperature": temperature,
                "max_output_tokens": max_tokens,
            },
        }
        if json_mode:
            kwargs["response_mime_type"] = "application/json"
        if system_instruction:
            kwargs["system_instruction"] = system_instruction
        if cached_content:
            # 传入已创建的长上下文缓存 ID（用于“长上下文 vs RAG”对照实验）
            kwargs["cached_content"] = cached_content

        interaction = self._get_gemini_client().interactions.create(**kwargs)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        usage = interaction.usage
        return LLMResponse(
            text=(interaction.output_text or "").strip(),
            provider="gemini",
            model=active_model,
            latency_ms=round(elapsed_ms, 2),
            input_tokens=getattr(usage, "total_input_tokens", 0) or 0,
            output_tokens=getattr(usage, "total_output_tokens", 0) or 0,
            cached_tokens=getattr(usage, "total_cached_tokens", 0) or 0,
            total_tokens=getattr(usage, "total_tokens", 0) or 0,
        )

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
