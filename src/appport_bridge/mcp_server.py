"""MCP 出口：把 ToolDefinition 注册为 MCP tool（stdio 传输）。

运行方式::

    python -m appport_bridge.mcp_server
    appport-bridge-mcp --config path\\to\\config.toml
    appport-bridge-mcp --adapter adapters\\notepad.yaml --adapter adapters\\calculator.yaml

两种运行形态：

* **无 --adapter**：暴露 5 个 UIA 原语工具（list_windows / inspect_window /
  click_control / set_text / read_value），agent 自己逐步探索界面。
* **有 --adapter**：只暴露该软件的**语义工具**（如 notepad 的 write_note /
  read_note），UIA 原语退居实现细节；加 ``--primitives`` 可同时保留原语用于
  调试。语义工具的定义来自 adapter 文件，仍是 ToolDefinition v0.1，所以与 CLI
  出口共用同一套 ``inputSchema`` 生成逻辑。

实现使用官方 ``mcp`` 包的低阶 ``Server``：它允许我们原样交出自己生成的 JSON
Schema（FastMCP / MCPServer 会从函数签名重新推导 schema，反而无法保证与
ToolDefinition 一致）。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Mapping, Sequence

from . import __version__
from .config import Config, ConfigError, load_config
from .solidify import (
    Adapter,
    AdapterError,
    AdapterRunner,
    adapter_input_schema,
    adapter_tool_definitions,
    load_adapters,
)
from .tools import TOOL_DEFINITIONS, UiaClient, run_tool, to_input_schema

__all__ = [
    "McpArgumentError",
    "Surface",
    "build_server",
    "handle_call_tool",
    "list_tools_payload",
    "main",
    "serve_stdio",
    "SCHEMAS",
]

SERVER_NAME = "appport-bridge"
#: 与包版本保持一致，避免发版时两处数字漂移（`tests/test_smoke.py` 会核对 pyproject）。
SERVER_VERSION = __version__

#: name -> JSON Schema, generated once from the primitive ToolDefinitions.
SCHEMAS: dict[str, dict[str, Any]] = {
    definition["name"]: to_input_schema(definition) for definition in TOOL_DEFINITIONS
}


class McpArgumentError(ValueError):
    """Raised when a tool call's ``arguments`` payload is not a JSON object."""


class Surface:
    """The exact set of tools a server instance exposes.

    Holds the ToolDefinition list (primitive and/or semantic), the JSON Schemas
    derived from it, and a dispatch function that knows which implementation
    (UIA primitive vs adapter step runner) backs each name.
    """

    def __init__(
        self,
        definitions: Sequence[Mapping[str, Any]],
        *,
        adapters: Mapping[str, Adapter] | None = None,
        client: UiaClient | None = None,
    ) -> None:
        self.definitions = [dict(definition) for definition in definitions]
        self.schemas: dict[str, dict[str, Any]] = {
            definition["name"]: to_input_schema(definition)
            for definition in self.definitions
        }
        self.adapters: dict[str, Adapter] = dict(adapters or {})
        self.client = client

    # -- introspection -----------------------------------------------------

    @property
    def names(self) -> list[str]:
        return [definition["name"] for definition in self.definitions]

    def is_adapter_tool(self, name: str) -> bool:
        return name in self.adapters

    def describe(self) -> str:
        parts = []
        if self.adapters:
            by_name: dict[str, Adapter] = {}
            for adapter in self.adapters.values():
                by_name.setdefault(adapter.name, adapter)
            parts.append(
                "语义工具: "
                + ", ".join(
                    f"{adapter.name}/{', '.join(adapter.tool_names())}"
                    for adapter in by_name.values()
                )
            )
        if any(name not in self.adapters for name in self.names):
            parts.append(
                "原语工具: "
                + ", ".join(name for name in self.names if name not in self.adapters)
            )
        return "；".join(parts) or "<空>"

    # -- execution ---------------------------------------------------------

    def call(self, name: str, arguments: Any, config: Config) -> dict[str, Any]:
        """Run one tool and return the unified envelope (never raises)."""
        try:
            resolved = _as_mapping(arguments)
        except McpArgumentError as exc:
            return {
                "ok": False,
                "error": {"code": "INVALID_ARGUMENT", "message": str(exc)},
            }

        adapter = self.adapters.get(name)
        if adapter is None:
            if name not in self.schemas:
                return {
                    "ok": False,
                    "error": {
                        "code": "UNKNOWN_TOOL",
                        "message": f"未知工具: {name}；可用: {', '.join(self.names)}",
                    },
                }
            if self.client is None:
                return run_tool(name, resolved, config=config)
            return run_tool(name, resolved, client=self.client, config=config)

        runner = AdapterRunner(self.client or UiaClient(config), adapter)
        return runner.run(name, resolved)

    # -- projection --------------------------------------------------------

    def tool_payload(self) -> list[Any]:
        import mcp.types as types

        return [
            types.Tool(
                name=definition["name"],
                description=definition["description"],
                inputSchema=self.schemas[definition["name"]],
            )
            for definition in self.definitions
        ]


def build_surface(
    config: Config,
    *,
    adapters: Sequence[Adapter] = (),
    include_primitives: bool | None = None,
    client: UiaClient | None = None,
) -> Surface:
    """Assemble the exposed tool set for one server run.

    ``include_primitives`` defaults to ``True`` when no adapter is given (the
    pre-adapter behaviour) and ``False`` when adapters are loaded — agents then
    only see semantic tools, which is the whole point of an adapter.
    """
    definitions: list[dict[str, Any]] = []
    adapter_map: dict[str, Adapter] = {}

    if include_primitives is None:
        include_primitives = not adapters
    if include_primitives:
        definitions.extend(TOOL_DEFINITIONS)

    for adapter in adapters:
        for definition in adapter_tool_definitions(adapter):
            if definition["name"] in adapter_map or any(
                item["name"] == definition["name"] for item in definitions
            ):
                raise AdapterError(
                    f"工具名冲突: {definition['name']!r}（来自 adapter "
                    f"{adapter.name!r}），请改名或加 --primitives 之前先确认唯一性"
                )
            adapter_map[definition["name"]] = adapter
            definitions.append(definition)

    if not definitions:
        raise AdapterError("没有可暴露的工具：既没有 adapter 也没有原语")

    return Surface(definitions, adapters=adapter_map, client=client)


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _as_mapping(arguments: Any) -> dict[str, Any]:
    if arguments is None:
        return {}
    if not isinstance(arguments, dict):
        raise McpArgumentError(
            f"arguments 必须是 JSON 对象，收到 {type(arguments).__name__}"
        )
    return dict(arguments)


def list_tools_payload(surface: Surface | None = None) -> list[Any]:
    """Return the ``mcp.types.Tool`` list advertised by ``tools/list``."""
    if surface is None:
        surface = build_surface(Config())
    return surface.tool_payload()


async def handle_call_tool(name: str, arguments: Any, config: Config) -> Any:
    """Execute one primitive tool call, wrapped as ``mcp.types.CallToolResult``."""
    import mcp.types as types

    surface = Surface(TOOL_DEFINITIONS)
    envelope = surface.call(name, arguments, config)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=_json_dumps(envelope))],
        isError=not envelope.get("ok", False),
    )


def build_server(config: Config, surface: Surface | None = None) -> Any:
    """Create a low-level MCP ``Server`` exposing the given surface."""
    import mcp.types as types
    from mcp.server.lowlevel import Server

    active = surface or build_surface(config)

    async def on_list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=active.tool_payload())

    async def on_call_tool(
        ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        envelope = active.call(params.name, params.arguments, config)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=_json_dumps(envelope))],
            isError=not envelope.get("ok", False),
        )

    instructions = (
        "所有结果都包在 {\"ok\": true, \"data\": ...} 或 "
        "{\"ok\": false, \"error\": {...}} 里。"
    )
    if any(active.is_adapter_tool(name) for name in active.names):
        instructions = (
            "这是一组针对特定桌面软件的语义工具：直接调用即可，内部会自动定位窗口、"
            "点击控件并回读校验。" + instructions
        )
    if any(not active.is_adapter_tool(name) for name in active.names):
        instructions = (
            "先用 list_windows 找到目标窗口标题，再用 inspect_window 查看控件树，"
            "最后用 click_control / set_text / read_value 操作。" + instructions
        )

    return Server(
        SERVER_NAME,
        version=SERVER_VERSION,
        description=(
            "AppPort Bridge — 用 MCP 工具驱动没有 API 的 Windows 桌面软件"
        ),
        instructions=instructions,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        get_tool_input_schema=lambda name: active.schemas.get(name),
    )


async def _serve() -> None:
    from mcp.server.stdio import stdio_server

    server = _SERVER
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


_SERVER: Any = None


def serve_stdio(config: Config, surface: Surface | None = None) -> None:
    """Run the MCP server over stdin/stdout until the client disconnects."""
    global _SERVER
    import anyio

    _SERVER = build_server(config, surface)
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
    parser.add_argument(
        "--adapter",
        action="append",
        default=[],
        metavar="PATH",
        help="adapter 文件（.yaml/.json），可重复；给了 adapter 就只暴露语义工具",
    )
    parser.add_argument(
        "--primitives",
        action="store_true",
        help="同时暴露 UIA 原语工具（调试用）",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config_for_server(args.config)
    except ConfigError as exc:
        print(f"[appport-bridge] {exc}", file=sys.stderr)
        return 2

    try:
        adapters = load_adapters(args.adapter) if args.adapter else []
        surface = build_surface(
            config,
            adapters=adapters,
            include_primitives=True if args.primitives else None,
        )
    except AdapterError as exc:
        print(f"[appport-bridge] {exc}", file=sys.stderr)
        return 2

    print(
        f"[appport-bridge] MCP server '{SERVER_NAME}' 已启动（stdio）；"
        f"{surface.describe()}",
        file=sys.stderr,
        flush=True,
    )
    serve_stdio(config, surface)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
