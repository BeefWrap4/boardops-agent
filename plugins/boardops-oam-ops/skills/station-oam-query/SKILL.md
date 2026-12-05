---
name: station-oam-query
description: 通过受控站级 OAM / WebLMT 维护网关执行 BBU-HUB-RRU 拓扑、光口链路、模块状态与标准化调试回显查询。
triggers:
  - /oam
  - 拓扑
  - bbu
  - rhub
  - rru
  - 光口
  - 会话上限
  - 调试回显
  - dsp
---
# 站级 OAM 只读调测查询流程

1. 优先调用 `oam_query_station_topology` 并选择最匹配的白名单命令：`DSP TOPO`（整站三级拓扑）、`DSP MODSTAT`（模块 CPU/内存/版本）、`DSP OPTLINK`（光口收发光功率）、`DSP DBGINFO`（硬件/测试调试回显）、`DSP SESSIONS`（并发会话池占用）。
2. 若需确认模块主备区固件状态，补充调用 `oam_inspect_module_banks`。
3. 汇总结果时清晰标明网元拓扑上下联关系（如 `BBU-01 -> HUB-01 -> RRU-01/RRU-02`）及异常指标，切勿构造白名单之外的写命令。
