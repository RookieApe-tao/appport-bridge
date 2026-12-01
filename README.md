# appport-bridge

给没有 API 的 Windows 桌面软件开一个 **MCP 端口** —— 让 AI agent 通过 MCP 工具直接驱动它们。

业务模式：开源内核 + 企业特性。姊妹项目 [appport-sdk](https://github.com/RookieApe-tao/appport-sdk) 是对应的 SDK：用 Python 定义一次工具，同时得到 MCP server 和 CLI。

## 架构

```
                      ┌──────────────────┐
  Windows 桌面软件 ◄── │  UIA 封装 (uia)  │  pywinauto 优先 / uiautomation 备选
                      └────────┬─────────┘
                               │ ToolDefinition v0.1（定义与实现分离）
                      ┌────────▼─────────┐
                      │   tools (5 个)   │  统一返回 {"ok": true, "data": ...}
                      └───┬──────────┬───┘
                 ┌────────▼──┐   ┌───▼──────────┐
                 │ MCP server│   │   CLI (typer)│
                 │  (stdio)  │   │              │
                 └───────────┘   └──────────────┘
```

一句话：**UIA → ToolDefinition → MCP / CLI 双出口**。工具的声明、参数校验、返回包装只有一份，两个出口共享。

## 安装

需要 Windows 10/11 与 Python 3.11+。

```powershell
git clone https://github.com/RookieApe-tao/appport-bridge.git
cd appport-bridge
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

只装运行时依赖（`mcp`、`pywinauto`、`typer`）：

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
```

想要 `uiautomation` 作为备选后端：`pip install -e ".[uiautomation]"`。

## 快速开始

### MCP 出口

唯一入口是 stdio：

```powershell
python -m appport_bridge.mcp_server
# 或安装后：
appport-bridge-mcp
```

注册到 MCP 客户端（以 Claude Desktop 风格为例）：

```json
{
  "mcpServers": {
    "appport-bridge": {
      "command": "D:\\Project\\appport-bridge\\.venv\\Scripts\\python.exe",
      "args": ["-m", "appport_bridge.mcp_server"],
      "env": { "PYTHONPATH": "D:\\Project\\appport-bridge\\src" }
    }
  }
}
```

五个工具：`list_windows`、`inspect_window`、`click_control`、`set_text`、`read_value`。
`inputSchema` 完全由 ToolDefinition 生成，未声明的参数会被拒绝（`INVALID_ARGUMENT`）。

### CLI 出口

```powershell
appport-bridge list-windows
appport-bridge inspect-window --window 记事本 --max-depth 3
appport-bridge set-text --window 记事本 --text "你好" --mode value
appport-bridge read-value --window 记事本
appport-bridge click-control --window 记事本 --name 保存
```

参数名 / 类型 / 是否必填都从同一份 ToolDefinition 映射而来；输出恒为单个 JSON 对象，`ok=false` 时进程退出码为 1。

### 真机演示

```powershell
.\.venv\Scripts\python.exe examples\demo_notepad.py
```

启动记事本（临时文件）→ 枚举窗口 → 输出控件树 → 写入文本 → 回读校验 → 关闭。每一步打印一段 JSON。

### 多软件兼容性

```powershell
.\.venv\Scripts\python.exe scripts\compat_suite.py all
```

对记事本 / 计算器 / mspaint / 资源管理器 / Windows Terminal / Everything 各跑一遍核心链路，结果见 [docs/compatibility.md](docs/compatibility.md)。

## 配置

项目根目录的 `config.toml`（可用 `--config` 指定别的路径）：

| 段 | 键 | 默认 | 说明 |
|----|----|------|------|
| `timeouts` | `com_timeout_ms` | 8000 | 单次 COM/UIA 调用超时 |
| | `search_timeout_ms` | 3000 | 控件查找超时 |
| `humanize` | `enabled` | true | 拟人化动作开关 |
| | `click_jitter_px` | 3 | 点击抖动量 |
| | `pre_click_delay_ms` / `post_click_delay_ms` | 50–200 / 50–150 | 点击前后随机延迟区间 |
| | `typing_delay_ms` | 30–120 | 逐字符键入延迟区间 |
| | `focus_settle_ms` | 80 | 抢前台后的等待 |
| `inspect` | `max_depth` | 4 | **展示**用控件树深度 |
| | `include_disabled` | false | 是否包含不可用控件 |
| `locate` | `search_depth` | 8 | **定位**用搜索深度（与展示深度分开） |
| | `priority` | `["automation_id", "name"]` | 定位字段优先级 |

`inspect.max_depth` 与 `locate.search_depth` 分开是刻意的：控件树给人看要浅，点击定位要钻到底。

## 已知限制

完整的多软件实测与分析见 [docs/compatibility.md](docs/compatibility.md)。

- **仅 Windows**。依赖 UI Automation，macOS / Linux 不支持。
- **自绘窗口不可读**。DirectX / canvas / 自绘画布（画图、部分游戏）没有 ValuePattern，能点到但**无法验证操作结果**。终端这类还有 `TextPattern` 能读文本，纯像素区域完全读不到。
- **无法验证像素**。没有截图比对能力，不能判断「画得对不对」。
- **模态对话框会挡住一切**。窗口 `enabled=False` 通常意味着有对话框在前面，需要先关掉它。
- **单个进程的 UIA 卡死会拖垮全局枚举**。第三方软件（实测 Everything 建索引时）会让 `list_windows` 从 0.8s 拖到 11s+，超时后会直接丢失窗口列表。
- **模拟键入依赖前台窗口**。`set_text(mode="type")` 会短暂抢焦点（已用 `AttachThreadInput` 处理，并做回读校验），无人值守场景优先用 `mode="value"`。
- **读值是文本快照，不是结构化语义**。容器控件（List / StatusBar）返回的是子项文本拼接。
- **定位依赖 UIA 语义**。原生控件经常 `Name` 为空、只有数字 `automation_id`；XAML 应用的 `name` 会被本地化和状态污染，优先用 `automation_id`。

## 开发

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -q
```

测试全部基于内存假后端（`tests/conftest.py::FakeBackend`），不需要真实窗口，可在 CI 里跑。

## License

MIT
