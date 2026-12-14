---
name: bringup-register-audit
description: 自动审校新板 Bring-up C 驱动寄存器初始化表，拦截只读寄存器误写、提前加锁与顺序冲突。
---

# 新板 Bring-up 寄存器初始化表审校技能

1. 调用 `audit_register_init_table` 解析目标 C 文件中的寄存器初始化数组；
2. 对每一条标红的违规项（如写只读 `0x182`/`0x184`、在配置完成前对 `0x143` 置位 SPI 写保护锁、同地址冲突覆写），按严重级别（CRITICAL / HIGH / MEDIUM）逐条输出行号与手册页码依据；
3. 给出调整后的安全初始化顺序清单。
