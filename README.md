# macbridge — 把豆包 / WorkBuddy（macOS）接成 Orca 的 agent

两座 ACP 桥，共用一套中立的 CDP 基座（`acp_base.py`）：

| 桥 | 接法 | 特点 |
| --- | --- | --- |
| `doubao_mac_acp.py` | 豆包桌面版（原生壳 + 内嵌 Chromium） | 每会话一个独立窗口；DOM 取答案；模型/强度可切 |
| `workbuddy_mac_acp.py` | WorkBuddy（Electron） | 单窗口靠侧栏切会话；DB 判状态 + JSONL 取答案 |

原理都是**不调 API，用 CDP 操作那个已登录的窗口**。下面每条都是实测结论。

## 文件

| 文件 | 作用 | 行数 |
| --- | --- | --- |
| `acp_base.py` | 中立基座：CDP 连接、页面操作、DOM→Markdown、回环 HTTP | 230 |
| `ws_client.py` | 极简 WebSocket 客户端（零依赖，只够 CDP 用） | 132 |
| `doubao_mac_acp.py` | 豆包桥：ACP + 每会话独立窗口 + 模型/强度 | 997 |
| `workbuddy_mac_acp.py` | WorkBuddy 桥：ACP + 单窗口会话切换 + DB/JSONL | 724 |
| `acp_smoke.py` | 模拟 Orca 的 ACP 客户端（可切模型/强度、测 load 与并发） | 300 |
| `smoke.sh` | 冒烟用例脚本：两座桥各一组场景，自动判通过 | 90 |
| `orca_agent_command.py` | 读写 Orca 的 `agentCmdOverrides` | 111 |

无第三方依赖，系统自带的 python3 即可。

## 安装与使用

### 1. 环境要求

- macOS（Intel / Apple Silicon 均可）
- **Python 3.9+**，用系统自带的 `/usr/bin/python3` 就行，**不需要 pip 安装任何东西**
- 已安装并登录：`/Applications/Doubao.app`、`/Applications/WorkBuddy.app`（按需）
- Orca 1.4.x

### 2. 放文件、给执行权限

把整个 `macbridge/` 目录放到任意位置（下面以
`~/project/orca/orca-acp-workbuddy-doubao` 为例），然后：

```bash
cd ~/project/orca/orca-acp-workbuddy-doubao
chmod +x doubao-mac-acp workbuddy-mac-acp acp_smoke.py
```

### 3. 先自检（不经过 Orca）

```bash
./doubao-mac-acp --check
./workbuddy-mac-acp --check
```

预期输出里能看到「编辑器：True」「模型按钮：自动 | 低」这类信息。

- 豆包首次运行会自动生成**独立 profile**：`~/Library/Application Support/doubao-bridge`
  （约 42MB，从你真实 profile 里只复制登录态；和你平时用的豆包互不干扰）。
- WorkBuddy 需要带调试端口运行；桥会自己用
  `--remote-debugging-port=9223` 把它拉起来，你不用手动开。

### 4. 在 Orca 里挂上（手工配置，推荐）

Orca 支持按 agent 覆盖启动命令。**建议手工改**，不要用脚本写它的设置库：

> 原因：Orca 退出时会拿内存里的设置整份覆盖 `profile-state.db`
> （实测 revision 201 → 221）。脚本写入的内容会被悄悄冲掉，
> 而手工改是 Orca 自己保存的，不会有这个问题。

步骤：

1. 打开 Orca 的 **设置 → Agents**（智能体列表）。
2. 选一个**启动参数正好是 `--acp`** 的空闲槽位。已经查过 Orca 1.4.310 内置规格，
   可以直接指定：

   | 桥 | 推荐槽位 | 内置 id | 启动 args | 模型发现 |
   | --- | --- | --- | --- | --- |
   | 豆包 | Qoder CLI China | `qoder-cn` | `["--acp"]` | `命令 --list-models` |
   | WorkBuddy | **Qwen Code** | `qwen-code` | `["--acp"]` | `命令 --list-models` |

   **为什么不能选 Cline**：Orca 1.4.310 里 `cline` 的模型发现被写死成
   `modelDiscovery: {kind:"unavailable", reason:"Cline lists its models only inside a session it cannot delete"}`，
   Orca 根本不会去探测，所以 Cline 永远列不出模型、也就没法选中。这不是桥的问题。
   同理，`kilo`/`mimo-code` 虽然也是 `kind:"command"`，但它们的探测参数是 `models --verbose`，
   不是 `--list-models`，也不适配。

   两个桥各占一个槽位，不能共用。挑选依据（都来自 Orca 打包的 agent 规格）：
   `qoder-cn` / `cline` / `codebuddy` / `copilot` / `aug` / `qwen-code` 内置就是 `--acp`；
   `gemini` 是 `["--acp","--approval-mode","default"]`（多两个参数，桥能忽略，但不如前几个干净）。

   **不要选**：
   - `cline`：模型发现是 `kind:"unavailable"`，永远空的；
   - `kimi`：模型发现方式不同，且启动参数是 `acp`（桥能兼容，但不建议）；
   - `dsh` / `kiro`：带 `ignoreAgentCommandSetting`，改了 Command 也不生效。

   > Orca 探测模型的方式是执行 `命令 --list-models` 并解析「名称 (id)」格式的输出，
   > 所以两座桥都实现了这个参数（id 用 slug，切模型时再映射回显示名）。
3. 把该 agent 的 **Command** 改成可执行入口的绝对路径：

   ```
   /Users/<你>/project/orca/orca-acp-workbuddy-doubao/doubao-mac-acp
   /Users/<你>/project/orca/orca-acp-workbuddy-doubao/workbuddy-mac-acp
   ```

   参数保持 `--acp` 不动。
4. 保存，然后**完全退出 Orca 再打开**（设置只在启动时加载）。
5. 新建 bot，agent 选刚才那个槽位，发一句话验证：
   - 豆包：模型下拉会出现 19 个模型、强度 4 档；
   - WorkBuddy：模型下拉 25 个。

**注意**：槽位在界面上的名字仍是原来的 agent 名（如 "Qoder CLI China"）。
bot 本身可以改名，但灰色的类型行不会变；要连类型名一起改得动 Orca 的显示名文件，
每次升级都要重做，不划算。

**回滚**：把 Command 清空即可，其它设置不受影响。

### 5. 冒烟测试

**一键跑用例（推荐）**：

```bash
./smoke.sh              # 两座桥都跑
./smoke.sh doubao       # 只跑豆包
./smoke.sh workbuddy    # 只跑 WorkBuddy
```

每个用例结束会通过 ACP 发 `session/delete`，让桥把自己那个窗口关掉——否则跑一轮
冒烟会留下十几个豆包窗口。想保留窗口加 `--keep-windows`。

每个用例打印 ✅/❌ 和耗时，失败会附上最后几行输出；全过退出码 0。实测：

```
豆包     9/9 通过（自检、单轮、两轮上下文、切模型、付费拦截、切强度、load 恢复、取消、并发）
WorkBuddy 7/7 通过（自检、单轮、两轮上下文、切模型、load 恢复、取消、并发）
```

**单条命令（`acp_smoke.py`）**：

| 参数 | 作用 |
| --- | --- |
| `问题1 [问题2 …]` | 同一会话依次追问 |
| `--bridge <路径>` | 换桥（默认豆包） |
| `--model <名字>` / `--effort <档位>` | 先切模型/强度，再问；会校验是否真的生效 |
| `--load <轮次>` | 在第 N 轮开始前做一次 `session/load`，验证上下文能否恢复 |
| `--parallel <N>` | 开 N 个独立桥进程并发问，验证互不干扰 |
| `--cancel-after <秒>` | 发出后 N 秒取消 |
| `--timeout <秒>` | 单轮超时（默认 300） |
| `--json` | 只输出 JSON 结果 |
| `--allow-empty` | 答案为空也算通过（取消类用例） |
| `--allow-config-fail` | 配置切换未生效也算通过（测「付费模型被拦截」） |
| `--keep-windows` | 用例结束后**不**关窗口（默认会发 `session/delete` 让桥关窗） |

例子：

```bash
./acp_smoke.py "1+1？只回答数字。"
./acp_smoke.py --model "豆包 2.1 Lite" "2+2？"          # 切模型再问
./acp_smoke.py --load 1 "记住 4242" "刚才的数字？"        # 中途 load，验证上下文
./acp_smoke.py --parallel 2 "4+4？"                    # 两个会话并发
./acp_smoke.py --bridge workbuddy_mac_acp.py --model "GLM-5.3-Flash" "1+1？"
```

退出码：0 全过；3 有答案为空或配置没生效。

### 6. 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| 提示「窗口是不是被最小化了」 | 豆包/WorkBuddy 窗口被最小化后停止渲染，输入会落空；把窗口放出来（不用激活） |
| 豆包模型切不过去 | 付费模型会弹「开通/额度」对话框，桥会按 Esc 取消并回报，不会误开通 |
| WorkBuddy 多个 bot 抢界面 | 一个窗口只能串行，桥用 `workbuddy_ui.lock` 排队；新建会话时不要和别的 bot 同时发 |
| 日志在哪 | 豆包：`doubao_bridge.log` / `doubao_app.log`；WorkBuddy：`workbuddy_bridge.log` / `workbuddy_app.log` |
| 想清残留窗口 | `./doubao-mac-acp --close-windows`（只关桥自己 profile 的窗口） |

### 7. 可选：命令行改 Orca 设置（不推荐）

`orca_agent_command.py` 可以直接改 Orca 的 `agentCmdOverrides`（带 revision 和
`content_hash = sha256(payload)` 校验）：

```bash
python3 orca_agent_command.py --check     # 看当前覆盖项
python3 orca_agent_command.py --set       # 把 qoder-cn 指向 doubao-mac-acp
python3 orca_agent_command.py --clear     # 回滚
```

它必须在 **Orca 完全退出时**执行，否则会被 Orca 的保存覆盖。日常装一次的话，
还是用上面第 4 节的手工方式更稳。


## 在 Orca 里挂上（摘要）

完整步骤见上面「安装与使用」第 4 节。要点：**手工改** Orca 里某个 args 为 `--acp`
的 agent 槽位的 Command，指向本目录的 `doubao-mac-acp`，保存后重启 Orca。
不要用脚本写它的设置库——Orca 退出时会整份覆盖。

## 窗口归属：一个会话一个窗口，重启后复用

这是 Windows 版 `dbask.py` 里的 `own_window()` / `bridge_windows\` 那套，mac 版照搬：

- **登记表** `doubao_windows.json`：`会话键 -> {targetId}`；
- **`window.name` 兜底**：`targetId` 失效（浏览器重启过）时，按窗口名
  `orca-mac-bridge:<会话键>` 把窗口认领回来；
- 两样都没有才新建窗口，新建后立刻写入 `window.name` 和登记表；
- `session/load` 也走同一套 —— 所以同一个 Orca 会话不会「旧窗口还在又多开一个」，
  而且豆包那边的对话上下文是延续的（实测：先让它记住 42，桥进程退出后 load 再问，答 42）；
- **桥退出时不再关窗口**：窗口属于会话，留给下一个桥进程复用；要清残留用
  `--close-windows`。
- `session/delete` 会关掉对应窗口并从登记表删除。

### 豆包会自己把窗口重置成「新任务」

实测：把一条对话晾一会儿，豆包会把窗口导航回 `chrome://doubao-chat/chat`（新任务页）。
此时**编辑器还在，内容已经换成新话题** —— 只看「编辑器在不在」会误判成页面丢失，
进而新建窗口，于是同一会话的追问就变成了新话题。

还有一个坑：刚发出去时 URL 里的 id 形如 `local_2110410216941228`，是**临时 id**，
导航回去是空的；持久 id（一串数字）要等豆包处理完才出现。

现在的做法：

1. 每轮**答完后**再记一次 URL，并且只用持久 id（临时 id 不覆盖持久 id）；
2. 每轮开始先比对 `location.href`，不是原来那条对话就 `Page.navigate` 跳回去；
3. 导航后校验 `md-box-root` 数量，为 0 就记一条 `WARN ... id 可能已失效`；
4. 只有窗口真的没了才新建，且新建后也会导航回原对话。

实测：把页面重置成新任务页后追问，仍能答出上一轮让它记住的数字。

## macOS 上必须知道的五件事

1. **豆包不是 Electron**：它是原生壳 + 内嵌 Chromium。壳会把命令行参数丢掉，所以
   不能给它传 `--remote-debugging-port`；要绕过壳直接起
   `Doubao.app/Contents/Helpers/Doubao Browser.app/Contents/MacOS/Doubao Browser`，
   并带 `--saman-from-chat=<活着的 pid>`（否则它会把自己交回壳重启，参数丢失）。
2. **父进程要活着**：`--saman-from-chat` 指向的进程一死，浏览器就退出。桥用
   `sleep 86400` 做这个「保管人」，两者都用 `start_new_session=True` 脱离父进程。
3. **启动不建窗口、不抢焦点**：启动命令**不要**带 URL 位置参数（带了会在启动瞬间建窗口并
   抢焦点）。窗口一律用
   `Target.createTarget({newWindow: true, background: true})` 创建 —— 可见、正常大小，
   但不抢用户焦点。

   启动参数里还固定带了 `--no-startup-window`、`--no-first-run`、
   `--disable-session-crashed-bubble`、`--hide-crash-restore-bubble`：不加的话，
   浏览器冷启动时会按上次会话恢复出一个 `new-tab-page` 窗口（实测会莫名其妙
   弹一个窗口出来）。
4. **每条会话一个窗口**：后台标签页不渲染、收不到输入事件。所以不能把多会话做成多标签页，
   必须多窗口。
5. **headless 不可用**：页面能加载、能输入、能截图，但**登录态丢失**（页面出现「登录」），
   发出去的消息收不到回答。**最小化也不可用**：页面停止渲染，输入和答案全丢。

## 排版：从 DOM 还原 Markdown

豆包把回答渲染成 DOM，**直接读 `innerText` 会丢掉所有排版**（标题、列表、表格、代码块
全变成纯文本）。Windows 版也踩过同一个坑（`PITFALLS.md` 第 38 条）。

桥里带了一个 DOM → Markdown 转换器（`Page._MD_JS`），处理 h1-h6 / p / br / strong /
em / del / code / pre / a / ul / ol / li / blockquote / hr / table / img。
判定「答完没有」仍用纯文本，回传给 Orca 用 Markdown；中途格式变化导致前缀对不上时，
按公共前缀补差，不会重复输出。

## 与正在用的豆包并存

可以。桥用**独立的 profile 目录**（默认 `~/Library/Application Support/doubao-bridge`），
和你正在运行的那个豆包互不干扰 —— 实测两边同时跑，桥这边照常问答。

### 空间：为什么需要副本，以及它到底占多少

副本不是「必须」，是**并存的代价**：同一个 `--user-data-dir` 不允许两个浏览器进程
同时用。实测：豆包应用在跑的时候，再拿它的目录起一个带调试端口的浏览器，会直接打印
`正在现有的浏览器会话中打开。` 然后退出，端口根本不会起来。

注意区分：**豆包应用 + 它自己拉起的浏览器**是同一个实例，当然不冲突；
桥要的是**第二个浏览器进程**，冲突就发生在这里。

首次只复制登录态那一小撮文件（`PROFILE_ITEMS`：Local State、Cookies、Local Storage、
IndexedDB、WebStorage、Service Worker、saman_shell_* 等），约 **42MB**。

应用还会往 profile 里解压自己的运行时（`sandbox_runtime` 436M、
`Default/connector_runtime` 212M、`Default/sandbox_envs_dir` 144M… 合计约 800MB），
放任不管会涨到 **930MB**。

所以默认会把这几类目录**用符号链接指向真实 profile 里那一份**（`LINKABLE`）——
它们与登录态无关，共享即可。实测共享后跑完整轮问答，profile 稳定在 **107MB**。

还提供了两个开关：

```bash
python3 doubao_mac_acp.py --relink    # 补建/修复运行时链接，再清一遍可再生的缓存
python3 doubao_mac_acp.py --prune     # 只清缓存（929M → 约 100M，下次启动慢 10~20 秒）
python3 doubao_mac_acp.py --close-windows   # 关掉残留的可见窗口（浏览器进程保留）
```

共享运行时的代价：两个进程会读同一份文件。它们基本是只读的解压产物，实测正常；
但如果豆包在**运行中自我更新**，那一刻两边同时在用同一个目录，理论上可能互相影响。
更保险的用法是：应用更新完之后，跑一次 `--relink`。

想**零额外占用**：退出豆包，把 profile 指向真实目录再用桥（两者不能同时跑）：

```bash
DOUBAO_PROFILE="$HOME/Library/Application Support/Doubao" python3 doubao_mac_acp.py --acp
```

如果精简 profile 万一没带上登录态（页面显示「登录」），删掉 profile 目录，用
`DOUBAO_PROFILE_FULL=1` 重跑一次即可整份复制兜底。

## 豆包侧 DOM 契约（2.39.22 / Chromium 147 实测）

| 用途 | 选择器 |
| --- | --- |
| 输入框 | `.ProseMirror` |
| 发送键 | `[data-testid="chat_input_send_button"]`（有内容时才挂载） |
| 停止键 | `[data-testid="chat_input_local_break_button"]`（生成中才挂载，是个 div） |
| 模型/强度按钮 | `[data-testid="chat_input_action_model"]`，文字两行：模型 / 强度 |
| 助手消息 | `[class*="receiveMessage"]` |
| 用户消息 | `[class*="sendMessage"]` |
| 正文（唯一正确取法） | `.md-box-root` —— 气泡 innerText 会混进「免费」「今天 23:45」 |
| 新工作任务 | `[data-testid="create_office_task_button"]` |

两个坑：
- **模型菜单要滚动**：列表 19 项，目标项可能在可视区外。必须先 `scrollIntoView`，
  再用 `elementFromPoint` 做命中校验，校验不过就不点（否则点空、菜单关闭、什么都没发生）。
- **换模型会连带改推理强度**（实测 `自动|低` → `MiMo V2.6 Flash|高`），切完必须重读按钮。

## 与 Windows 版的功能差距

已实现：ACP 会话、一轮/多轮问答、流式增量、首轮常驻设定注入、模型与推理强度切换、
中途按停、会话结束关窗。

未实现（有意留白）：

- **发件人识别**（Windows 版的 `_mail_sender` / `typed_by_host`）—— 需要读 Orca 的
  `profile-state.db`，路径与 Windows 不同。
- **排队/合并/优先级**（`_TurnGate`）—— 单 bot 场景不需要，多 bot 同时用一个窗口才需要。
- **模型清单现读**：现在是写死的实测清单（`FALLBACK_MODELS`），升级豆包后可能过期；
  应改成打开菜单现读并缓存。
- **消息合并、内容审核识别、超时重问**等 Windows 版积累的边界处理。
- **Orca 侧登记**：要在 Orca 1.4.310 的下拉框里出现，还得改它的 `app.asar`
  （`out/shared/agent-launch/catalog/` 那几个文件），这一步没做。

## 已知不精确处

- 模型按钮只显示一行时（选「自动」），读不到强度，桥会退回默认档「自动」。
- 首轮设定只截断到 3000 字注入，没有像 Windows 版那样落文件指路。
- 一个桥进程管一个浏览器；多个 bot 会各自建窗，但共用同一个浏览器端口。

## 豆包（macOS）

`doubao_mac_acp.py` + 入口 `doubao-mac-acp`。

**每会话一个独立窗口**（后台打开、不抢前台），答案从 DOM 取；模型/强度可切，付费模型会被拦下。

```bash
./doubao-mac-acp --check
./acp_smoke.py "1+1 等于几？只回答数字。"
```

### 关键机制

| 用途 | 做法 |
| --- | --- |
| 建窗 | `Target.createTarget(newWindow=true, background=true)`；**不要设负坐标**——离屏窗口的弹层不渲染，模型菜单会打不开 |
| 窗口归属 | `doubao_windows.json` 记 `{targetId, url}`；桥重启复用、窗口丢了导航回原对话 |
| 输入 | `.ProseMirror` + `chat_input_send_button` |
| 取答案 | 最后一个 `.md-box-root` 就是整段回答（实测 1102 字完整）；生成结束 + 正文静止 2.5 秒判定完成 |
| 模型/强度 | 见下 |

### 模型与强度

菜单结构：`[role="menuitem"]`，文本是「模型名 倍率」，当前项带 `data-model-selected="true"`；
强度在「推理强度」子菜单里。

四个坑（都实测踩过）：

1. **必须真实鼠标事件**，`element.click()` 对菜单无效。
2. **菜单开合有动画**：动画中途取坐标会点到**下面那一项**（实测从「自动」点成了「豆包 2.2 Turbo」）。
   所以点之前要求「坐标连续两次采样一致 + `elementFromPoint` 命中它」。
3. **付费模型会弹「开通/额度」对话框**（内容在 iframe 里，取不到文字）。
   策略是「点了就跑」：点完 0.8 秒内检测到弹层就按 Esc 取消，回报「该模型需要开通或额度」，
   **绝不点对话框里的任何按钮**。
4. 换模型会**连带改强度**，切完要重新读输入框上的两个值。

实测：

```
切 豆包 2.1 Lite  -> True   （切成功，强度被连带改成「自动」）
切 豆包 2.1 Pro   -> False  （付费弹窗，Esc 取消，模型保持不变）
切 自动           -> True
强度 高 / 低      -> True / True
```

## WorkBuddy（macOS）

`workbuddy_mac_acp.py` + 入口 `workbuddy-mac-acp`。同样是 CDP，但**全程不抢焦点**：
不调用 `activate`，切会话/输入/发送都用页面内 JS 或 CDP 事件，实测在 Orca 前台时照样生效。
唯一前提：**WorkBuddy 窗口别最小化**（最小化后停止渲染，输入会落空）；启动参数里带了
`--disable-backgrounding-occluded-windows --disable-renderer-backgrounding`，被别的窗口挡住没关系。

```bash
./workbuddy-mac-acp --check
./acp_smoke.py --bridge workbuddy_mac_acp.py "1+1 等于几？只回答数字。"
```

### 工作目录

两座桥都会在**首轮**把 Orca 的工作目录写进提问前言：

```
【工作目录】你当前的工作目录是 <cwd> 。
读写文件、执行命令都以它为基准；用户说「当前目录 / 这里 / 这个项目」时指的就是它。
执行 shell 命令前先 cd 到该目录（例如 `cd <目录> && 你的命令`），不要用默认目录。
```

原因：豆包默认在 `~/Doubao/chats/<日期>/new-chat-N`、WorkBuddy 默认在
`~/WorkBuddy/<时间戳>` 干活，不说清楚它就读不到你仓库里的文件；而且即使说了，
它执行 `pwd` 之类命令时仍可能用默认 shell 目录，所以最后那句「先 cd」是必需的。
后续轮次不再重复前言（`first` 标记）。如果窗口/对话丢了、只能新开，
`first` 会被复位，前言会重新发一次——这样新会话仍然知道工作目录在哪。

### 问题框（交互式提问）

Orca 支持把 ACP 的 `session/request_permission` 渲染成**问题**，条件是：

- 方法名 `session/request_permission`；
- `toolCall.toolCallId` 以 **`interaction_`** 开头；
- `toolCall.title` 当问题文本，`options[].name` 当选项。

桥里 `Bridge.ask(sid, title, options)` 就是干这个的（另有 `serve()` 里对客户端回复的
路由）。发 `/ask` 会触发一个演示：连问两题、每题 4 个选项，然后把选择结果回给你。

```
$ ./acp_smoke.py --bridge workbuddy_mac_acp.py "/ask"
  [permission] 本轮收到 2 个提问：
    - options: ['写代码', '查资料', '跑自动化', '都试试']
    - options: ['速度优先', '严谨优先', '看任务', '无所谓']
```

### 断连自愈

WorkBuddy 重启、窗口重载、调试连接被回收时，CDP 的 WebSocket 会断。桥会在取页面时
检查连接是否还活着，断了就重连并重新选页；如果这一轮还没发出去，会重连后自动重试一次
（已发出的不重试，避免重复发送）。

### WorkBuddy 按步骤回吐

一轮里 transcript 会按顺序写出 `reasoning → function_call → function_call_result →
assistant 文本`，最后是 `acp-terminal-state`。桥按行增量读取，**每一条都单独发一个
`agent_message_chunk`**：

```
第一步：我先确认工作目录…          ← assistant 文本
> ⚙️ Bash cd … && pwd              ← 工具调用
> ↳ Bash：Stdout: /Users/…         ← 工具结果
第二步：我接着列出目录…            ← assistant 文本
> ⚙️ Bash cd … && ls
> ↳ Bash：Stdout: README.md …
总结：…                            ← 最终回答
```

去重靠每行的 `id`（文件可能被重写，不能只靠行号）。`WB_SHOW_REASONING=1` 可以额外
把 reasoning 也回吐（默认关，避免太吵）。

WorkBuddy 找旧会话的规则：**只在当前侧栏清单里找**，找不到就新开一条，
并在回复里说明「原对话在侧栏里找不到了，已新开一个」（不做「查看更多/搜索」）。

### 关键机制（都踩过坑）

| 用途 | 做法 |
| --- | --- |
| 切会话 | `[data-conversation-id="<id>"].click()`（JS），再用 `.cb-agent-card[class*="_selected_"]` 确认 |
| 新建任务 | `button[aria-label="新建任务"]`；**会话是发出第一条消息才创建的** |
| 输入 | `editor.focus()` + `Input.insertText`；空态看 `[data-cb-empty-leaf="true"]`（占位符也算 innerText） |
| 发送 | `button[aria-label="发送"].click()` |
| 认领会话 | 发送前后对比 `workbuddy.db` 的 `sessions.id` 差集 |
| 判完成 | 轮询 `sessions.status`：`working` → `completed`（不碰界面） |
| 取答案 | `~/.workbuddy/projects/*/<cid>.jsonl` 里最后一条 `type=message,role=assistant` 的 `content[].text` |
| 停止 | `[aria-label*="停止"]`，**用 `getBoundingClientRect()` 判可见**——它在 fixed 容器里，`offsetParent` 恒为 null（因此一度点不到） |

### 三个不可靠的东西（别再踩）

1. `localStorage['claw.activeConversationId']` 是**过期**的，不能用它判断当前会话。
2. `.cr-self-message` 数量会因虚拟列表浮动，不能用来判断“发出去了”。
3. `.cr-agent` 的 innerText 混着“已完成 7s / 已消耗 / 模型名 / 时间”，正文只取 `.cr-markdown`。

### 并行

一个窗口可以同时跑多个会话。桥里用**文件锁**（`workbuddy_ui.lock`）串行化“发送/切换”这类
界面操作；等待和取答案都不占界面。实测两个 bot 并行问答正常，答案各归各的会话。

限制：没有逐字流式（JSONL 是回合级写入），答案是整段回给 Orca。

### 模型清单与切换

界面上的模型选择器 `button[aria-label^="Select model"]` 点开后是一组
`[role="option"].cr-model-selector__item`，每项含：

```
.cr-model-selector__item-name      模型名（如 GLM-5.3-Flash）
.cr-model-selector__item-credits   倍率（如 0.08x）
aria-selected="true"               当前选中项
```

实测 25 个（快速/均衡/极致 + 22 个具体模型）。桥在 `session/new` 时读一次清单塞进
`configOptions`，`session/set_config_option(configId=model)` 就走「打开菜单 → 点条目 →
回读触发器 aria-label 校验」。

两个坑：

1. **菜单开合是个开关**：`models()` 读完如果没真正关掉，下一次 `set_model` 点触发器
   反而把菜单关上、读不到选项。现在用 Escape 关 + `open_menu()` 等选项出现。
2. **`currentValue` 必须是界面真值**（触发器 aria-label），不能拿清单第一项——否则
   Orca 的 `adoptSatisfiedWrite` 会判定“已满足”，根本不发切换指令。
