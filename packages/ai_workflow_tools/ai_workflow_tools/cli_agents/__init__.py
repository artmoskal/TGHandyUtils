"""CLI-agent capability support."""

from .allowance import (
    AllowanceError,
    AllowanceExhausted,
    AllowanceReading,
    AllowanceUnknown,
    AllowanceWindow,
    check_subscription_allowance,
)
from .assembly import build_cli_agent_invocation, resolve_effective_tools
from .capability import CliAgentCapability
from .console import ConsoleChatModel, ConsoleCliError, ConsoleLLMClient
from .flavors import claude_p, codex_exec
from .models import (
    CliAgentInvocation,
    CliAgentRequest,
    CliAgentResult,
    CliFlavor,
    CliModelUsage,
    CliToolUse,
    McpServerConfig,
)

__all__ = [
    "AllowanceError",
    "AllowanceExhausted",
    "AllowanceReading",
    "AllowanceUnknown",
    "AllowanceWindow",
    "CliAgentCapability",
    "ConsoleChatModel",
    "ConsoleCliError",
    "ConsoleLLMClient",
    "CliAgentInvocation",
    "CliAgentRequest",
    "CliAgentResult",
    "CliFlavor",
    "CliModelUsage",
    "CliToolUse",
    "McpServerConfig",
    "build_cli_agent_invocation",
    "check_subscription_allowance",
    "resolve_effective_tools",
    "claude_p",
    "codex_exec",
]
