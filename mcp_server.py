#!/usr/bin/env python3
"""Root launcher for the headless RISC-V Live Debugger MCP Server (stdio transport).

Preserves full CLI and IDE client compatibility (`python mcp_server.py ...`)
while delegating implementation to `mcp_stack/`.
"""
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from mcp_stack.mcp_server import (  # noqa: E402
    DEFAULT_CONFIG_FILENAME,
    SERVER_NAME,
    SERVER_VERSION,
    HeadlessDebuggerCore,
    StdlibStdioMCPServer,
    WritePolicy,
    build_tool_registry,
    create_core_from_args,
    load_server_config_file,
    main,
)

__all__ = [
    "DEFAULT_CONFIG_FILENAME",
    "SERVER_NAME",
    "SERVER_VERSION",
    "WritePolicy",
    "HeadlessDebuggerCore",
    "StdlibStdioMCPServer",
    "build_tool_registry",
    "create_core_from_args",
    "load_server_config_file",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
