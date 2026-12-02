# 录制器：把一次真实操作变成可回放的 adapter

手写 `adapter.yaml` 要先猜控件名、猜父链、猜参数边界。录制器把这件事倒过来：你先在真实软件里把操作做一遍，工具顺手记下每一步定位到了什么，再固化成 adapter 草稿。

```
   一次真实操作             session JSON                adapter YAML
   ─────────────  ──►  ──────────────────  ──►  ─────────────────────
   set-text / click     steps[].selector        steps[].locate（级联）
   read-value / ...     steps[].args            steps[].text（参数化）
                        window 特征             target
```

产物是**草稿**，不是成品：录制器不会替你决定哪一步该参数化、哪一步是多余探查。它做的是把定位信息采集齐，让你改 YAML 时不用再对着控件树猜。

## 两种采集方式

### 1. `--record`：给任意 CLI 动作追加记录（推荐）

动作照常执行，成功之后把这一步追加进 session。失败的动作不会进 session —— 录进去的每一步都至少真实成功过一次。

```powershell
appport-bridge set-text --window "无标题" --control-type Document --text "你好" --record notepad-demo
appport-bridge read-value --window "无标题" --control-type Document --record notepad-demo
```

`--record` 后面可以只给短名（`notepad-demo`），文件落到 `%LOCALAPPDATA%\AppPort\sessions\notepad-demo.json`；也可以给完整路径覆盖。约定见下面的「隐私」一节。

返回值里多一个 `recorded` 字段，告诉你是哪一个文件、第几步：

```json
{"ok": true, "data": {..., "recorded": {"session": "C:\\Users\\you\\AppData\\Local\\AppPort\\sessions\\notepad-demo.json", "step": 0, "action": "set_text"}}}
```

同一次会话反复加 `--record` 就按顺序累积。注意录制时用 `--window` / `--pid` 锁定窗口，否则回放时可能落到另一个同名窗口上。

### 2. `record`：交互循环（可选）

一行一条命令地试，试完 `quit` 存盘。适合边探索边录，不必反复敲完整命令。

```powershell
appport-bridge record notepad-demo --window "记事本"
```

支持的命令：

```
click / set-text / read-value / press-key / type-text / wait
  set-text <text>              --control-type Document
  click                        --name 保存
  read-value                   --control-type Document
  press-key ctrl+a
  type-text 12+34=
  wait 200
quit                          # 存盘退出
undo                          # 撤销上一步
inspect-window [depth]        # 看一眼控件树，不影响录制结果
```

`inspect-window` / `list-windows` 是**探查**动作，不进 steps。录制过程中每一步都真跑一次，失败会停下并把错误打出来，你改完再来一条。

两个入口产出的 session JSON 格式完全相同，可以混用：先用 `record` 试，再用 `--record` 补几步。

## session JSON 长什么样

```json
{
  "schema": "appport-session/1",
  "created_at": "2026-12-02T12:41:07+08:00",
  "window": {"title": "无标题 - 记事本", "pid": 12345, "class_name": "Notepad"},
  "steps": [
    {
      "index": 0,
      "action": "set_text",
      "args": {"window": "无标题 - 记事本", "control_type": "Document", "text": "你好"},
      "selector": {
        "automation_id": "",
        "name": "文本编辑器",
        "control_type": "Document",
        "class_name": "RichEditD2DPT",
        "index": 0,
        "path": ["Window[无标题 - 记事本]", "Pane", "Document[文本编辑器]"],
        "path_levels": [{"control_type": "Pane", "index": 0}, {"control_type": "Document", "index": 0}],
        "rect": {"left": 240, "top": 240, "width": 1440, "height": 740},
        "located_by": "all",
        "match_count": 1
      },
      "method": "value_pattern",
      "located_by": "all",
      "ok": true,
      "result": {"window": "无标题 - 记事本", "source": "control", "value": "你好"}
    }
  ]
}
```

`selector` 里的三样东西决定回放能否命中：

- `automation_id` / `name` + `control_type` + `class_name`：常规两档。
- `path_levels`：父链，逐层 `control_type` + 同类型序号。
- `rect`：最后的坐标兜底，回放时标记为 fragile。

## 固化：`solidify`

```powershell
appport-bridge solidify --from "$env:LOCALAPPDATA\AppPort\sessions\notepad-demo.json" `
  --out examples\adapters\recorded.yaml --tool append_note --parametrize 1=text `
  --window-title-contains "记事本"
```

| 参数 | 作用 |
|------|------|
| `--from` | 录好的 session JSON |
| `--out` / `-o` | 生成的 adapter YAML |
| `--tool` | 固化成哪个语义工具名（snake_case） |
| `--parametrize N=name` | 把第 N 步（从 1 开始）的值换成 `{{name}}` 参数，可重复 |
| `--name` / `--description` | adapter 名与工具描述（给 LLM 看） |
| `--window-class` | 覆盖 `target.window_class`（默认用录制时的窗口类名） |
| `--window-title-contains` | 覆盖 `target.window_title_contains` |
| `--redact-defaults` | 抹掉未参数化的文本值和全部参数默认值，分享前用 |

写完的 YAML 会立刻被 `validate` 一遍，结果放在返回值的 `validate` 里 —— 固化出来的东西天然过校验，不用另外跑一次。

### 参数化是手动的

录制器**不做**自动 diff，也不猜"这个值看起来像用户输入"。`--parametrize` 由你指定第几步换成占位符：

```yaml
# --parametrize 1=text 之后
steps:
  - action: set_text
    locate: {name: 文本编辑器, control_type: Document, class_name: RichEditD2DPT, path: [...]}
    text: "{{text}}"
```

调 `run` 时用 `--arg "text=..."` 传值。

没被参数化的 `set_text` / `type_text` 值会**写死**进 YAML，固化时以告警列出来：

```
warnings: ["以下值未被参数化，会写死进 adapter（需要可变请用 --parametrize N=参数名）: 第 1 步 set_text: '你的数据'"]
```

分享 adapter 前加 `--redact-defaults`：它把这些值抹空（改成空字符串），并把所有参数 `default` 置成 `null`。

## 选择器为什么是级联的

同一份 `locate` 里同时写三档，回放时按 `automation_id` → `name`(+`control_type`/`class_name`) → `path` → 全字段的顺序逐档尝试，前一档找不到自动降级。实际命中哪一档报在 `steps[].located_by`：

```json
{"index": 0, "action": "set_text", "ok": true, "method": "value_pattern", "located_by": "path"}
```

这条设计针对两个很现实的坑：

- **Name 里常混着用户数据**。记事本的窗口标题是 `未命名 - 记事本`、`报表.txt - 记事本`，标签页名字会变。`name` 档如果按变更后的名字写死，第二次回放就失配。录制器在固化时会把 `" - "` 后面的部分剥掉，把 `未命名` / `无标题` / `untitled` 归为空，并且在录制时就把**本次键入的文本**从 `name` 里剥掉（原名保存在 `name_stripped` 里备查）。
- **软件改版会换名字**。`name` 失配还有父链 `path` 顶着 —— 层级和同类型序号通常比名字稳。

`rect` 坐标是最后一档，标 `fragile`：窗口尺寸、DPI、布局一变就点错，只在实在没有语义定位时用。

## 隐私

录制产物里天然有你的数据（键入的文本、文件路径、窗口标题），所以下面这条边界要先记牢：

> **session JSON 是本地工作产物，不是可分享物。**
> 它按设计保留键入明文（方便你回看与调试），默认落 `%LOCALAPPDATA%\AppPort\sessions\`，不进 git。
> **不要分享 session**——需要给别人用的东西是 **adapter YAML**，而 adapter 要先经过
> `--parametrize`（把值抽成参数）与 `--redact-defaults`（把剩下的默认值抹空）处理。
>
> 一句话：**session 自己留着，adapter 才是拿来交换的。**

具体措施：

- **session 不进仓库、不进项目目录**。默认写 `%LOCALAPPDATA%\AppPort\sessions\`（不是仓库里的 `sessions/`），`.gitignore` 里同样有 `sessions/` 与 `*.session.json` 兜底。要换位置用 `APPPORT_SESSION_DIR` 环境变量，或 `--record <完整路径>`。
- **不做加密存储**。session 是排障用的中间产物，加密只会让「看一眼为什么回放失败」变难；靠「改默认目录 + 不进 git + 用完删」来控制暴露面，而不是靠密码学。
- **密码框不落盘**。`IsPassword=True` 的控件（`IUIAutomationElement::get_CurrentIsPassword`）不记录键入内容：session 里 `text` 为空、`selector.secret` 为 `true`、`result` 里的值被替换成 `<secret>`；固化时自动参数化成 `{{secret_1}}` 这样的占位参数。
- **分享 adapter 前 `--redact-defaults`**。它抹掉未参数化的文本值，并把参数默认值置空；配合 `--parametrize` 一起用，产物里就不再有具体数据。
- **用完可删**。session 只是一次录制的工作稿，固化出 adapter 之后可以直接删除，`rm` 掉不影响已生成的 adapter。

## 已知限制

- **只录定位信息，不录时序**。录制器不会记"等 300ms"，需要等的地方手动加 `wait` 步。
- **不录鼠标轨迹与真实键入过程**。`set_text` 走 ValuePattern 时根本没有键入动作，录制器记的是"这一步设置成了什么"，不是"用户怎么敲的"。
- **UWP 应用要先等就绪**。计算器、设置这类 UWP 应用，PLM 挂起状态下内容树可能只有外壳节点，此时录下来的每一步都是 `CONTROL_NOT_FOUND`。先手动把窗口点开、等界面画出来再录（写 adapter 时同理，参考 `scripts/compat_suite.py` 里的就绪轮询）。
- **交互循环是加餐不是主线**。`--record` + 现有 CLI 已经覆盖主流程；`record` 交互模式只是省几次敲命令。
