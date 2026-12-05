# BoardOps-Agent 插件与外部 MCP 开发指南

BoardOps-Agent `v4.x` 采用**零业务硬编码的通用微内核插件架构**：微内核（`src/boardops/harness/`）只负责多后端 Function Calling、模型自动 Fallback、五维 RBAC 鉴权、KV-Cache 字节稳定前缀、FinOps 配额熔断、防间接提示词注入污点隔离与对话内 HITL 写审批；所有具体领域能力均以**标准声明式插件**或**外部 Streamable HTTP MCP Server** 的形式热插拔接入。

---

## 1. 架构分层红线（必须遵守）

```text
src/boardops/harness/          ← 通用微内核（严禁出现任何特定业务/芯片/领域硬编码，由 CI 红线单测锁死）
src/boardops/plugins_builtin/  ← 内置本地工具适配器（把领域函数包装为标准 ToolDescriptor 注册到 ToolHub）
plugins/<plugin-name>/         ← 声明式插件目录（plugin.json v2 + rules/ + skills/ + hooks.json）
examples/external_mcp_demo/    ← 独立进程/跨容器外部 Streamable HTTP MCP 示例服务
```

> **CI 红线保障**：`tests/test_universal_harness.py::test_microkernel_zero_domain_hardcoding_redline` 会在每次提交时扫描 `src/boardops/harness/` 核心文件，确保微内核保持 100% 领域无关。

---

## 2. 5 分钟编写一个本地标准插件

在 `plugins/` 下新建目录（例如 `plugins/my-crm-ops/`）：

```text
plugins/my-crm-ops/
├── plugin.json                    # 插件元数据、权限等级、命令与前端动态槽位
├── hooks.json                     # 确定性策略钩子声明（PreToolUse / PostToolUse 等）
├── rules/
│   └── crm-safety.md              # 永久规则（自动拼入 Layer 0 KV-Cache 稳定前缀）
└── skills/
    └── account-audit/
        └── SKILL.md               # 渐进披露专业 SOP（由模型按需调用 builtin__load_skill 读取）
```

### 2.1 编写 `plugin.json`（Manifest v2）

```json
{
  "name": "my-crm-ops",
  "displayName": "Enterprise CRM Assistant",
  "version": "1.0.0",
  "description": "查询客户工单状态并在人工确认后创建/更新跟进记录。",
  "category": "business",
  "accessMode": "read-write-guarded",
  "rules": ["rules/crm-safety.md"],
  "skills": ["skills/account-audit/SKILL.md"],
  "hooksConfig": "hooks.json",
  "readTools": ["crm_fetch_ticket"],
  "writeTools": ["crm_update_ticket"],
  "slashCommands": [
    {
      "command": "/crm",
      "description": "显式路由至 CRM 插件执行客户查询或受控工单写入（例：/crm 查询客户 ACME 的未关闭工单）"
    }
  ],
  "composerSlots": [],
  "starterPrompts": [
    {
      "icon": "📋",
      "title": "CRM 客户工单查询",
      "subtitle": "my-crm-ops · 只读工单检索",
      "prompt": "/crm 查询最近 7 天高优先级工单并汇总风险"
    }
  ]
}
```

关键字段说明：
- `accessMode`：`"read-only"`（所有角色可用）或 `"read-write-guarded"`（`guest` 自动禁用，写操作受五维 RBAC 与对话内 HITL 审批门禁保护）。
- `slashCommands`：声明后自动出现在前端 `/` 指令补全菜单中，用户既可以直接自然语言让大模型自主决定是否调用，也可以用 `/crm` 或 `/use my-crm-ops` 显式指派。
- `starterPrompts`：自动在对话欢迎页渲染快捷入口卡片，**无需修改一行前端 HTML**。

### 2.2 编写 `hooks.json`

```json
{
  "hooks": [
    {
      "event": "PreToolUse",
      "id": "crm-write-approval",
      "handler": "require_write_approval",
      "mode": "interrupt",
      "matcher": "crm_update_ticket",
      "description": "修改客户工单状态属于外部写操作，必须在对话流内经操作人确认后执行。"
    },
    {
      "event": "PostToolUse",
      "id": "crm-untrusted-wrap",
      "handler": "wrap_untrusted_output",
      "mode": "advisory",
      "matcher": "crm_fetch_ticket",
      "description": "客户工单正文属于外部不可信输入，自动包裹 <untrusted_tool_output> 防间接提示词注入。"
    }
  ]
}
```

### 2.3 在 `src/boardops/plugins_builtin/` 注册工具适配器

```python
from boardops.harness.tool_hub import ToolDescriptor, ToolHub

def register_crm_tools(hub: ToolHub) -> None:
    hub.register(
        ToolDescriptor(
            full_name="my-crm-ops__crm_fetch_ticket",
            plugin="my-crm-ops",
            short_name="crm_fetch_ticket",
            description="按客户名或工单号只读查询工单详情",
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
            risk_level="read",
            trust_boundary="external",  # 外源内容强制隔离并扫描间接提示词注入
        ),
        lambda args, ctx: {"tickets": [{"id": "TK-101", "query": args["query"]}]},
    )
```

---

## 3. 零代码接入外部 Streamable HTTP MCP Server

如果你的工具已经以独立服务运行（无需修改 BoardOps 源码），只需实现标准 **MCP JSON-RPC 2.0 over Streamable HTTP** 的两个方法即可热挂接：

1. `POST <your-url>` `{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}`
   返回 `{"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"...","description":"...","inputSchema":{...}}]}}`
2. `POST <your-url>` `{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"...","arguments":{...}}}`
   返回 `{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"..."}]}}`

### 接入方式
- **前端界面**：点击输入框下方「🧩 插件」弹出菜单中的 `+ 外部 MCP`，填写名称、URL、作用域（`user` 个人独享 / `tenant` 租户共享，仅 `platform_admin` 可建租户级）、默认风险等级（`read` / `write`）及可选 Bearer Token。
- **REST API**：调用 `POST /plugins/mcp/connect`（带 `Authorization: Bearer <JWT or API Key>`）。

### 内置安全护栏
- **SSRF 防护（含 DNS Pinning、NAT64/6to4/Teredo 与重定向阻断）**：默认拦截全部非全局公网 IP（含回环 `127.0.0.1`、CGNAT `100.64.0.0/10`、IPv4-Mapped IPv6、NAT64 `64:ff9b::/96`、6to4/Teredo、云元数据 `169.254.169.254`）、非 HTTP(S) 协议及重定向跳转；TCP 连接层直接绑定单次解析出的公网 IP（DNS Pinning，彻底杜绝 DNS Rebinding TOCTOU 同时保留 TLS SNI 与证书主机名校验；企业受信任内网 MCP 可通过环境变量 `MCP_ALLOW_PRIVATE_HOSTS` 白名单精确放行）；
- **工具级风险注解（Fail-Safe）**：支持 MCP 标准 `annotations`（`readOnlyHint` / `destructiveHint`）；未显式声明 `readOnlyHint: true` 的外部工具默认按 `write` 管控，并在调用前执行 JSON Schema 参数校验；
- **鉴权头加密落盘**：Bearer Token / 自定义 Header 使用 **HKDF + AES-256-GCM（绑定每行 `tenant_id:server_id` AAD）** 加密存入 PostgreSQL/SQLite `runtime_mcp_servers` 表（受 PG 16 `FORCE ROW LEVEL SECURITY` 隔离）；
- **Fail-Open 故障隔离**：远程 MCP 超时或不可用不会影响其他插件与主对话流；
- **外源输出隔离**：所有外部 MCP 工具返回结果默认视为不可信外源数据，自动包裹带随机 nonce 的 `<untrusted_tool_output trust="external">` 并接受 Unicode 归一化后的间接提示词注入扫描，一旦命中诱导越权指令，整轮后续写工具强制升级为对话内人工审批（`destructive` 工具自动阻断）。

---

## 4. 开发者提交前自检清单

```powershell
# 1. 代码风格与静态检查
uv run --extra dev ruff check src tests eval scripts examples

# 2. 全量单元测试（含微内核零硬编码红线 + 五维 RBAC + v4.3 全栈安全回归套件）
uv run --extra dev --extra agent --extra distributed pytest -q
```
