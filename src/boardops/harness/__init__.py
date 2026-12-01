"""BoardOps-Agent v4.0 领域无关通用微内核 Agent Harness 核心包。"""

from boardops.harness.builtins import register_builtin_primitives
from boardops.harness.cancellation import CancellationRegistry, CancellationToken
from boardops.harness.context import build_context_telemetry, is_context_dependent_query
from boardops.harness.hooks import HarnessHookRunner, HookExecutionResult, PolicyHookEngine
from boardops.harness.loop import UniversalAgentLoop
from boardops.harness.mcp_hub import MCPHub, validate_external_url
from boardops.harness.registry import PluginRegistry, PluginSpec
from boardops.harness.sandbox import SandboxExecutor, SubprocessASTSandbox
from boardops.harness.tool_hub import ToolDescriptor, ToolHub

__all__ = [
    "CancellationRegistry",
    "CancellationToken",
    "HarnessHookRunner",
    "HookExecutionResult",
    "MCPHub",
    "PluginRegistry",
    "PluginSpec",
    "PolicyHookEngine",
    "SandboxExecutor",
    "SubprocessASTSandbox",
    "ToolDescriptor",
    "ToolHub",
    "UniversalAgentLoop",
    "build_context_telemetry",
    "is_context_dependent_query",
    "register_builtin_primitives",
    "validate_external_url",
]
