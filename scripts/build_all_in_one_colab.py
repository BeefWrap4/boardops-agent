"""生成单 VM 子进程显存隔离版 Colab Ultra (A100/H100 80GB) 全自动运行 Notebook。

优势：
1. 阶段 4 (Unsloth QLoRA 训练) 在独立 Python 子进程运行，退出后 100% 释放全部 80GB GPU 显存，
   避免 Notebook 主进程残留 CUDA 上下文导致阶段 5 vLLM 显存不足；
2. 16GB Merged BF16 权重直接落盘在 A100 本地 NVMe (/content/boardops_v2)，读写秒级完成，
   仅将最终精简报告包 (JSON+PNG) 与 Q4_K_M GGUF (~5GB) 触发下载或保存至 Google Drive。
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


def main() -> None:
    cells = [
        _md(
            """# BoardOps-Agent v2.0 全自动 A100/H100 实战流水线（Stage 4 QLoRA 微调 + Stage 5 vLLM 压测 & GPU Reranker）

- **Stage 4**：在独立子进程中用 Unsloth + TRL (`train_on_responses_only`) 对 `unsloth/Qwen3-8B` 做 3 Epoch QLoRA 微调，输出 `qlora_training_metrics.json`、`qlora_loss_curve.png`、Merged BF16 权重与 `Q4_K_M` GGUF + Ollama `Modelfile`；
- **Stage 5A**：自动接力启动真实 Linux `vLLM`（`No Prefix Cache` vs `+ Automatic Prefix Caching` vs `+ Guided JSON Schema`），压测 1/4/8/16/32 并发吞吐与 TTFT/TPOT；
- **Stage 5B**：在同一 A100/H100 上实测 `BAAI/bge-reranker-v2-m3 (FP16)` 延迟（对比本地 CPU 5,153 ms）；
- **Stage 5C**：自动打包全部实验报告为 `boardops_v2_colab_reports.zip` 并触发下载。"""
        ),
        _code(
            """# Cell 1: 检查 A100/H100 显存与本地 NVMe 工作目录，校验上传的数据集
!nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
!df -h /content

from pathlib import Path
WORK = Path("/content/boardops_v2")
OUT = WORK / "outputs"
OUT.mkdir(parents=True, exist_ok=True)

def locate(name: str) -> Path:
    for p in [Path("/content") / name, WORK / name, Path("/content/drive/MyDrive/boardops_v2") / name]:
        if p.exists():
            return p
    raise FileNotFoundError(f"未找到 {name}，请先上传至 /content/ 目录！")

TRAIN_PATH = locate("boardops_sft_v1_train.jsonl")
VAL_PATH = locate("boardops_sft_v1_val.jsonl")
print(f"OK! Train={TRAIN_PATH} ({TRAIN_PATH.stat().st_size:,}B) | Val={VAL_PATH} ({VAL_PATH.stat().st_size:,}B)")"""
        ),
        _code(
            """# Cell 2: 安装 Unsloth / TRL 训练依赖（Stage 4）
!pip install -q --upgrade unsloth trl datasets accelerate bitsandbytes matplotlib httpx"""
        ),
        _code(
            """%%writefile /content/boardops_v2/train_qlora.py
# Cell 3: Stage 4 — 独立子进程 train_qlora.py（退出后 100% 释放全部 80GB 显存）
import json, sys, time
from pathlib import Path
import torch
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from datasets import load_dataset
from unsloth import FastLanguageModel
from unsloth.chat_templates import train_on_responses_only
from trl import SFTConfig, SFTTrainer

WORK = Path("/content/boardops_v2")
OUT = WORK / "outputs"
OUT.mkdir(parents=True, exist_ok=True)

def locate(name: str) -> Path:
    for p in [Path("/content") / name, WORK / name, Path("/content/drive/MyDrive/boardops_v2") / name]:
        if p.exists():
            return p
    raise FileNotFoundError(name)

TRAIN_FILE = locate("boardops_sft_v1_train.jsonl")
VAL_FILE = locate("boardops_sft_v1_val.jsonl")

BASE_MODEL = "unsloth/Qwen3-8B"
MAX_SEQ_LEN = 4096

t_start = time.time()
print(f">>> [Stage 4] Loading {BASE_MODEL} in 4-bit QLoRA on {torch.cuda.get_device_name(0)}...", flush=True)
model, tokenizer = FastLanguageModel.from_pretrained(
    model_name=BASE_MODEL,
    max_seq_length=MAX_SEQ_LEN,
    dtype=None,
    load_in_4bit=True,
)
model = FastLanguageModel.get_peft_model(
    model,
    r=16,
    lora_alpha=32,
    lora_dropout=0.0,
    bias="none",
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    use_gradient_checkpointing="unsloth",
    random_state=2026,
)
model.print_trainable_parameters()

train_ds = load_dataset("json", data_files=str(TRAIN_FILE), split="train")
val_ds = load_dataset("json", data_files=str(VAL_FILE), split="train")
print(f">>> Dataset loaded: train={len(train_ds)}, val={len(val_ds)}", flush=True)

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
    model=model,
    tokenizer=tokenizer,
    train_dataset=train_ds,
    eval_dataset=val_ds,
    dataset_text_field="text",
    max_seq_length=MAX_SEQ_LEN,
    packing=False,
    args=SFTConfig(
        output_dir=str(OUT / "checkpoints"),
        per_device_train_batch_size=4,
        per_device_eval_batch_size=4,
        gradient_accumulation_steps=4,
        num_train_epochs=3,
        learning_rate=2e-4,
        lr_scheduler_type="cosine",
        warmup_steps=8,
        weight_decay=0.01,
        logging_steps=5,
        eval_strategy="steps",
        eval_steps=20,
        save_strategy="steps",
        save_steps=40,
        load_best_model_at_end=True,
        metric_for_best_model="eval_loss",
        bf16=torch.cuda.is_bf16_supported(),
        fp16=not torch.cuda.is_bf16_supported(),
        optim="adamw_8bit",
        seed=2026,
        report_to="none",
    ),
)

trainer = train_on_responses_only(
    trainer,
    instruction_part="<|im_start|>user\\n",
    response_part="<|im_start|>assistant\\n",
)

print(">>> Starting QLoRA SFT training (3 epochs, train_on_responses_only)...", flush=True)
train_res = trainer.train()
peak_vram_gb = round(torch.cuda.max_memory_reserved() / (1024 ** 3), 2)

eval_losses = [x["eval_loss"] for x in trainer.state.log_history if "eval_loss" in x]
train_losses = [x["loss"] for x in trainer.state.log_history if "loss" in x]
metrics = {
    "gpu": torch.cuda.get_device_name(0),
    "base_model": BASE_MODEL,
    "lora_r": 16,
    "lora_alpha": 32,
    "train_samples": len(train_ds),
    "val_samples": len(val_ds),
    "epochs": 3,
    "train_runtime_sec": round(train_res.metrics.get("train_runtime", 0.0), 2),
    "initial_train_loss": round(train_losses[0], 4) if train_losses else None,
    "final_train_loss": round(train_losses[-1], 4) if train_losses else None,
    "initial_eval_loss": round(eval_losses[0], 4) if eval_losses else None,
    "best_eval_loss": round(min(eval_losses), 4) if eval_losses else None,
    "peak_vram_gb": peak_vram_gb,
    "log_history": trainer.state.log_history,
}
(OUT / "qlora_training_metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")

tr_steps = [x["step"] for x in trainer.state.log_history if "loss" in x]
ev_steps = [x["step"] for x in trainer.state.log_history if "eval_loss" in x]
plt.figure(figsize=(8, 4))
plt.plot(tr_steps, train_losses, label="Train Loss")
plt.plot(ev_steps, eval_losses, marker="o", label="Val Loss")
plt.xlabel("Step"); plt.ylabel("Loss"); plt.title(f"BoardOps Qwen3-8B QLoRA SFT ({metrics['gpu']})")
plt.legend(); plt.grid(alpha=0.3); plt.tight_layout()
plt.savefig(OUT / "qlora_loss_curve.png", dpi=150)

print(">>> Exporting Merged BF16 checkpoint for Stage 5 vLLM...", flush=True)
MERGED_DIR = OUT / "boardops_qwen3_8b_merged_bf16"
model.save_pretrained_merged(str(MERGED_DIR), tokenizer, save_method="merged_16bit")

print(">>> Exporting Q4_K_M GGUF for local RTX 5090 D Ollama...", flush=True)
GGUF_DIR = OUT / "boardops_qwen3_8b_gguf"
model.save_pretrained_gguf(str(GGUF_DIR), tokenizer, quantization_method="q4_k_m")
import shutil
for alt in [Path(str(GGUF_DIR) + "_gguf"), Path("/content")]:
    if alt.exists():
        for gf in alt.glob("*.gguf"):
            shutil.move(str(gf), str(GGUF_DIR / gf.name))
ggufs = sorted(GGUF_DIR.glob("*.gguf"))
gguf_name = ggufs[0].name if ggufs else "unsloth.Q4_K_M.gguf"
(GGUF_DIR / "Modelfile").write_text(
    f'FROM ./{gguf_name}\\nPARAMETER temperature 0.1\\nPARAMETER top_p 0.9\\nPARAMETER num_ctx 8192\\nPARAMETER stop "<|im_end|>"\\n',
    encoding="utf-8",
)
print(f"=== STAGE 4 DONE in {round(time.time() - t_start, 1)}s ===", flush=True)
print(json.dumps({k: v for k, v in metrics.items() if k != "log_history"}, ensure_ascii=False, indent=2), flush=True)
"""
        ),
        _code(
            """# Cell 4: 执行 Stage 4 训练子进程并打印完整训练与导出结果
!python3 -u /content/boardops_v2/train_qlora.py"""
        ),
        _code(
            """# Cell 5: Stage 5 — 安装 vLLM 与 sentencepiece
!pip install -q vllm sentencepiece"""
        ),
        _code(
            """%%writefile /content/boardops_v2/bench_vllm_and_rerank.py
# Cell 6: Stage 5 — 写出真实 A100/H100 高并发压测（无 Cache vs Prefix Cache vs Guided JSON）+ GPU Reranker FP16
import asyncio, json, statistics, subprocess, sys, time
from pathlib import Path
import httpx
import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer

OUT = Path("/content/boardops_v2/outputs")
MERGED = OUT / "boardops_qwen3_8b_merged_bf16"
SERVE_MODEL = str(MERGED) if MERGED.exists() else "Qwen/Qwen3-8B"
GPU_NAME = torch.cuda.get_device_name(0)

SHARED_SYSTEM_CONTEXT = (
    "你是资深通信单板与嵌入式故障诊断专家。以下是单板 INCR-Carrier-v2 的全量硬件拓扑与公开芯片寄存器手册核心速查表：\\n"
    + ("\\n".join([
        "- [ti_tps546d24a_datasheet.pdf P.107] STATUS_WORD (79h): Bit15=VOUT, Bit14=IOUT, Bit13=INPUT, Bit11=PGOOD(1=OutOfReg), Bit5=VOUT_OV, Bit4=IOUT_OC, Bit1=CML.",
        "- [ti_dp83867ir_datasheet.pdf P.64, P.88] PHYSTS (0x0011): Bit15:14=SPEED, Bit13=DUPLEX, Bit11=RESOLVED, Bit10=LINK_STATUS; RGMIIDCTL (0x0086)=0x0077 (2.00ns).",
        "- [ti_ds125df1610_datasheet.pdf P.32, P.60] ChReg 0x01: Bit7=SIG_DET, Bit5=CDR_LOCK_LOSS_INT, Bit0=SIG_DET_LOSS_INT; EOM 0x27=HEO, 0x28=VEO.",
        "- [ti_lmk04828_datasheet.pdf P.48, P.99-101] 0x182=RB_PLL1_LD, 0x183=RB_PLL2_LD, 0x184=RB_CLKin_LOS_SEL, SPI_LOCK=0x1FFD-0x1FFF sequential write only.",
        "- [ti_ina226_datasheet.pdf P.27] 06h Mask/Enable: Bit15=SOL, Bit13=BOL, Bit12=BUL, Bit11=POL, Bit4=AFF, Bit2=OVF.",
        "- [ti_tmp117_datasheet.pdf P.27] 01h Config (default 0220h): Bit15=HIGH_Alert, Bit14=LOW_Alert, Bit12=EEPROM_Busy, Bit1=Soft_Reset.",
        "- [ECN_2026_Hardware_Errata.docx] ECN-01: SPI 10MHz; ECN-02: 0x0086=0x0077; ECN-03: TCA9548A RESET>=10us; ECN-04: OC=42A, VEO>=150mV.",
    ] * 6))
)

USER_QUERIES = [
    "Slot-1 告警: VR_TPS546D24A_CORE STATUS_WORD=0x4810 (IOUT_OC=1, PGOOD=1)，下游 FPGA 复位，请输出 JSON 根因诊断。",
    "Slot-2 告警: PHY_DP83867IR PHYSTS=0xBC02 千兆建链但 RX CRC 丢包 18%，RGMIIDCTL=0x0000，请输出 JSON 根因诊断。",
    "Slot-3 告警: RETIMER_DS125DF1610 通道 4 ChReg 0x01=0xA0 (SIG_DET=1, CDR_LOCK_LOSS_INT=1)，VEO=82mV，请输出 JSON 根因诊断。",
    "Slot-4 告警: MUX_TCA9548A CH2 开启后 SDA 恒低引发全板 I2C NACK 风暴，请输出 JSON 根因诊断。",
    "Slot-5 告警: TEMP_TMP117_FPGA Config 01h=0xA220 (HIGH_Alert=1)，热点 92.6C，请输出 JSON 根因诊断。",
    "Slot-6 告警: PLL_LMK04828 0x1C (CLKIN_SEL=NONE_VALID)，下游 16 路 Retimer 集体失锁，请输出 JSON 根因诊断。",
]

DIAGNOSIS_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "root_device": {"type": "string"},
        "root_category": {"type": "string"},
        "confidence": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
        "escalate_to_human": {"type": "boolean"},
        "root_cause_summary": {"type": "string"},
        "action_steps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["root_device", "root_category", "confidence", "escalate_to_human", "root_cause_summary", "action_steps"],
}

def pct(vals, p):
    if not vals:
        return 0.0
    s = sorted(vals)
    return round(s[min(len(s) - 1, max(0, round((p / 100.0) * (len(s) - 1))))], 2)

def start_vllm(port: int, enable_prefix_cache: bool):
    cmd = [
        sys.executable, "-m", "vllm.entrypoints.openai.api_server",
        "--model", SERVE_MODEL,
        "--port", str(port),
        "--gpu-memory-utilization", "0.85",
        "--max-model-len", "8192",
        "--dtype", "bfloat16",
    ]
    cmd.append("--enable-prefix-caching" if enable_prefix_cache else "--no-enable-prefix-caching")
    log_path = OUT / f"vllm_{port}.log"
    log_fh = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT)
    for _ in range(180):
        if proc.poll() is not None:
            log_fh.close()
            raise RuntimeError(f"vLLM exited early rc={proc.returncode}:\\n" + log_path.read_text(encoding="utf-8", errors="ignore")[-2000:])
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=2.0).status_code == 200:
                return proc
        except Exception:
            pass
        time.sleep(2)
    proc.terminate()
    log_fh.close()
    raise RuntimeError("vLLM failed to start within 360s")

async def sweep(port: int, levels=(1, 4, 8, 16, 32), guided_json: bool = False):
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    rows = []
    async with httpx.AsyncClient(timeout=120.0) as client:
        for w in range(2):
            await client.post(url, json={
                "model": SERVE_MODEL,
                "messages": [
                    {"role": "system", "content": SHARED_SYSTEM_CONTEXT},
                    {"role": "user", "content": USER_QUERIES[w]},
                ],
                "temperature": 0.1, "max_tokens": 600 if guided_json else 220,
                "chat_template_kwargs": {"enable_thinking": False},
            })
        for conc in levels:
            total_reqs = max(conc * 2, 16)
            sem = asyncio.Semaphore(conc)
            ttfts, e2es, tpots = [], [], []
            out_tok = 0
            valid_json = 0

            async def one(i: int):
                nonlocal out_tok, valid_json
                body = {
                    "model": SERVE_MODEL,
                    "messages": [
                        {"role": "system", "content": SHARED_SYSTEM_CONTEXT},
                        {"role": "user", "content": USER_QUERIES[i % len(USER_QUERIES)] + f" [req#{i}]"},
                    ],
                    "temperature": 0.1, "max_tokens": 600 if guided_json else 220, "stream": True,
                    "chat_template_kwargs": {"enable_thinking": False},
                }
                if guided_json:
                    body["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": "board_diag", "schema": DIAGNOSIS_JSON_SCHEMA},
                    }
                async with sem:
                    t0 = time.perf_counter()
                    first_t = None
                    chunks = []
                    async with client.stream("POST", url, json=body) as resp:
                        resp.raise_for_status()
                        async for line in resp.aiter_lines():
                            if not line.startswith("data: "):
                                continue
                            ds = line[6:].strip()
                            if ds == "[DONE]":
                                break
                            delta = json.loads(ds)["choices"][0]["delta"].get("content") or ""
                            if delta:
                                if first_t is None:
                                    first_t = time.perf_counter()
                                chunks.append(delta)
                    t_end = time.perf_counter()
                    e2e_ms = (t_end - t0) * 1000.0
                    ttft_ms = ((first_t - t0) * 1000.0) if first_t else e2e_ms
                    n = max(1, len(chunks))
                    tpot_ms = ((t_end - first_t) * 1000.0 / max(1, n - 1)) if first_t else 0.0
                    ttfts.append(ttft_ms); e2es.append(e2e_ms); tpots.append(tpot_ms)
                    out_tok += n
                    raw = "".join(chunks).strip()
                    try:
                        s_i, e_i = raw.find("{"), raw.rfind("}")
                        if s_i != -1 and e_i > s_i:
                            json.loads(raw[s_i : e_i + 1])
                            valid_json += 1
                    except Exception:
                        pass

            wt0 = time.perf_counter()
            await asyncio.gather(*(one(i) for i in range(total_reqs)))
            ws = time.perf_counter() - wt0
            row = {
                "concurrency": conc, "requests": total_reqs,
                "qps": round(total_reqs / ws, 2),
                "output_tokens_per_sec": round(out_tok / ws, 1),
                "ttft_p50_ms": pct(ttfts, 50), "ttft_p95_ms": pct(ttfts, 95),
                "tpot_p95_ms": pct(tpots, 95), "e2e_p95_ms": pct(e2es, 95),
                "valid_json_pct": round(valid_json / total_reqs * 100.0, 1),
            }
            print("  ", row, flush=True)
            rows.append(row)
    return rows

async def run_all():
    report = {"gpu": GPU_NAME, "model": SERVE_MODEL, "shared_prefix_chars": len(SHARED_SYSTEM_CONTEXT), "benchmarks": {}}
    print("=== [5A-1] vLLM (No Prefix Caching) ===", flush=True)
    pa = start_vllm(8101, enable_prefix_cache=False)
    try:
        report["benchmarks"]["vllm_no_prefix_cache"] = await sweep(8101)
    finally:
        pa.terminate(); pa.wait(timeout=30); time.sleep(5)

    print("=== [5A-2] vLLM (+ Automatic Prefix Caching) ===", flush=True)
    pb = start_vllm(8102, enable_prefix_cache=True)
    try:
        report["benchmarks"]["vllm_prefix_cache"] = await sweep(8102)
        print("=== [5A-3] vLLM (+ Prefix Caching + Guided JSON Schema) ===", flush=True)
        report["benchmarks"]["vllm_guided_json"] = await sweep(8102, levels=(1, 8, 16), guided_json=True)
    finally:
        pb.terminate(); pb.wait(timeout=30); time.sleep(5)

    (OUT / "vllm_benchmark_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Saved vllm_benchmark_report.json", flush=True)

    # Stage 5B: GPU BGE Reranker FP16 latency benchmark
    print("=== [5B] GPU BAAI/bge-reranker-v2-m3 (FP16) Benchmark ===", flush=True)
    tok = AutoTokenizer.from_pretrained("BAAI/bge-reranker-v2-m3")
    rm = AutoModelForSequenceClassification.from_pretrained("BAAI/bge-reranker-v2-m3", dtype=torch.float16).to("cuda").eval()
    q = "TPS546D24A 79h STATUS_WORD Bit11 PGOOD 定义是什么？"
    cands = [f"Passage #{i}: TPS546D24A 79h STATUS_WORD Bit15 VOUT Bit14 IOUT Bit11 PGOOD regulation window..." for i in range(15)]
    for _ in range(3):
        inp = tok([(q, c) for c in cands], padding=True, truncation=True, max_length=512, return_tensors="pt").to("cuda")
        with torch.inference_mode():
            _ = rm(**inp).logits
    lats = []
    for _ in range(40):
        t0 = time.perf_counter()
        inp = tok([(q, c) for c in cands], padding=True, truncation=True, max_length=512, return_tensors="pt").to("cuda")
        with torch.inference_mode():
            _ = torch.sigmoid(rm(**inp).logits.view(-1)).cpu().tolist()
        torch.cuda.synchronize()
        lats.append((time.perf_counter() - t0) * 1000.0)
    rr = {
        "gpu": GPU_NAME,
        "model": "BAAI/bge-reranker-v2-m3 (FP16)",
        "candidate_pool_size": 15,
        "runs": 40,
        "avg_ms": round(statistics.mean(lats), 2),
        "p50_ms": pct(lats, 50),
        "p95_ms": pct(lats, 95),
        "cpu_baseline_p95_ms": 5153.05,
        "speedup_vs_cpu_x": round(5153.05 / max(1.0, pct(lats, 95)), 1),
    }
    (OUT / "gpu_rerank_report.json").write_text(json.dumps(rr, ensure_ascii=False, indent=2), encoding="utf-8")
    print("GPU Reranker:", json.dumps(rr, ensure_ascii=False, indent=2), flush=True)

asyncio.run(run_all())
print("=== STAGE 5 ALL DONE ===", flush=True)
"""
        ),
        _code(
            """# Cell 6: 执行 Stage 5 压测子进程
!python3 -u /content/boardops_v2/bench_vllm_and_rerank.py"""
        ),
        _code(
            """# Cell 7: 打包全部 JSON 实验报告 + Loss 曲线 + GGUF Modelfile，并触发浏览器下载
import zipfile
from pathlib import Path
from google.colab import files

OUT = Path("/content/boardops_v2/outputs")
zip_path = OUT / "boardops_v2_colab_reports.zip"
with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
    for name in ["qlora_training_metrics.json", "qlora_loss_curve.png", "vllm_benchmark_report.json", "gpu_rerank_report.json"]:
        p = OUT / name
        if p.exists():
            zf.write(p, arcname=name)
    mf = OUT / "boardops_qwen3_8b_gguf" / "Modelfile"
    if mf.exists():
        zf.write(mf, arcname="Modelfile")

print("Reports zip ready:", zip_path, f"({zip_path.stat().st_size:,} bytes)")
gguf_files = sorted((OUT / "boardops_qwen3_8b_gguf").glob("*.gguf"))
for gf in gguf_files:
    print("GGUF ready:", gf, f"({round(gf.stat().st_size / (1024**3), 2)} GB)")

files.download(str(zip_path))"""
        ),
    ]
    nb = {
        "cells": cells,
        "metadata": {
            "accelerator": "GPU",
            "colab": {"gpuType": "A100", "provenance": []},
            "kernelspec": {"display_name": "Python 3", "name": "python3"},
            "language_info": {"name": "python", "version": "3.12"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    out_path = Path("notebooks/03_colab_all_in_one_a100_runner.ipynb")
    out_path.write_text(json.dumps(nb, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Generated {out_path} ({out_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
