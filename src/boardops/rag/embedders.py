"""统一向量嵌入协议与多后端实现（Ollama / OpenAI 兼容端点 / 本地 PyTorch Qwen3-Embedding-4B MRL 1024d）。"""

from __future__ import annotations

import logging
import math
import threading
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

from boardops.config import Settings
from boardops.rag.baseline import OllamaEmbedder

logger = logging.getLogger(__name__)

QWEN3_DEFAULT_QUERY_INSTRUCTION = (
    "Given a hardware, embedded firmware, or telecom network troubleshooting query, "
    "retrieve relevant datasheet, 3GPP specification, kernel documentation, or log passages"
)


def mrl_truncate_and_normalize(vec: list[float], target_dim: int | None = None) -> list[float]:
    """Matryoshka (MRL) 嵌套降维 + L2 单位球面归一化（保证余弦相似度与 Qdrant/ES 维度严格对齐）。"""
    clipped = (
        vec[:target_dim] if (target_dim and target_dim > 0 and len(vec) > target_dim) else list(vec)
    )
    norm = math.sqrt(sum(x * x for x in clipped))
    if norm <= 1e-12:
        return [float(x) for x in clipped]
    return [float(x / norm) for x in clipped]


def format_qwen3_query(query: str, instruction: str = QWEN3_DEFAULT_QUERY_INSTRUCTION) -> str:
    """按 Qwen3-Embedding 指令感知格式包装查询语句（仅查询侧加指令，文档侧保持原文）。"""
    clean = query.strip()
    if clean.startswith("Instruct:"):
        return clean
    return f"Instruct: {instruction}\nQuery: {clean}"


@runtime_checkable
class EmbedderProtocol(Protocol):
    """统一向量嵌入协议（屏蔽 Ollama / OpenAI / Local HF 差异）。"""

    def embed_batch(self, texts: list[str], *, batch_size: int = 16) -> list[list[float]]: ...


class OpenAICompatEmbedder:
    """调用标准 OpenAI `/v1/embeddings` 接口（兼容 vLLM / TEI / SiliconFlow / Ollama `/v1`）。"""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str = "",
        target_dim: int | None = None,
        use_qwen3_instruction: bool = False,
        timeout_sec: float = 60.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.target_dim = target_dim
        self.use_qwen3_instruction = bool(use_qwen3_instruction)
        self._owns_client = http_client is None
        if http_client is not None:
            self._client = http_client
        else:
            headers = {"Content-Type": "application/json"}
            if api_key.strip():
                headers["Authorization"] = f"Bearer {api_key.strip()}"
            self._client = httpx.Client(
                base_url=self.base_url, headers=headers, timeout=timeout_sec
            )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def embed_batch(
        self,
        texts: list[str],
        *,
        batch_size: int = 32,
        is_query: bool = False,
    ) -> list[list[float]]:
        if not texts:
            return []
        prepared = [
            format_qwen3_query(t) if (is_query and self.use_qwen3_instruction) else t for t in texts
        ]
        all_vecs: list[list[float]] = []
        step = max(1, int(batch_size))
        for i in range(0, len(prepared), step):
            batch = prepared[i : i + step]
            payload: dict[str, Any] = {"model": self.model, "input": batch}
            resp = self._client.post("/embeddings", json=payload)
            if resp.status_code != 200:
                raise RuntimeError(
                    f"OpenAI 兼容 Embedding 调用失败 ({resp.status_code}): {resp.text[:300]}"
                )
            data = resp.json().get("data", [])
            data_sorted = sorted(data, key=lambda x: int(x.get("index", 0)))
            for item in data_sorted:
                raw_vec = [float(x) for x in item["embedding"]]
                all_vecs.append(mrl_truncate_and_normalize(raw_vec, self.target_dim))
        return all_vecs


class LocalHFEmbedder:
    """本地 PyTorch/Transformers 满血嵌入器（面向 RTX 5090 D 32GB 跑 Qwen3-Embedding-4B BF16 + MRL 1024d）。"""

    def __init__(
        self,
        model_name_or_path: str | Path,
        *,
        target_dim: int = 1024,
        max_length: int = 2048,
        device: str = "auto",
    ) -> None:
        self.model_name_or_path = str(model_name_or_path)
        self.target_dim = target_dim
        self.max_length = max_length
        self.device_pref = device
        self._is_qwen3 = "qwen3" in self.model_name_or_path.lower()
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._tokenizer: Any | None = None
        self._model: Any | None = None
        self._device: str = "cpu"

    def _load(self) -> None:
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            import torch
            from transformers import AutoModel, AutoTokenizer

            use_cuda = (
                torch.cuda.is_available()
                if self.device_pref == "auto"
                else self.device_pref.startswith("cuda")
            )
            self._device = "cuda" if use_cuda else "cpu"
            dtype = torch.bfloat16 if use_cuda else torch.float32
            self._tokenizer = AutoTokenizer.from_pretrained(
                self.model_name_or_path,
                padding_side="left" if self._is_qwen3 else "right",
            )
            self._model = AutoModel.from_pretrained(
                self.model_name_or_path,
                dtype=dtype,
            )
            self._model.to(self._device)
            self._model.eval()
            logger.info(
                "Loaded LocalHFEmbedder '%s' on %s (target_dim=%d, max_length=%d)",
                self.model_name_or_path,
                self._device,
                self.target_dim,
                self.max_length,
            )

    def embed_batch(
        self,
        texts: list[str],
        *,
        batch_size: int = 64,
        is_query: bool = False,
    ) -> list[list[float]]:
        if not texts:
            return []
        self._load()
        assert self._tokenizer is not None and self._model is not None
        import torch
        import torch.nn.functional as F

        prepared = [format_qwen3_query(t) if (is_query and self._is_qwen3) else t for t in texts]
        # 按文本长度排序分批以大幅减少 padding 计算浪费，编码后再还原原始顺序
        order = sorted(range(len(prepared)), key=lambda idx: len(prepared[idx]))
        out: list[list[float]] = [[] for _ in range(len(prepared))]
        step = max(1, int(batch_size))
        with self._infer_lock, torch.inference_mode():
            for i in range(0, len(order), step):
                idx_slice = order[i : i + step]
                batch = [prepared[j] for j in idx_slice]
                encoded = self._tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self.max_length,
                    return_tensors="pt",
                )
                encoded = {k: v.to(self._device, non_blocking=True) for k, v in encoded.items()}
                model_out = self._model(**encoded)
                hidden = model_out.last_hidden_state
                pooled = hidden[:, -1, :] if self._is_qwen3 else hidden[:, 0, :]
                if self.target_dim and self.target_dim > 0 and pooled.shape[-1] > self.target_dim:
                    pooled = pooled[:, : self.target_dim]
                normed = F.normalize(pooled.float(), p=2, dim=-1).cpu().tolist()
                for orig_idx, vec in zip(idx_slice, normed, strict=True):
                    out[orig_idx] = vec
        return out


def create_embedder(settings: Settings) -> EmbedderProtocol:
    """根据全局配置实例化对应 Embedding 后端（默认保持 Ollama bge-m3 零破坏兼容）。"""
    provider = settings.embed_provider
    if provider == "openai_compat":
        base = settings.embed_base_url.strip() or f"{settings.ollama_base_url.rstrip('/')}/v1"
        model = settings.embed_model_name.strip() or settings.local_embed_model
        return OpenAICompatEmbedder(
            base_url=base,
            model=model,
            api_key=settings.embed_api_key,
            target_dim=settings.embed_mrl_dim or settings.embed_vector_dim,
            use_qwen3_instruction="qwen3" in model.lower(),
        )
    if provider == "local_hf":
        model_ref = settings.embed_model_name.strip() or "Qwen/Qwen3-Embedding-4B"
        return LocalHFEmbedder(
            model_ref,
            target_dim=settings.embed_mrl_dim or settings.embed_vector_dim,
        )
    return OllamaEmbedder(
        base_url=settings.ollama_base_url,
        model=settings.local_embed_model,
    )
