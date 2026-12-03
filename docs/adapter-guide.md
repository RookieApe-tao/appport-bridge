# 写一个 adapter：把软件操作固化成语义工具

`adapter` 是 AppPort Bridge 0.2 的核心。它把"怎么点某个软件"写进一份 YAML/JSON，
于是模型只需要调用 `write_note(text)` 这样的**语义工具**，不必自己猜控件名。

- 引擎：`src/appport_bridge/solidify.py`
- 例子：`adapters/notepad.yaml`、`adapters/calculator.yaml`
- 校验：`appport-bridge validate --adapter adapters\your.yaml`
- 运行：`appport-bridge run your-tool --adapter adapters\your.yaml --arg k=v`

## 1. 文件骨架

```yaml
adapter:
  name: notepad                # snake_case，全局唯一
  version: "1.0"
  description: Windows 记事本
  target:                      # 至少写一种
    window_title_contains: Notepad
    window_class: Notepad
    pid: null

tools:
  - name: write_note           # snake_case，最终就是 MCP/CLI 的工具名
    description: 把一段文字写进记事本正文
    params:
      - name: text
        type: str              # str | int | float | bool
        description: 要写入的文字
        required: true
        default: null
    returns:
      type: json               # str | json
      description: 写入使用的 method 与回读内容
    examples:                  # 可选
      - args: {text: 你好}
        result_hint: '{"ok": true, "data": {...}}'
    steps:
      - action: set_text
        locate: {control_type: Document}
        text: "{{text}}"
      - action: read_value
        locate: {control_type: Document}
        expect:
          value: "{{text}}"
```

顶层也接受简写：如果文件只有一个 adapter，可以直接把 `name/version/target/tools`
放在顶层（见 `parse_adapter`）。

## 2. target：怎么认准一个窗口

| 键 | 含义 |
|----|------|
| `window_title_contains` | 标题子串，大小写不敏感 |
| `window_class` | Win32 类名，精确匹配（记事本 `Notepad`、计算器 `ApplicationFrameWindow`） |
| `pid` | 进程 id，最精确 |

规则：

- 三者可组合，AND 关系。
- 命中 0 个 → `WINDOW_NOT_FOUND`（错误信息里会附几个当前窗口标题）。
- 命中多个 → 先按"标题精确匹配"挑（自动忽略 `*` 未保存前缀和 ` - Notepad` 后缀），
  再按前台窗口挑，仍然不唯一就报 `WINDOW_AMBIGUOUS`。这时用
  `--pid` / `--window-title` 覆盖，或把 target 写得更窄。
- 宽高都是 0 的隐藏窗口会被跳过。

## 3. steps：动作清单

| action | 必填字段 | 说明 |
|--------|----------|------|
| `click` | `locate` | 点击控件；UIA 失败自动降级为坐标点击 |
| `set_text` | `text`（+`locate` 可选） | 优先 ValuePattern；失败降级为焦点+模拟键入 |
| `read_value` | `locate` 可选 | 无 `locate` 时回退到窗口文本快照；`max_rows`（0–5000）让列表容器按行读取 |
| `press_key` | `keys` | 按键语法：`ctrl+s`、`enter`、`alt+f4`、`ctrl+shift+t` |
| `type_text` | `text` | 字面量输入：`12+34=`。`+ ^ % ~ ( ) { } [ ]` 会自动转义 |
| `wait` | `ms`（0–600000） | 睡一会儿，给界面反应时间 |

`read_value` 的 `max_rows` 与 `wait` 的 `ms` 都接受整数或占位符（如 `max_rows: "{{limit}}"`、`ms: "{{pause}}"`）。用占位符时调用方传什么就按什么执行；写死整数则每次回放都用录制时的值。录制器 `--parametrize N=名字` 对这两类步骤都会写占位符，不会出现"声明了参数却仍用录制值"的空转。
| `inspect_window` | 可选 `depth`（1–12） | 输出控件树，调试 adapter 时用 |
| `list_windows` | — | 输出当前所有顶层窗口 |

`locate` 的字段（全部可选，至少一个才有意义）：

```yaml
locate:
  name: 保存                # UIA Name
  automation_id: SaveButton # 建议优先，XAML 应用的 Name 会被本地化
  control_type: Button      # Button / Document / Edit / MenuItem ...
  class_name: Button        # Win32 的类名，比 Name 稳
  index: 0                  # 多个匹配时取第几个
  path:                     # 父链兜底：从窗口根往下逐层 type + 序号
    - {control_type: Pane, index: 0}
    - {control_type: Document, index: 0}
```

`locate` 是**级联**的：`automation_id` → `name`(+`control_type`/`class_name`) → `path` → 全字段合取，前一档找不到自动降级下一档。实际命中哪一档会报在返回的 `steps[].located_by`（`automation_id` / `name` / `path` / `all`）和 `result.located_by` 里，排查"为什么点到了别的控件"时先看它。

录制器生成的 `locate` 会把前三档一次性全写上，就是为了让回放能逐档降级 —— 控件改名后仍然点得到。

`path` 的每一层只认 `control_type` 与 `index`，`index` 是**同类型兄弟里的序号**，必须是非负整数。

`press_key` 与 `type_text` 的区别很关键：

- `press_key: ctrl+s` → 走按键语法，`+` 是 Shift 修饰符。
- `type_text: 12+34=` → 字面量，`+` 就是加号。

## 4. 占位符

- `{{参数名}}`：引用工具参数。
- `{{window.title}}`、`{{window.pid}}`、`{{window.class_name}}`：引用解析到的窗口。
- `{{绑定名.字段}}`：引用前面某一步的返回值（该步要有 `as: 绑定名`）。

```yaml
steps:
  - action: read_value
    locate: {control_type: Document}
    as: readback                      # 绑定
  - action: click
    locate: {name: "{{readback.control.name}}"}
```

- 整个字符串只有一个占位符时**保留原类型**（`"{{index}}"` → int）。
- 否则按字符串插值（`"{{a}}{{operator}}{{b}}="` → `"12+34="`）。
- 引用未定义的参数会在加载期报错 `ADAPTER_INVALID`，不会等到运行时。

## 5. expect：断言

每一步都可以加 `expect:`，字段是那一步返回值的子集：

```yaml
- action: read_value
  locate: {automation_id: CalculatorResults}
  expect:
    value: 46            # value 字段用"包含"比较
```

- 只有 `value` 字段做**包含**匹配（`期望串 in str(实际值)`）；其余字段（如 `method`、`source`、`ok`）是**精确比较**。
- expect 里的字符串同样支持占位符。
- 失败 → 整体 `{"ok": false, "error": {"code": "ADAPTER_EXPECT", "message": "第 N 步校验失败：..."}}`。

### 求值时机：动作（含窗口重解析）之后

`expect` 在该步的**动作执行完成之后**才求值，`{{window.*}}` 取的是这一步
**实际使用的**窗口——包括这一步触发的窗口重解析。

这一点在"动作会改窗口标题"的软件上很要紧。Everything 写进搜索词后标题就变成
`<查询词> - Everything`，回放到下一步时会按 adapter 的 target 重新解析窗口
（结果里标 `window_reresolved: true`）。如果你的断言写成：

```yaml
- action: set_text
  locate: {automation_id: "10007", control_type: Edit}
  text: "{{query}}"
  expect:
    window: "{{query}} - Everything"   # 动作 + 重解析完成后的新标题
```

比对时 `window.title` 已经是新值，断言通过；反过来，如果期望的是一个真的
对不上的标题，仍然会如实报 `ADAPTER_EXPECT`——重解析不会掩盖真实的失败。

## 6. 返回结构

成功：

```json
{"ok": true, "data": {
  "adapter": "notepad",
  "tool": "write_note",
  "window": {"title": "...", "pid": 123, "class_name": "Notepad"},
  "steps": [{"index": 0, "action": "set_text", "ok": true, "method": "value_pattern"}],
  "result": {"value": "你好"}
}}
```

失败：

```json
{"ok": false, "error": {"code": "WINDOW_NOT_FOUND", "message": "..."}}
```

常见错误码：`ADAPTER_INVALID`、`ADAPTER_UNSUPPORTED_FORMAT`、`ADAPTER_UNSUPPORTED_ACTION`、
`ADAPTER_PLACEHOLDER`、`ADAPTER_EXPECT`、`WINDOW_NOT_FOUND`、`WINDOW_AMBIGUOUS`、
`INVALID_ARGUMENT`、`UNKNOWN_TOOL`、`CONTROL_NOT_FOUND`、`UIA_TIMEOUT`、`BACKEND_MISSING`。

其中 `ADAPTER_UNSUPPORTED_ACTION` 是运行时兜底：加载期已经拒绝未知 action（`ADAPTER_INVALID`），
但若步骤在加载后被改坏或走了未实现的分支，执行到那一步会以该码报错，而不是静默跳过。

## 7. 调试工作流

1. `appport-bridge list-windows` 找到窗口标题 / 类名 / pid，填进 `target`。
2. `appport-bridge inspect-window --window "xxx" --max-depth 3` 看清控件树，
   优先挑 `automation_id`，其次 `name`。
3. 用 `steps` 里临时插一个 `inspect_window` 步，看某一步之后的界面状态。
4. `appport-bridge validate --adapter adapters\your.yaml` 先过结构校验。
5. `appport-bridge run your-tool -a adapters\your.yaml --arg k=v` 逐步调通，
   每一步的 `steps[].ok` 会告诉你卡在哪。
6. 最后用 `appport-bridge-mcp --adapter adapters\your.yaml` 接进 MCP 客户端。

点不到控件、报 `CONTROL_NOT_FOUND` 时，先跑一次诊断再怀疑 `locate`：

```powershell
appport-bridge diagnose --window "计算器"
# {"ok": true, "data": {"window": "计算器", "pid": 4242, "node_count": 51,
#   "plm_suspected": false, "suspended": []}}
```

`node_count` 正常有几十个节点；只有个位数（连同 `plm_suspected=true`）意味着
UWP 应用被 PLM 挂起、内容树根本没挂载，此时无论 `locate` 怎么写都点不到——
先把窗口点到前台等界面画出来，再重试。

### 定位缓存：为什么回放会越来越快

0.4.0 起，同一个窗口里重复定位会走缓存（`[cache]` 段，默认开）。这不是"记住上次
的结果直接点"——那样迟早点错。命中后先做一次约 1–3 ms 的**活体校验**：

1. `runtime_id` 完全一致（这是元素在本次桌面会话里的唯一标识）；
2. 进程 pid 一致；
3. `name` / `automation_id` / `control_type` / `class_name` 四项身份字段一致。

任何一项对不上就丢弃条目、回退到全量枚举，再重新定位。所以：

- **元素被销毁重建**（比如列表刷新）→ `runtime_id` 变 → 缓存失效 → 全量重找；
- **窗口关了又开** → 顶层窗口缓存同样按 `runtime_id` 校验，不会串到新窗口；
- **拿不到 `runtime_id`** 的元素**根本不入缓存**——没有唯一标识就只能靠名字猜，
  猜错会点到别的控件，这个风险不值得省那 2 秒。

`enabled=false` 或 `max_entries=0` 时行为与 0.3.x 完全一致（每次重走树），
排查"是不是缓存导致点错"时先关它。

真机对比（Everything，同一选择器连续 5 次定位）：

```
cache=off: 183.7 / 195.1 / 177.9 / 176.4 / 184.8 ms
cache=on : 191.6 /   2.4 /   2.8 /   2.4 /   2.3 ms
```

注意 `read_value(max_rows=N)` **不走这条缓存**：行数据来自控件子树，而缓存里只有
单个节点的快照，命中会把 `rows` 读成空。所以按行读大列表仍是"整树枚举"的代价。

## 8. 一个完整的例子（计算器）

```yaml
adapter:
  name: calculator
  version: "1.0"
  target:
    window_title_contains: 计算器
    window_class: ApplicationFrameWindow
tools:
  - name: calculate
    description: 用计算器算 a 与 b 的四则运算，返回显示屏内容
    params:
      - {name: a, type: int, description: 第一个数, required: true, default: null}
      - {name: b, type: int, description: 第二个数, required: true, default: null}
      - {name: operator, type: str, description: 运算符, required: false, default: "+"}
    returns: {type: json, description: 表达式与显示屏读数}
    steps:
      - action: click
        locate: {automation_id: clearButton}
      - action: type_text
        text: "{{a}}{{operator}}{{b}}="
      - action: wait
        ms: 600
      - action: read_value
        locate: {automation_id: CalculatorResults}
```

```powershell
appport-bridge run calculate -a adapters\calculator.yaml -p a=12 -p b=34 -p operator=+
# {"ok": true, "data": {..., "result": {"value": "显示为 46"}}}
```
