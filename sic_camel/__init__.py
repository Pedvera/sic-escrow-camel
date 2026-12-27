"""SIC escrow integration for Camel-AI multi-agent systems."""

from .mcp_client import (
    DEFAULT_PACKAGE,
    StdioMcpClient,
    SicMcpError,
    SicToolError,
    default_mcp_command,
    redact_secrets,
)
from .toolkit import (
    HARD_TASK_CAP_USDC,
    READ_TOOLS,
    WRITE_TOOLS,
    SicPolicyError,
    SicToolkit,
)

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_PACKAGE",
    "HARD_TASK_CAP_USDC",
    "READ_TOOLS",
    "WRITE_TOOLS",
    "SicMcpError",
    "SicPolicyError",
    "SicToolError",
    "SicToolkit",
    "StdioMcpClient",
    "default_mcp_command",
    "redact_secrets",
    "__version__",
]
