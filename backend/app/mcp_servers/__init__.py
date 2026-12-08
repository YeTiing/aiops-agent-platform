"""MCP Server 包：导入即注册全部工具。"""

from app.mcp_servers import base_ops_mcp, newapi_mcp  # noqa: F401
from app.mcp_servers.registry import (  # noqa: F401
    REGISTRY,
    ToolError,
    ToolResult,
    ToolSpec,
    invoke_tool,
    load_all_tools,
)

__all__ = [
    "REGISTRY",
    "ToolError",
    "ToolResult",
    "ToolSpec",
    "invoke_tool",
    "load_all_tools",
    "base_ops_mcp",
    "newapi_mcp",
]
