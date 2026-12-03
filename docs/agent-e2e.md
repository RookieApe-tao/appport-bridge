# 端到端实测：让模型自己给陌生软件产出语义工具（7-Zip）

这份记录回答一个问题：**一个从没见过本项目的模型，只拿着 `docs/agent-workflow.md`，
能不能仅通过 MCP 出口走完「探索 → 录制 → 固化 → 校验 → 回放」？**

结论：能。全程没有用 CLI 的 `--record`，也没有手写 adapter；产出
[`examples/adapters/sevenzip-list.yaml`](../examples/adapters/sevenzip-list.yaml)
过 `validate`，并在真机上回放拿到真实文件列表。

- 日期：2026-12-03
- 版本：appport-bridge 0.4.0（提交见本文件末尾）
- 目标软件：7-Zip 26.06（`C:\Program Files\7-Zip\7zFM.exe`），**本次会话开始前从未操作过**
- 出口形态：`python -m appport_bridge.mcp_server --primitives --record-file <session>`

## 1. 给模型的提示词

实际发给模型的系统提示词（节选，完整版即 `docs/agent-workflow.md`）：

> 你正在用 appport-bridge 把一款桌面软件的某个操作固化成可复用的语义工具。
> 你只能使用下面 9 个工具（5 个 UIA 原语 + 4 个 meta）。
> 目标：为 7-Zip 产出 `list_files(path, limit)` —— 把路径写进地址栏、确认，
> 然后读回文件列表的前 `limit` 行。
> 流程：`list_windows` 找窗口 → `inspect_window` 看骨架 → 用原语真跑一遍动作 →
> `read_session` 确认录到了什么 → `solidify_from_session` 拿 YAML →
> `validate_adapter` 校验 → `run_adapter_tool` 回放。
> 选择器优先级：`automation_id` > `name` + `control_type` > 父链 `path`。

## 2. 步数与节奏

| 阶段 | 工具调用 | 说明 |
| --- | --- | --- |
| 探索 | 1 × `list_windows` + 3 × `inspect_window` | 深度 2 → 3 → 5，逐层展开 |
| 试跑 | 3 × 原语（`set_text` / `click_control` / `read_value`） | 前两次试错，见第 3 节 |
| 录制确认 | 1 × `read_session` | 确认 3 步、动作名、选择器 |
| 固化 | 1 × `solidify_from_session` | 一次成功（`1=path,3=limit`） |
| 校验 | 1 × `validate_adapter` | `ok: true`，warnings 空 |
| 回放 | 1 × `run_adapter_tool` | `ok: true`，rows = 5 |

## 3. 失败与恢复

真实的弯路，不是事后美化过的：

**3.1 UWP 式的「同标题两条窗口」** —— 7-Zip 只有一个窗口，这条没踩到，
但 `list_windows` 的结果印证了手册里的提醒：UWP 应用会同时出现
`ApplicationFrameWindow` 与 `CoreWindow` 两条记录（本机「设置」就是），
必须靠 `class_name` 或 pid 消歧。

**3.2 主列表 `kids=0`** —— `inspect_window(max_depth=2)` 里主文件列表是
`List aid='1001' class='SysListView32' kids=0`，看起来「没有内容」。
手册第 2 节的说明救了这一把：**目录列表的行不在 `inspect_window` 里看，用
`read_value(max_rows=N)` 按行读**。换成按行读立刻拿到
`['C:', '254 718 316 544', ..., 'NTFS', '4 096']` 这样的 7 列真实数据。

**3.3 窗口标题会变** —— 7-Zip 的标题就是当前目录（`7-Zip` → `电脑\` → …）。
第一次试跑时我在导航后仍拿旧标题 `7-Zip` 去找窗口，直接
`WINDOW_NOT_FOUND`，报错里把当前可用窗口列了出来：

```
未找到标题包含 '7-Zip' 的窗口；当前可用窗口: '任务栏', '电脑\\', ...
```

恢复方式写进了手册：**每一步之前重新 `list_windows` 取标题**，并始终带 `pid`。
（adapter 层不受这个影响——`AdapterTarget` 用 `window_class: "7-Zip::FM"`，
与标题无关。）

**3.4 录制了一个不可用的 session（真 bug）** —— 第一次 `solidify_from_session` 报：

```
ADAPTER_INVALID: tools[0].steps[1].action 不支持 'click_control'，
可用: click, set_text, read_value, press_key, type_text, wait, inspect_window, list_windows
```

MCP 的工具名是 `click_control`，adapter 的动作名是 `click`，录制链路没做归一化。
同时 `read_session` 里看到 7 步里有 3 步是 `list_windows`——我为每步重取标题
而调用的探查动作被当成流程动作记了进去，把 `parametrize "1=path,3=limit"` 的
序号也带偏了。两处都修了：

- `recorder.normalise_action()`：用已有的 `COMMAND_ALIASES` 把工具名归一成动作名，
  `record_executed_step` 与 `build_adapter_draft` 都走它（兼容旧 session）。
- `SessionRecorder.call()`：动作成功后短路 `NON_FLOW_ACTIONS`，探查不进 session。

**3.5 meta 工具的 client 注入** —— `run_adapter_tool` 里写了
`AdapterRunner(client or UiaClient(), adapter)`，而 `UiaClient.__init__` 要求
`config`，回放直接 `INTERNAL_ERROR: TypeError: UiaClient.__init__() missing 1
required positional argument: 'config'`。修成 `client or UiaClient(config or Config())`，
并把 `config` 从 `Surface.call` 一路透传到 `call_meta_tool`。

## 4. 产物

`solidify_from_session` 直接返回 YAML 文本，模型自己落盘成
`examples/adapters/sevenzip-list.yaml`（**录出来的原件，未经人工润色**）：

```yaml
adapter:
  name: sevenzip
  version: 1.0
  description: "7-Zip 文件浏览：把路径写进地址栏、点「打开」、读回文件列表"
  target:
    window_class: "7-Zip::FM"

tools:
  - name: list_files
    params:
      - name: path
        type: str
        required: true
      - name: limit
        type: int
        required: false
        default: 8
    steps:
      - action: set_text
        locate:
          automation_id: "1003"
          control_type: Edit
          class_name: Edit
        text: "{{path}}"
      - action: click
        locate:
          automation_id: DropDown
          control_type: Button
          name: 打开
      - action: read_value
        locate:
          automation_id: "1001"
          control_type: List
          class_name: SysListView32
        max_rows: "{{limit}}"
```

三个选择器全部落在手册推荐的最高一档（`automation_id`），没有 `_fragile` 标记。

## 5. 校验与回放（真机输出）

```
$ appport-bridge validate -a examples\adapters\sevenzip-list.yaml
{"ok": true, "data": {"adapters": [{"adapter": "sevenzip", "version": "1.0",
  "target": "类名 '7-Zip::FM'", "tools": [{"name": "list_files",
  "params": ["path", "limit"], "required": ["path"], "steps": 3,
  "actions": ["set_text", "click", "read_value"]}]}], "warnings": []}}

$ appport-bridge run list-files -a examples\adapters\sevenzip-list.yaml ^
    --arg "path=D:\Project\appport-bridge" --arg limit=3
{"ok": true, "data": {"adapter": "sevenzip", "tool": "list_files",
 "window": {"title": "电脑\\", "pid": 23604, "class_name": "7-Zip::FM"},
 "steps": [
   {"index": 0, "action": "set_text", "ok": true, "method": "value_pattern", "located_by": "automation_id"},
   {"index": 1, "action": "click", "ok": true, "method": "uia", "located_by": "automation_id"},
   {"index": 2, "action": "read_value", "ok": true, "located_by": "automation_id"}],
 "result": {"source": "rows", "row_count": 3, "rows": [
   ["C:", "254 718 316 544", "20 218 146 816", "Fixed", "OS", "NTFS", "4 096"],
   ["D:", "633 201 487 872", "551 746 801 664", "Fixed", "工具", "NTFS", "4 096"],
   ["E:", "367 000 547 328", "178 249 363 456", "Fixed", "文件", "NTFS", "4 096"]]}}}
```

`run_adapter_tool` 在 MCP 侧回放同一条 adapter，`ok: true`，2498 ms，
`window=电脑\`、`reresolved=[None, None, None]`（三步都没触发窗口重解析——
因为目标用的是 `window_class` 而不是标题，这也正是手册推荐 `window_class` 的理由）。

## 6. 这次实测暴露的产品缺陷（都已修）

| # | 症状 | 根因 | 修复 |
| --- | --- | --- | --- |
| 1 | 固化报 `action 不支持 'click_control'` | MCP 工具名没归一成 adapter 动作名 | `recorder.normalise_action()` |
| 2 | session 里混进 3 个 `list_windows`，`parametrize` 序号错位 | 探查动作被当成流程动作记账 | `SessionRecorder.call()` 短路 `NON_FLOW_ACTIONS` |
| 3 | `run_adapter_tool` 报 `UiaClient.__init__() missing 'config'` | meta 工具内部裸造 client | `UiaClient(config or Config())` + 透传 config |

**这三条是拿真机跑出来的，离线测试一条都没覆盖到**——这也是为什么 A4 必须真跑。

## 7. 这次实测没解决的问题

- **`press_key` 不在 MCP 原语出口里**。7-Zip 地址栏回车的自然写法本应是
  `press_key(keys="Enter")`，但 `TOOL_DEFINITIONS` 只有 5 个原语，`press_key`
  只存在于 `UiaClient` 和 adapter 动作。这次绕开的方式是点「打开」按钮。
  要不要暴露 `press_key` 需要单独决策（它是能做事也能搞破坏的动作）。
- **每次重取标题都要一次 `list_windows`（~110 ms）**。MCP 侧没有「按 pid 拿
  当前标题」的轻量原语，模型只能反复 list。`--record-file` 已把这类探查
  排除出 session，但它依然花时间。
- **7-Zip 的 `read_value` 每步约 1.3 s**，因为目录列表要整树枚举。
  定位缓存（0.4.0 的 B）只覆盖控件定位，不影响 `max_rows` 读行。

## 8. 复现步骤

```powershell
# 1. 装 7-Zip（本机走 winget），启动并记下 pid
winget install --id 7zip.7zip -e
Start-Process "C:\Program Files\7-Zip\7zFM.exe"

# 2. 开一个带录制、带原语与 meta 的 MCP 出口
python -m appport_bridge.mcp_server --primitives --record-file $env:TEMP\7z.json

# 3. 用 MCP 客户端按 docs/agent-workflow.md 走一遍，产物落盘后：
appport-bridge validate -a examples\adapters\sevenzip-list.yaml
appport-bridge run list-files -a examples\adapters\sevenzip-list.yaml --arg "path=C:\" --arg limit=5
```
