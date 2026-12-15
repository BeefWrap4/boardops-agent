"""M2.1 初始化脱敏嵌入式 BSP/FPGA/时钟 C 代码样例仓（含真实 Git 回归提交历史）与可选 5G srsRAN 子集。

设计目标：
- 为 `boardops-rd-assist` 研发辅助插件提供 100% 可复现、脱敏合规的无线基站底软 C 代码与真实 Git 回归链路；
- 预埋 4 类真实高频底软缺陷提交：
  1. `drivers/clock/lmk04828_init.c`：误将 SPI 写保护锁 0x143 提前置位并错写只读状态寄存器 0x182/0x184；
  2. `services/alarm/alarm_daemon.c`：CPRI 帧超时早退分支遗漏 `free(evt_buf)`，导致守护进程 RSS 单调泄漏与 OOM 重启；
  3. `drivers/fpga/fpga_boot.c`：将 `FPGA_DONE_TIMEOUT_MS` 从 500ms 误缩至 50ms 导致低温冷启偶发失败；
  4. `cli/debug_cmd_registry.c`：保留标准 `REGISTER_DEBUG_CMD` 调试回显注册范式，支撑测试分支调试 Patch 自动生成。

用法：
  uv run python scripts/setup_sample_codebases.py
  uv run python scripts/setup_sample_codebases.py --with-srsran
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BSP_REPO = PROJECT_ROOT / "examples" / "sample_bsp_repo"
DEFAULT_SRSRAN_REPO = PROJECT_ROOT / ".local_data" / "srsran_repo"


def _git(repo: Path, args: list[str], *, date_iso: str = "2026-01-10T10:00:00+08:00") -> None:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "boardops-bsp-bot",
            "GIT_AUTHOR_EMAIL": "bsp-dev@boardops.local",
            "GIT_COMMITTER_NAME": "boardops-bsp-bot",
            "GIT_COMMITTER_EMAIL": "bsp-dev@boardops.local",
            "GIT_AUTHOR_DATE": date_iso,
            "GIT_COMMITTER_DATE": date_iso,
        }
    )
    proc = subprocess.run(
        ["git", *args], cwd=str(repo), env=env, capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")


def _write(repo: Path, rel: str, content: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def setup_sample_bsp_repo(repo_dir: Path, *, force: bool = False) -> Path:
    """在目标目录构建带 5 个真实提交历史的脱敏基站底软 C 代码仓。"""
    if repo_dir.exists() and (repo_dir / ".git").exists() and not force:
        return repo_dir
    if repo_dir.exists():
        shutil.rmtree(repo_dir, ignore_errors=True)
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, ["init", "-b", "main"])

    # ---------------- Commit 1: Clean Bring-up Baseline ----------------
    _write(
        repo_dir,
        "include/board_regs.h",
        """#ifndef BOARD_REGS_H
#define BOARD_REGS_H

#include <stdint.h>

typedef struct {
    uint16_t addr;
    uint8_t value;
    const char *name;
} reg_init_entry_t;

#define ALM_PLL1_UNLOCK        0x1001
#define ALM_SPI_WRITE_LOCKED   0x1002
#define ALM_FPGA_BOOT_TIMEOUT  0x2001
#define ALM_CPRI_FRAME_LOSS    0x3005

int spi_write_reg(uint8_t cs, uint16_t addr, uint8_t val);
int spi_read_reg(uint8_t cs, uint16_t addr, uint8_t *val);

#endif
""",
    )
    _write(
        repo_dir,
        "drivers/clock/lmk04828_init.c",
        """#include "board_regs.h"
#include <stdio.h>

/* LMK04828 Bring-up initialization sequence (PLL1 + PLL2 dual-loop jitter cleaner) */
static const reg_init_entry_t g_lmk04828_init_table[] = {
    { 0x000, 0x80, "RESET_SOFT" },
    { 0x000, 0x00, "RESET_RELEASE" },
    { 0x138, 0x20, "VCO_MUX_PLL2" },
    { 0x143, 0x11, "SYNC_MODE_PREPARE" },
    { 0x15F, 0x0B, "PLL1_LD_MUX_CONFIG" },
    { 0x16E, 0x13, "PLL2_LD_MUX_CONFIG" },
};

int lmk04828_apply_init(uint8_t spi_cs) {
    size_t count = sizeof(g_lmk04828_init_table) / sizeof(g_lmk04828_init_table[0]);
    for (size_t i = 0; i < count; ++i) {
        int rc = spi_write_reg(spi_cs, g_lmk04828_init_table[i].addr, g_lmk04828_init_table[i].value);
        if (rc != 0) {
            printf("[ERR][CLK] LMK04828 write failed addr=0x%03X rc=%d\\n", g_lmk04828_init_table[i].addr, rc);
            return rc;
        }
    }
    return 0;
}

int lmk04828_check_lock_status(uint8_t spi_cs) {
    uint8_t pll1_stat = 0;
    if (spi_read_reg(spi_cs, 0x182, &pll1_stat) != 0) {
        return -1;
    }
    if ((pll1_stat & 0x02U) == 0U) {
        printf("[ALM][CLK] code=0x%04X ALM_PLL1_UNLOCK reg_0x182=0x%02X\\n", ALM_PLL1_UNLOCK, pll1_stat);
        return -2;
    }
    return 0;
}
""",
    )
    _write(
        repo_dir,
        "drivers/fpga/fpga_boot.c",
        """#include "board_regs.h"
#include <stdio.h>

#define FPGA_DONE_TIMEOUT_MS 500

int fpga_wait_init_done(int (*read_done_pin)(void)) {
    for (int ms = 0; ms < FPGA_DONE_TIMEOUT_MS; ++ms) {
        if (read_done_pin && read_done_pin() == 1) {
            return 0;
        }
    }
    printf("[ERR][FPGA] code=0x%04X ALM_FPGA_BOOT_TIMEOUT after %dms\\n", ALM_FPGA_BOOT_TIMEOUT, FPGA_DONE_TIMEOUT_MS);
    return -110;
}
""",
    )
    _write(
        repo_dir,
        "services/alarm/alarm_daemon.c",
        """#include "board_regs.h"
#include <stdlib.h>
#include <stdio.h>

typedef struct {
    uint32_t alarm_code;
    uint32_t slot_id;
    char detail[4096];
} alarm_event_buf_t;

int alarm_daemon_poll_once(int cpri_link_ready, uint32_t slot_id) {
    alarm_event_buf_t *evt_buf = (alarm_event_buf_t *)calloc(1, sizeof(alarm_event_buf_t));
    if (!evt_buf) {
        return -12;
    }
    evt_buf->slot_id = slot_id;
    if (!cpri_link_ready) {
        printf("[WARN][ALARM] code=0x%04X ALM_CPRI_FRAME_LOSS slot=%u\\n", ALM_CPRI_FRAME_LOSS, slot_id);
        free(evt_buf);
        return -16;
    }
    free(evt_buf);
    return 0;
}
""",
    )
    _write(
        repo_dir,
        "cli/debug_cmd_registry.c",
        """#include "board_regs.h"
#include <stdio.h>

typedef int (*debug_cmd_fn_t)(int argc, const char **argv);

typedef struct {
    const char *name;
    const char *usage;
    debug_cmd_fn_t handler;
} debug_cmd_entry_t;

#define REGISTER_DEBUG_CMD(cmd_name, cmd_usage, fn_ptr) { cmd_name, cmd_usage, fn_ptr }

static int cmd_show_pll_status(int argc, const char **argv) {
    (void)argc;
    (void)argv;
    uint8_t reg182 = 0, reg184 = 0;
    spi_read_reg(0, 0x182, &reg182);
    spi_read_reg(0, 0x184, &reg184);
    printf("LMK04828 0x182=0x%02X 0x184=0x%02X\\n", reg182, reg184);
    return 0;
}

static const debug_cmd_entry_t g_debug_cmds[] = {
    REGISTER_DEBUG_CMD("show_pll_status", "Display LMK04828 0x182/0x184 lock status", cmd_show_pll_status),
};
""",
    )
    _git(repo_dir, ["add", "."])
    _git(
        repo_dir,
        [
            "commit",
            "-m",
            "feat(bsp): initial LMK04828 clock, FPGA boot, alarm daemon and debug CLI",
        ],
        date_iso="2026-01-10T10:00:00+08:00",
    )

    # ---------------- Commit 2: Regression in LMK04828 init table ----------------
    _write(
        repo_dir,
        "drivers/clock/lmk04828_init.c",
        """#include "board_regs.h"
#include <stdio.h>

/* LMK04828 Bring-up initialization sequence (BUGGY: locks SPI early and writes read-only 0x182) */
static const reg_init_entry_t g_lmk04828_init_table[] = {
    { 0x000, 0x80, "RESET_SOFT" },
    { 0x000, 0x00, "RESET_RELEASE" },
    { 0x143, 0xFF, "SPI_LOCK_PREMATURE" },
    { 0x138, 0x20, "VCO_MUX_PLL2" },
    { 0x182, 0x02, "ERRONEOUS_WRITE_TO_RO_PLL1_STATUS" },
    { 0x15F, 0x0B, "PLL1_LD_MUX_CONFIG" },
    { 0x16E, 0x13, "PLL2_LD_MUX_CONFIG" },
};

int lmk04828_apply_init(uint8_t spi_cs) {
    size_t count = sizeof(g_lmk04828_init_table) / sizeof(g_lmk04828_init_table[0]);
    for (size_t i = 0; i < count; ++i) {
        int rc = spi_write_reg(spi_cs, g_lmk04828_init_table[i].addr, g_lmk04828_init_table[i].value);
        if (rc != 0) {
            printf("[ERR][CLK] code=0x%04X ALM_SPI_WRITE_LOCKED addr=0x%03X rc=%d\\n",
                   ALM_SPI_WRITE_LOCKED, g_lmk04828_init_table[i].addr, rc);
            return rc;
        }
    }
    return 0;
}

int lmk04828_check_lock_status(uint8_t spi_cs) {
    uint8_t pll1_stat = 0;
    if (spi_read_reg(spi_cs, 0x182, &pll1_stat) != 0) {
        return -1;
    }
    if ((pll1_stat & 0x02U) == 0U) {
        printf("[ALM][CLK] code=0x%04X ALM_PLL1_UNLOCK reg_0x182=0x%02X\\n", ALM_PLL1_UNLOCK, pll1_stat);
        return -2;
    }
    return 0;
}
""",
    )
    _git(repo_dir, ["add", "drivers/clock/lmk04828_init.c"])
    _git(
        repo_dir,
        ["commit", "-m", "refactor(clock): tighten SPI register protection during LMK04828 init"],
        date_iso="2026-01-18T14:20:00+08:00",
    )

    # ---------------- Commit 3: Regression in alarm_daemon.c (OOM memory leak) ----------------
    _write(
        repo_dir,
        "services/alarm/alarm_daemon.c",
        """#include "board_regs.h"
#include <stdlib.h>
#include <stdio.h>

typedef struct {
    uint32_t alarm_code;
    uint32_t slot_id;
    char detail[4096];
} alarm_event_buf_t;

int alarm_daemon_poll_once(int cpri_link_ready, uint32_t slot_id) {
    alarm_event_buf_t *evt_buf = (alarm_event_buf_t *)calloc(1, sizeof(alarm_event_buf_t));
    if (!evt_buf) {
        return -12;
    }
    evt_buf->slot_id = slot_id;
    if (!cpri_link_ready) {
        /* REGRESSION: forgot free(evt_buf) before early return on CPRI frame loss -> RSS leak */
        printf("[WARN][ALARM] code=0x%04X ALM_CPRI_FRAME_LOSS slot=%u (fast-return)\\n", ALM_CPRI_FRAME_LOSS, slot_id);
        return -16;
    }
    free(evt_buf);
    return 0;
}
""",
    )
    _git(repo_dir, ["add", "services/alarm/alarm_daemon.c"])
    _git(
        repo_dir,
        ["commit", "-m", "perf(alarm): fast-return on CPRI link down during polling"],
        date_iso="2026-01-25T16:40:00+08:00",
    )

    # ---------------- Commit 4: Regression in fpga_boot.c (timeout shrunk) ----------------
    _write(
        repo_dir,
        "drivers/fpga/fpga_boot.c",
        """#include "board_regs.h"
#include <stdio.h>

/* REGRESSION: reduced timeout from 500ms to 50ms causes cold-temp FPGA DONE timeout */
#define FPGA_DONE_TIMEOUT_MS 50

int fpga_wait_init_done(int (*read_done_pin)(void)) {
    for (int ms = 0; ms < FPGA_DONE_TIMEOUT_MS; ++ms) {
        if (read_done_pin && read_done_pin() == 1) {
            return 0;
        }
    }
    printf("[ERR][FPGA] code=0x%04X ALM_FPGA_BOOT_TIMEOUT after %dms\\n", ALM_FPGA_BOOT_TIMEOUT, FPGA_DONE_TIMEOUT_MS);
    return -110;
}
""",
    )
    _git(repo_dir, ["add", "drivers/fpga/fpga_boot.c"])
    _git(
        repo_dir,
        ["commit", "-m", "chore(fpga): shorten boot wait timeout for fast lab reboot"],
        date_iso="2026-02-02T11:15:00+08:00",
    )

    # ---------------- Commit 5: Add CPRI optical debug CLI ----------------
    _write(
        repo_dir,
        "cli/debug_cmd_registry.c",
        """#include "board_regs.h"
#include <stdio.h>

typedef int (*debug_cmd_fn_t)(int argc, const char **argv);

typedef struct {
    const char *name;
    const char *usage;
    debug_cmd_fn_t handler;
} debug_cmd_entry_t;

#define REGISTER_DEBUG_CMD(cmd_name, cmd_usage, fn_ptr) { cmd_name, cmd_usage, fn_ptr }

static int cmd_show_pll_status(int argc, const char **argv) {
    (void)argc;
    (void)argv;
    uint8_t reg182 = 0, reg184 = 0;
    spi_read_reg(0, 0x182, &reg182);
    spi_read_reg(0, 0x184, &reg184);
    printf("LMK04828 0x182=0x%02X 0x184=0x%02X\\n", reg182, reg184);
    return 0;
}

static int cmd_show_cpri_opt_power(int argc, const char **argv) {
    (void)argc;
    (void)argv;
    printf("HUB-01 CPRI0 Rx=-4.2dBm Tx=-1.8dBm BER=0\\n");
    return 0;
}

static const debug_cmd_entry_t g_debug_cmds[] = {
    REGISTER_DEBUG_CMD("show_pll_status", "Display LMK04828 0x182/0x184 lock status", cmd_show_pll_status),
    REGISTER_DEBUG_CMD("show_cpri_opt_power", "Display HUB CPRI optical power and BER", cmd_show_cpri_opt_power),
};
""",
    )
    _git(repo_dir, ["add", "cli/debug_cmd_registry.c"])
    _git(
        repo_dir,
        ["commit", "-m", "feat(cli): register show_cpri_opt_power debug echo for QA testbed"],
        date_iso="2026-02-08T15:30:00+08:00",
    )
    return repo_dir


def fetch_srsran_subset(target_dir: Path) -> bool:
    """可选：稀疏浅克隆开源 5G gNB srsRAN_Project 核心 RU/FAPI 代码子集（纯只读研究）。"""
    if (target_dir / ".git").exists():
        print(f"[srsran] 复用已有目录: {target_dir}")
        return True
    target_dir.mkdir(parents=True, exist_ok=True)
    url = "https://github.com/srsran/srsRAN_Project.git"
    cmds = [
        ["git", "clone", "--depth", "20", "--filter=blob:none", "--sparse", url, str(target_dir)],
        [
            "git",
            "-C",
            str(target_dir),
            "sparse-checkout",
            "set",
            "lib/ru",
            "lib/fapi",
            "include/srsran/ru",
        ],
    ]
    for cmd in cmds:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            print(f"[srsran] 拉取跳过: {proc.stderr[:300]}")
            return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化脱敏 BSP C 代码样例仓与可选 5G srsRAN 子集")
    parser.add_argument("--bsp-dir", type=Path, default=DEFAULT_BSP_REPO)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--with-srsran", action="store_true")
    args = parser.parse_args()

    out = setup_sample_bsp_repo(args.bsp_dir, force=args.force)
    print(f"[bsp] 脱敏 BSP C 样例仓就绪: {out}")
    if args.with_srsran:
        ok = fetch_srsran_subset(DEFAULT_SRSRAN_REPO)
        print(f"[srsran] 5G gNB 子集就绪: {ok}")


if __name__ == "__main__":
    main()
