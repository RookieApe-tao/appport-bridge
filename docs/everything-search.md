# 第三方实测：Everything 搜索文件 → `search_files`

> 测试环境：Windows 11（26100.9818），Python 3.11.14，pywinauto 0.6.9 / comtypes 1.5.0，后端 `uia`。
> 目标软件：**Everything**（`C:\Program Files\Everything\Everything.exe`，纯 Win32 原生控件，结果列表是 `SysListView32`）。
> 产物：[`examples/adapters/everything-search.yaml`](../examples/adapters/everything-search.yaml)。
> 一句话：把「在 Everything 里搜一个词、看前 N 条结果」录了一次，固化成单个语义工具 `search_files`，回放和 MCP 真机调用都拿到了真实文件结果。

这篇记录按产品主线走一遍：**探索 → 录制 → 固化 → 回放 → MCP 出口**，每段都是真机真实输出（为可读性删掉了部分重复字段和无关窗口）。

## 0. 为什么拿 Everything 当第三个实测目标

前两个目标（记事本、计算器）的控件树都是"小树"：几十个节点，一次全量枚举几十毫秒。Everything 不一样——它把**整个结果集**当作 UIA 子项暴露出来：

```
LVM_GETITEMCOUNT(SysListView32) = 9335
```

也就是说，`SysListView32`（`automation_id=10020`）这一个节点底下真的有 9335 个 `ListItem`。这类"大结果集窗口"是桌面自动化里最容易踩的坑，正好用来压一压枚举策略。

## 1. 探索：先撞墙，再定位原因

第一版实现（当前 `c3ac587` 之前）在 Everything 上**必挂**：

```powershell
appport-bridge inspect-window --window Everything --max-depth 3
# {"ok": false, "error": {"code": "UIA_TIMEOUT",
#  "message": "UI Automation 调用超过 8000 ms 未返回"}}
```

先排除"窗口死了"：给主窗口发 `WM_NULL`，`SendMessageTimeout` 0 ms 返回，`IsHungAppWindow` 为 false。窗口活着，是我们自己慢。

逐层计时后原因很清楚（pywinauto / UIA COM 调用，单位秒）：

| 操作 | 耗时 |
|------|------|
| `Desktop(backend="uia").window(class_name="EVERYTHING")` 包装 | 0.0 |
| 顶层 `children()`（5 个） | 0.11 |
| toolbar `Pane` 的 `children()` | **25–28** |
| `SysListView32` 的 `children()` | **37–43**（返回 9337 个节点） |
| `window().child_window(auto_id="10007").exists()` | **27.4** |

根因：`PywinautoBackend.load_children` 用的是 `node.handle.children()`，它走 `FindAll(TreeScope.Children)` **一次性物化整层**。在 9335 行的列表上，物化 9 千个 COM 包装对象远超 `timeouts.com_timeout_ms = 8000`。

对照实验：`uiautomation` 的 `TreeWalker` 懒遍历同样的树，`GetFirstChildControl()` / `GetNextSiblingControl()` 每项 0.00–0.01 s，**约 2.7 ms/项**。同一个窗口、同一套 UIA，只是"要不要现在就全要"的区别。

**修复**（提交 `808c248`）：

1. `load_children` 改用 `iter_children()` 生成器，按需取、取够就停；
2. 新增 `tree.max_children`（默认 100）限制**单个节点**贡献的子节点数，`0` 表示不限制（回到历史行为）；
3. 被裁剪的节点打上 `truncated: true` 并出现在 `inspect-window` 快照里——裁剪必须可见，否则"没匹配到"会悄悄变成"其实有，只是没走到那么深"；
4. 顺带修 `ControlNode.matches`：`automation_id` 等字段统一按字符串比较（Everything 的 `automation_id` 是 `"10007"` 这种纯数字字符串，YAML 不加引号会被读成 int）。

修完之后同一个命令：

```powershell
appport-bridge inspect-window --window Everything --max-depth 3
# ok=true, elapsed_ms=5407
# ...
# {"control_type": "List", "automation_id": "10020",
#  "class_name": "SysListView32", "truncated": true, ...}
```

`StatusBar` 读到的状态栏文本正好印证了规模：`9,335 個項目`。

> 遗留代价：即使有上限，深度 8 的定位遍历在 Everything 上仍要约 2 s（`max_children=100` 时 520 个节点 / 1.98 s）。这是"每次动作都重新走一遍树"的结构性成本，见文末限制。

## 2. 探索出的控件坐标

`inspect-window` + `EnumChildWindows` + `LVM_GETITEMCOUNT` 三路交叉确认，Everything 主窗口的结构非常简单：

| 角色 | hwnd | ctrlid / automation_id | 类名 |
|------|------|------------------------|------|
| 搜索框 | 5048496 | `10007` | `Edit`（在 `EVERYTHING_TOOLBAR` 里） |
| 结果列表 | 2230380 | `10020` | `SysListView32` |
| 列头 | 4457264 | `10009` / UIA `Header` | `SysHeader32` |
| 状态栏 | 50466964 | `10010` | `msctls_statusbar32` |

列表的列头（`Header` → `HeaderItem`）是 `名称 / 路径 / 大小 / 修改时间` 四列，第一行 `ListItem` 的子 `Text` 按列左对齐——这正好和 `read_value(max_rows=...)` 的按列归位逻辑对得上，所以"按行读"能直接给出四元组。

## 3. 录制：一次真实操作

用 `--record` 把两步动作照常执行、顺手记进 session：

```powershell
appport-bridge set-text --window Everything --automation-id 10007 --index 0 `
  --text "appport_bridge" --record everything-search
appport-bridge read-value --window Everything --automation-id 10020 --index 0 `
  --max-rows 5 --record everything-search
```

session 落在 `%LOCALAPPDATA%\AppPort\sessions\everything-search.json`，每步都带上了选择器快照（`automation_id` / `control_type` / `class_name` / `path_levels` / `rect` / `located_by`）。两个关键证据：

```json
{"action": "set_text", "args": {"text": "appport_bridge", "automation_id": "10007"},
 "method": "value_pattern", "located_by": "automation_id", "ok": true}
{"action": "read_value", "args": {"automation_id": "10020", "max_rows": 5},
 "located_by": "automation_id", "ok": true,
 "result": {"source": "rows", "row_count": 5,
   "rows": [["appport_bridge", "D:\\Project\\appport-bridge\\src", "", "2026/12/2 14:24"], ...]}}
```

注意 `max_rows` 这一项——它随录制一起进了 session，固化时才能变成参数（见下一节）。这是本次为 Everything 补的能力：**列表按行读取的行数**。

## 4. 固化：session → adapter

```powershell
appport-bridge solidify --from "$env:LOCALAPPDATA\AppPort\sessions\everything-search.json" `
  --out examples\adapters\everything-search.yaml --tool search_files `
  --parametrize 1=query --parametrize 2=limit `
  --description "Everything 文件搜索：把查询词写进搜索框，读回前 N 行结果" `
  --window-title-contains Everything
# {"ok": true, "data": {"tool": "search_files", "steps": 2, "warnings": [],
#   "validate": {"params": ["query", "limit"], "required": ["query"],
#                "actions": ["set_text", "read_value"]}}}
```

产出的 YAML 就是仓库里的示例（`adapter.name` 按工具名推成了 `search_files`，提交版手工改成 `everything`）：

```yaml
adapter:
  name: everything
  version: 1.0
  description: Everything 文件搜索：把查询词写进搜索框，读回前 N 行结果
  target:
    window_class: EVERYTHING
    window_title_contains: Everything
tools:
  - name: search_files
    description: Everything 文件搜索：把查询词写进搜索框，读回前 N 行结果
    params:
      - {name: query, type: str, description: 第 1 步写入的文本, required: true, default: null}
      - {name: limit, type: int, description: 第 2 步最多读取的行数, required: false, default: 5}
    returns: {type: json, description: 最后一步的返回值}
    steps:
      - action: set_text
        locate:
          automation_id: "10007"
          control_type: Edit
          class_name: Edit
          path:
            - {control_type: Pane, index: 0}
            - {control_type: Edit, index: 0}
        text: "{{query}}"
      - action: read_value
        locate:
          automation_id: "10020"
          control_type: List
          class_name: SysListView32
          path:
            - {control_type: List, index: 0}
        max_rows: "{{limit}}"
```

两个细节是刻意的：

- **`automation_id` 带引号**。`10007` 不加引号会被 YAML 读成 int，和 UIA 返回的字符串对不上，整档定位直接失效。固化器现在对"看起来像数字"的 locate 字段强制加引号。
- **`max_rows: "{{limit}}"` 是占位符**。校验层（`solidify.py`）对 `max_rows` 放宽成"整数或占位符"，回放时再替换成真实整数——否则"永远返回录制时的 5 行"，工具就废了一半。

## 5. 回放：换一个查询词

```powershell
appport-bridge validate --adapter examples\adapters\everything-search.yaml
# {"ok": true, "data": {"adapters": [{"adapter": "everything", "version": "1.0",
#   "target": "标题含 'Everything' / 类名 'EVERYTHING'",
#   "tools": [{"name": "search_files", "params": ["query", "limit"],
#              "required": ["query"], "steps": 2, "actions": ["set_text", "read_value"]}]}],
#   "warnings": []}}

appport-bridge run search-files --adapter examples\adapters\everything-search.yaml `
  --arg "query=appport" --arg "limit=5"
# ok=true, elapsed 4.8s
# steps[0] set_text   method=value_pattern  located_by=automation_id
# steps[1] read_value located_by=automation_id
# result.source=rows  row_count=5
```

真实返回（`result.rows` 是四元组 `[名称, 路径, 大小, 修改时间]`）：

```
AppPort              | C:\Users\Administrator\AppData\Local          |       | 2026/12/2 12:42
appport-accept       | C:\Users\Administrator\AppData\Local\Temp     |       | 2026/12/2 13:53
appport-bridge       | D:\Project                                    |       | 2026/12/2 15:11
appport-coinstall    | C:\Users\Administrator\AppData\Local\Temp     |       | 2026/12/2 9:05
appport-compat       | C:\Users\Public                               |       | 2026/12/2 0:35
```

录制时用的是 `appport_bridge`（下划线），回放换成 `appport`（连字符）——命中了完全不同的结果集，说明 `{{query}}` 真的生效了，不是把录制值写死进去。

中文查询也验证过：

```powershell
appport-bridge run search-files --adapter examples\adapters\everything-search.yaml `
  --arg "query=报告" --arg "limit=3"
# ok=true
# 综合能源平台巡检报告 | E:\...\... | 1,024 KB | 2026/11/2 9:41
# 能效报告核查下载     | ...
# 2、审计报告各模块审计点完整清单.md | ...
```

> 控制台观感提醒：PowerShell 直接看输出时中文可能显示成 `�ļ�(F)` 这类乱码，**不是产品缺陷**，是控制台代码页问题。加 `$env:PYTHONIOENCODING="utf-8"` 与 `[Console]::OutputEncoding=[Text.Encoding]::UTF8` 就正常（CLI 本身是 `json.dumps(..., ensure_ascii=False)`）。

## 6. MCP 出口：只剩语义工具

用官方 `mcp` 客户端（v2）走 stdio 连同一个 adapter：

```python
from mcp import ClientSession
from mcp.client.stdio import stdio_client

params = StdioServerParameters(
    command=r"D:\Project\appport-bridge\.venv\Scripts\python.exe",
    args=["-m", "appport_bridge.mcp_server",
          "--adapter", r"examples\adapters\everything-search.yaml"],
    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    cwd=r"D:\Project\appport-bridge",
)
async with stdio_client(params) as (read, write):
    async with ClientSession(read, write) as session:
        await session.initialize()
        print([t.name for t in (await session.list_tools()).tools])
        print(await session.call_tool("search_files", {"query": "appport-bridge", "limit": 3}))
```

真实输出：

```
[appport-bridge] MCP server 'appport-bridge' 已启动（stdio）；语义工具: everything/search_files
TOOLS: ['search_files']
  - search_files | Everything 文件搜索：把查询词写进搜索框，读回前 N 行结果
    schema: {"properties": {"query": {"type": "string", "description": "第 1 步写入的文本"},
                            "limit": {"type": "integer", "description": "第 2 步最多读取的行数",
                                      "default": 5}},
             "required": ["query"], "type": "object", "additionalProperties": false}
ISERROR: False
CALL: {"ok": true, "data": {"adapter": "everything", "tool": "search_files",
  "window": {"title": "appport-bridge - Everything", "pid": 12840, "class_name": "EVERYTHING"},
  "steps": [{"index": 0, "action": "set_text", "ok": true, "method": "value_pattern",
             "located_by": "automation_id"},
            {"index": 1, "action": "read_value", "ok": true, "located_by": "automation_id"}],
  "result": {"source": "rows", "row_count": 3,
    "rows": [["appport-bridge", "D:\\Project", "", "2026/12/2 15:11"],
             ["appport-bridge-mcp.exe", "...\\Temp\\appport-coinstall\\Scripts", "106 KB", "2026/12/2 9:08"],
             ["appport-bridge-mcp.exe", "D:\\Project\\appport-bridge\\.venv\\Scripts", "106 KB", "2026/12/2 13:02"]]}}}
```

`list_tools` 只报出 `search_files` 一个工具，**没有** `list_windows` / `click` / `read_value` 这些原语——LLM 看到的就是"搜文件"这件事，而不是"操作像素"。schema 里的 `limit` 直接带着 `default: 5`，模型可以只给 `query`。

## 7. 这次实测暴露/修复的问题清单

| 问题 | 症状 | 修复 |
|------|------|------|
| 大结果集枚举超时 | Everything 上 `inspect-window` / `locate` 全部 `UIA_TIMEOUT` | 懒遍历 + `tree.max_children`（`808c248`） |
| 纯数字 automation_id 失效 | YAML 里 `10007` 被读成 int，与 UIA 字符串不匹配 | `matches` 统一 `str()` + dumper 强制加引号 |
| `max_rows` 无法参数化 | 固化后永远返回录制时的行数 | `read_value` 的 `max_rows` 参与到参数化与占位符校验 |
| 按行读值仍走 ValuePattern 兜底 | 拿到 rows 后还去枚举一次子树，`run` 第二步 8 s 超时 | rows 命中即返回，跳过兜底（`5f42024`） |
| `tree.max_children` 默认过大 | 默认 200 时深度 8 遍历 3.8 s，回放整体 9.3 s | 默认降到 100，回放 4.8 s（`5f42024`） |
| 动作改了标题后后续步骤失配 | 第 1 步写词后标题变成 `appport - Everything`，第 2 步按旧标题定位即 `WINDOW_NOT_FOUND`（`--pid` 从兜底改成硬约束后暴露） | 步级懒重解析：撞到 `WINDOW_NOT_FOUND` 才按 target 重解析该步，再按旧 pid 收敛；记录里带 `window_reresolved: true` |

第 4 条值得单独说：`read_value` 原来的顺序是"先取 `value`，再看 `rows`"。

```python
rows = extract_rows(node, max_rows) if max_rows > 0 else []
value = self._call(lambda: self.backend.read_value(node))   # ← Everything 的 List 没有 ValuePattern
if rows:  ...
```

Everything 的 `SysListView32` 既没有 ValuePattern 也没有 TextPattern，`read_value` 会一路退到最慢的兜底——遍历整棵子树收集文本，也就是又把 9335 个行节点走了一遍。于是明明 `rows` 已经拿到了，却还是超时。改成 rows 命中就立即返回后，同一个回放从 `UIA_TIMEOUT` 变成 4.8 s 成功。

## 8. 已知限制

- **定位遍历是每次动作重付的成本**。Everything 上一次深度 8 的 `load_children` 约 2 s（`max_children=100`，520 节点）。`search_files` 里有 2 次定位，所以整体 4–5 s。对一个"搜文件"工具可以接受，但对高频调用不合适；后续可考虑定位结果的短时缓存或按 `automation_id` 直接 `FindFirst` 走快路。
- **`truncated: true` 是事实陈述，不是错误**。当目标控件恰好在被裁剪的第 101 个子节点之后时，会定位失败。这类软件的稳妥做法是把 `tree.max_children` 调大（代价是慢）或改用更精确的 `automation_id`。
- **结果行数受 `max_rows` 与 `max_children` 双重约束**。`limit` 超过 100 时，行节点本身可能已被裁剪，返回的 `row_count` 会小于请求值。示例里 `limit` 默认 5，远低于上限。
- **标题会变**。Everything 的窗口标题跟着搜索词走（`appport - Everything`、`README.md - Everything`），所以 adapter 用 `window_title_contains: Everything` 而不是精确标题；这也意味着同时开两个 Everything 窗口会 `WINDOW_AMBIGUOUS`。标题变化对回放是实打实的坑，见第 10 节。
- **写进搜索框会真的改动用户界面**。这是"操作真实软件"的固有代价：`search_files` 会把 Everything 的当前搜索词和结果列表替换掉。只读场景请给独立实例或接受这个副作用。

## 9. 一个容易被误判成 adapter 坏了的场景：索引还没建好

Everything 刚启动（或刚换了 NTFS 卷、刚重建索引）时，**索引库是空的或只建了一半**。这段时间里：

- 窗口正常、控件树正常、`set_text` 正常，`run` 会返回 `ok: true`；
- 但 `read_value` 读回来的行数就是 0，`row_count: 0`、`rows: []`。

也就是说，**`ok: true` + `row_count: 0` 不等价于 adapter 有 bug**。在这台机器上冷启动 Everything 后重建索引大约要 **25–40 秒**（取决于盘上文件数，本次实测约 9335 个 README 命中项时索引已经就绪，重建期间会明显更久）。

排查顺序建议：

1. 先看 Everything 自己的状态栏是不是显示"索引中/正在建立索引"；
2. 等 30 秒左右再重跑一次同样的 `run` 命令；
3. 用一个确定存在的词（如 `C:\Windows` 下的 `notepad.exe`）手动在 Everything 里搜一次做对照——手动能搜到而 `run` 搜不到，才说明是 adapter 的问题。

这一点没有做代码特判：adapter 层无法可靠区分"索引未就绪"和"这个查询确实没有结果"，硬编码等待或重试反而会把"真的搜不到"变成"等一会儿还是搜不到，但慢了很多"。识别责任交给调用方。


## 10. 动作把窗口标题改掉之后：步级懒重解析

第 5 节的回放"换个查询词"看起来是件小事，其实是这个 adapter 最难的一步。

`run` 只在**开头**解析一次窗口，拿到 `title` + `pid` 后，后面每一步都拿这对值去定位。Everything 的标题是 `<查询词> - Everything`：第 1 步把 `README.md` 写进搜索框的瞬间，标题就变成 `README.md - Everything`，第 2 步按开头那个 `Everything` 标题去找，自然找不到。

在 `--pid` 还是"兜底"的旧语义下，标题失配后会退化成按 pid 找，恰好蒙对。把 `--pid` 改成硬约束之后（`ce91b69`），这条隐性退路没了，同一个 adapter 换词连跑立刻 `WINDOW_NOT_FOUND`——这就是 acceptance 复验抓到的回归。

修法不是"每步都重新解析窗口"（那等于每步多付 1–2 s 枚举），而是**只有真的撞上才重解析**：

```
第 1 步 set_text                     → 正常执行，标题被改成 "appport - Everything"
第 2 步 read_value 用旧标题定位       → WINDOW_NOT_FOUND
      ├─ 按 adapter.target 重解析      → 命中 "appport - Everything"，重试第 2 步
      └─ 重解析也没有                 → 旧 pid 恰好只剩一个窗口就按 pid 收敛
      仍失败                              → 如实抛出 WINDOW_NOT_FOUND
```

重解析是一次性的、只发生在失败路径上，正常回放的成本不变；`steps[]` 里会多一个 `"window_reresolved": true`，让调用方看得见"这一步换了窗口解析"。

真机连续三个不同查询词（同一个 Everything 实例，标题每步都在变）：

```
> run search-files --adapter examples\adapters\everything-search.yaml --arg query=README --arg limit=2
  window = "README - Everything"     步骤 1 正常，步骤 2 无需重解析（刚启动那次）
> run ... --arg query=appport --arg limit=2
  window = "appport - Everything"    steps[1].window_reresolved = true   rows = 2
> run ... --arg query=config --arg limit=2
  window = "config - Everything"     steps[1].window_reresolved = true   rows = 2
> run ... --arg query=一切 --arg limit=2
  window = "一切 - Everything"       steps[1].window_reresolved = true   rows = 0（"一切"确实没有命中）
```

这一条对所有"动作会改标题"的软件都成立：记事本另存为后标题从 `无标题` 变成 `xxx.txt - Notepad`、浏览器切标签页、IDE 打开新文件。固化的 adapter 不能假设窗口标题在工具执行期间是常量。
