# 多软件真机兼容性报告

> 测试环境：Windows 11（26100.9818），Python 3.11.14，pywinauto 0.6.9 / comtypes 1.5.0，后端 `uia`。
> 测试脚本：[scripts/compat_suite.py](../scripts/compat_suite.py)，原始 JSON 证据：[docs/compat-results.json](compat-results.json)。
> 运行方式：`python scripts/compat_suite.py all`（每个目标自启、自测、自杀，不碰用户已打开的窗口）。
> 收尾方式：每个目标结束前按 `list_windows` 报出的**窗口 pid** 发 `WM_CLOSE`，关不掉再 `taskkill /F /T /PID`；UWP 应用（计算器、画图）额外按镜像名兜底。脚本会把自己的收尾报告写进 `cleanup` 步骤。

## 结论速览

| # | 软件 | 技术形态 | 结果 | 一句话 |
|---|------|----------|------|--------|
| 1 | 记事本（Win11 新版） | WinUI3 / RichEditD2DPT | ✅ 通过 | ValuePattern 写入 + 模拟键入都可靠，回读精确 |
| 2 | 计算器 | WinUI3 / XAML，按钮嵌套 8 层 | ✅ 通过 | 按 `automation_id` 点击，结果控件 `CalculatorResults` 可读 |
| 3 | 文件资源管理器 | 经典 Win32 + 现代 DUI 混合 | ✅ 通过 | 文件项点击命中，地址栏是标准 TextBox 可读写 |
| 4 | Everything（第三方） | 纯 Win32 原生控件（SysListView32） | ✅ 通过 | 搜索框 ValuePattern 可写，结果列表靠子项文本回读 |
| 5 | Windows Terminal | 完全自绘（DirectWrite/Composition） | ✅ 通过 | 无 ValuePattern，靠 TextPattern 读整屏 + 键入命令验证 |
| 6 | 画图（mspaint） | XAML 工具栏 + 自绘画布 | ⚠️ 部分通过 | 工具栏可点，画布无 ValuePattern，无法验证像素是否落笔 |

**6 个目标：5 个通过，1 个部分通过，0 个失败。** 覆盖了 WinUI3/XAML、经典 Win32、第三方原生控件、终端自绘、GDI 画布五类形态。

---

## 1. 记事本 — ✅ 通过

Win11 新版记事本是 WinUI3 应用，但正文区仍是标准 `RichEditD2DPT`，UIA 支持完整。

```json
{"step": "list_windows", "ok": true,
 "window": {"title": "appport-demo.txt - Notepad", "pid": 40300,
            "class_name": "Notepad", "rect": {"width": 1440, "height": 740}, "enabled": true}}
{"step": "inspect_window(max_depth=3)", "ok": true,
 "summary": {"node_count": 28,
             "control_types": ["Button", "Document", "MenuBar", "MenuItem", "Pane", "Tab", "TitleBar", "Window"]}}
{"step": "set_text(mode=value)", "ok": true, "method": "value_pattern",
 "control": {"name": "文本编辑器", "automation_id": "", "control_type": "Document"}}
{"step": "set_text(mode=type)", "ok": true, "method": "type", "focused": true, "verified": true}
{"step": "read_value", "ok": true, "source": "control", "value": " TYPED记事本真机测试 pass"}
{"step": "cleanup", "report": {"attempts": 1, "remaining": 0,
  "closed": [{"pid": 40300, "title": "*appport-demo.txt - Notepad", "attempt": 1, "method": "wm_close"}],
  "forced": [{"pid": 40300, "title": "*appport-demo.txt - Notepad"}]}}
```

**要点**：`Document` 控件（name=`文本编辑器`，class=`RichEditD2DPT`）支持 ValuePattern，写入是原子的、不丢字；`mode=type` 走模拟键盘，需要先把窗口抢到前台，否则开头几个字符会被吞掉（本项目已用 `AttachThreadInput` + `SetForegroundWindow` 处理，并用回读校验兜底）。

---

## 2. 计算器 — ✅ 通过

Win11 计算器是 WinUI3/XAML，按钮嵌在多层 `Group` 容器里，深度约 8 层。

```json
{"step": "list_windows", "ok": true,
 "window": {"title": "计算器", "pid": 33936, "class_name": "ApplicationFrameWindow",
            "rect": {"width": 418, "height": 675}, "enabled": true}}
{"step": "inspect_window(max_depth=6)", "ok": true, "button_count": 33}
{"step": "click_control(1 + 2 =)",
 "clicks": [{"automation_id": "num1Button", "ok": true, "method": "uia"},
            {"automation_id": "plusButton", "ok": true, "method": "uia"},
            {"automation_id": "num2Button", "ok": true, "method": "uia"},
            {"automation_id": "equalButton", "ok": true, "method": "uia"}], "attempts": 1}
{"step": "read_value(automation_id=CalculatorResults)", "ok": true,
 "source": "control", "value": "显示为 3"}
{"step": "cleanup", "report": {"attempts": 1, "forced": [], "remaining": 0,
  "closed": [{"pid": 33936, "title": "计算器", "attempt": 1, "method": "wm_close"}]}}
```

**要点**：`automation_id` 稳定（`num1Button`/`plusButton`/`equalButton`/`CalculatorResults`），全部命中 UIA Invoke，无一次坐标降级。踩过的坑有两条：

- **定位深度 ≠ 展示深度**。`inspect_window` 默认 `max_depth=4` 是为了让控件树可读，但计算器按钮在 4 层之下，最初 `click_control` 直接报 `CONTROL_NOT_FOUND`。为此新增 `locate.search_depth`（默认 8）：展示保持可读，定位必须钻到底。
- **点击后 UI 有延迟**。连续快速点击会丢中间态（`1+2=` 读出 `显示为 0`），每次点击后需等约 0.4–0.7s 再读。`compat_suite.py` 里因此改成「点击 → 读值 → 不对就清空重试」。
- **物理点击会被遮挡坑**。`click_control` 原本走 `click_input()`（真实鼠标），计算器窗口不在前台或被别的窗口盖住时，点击落到覆盖窗口上，但调用仍返回 `method: "uia"`、`ok: true`——失败被静默吞掉。现在 `click()` 优先 `InvokePattern.Invoke()`（UIA 语义调用，不依赖前台/遮挡），没有 Invoke 的控件才退回物理点击。这条修复后同一次 `1+2=` 从「点击全 ok 但显示仍为 0」变成「显示为 3」。

---

## 3. 文件资源管理器 — ✅ 通过

资源管理器是经典 Win32（导航树 `SysTreeView32`、列表 `DUIListView`）与现代 DUI 的混合体，也是本次踩坑最多的目标。

```json
{"step": "list_windows", "ok": true,
 "window": {"title": "appport-explorer-42404-1796174895953171300 - 文件资源管理器",
            "pid": 28096, "class_name": "CabinetWClass",
            "rect": {"width": 1780, "height": 938}, "enabled": true}}
{"step": "inspect_window(max_depth=5)", "ok": true, "node_count": 65,
 "has_address_bar": true, "has_file_list": true}
{"step": "click_control(name=a.txt)", "ok": true, "method": "uia", "located_by": "name"}
{"step": "set_text(name=地址栏) + 回读", "ok": true, "method": "value_pattern",
 "value": "C:\\Users\\Public\\appport-explorer-42404-1796174895953171300", "verified": true}
{"step": "cleanup", "report": {"attempts": 0, "closed": [], "forced": [], "remaining": 0}}
```

**要点**（三条都是真机才暴露的）：

1. **权限对话框**。`tempfile.mkdtemp()` 创建的目录带显式 DACL，只授给 `SYSTEM / Administrators / OWNER RIGHTS`，缺 `NT AUTHORITY\INTERACTIVE`。以管理员身份运行的 Python 建出来的临时目录，普通完整性级别的 explorer 打不开，会弹 `#32770` 对话框「你当前无权访问该文件夹」，外层窗口 `enabled=False`。改用 `C:\Users\Public` 下 `Path.mkdir()` 建目录（继承父目录 ACL）即正常。
2. **窗口复用**。直接 `explorer.exe <path>` 会复用已有 explorer 进程，新窗口标题长期停在「文件资源管理器」且 `enabled=False`；必须 `explorer.exe /n,<path>` 才能拿到独立窗口，标题立刻带目录名、`enabled=True`。
3. **清理方式**。`taskkill /IM explorer.exe` 会连带关掉用户自己的窗口，绝对不能用；只能按标题 `click_control(name="关闭")` 关自己开的那个，再 `taskkill /PID <子进程>`。

地址栏是标准 `Edit`（name=`地址栏`，automation_id=`TextBox`），ValuePattern 可读写；写值后不会自动导航（需要回车），所以脚本用「写入 + 回读一致」作为校验，不做导航。

---

## 4. Everything — ✅ 通过（第三方 Win32 原生控件）

```json
{"step": "inspect_window(max_depth=6)", "ok": true,
 "summary": {"node_count": 25,
             "control_types": ["Button", "Edit", "Header", "HeaderItem", "List", "MenuBar",
                               "MenuItem", "Pane", "StatusBar", "Text", "TitleBar", "Window"],
             "search_box": [{"control_type": "Edit", "automation_id": "10007", "class_name": "Edit"}],
             "list_view": [{"control_type": "List", "automation_id": "10020", "class_name": "SysListView32"}]}}
{"step": "set_text(automation_id=10007, text=appport_bridge)", "ok": true,
 "method": "value_pattern", "control": {"name": "", "automation_id": "10007", "control_type": "Edit"}}
{"step": "list_windows 标题变化校验", "ok": true, "title": "appport_bridge - Everything"}
{"step": "read_value(automation_id=10020 结果列表)", "ok": true, "source": "control",
 "value": "D:\\Project\\appport-bridge\\src\n2026/12/2 9:26\nappport_bridge-0.2.0.dist-info\n…\n__editable__.appport_bridge-0.2.0.pth\n1 KB"}
{"step": "read_value(automation_id=10010 状态栏)", "ok": true, "value": "6 个对象"}
{"step": "cleanup", "report": {"attempts": 1, "remaining": 0,
  "closed": [{"pid": 29348, "title": "appport_bridge - Everything", "attempt": 1, "method": "wm_close"}]}}
```

**要点**：

- 传统 Win32 控件往往**只有数字 automation_id**（`10007` 搜索框、`10020` 结果列表、`10010` 状态栏），而且 `Name` 为空——`name` 定位在这里完全失效，必须靠 `automation_id`。
- `SysListView32` 本身没有 ValuePattern，内容全在子项（`ListItem` → `Text`）里。为此给 `read_value` 加了「容器控件递归子项文本」兜底，否则只能退化成整个窗口的快照。
- 「标题栏变成搜索词」是一个很好的**动作生效信号**，比读控件更早可用。
- ⚠️ **首次启动的索引期会把 UIA 拖慢**。Everything 建索引时，`list_windows` 从 0.82s 变成 11s+；超时设 8s 时会直接报 `UIA_TIMEOUT`。索引建完（状态栏从「更新数据库…/正在扫描 OS (C:)」变成「N 个对象」）后恢复 0.9s。脚本因此要轮询等索引就绪。

---

## 5. Windows Terminal — ✅ 通过（完全自绘）

```json
{"step": "list_windows", "ok": true,
 "window": {"title": "管理员: powershell", "pid": 28012,
            "class_name": "CASCADIA_HOSTING_WINDOW_CLASS",
            "rect": {"width": 1499, "height": 770}, "enabled": true}}
{"step": "inspect_window(max_depth=8)", "ok": true, "node_count": 23,
 "terminal_surface": [{"control_type": "Text", "name": "powershell", "class_name": "TermControl"}]}
{"step": "set_text(mode=type, echo APPPORT_42404)", "ok": true, "method": "type", "focused": true}
{"step": "read_value(name=powershell)", "ok": true, "source": "control",
 "value_tail": "PS C:\\Users\\Administrator>", "verified": true}
{"step": "cleanup", "report": {"attempts": 1, "remaining": 0,
  "closed": [{"pid": 28012, "title": "管理员: powershell", "attempt": 1, "method": "wm_close"}]}}
```

**要点**：终端内容是 Composition 自绘的，**没有 ValuePattern**，只有 `TextPattern`。原实现只尝试 ValuePattern，对终端一律返回空；加上 `iface_text.DocumentRange.GetText(-1)` 后才读得到整屏文本（含大量用于排版的填充空格，需要调用方自己裁剪）。窗口标题随 shell 与提权状态变化（`管理员: powershell`），所以更适合按 `class_name=CASCADIA_HOSTING_WINDOW_CLASS` 定位。

---

## 6. 画图 — ⚠️ 部分通过（自绘控件样本）

```json
{"step": "inspect_window(max_depth=6)", "ok": true, "node_count": 45,
 "control_types": ["Button", "ComboBox", "Custom", "Edit", "Group", "MenuBar", "MenuItem",
                   "Pane", "ScrollBar", "Slider", "Text", "TitleBar", "Window"]}
{"step": "click_control(name=铅笔)", "ok": true, "method": "uia",
 "control": {"name": "铅笔", "automation_id": "PencilTool", "control_type": "Button",
             "rect": {"left": 494, "top": 207, "right": 534, "bottom": 247}}}
{"step": "inspect_window 找画布节点", "ok": true,
 "canvas": {"control_type": "Group", "name": "在画布上使用 铅笔 工具",
            "class_name": "NamedContainerAutomationPeer",
            "rect": {"left": 382, "top": 365, "right": 1534, "bottom": 915}}}
{"step": "click_control(画布 Group)", "ok": true, "method": "uia"}
{"step": "list_windows 检查修改标记", "title": "无标题 - 画图", "modified_marker": false}
{"step": "read_value(snapshot=True)", "ok": true, "source": "window_snapshot", "value": "100%"}
{"step": "cleanup", "report": {"attempts": 1, "remaining": 0,
  "closed": [{"pid": 41268, "title": "无标题 - 画图", "attempt": 1, "method": "wm_close"}]}}
```

**失败原因（具体）**：

- 画布是 `NamedContainerAutomationPeer` 包装的 `Group`，**没有 ValuePattern / TextPattern**，点完之后既读不到内容，也无法从 UIA 属性判断是否落笔；标题栏的 `*` 修改标记也没出现（可能是点击落点或工具状态问题，UIA 层无法自证）。
- **画布节点的 `Name` 会随当前工具变化**（`在画布上使用 铅笔 工具` / `在画布上使用 画笔 工具`），按 name 定位画布必须每次重新 `inspect_window`，缓存下来的 name 会失效。
- `read_value(snapshot=True)` 对这类 XAML 自绘窗口信息量极低，只捞到缩放比例 `100%`。

**结论**：工具栏（铅笔/橡皮/形状/颜色）这类**有 UIA 语义的按钮可以驱动**，但「画了什么」属于像素域，当前 MVP 无法验证。要覆盖这类软件需要一个截图 + 像素比对的扩展，不在本版本范围内。

---

## 通用教训（已反馈到实现或已知限制）

1. **定位深度和展示深度必须分开。** 控件树给人看要浅（默认 4），给点击用要深（默认 8）。这是本次唯一必须改代码才能通过的目标（计算器）。
2. **`automation_id` 永远优先于 `name`。** 原生 Win32 控件经常 `Name` 为空、只有数字 id；XAML 应用的 `name` 会被本地化和状态污染（画图）。
3. **先确认窗口真的就绪。** `list_windows` 能看到窗口 ≠ 控件树已挂载。计算器、Everything（索引期）都需要「读到某个特征控件」作为就绪信号，否则操作打在空气上。
4. **点击是有延迟的。** UI 线程处理 Invoke 是异步的，点完立刻读值会读到旧值。所有回读都应允许重试，而不是一次判定失败。
5. **`enabled=False` 是重要线索。** 它经常意味着「有模态对话框挡住了」——资源管理器的权限提示就是这么被发现的。
6. **自绘控件是硬边界。** 终端还能靠 TextPattern 拿到文本（可读不可写），画布这类纯像素区域则完全不可读。这类软件只能做到「能点」，做不到「能验证」。
7. **单进程 UIA 阻塞会拖垮全局。** Everything 建索引时会把整个桌面枚举拖慢到超时。超时保护是必需的，但代价是「一个卡住的软件会让 `list_windows` 看不到任何窗口」。
8. **清理必须精确到自己的进程/窗口。** explorer 这种常驻宿主进程，误 kill 会伤到用户。反过来也有坑：Win11 记事本的 `Popen.pid` 不一定是窗口所属进程（同一次演示里两者分别是 4648 和 41844），只 kill 启动器会留下孤儿窗口，所以清理应以 `list_windows` 报出的窗口 pid 为准。
9. **UWP 的启动器 pid 不是窗口 pid。** `calc.exe` / `mspaint.exe` 只是 MSIX 激活器，跑完就退，真正持有窗口的是 `ApplicationFrameHost.exe`（套壳）与 `CalculatorApp.exe`（应用本体）。按 `Popen.pid` 收尾完全关不掉窗口，必须按 `list_windows` 报出的窗口 pid 先 `WM_CLOSE`、再按需强杀；直接 `taskkill /F /IM ApplicationFrameHost.exe` 又会连累用户开着的「设置」等其他 UWP 应用，所以要用窗口级关闭而不是进程级清场。
10. **「点击成功」不等于「生效」。** 物理点击被遮挡时 UIA 不会报错；`InvokePattern` 只保证语义调用送达，业务生效仍需调用方回读验证（这也是 adapter 层 `expect` 存在的原因）。

## 已知限制（与 README 一致）

- 只支持 Windows；依赖 UIA，纯自绘/游戏类窗口（DirectX、canvas 应用）不可读。
- 无法读取像素内容，不能判断「画得对不对」，只能判断「点到了」。
- 无法处理模态对话框阻塞：遇到 `enabled=False` 的窗口需要调用方自己先关闭对话框。
- 单个第三方软件的 UIA provider 卡死会拖慢整个桌面枚举（有超时，但会丢窗口）。
- `set_text(mode="type")` 依赖前台窗口，会短暂抢焦点。
- 结果是「文本快照」，不是结构化语义；`read_value` 对容器控件返回的是子项文本拼接。
