---
name: issue-triage
description: 针对测试/现网反馈问题单，综合离线日志、OAM 只读调测回显、主备版本、位域解码与知识库历史案例完成根因定位。
triggers:
  - /triage
  - 问题单
  - 回归定位
  - iss-
  - 缺陷定位
  - 现网反馈
---
# 测试 / 现网问题单多源根因定位流程

1. 调用 `triage_issue_ticket` 一次性拉取问题单详情、关联四类离线日志解析、目标及上联模块 OAM 光口/调试回显、主备区版本及寄存器位域解码结果。
2. 必须根据 `recommended_rag_queries` 调用 `search_hardware_datasheet` 核对历史问题单复盘与版本 Release Notes，区分“上游级联触发源（如 HUB 弱光重同步）”与“下游受害模块（如 RRU 时钟失锁）”。
3. 输出结构化《问题单根因定位与回归建议》：包含根因判定、跨系统证据链、排除的误判项、修复建议（代码修复方向或升级版本）及测试回归验证项。
