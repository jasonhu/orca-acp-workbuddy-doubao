# 不调 API，用 CDP 把桌面应用接成 Agent：macbridge 架构与工程实践拆解

## 一、背景：没有官方接口，也要让桌面应用成为可编排的 Agent

在做个人工具链整合时，一个常见但棘手的需求是：把已经登录、已经在用的桌面聊天应用（比如 macOS 上的豆包桌面版、WorkBuddy）接到 Orca 这类 Agent 宿主里，让宿主能够像调用一个原生 CLI Agent 一样——建会话、发消息、流式拿回答、切换模型、中途按停、结束会话——而不是让人手动在窗口里复制粘贴。

理想路径当然是调用官方 API：拿到 token、走 HTTP/REST、按协议解析结构化响应。但现实里这条路往往走不通：应用没有开放接口，或者接口需要单独的额度与计费，又或者现有登录态、订阅权益只绑定在桌面客户端上。`macbridge` 选择了另一条路：**不去碰后端，而是通过 Chrome DevTools Protocol（CDP）直接操作那个已经登录的桌面窗口**。宿主看到的是一个标准 ACP Agent，桥在背后把每一次协议调用翻译成鼠标、键盘、DOM 读取和状态轮询。

这篇文章基于 `crinoid/macbridge` 仓库的实测代码，拆解它的分层设计、协议实现，以及在 macOS 上绕开原生壳、并存登录态、还原排版、切换模型等一系列踩坑后的工程结论。

## 二、总体思路：两套外壳，一套中立基座

仓库里其实有两座桥，接法不同，但共用同一套与具体应用无关的 CDP 基座：

| 桥 | 接法 | 核心特点 |
| --- | --- | --- |
| `doubao_mac_acp.py` | 豆包桌面版（原生壳 + 内嵌 Chromium） | 每会话一个独立窗口；DOM 取答案；模型/强度可切 |
| `workbuddy_mac_acp.py` | WorkBuddy（Electron） | 单窗口靠侧栏切会话；数据库判状态 + JSONL 取答案 |

两者的本质一致：**不调 API，用 CDP 操作已登录的窗口**。差异来自外壳形态——豆包是原生壳内嵌 Chromium，WorkBuddy 是 Electron——因此窗口归属、答案来源、状态判定都要分别实现。

代码被刻意拆成三层，应用专属的逻辑留在各自的桥里，通过继承或传参注入基座：

- `ws_client.py`：极简 WebSocket 客户端，零第三方依赖，只够 CDP 用；
- `acp_base.py`：中立基座，包含 CDP 连接、页面通用操作、DOM→Markdown 转换、本地回环 HTTP；
- 两个桥文件：各自封装应用专属的编辑器、菜单、会话切换、窗口归属；
- `acp_smoke.py`：模拟 Orca 的 ACP 客户端，用于脱离宿主做冒烟、并发与取消测试；
- `orca_agent_command.py`：安全读写 Orca 的启动命令覆盖配置。

整个项目无第三方依赖，系统自带的 Python 3.9+ 即可运行，这一点在受限环境里很关键：不需要 `pip install` 任何东西，桥就能起来。

## 三、协议层：ACP over stdio 的一次完整会话

桥对上（宿主 Orca）讲的是 ACP（Agent Client Protocol），传输层是 stdio——标准输入读 JSON-RPC 请求，标准输出写 JSON-RPC 响应与通知，每行一条 JSON。基座里 `send` / `notify` / `reply` 三个方法分别封装了普通消息、服务端通知和请求响应，写出去前用 `ensure_ascii=False` 保留中文，写完立刻 `flush`。

一座桥需要响应的方法集合如下：

- `initialize`：握手，回报 `protocolVersion`、`agentCapabilities`（支持恢复会话、支持内嵌上下文、不支持图片/音频）、`sessionCapabilities`（支持删除会话）；
- `authenticate`：鉴权占位，直接回空；
- `session/new`、`session/load`：建会话或恢复已有会话，返回 `sessionId` 与 `configOptions`（模型、推理强度、权限模式等下拉项）；
- `session/delete`、`session/close`：销毁会话并关闭对应窗口；
- `session/set_config_option`：切换模型/强度/权限模式，返回更新后的 `configOptions`；
- `session/cancel`：置位取消标志，触发页面停止按钮；
- `session/prompt`：一轮提问，桥在后台线程里跑完整轮交互，不阻塞协议读取。

流式增量通过 `session/update` 通知回传，更新类型为 `agent_message_chunk`，内容是一段文本；一轮结束后回复 `stopReason`（`end_turn` 或 `cancelled`）。`session/prompt` 收到后会清理上一轮的取消标志，再把 `run_turn` 丢进守护线程执行——协议主线程始终在读下一条消息，单轮问答的等待不会卡住会话管理。

## 四、零依赖 WebSocket 与 CDP 基座

### 4.1 为什么自己写 WebSocket

这台机器上没有 `websocket-client`，而桥只用到「发一条 JSON 文本、收一条 JSON 文本」这一种能力。于是 `ws_client.py` 用原生 `socket` 手写了一套最小 WebSocket 客户端：完成 HTTP 升级握手、解析帧头（长度 126/127 两种扩展长度）、按掩码解码、把分片按 continuation 拼回，跳过 ping/pong 并主动回 pong。它明确不支持二进制帧、扩展协商与代理——CDP 用不到。

### 4.2 Cdp：浏览器级连接，按 id 配对

`acp_base.py` 里的 `Cdp` 类持有一条浏览器级 WebSocket。命令通过 `call(method, params, session_id)` 发出：加锁、自增序号 `rid`、用 `threading.Event` 挂起等待；后台读线程收到消息后，按 `id` 从待决表里取出对应事件并唤醒。带 `sessionId` 的请求走扁平会话（`Target.attachToTarget` 后用 flatten 模式）。连接断开会置 `dead` 标志，后续调用直接抛「CDP 连接已断开（浏览器重启过？）」。

一个容易被忽略的细节是本地回环代理：环境里一旦存在 `http_proxy`，`urllib` 会把访问 `127.0.0.1` 的调试端口请求也送进代理，表现为 502 Bad Gateway。基座用 `ProxyHandler({})` 构建了一个绕过代理的 opener，CDP 发现接口（`/json/version`）与端口探测都走它。

### 4.3 Page：通用操作与 Markdown 转换

`Page` 封装单个页面 target 上的通用动作：`Runtime.evaluate` 求值（`returnByValue` + `awaitPromise`，并捕获页面 JS 异常）、`Input.dispatchMouseEvent` 三段式真实鼠标（移动→按下→抬起）、`Input.insertText` 插入文本、回车与 Escape 键事件。应用专属的动作由子类继承后补。

## 五、豆包桥：原生壳之下接管内嵌浏览器

豆包不是 Electron，而是原生壳 + 内嵌 Chromium，这带来几个 macOS 上必须知道的约束。

**参数会被壳丢掉。** 不能直接给 `Doubao.app` 传 `--remote-debugging-port`——壳会把命令行参数丢掉。桥绕过壳，直接拉起内嵌浏览器二进制 `Doubao.app/Contents/Helpers/Doubao Browser.app/Contents/MacOS/Doubao Browser`，并带 `--saman-from-chat=<活着的 pid>`。这个参数指向的进程一旦退出，浏览器就会把自己交回壳重启、参数丢失。桥因此用一个 `sleep 86400` 进程做「保管人」，两者都用 `start_new_session=True` 脱离父进程。

**启动不建窗、不抢焦点。** 启动命令里不能带 URL 位置参数，否则会在启动瞬间建窗并抢焦点；窗口一律用 `Target.createTarget({newWindow: true, background: true})` 创建——可见、正常大小，但不抢前台。启动参数还固定带 `--no-startup-window`、`--no-first-run`、`--disable-session-crashed-bubble`、`--hide-crash-restore-bubble`，否则冷启动会按上次会话恢复出一个 `new-tab-page` 窗口。

**后台标签页不渲染。** 后台标签收不到输入事件、停止渲染，所以多会话不能做成多标签页，必须多窗口。此外 headless 不可用（页面能加载、能输入、能截图，但登录态丢失），最小化也不可用（页面停止渲染，输入和答案全丢）。

浏览器拉起前有一套文件锁（`doubao_launch.lock`）做去重：多进程并发时先抢 `flock`，再探一次端口，避免重复拉起浏览器。端口不通才静默拉起，等待 `LAUNCH_WAIT` 内调试端口起来。

## 六、会话与窗口归属：重启复用，丢窗导航回原对话

一个会话一个窗口，窗口归属靠登记表与窗口名双重兜底。登记表 `doubao_windows.json` 记录「会话键 → `{targetId, url}`」；`targetId` 失效（浏览器重启过）时，按窗口名 `orca-mac-bridge:<会话键>` 把窗口认领回来；两样都没有才新建窗口，新建后立刻写回窗口名与登记表。`session/load` 走同一套认领逻辑，所以同一个 Orca 会话不会出现「旧窗口还在又多开一个」，豆包那边的对话上下文是延续的。桥退出时不再关窗口——窗口属于会话，留给下一个桥进程复用；需要清残留用 `--close-windows`。`session/delete` 则关闭对应窗口并从登记表删除。

这里有一个很隐蔽的状态陷阱：把对话晾一会儿，豆包会自己把窗口导航回新任务页（`chrome://doubao-chat/chat`），此时**编辑器还在，内容已经换成新话题**。只看「编辑器在不在」会误判页面丢失，进而新建窗口，追问就变成了新话题。另一个坑是临时 id：刚发出去时 URL 里的 id 形如 `local_2110410216941228`，是临时 id，导航回去是空的；持久 id（一串数字）要等处理完才出现。

现在的处理策略是：每轮答完后再记一次 URL，且只用持久 id，临时 id 不覆盖持久 id；每轮开始先比对 `location.href`，不是原来那条对话就 `Page.navigate` 跳回去；导航后校验正文根节点数量，为 0 就记一条失效告警；只有窗口真没了才新建，新建后也导航回原对话。

## 七、DOM 还原 Markdown 与完成判定

豆包把回答渲染成 DOM，直接读 `innerText` 会丢掉所有排版——标题、列表、表格、代码块全压成纯文本。基座里带了一个 DOM→Markdown 转换器（`Page._MD_JS`），在页面侧递归遍历节点，处理 h1–h6、段落、换行、加粗/斜体/删除线、行内代码、代码块、链接、有序/无序列表、引用、分隔线、表格与图片。正文选择器在调用时传入：豆包是 `.md-box-root`，WorkBuddy 是 `.cr-markdown`。

为什么取 `.md-box-root` 而不是整个消息气泡？气泡的 `innerText` 会混进「免费」「今天 23:45」这类界面杂项；正文根节点才是唯一正确的取法。完成判定与回传分开：**判定答完没有用纯文本**（最后一个正文块不再变化，并静止 2.5 秒），**回传给宿主用 Markdown**。中途格式变化导致前后缀对不上时，按公共前缀补差，避免重复输出。

## 八、模型与强度切换：四个实测踩过的坑

豆包的模型菜单是一组 `[role="menuitem"]`，文本为「模型名 倍率」，当前项带 `data-model-selected="true"`；推理强度在子菜单里。切换过程有四个必须处理的坑：

1. **必须真实鼠标事件**，`element.click()` 对菜单无效；
2. **菜单开合有动画**，动画中途取坐标会点到下面那一项。点之前要求坐标连续两次采样一致，并用 `elementFromPoint` 做命中校验，校验不过就不点；
3. **付费模型会弹开通/额度对话框**（内容在 iframe 里，取不到文字）。策略是「点了就跑」：点完 0.8 秒内检测到弹层就按 Esc 取消，回报需要开通或额度，**绝不点对话框里的任何按钮**；
4. 换模型会连带改推理强度（实测 `自动|低` 变成 `MiMo V2.6 Flash|高`），切完必须重读按钮上的两个值。

菜单列表有 19 项，目标项可能在可视区外，必须先 `scrollIntoView` 再命中校验。模型清单目前是写死的实测清单（`FALLBACK_MODELS`），升级豆包后可能过期，后续应改成打开菜单现读并缓存。

## 九、WorkBuddy 桥：单窗口 + 数据库/JSONL 取答案

WorkBuddy 是 Electron，桥全程不抢焦点：不调用 `activate`，切会话、输入、发送都用页面内 JS 或 CDP 事件，在宿主前台时照样生效；唯一前提是窗口别最小化。启动参数带 `--disable-backgrounding-occluded-windows --disable-renderer-backgrounding`，被别的窗口挡住没关系。

它的一轮交互分成五步：打开/切换会话 → `editor.focus()` + `Input.insertText` 输入 → 发送 → **等答案时不碰界面**，轮询 `workbuddy.db` 的 `sessions.status`：`working` → `completed` → 从 `~/.workbuddy/projects/*/<cid>.jsonl` 里读最后一条 `type=message, role=assistant` 的正文。认领会话靠发送前后对比数据库 `sessions.id` 的差集。

WorkBuddy 侧有三个不可靠的东西，踩过之后明确不要再用：`localStorage['claw.activeConversationId']` 是过期的，不能判断当前会话；`.cr-self-message` 数量会因虚拟列表浮动，不能用来判断消息发出去了；`.cr-agent` 的 `innerText` 混着「已完成 7s / 已消耗 / 模型名 / 时间」，正文只取 `.cr-markdown`。停止按钮在 fixed 容器里，`offsetParent` 恒为 `null`，一度点不到，最终用 `getBoundingClientRect()` 判可见再点。

一个窗口可以同时跑多个会话，桥用文件锁（`workbuddy_ui.lock`）串行化「发送/切换」这类界面操作；等待和取答案都不占界面。限制是没有逐字流式——JSONL 是回合级写入，答案整段回给宿主。

模型切换同样有两个坑：菜单开合是个开关，读完清单若没真正关掉，下次点触发器反而把菜单关上、读不到选项，现在用 Escape 关菜单再等选项出现；`currentValue` 必须是界面真值（触发器 aria-label），不能拿清单第一项，否则宿主的 `adoptSatisfiedWrite` 会判定「已满足」，根本不发切换指令。

## 十、与正在用的客户端并存：profile 裁剪与符号链接

同一个 `--user-data-dir` 不允许两个浏览器进程同时用。豆包应用在跑时，再拿它的目录起一个带调试端口的浏览器，会直接提示「正在现有的浏览器会话中打开」然后退出，端口起不来。桥要的是第二个浏览器进程，冲突就发生在这里。

解决办法是独立 profile 目录（默认 `~/Library/Application Support/doubao-bridge`）。首次只复制登录态那一小撮文件（`Local State`、`Cookies`、`Local Storage`、`IndexedDB`、`WebStorage`、`Service Worker`、`saman_shell_*` 等），约 42MB。应用还会往 profile 里解压运行时（`sandbox_runtime`、`connector_runtime`、`sandbox_envs_dir` 等，合计约 800MB），放任不管会涨到 930MB。桥把这几类与登录态无关的目录用符号链接指向真实 profile 里那一份，共享只读解压产物，实测跑完整轮问答后 profile 稳定在 107MB。提供 `--relink`（补建/修复运行时链接并清可再生缓存）、`--prune`（只清缓存）、`--close-windows`（关残留可见窗口，浏览器进程保留）三个开关。共享运行时的代价是两个进程读同一份文件，若应用在运行中自我更新，理论上可能互相影响，更稳妥的做法是更新完跑一次 `--relink`；想零额外占用，可以退出豆包、把 profile 直接指向真实目录再用桥。

## 十一、挂进 Orca：槽位选择与设置覆盖陷阱

Orca 支持按 agent 覆盖启动命令。桥入口是两个可执行脚本 `doubao-mac-acp`、`workbuddy-mac-acp`，参数保持 `--acp`。挑选槽位的依据是 Orca 打包的 agent 规格：内置参数正好是 `--acp` 的空闲槽位最干净，豆包挂到 `qoder-cn`，WorkBuddy 挂到 `cline`；不要选参数带 `acp`（无横线）的 `kimi`，也不要选带 `ignoreAgentCommandSetting`、改了 Command 也不生效的 `dsh`/`kiro`。

这里有一个关键的配置陷阱：**不要用脚本写 Orca 的设置库**。Orca 退出时会拿内存里的设置整份覆盖 `profile-state.db`（实测 revision 201 → 221），脚本写入的内容会被悄悄冲掉；而手工在设置界面改是 Orca 自己保存的，不会有这个问题。`orca_agent_command.py` 可以直接改 `agentCmdOverrides`，它按库里同样的规则写入：每行带 `revision` 和 `content_hash = sha256(payload)` 校验，只动 `agentCmdOverrides` 一个键；但它必须在 Orca 完全退出时执行，否则会被覆盖。日常装一次，仍以手工改、重启 Orca 加载为准。

## 十二、测试工具与当前留白

`acp_smoke.py` 模拟 Orca 的 ACP 客户端：拉起桥进程，走 `initialize` → `session/new` → 可选切模型/强度 → 多轮 `session/prompt`，支持 `--cancel-after` 中途取消、`--load` 中途恢复会话验证上下文、`--parallel` 并发多个独立桥进程验证互不干扰、`--json` 输出结构化结果。它同时也是回归验证入口：改完 DOM 选择器或切换逻辑，先用一条「1+1 等于几」跑通，再谈宿主集成。

当前有意留白的部分包括：发件人识别（需要读宿主 `profile-state.db`，路径与 Windows 不同）、排队/合并/优先级（单 bot 场景不需要，多 bot 共用一个窗口才需要）、模型清单现读（目前写死）、消息合并与内容审核识别、超时重问等边界处理；要让桥在 Orca 下拉框里直接出现，还需改它的 `app.asar` 目录，这一步尚未做。已知不精确处还有：模型按钮只显示一行时读不到强度，退回默认档；首轮设定截断到 3000 字注入；一个桥进程管一个浏览器，多个 bot 各自建窗但共用同一调试端口。

## 十三、结语

`macbridge` 展示了一条务实的工程路线：在没有官方 API、登录态又绑定桌面客户端的前提下，用 CDP 把「界面操作」翻译成一套标准 Agent 协议。它的价值不在某个炫技的单点，而在把零散的实测结论沉淀成分层结构——中立基座收口连接、求值、排版转换与回环代理；两座桥各自处理外壳形态、窗口归属与答案来源；协议层用 stdio 上的 JSON-RPC 与宿主解耦。

从这套实践里能提炼出几条可复用的经验：优先把与具体应用无关的能力下沉到基座，避免两套桥各写一遍；凡是依赖界面动画、坐标、菜单可见性的操作，都要有命中校验和失败兜底；状态判定不要只看「控件在不在」，要结合 URL、数据库、文本稳定性等多个信号；对宿主设置库的写入，要先搞清它的覆盖与校验规则，否则脚本化的修改会被静默冲掉。后续若要把这类桥做厚，方向也很清晰：模型清单现读、边界消息合并、多会话排队优先级，以及与宿主配置目录的正式对接。
