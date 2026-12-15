"""第 4 周多模态硬件图表与波形截图分析模块。

核心能力：
1. 将芯片 PDF 手册的指定图表页（如 SPI 时序图、PLL 功能框图、锁定检测流程图）直接渲染为高清 PNG，
   既支持前端可视化展示，也支持送入多模态模型提取纯文本解析器读不懂的时序/框图约束。
2. 支持用户上传示波器波形截图、逻辑分析仪截图或原理图局部截图，结合问题输出结构化排查建议。
3. 双后端路由：
   - provider="gemini"：调用最新官方 google-genai Interactions API（gemini-4-hydrogen），
     使用标准 ImageContent ({type: "image", data: base64, mime_type: ...})；
   - provider="local" ：调用本机 Ollama 视觉模型（如 llava / qwen3-vl）走 OpenAI 兼容 image_url，
     满足内网纯离线隐私场景。
"""

from __future__ import annotations

import base64
import re
import time
from pathlib import Path

import pymupdf
from google import genai
from google.genai import _interactions_errors
from openai import OpenAI
from pydantic import BaseModel, Field

from boardops.config import Settings, get_settings
from boardops.llm.client import ProviderName, extract_interaction_text, is_cloud_provider
from boardops.ops.guardrails import redact_sensitive_info

MULTIMODAL_SYSTEM_PROMPT = """你是资深硬件与嵌入式系统工程师（擅长 FPGA、锁相环 PLL、SPI/I2C 时序、电源上电时序与示波器波形分析）。
请仔细观察提供的硬件图表（芯片框图、时序图、寄存器位图、原理图或示波器波形截图），严格依据图像中可见内容作答：
1. 先用一句话概括图像展示的核心模块或信号现象；
2. 逐条列出关键工程约束、时序关系、信号异常点或引脚连接关系（禁止编造图中看不清的数值）；
3. 给出 2-4 条可直接落地的硬件/底软排查或配置建议。
请使用清晰、专业的中文回复，芯片型号、引脚名、寄存器名保留英文原文。"""


class DatasheetDiagramPreset(BaseModel):
    """内置的公开芯片手册代表性图表页（方便前端一键预览与多模态解析演示）。"""

    preset_id: str
    title: str
    pdf_file: str
    page: int
    suggested_question: str


class MultimodalAnalysisResult(BaseModel):
    """多模态图表/波形分析返回结构体。"""

    provider: str
    model: str
    question: str
    latency_ms: float
    total_tokens: int = 0
    analysis_markdown: str
    source_label: str = ""
    warnings: list[str] = Field(default_factory=list)


# 精选自已下载公开 TI 手册的 4 张经典工程图表页（零涉密，覆盖时序图、框图、状态流程图）
DATASHEET_DIAGRAM_PRESETS: list[DatasheetDiagramPreset] = [
    DatasheetDiagramPreset(
        preset_id="lmk_spi_timing",
        title="LMK04828 SPI 读写时序图（P.25）",
        pdf_file="ti_lmk04828_datasheet.pdf",
        page=25,
        suggested_question="请解读图中 SPI 写操作与读操作的时序关系：CS*、SCLK、SDIO 采样边沿以及 A12-A0/D7-D0 帧顺序有什么约束？",
    ),
    DatasheetDiagramPreset(
        preset_id="lmk_block_diagram",
        title="LMK04828 双环路 PLL 功能框图（P.35）",
        pdf_file="ti_lmk04828_datasheet.pdf",
        page=35,
        suggested_question="请根据该功能框图梳理 CLKin0/1/2 → PLL1 → OSCin → PLL2 → 内部 VCO → 时钟输出的完整信号链路，指出参考时钟丢失会先影响哪一级。",
    ),
    DatasheetDiagramPreset(
        preset_id="lmk_dld_flowchart",
        title="LMK04828 数字锁定检测 DLD 状态流程图（P.47）",
        pdf_file="ti_lmk04828_datasheet.pdf",
        page=47,
        suggested_question="请按图中流程图说明 PLLX Lock Detected 置 True/False 的状态机转移条件，以及 PLLX_DLD_CNT 计数器的清零触发条件。",
    ),
    DatasheetDiagramPreset(
        preset_id="lmx_block_diagram",
        title="LMX2594 15GHz 射频 PLL 功能框图（P.19）",
        pdf_file="ti_lmx2594_datasheet.pdf",
        page=19,
        suggested_question="请结合框图说明 LMX2594 输入倍频/分频链、小数 N 分频器、VCO 与 RFoutA/RFoutB 输出通道之间的连接架构。",
    ),
]


def render_pdf_page_png_bytes(pdf_path: Path, page_num: int, *, dpi: int = 150) -> bytes:
    """将 PDF 指定页（1-based）渲染为 PNG 二进制字节流，供前端展示或视觉模型输入。"""
    if not pdf_path.exists():
        raise FileNotFoundError(f"芯片手册文件不存在: {pdf_path}")
    with pymupdf.open(pdf_path) as doc:
        if page_num < 1 or page_num > len(doc):
            raise ValueError(f"页码 {page_num} 超出范围 [1, {len(doc)}]")
        page = doc[page_num - 1]
        pix = page.get_pixmap(dpi=dpi)
        return pix.tobytes("png")


def load_preset_png_bytes(
    preset: DatasheetDiagramPreset,
    settings: Settings | None = None,
    *,
    dpi: int = 140,
) -> bytes:
    """优先读取预渲染的静态 PNG（适配 Cloud Run 无原始大 PDF 镜像），缺失时回退实时渲染 PDF。"""
    cfg = settings or get_settings()
    cached_png = cfg.preset_images_dir / f"{preset.preset_id}.png"
    if cached_png.exists():
        return cached_png.read_bytes()
    return render_pdf_page_png_bytes(cfg.datasheets_dir / preset.pdf_file, preset.page, dpi=dpi)


def validate_image_magic_bytes(data: bytes, mime_type: str) -> bool:
    """校验图片字节魔数与声明的 MIME 类型匹配（阻断伪造 SVG/HTML/脚本载荷）。"""
    if len(data) < 12:
        return False
    mt = (mime_type or "").split(";", 1)[0].strip().lower()
    if mt == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mt in ("image/jpeg", "image/jpg"):
        return data.startswith(b"\xff\xd8\xff")
    if mt == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if mt == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


class MultimodalHardwareAnalyzer:
    """多模态硬件图表/波形分析器（同时支持 Gemini Interactions API 与本地 Ollama 视觉模型）。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def analyze_image_bytes(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/png",
        question: str,
        provider: ProviderName | None = None,
        model: str | None = None,
        source_label: str = "uploaded_image",
    ) -> MultimodalAnalysisResult:
        """分析硬件图表或示波器截图，输出结构化中文解读（强制 10 MiB 上限、魔数校验并严守本地数据驻留策略）。"""
        if len(image_bytes) > 10 * 1024 * 1024:
            raise ValueError("上传图片大小超过 10 MiB 安全上限，已拒绝解析。")
        if not validate_image_magic_bytes(image_bytes, mime_type):
            raise ValueError(
                f"上传图片二进制魔数与声明 MIME 类型 '{mime_type}' 不匹配，已拒绝解析。"
            )
        cloud_allowed = (
            self.settings.demo_mode
            or is_cloud_provider(self.settings.default_llm_provider)
            or self.settings.allow_cloud_fallback_for_confidential
        )
        if provider is not None:
            active_provider: ProviderName = provider
        elif self.settings.gemini_api_key and cloud_allowed:
            active_provider = "gemini"
        else:
            active_provider = "local"

        # MiniMax-M4 原生支持多模态 image_url；旧版 MiniMax (M2.x) / 通用纯文本通道不支持图像，若允许 Gemini 则回退 Gemini 否则显式报错
        requested_mm_model = (model or self.settings.minimax_model or "").strip()
        minimax_native_vision = active_provider == "minimax" and "m4" in requested_mm_model.lower()
        if active_provider in ("minimax", "openai_compat") and not minimax_native_vision:
            if self.settings.gemini_api_key and cloud_allowed:
                active_provider = "gemini"
                model = self.settings.gemini_model
            else:
                raise ValueError(
                    f"模型后端 '{active_provider}' 当前不支持多模态图像分析，请切换为 MiniMax-M4 / Gemini 视觉模型或本地视觉模型（如 qwen3.5:9b / qwen3.6:35b-a3b）。"
                )
        b64_data = base64.b64encode(image_bytes).decode("ascii")
        t0 = time.perf_counter()

        if minimax_native_vision:
            if not cloud_allowed:
                raise ValueError(
                    "当前环境启用了本地数据驻留策略（allow_cloud_fallback_for_confidential=false），"
                    "禁止将图像发送至云端 MiniMax-M4 API，请改用本地视觉模型。"
                )
            if not self.settings.minimax_api_key:
                raise ValueError(
                    "未配置 MINIMAX_API_KEY。请配置后重试，或切换为本地视觉模型（qwen3.5:9b / qwen3.6:35b-a3b）。"
                )
            safe_question, redacted_tags = redact_sensitive_info(question)
            active_model = requested_mm_model or "MiniMax-M4"
            client = OpenAI(
                base_url=self.settings.minimax_base_url,
                api_key=self.settings.minimax_api_key,
                timeout=self.settings.llm_timeout_sec,
            )
            try:
                resp = client.chat.completions.create(
                    model=active_model,
                    messages=[
                        {"role": "system", "content": MULTIMODAL_SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": safe_question},
                                {
                                    "type": "image_url",
                                    "image_url": {"url": f"data:{mime_type};base64,{b64_data}"},
                                },
                            ],
                        },
                    ],
                    temperature=0.1,
                    max_tokens=4096,
                    extra_body={"reasoning_effort": "low"},
                    timeout=self.settings.llm_timeout_sec,
                )
            finally:
                if hasattr(client, "close"):
                    client.close()
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            usage = resp.usage
            raw_md = (resp.choices[0].message.content or "").strip()
            clean_md = re.sub(
                r"<think>.*?</think>", "", raw_md, flags=re.DOTALL | re.IGNORECASE
            ).strip()
            warnings_out = (
                [f"外发云端前已自动脱敏敏感字段：{', '.join(redacted_tags)}"]
                if redacted_tags
                else []
            )
            return MultimodalAnalysisResult(
                provider="minimax",
                model=active_model,
                question=safe_question,
                latency_ms=elapsed_ms,
                total_tokens=getattr(usage, "total_tokens", 0) or 0,
                analysis_markdown=clean_md,
                source_label=source_label,
                warnings=warnings_out,
            )

        if active_provider == "gemini":
            if not cloud_allowed:
                raise ValueError(
                    "当前环境启用了本地数据驻留策略（allow_cloud_fallback_for_confidential=false），"
                    "禁止将图像发送至云端 Gemini API，请改用本地视觉模型。"
                )
            if not self.settings.gemini_api_key:
                raise ValueError(
                    "未配置 GEMINI_API_KEY。请在 .env 中填入 Google AI Studio Key，"
                    "或将 provider 切换为 'local' 使用本机 Ollama 视觉模型（如 llava）。"
                )
            safe_question, redacted_tags = redact_sensitive_info(question)
            active_model = model or self.settings.gemini_model
            timeout_ms = max(5_000, int(self.settings.llm_timeout_sec * 1000))
            client = genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options={"timeout": timeout_ms},
            )
            gen_cfg: dict[str, object] = {"temperature": 0.1, "max_output_tokens": 4096}
            if active_model.startswith("gemini-4"):
                # 实测高密度时序图在 low 档偶发空输出，medium 档可稳定提取 ns 级建立/保持时间与相噪约束
                gen_cfg["thinking_level"] = "medium"
            interaction = None
            try:
                for attempt in range(3):
                    try:
                        interaction = client.interactions.create(
                            model=active_model,
                            system_instruction=MULTIMODAL_SYSTEM_PROMPT,
                            input=[
                                {"type": "image", "data": b64_data, "mime_type": mime_type},
                                {"type": "text", "text": safe_question},
                            ],
                            store=False,
                            generation_config=gen_cfg,
                        )
                        break
                    except _interactions_errors.APIStatusError as exc:
                        if getattr(exc, "status_code", 0) in (429, 503) and attempt < 2:
                            time.sleep(3.0 * (attempt + 1))
                            continue
                        raise
            finally:
                if hasattr(client, "close"):
                    client.close()
            assert interaction is not None
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            usage = interaction.usage
            warnings_out = (
                [f"外发云端前已自动脱敏敏感字段：{', '.join(redacted_tags)}"]
                if redacted_tags
                else []
            )
            return MultimodalAnalysisResult(
                provider="gemini",
                model=active_model,
                question=safe_question,
                latency_ms=elapsed_ms,
                total_tokens=getattr(usage, "total_tokens", 0) or 0,
                analysis_markdown=extract_interaction_text(interaction),
                source_label=source_label,
                warnings=warnings_out,
            )

        # 本地私有化视觉路径：通过 Ollama OpenAI 兼容多模态接口调用视觉模型（避免纯文本默认模型覆盖本地 VLM）
        cand_local_m = (model or "").strip()
        if not cand_local_m or (
            cand_local_m == self.settings.local_llm_model
            and not any(
                tag in cand_local_m.lower()
                for tag in (
                    "llava",
                    "vl",
                    "vision",
                    "minicpm-v",
                    "gemma3",
                    "qwen3.5",
                    "qwen3.6",
                    "qwen4",
                )
            )
        ):
            active_model = (self.settings.local_vision_model or "").strip() or "qwen3.5:9b"
        else:
            active_model = cand_local_m
        client = OpenAI(
            base_url=self.settings.local_llm_base_url,
            api_key=self.settings.local_llm_api_key,
            timeout=self.settings.llm_timeout_sec,
        )
        req_kwargs: dict[str, object] = {
            "model": active_model,
            "messages": [
                {"role": "system", "content": MULTIMODAL_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": question},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime_type};base64,{b64_data}"},
                        },
                    ],
                },
            ],
            "temperature": 0.1,
            "max_tokens": 1536,
            "timeout": self.settings.llm_timeout_sec,
        }
        base_low = (self.settings.local_llm_base_url or "").lower()
        if "11434" in base_low or "ollama" in base_low:
            req_kwargs["extra_body"] = {"think": False, "reasoning_effort": "none"}
        try:
            resp = client.chat.completions.create(**req_kwargs)  # type: ignore[arg-type]
        finally:
            if hasattr(client, "close"):
                client.close()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        usage = resp.usage
        raw_md = (resp.choices[0].message.content or "").strip()
        clean_md = re.sub(
            r"<think>.*?</think>", "", raw_md, flags=re.DOTALL | re.IGNORECASE
        ).strip()
        return MultimodalAnalysisResult(
            provider="local",
            model=active_model,
            question=question,
            latency_ms=elapsed_ms,
            total_tokens=getattr(usage, "total_tokens", 0) or 0,
            analysis_markdown=clean_md,
            source_label=source_label,
            warnings=[
                "当前使用本地轻量视觉模型进行离线隐私演示；若需高精度小字时序图解读，填入 GEMINI_API_KEY 后可一键切换 Gemini 4 多模态。"
            ],
        )

    def analyze_datasheet_preset(
        self,
        preset_id: str,
        *,
        question: str | None = None,
        provider: ProviderName | None = None,
        model: str | None = None,
    ) -> tuple[MultimodalAnalysisResult, bytes]:
        """渲染并分析内置芯片手册经典图表页。"""
        preset = next((p for p in DATASHEET_DIAGRAM_PRESETS if p.preset_id == preset_id), None)
        if preset is None:
            known = [p.preset_id for p in DATASHEET_DIAGRAM_PRESETS]
            raise ValueError(f"未知图表预设 '{preset_id}'，可选: {known}")
        png_bytes = load_preset_png_bytes(preset, self.settings, dpi=150)
        res = self.analyze_image_bytes(
            png_bytes,
            mime_type="image/png",
            question=question or preset.suggested_question,
            provider=provider,
            model=model,
            source_label=f"{preset.pdf_file} P.{preset.page}",
        )
        return res, png_bytes
