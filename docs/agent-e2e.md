# 端到端实测：让模型自己给陌生软件产出语义工具（7-Zip）

这份记录回答一个问题：**一个从没见过本项目的模型，只拿着 `docs/agent-workflow.md`，
能不能仅通过 MCP 出口走完「探索 → 录制 → 固化 → 校验 → 回放」？**

结论：能，但**录制不是全自动的**——7-Zip 这个例子里，「按回车导航」这一动作不在
MCP 原语出口里，录不到，必须固化成 YAML 之后手工补一步。这一点是本文件最重要的事实。

> **0.5.0 补记（本文正文保持 0.4.0 当时的记录，不追改）**：`press_key` 已经升级为
> MCP 原语，出口从 5 个原语变成 6 个（默认档 10 个工具）。同样的流程现在能在录制阶段
> 直接录到回车，不再需要手工改 YAML——本文第 3.4 节「手工修补」那一步在新版本里
> 是多余的，保留它是为了让读者看清当时的限制与修法。

- 日期：2026-12-03
- 版本：appport-bridge 0.4.0
- 目标软件：7-Zip 26.06（`C:\Program Files\7-Zip\7zFM.exe`），本次会话开始前从未操作过
- 出口形态：`python -m appport_bridge.mcp_server --primitives --record-file <session>`
- 产物：[`examples/adapters/sevenzip-list.yaml`](../examples/adapters/sevenzip-list.yaml)

> 本文是**重跑后的记录**。第一版记录里写的「点『打开』按钮导航」是错的：那个按钮是
> 地址栏 ComboBox 的下拉箭头，点它不会导航（见第 3.3 节）。现在的版本是修正方案的真实
> 输出，五种路径逐条跑过。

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

连上后 `list_tools` 实际返回（9 个，与默认档一致）：

```
list_windows, inspect_window, click_control, set_text, read_value,
read_session, solidify_from_session, validate_adapter, run_adapter_tool
```

server 自报的启动行：

```
[appport-bridge] MCP server 'appport-bridge' 已启动（stdio）；
原语工具: list_windows, inspect_window, click_control, set_text, read_value；
meta 工具: read_session, solidify_from_session, validate_adapter, run_adapter_tool；
录制: C:\Users\ADMINI~1\AppData\Local\Temp\appport_7z_flow.json
```

## 2. 步数与节奏

| 阶段 | 工具调用 | 说明 |
| --- | --- | --- |
| 探索 | 1 × `list_windows` + 1 × `inspect_window`（深度 3） | 深度 2 只看到骨架，主列表 `kids` 为空 |
| 试跑 | 1 × `set_text` + 2 × `list_windows` + 1 × `read_value` | 试跑就是发现「没导航」的地方 |
| 录制确认 | 1 × `read_session` | 只有 **2 步**——回车录不到 |
| 固化 | 1 × `solidify_from_session` | `parametrize 1=path,2=limit`，一次成功 |
| 手工修补 | 编辑 YAML，插入 `press_key: enter` | 这一步不在 MCP 出口里 |
| 校验 | 1 × `validate_adapter` | `ok: true`，3 步 |
| 回放 | 5 × `run_adapter_tool` | 五种路径全部返回对应目录内容 |

## 3. 真实的弯路

### 3.1 标题就是当前目录

`list_windows` 一开始找到的是：

```json
{"title": "7-Zip", "pid": 15152, "class_name": "7-Zip::FM"}
```

导航一次之后就变成 `"C:\\"`。所以**每一步都要重新 `list_windows` 取标题**，
不能把第一次的标题一路用到底——这和手册第 7 节「窗口标题会变」对得上。
好在 adapter 的 `target` 用的是 `window_class: "7-Zip::FM"`，回放时不受标题影响。

### 3.2 主列表在 `inspect_window` 里是空的

`inspect_window(max_depth=3)` 拿到的树（节选）：

```
Window/7-Zip::FM name='C:\'
  ToolBar/ToolbarWindow32
    Button name='添加' / '解压' / '测试' / '复制' / '移动' / '删除' / '信息'
  Pane/7-Zip::Panel aid='1000'
    List/SysListView32 aid='1001'
      Header/SysHeader32 name='标头控件' aid='Header'
      ScrollBar name='垂直滚动条'
      ListItem name='$Recycle.Bin'
      ListItem name='$SysReset'
      ...
    Pane/ReBarWindow32
      Pane/ComboBoxEx32 aid='1003'      <- 地址栏
      ToolBar/ToolbarWindow32 aid='1002'
    StatusBar/msctls_statusbar32 aid='1004'
      Text name='选定 0 / 37 个项目'
  TitleBar
    MenuBar name='系统'
    Button name='最小化' / '最大化' / '关闭'
  MenuBar aid='MenuBar' name='应用程序'
    MenuItem name='文件(F)' / '编辑(E)' / ...
```

两个关键坐标：

- 地址栏在 `ComboBoxEx32` 里，`automation_id` 是 **1003**；深度 3 还没展开到里面的
  `Edit`（深度 5 能看到 `Edit aid='1003' class='Edit'`）。
- 主文件列表 `automation_id` 是 **1001**，`class_name: SysListView32`。

手册里的那句「目录列表的行不在 `inspect_window` 里看，用 `read_value(max_rows=N)`
按行读」是对的：列表在这一层已经能看到 ListItem，但列数据要靠按行读。

### 3.3 最危险的一个：点了「打开」却没导航

地址栏那个 `Button name='打开'` 的 `automation_id` 是 `DropDown`——它是 ComboBox 的
**下拉箭头**，不是"确认"按钮。第一版 adpater 就是 `set_text` → `click(DropDown)` →
`read_value`，跑起来长这样：

```
ok = true
window = "C:\\"            <- 期望是 C:\Users，实际没动
rows = ["$Recycle.Bin", "$SysReset", "$UemBackUp"]   <- C:\ 的内容
```

`path=C:\Users`，返回的却是 `C:\` 的内容，而 `ok` 是 `true`、`row_count` 是 3。
**只看 `ok` 根本发现不了。** 正确的判别方式是「传一个与当前视图不同的参数，再核对
返回内容」——这也是 `docs/agent-workflow.md` 第 5 节新加的那一节。

换成 `press_key: enter` 之后立刻正确。而当时 `press_key` **不是 MCP 原语**
（出口只有 5 个原语，见第 1 节的工具清单），所以：

- 录制阶段录不到回车，session 里只有 `set_text` + `read_value` 两步；
- 固化成 YAML 后需要手工插入一步。

`read_session` 的真实输出（注意只有 2 步）：

```json
{"total_steps": 2, "steps": [
  {"action": "set_text",  "located_by": "automation_id",
   "args": {"window": "7-Zip", "pid": 15152, "automation_id": "1003", "control_type": "Edit", "text": "C:\\Users"}},
  {"action": "read_value", "located_by": "automation_id",
   "args": {"window": "7-Zip", "pid": 15152, "automation_id": "1001", "max_rows": 3}}
]}
```

### 3.4 手工插入的那一步

`solidify_from_session` 生成的 YAML 里没有回车步，于是把第 1 步的 `locate` 复制一份，
中间插入：

```yaml
      - action: press_key
        locate:
          automation_id: "1003"
          control_type: Edit
          class_name: Edit
          path:
            - {control_type: Pane, index: 0}
            - {control_type: Pane, index: 0}
            - {control_type: Pane, index: 0}
            - {control_type: ComboBox, index: 0}
            - {control_type: Edit, index: 0}
        keys: enter
```

`validate_adapter` 通过，`steps: 3`，`actions: ["set_text", "press_key", "read_value"]`。

### 3.5 三次试跑都踩同一个坑：PowerShell 吃掉尾部反斜杠

命令行用 PowerShell 传 `--arg "path=C:\Program Files\7-Zip\"` 时，尾部反斜杠会被当成
转义符，实际传进去的是 `C:\Program Files\7-Zip" --arg limit=3`。表现是「导航到了
`C:\Program Files\` 而不是 7-Zip 子目录」——一开始以为是时序问题，后来用
`subprocess.run([...])` 列表传参才复现干净。**这不是产品缺陷**，是 shell 的问题；
用 `--arg` 传以反斜杠结尾的路径时要注意（或者在路径后补一个非反斜杠字符）。

## 4. 五种路径的回放结果

修正后的 adapter 用 `run_adapter_tool` 在真机跑了五条路径（每条 `limit=3`），
全部落到正确目录、返回对应目录的真实内容：

| `path` | 回放后标题 | 返回的前三行 |
| --- | --- | --- |
| `C:\Windows` | `C:\Windows\` | `.soft`, `appcompat`, `apppatch` |
| `D:\Project\appport-bridge` | `D:\Project\appport-bridge\` | `.git`, `.github`, `.pytest_cache` |
| `C:\Program Files` | `C:\Program Files\` | `7-Zip`, `Ant Group`, `Application Verifier` |
| `C:\Program Files\7-Zip\` | `C:\Program Files\`（见下方说明） | `Lang`, `7-zip.chm`, `7-zip.dll` |
| `C:\` | `C:\` | `$Recycle.Bin`, `$SysReset`, `$UemBackUp` |

每一步的 `located_by` 都是 `automation_id`；`read_value` 那步多为
`window_reresolved: true`（标题从上一目录变成新目录，触发了步级懒重解析）。

> 第 4 条备注：7-Zip 显示 `C:\Program Files\` 是因为输入里带了尾部分隔符
> `7-Zip\`，它把「尾分隔符」理解成“显示父级”。**返回的行是 `7-Zip` 目录的内容**
> （`Lang` / `7-zip.chm` / `7-zip.dll`），导航是对的。想避免这一条歧义就去掉尾部反斜杠。
>
> 这个现象**只在「从父目录导航进子目录」时出现**（7-Zip 把输入解释成"在父目录里选中
> 子目录"，标题停在父级）。已经在子目录里、再重复传同一个带尾分隔符的值，标题就正常
> 显示子目录本身——实测连跑 `C:\Program Files（父）→ 带尾分隔符 C:\Program Files\7-Zip\`
> 标题是 `C:\Program Files\`，紧接着同值再跑一次标题变成 `C:\Program Files\7-Zip\`。
> 也就是说这是"导航动作的显示副作用"，不是路径解析错，两次返回的行都是对的。

对照：用修正前的旧 adapter（`click(DropDown)` 版本）跑 `path=C:\Users`：

```json
{"ok": true,
 "window": {"title": "C:\\", "pid": 43736, "class_name": "7-Zip::FM"},
 "steps": [{"action": "set_text"}, {"action": "click", "method": "uia"}, {"action": "read_value"}],
 "result": {"row_count": 3,
            "rows": [["$Recycle.Bin", ...], ["$SysReset", ...], ["$UemBackUp", ...]]}}
```

`ok: true` + 3 行真实数据，但内容全是 `C:\` 的——这就是验收指出的「静默失效」。

## 5. 由此修掉的产品缺陷

| 缺陷 | 现象 | 修法 |
| --- | --- | --- |
| 录制动作名没归一化 | `--record-file` 把工具名 `click_control` 原样写进 session，固化时报 `ADAPTER_INVALID: action 不支持 'click_control'` | `recorder.normalise_action()`，`COMMAND_ALIASES` 把 `click-control` 映射到 `click` |
| 探查动作污染 session | 每步用 `list_windows` 重取标题，结果 7 步里 3 步是 `list_windows`，还把 `parametrize` 的步骤序号推偏 | `SessionRecorder.call` 对 `NON_FLOW_ACTIONS` 直接返回，不落盘 |
| `{{window.title}}` 取旧值 | 触发重解析那一步的 `expect` 求值时用的还是旧标题 | `run()` 里先刷新 `scope["window"]` 再求值 `expect` |

## 6. 已知限制

1. **`press_key` 当时不在 MCP 原语出口**（0.5.0 已补上）：0.4.0 的录制闭环对「需要
   按回车/快捷键」的软件不完整，必须手工补 YAML。现在 `press_key` 已是原语，录制阶段
   能直接录到；但**录制器依然只记原语调用**，手动敲键盘不会进 session。
2. **每一步都要重新取窗口标题**（100–150ms 的 `list_windows`），因为标题可能跟着状态变。
3. **`read_value(max_rows)` 每次都要整树枚举**（7-Zip 主列表约 1.3s），定位缓存对这条
   路径无效——`rows` 依赖已物化的子树，缓存里只有一个控件节点。
4. **导航类动作的"成功"不可信**：`ok: true` 只代表工具调用没抛错，不代表界面真的切到了
   目标状态。必须核对返回值内容（第 3.3 节）。

## 7. 复现步骤

```powershell
# 1) 起一个干净的 7-Zip
Start-Process "C:\Program Files\7-Zip\7zFM.exe"

# 2) 起 MCP server（expert 档 + 录制）
.\.venv\Scripts\python.exe -m appport_bridge.mcp_server --primitives `
  --record-file $env:TEMP\appport_7z_flow.json

# 3) 用任意 MCP 客户端按第 2 节的顺序调工具；
#    solidify_from_session 拿到 YAML 后手工插入 press_key 步（第 3.4 节）

# 4) 回放（CLI 也可以）
appport-bridge run list-files --adapter examples\adapters\sevenzip-list.yaml `
  --arg "path=D:\Project\appport-bridge" --arg limit=3
```
