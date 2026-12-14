# 变更日志（Changelog）

## 2026-12-13

### 全盘稳定性与隐藏 Bug 修复（Windows Server 视觉模式 + UIA 双栈加固）

- **本地 OCR 归并与防误拉黑**（[local_ocr.py](local_ocr.py)、[visual_adapter.py](visual_adapter.py)、[core.py](core.py)）：
  - 修复本地 OCR 路径跳过 `_matchKnownName` 及 `or groupHint` 短路导致形近字偏差或窄侧边栏长群名截断被误写入 `_excludedGroups` 永久拉黑的问题；
  - 兼容 RapidOCR 输出的全角冒号、无空格与残缺括号预览（如 `[3条 群友甲：...`），以及 `[微信红包]`、`[群公告]` 等前缀包裹下的 `[N条]` 未读数解析，杜绝 `privateChats: []` 时非白名单群被误判为 `friend` 点开消红点或漏计未读误报手机在线；
  - 修复 `LocalOCR.header` 按纵坐标优先定位顶行标题、支持多文字框链式拼接与短私聊名识别，并排除 `[有人@我]` 红字左缘与未读角标同行重检；
  - 将本地 RapidOCR 移至远程视觉接口退避（`_visionResumeAt`）之前，避免远程接口异常连带锁死纯本地识字与发送找行，同时缓存已读普通行标题墨迹且不误入 `_rowFailBackoff`。
- **接口熔断防吞红点、追发消息与需 `@` 群跟进合并**（[core.py](core.py)、[visual_adapter.py](visual_adapter.py)、[uia_adapter.py](uia_adapter.py)）：
  - 主对话接口发生 567/429/5xx 熔断时，优先保留并在恢复后重试当前已打开消息（限时内），接口探测恢复前冻结打开新未读会话，杜绝连续吞红点；为主模型 `requestReply` 补充思考模式 `max_tokens` 兜底；
  - 放行需 `@` 群聊活跃缓冲窗口内同一发送者紧跟的补充文本消息，并合并同窗口连续发言，修复发送期间暂存（`stash`）新消息因上一轮自身回复在底部而自锁的问题。
- **服务号排除、视觉发送防草稿残留与手机监测修正**（[visual_adapter.py](visual_adapter.py)、[wechat.py](wechat.py)、[uia_adapter.py](uia_adapter.py)）：
  - `privateChats: []` 时自动识别并排除底部为自定义菜单栏（无聊天输入框）的服务号/公众号；
  - 手机在线监测到期复核时，对非白名单会话或仅靠列表未读数消退触发的监测直接恢复而不点开聊天窗口，避免消掉新到达的手机未读提醒；
  - 提高输入框粘贴检测灵敏度并在未确认粘贴时强制清空草稿（`Ctrl+A` + `Backspace`）；修复历史己方表情包/图片气泡移位时因 `ackText` 为空无法触发 `4x4` 特征比对而误报 120 秒手机在线的问题；支持超长消息滚出顶部无头像时的左右停靠兜底判定，并在非空闲独占模式下自动复位外部鼠标坐标；
  - UIA 模式补齐微信 4.x `ChatBubbleReferItemView`（引用回复）、`ChatVoiceItemView`（语音转文字）、`ChatBubbleItemView`（链接卡片）消息提取及启动 `WM_GETOBJECT` 热唤醒。
- **服务器运维脚本、档案同步与离线回归单测**（[disconnect_console.ps1](disconnect_console.ps1)、[memory_db.py](memory_db.py)、[test_phone_watch.py](test_phone_watch.py)）：
  - `disconnect_console.ps1` 增加自动管理员（UAC）提权与 `tscon` 失败退出码拦截提示，避免无权限静默闪退导致关远程锁屏；
  - `contacts.db` 记录本地 `profiles.json` 导入摘要，防止后台热同步删除/清空档案后重启进程被旧本地文件复活；
  - 新增 `test_phone_watch.py` 离线回归测试集，覆盖手机避让互斥、本地 OCR 分类归并、网关退避恢复与 UIA/视觉边界场景。

## 2026-12-12

### 视觉模式本地 RapidOCR 识字与全局手机避让加固

- 增加纯 CPU 轻量依赖 `rapidocr-onnxruntime`（[local_ocr.py](local_ocr.py)、[requirements.txt](requirements.txt)），优先在本地离线识别会话列表与聊天标题栏；角标存疑、文字置信度低或本地引擎不可用时自动回退远程视觉接口。
- 群聊复核要求标题原文与会话名一致且带可见括号人数；发送前再次比对标题与会话类型，冲突时立即中止粘贴发送。
- 配置排除的群聊按标题与头像指纹在运行期间长期缓存（不设超时），预览更新时间与暂停后恢复接管不会触发重复识图；允许接管但暂未 `@我` 或达到回复上限的群不进入永久排除列表。
- 手机活动监测升级为**全局暂停所有自动回复**：每次开始接管时将对方未读之前的历史己方气泡设为比较基线；UIA 预览变化需核实己方方向，视觉模式红点消失需连续两帧确认同一标题已读，大幅降低误报。
- 接口遇到短暂网络故障或空内容时自动重试一次；识图接口遇到 HTTP 401/403/429/567 时退避 60 秒；新增 `python test_wechat.py gateway` 使用合成色块与固定文本离线自检「文字回复 / 视觉识图 / 带图回复」三条链路。

## 2026-12-10

本次更新针对空闲接管稳定性、多轮视觉记忆质量、数据库一致性、群聊发送者区分、会话列表扫描能力、单会话手机在线监测以及群聊 `@所有人` 严格过滤进行了核心优化。

### 1. 修复视觉模式下 `onlyWhenPcIdle: true` 自我打断问题
- **背景**：纯视觉模式通过 Win32 `SendInput` 模拟鼠标点击、粘贴与回车，会刷新系统 `GetLastInputInfo()`，导致开启 `onlyWhenPcIdle: true` 时被核心循环误判为人工键鼠输入而立刻暂停接管。
- **改动**：
  - `visual_adapter.py`：声明 `usesSyntheticInput = True`，在 `_clickInWindow`、`_sendCtrlV`、`_sendEnterKey` 与 `_scrollSessionList`（前台滚轮回退）执行 `SendInput` 后调用 `_noteSyntheticInput()` 记录合成输入序号与最新输入 tick，并通过 `syntheticInputState()` 暴露给核心循环。
  - `core.py`：重构 `newPcIdleGuard`、`finishBackendCall` 与 `onlyWhenPcIdle` 主循环逻辑——仅当后端明确上报了合成输入时同步放行对应 tick 基准，并允许在活跃空闲周期内继续轮询发送；一旦检测到后端之外的任何真实键鼠输入，仍会立即暂停接管并清空队列。
  - `uia_adapter.py`：显式声明 `usesSyntheticInput = False`，保持原有严格检测逻辑。

### 2. 优化视觉模式与看图场景的多轮记忆持久化（消除提示词污染与语义丢失）
- **背景**：此前视觉模式将给模型的看图指令模板（如 `"对方发来了新消息…请直接看下方聊天截图回复..."`）直接写入内存上下文与 `contacts.db`，既污染后续对话上下文，又在连发多条消息、长消息截断或图片/表情包场景下丢失实际语义。
- **改动**：
  - `core.py`：为 `Message` 与 `Batch` 增加 `memoryText` / `memoryParts` / `needsSummary` 字段，彻底分离「本轮发给模型的看图提示」与「落库到历史记录的纯对话内容」；新增并发轻量摘要协程 `summarizeVisualBatch()`（与 `requestReply()` 并发执行，不增加发送延迟、不改变回复输出格式，失败时自动静默回退到干净预览文本）。
  - `visual_adapter.py`：新增 `_cleanVisualMemory()` 与 `_needsVisualSummary()`——单条完整纯文字预览直接存干净正文（0 额外 API 开销）；多条连发、截断预览（`...`/`…`）或图片/表情包/语音等媒体消息自动触发并发内容提炼写入记忆。
  - `uia_adapter.py`：UIA 看图/表情包消息同样开启 `needsSummary=True`，记忆库可留存具体画面摘要而不仅是占位标签。

### 3. 修复发送或 API 请求失败时提前写入孤立用户记录的问题
- **背景**：此前在发起 API 请求前就将 `user` 消息写入 `convHistory` 和 `contacts.db`，若 API 报错、中途被人工打断或微信发送未确认，会残留无对应 `assistant` 回复的孤立记录。
- **改动**：
  - `memory_db.py`：新增 `appendTurn(conversation, userContent, assistantContent)`，在单个 SQLite 事务中原子写入成对的 `user` + `assistant` 记录。
  - `core.py`：引入 `PendingReply` 暂存在途回复与摘要任务；仅当 `backend.send()` 确认提交成功后，才递增 `state.turns` 并将本轮对话成对写入内存上下文与 `contacts.db`；任意失败、手机接管或人工中断路径都会取消在途摘要任务，绝不写入脏数据。

### 4. 填充群聊 `sender` 身份，防止不同群成员消息误合并
- **背景**：此前两个适配器均将 `Message.sender` 留空，导致缓冲窗口（`bufferSeconds`）内不同群成员的消息和图片被合并为同一 `Batch`，甚至非 `@我` 成员发的图片会搭便车混入他人已激活的 `@` 批次。
- **改动**：
  - `wechat.py`：新增 `computeAvatarSignature()`（4x4 内缩网格 RGB 特征）、`avatarDistance()`、`extractLaneAvatarSignature()`、`extractRowAvatarSignature()` 与 `SenderTracker`（基于头像视觉聚类分配稳定 `senderKey`，并自动绑定预览解析出的群成员昵称）。
  - `core.py`：新增 `stripPreviewPrefix()`、`extractPreviewSender()` 与 `_formatWithSender()`；按 `sender` 隔离不同群成员的缓冲批次，且在已知群成员昵称时为群聊上下文与记忆自动标注发送者。
  - `uia_adapter.py` & `visual_adapter.py`：单聊统一以会话名作为 `sender`；群聊结合头像特征聚类与预览昵称解析填充 `sender` 与 `senderName`。

### 5. 会话列表滚动扫描、视觉布局自适应与短文本预览防误判
- **背景**：
  1. 当微信置顶会话较多时，未读会话容易被挤出首屏视口；
  2. 视觉模式硬编码了 `73 * scale` 行高与 `44..70 * scale` 角标横坐标；
  3. UIA 模式 `_matchesBotPreview()` 中 `sentFirst.startswith(firstLine)` 会在手机发送极短回复（如 `"好"`、`"嗯"`）时误判为机器人回复，导致漏检手机端活动。
- **改动**：
  - **新增配置**（[config.example.json](config.example.json)、[main.py](main.py)）：支持 `sessionScrollPages`（最大向下滚动页数，默认 `2`，`0` 关闭）与 `sessionScrollInterval`（周期巡检秒数，默认 `8`）。
  - **静默滚动能力**（[wechat.py](wechat.py)、[uia_adapter.py](uia_adapter.py)、[visual_adapter.py](visual_adapter.py)）：新增 `postWheel()`（`WM_MOUSEWHEEL` 静默滚轮）与 `wheelScreen()`（视觉模式兜底滚轮）；两个适配器均支持定期向下巡检视口外未读会话、发送前首屏找不到目标时滚动定位，并在操作结束后自动滚回顶部再停靠「文件传输助手」。
  - **视觉布局自适应**（[visual_adapter.py](visual_adapter.py)、[test_wechat.py](test_wechat.py)）：`detectLayout()` 新增导航栏色阶边界检测（`_colEdgeStats`）、搜索栏分隔线检测以及头像区行高与右边缘推算（`_detectSessionRowGeometry`），动态计算 `sessionLeft`、`sessionTop`、`rowH`、`badgeX1..badgeX2`（无法自信判定时自动回退经验值）；`test_wechat.py visual` 同步输出检测参数。
  - **短文本防误判**（[uia_adapter.py](uia_adapter.py)）：收紧 `_matchesBotPreview()` 前缀匹配条件（仅精确相等、带省略号且有效前缀 ≥ 4 字、或无省略号长文本 ≥ 10/12 字才判为机器人回复），并用 `extractPreviewSender()` 替代宽松正则避免 `[有人@我]`、`http:` 或时间戳误匹配。

### 6. 单会话 `s` 对照 + 2 分钟手机在线监测机制
- **背景**：此前仅检查最底部一条气泡是否为己方发出；当用户在手机发完消息后对方紧接着回了一句（最底部气泡变成对方），助手无法察觉手机端在线，会直接插话打断主人。
- **改动**：
  - **配置与持久化**（[config.example.json](config.example.json)、[main.py](main.py)、[memory_db.py](memory_db.py)）：新增 `phoneWatchSeconds`（默认 `120` 秒）；`MemoryDB.latestAssistantMessages()` 在启动时自动从 `contacts.db` 恢复每个会话中助手上一句回复 `s`，重启程序不丢失。
  - **文本与状态机**（[core.py](core.py)）：新增 `PhoneWatch` 状态结构与 `sameMessageText()`（兼容全半角标点与长句截断，同时对短词严格匹配）；接入 `seedBotReplies()`、`recordBotReply()` 与 `consumeWatchedChats()`，单会话触发监测时只取消该会话的在途队列，不误杀其他会话。
  - **UIA 与视觉双模式落地**（[uia_adapter.py](uia_adapter.py)、[visual_adapter.py](visual_adapter.py)）：
    - 打开读取及发送前，扫描可见聊天区中**最后一条己方（`self`）发言**（不再局限于最底一条气泡），并与 `s` 比对（视觉模式优先命中己方气泡紧包围盒缓存 0 API 开销，未命中时再裁剪单气泡识字，且对表情包/图片辅以 4x4 视觉特征防误判）。
    - 一旦上一句己方发言不是 `s`（且非已监测过期的旧消息），立即暂停该会话接管并开启 120 秒监测；监测期间不抢点该会话以免消掉手机未读提醒。
    - 满 120 秒后复核该会话最新己方发言：若已更新则自动重启新一轮 120 秒监测；若满 120 秒无更新则标记为已过期的旧发言（防止死循环）并恢复自动接管。

### 7. 修复白名单外群聊 `@所有人` 仍被回复的 Bug
- **背景**：当 `privateChats` 为空（允许所有私聊）且 `groupChats` 仅放行指定群聊时，视觉模式下带自定义单图头像的白名单外群聊在触发 `@所有人`（显示 `[有人@我]`）时容易被 VLM 误判为 `friend`，绕过 `groupChats` 拦截；此外，白名单内需 `@` 群聊收到 `@所有人` 时，视觉模式未二次核验就直接拼接了 `@主人昵称` 导致误回复。
- **改动**：
  - **行级硬规则纠偏**（[visual_adapter.py](visual_adapter.py)、[uia_adapter.py](uia_adapter.py)）：只要会话行存在红字 `[有人@我]`、`@所有人` / `＠所有人`、“群成员昵称: 消息”预览前缀或群人数后缀 `(N)`，强制判定为 `group`，杜绝误判 `friend` 绕过 `groupChats` 白名单；UIA 的 `parseSession` 与 `ChatPage.isGroup` 同步加固。
  - **标题栏二次核验**（[visual_adapter.py](visual_adapter.py)）：对未登记在 `privateChats` 的会话，首次打开后通过 `_verifyChatKindFromTitleBar()` 检查聊天窗口顶部标题栏是否带有 `(人数)` 括号，一旦确认为白名单外群聊立即缓存并拦截，后续不再打开。
  - **个人 `@` vs `@所有人` 严格核验**（[visual_adapter.py](visual_adapter.py)、[uia_adapter.py](uia_adapter.py)、[test_wechat.py](test_wechat.py)）：白名单内非免 `@` 群聊预览含 `@所有人` 直接跳过；打开后在视觉模式下新增 `_verifyPersonalMention()` 严格确认截图中不含 `@所有人` 且明确 `@` 了个人群昵称才放行回复。

### 8. 大幅降低视觉模式与多轮对话 API 消耗（省流优化）
- **背景**：视觉模式下此前按整行像素（含底部预览与右侧时间）缓存会话行，导致非白名单活跃群每来新消息都会重复触发识图 API；此外默认 `contextLimit: 200`、二次发图摘要以及发送前逐行扫图放大了 Token 与调用次数。
- **改动**：
  - **左上角名字墨迹指纹 + 0-API 快滤**（[visual_adapter.py](visual_adapter.py)）：新增 `_titleFingerprint()` 仅提取会话行左上角会话名称文字墨迹（自动排除红点角标、底部预览、右侧时间与选中底色，抗上下换位与宽红点 `99+` 溢出）；`titleIdentityCache` 命中后，对非白名单群、系统会话、免 `@` 群无红字 `[有人@我]`、及 2 分钟手机监测中的会话直接 **0 次 API 跳过**。
  - **0-API 发送找行 & 抗位移己方气泡缓存**（[visual_adapter.py](visual_adapter.py)）：`_findConversationInCurrentPage()` 优先通过 `titleIdentityCache` 0-API 定位目标会话并跳过已知他人行；`_extractLatestSelfBubble()` 新增 4x4 视觉特征与尺寸比对，气泡上移后仍 0-API 命中；同窗口尺寸锁稳左侧栏几何参数防止 1~2px 抖动击穿缓存；`findUnreadRows()` 将 `[有人@我]` 红字区严格限定在下半行预览区防止宽红点误触发。
  - **上下文与默认配置瘦身**（[config.example.json](config.example.json)、[main.py](main.py)、[core.py](core.py)）：`contextLimit` 默认调整为 `20`；新增 `enableVisualSummary` 开关（默认 `false`，直接存干净预览不二次发图）；`sessionScrollPages` 默认调整为 `0`（`sessionScrollInterval` 默认 `30` 秒）。

### 9. 支持自定义 OpenAI 兼容网关、双模型分工（`visionModel`）与模型查询工具
- **改动**：
  - [main.py](main.py)、[core.py](core.py)、[visual_adapter.py](visual_adapter.py)、[test_wechat.py](test_wechat.py)、[config.example.json](config.example.json)：统一读取 `deepseekBaseUrl`；新增 `disableThinking`、`visionModel` 与 `visionDisableThinking`，并将未关闭思考时的 `max_tokens` 兜底上限提高至 `8192`，防止思考字符挤掉 JSON 正文；视觉接口遇到不兼容 `extra_body` 返回 HTTP 400 时自动去参重试并支持回退主模型。
  - [test_wechat.py](test_wechat.py)：新增 `python test_wechat.py models` 列出网关可用模型，并在 `api` 测试中打印模型、地址与 Token 用量。

### 涉及文件
- [wechat.py](wechat.py)
- [memory_db.py](memory_db.py)
- [core.py](core.py)
- [visual_adapter.py](visual_adapter.py)
- [uia_adapter.py](uia_adapter.py)
- [main.py](main.py)
- [config.example.json](config.example.json)
- [test_wechat.py](test_wechat.py)
- [CHANGELOG.md](CHANGELOG.md)
