"""精排器扩展模块：支持 Qwen3-Reranker-4B（BF16 Yes/No 对数概率精排）与既有 BGE-Reranker-v2-M3 自动路由。"""

from __future__ import annotations

import logging
import math
import threading
from pathlib import Path
from typing import Any

from boardops.config import Settings

logger = logging.getLogger(__name__)

_QWEN3_RERANK_PREFIX = (
    "<|im_start|>system\nJudge whether the Document meets the requirements based on the Query "
    'and the Instruct provided. Note that the answer can only be "yes" or "no".<|im_end|>\n'
    "<|im_start|>user\n"
)
_QWEN3_RERANK_SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
_QWEN3_RERANK_INSTRUCT = (
    "Given a hardware, embedded firmware, or telecom troubleshooting query, "
    "judge if the document passage provides directly relevant evidence."
)


class NoopReranker:
    """关闭精排或无本地权重时的透传排序器。"""

    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int,
    ) -> list[tuple[dict[str, Any], float]]:
        _ = query
        return [(doc, round(1.0 - idx * 0.01, 4)) for idx, doc in enumerate(candidates[:top_k])]


class Qwen3Reranker:
    """本地 Qwen3-Reranker-4B 交叉编码精排器（BF16 推理，权重缺失时安全降级透传防崩溃）。"""

    def __init__(self, model_path: str | Path, *, max_length: int = 2048) -> None:
        self.model_path = Path(model_path)
        self.model_ref = str(model_path)
        self.max_length = max_length
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._tokenizer: Any | None = None
        self._model: Any | None = None
        self._device = "cpu"
        self._yes_id: int | None = None
        self._no_id: int | None = None
        self._load_failed = False

    def _load(self) -> bool:
        if self._model is not None:
            return True
        if self._load_failed:
            return False
        with self._lock:
            if self._model is not None:
                return True
            if self._load_failed:
                return False
            if not self.model_path.exists() and "/" not in self.model_ref:
                self._load_failed = True
                return False
            try:
                import torch
                from transformers import AutoModelForCausalLM, AutoTokenizer

                self._device = "cuda" if torch.cuda.is_available() else "cpu"
                dtype = torch.bfloat16 if self._device == "cuda" else torch.float32
                self._tokenizer = AutoTokenizer.from_pretrained(self.model_ref, padding_side="left")
                try:
                    self._model = AutoModelForCausalLM.from_pretrained(self.model_ref, dtype=dtype)
                except TypeError:
                    self._model = AutoModelForCausalLM.from_pretrained(
                        self.model_ref, torch_dtype=dtype
                    )
                self._model.to(self._device)
                self._model.eval()
                yes_id = self._tokenizer.convert_tokens_to_ids("yes")
                no_id = self._tokenizer.convert_tokens_to_ids("no")
                if (
                    not isinstance(yes_id, int)
                    or yes_id < 0
                    or not isinstance(no_id, int)
                    or no_id < 0
                ):
                    raise ValueError(
                        f"Tokenizer missing valid yes/no token ids: yes={yes_id!r}, no={no_id!r}"
                    )
                self._yes_id = yes_id
                self._no_id = no_id
                logger.info("Loaded Qwen3Reranker '%s' on %s", self.model_ref, self._device)
                return True
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Qwen3Reranker unavailable (%s); degrading to score pass-through.", exc
                )
                self._load_failed = True
                return False

    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int,
    ) -> list[tuple[dict[str, Any], float]]:
        if not candidates:
            return []
        if not self._load():
            return [(doc, round(1.0 - idx * 0.01, 4)) for idx, doc in enumerate(candidates[:top_k])]
        assert self._tokenizer is not None and self._model is not None
        assert self._yes_id is not None and self._no_id is not None
        import torch

        prompts = [
            f"{_QWEN3_RERANK_PREFIX}<Instruct>: {_QWEN3_RERANK_INSTRUCT}\n"
            f"<Query>: {query}\n<Document>: {str(c.get('child_text', ''))[:1800]}{_QWEN3_RERANK_SUFFIX}"
            for c in candidates
        ]
        scores: list[float] = []
        with self._infer_lock, torch.inference_mode():
            for i in range(0, len(prompts), 8):
                batch = prompts[i : i + 8]
                inputs = self._tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self.max_length,
                    return_tensors="pt",
                )
                inputs = {k: v.to(self._device) for k, v in inputs.items()}
                logits = self._model(**inputs).logits[:, -1, :]
                yes_logits = logits[:, self._yes_id].float()
                no_logits = logits[:, self._no_id].float()
                for y, n in zip(yes_logits.tolist(), no_logits.tolist(), strict=True):
                    # 数值稳定二分类 softmax 概率
                    m = max(y, n)
                    py = math.exp(y - m)
                    pn = math.exp(n - m)
                    scores.append(round(py / (py + pn), 4))
        paired = list(zip(candidates, scores, strict=True))
        paired.sort(key=lambda x: x[1], reverse=True)
        return paired[:top_k]


def create_reranker(settings: Settings, *, bge_cls: type[Any]) -> Any:
    """按配置选择精排器（auto 模式优先检查 Qwen3-Reranker 本地权重，缺失则回退既有 BGE-Reranker）。"""
    backend = settings.reranker_backend
    if backend == "none":
        return NoopReranker()
    if backend == "qwen3":
        return Qwen3Reranker(settings.qwen3_reranker_path)
    if backend == "auto" and settings.qwen3_reranker_path.exists():
        return Qwen3Reranker(settings.qwen3_reranker_path)
    return bge_cls(settings.local_reranker_path)
