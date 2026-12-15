"""生成 BoardOps-Agent v2.1 两阶段后训练（QLoRA SFT -> Merge pi_ref -> DPO 偏好对齐）Colab Blackwell/A100 全自动 Notebook。

设计要点（严格遵循数学与工程最佳实践）：
1. Stage 4A（独立子进程 SFT）：在 `unsloth/Qwen3-8B` 上运行 100 步最优 QLoRA SFT（直接命中 v2.0 实证最佳验证检查点
   Val Loss ~0.6448），并合并导出 `sft_merged_bf16`；
2. Stage 4B（独立子进程 DPO）：以 `sft_merged_bf16` 为真正参考模型 π_ref（避免 PEFT `disable_adapter()` 误退回未微调 Base 模型！），
   挂载全新 DPO LoRA（`r=16, alpha=32`），运行 `Unsloth PatchDPOTrainer + TRL DPOTrainer`（`beta=0.1, lr=5e-6, epochs=2`），
   使用 344 条零泄露 Verifier 偏好对专治 SFT 参数记忆越权引用（Verifier Rule 3），输出 `dpo_training_metrics.json`、
   `dpo_training_curve.png`（Loss + Chosen/Rejected Reward Margin）与 `boardops-qwen3-8b-v2-dpo.Q4_K_M.gguf`；
3. Stage 4C：自动打包报告 `boardops_v21_dpo_reports.zip`，并挂载 Google Drive 持久化备份至 `MyDrive/boardops_v21/`。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _md(s: str) -> dict[str, Any]:
    return {
        "cell_type": "markdown",
        "metadata": {},
        "source": [ln + "\n" for ln in s.strip().splitlines()],
    }


def _code(s: str) -> dict[str, Any]:
    return {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": [ln + "\n" for ln in s.strip().splitlines()],
    }


SFT_STAGE_CODE = r"""%%writefile /content/boardops_v21/stage4a_sft.py
# Stage 4A: Optimal QLoRA SFT (100 steps) -> Merge BF16 as true pi_ref for Stage 4B DPO
import json, time
from pathlib import Path
import torch
from datasets import load_dataset
from unsloth import FastLanguageModel
from unsloth.chat_templates import train_on_responses_only
from trl import SFTConfig, SFTTrainer

WORK = Path("/content/boardops_v21")
OUT = WORK / "outputs"
OUT.mkdir(parents=True, exist_ok=True)

def locate(name: str) -> Path:
    for p in [
        Path("/content") / name,
        WORK / name,
        Path("/content/boardops_repo/data/finetune") / name,
        Path("/content/drive/MyDrive/boardops_v21") / name,
    ]:
        if p.exists():
            return p
    raise FileNotFoundError(name)

SFT_TRAIN_FILE = locate("boardops_sft_v1_train.jsonl")
SFT_VAL_FILE = locate("boardops_sft_v1_val.jsonl")
BASE_MODEL = "unsloth/Qwen3-8B"
MAX_SEQ_LEN = 4096

t0 = time.time()
print(f">>> [Stage 4A] Loading {BASE_MODEL} on {torch.cuda.get_device_name(0)}...", flush=True)
model, tokenizer = FastLanguageModel.from_pretrained(
    model_name=BASE_MODEL, max_seq_length=MAX_SEQ_LEN, dtype=None, load_in_4bit=True
)
model = FastLanguageModel.get_peft_model(
    model, r=16, lora_alpha=32, lora_dropout=0.0, bias="none",
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    use_gradient_checkpointing="unsloth", random_state=2026,
)

train_ds = load_dataset("json", data_files=str(SFT_TRAIN_FILE), split="train")
val_ds = load_dataset("json", data_files=str(SFT_VAL_FILE), split="train")

def fmt(batch):
    return {
        "text": [
            tokenizer.apply_chat_template(
                msgs, tokenize=False, add_generation_prompt=False, enable_thinking=False
            )
            for msgs in batch["messages"]
        ]
    }

train_ds = train_ds.map(fmt, batched=True, remove_columns=train_ds.column_names)
val_ds = val_ds.map(fmt, batched=True, remove_columns=val_ds.column_names)

trainer = SFTTrainer(
    model=model, tokenizer=tokenizer, train_dataset=train_ds, eval_dataset=val_ds,
    dataset_text_field="text", max_seq_length=MAX_SEQ_LEN, packing=False,
    args=SFTConfig(
        output_dir=str(OUT / "sft_ckpt"),
        per_device_train_batch_size=4, per_device_eval_batch_size=4,
        gradient_accumulation_steps=4, max_steps=100, learning_rate=2e-4,
        lr_scheduler_type="cosine", warmup_steps=8, weight_decay=0.01,
        logging_steps=10, eval_strategy="steps", eval_steps=50, save_strategy="no",
        bf16=torch.cuda.is_bf16_supported(), fp16=not torch.cuda.is_bf16_supported(),
        optim="adamw_8bit", seed=2026, report_to="none",
    ),
)
trainer = train_on_responses_only(
    trainer,
    instruction_part="<|im_start|>user\n",
    response_part="<|im_start|>assistant\n",
)
res = trainer.train()
eval_losses = [x["eval_loss"] for x in trainer.state.log_history if "eval_loss" in x]
sft_meta = {
    "sft_runtime_sec": round(res.metrics.get("train_runtime", 0.0), 2),
    "sft_eval_losses": [round(v, 4) for v in eval_losses],
    "sft_final_eval_loss": round(eval_losses[-1], 4) if eval_losses else None,
    "sft_peak_vram_gb": round(torch.cuda.max_memory_reserved() / (1024 ** 3), 2),
}
(OUT / "sft_stage4a_meta.json").write_text(json.dumps(sft_meta, indent=2), encoding="utf-8")

merged_dir = OUT / "sft_merged_bf16"
print(f">>> Merging SFT checkpoint into {merged_dir} as exact pi_ref...", flush=True)
model.save_pretrained_merged(str(merged_dir), tokenizer, save_method="merged_16bit")
print(f"=== STAGE 4A DONE in {round(time.time() - t0, 1)}s ===", sft_meta, flush=True)
"""

DPO_STAGE_CODE = r'''%%writefile /content/boardops_v21/stage4b_dpo.py
# Stage 4B: True pi_ref (=SFT merged) + Fresh DPO LoRA -> DPO Alignment -> Q4_K_M GGUF
import dataclasses, inspect, json, shutil, time
from pathlib import Path
import torch
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from datasets import load_dataset
from unsloth import FastLanguageModel, PatchDPOTrainer
from trl import DPOConfig, DPOTrainer

PatchDPOTrainer()

WORK = Path("/content/boardops_v21")
OUT = WORK / "outputs"
SFT_MERGED = OUT / "sft_merged_bf16"

def locate(name: str) -> Path:
    for p in [
        Path("/content") / name,
        WORK / name,
        Path("/content/boardops_repo/data/finetune") / name,
        Path("/content/drive/MyDrive/boardops_v21") / name,
    ]:
        if p.exists():
            return p
    raise FileNotFoundError(name)

DPO_TRAIN_FILE = locate("boardops_dpo_v21_train.jsonl")
DPO_VAL_FILE = locate("boardops_dpo_v21_val.jsonl")
MAX_SEQ_LEN = 4096
GPU_NAME = torch.cuda.get_device_name(0)

t0 = time.time()
print(f">>> [Stage 4B] Loading merged SFT checkpoint {SFT_MERGED} as true pi_ref...", flush=True)
model, tokenizer = FastLanguageModel.from_pretrained(
    model_name=str(SFT_MERGED), max_seq_length=MAX_SEQ_LEN, dtype=None, load_in_4bit=True
)
model = FastLanguageModel.get_peft_model(
    model, r=16, lora_alpha=32, lora_dropout=0.0, bias="none",
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    use_gradient_checkpointing="unsloth", random_state=2026,
)
model.print_trainable_parameters()

dpo_train_raw = load_dataset("json", data_files=str(DPO_TRAIN_FILE), split="train")
dpo_val_raw = load_dataset("json", data_files=str(DPO_VAL_FILE), split="train")

def fmt_dpo(example):
    prompt_str = tokenizer.apply_chat_template(
        example["prompt"], tokenize=False, add_generation_prompt=True, enable_thinking=False
    )
    chosen_str = example["chosen"][0]["content"] + tokenizer.eos_token
    rejected_str = example["rejected"][0]["content"] + tokenizer.eos_token
    return {"prompt": prompt_str, "chosen": chosen_str, "rejected": rejected_str}

dpo_train_ds = dpo_train_raw.map(fmt_dpo, remove_columns=dpo_train_raw.column_names)
dpo_val_ds = dpo_val_raw.map(fmt_dpo, remove_columns=dpo_val_raw.column_names)
print(f">>> DPO Dataset ready: train={len(dpo_train_ds)}, val={len(dpo_val_ds)}", flush=True)

# 兼容 TRL 2026 DPOConfig 字段签名，避免版本参数差异报错
valid_cfg_fields = {f.name for f in dataclasses.fields(DPOConfig)}
raw_cfg = {
    "output_dir": str(OUT / "dpo_ckpt"),
    "per_device_train_batch_size": 2,
    "per_device_eval_batch_size": 2,
    "gradient_accumulation_steps": 4,
    "num_train_epochs": 2,
    "learning_rate": 5e-6,
    "lr_scheduler_type": "cosine",
    "warmup_steps": 5,
    "beta": 0.1,
    "max_length": MAX_SEQ_LEN,
    "max_prompt_length": 3072,
    "logging_steps": 5,
    "eval_strategy": "steps",
    "eval_steps": 15,
    "save_strategy": "no",
    "bf16": torch.cuda.is_bf16_supported(),
    "fp16": not torch.cuda.is_bf16_supported(),
    "optim": "adamw_8bit",
    "seed": 2026,
    "report_to": "none",
}
filtered_cfg = {k: v for k, v in raw_cfg.items() if k in valid_cfg_fields}
dpo_args = DPOConfig(**filtered_cfg)

sig = inspect.signature(DPOTrainer.__init__)
tok_kw = {"processing_class": tokenizer} if "processing_class" in sig.parameters else {"tokenizer": tokenizer}

dpo_trainer = DPOTrainer(
    model=model,
    ref_model=None,  # PEFT 模式下自动 disable_adapter() 回退至 SFT_MERGED（真正 π_SFT）
    train_dataset=dpo_train_ds,
    eval_dataset=dpo_val_ds,
    args=dpo_args,
    **tok_kw,
)

print(">>> Starting Stage 4B DPO Alignment (2 epochs, beta=0.1, lr=5e-6)...", flush=True)
dpo_res = dpo_trainer.train()
peak_vram_gb = round(torch.cuda.max_memory_reserved() / (1024 ** 3), 2)

sft_meta = json.loads((OUT / "sft_stage4a_meta.json").read_text(encoding="utf-8")) if (OUT / "sft_stage4a_meta.json").exists() else {}
hist = dpo_trainer.state.log_history
tr_rows = [x for x in hist if "loss" in x and "eval_loss" not in x]
ev_rows = [x for x in hist if "eval_loss" in x]

metrics = {
    "gpu": GPU_NAME,
    "base_model": "unsloth/Qwen3-8B",
    "pipeline": "Stage4A Optimal QLoRA SFT (100 steps) -> Merge pi_ref -> Stage4B DPO (2 epochs, beta=0.1, lr=5e-6)",
    **sft_meta,
    "dpo_train_pairs": len(dpo_train_ds),
    "dpo_val_pairs": len(dpo_val_ds),
    "dpo_runtime_sec": round(dpo_res.metrics.get("train_runtime", 0.0), 2),
    "initial_dpo_loss": round(tr_rows[0]["loss"], 4) if tr_rows else None,
    "final_dpo_loss": round(tr_rows[-1]["loss"], 4) if tr_rows else None,
    "best_dpo_eval_loss": round(min(x["eval_loss"] for x in ev_rows), 4) if ev_rows else None,
    "final_rewards_margin": round(tr_rows[-1].get("rewards/margins", 0.0), 4) if tr_rows else None,
    "final_rewards_accuracy": round(tr_rows[-1].get("rewards/accuracies", 0.0), 4) if tr_rows else None,
    "best_eval_rewards_accuracy": round(
        max((x.get("eval_rewards/accuracies", 0.0) for x in ev_rows), default=0.0), 4
    ),
    "best_eval_rewards_margin": round(
        max((x.get("eval_rewards/margins", 0.0) for x in ev_rows), default=0.0), 4
    ),
    "dpo_peak_vram_gb": peak_vram_gb,
    "log_history": hist,
}
(OUT / "dpo_training_metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")

fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4))
ax1.plot([x["step"] for x in tr_rows], [x["loss"] for x in tr_rows], label="Train DPO Loss", color="#4cd7f6")
if ev_rows:
    ax1.plot([x["step"] for x in ev_rows], [x["eval_loss"] for x in ev_rows], marker="o", label="Val DPO Loss", color="#ffb95f")
ax1.set_title("Stage-2 DPO Loss Convergence")
ax1.set_xlabel("Step"); ax1.set_ylabel("Loss"); ax1.legend(); ax1.grid(alpha=0.3)

ax2.plot([x["step"] for x in tr_rows], [x.get("rewards/margins", 0.0) for x in tr_rows], label="Train Reward Margin", color="#4fdbc8")
if ev_rows and any("eval_rewards/margins" in x for x in ev_rows):
    ax2.plot([x["step"] for x in ev_rows], [x.get("eval_rewards/margins", 0.0) for x in ev_rows], marker="s", label="Val Reward Margin", color="#ff6b6b")
ax2.set_title("Chosen vs Rejected Reward Margin")
ax2.set_xlabel("Step"); ax2.set_ylabel("Reward Margin"); ax2.legend(); ax2.grid(alpha=0.3)
fig.suptitle(f"BoardOps Qwen3-8B SFT->DPO Alignment ({GPU_NAME})")
plt.tight_layout()
plt.savefig(OUT / "dpo_training_curve.png", dpi=150)

# 释放临时 16GB SFT merged 目录节省磁盘空间前先完成 GGUF 导出
print(">>> Exporting Q4_K_M GGUF for boardops-qwen3-8b:v2-dpo...", flush=True)
GGUF_DIR = OUT / "boardops_qwen3_8b_v2_dpo_gguf"
GGUF_DIR.mkdir(parents=True, exist_ok=True)
model.save_pretrained_gguf(str(GGUF_DIR), tokenizer, quantization_method="q4_k_m")
for alt in [Path(str(GGUF_DIR) + "_gguf"), Path("/content")]:
    if alt.exists():
        for gf in alt.glob("*.gguf"):
            shutil.move(str(gf), str(GGUF_DIR / "boardops-qwen3-8b-v2-dpo.Q4_K_M.gguf"))
for gf in list(GGUF_DIR.glob("*.gguf")):
    if gf.name != "boardops-qwen3-8b-v2-dpo.Q4_K_M.gguf":
        gf.rename(GGUF_DIR / "boardops-qwen3-8b-v2-dpo.Q4_K_M.gguf")

mf_lines = [
    "FROM ./boardops-qwen3-8b-v2-dpo.Q4_K_M.gguf",
    'TEMPLATE """{{- range $i, $_ := .Messages }}',
    '{{- $last := eq (len (slice $.Messages $i)) 1 -}}',
    '{{- if eq .Role "system" }}<|im_start|>system',
    "{{ .Content }}<|im_end|>",
    '{{ else if eq .Role "user" }}<|im_start|>user',
    "{{ .Content }}<|im_end|>",
    '{{ else if eq .Role "assistant" }}<|im_start|>assistant',
    "{{ .Content }}{{ if not $last }}<|im_end|>",
    "{{ end }}{{- end }}",
    '{{- if and $last (ne .Role "assistant") }}<|im_start|>assistant',
    "<think>",
    "",
    "</think>",
    "",
    '{{ end }}{{- end }}"""',
    "PARAMETER temperature 0.1",
    "PARAMETER top_p 0.9",
    "PARAMETER num_ctx 8192",
    'PARAMETER stop "<|im_start|>"',
    'PARAMETER stop "<|im_end|>"',
]
(GGUF_DIR / "Modelfile").write_text("\n".join(mf_lines) + "\n", encoding="utf-8")

print(f"=== STAGE 4B DPO DONE in {round(time.time() - t0, 1)}s ===", flush=True)
print(json.dumps({k: v for k, v in metrics.items() if k != "log_history"}, ensure_ascii=False, indent=2), flush=True)
'''


def main() -> None:
    cells = [
        _md(
            """# BoardOps-Agent v2.1：SFT → Merge π_ref → DPO 两阶段后训练闭环

- **Stage 4A (Optimal QLoRA SFT)**：在 `unsloth/Qwen3-8B` 上运行 100 步最优 QLoRA SFT 并合并导出 `sft_merged_bf16`；
- **Stage 4B (True π_ref DPO Alignment)**：独立子进程加载 `sft_merged_bf16` 作为严格参考模型 `π_ref`，挂载全新 DPO LoRA（`r=16, alpha=32`），在 344 条零泄露 Verifier 偏好对上运行 2 Epoch DPO（`beta=0.1, lr=5e-6`），专治 SFT 参数记忆越权引用（Verifier Rule 3）；
- **Stage 4C (Backup & Export)**：导出 `boardops-qwen3-8b-v2-dpo.Q4_K_M.gguf` + `Modelfile` + `dpo_training_metrics.json` + `dpo_training_curve.png`，同步备份至 Google Drive。"""
        ),
        _code(
            """# Cell 1: 检查 GPU 显存，自动拉取 GitHub 公开零泄露 SFT+DPO 数据集并校验
!nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
!df -h /content

import subprocess
from pathlib import Path
WORK = Path("/content/boardops_v21")
OUT = WORK / "outputs"
OUT.mkdir(parents=True, exist_ok=True)
REPO = Path("/content/boardops_repo")
if not REPO.exists():
    subprocess.run(["git", "clone", "--depth", "1", "https://github.com/BeefWrap4/boardops-agent.git", str(REPO)], check=True)
else:
    subprocess.run(["git", "-C", str(REPO), "pull", "--ff-only"], check=False)

def locate(name: str) -> Path:
    for p in [Path("/content") / name, WORK / name, REPO / "data/finetune" / name, Path("/content/drive/MyDrive/boardops_v21") / name]:
        if p.exists():
            return p
    raise FileNotFoundError(f"未找到 {name}")

for fname in [
    "boardops_sft_v1_train.jsonl",
    "boardops_sft_v1_val.jsonl",
    "boardops_dpo_v21_train.jsonl",
    "boardops_dpo_v21_val.jsonl",
]:
    p = locate(fname)
    print(f"OK! {fname}: {p} ({p.stat().st_size:,} B)")"""
        ),
        _code(
            """# Cell 2: 安装 Unsloth / TRL 训练依赖
!pip install -q --upgrade unsloth trl datasets accelerate bitsandbytes matplotlib"""
        ),
        _code(SFT_STAGE_CODE),
        _code(
            "# Cell 4: 运行 Stage 4A 最优 QLoRA SFT 并合并导出 pi_ref\n!python3 -u /content/boardops_v21/stage4a_sft.py"
        ),
        _code(DPO_STAGE_CODE),
        _code(
            "# Cell 6: 运行 Stage 4B DPO 偏好对齐并导出 Q4_K_M GGUF\n!python3 -u /content/boardops_v21/stage4b_dpo.py"
        ),
        _code(
            """# Cell 7: 打包 DPO 实验报告并持久化备份至 Google Drive (MyDrive/boardops_v21/)
import shutil, zipfile
from pathlib import Path
from google.colab import drive, files

OUT = Path("/content/boardops_v21/outputs")
zip_path = OUT / "boardops_v21_dpo_reports.zip"
with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
    for name in ["dpo_training_metrics.json", "dpo_training_curve.png", "sft_stage4a_meta.json"]:
        p = OUT / name
        if p.exists():
            zf.write(p, arcname=name)
    mf = OUT / "boardops_qwen3_8b_v2_dpo_gguf" / "Modelfile"
    if mf.exists():
        zf.write(mf, arcname="Modelfile")
print("Reports zip ready:", zip_path, f"({zip_path.stat().st_size:,} B)")

drive.mount("/content/drive")
dst = Path("/content/drive/MyDrive/boardops_v21")
dst.mkdir(parents=True, exist_ok=True)
shutil.copy2(zip_path, dst / zip_path.name)
for f in (OUT / "boardops_qwen3_8b_v2_dpo_gguf").glob("*"):
    shutil.copy2(f, dst / f.name)
    print("Backed up to Drive:", dst / f.name, f"({f.stat().st_size:,} B)")

files.download(str(zip_path))"""
        ),
    ]
    nb = {
        "cells": cells,
        "metadata": {
            "accelerator": "GPU",
            "colab": {"gpuType": "A100", "provenance": []},
            "kernelspec": {"display_name": "Python 3", "name": "python3"},
            "language_info": {"name": "python3"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    out_path = Path("notebooks/04_colab_sft_dpo_v21_runner.ipynb")
    out_path.write_text(json.dumps(nb, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Generated {out_path} ({out_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
