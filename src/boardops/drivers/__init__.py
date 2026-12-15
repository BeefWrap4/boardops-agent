"""南向设备与服务器连接驱动协议层（SouthboundDriver SPI）。

真机可连（SSH / HTTP Webhook），仿真退居可选沙箱（SimulatedLabDriver），共享会话槽位池、
只读命令白名单防注入守卫与 AES-GCM 加密凭据管理。
"""

from boardops.drivers.base import (
    DEFAULT_HTTP_READONLY_PATHS,
    DEFAULT_SSH_READONLY_WHITELIST,
    DriverCommandResult,
    DriverHealthResult,
    SessionLeasePool,
    SouthboundDriver,
    validate_readonly_command,
)
from boardops.drivers.http_driver import HTTPWebhookDriver
from boardops.drivers.registry import SouthboundDriverRegistry, mask_secret_preview
from boardops.drivers.sim_driver import SimulatedLabDriver
from boardops.drivers.ssh_driver import SSHCommandDriver

__all__ = [
    "DEFAULT_HTTP_READONLY_PATHS",
    "DEFAULT_SSH_READONLY_WHITELIST",
    "DriverCommandResult",
    "DriverHealthResult",
    "HTTPWebhookDriver",
    "SSHCommandDriver",
    "SessionLeasePool",
    "SimulatedLabDriver",
    "SouthboundDriver",
    "SouthboundDriverRegistry",
    "mask_secret_preview",
    "validate_readonly_command",
]
