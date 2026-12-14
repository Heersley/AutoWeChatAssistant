# AutoWeChat

面向 Windows 微信 PC 4.x 的本地自动回复助手，支持 **UIA 控件树** 与 **免 UIA 纯视觉** 双模式自动回退、图片/表情包多模态识别、人物档案定制与 SQLite 持久化对话记忆。

## 核心特性

- **UIA / 纯视觉双模式**：优先通过 Windows UI Automation 静默读写微信 4.x（支持 `WM_GETOBJECT` 热唤醒）；在 Windows Server 等无法暴露微信控件树的环境下，自动回退为免 UIA 纯视觉模式（红点像素检测 + 本地 RapidOCR 识字 + 多模态回复 + 剪贴板粘贴发送）。
- **多模态看图回复与双模型分工**：支持自动裁剪对方发送的图片与动画表情包交由多模态模型理解并自然回复；可选配置独立轻量 `visionModel` 负责界面视觉核验。
- **按人定制档案 + 持久记忆**：使用本机 SQLite（`contacts.db`）持久化会话历史，并内置本地网页管理界面（`manage_db.py`），可为不同好友/群聊配置关系、专属语气与禁忌。
- **防误回、防吞红点与手机避让机制**：
  - 通过窗口截图分析左右头像与己方气泡，结合群聊头像聚类区分不同发送者，避免回复自己或机器人发出的消息，也不会混并不同群成员的发言。
  - 支持手机在线全局避让（结合上一句助手回复 `s` 对照与未读角标消退检测，监测窗口默认 120 秒，期间全局暂停所有自动回复，到期复核不误点非白名单会话）及电脑端微信操作自动避让。
  - 支持接口异常/限流熔断保护：主模型接口故障期间冻结打开新未读会话以保留全部未读红点，恢复探测通过后优先重试已打开的消息。
  - 支持连续消息缓冲合并（含需 `@` 群活跃窗口内同人追发合并）、会话列表向下滚动巡检、服务号菜单栏自动排除、黑白名单与严格的群聊个人 `@我` / `@所有人` 过滤。
- **轻量纯 CPU 依赖**：仅依赖 `openai`、`uiautomation` 与纯 CPU 版 `rapidocr-onnxruntime`，无需 GPU 或 PyTorch 等重型框架。

## 环境要求

- Windows 10 / 11 或 Windows Server（需保持桌面会话不锁屏）
- 微信 Windows 4.x 客户端（[下载](https://pc.weixin.qq.com)）
- Python 3.10+（推荐 3.12）
- DeepSeek API Key（或其他兼容 OpenAI Chat Completions 协议的服务）

## 快速开始

### 1. 获取代码

```bash
git clone https://github.com/Heersley/AutoWeChatAssistant
cd AutoWeChatAssistant
```

### 2. 配置环境

- **一键配置（推荐）**：双击运行 `一键配置环境.bat`（会自动检测/安装 Python 3.12、创建 `.venv` 虚拟环境、安装依赖、从 `config.example.json` 初始化 `config.json` 并提示设置 `DEEPSEEK_API_KEY`）。
- **手动配置**：
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\python.exe -m pip install -r requirements.txt
  Copy-Item config.example.json config.json
  ```

### 3. 配置 API Key 与会话规则

1. **设置 API Key（推荐环境变量，避免写入明文文件）**：
   ```powershell
   setx DEEPSEEK_API_KEY "你的API_Key"
   ```
   或者填写在 `config.json` 的 `deepseekApiKey` 字段中。
2. **编辑 `config.json`**（默认已加入 `.gitignore`，不会被 Git 提交）：
   - 模板默认开启 `"whitelistEnabled": true` 且 `whitelist` 为空，以防首次启动误发消息。
   - 建议先将测试用的好友备注或群名加入 `whitelist` 验证效果，确认无误后再按需放开或细化范围。

### 4. 启动运行

先打开并登录 Windows 微信 4.x，然后：

- 双击 `一键启动.bat`，或在终端执行：
  ```powershell
  .\.venv\Scripts\python.exe main.py
  ```
- 如需强制使用免 UIA 纯视觉模式：
  ```powershell
  .\.venv\Scripts\python.exe main.py --visual
  ```

> **提示**：微信 4.x 只有在系统“屏幕阅读器”标志开启后启动才会暴露 UIA 控件树。首次运行 `main.py` 会自动开启该标志；若希望使用 UIA 模式，可在微信托盘右键彻底退出并重新登录微信，否则程序会自动回退到纯视觉模式。

## 配置文件说明（`config.json`）

请以 `config.example.json` 为模板创建 `config.json`，主要字段如下：

| 字段 | 说明 | 默认值 |
| --- | --- | --- |
| `deepseekApiKey` | API Key，留空时自动读取环境变量 `DEEPSEEK_API_KEY` | `""` |
| `deepseekBaseUrl` | OpenAI 兼容接口地址 | `"https://api.deepseek.com"` |
| `deepseekModel` | 主回复模型名称（支持多模态以启用看图与纯视觉模式） | `"deepseek-flash"` |
| `disableThinking` | 是否关闭深度思考（`"auto"` / `true` / `false`） | `"auto"` |
| `visionModel` | 可选：单独指定界面视觉识图与核验模型（留空复用 `deepseekModel`） | `""` |
| `visionDisableThinking` | `visionModel` 的深度思考开关（`"auto"` / `true` / `false`） | `"auto"` |
| `nickname` | 群聊中 `@你` 的默认昵称（不带 `@`） | `""` |
| `groupNicknames` | 按群聊显示名映射的专属群昵称，优先级高于 `nickname` | `{}` |
| `privateChats` | 允许接管的好友显示名列表；留空表示不限好友范围 | `[]` |
| `groupChats` | 允许接管的群聊显示名列表；留空表示不限群聊范围 | `[]` |
| `alwaysReplyGroups` | 无需 `@我`、收到新消息即自动回复的群聊名列表 | `[]` |
| `whitelistEnabled` / `whitelist` | 白名单开关与会话列表（开启且为空时暂停接管） | `true` / `[]` |
| `blacklistEnabled` / `blacklist` | 黑名单开关与排除列表（黑名单优先） | `true` / `[]` |
| `onlyWhenPcIdle` | `false` 表示仅操作微信时暂停；`true` 表示需整机键鼠空闲才接管 | `false` |
| `replyExistingUnread` | 接管开始时是否一并处理已有未读消息 | `true` |
| `enableVision` | UIA 模式下是否自动识别图片与表情包 | `true` |
| `enableVisualSummary` | 是否并发二次识图提炼详细视觉记忆摘要（默认关闭以省流） | `false` |
| `idleSeconds` / `bufferSeconds` | 本人操作电脑微信后的冷却秒数 / 连续消息合并缓冲秒数 | `20` / `5` |
| `phoneWatchSeconds` | 检测到手机端活动后的全局暂停与在线监测时长（秒，有新活动自动续期） | `120` |
| `sessionScrollPages` / `sessionScrollInterval` | 会话列表向下滚动巡检最大页数（`0` 关闭）与巡检间隔秒数 | `0` / `30` |
| `contextLimit` / `maxRepliesPerIdle` | 单会话上下文条数上限 / 单次空闲周期回复上限 | `20` / `1000` |
| `minSendDelay` / `maxSendDelay` | 生成回复后随机等待秒数区间（1.5 ~ 3） | `1.5` / `3` |
| `pollSeconds` / `requestTimeout` | 轮询间隔秒数 / 模型接口请求超时秒数 | `0.2` / `45` |
| `profileSyncSeconds` | 可选私有 Git 仓库定时同步 `profiles.json` 的间隔秒数，`0` 为关闭 | `0` |
| `systemPrompt` | 助手人设与回复规则（支持字符串数组，自动按行拼接） | 见模板 |

## 人物档案与记忆管理

双击 `管理人物档案.bat` 或运行：

```powershell
.\.venv\Scripts\python.exe manage_db.py ui
```

浏览器将打开 `http://127.0.0.1:8765`，可可视化管理各好友/群聊的关系、专属回复风格、备注禁忌以及持久化聊天记录（也可参考 `profiles.example.json` 的格式）。

常用命令行子命令：

```powershell
python manage_db.py list
python manage_db.py set "示例好友" --relation "同学" --style "礼貌简短" --notes "正事提醒本人回复"
python manage_db.py del "示例好友"
python manage_db.py history "示例好友" -n 20
```

> **私有仓库同步说明（可选）**：默认情况下 `profiles.json` 在 `.gitignore` 中且 `profileSyncSeconds` 为 `0`，不会向远程仓库推送或拉取联系人档案，以防公开仓库泄露隐私。仅当你将本项目托管在**私有仓库**并希望多机同步档案时，才可从 `.gitignore` 移除 `profiles.json` 并配置 `profileSyncSeconds`。

## 调试与诊断工具

```powershell
# 检查微信窗口、版本与 UIA 控件树状态（不读取聊天内容）
python main.py --probe

# 查询网关可用模型列表 / 验证 API 配置 / 无微信三路网关自检（文字 + 视觉识图 + 带图回复）
python test_wechat.py models
python test_wechat.py api
python test_wechat.py gateway

# 运行离线回归单元测试（不连接微信或真实模型接口）
python -m unittest test_phone_watch.py

# 诊断免 UIA 视觉模式的窗口布局、红点与消息头像识别
python test_wechat.py visual

# UIA 模式分步诊断
python test_wechat.py sessions
python test_wechat.py read 文件传输助手
python test_wechat.py send 文件传输助手 测试一下
python test_wechat.py vision 示例群聊

# 导出微信 UIA 控件树（--mask 对文字打码）
python dump_uia.py --mask

# 尝试在服务器环境激活微信 UIA 无障碍树
python wake_uia.py
```

## Windows 服务器部署提示

- 通过远程桌面（RDP）连接服务器部署时，直接点击远程桌面右上角关闭窗口会导致系统锁屏，从而无法截取窗口画面或投递输入。
- 离开远程桌面时，请以管理员身份运行 `断开远程不锁屏.bat`（内部调用 `tscon` 将会话切回控制台，保持亮屏运行）。
- 纯视觉模式下建议将「文件传输助手」置顶在微信会话列表前 5 行，方便程序在读/发消息后自动切回停靠，避免占用目标会话导致后续消息不显示未读红点。

## 项目结构

```text
AutoWeChat/
├── main.py                 # 入口、配置校验与 UIA/视觉模式自动选择
├── core.py                 # 主事件循环、空闲/避让状态机、消息缓冲与模型调用
├── uia_adapter.py          # 微信 4.x UIA 控件树读写适配器
├── visual_adapter.py       # 免 UIA 纯视觉像素检测、本地 OCR 与多模态读写适配器
├── local_ocr.py            # 基于 RapidOCR 的会话列表与标题栏本地离线文字识别
├── wechat.py               # Win32 窗口控制、截图、气泡方向判定与键鼠模拟
├── memory_db.py            # SQLite 记忆与联系人画像存储（含可选私有库同步）
├── manage_db.py            # 本地人物档案 Web 管理界面与 CLI
├── test_wechat.py          # 分步测试与网关/界面诊断脚本
├── test_phone_watch.py     # 离线状态机、手机避让与本地 OCR 回归单元测试
├── dump_uia.py             # UIA 控件树导出工具
├── wake_uia.py             # UIA 无障碍树唤醒工具
├── config.example.json     # 配置文件模板
├── profiles.example.json   # 人物档案模板
├── CHANGELOG.md            # 变更日志
├── requirements.txt        # Python 依赖
├── setup_server.ps1        # 一键环境安装脚本
├── update_code.ps1         # 一键拉取更新脚本
├── disconnect_console.ps1  # 断开 RDP 不锁屏脚本
└── *.bat                   # Windows 双击快捷入口
```

## 隐私安全与免责声明

- **请勿泄露隐私**：`config.json`、`profiles.json`、`contacts.db`、`uia_dump.txt` 与日志文件均已配置在 `.gitignore` 中，切勿手动上传或将 API Key 硬编码到公开仓库。
- **免责声明**：本项目仅用于个人技术学习与桌面自动化研究，请遵守微信及相关平台的使用条款。使用本项目产生的任何账号风险或法律责任由使用者自行承担。

## License

本项目基于 [MIT License](LICENSE) 开源。
