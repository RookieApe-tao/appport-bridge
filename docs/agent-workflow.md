# 给 AI 的操作手册：把一个陌生桌面软件固化成 MCP 语义工具

> 这份文档可以直接当系统提示词用。读完之后，你（一个没接触过 appport-bridge 的模型）
> 应该能只靠 MCP 工具，把一个第一次见到的 Windows 软件，变成一组稳定的语义工具。

## 0. 你要产出什么

一个 **adapter**：一份 YAML 声明。它把「点哪个控件、写什么字、读哪一行」这套
易碎的 UI 操作，固化成 `list_files(path)` 这种语义工具。之后业务侧只看到语义工具，
不用关心控件名。

你要走完的闭环是：

```
探索（看清控件树） → 录制（真实操作一遍） → 固化（生成 YAML） → 校验 → 回放（验证）
```

全程可以只靠 MCP，不需要人切到 CLI。

## 1. 先确认出口形态

你连的这个 server 有三档：

| 启动方式 | 你看到的工具 |
| --- | --- |
| `appport-bridge-mcp --adapter xxx.yaml` | 只有该 adapter 的语义工具（生产形态） |
| `appport-bridge-mcp`（两个都不给，默认档） | 6 个 UIA 原语 + 4 个 meta 工具，共 **10 个** |
| `appport-bridge-mcp --primitives` | 6 个 UIA 原语 + 4 个 meta 工具（**expert 档，探索/录制用这个**） |
| `... --primitives --record-file <path>` | 同上，且**每次原语调用自动追加进录制 session** |

默认档与 `--primitives` 档的工具集合相同：`include_primitives` 不显式给定时取
`not adapters`——没有 adapter 就没有语义工具，此时只给原语、不给固化入口，
等于把「探索→固化」闭环拆掉，所以 meta 工具跟着原语一起默认暴露。

**做适配时必须带 `--primitives --record-file`**：`--record-file` 是 CLI `--record`
的 MCP 等价物，你不开它就没有录制。

原语：

- `list_windows` — 枚举桌面顶层窗口（标题 / pid / 类名 / 矩形）
- `inspect_window` — 打印某窗口的控件树（`max_depth` 控制深度，`include_disabled` 连禁用控件一起看）
- `click_control` — 定位并点击（`coordinates: true` 可强制走坐标）
- `set_text` — 写文本（`mode: auto|value`，auto 先试 ValuePattern，失败降级模拟输入）
- `read_value` — 读值（`snapshot: true` 读整窗文本；`max_rows: N` 按行读列表容器）
- `press_key` — 发按键（`keys: enter|tab|ctrl+s`，`repeat` 重复次数，`interval_ms` 间隔；语义与 adapter 的 `press_key` 动作完全一致）

六个原语的参数是 `window` / `pid` / `name` / `automation_id` / `control_type` / `index` /
`path`，**没有 `class_name`**（`class_name` 只存在于 adapter 的 `locate` 里）。传了会被
拒：`INVALID_ARGUMENT: 未知参数: class_name`。找不到控件时用 `inspect_window` 看类名，
固化成 adapter 时再把 `class_name` 写进 `locate`。

meta：

- `read_session(session_path, offset, limit)` — 分页看录制结果（每步的 action/参数/选择器/结果）
- `solidify_from_session(session_path, tool, parametrize, ...)` — 生成 adapter YAML **文本**
- `validate_adapter(yaml_text)` — 校验 YAML（与 CLI `validate` 同一套逻辑）
- `run_adapter_tool(yaml_text, tool, arguments_json)` — 不落盘直接回放，用于「改一版立即验」

所有工具返回统一信封：`{"ok": true, "data": {...}}` 或 `{"ok": false, "error": {"code": "...", "message": "..."}}`。

## 2. 探索：三步看清一个窗口

### 2.1 找窗口

```
list_windows()
```

挑 `title` / `class_name` 最匹配的那个。留意：

- 同一软件可能有多窗口（主窗口 + 对话框 + 悬浮面板），按标题区分；
- UWP 应用会出现 **同标题两条**（`ApplicationFrameWindow` 宿主 + `Windows.UI.Core.CoreWindow` 内容），
  此时用 pid 锁定宿主，控件树从内容窗口那侧更完整；若树很小，直接用 `snapshot` 读文本兜底。

### 2.2 看树，但别一次看太深

```
inspect_window(window="7-Zip", max_depth=2)
```

`max_depth` 从 2 起步，找到目标容器后再加深。**不要一上来 max_depth=8**：

- 大结果集窗口（文件管理器、搜索结果、日志）控件树有几千个节点，既慢又会把你的上下文塞满；
- 树的节点若带 `"truncated": true`，说明该层的子节点被 `tree.max_children` 截断了——
  你看到的**不是全部**，别据此断言「没有那个控件」。

控件树里每个节点关注四个字段：

| 字段 | 用途 |
| --- | --- |
| `control_type` | 控件种类（`Window`/`Pane`/`Edit`/`Button`/`List`/`ListItem`/`Text`…） |
| `name` | 显示文本（按钮标题、列表行文本），人类可读但常随内容变化 |
| `automation_id` | **最稳定的定位键**，程序写死的 ID（如 Everything 搜索框 `10007`） |
| `class_name` | Win32 类名（`Edit`/`SysListView32`…），跨版本相对稳定 |

另外 `rect` 给出屏幕坐标（`click_point` 时用），`enabled=false` 的控件默认不出现在定位候选里。

### 2.3 「tree-dump」大窗口的正确姿势

`inspect_window` 的输出可能上万字。做法：

1. 先 `max_depth=2` 看顶层骨架（工具栏 / 主列表 / 状态栏）；
2. 记住主列表的 `automation_id` 和 `control_type`；
3. 需要看某容器内部时，用 `read_value(max_rows=N)` 直接读**行数据**，而不是把整棵树 dump 出来；
4. 只有确实找不到控件时才逐层加深。

## 3. 选择器决策：优先级与「易碎」判断

从强到弱：

1. **`automation_id`**（+ `control_type` 兜底）：程序写死的 ID，跨重启稳定。**首选。**
2. **`name` + `control_type`**（必要时加 `class_name`）：文本型控件（按钮「确定」）合适；
   但 `name` 会随内容变化（列表行、状态栏、标题栏），**不要拿会变的 name 做选择器**。
3. **父链 `path`**：`[{control_type: Pane, index: 0}, {control_type: Edit, index: 0}]`，
   按「同类型子节点的序号」逐层下降。能用，但**序号一变就错位**（工具栏加了个按钮、面板顺序变了）。
4. **坐标 `point: {x, y}`**：最后手段，分辨率/缩放/主题一变就废。

何时在 adapter 里标出「易碎」：

- 用了 `point`（坐标点击）；
- 用了只有 `index` 的 `path` 且该层子节点很多；
- 选择器只有 `name` 且该 name 看起来是**数据**（文件名、路径、计数）。

`solidify_from_session` 会自动为这类步骤在告警里提示；YAML 里对应步骤会带 `_fragile: true`
（下划线开头的键是给人看的标记，不影响执行）。

**实践建议**：每个工具最多 2–4 步。步数越多，中间态越容易变。

## 4. 录制 → 固化 → 校验 → 回放（MCP 版）

### 4.1 录制

server 启动时带了 `--record-file C:\...\session.json`，你**正常调用原语**即可：

```
list_windows()                          # 不会记（非流程动作）
inspect_window(window="7-Zip")          # 不会记
click_control(window="7-Zip", automation_id="...")   # 记一步
set_text(window="7-Zip", text="C:\\Temp", automation_id="...")  # 记一步
read_value(window="7-Zip", automation_id="...", max_rows=5)     # 记一步
```

只有**会改变软件状态**的动作才进 session（click / set_text / read_value / press_key / type_text / wait）。
探索性的 inspect 不会污染录制。

### 4.2 检查录制结果

```
read_session(session_path="C:\\...\\session.json", limit=20)
```

返回每一步的 `action` / `args` / `selector`（含 `automation_id`、`path`、`rect`）/ `result`。
**先看这里再固化**：步骤顺序对不对？有没有多余的点击？选择器是不是自动降级成了路径？

### 4.3 固化

```
solidify_from_session(
  session_path="C:\\...\\session.json",
  tool="list_files",
  adapter_name="seven_zip",
  description="列出 7-Zip 当前目录下的文件",
  parametrize="2=path"          # 第 2 步的文本换成参数 path
)
```

返回 `{yaml, warnings, validate}`。**YAML 文本不会自动落盘**——由你（调用方）自己写文件，
这样你能先看、先改再保存。

`parametrize` 语法：`"N=name"`，多个用逗号分隔，**N 从 1 开始**（对应 session 的步序）。
固化后第 N 步写入的文本会变成 `{{name}}`，并在 `params` 里声明一个同名参数。

**注意**：参数化只作用于「写入型」值（`set_text` / `type_text` 的文本、`press_key` 的按键、
`read_value` 的 `max_rows`）。点击的目标控件不会被参数化——要让工具打开不同目录，
录制的应当是「在地址栏里输入路径」这种可参数化的动作，而不是点某个固定的文件夹图标。

### 4.4 校验

```
validate_adapter(yaml_text="<上面返回的 yaml>")
```

校验是**静态**的：schema、占位符引用是否都有对应参数、动作是否受支持、必需字段齐不齐。
通过只说明「结构没错」，不代表控件还能定位到——那要靠回放。

### 4.5 回放（不落盘）

```
run_adapter_tool(yaml_text="<yaml>", tool="list_files", arguments_json="{\"path\": \"C:\\\\Temp\"}")
```

返回与正式 `run` 一样：`{window, steps: [...], result}`，每个 step 带 `located_by`
（实际命中的档位：`automation_id` / `name` / `path` / `all`）和 `method`。

看 `located_by` 判断选择器质量：如果是 `path` 或 `all`，说明你原本想用的强档位没命中，
回头改 YAML 再试。

### 4.6 迭代循环

```
录 → read_session → solidify → validate → run_adapter_tool
      ↑                                        │
      └──────────── 失败/不理想时改 YAML ←──────┘
```

小步快跑：每次只改一处，立刻 `run_adapter_tool` 验证。都通过后再落盘成
`adapters/<软件>.yaml`，用正式形态 `appport-bridge-mcp --adapter adapters/<软件>.yaml` 起 server。

## 5. 错误对策表

| 错误码 | 含义 | 怎么处理 |
| --- | --- | --- |
| `WINDOW_NOT_FOUND` | 没有标题匹配的窗口 | `list_windows()` 看真实标题；标题可能随状态变化（`<文件> - 记事本`），adapter 的 `target` 用**稳定片段**（如 `Notepad`），或加 `pid` |
| `WINDOW_AMBIGUOUS` | 匹配到多个窗口 | 加 `pid`，或把 `window_title_contains` 写得更具体 |
| `CONTROL_NOT_FOUND` | 树里找不到该控件 | 可能深度不够（`inspect_window` 加深看看）；可能该层 `truncated`；可能控件在弹窗/另一个窗口里；也可能 `automation_id` 变了 |
| `UIA_TIMEOUT` | UIA 调用超过 `timeouts.com_timeout_ms` | 大结果集窗口，先看是不是列表容器太大；把 `tree.max_children` 调小、或避免 `snapshot` 这类整树操作 |
| `VALUE_PATTERN_UNAVAILABLE` | 该控件不支持直接写值 | 用默认的 `mode: auto`（会降级模拟输入），但模拟输入需要窗口在前台 |
| `ADAPTER_INVALID` | YAML 结构不合法 | 看 message 里的具体位置；`validate_adapter` 会指出 |
| `ADAPTER_PLACEHOLDER` | 占位符引用了没声明的参数 | `{{x}}` 必须在 `params` 里声明，或是前面步骤 `as:` 绑定的名 |
| `ADAPTER_EXPECT` | `expect` 断言失败 | 该步的实际返回值与你期望的不一致；注意 `expect` 在动作（含窗口重解析）**之后**求值 |
| `ADAPTER_UNSUPPORTED_ACTION` | 不认识的动作 | 只能用 `click` / `set_text` / `read_value` / `press_key` / `type_text` / `wait` / `list_windows` / `inspect_window` |
| `UNKNOWN_TOOL` | 工具名不存在 | 语义工具名是 adapter 里的 `name`，注意 CLI 用 kebab-case、MCP/内部用 snake_case |
| `INVALID_ARGUMENT` | 参数类型/必填不对 | 对照工具 schema |
| `SESSION_NOT_FOUND` / `SESSION_INVALID` | session 文件不存在/坏了 | 检查 `--record-file` 路径；不要手改坏 JSON |
| `INTERNAL_ERROR` | 未预期异常 | 把 message 原文回报；通常是后端 COM 层的偶发错误，重试一次往往就好 |

### 没有报错、结果却不对（最危险的一类）

上面的错误码都是"失败了"。更麻烦的是**动作成功了、界面却没按你想的变**：7-Zip 点地址栏
下拉箭头（`automation_id: DropDown`，name 恰好叫"打开"）返回 `ok: true`，第 3 步也照样
读到一堆真实文件名——只不过那是**当前目录**的，不是你要去的目录。

这类假阳性的判别方法只有一条：**传一个与当前状态不同的参数，再核对返回内容本身**。
比如当前停在 `C:\Windows\System32`，就用 `path=C:\Users` 跑一遍，看返回的第一行是不是
`Users` 目录该有的东西。光看 `ok` 和 `row_count` 会被骗。

由此引申：如果某个"导航/切换/提交"动作之后**没有任何可观测状态变化**，先怀疑它没生效，
别急着固化。

## 6. 三个容易踩的语义

### `max_rows`：按行读列表

`read_value(max_rows=N)` 用于 List / Table 这类容器：把每行拼成 `["名称","路径","大小"]`，
返回 `{"source": "rows", "rows": [...], "row_count": N, "value": "行1 | 列1 | 列2\n行2 | ..."}`。

- `max_rows` 必须 **> 0** 才会走按行读；`0` 或不给则走普通取值（单值 / 整窗文本）。
- 行数据来自容器的子节点，**需要枚举整棵子树**——大列表会慢，别一次读几千行。
- 列名从表头（Header）推断；没有表头时按 `rect.left` 排序。
- 列表还没加载完时 `row_count` 可能是 0，这不是错误（见已知限制）。

### `max_children` 与 `truncated`

`tree.max_children`（默认 100）限制**每个父节点**最多枚举多少子节点。超了就截断，
并在该节点上标 `"truncated": true`。

- 这是防「大结果集窗口把 UIA 卡死」的保护（Everything 的列表有 9000+ 项，全量枚举 40s+）。
- 看到 `truncated` 就意味着：**「没找到」可能是「没走那么深」**。定位失败时先确认这条路径。
- 需要更全的树时调大 `max_children`；只想要行数据时用 `max_rows` 更划算。

### `{{window.title}}` 与重解析

`window` 在工具开始执行时解析一次，之后若某一步让标题变了（Everything 写搜索词、记事本
另存为、浏览器切页面），下一步会先撞 `WINDOW_NOT_FOUND`，然后**按 target 重新解析一次**
并重试该步，结果里标 `window_reresolved: true`。

- 这是正常行为，不是错误；
- 该步的 `expect` 在重解析之后求值，所以 `expect: {window: "{{query}} - Everything"}` 能用；
- 如果重解析也失败（窗口真的没了），会如实报错，不会静默继续。

## 7. 已知限制

1. **Everything 这类"先建索引"的软件**：首次启动建索引要 25–40 秒，期间 `run` 返回
   `ok: true` 但 `row_count: 0`（索引里还没有数据）。等索引建完再跑，不是 adapter 坏了。
2. **UWP 应用的控件树可能降级**：窗口挂在 `ApplicationFrameHost` 下，真实控件在另一个进程里。
   `inspect_window` 可能只看到标题栏和输入槽。此时优先用 `snapshot` 读文本，或改用
   `class_name: Windows.UI.Core.CoreWindow` 那条记录。
3. **坐标点击不跨环境**：`point` 依赖分辨率和缩放，换机器必坏。只作为最后手段。
4. **模拟输入依赖前台焦点**：`set_text` 的降级路径（`method: "type"`）需要把窗口切到前台，
   会抢用户焦点。能用 ValuePattern 时不要走这条路。
5. **同名多窗口**：同进程多窗口（多标签页、多文档）时 `pid` 只能收敛到进程，仍可能歧义，
   要用 `window_title_contains` 再区分。
6. **窗口标题会变**：把它写进 `target` 时用稳定片段，不要用完整标题（完整标题含文件名/查询词）。
   标题完全没法用时，改用 `window_class`（7-Zip 的 `7-Zip::FM` 就是这种，与标题无关）。
7. **`press_key` 从 0.5.0 起是原语**：MCP 出口现在有 6 个原语（`list_windows` /
   `inspect_window` / `click_control` / `set_text` / `read_value` / `press_key`），
   探索时可以直接敲回车、tab、`ctrl+s`，语义与 adapter 的 `press_key` 动作完全一致，
   所以「地址栏写路径 → 回车确认」这类流程现在能一路录到固化，不用手改 YAML。
   但**录制器仍然录不到"自然键入"**：它记录的是原语调用，你自己在键盘上敲的字不会进
   session；要进 session 的每一次键入都必须经由 `set_text` / `press_key` 这类原语调用。
   7-Zip 这里还有另一个坑：地址栏 ComboBox 的「打开」按钮（`automation_id: DropDown`）只是下拉箭头，
   点它只会展开历史列表，不会导航，第 3 步照样读到当前目录的行，于是 `ok: true` 把失败掩盖掉。
   验收用 `path=C:\Users` 实测返回的是 `C:\Windows\System32` 的内容——这类"安静地做错事"
   只能靠**同时传一个与当前视图不同的参数**并核对返回内容来发现。

## 8. 一份可照抄的检查清单

探索阶段：

- [ ] `list_windows` 确认标题与类名（UWP 注意同标题两条）
- [ ] `inspect_window(max_depth=2)` 找到主容器与其 `automation_id`
- [ ] 确认需要操作的控件有 `automation_id`；没有的话至少 `name + control_type` 稳定

录制阶段：

- [ ] server 用 `--primitives --record-file <path>` 启动
- [ ] 只做必要动作（点一次、写一次、读一次），别夹带探索性点击
- [ ] 动作之间等界面稳定（必要时 `wait`）

固化阶段：

- [ ] `read_session` 确认步骤顺序与选择器档位
- [ ] `parametrize` 把「会变的输入」参数化（路径、查询词、条数）
- [ ] `validate_adapter` 通过

回放阶段：

- [ ] `run_adapter_tool` 用**和录制时不同**的参数跑一次
- [ ] 看每步 `located_by` 是不是 `automation_id`（如果是 `path`/`all`，回头改）
- [ ] 看 `result` 是否是你要的形态（`rows` / `value`）
- [ ] 落盘后以正式形态（只暴露语义工具）再跑一次
