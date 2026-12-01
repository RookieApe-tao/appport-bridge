"""MCP 出口：把 ToolDefinition 注册为 MCP tool（stdio 传输）。

运行方式::

    python -m appport_bridge.mcp_server
    appport-bridge-mcp --config path\\to\\config.toml

每个 tool 的 ``inputSchema`` 由 :func:`appport_bridge.tools.to_input_schema`
直接从共享 ToolDefinition 生成，因此与 CLI 出口永远一致。实现使用官方 ``mcp``
包的低阶 ``Server``：它允许我们原样交出自己生成的 JSON Schema（FastMCP /
MCPServer 会从函数签名重新推导 schema，反而无法保证与 ToolDefinition 一致）。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .config import Config, ConfigError, load_config
from .tools import TOOL_DEFINITIONS, run_tool, to_input_schema

__all__ = ["build_server", "main", "serve_stdio", "SCHEMAS"]

SERVER_NAME = "appport-bridge"
SERVER_VERSION = "0.1.0"

#: name -> JSON Schema, generated once from the ToolDefinitions.
SCHEMAS: dict[str, dict[str, Any]] = {
    definition["name"]: to_input_schema(definition) for definition in TOOL_DEFINITIONS
}


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def build_server(config: Config) -> Any:
    """Create a low-level MCP ``Server`` exposing every ToolDefinition."""
    import mcp.types as types
    from mcp.server.lowlevel import Server

    async def on_list_tools(
        ctx: Any, params: Any
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=definition["name"],
                    description=definition["description"],
                    inputSchema=SCHEMAS[definition["name"]],
                )
                for definition in TOOL_DEFINITIONS
            ]
        )

    async def on_call_tool(
        ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        arguments = dict(params.arguments or {})
        envelope = run_tool(params.name, arguments, config=config)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=_json_dumps(envelope))],
            isError=not envelope.get("ok", False),
        )

    return Server(
        SERVER_NAME,
        version=SERVER_VERSION,
        description=(
            "AppPort Bridge — 用 MCP 工具驱动没有 API 的 Windows 桌面软件"
            "（枚举窗口 / 检查控件树 / 点击 / 写入 / 读取）"
        ),
        instructions=(
            "先用 list_windows 找到目标窗口标题，再用 inspect_window 查看控件树，"
            "最后用 click_control / set_text / read_value 操作。所有结果都包在 "
            '{"ok": true, "data": ...} 或 {"ok": false, "error": {...}} 里。'
        ),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        get_tool_input_schema=lambda name: SCHEMAS.get(name),
    )


async def _serve() -> None:
    from mcp.server.stdio import stdio_server

    server = _SERVER
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


_SERVER: Any = None


def serve_stdio(config: Config) -> None:
    """Run the MCP server over stdin/stdout until the client disconnects."""
    global _SERVER
    import anyio

    _SERVER = build_server(config)
    anyio.run(_serve)


def load_config_for_server(path: str | None = None) -> Config:
    config, warnings = load_config(path)
    for warning in warnings:
        print(f"[appport-bridge] 配置警告: {warning}", file=sys.stderr)
    return config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="appport-bridge-mcp",
        description="AppPort Bridge MCP server (stdio)",
    )
    parser.add_argument(
        "--config", default=None, help="config.toml 路径，默认项目根目录"
    )
    args = parser.parse_args(argv)

    try:
        config = load_config_for_server(args.config)
    except ConfigError as exc:
        print(f"[appport-bridge] {exc}", file=sys.stderr)
        return 2

    print(
        f"[appport-bridge] MCP server '{SERVER_NAME}' 已启动（stdio），工具: "
        + ", ".join(d["name"] for d in TOOL_DEFINITIONS),
        file=sys.stderr,
        flush=True,
    )
    serve_stdio(config)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
