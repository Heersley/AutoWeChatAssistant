"""微信 4.x（实测 Weixin 4.2.0.53）的 UIA 适配器。

微信 4.x 只在系统“屏幕阅读器”标志开启后启动时才暴露控件树。实测结构：

- 主窗口 mmui::MainWindow 内有会话列表 session_list，每项 AutomationId 为
  session_item_<会话名>，Name 按行包含：名称、[已置顶]、[N条] 未读数、预览、时间、[消息免打扰]。
- 聊天页 chat_message_page 可能在主窗口右侧，也可能是独立窗口 mmui::ChatSingleWindow
  （群聊窗口的 AutomationId 以 @chatroom 结尾）。
- 消息列表 chat_message_list 的子项：mmui::ChatTextItemView 是文字消息，Name 即正文；
  mmui::ChatItemView 是时间或系统提示。
- 输入框 chat_input_field，发送按钮是 Name 为“发送”的 mmui::XOutlineButton。

安全机制：
1. 按 replyExistingUnread 决定是否先记录未读基线（关闭时仅接管进入空闲周期后新到达的消息）。
2. 通过 PrintWindow 截图分析消息行左右头像区与己方绿色气泡，区分对方消息（other）和
   己方消息（self），绝不回复自己发出或机器人发出的消息，并结合头像聚类与预览提取群发送者。
3. 监测会话列表与发送前最新气泡，发现用户在手机上阅读或回复微信时立即中止发送并通知
   核心循环暂停接管。
"""

import hashlib
import itertools
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

import uiautomation as uia

from core import (
    Message,
    PhoneWatch,
    chatFilter,
    extractPreviewSender,
    isGroupMention,
    log,
    sameMessageText,
    systemChats,
)
from wechat import (
    SenderTracker,
    captureWindow,
    chatWindows,
    classifyMessageRow,
    closeWindow,
    cropMessagePng,
    extractRowAvatarSignature,
    findControl,
    getForegroundWindow,
    isMinimized,
    isWechatHandle,
    isWindow,
    mainWindow,
    minimizeWindow,
    postClick,
    postWheel,
    pressEnter,
    restoreWindow,
    sendWindowBehind,
    suppressActivation,
    windowTitle,
)


SessionPrefix = "session_item_"
TitleBase = "content_view.top_content_view.title_h_view.left_v_view.left_content_v_view.left_ui_.big_title_line_h_view."
NameLabelId = TitleBase + "current_chat_name_label"
CountLabelId = TitleBase + "current_chat_count_label"
TextItemClass = "mmui::ChatTextItemView"
ReferItemClass = "mmui::ChatBubbleReferItemView"
VoiceItemClass = "mmui::ChatVoiceItemView"
CardItemClass = "mmui::ChatBubbleItemView"
ImageItemClass = "mmui::ChatImageItemView"
StickerItemClasses = {"mmui::ChatEmotionItemView", "mmui::ChatEmojiItemView", "mmui::ChatStickerItemView"}
SeparatorClass = "mmui::ChatItemView"
ChatRoomTitleClass = "mmui::ChatTitleBarChatRoomView"
MaxMessagesPerPoll = 10


def visualLabel(item):
    """识别图片或表情包消息项，返回给模型的轻量中文占位描述；非图片/表情包返回 None。"""
    cls = item.ClassName or ""
    text = (item.Name or "").strip()
    if cls == ImageItemClass or (cls == ReferItemClass and text in ("图片", "[图片]")):
        return "[对方发了一张图片]"
    if cls in StickerItemClasses or text in ("动画表情", "[动画表情]"):
        return "[对方发了一个表情包]"
    return None


def extractUiaTextMessage(item):
    """提取微信 4.x 文字、引用回复、语音转写与链接卡片消息正文；非文字类返回 ''。"""
    cls = item.ClassName or ""
    text = (item.Name or "").strip()
    if not text:
        return ""
    if cls == TextItemClass:
        return text
    if cls == ReferItemClass and text not in ("动画表情", "[动画表情]", "图片", "[图片]"):
        return text
    if cls == VoiceItemClass:
        return text if text.startswith("[语音") else f"[语音消息] {text}"
    if cls == CardItemClass and text not in ("动画表情", "[动画表情]", "图片", "[图片]"):
        return text
    return ""

unreadPrefixPattern = re.compile(r"^(?:(?:\[[^\]\n]{1,16}\])\s*)*\[(\d+)\+?(?:条|条未读)\]\s*")
unreadTokenRemovePattern = re.compile(r"\[(\d+)\+?(?:条|条未读)\]\s*")
previewSenderPattern = re.compile(r"^[^\n:]{1,32}:\s", re.M)
hmPattern = re.compile(r"^(\d{1,2}):(\d{2})$")
yesterdayHmPattern = re.compile(r"^昨天\s+(\d{1,2}):(\d{2})$")
oldDatePattern = re.compile(
    r"^(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|\d{1,4}/\d{1,2}(?:/\d{1,2})?|\d{1,4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日)(?:\s+\d{1,2}:\d{2})?$"
)
timestampLinePattern = re.compile(
    r"^(?:\d{1,2}:\d{2}|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|\d{1,4}/\d{1,2}(?:/\d{1,2})?)$"
)
fixedLines = {"已置顶", "消息免打扰"}


def parseWechatTime(text, now=None):
    """解析微信时间标签，返回 datetime、'old'（更早日期）或 None（非时间文本）。"""
    label = (text or "").strip()
    if not label:
        return None
    now = now or datetime.now()
    match = hmPattern.match(label)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if dt - now > timedelta(hours=2):
                dt -= timedelta(days=1)
            return dt
        return None
    match = yesterdayHmPattern.match(label)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return (now - timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        return None
    if oldDatePattern.match(label):
        return "old"
    return None


def isOlderThan(parsedTime, cutoff):
    if parsedTime == "old":
        return True
    if isinstance(parsedTime, datetime):
        return parsedTime < cutoff
    return False
systemNoticeTokens = (
    "撤回了一条消息", "加入了群聊", "加入群聊", "移出了群聊", "拍了拍",
    "修改群名为", "已成为好友", "通过了你的朋友验证", "语音通话", "视频通话",
)


@dataclass
class Session:
    name: str
    unread: int
    preview: str
    mention: bool
    control: object
    lastTime: str | None = None
    muted: bool = False


def previewBody(preview):
    """去掉预览末尾的时间/日期行，用于比较消息正文是否真的变化。"""
    lines = [line.strip() for line in (preview or "").splitlines() if line.strip()]
    while lines and timestampLinePattern.match(lines[-1]):
        lines.pop()
    return "\n".join(lines)


groupCountSuffixPattern = re.compile(r"[（(]\d+[)）]\s*$")


def parseSession(control):
    automationId = control.AutomationId or ""
    if not automationId.startswith(SessionPrefix):
        return None
    name = automationId[len(SessionPrefix):]
    text = control.Name or ""
    rawLines = [line.strip() for line in text.split("\n")[1:]]
    muted = "消息免打扰" in rawLines
    contentLines = [line for line in rawLines if line and line not in fixedLines]

    unread = 0
    mention = False
    cleanedLines = []
    for index, line in enumerate(contentLines):
        if "[有人@我]" in line or "[有人＠我]" in line:
            mention = True
        if index < 3:
            if line in ("未读", "[未读]"):
                unread = max(unread, 1)
                continue
            match = unreadPrefixPattern.match(line)
            if match and unread == 0:
                unread = int(match.group(1))
                rest = unreadTokenRemovePattern.sub("", line, count=1).strip()
                if rest:
                    cleanedLines.append(rest)
                continue
        cleanedLines.append(line)

    lastTime = None
    for line in reversed(cleanedLines[-2:]):
        if timestampLinePattern.match(line):
            lastTime = line
            break

    if mention and unread == 0:
        unread = 1
    preview = "\n".join(cleanedLines)
    return Session(name, unread, preview, mention, control, lastTime, muted=muted)


class ChatPage:
    """一个打开的聊天页：独立窗口，或主窗口右侧。"""

    def __init__(self, windowControl, pageControl, handle, ownsWindow, wasMinimized=False):
        self.windowControl = windowControl
        self.control = pageControl or windowControl
        self.handle = handle
        self.ownsWindow = ownsWindow
        self.wasMinimized = wasMinimized
        self.lastCapture = None
        self.lastListRect = None

    def title(self):
        label = findControl(self.control, 0.4, AutomationId=NameLabelId)
        if label and label.Name:
            return label.Name
        if self.windowControl.ClassName == "mmui::ChatSingleWindow":
            title = windowTitle(self.handle) if self.handle else ""
            return title or (self.windowControl.Name or None)
        edit = findControl(self.control, 0.2, AutomationId="chat_input_field")
        if edit and edit.Name and edit.Name != "输入":
            return edit.Name
        return None

    def isGroup(self):
        if self.windowControl.ClassName == "mmui::ChatSingleWindow":
            return (self.windowControl.AutomationId or "").endswith("@chatroom")
        countLabel = findControl(self.control, 0.2, AutomationId=CountLabelId)
        if countLabel is not None and (countLabel.Name or "").strip():
            return True
        if findControl(self.control, 0.2, ClassName=ChatRoomTitleClass) is not None:
            return True
        title = self.title() or ""
        return bool(groupCountSuffixPattern.search(title))

    def hasChatInput(self):
        return findControl(self.control, 0.2, AutomationId="chat_input_field") is not None

    def _messageListAndEntries(self, seconds=2.0):
        """返回 (messageList控件, [(item控件, 解析后的时间), ...])，保留时间分隔线用于过滤旧消息。"""
        deadline = time.monotonic() + seconds
        while True:
            messageList = findControl(self.control, 0.5, AutomationId="chat_message_list")
            entries = []
            if messageList:
                now = datetime.now()
                currentTs = None
                for item in messageList.GetChildren():
                    if item.ClassName == SeparatorClass:
                        parsed = parseWechatTime(item.Name, now)
                        if parsed is not None:
                            currentTs = parsed
                        continue
                    entries.append((item, currentTs))
            if entries or time.monotonic() >= deadline:
                return messageList, entries
            time.sleep(0.2)

    def messageItems(self, seconds=2.0):
        return [item for item, _ in self._messageListAndEntries(seconds)[1]]

    def messageItemsWithDirection(self, seconds=2.0):
        """返回 (capture是否成功, [(item, direction, stats, itemTs), ...])。"""
        messageList, entries = self._messageListAndEntries(seconds)
        if not entries:
            return True, []
        capture = captureWindow(self.handle)
        self.lastCapture = capture
        if capture is None:
            self.lastListRect = None
            return False, [(item, "unknown", {}, itemTs) for item, itemTs in entries]
        try:
            listRect = messageList.BoundingRectangle if messageList else None
        except Exception:
            listRect = None
        self.lastListRect = listRect
        classified = []
        for item, itemTs in entries:
            try:
                rect = item.BoundingRectangle
            except Exception:
                rect = None
            direction, stats = classifyMessageRow(capture, rect, listRect)
            classified.append((item, direction, stats, itemTs))
        return True, classified

    def isMainPage(self):
        return self.windowControl.ClassName != "mmui::ChatSingleWindow"

    def finish(self):
        if self.ownsWindow and self.handle:
            closeWindow(self.handle)
            deadline = time.monotonic() + 0.3
            while time.monotonic() < deadline and isWindow(self.handle):
                time.sleep(0.03)
        elif self.wasMinimized and self.handle:
            minimizeWindow(self.handle)


class WeChatAdapter:
    usesSyntheticInput = False

    def __init__(self, config):
        self.config = config
        self.allows = chatFilter(config)
        self.alwaysReplyGroups = set(config.get("alwaysReplyGroups", ()))
        self.replyExistingUnread = bool(config.get("replyExistingUnread", True))
        self.enableVision = bool(config.get("enableVision", True))
        self.scrollPages = int(config.get("sessionScrollPages", 2))
        self.scrollInterval = float(config.get("sessionScrollInterval", 8))
        self.phoneWatchSeconds = float(config.get("phoneWatchSeconds", 120))
        self.groupNames = set(config["groupChats"]) | set(config.get("groupNicknames", {})) | self.alwaysReplyGroups
        self.privateNames = set(config["privateChats"])
        self.counter = itertools.count()
        self.epochGuard = None
        self.epochStart = None
        self.baseline = None
        self._scrollBaselineDone = False
        self._nextScrollScan = 0.0
        self.stash = []
        self._stashedAfterBotSend = set()
        self.skipped = {}
        self.botOpened = {}
        self.phoneObservations = {}
        self.botSentAt = {}
        self.lastBotReply = {}
        self.acknowledgedSelf = {}
        self._sampledChats = set()
        self.phoneWatches = {}
        self.replyResumeAt = 0.0
        self.warnedMainPage = False
        self.warnedCapture = False
        self._mainHandle = None
        self._mainControl = None
        self.senderTracker = SenderTracker()

    def seedBotReplies(self, mapping):
        """从持久化数据库恢复每个会话中助手上一句回复 s。"""
        for conv, text in (mapping or {}).items():
            cleaned = (text or "").strip()
            if conv and cleaned and conv not in self.lastBotReply:
                self.lastBotReply[conv] = cleaned

    def recordBotReply(self, conversation, reply):
        """助手成功发出一句回复后，更新该会话的 s 并更新已确认的己方消息状态。"""
        cleaned = (reply or "").strip()
        if not conversation or not cleaned:
            return
        self.lastBotReply[conversation] = cleaned
        self._sampledChats.add(conversation)
        self.acknowledgedSelf.pop(conversation, None)

    def _syncEpoch(self, epochGuard):
        if self.epochGuard is not epochGuard:
            self.epochGuard = epochGuard
            self.epochStart = datetime.now()
            self.baseline = None
            self._scrollBaselineDone = False
            self._nextScrollScan = 0.0
            self.stash.clear()
            self._stashedAfterBotSend.clear()
            self.skipped.clear()
            self.botOpened.clear()
            self.phoneObservations.clear()
            self._sampledChats.clear()
            self.acknowledgedSelf.clear()

    def _matchesBotPreview(self, conversation, preview):
        body = previewBody(preview)
        sent = self.lastBotReply.get(conversation, "")
        if not body or not sent:
            return False
        first = body.splitlines()[0].strip()
        expectedFirst = sent.splitlines()[0].strip()
        expectedFlat = re.sub(r"\s+", " ", sent).strip()
        if sameMessageText(first, expectedFirst) or sameMessageText(first, expectedFlat):
            return True
        prefix = first.rstrip("….").strip()
        if first.endswith(("…", "...")) and len(prefix) >= 4:
            return expectedFirst.startswith(prefix) or expectedFlat.startswith(prefix)
        return len(prefix) >= 12 and (expectedFirst.startswith(prefix) or expectedFlat.startswith(prefix))

    # ---------- 查找 ----------

    def mainRoot(self):
        if self._mainHandle and isWindow(self._mainHandle):
            if restoreWindow(self._mainHandle) or self._mainControl is None:
                try:
                    self._mainControl = uia.ControlFromHandle(self._mainHandle)
                except Exception:
                    self._mainHandle = self._mainControl = None
            if self._mainControl is not None:
                return self._mainHandle, self._mainControl
        found = mainWindow(restore=True)
        if found:
            self._mainHandle, self._mainControl = found
            return found
        self._mainHandle = self._mainControl = None
        return None, None

    def _sessionListControl(self):
        handle, root = self.mainRoot()
        sessionList = findControl(root, 0.5, AutomationId="session_list")
        if sessionList is None:
            self._mainHandle = self._mainControl = None
            handle, root = self.mainRoot()
            sessionList = findControl(root, 0.5, AutomationId="session_list")
        return handle, sessionList

    def sessions(self):
        _, sessionList = self._sessionListControl()
        if sessionList is None:
            return None
        return [session for session in map(parseSession, sessionList.GetChildren()) if session]

    def _scrollSessionList(self, delta):
        """静默滚动左侧会话列表（WM_MOUSEWHEEL），返回 (是否移动, 新会话列表)。"""
        handle, sessionList = self._sessionListControl()
        if not handle or sessionList is None:
            return False, None
        before = [s.name for s in map(parseSession, sessionList.GetChildren()) if s]
        center = self._centerOf(sessionList)
        if not center:
            return False, None
        postWheel(handle, center[0], center[1], delta)
        time.sleep(0.18)
        afterSessions = self.sessions()
        if not afterSessions:
            return False, None
        after = [s.name for s in afterSessions]
        return after != before, afterSessions

    def _scrollSessionsToTop(self, topOrder, maxSteps):
        """将滚动过的会话列表滚回顶部，保持首屏会话和停靠项可见。"""
        if maxSteps <= 0:
            return
        for _ in range(maxSteps + 3):
            current = self.sessions()
            if not current or [s.name for s in current] == topOrder:
                break
            moved, _ = self._scrollSessionList(480)
            if not moved:
                break

    def findChatWindow(self, name):
        return next(((handle, control) for handle, control, title in chatWindows() if title == name), None)

    def _activeMainPage(self):
        handle, root = self.mainRoot()
        page = findControl(root, 0.2, AutomationId="chat_message_page")
        if page is None:
            return None
        return ChatPage(root, page, handle, False)

    def mainShows(self, name):
        chat = self._activeMainPage()
        return chat if chat and chat.title() == name else None

    def _centerOf(self, control):
        try:
            rect = control.BoundingRectangle
            if rect.width() > 0 and rect.height() > 0:
                return (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
        except Exception:
            pass
        return None

    def _waitOpened(self, name, epochGuard, seconds=1.2, behindHandle=None):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and epochGuard():
            time.sleep(0.1)
            shown = self.mainShows(name)
            if shown:
                return shown
            opened = self.findChatWindow(name)
            if opened:
                handle, control = opened
                restoreWindow(handle)
                if behindHandle and not isWechatHandle(behindHandle):
                    sendWindowBehind(handle, behindHandle)
                page = findControl(control, 0.4, AutomationId="chat_message_page")
                return ChatPage(control, page, handle, True)
        return None

    def openChat(self, name, session, epochGuard, report=None):
        existing = self.findChatWindow(name)
        if existing:
            handle, control = existing
            wasMinimized = isMinimized(handle)
            if restoreWindow(handle):
                control = uia.ControlFromHandle(handle)
            page = findControl(control, 0.5, AutomationId="chat_message_page")
            if report is not None:
                report.append("已有独立窗口")
            return ChatPage(control, page, handle, False, wasMinimized=wasMinimized)

        shown = self.mainShows(name)
        if shown:
            if report is not None:
                report.append("已在主窗口右侧打开")
            return shown
        if session is None or not epochGuard():
            return None

        prevFg = getForegroundWindow()
        behindHandle = prevFg if prevFg and not isWechatHandle(prevFg) else None
        mainHandle, _ = self.mainRoot()
        center = self._centerOf(session.control)
        invoke = session.control.GetPattern(uia.PatternId.InvokePattern)
        select = session.control.GetPattern(uia.PatternId.SelectionItemPattern)

        # 优先主窗口单击（不弹新独立窗），仅当主窗口窄到不显示右侧聊天区时再回退双击独立窗
        attempts = []
        if mainHandle and center:
            cx, cy = center
            attempts.append(("PostMessage单击", lambda: postClick(mainHandle, cx, cy, double=False)))
            attempts.append(("PostMessage双击", lambda: postClick(mainHandle, cx, cy, double=True)))
        if invoke:
            attempts.append(("Invoke", lambda: invoke.Invoke(waitTime=0)))
        if select:
            attempts.append(("Select", lambda: select.Select(waitTime=0)))

        for label, action in attempts:
            if not epochGuard():
                return None
            try:
                action()
            except Exception as error:
                if report is not None:
                    report.append(f"{label}异常({type(error).__name__})")
                continue
            opened = self._waitOpened(name, epochGuard, behindHandle=behindHandle)
            if opened is not None:
                if report is not None:
                    report.append(f"{label}成功")
                return opened
            if report is not None:
                report.append(f"{label}未打开")
        return None

    def _parkMainWindow(self, excludeName, sessions=None):
        """把主窗口右侧切回中立系统会话（优先文件传输助手），避免占着目标会话导致后续消息不计未读。"""
        mainHandle, _ = self.mainRoot()
        if not mainHandle:
            return
        candidates = sessions if sessions is not None else (self.sessions() or [])
        parking = next((s for s in candidates if s.name == "文件传输助手" and s.name != excludeName), None)
        if parking is None:
            parking = next(
                (s for s in candidates if s.name in systemChats and s.unread == 0 and s.name != excludeName),
                None,
            )
        if parking is None:
            return
        center = self._centerOf(parking.control)
        if center:
            postClick(mainHandle, *center, double=False)
            time.sleep(0.1)

    # ---------- 读取与手机活动检测 ----------

    def guessKind(self, session):
        if session.name in self.groupNames:
            return "group"
        if session.name in self.privateNames:
            return "friend"
        preview = session.preview or ""
        if (
            session.mention
            or "[有人@我]" in preview
            or "@所有人" in preview
            or "＠所有人" in preview
            or bool(extractPreviewSender(preview))
            or bool(groupCountSuffixPattern.search(session.name))
        ):
            return "group"
        return "friend"

    def _describeSelfItem(self, page, item):
        extracted = extractUiaTextMessage(item)
        if extracted:
            return extracted, ""
        text = (item.Name or "").strip()
        label = text or visualLabel(item) or item.ClassName or "[非文字消息]"
        cropHash = ""
        lastCapture = getattr(page, "lastCapture", None)
        if lastCapture is not None:
            try:
                rect = item.BoundingRectangle
            except Exception:
                rect = None
            dataUrl, _ = cropMessagePng(lastCapture, rect, getattr(page, "lastListRect", None), "self")
            if dataUrl:
                cropHash = hashlib.md5(dataUrl.encode("ascii")).hexdigest()[:12]
        return label, cropHash

    def _extractLatestSelf(self, page, rows):
        """从当前聊天页所有可见消息中找出最后一条己方（self）发言，返回 (文本/描述, 时间, 非文字哈希) 或 None。"""
        for item, direction, _, itemTs in reversed(rows):
            if direction != "self":
                continue
            text, cropHash = self._describeSelfItem(page, item)
            if text:
                return text, itemTs, cropHash
        return None

    def _otherSnapshot(self, rows):
        otherItems = [
            (item.ClassName or "", (item.Name or "").strip())
            for item, direction, *_ in rows
            if direction == "other"
        ]
        return tuple(otherItems[-2:])

    def _isExpectedSelf(self, conversation, selfText, selfTs, selfHash):
        s = self.lastBotReply.get(conversation, "")
        if s and sameMessageText(selfText, s):
            return True
        ack = self.acknowledgedSelf.get(conversation)
        if ack is not None:
            ackText, ackTs, ackHash = ack
            hashOk = (not selfHash) or (not ackHash) or (selfHash == ackHash)
            tsOk = (selfTs == ackTs) or (selfTs is None) or (ackTs is None)
            if sameMessageText(selfText, ackText) and hashOk and tsOk:
                return True
        return False

    def _selfUpdatedSinceWatch(self, watch, curText, curTs, curHash):
        if not curText:
            return False
        if not watch.watchedSelf:
            # 仅通过未读清零开始的监测没有己方快照，不能把历史气泡当作再次发言。
            return False
        if not sameMessageText(curText, watch.watchedSelf):
            return True
        if curHash and watch.watchedSelfHash and curHash != watch.watchedSelfHash:
            return True
        if isinstance(curTs, datetime) and isinstance(watch.watchedSelfTs, datetime) and curTs > watch.watchedSelfTs:
            return True
        return False

    def _startOrRestartWatch(self, conversation, selfText, selfTs, selfHash, otherSnap, reason, restarted=False):
        self._sampledChats.add(conversation)
        self.phoneWatches[conversation] = PhoneWatch(
            conversation=conversation,
            watchedSelf=selfText or "",
            deadline=time.monotonic() + self.phoneWatchSeconds,
            watchedSelfHash=selfHash or "",
            watchedSelfTs=selfTs,
            otherSnapshot=otherSnap,
        )
        if restarted:
            log(f"「{conversation}」监测期间检测到你从手机发出了新消息，重新开启 {self.phoneWatchSeconds:g} 秒监测。")
        else:
            log(f"检测到手机在线（{reason}），暂停全部会话的自动回复并开启 {self.phoneWatchSeconds:g} 秒监测。")

    def _detectSessionPhoneActivity(self, session, now):
        """根据连续两次会话列表观测判断手机活动，并更新该会话的监测期限。"""
        if session.name in systemChats:
            return False
        previous = self.phoneObservations.get(session.name)
        self.phoneObservations[session.name] = (session.unread, session.preview)
        if previous is None:
            return False
        baseUnread, basePreview = previous
        if any(token in session.preview for token in systemNoticeTokens):
            return False

        watch = self.phoneWatches.get(session.name)
        bodyChanged = previewBody(session.preview) != previewBody(basePreview)

        # 1) 未读从 >0 降到 0，但不是本程序刚刚打开的 -> 手机上已查看或回复
        if baseUnread > 0 and session.unread == 0:
            if not session.preview.strip() and basePreview.strip():
                # Qt 列表项刷新瞬间的残缺空帧，保留上一帧观测值防止误触发暂停
                self.phoneObservations[session.name] = previous
                return False
            openedAt = self.botOpened.pop(session.name, None)
            if openedAt is not None and now - openedAt < 8.0:
                return False
            self.baseline[session.name] = (0, session.preview)
            if watch is not None:
                watch.deadline = now + self.phoneWatchSeconds
                return False
            self._startOrRestartWatch(
                session.name,
                "",
                None,
                "",
                None,
                f"「{session.name}」的未读消息已在手机端被查看或回复",
            )
            return False

        # 预览变化也可能来自群推送、草稿、撤回等。只有已打开页面能核实方向。
        if not bodyChanged or session.unread != 0 or session.preview.startswith("[草稿]"):
            return False
        if self._matchesBotPreview(session.name, session.preview):
            return False
        if now - self.botSentAt.get(session.name, 0.0) < 3.0:
            return False
        if extractPreviewSender(session.preview):
            return False

        openPage = self.mainShows(session.name)
        if openPage is None:
            existing = self.findChatWindow(session.name)
            if existing and not isMinimized(existing[0]):
                pageCtrl = findControl(existing[1], 0.2, AutomationId="chat_message_page")
                openPage = ChatPage(existing[1], pageCtrl, existing[0], False)
        if openPage is None:
            return False
        ok, rows = openPage.messageItemsWithDirection(seconds=0.5)
        if not ok or not rows or rows[-1][1] != "self":
            return False
        latest = self._extractLatestSelf(openPage, rows)
        if not latest or self._isExpectedSelf(session.name, *latest):
            return False
        if watch and watch.watchedSelf and not self._selfUpdatedSinceWatch(watch, *latest):
            return False
        self.baseline[session.name] = (0, session.preview)
        self._startOrRestartWatch(
            session.name, *latest, self._otherSnapshot(rows),
            f"「{session.name}」出现新的己方消息", restarted=watch is not None,
        )
        return False

    def _newUnreadDelta(self, session):
        """结合当前接管周期的基线与配置，返回 (新增条数, 是否为基线外新出现的会话)。"""
        previous = self.baseline.get(session.name)
        if session.unread <= 0:
            self.baseline[session.name] = (0, session.preview)
            return 0, False
        if previous is None:
            if not self.replyExistingUnread and self.epochStart and session.lastTime:
                parsed = parseWechatTime(session.lastTime)
                if isOlderThan(parsed, self.epochStart - timedelta(minutes=1)):
                    self.baseline[session.name] = (session.unread, session.preview)
                    return 0, False
            return min(session.unread, MaxMessagesPerPoll), True
        baseUnread, basePreview = previous
        if (session.unread, session.preview) == previous:
            return 0, False
        if session.unread < baseUnread:
            self.baseline[session.name] = (session.unread, session.preview)
            return 0, False
        if session.unread > baseUnread:
            return min(session.unread - baseUnread, MaxMessagesPerPoll), False
        # 仅在 99+ 封顶时才按预览变化计 1 条，普通未读数不变但预览变化多为手机自己回复
        if session.unread >= 99 and previewBody(session.preview) != previewBody(basePreview):
            return 1, False
        return 0, False

    def _messagesFromRows(self, page, name, rows, kind, previewSender=""):
        rawItems = []
        lastCapture = getattr(page, "lastCapture", None)
        lastListRect = getattr(page, "lastListRect", None)
        for item, direction, _, _ in rows:
            if direction != "other":
                continue
            try:
                rect = item.BoundingRectangle
            except Exception:
                rect = None
            avSig = (
                extractRowAvatarSignature(lastCapture, rect, lastListRect, "other")
                if kind == "group" and lastCapture is not None
                else None
            )
            extractedText = extractUiaTextMessage(item)
            if extractedText:
                rawItems.append((extractedText, (), avSig, False))
                continue
            if self.enableVision:
                label = visualLabel(item)
                if label and lastCapture is not None:
                    dataUrl, _ = cropMessagePng(lastCapture, rect, lastListRect, direction)
                    if dataUrl:
                        rawItems.append((label, (dataUrl,), avSig, True))

        if not rawItems:
            return []

        # 群聊场景下，先用预览里的发送者昵称绑定最后一条对方消息的头像聚类
        if kind == "group" and previewSender:
            lastSig = rawItems[-1][2]
            if lastSig is not None:
                self.senderTracker.resolve(name, lastSig, hintName=previewSender)

        messages = []
        for idx, (msgText, images, avSig, needsSum) in enumerate(rawItems):
            if kind == "group":
                hint = previewSender if (idx == len(rawItems) - 1 and avSig is None) else ""
                senderKey, senderName = self.senderTracker.resolve(name, avSig, hintName=hint)
            else:
                senderKey, senderName = name, ""
            messages.append(
                Message(
                    name,
                    senderKey,
                    msgText,
                    (name, next(self.counter)),
                    kind,
                    images=images,
                    senderName=senderName,
                    needsSummary=needsSum,
                )
            )
        return messages

    def readTail(self, page, name, count, kind, fromNewSession=False, previewSender=""):
        ok, rows = page.messageItemsWithDirection()
        if not ok:
            if not self.warnedCapture:
                log("无法截取微信窗口画面来区分收发方向，已跳过读取以避免回复自己发的消息。")
                self.warnedCapture = True
            return []
        self.warnedCapture = False

        # 首次接管时，未读前的己方历史可能来自几天前。聊天时间分隔线只作近期证据。
        latestSelf = self._extractLatestSelf(page, rows)
        firstSample = name not in self._sampledChats
        if rows and rows[-1][1] in ("self", "other"):
            self._sampledChats.add(name)
        if latestSelf is not None:
            selfText, selfTs, selfHash = latestSelf
            recent = isinstance(selfTs, datetime) and selfTs >= datetime.now() - timedelta(seconds=self.phoneWatchSeconds)
            if firstSample and rows[-1][1] == "other" and not recent:
                self.acknowledgedSelf[name] = latestSelf
            if not self._isExpectedSelf(name, selfText, selfTs, selfHash):
                self._startOrRestartWatch(
                    name,
                    selfText,
                    selfTs,
                    selfHash,
                    self._otherSnapshot(rows),
                    f"「{name}」上一句己方发言不是助手所发",
                )
                return []

        tail = rows[-count:] if count > 0 else []
        oldCutoff = (self.epochStart - timedelta(minutes=6)) if self.epochStart else None
        if not self.replyExistingUnread and self.epochStart and tail:
            # 仅在关闭“接管已有未读”时，按时间分隔线过滤接管前的旧消息
            freshCutoff = self.epochStart - timedelta(minutes=1)
            if fromNewSession and len(tail) > 1:
                fresh = [row for row in tail if isinstance(row[3], datetime) and row[3] >= freshCutoff]
                tail = fresh if fresh else tail[-1:]
            tail = [row for row in tail if not isOlderThan(row[3], oldCutoff)]

        return self._messagesFromRows(page, name, tail, kind, previewSender=previewSender)

    def _releaseUnavailableWatch(self, conv, watch, reason):
        watch.verifyFailures += 1
        if watch.verifyFailures >= 2:
            if watch.watchedSelf:
                self.acknowledgedSelf[conv] = (watch.watchedSelf, watch.watchedSelfTs, watch.watchedSelfHash)
            self.phoneWatches.pop(conv, None)
            log(f"「{conv}」监测已满 {self.phoneWatchSeconds:g} 秒且{reason}，自动恢复接管。")
            return True
        watch.deadline = time.monotonic() + min(15.0, self.phoneWatchSeconds)
        return False

    def _checkExpiredWatches(self, sessions, scanAllowed, epochGuard):
        """复核已到期的 2 分钟手机监测会话：若最新己方发言有更新则重启 2 分钟，否则恢复接管。"""
        now = time.monotonic()
        expired = [(conv, w) for conv, w in list(self.phoneWatches.items()) if now >= w.deadline]
        if not expired:
            return []
        resumedMessages = []
        topOrder = [s.name for s in sessions]
        for conv, watch in expired:
            if not epochGuard():
                break
            session = next((s for s in sessions if s.name == conv), None)
            inScope = self.allows(conv) and (
                session is None or self.allows(conv, self.guessKind(session))
            )
            # 由未读清零触发的纯倒计时监测（watchedSelf 为空）或非白名单会话：绝不点开该会话消掉新未读
            if not watch.watchedSelf or not inScope:
                self.phoneWatches.pop(conv, None)
                self._sampledChats.discard(conv)
                if session is not None and session.unread == 0:
                    self.baseline[conv] = (0, session.preview)
                    self.phoneObservations[conv] = (0, session.preview)
                log(f"「{conv}」触发的 {self.phoneWatchSeconds:g} 秒手机在线暂停已到期，恢复自动接管。")
                continue
            scrolledSteps = 0
            self.botOpened[conv] = time.monotonic()
            prevFg = getForegroundWindow()
            mainHandle, _ = self.mainRoot()
            with suppressActivation(mainHandle, keepBehind=prevFg):
                if (
                    session is None
                    and self.scrollPages > 0
                    and self.findChatWindow(conv) is None
                    and self.mainShows(conv) is None
                ):
                    for _ in range(self.scrollPages):
                        if not epochGuard():
                            break
                        moved, pageSessions = self._scrollSessionList(-360)
                        if not moved or not pageSessions:
                            break
                        scrolledSteps += 1
                        session = next((s for s in pageSessions if s.name == conv), None)
                        if session is not None:
                            break
                page = self.openChat(conv, session, epochGuard)
                if page is None:
                    self.botOpened.pop(conv, None)
                    if scrolledSteps > 0:
                        self._scrollSessionsToTop(topOrder, scrolledSteps)
                    self._releaseUnavailableWatch(conv, watch, "会话已不在当前视野列表")
                    continue
                try:
                    ok, rows = page.messageItemsWithDirection(seconds=1.0)
                    knownDirs = [r[1] for r in rows if r[1] in ("self", "other")]
                    if not ok or not rows or not knownDirs:
                        self._releaseUnavailableWatch(conv, watch, "暂时无法读取会话消息方向")
                        continue
                    watch.verifyFailures = 0
                    latestSelf = self._extractLatestSelf(page, rows)
                    if latestSelf is not None and self._selfUpdatedSinceWatch(watch, *latestSelf):
                        self._startOrRestartWatch(
                            conv,
                            latestSelf[0],
                            latestSelf[1],
                            latestSelf[2],
                            self._otherSnapshot(rows),
                            f"「{conv}」监测期内最新己方发言已更新",
                            restarted=True,
                        )
                        if session is not None:
                            self.baseline[conv] = (0, session.preview)
                            self.phoneObservations[conv] = (0, session.preview)
                        continue

                    # 满 2 分钟未更新，确认恢复接管
                    if latestSelf is not None:
                        self.acknowledgedSelf[conv] = latestSelf
                    elif watch.watchedSelf:
                        self.acknowledgedSelf[conv] = (watch.watchedSelf, watch.watchedSelfTs, watch.watchedSelfHash)
                    self.phoneWatches.pop(conv, None)
                    log(f"「{conv}」已满 {self.phoneWatchSeconds:g} 秒未检测到你从手机发新消息，恢复自动接管。")
                    if session is not None:
                        # 刚刚已打开该会话，微信会将未读清零；记录基线为 0 并跳过旧快照防止短暂延迟重读
                        self.baseline[conv] = (0, session.preview)
                        self.phoneObservations[conv] = (0, session.preview)
                        if session.unread > 0:
                            self.skipped[conv] = (session.unread, session.preview)

                    # 若监测期间对方发了全新消息（不同于进入监测时的快照）且轮到回复，直接接管
                    otherSnap = self._otherSnapshot(rows)
                    if (
                        rows
                        and rows[-1][1] == "other"
                        and otherSnap
                        and (watch.otherSnapshot is not None or (session is not None and session.unread > 0))
                        and otherSnap != watch.otherSnapshot
                        and self.allows(conv)
                        and scanAllowed(conv)
                    ):
                        actual = "group" if page.isGroup() else "friend"
                        if self.allows(conv, actual):
                            trailingOther = []
                            for row in reversed(rows):
                                if row[1] != "other":
                                    break
                                trailingOther.append(row)
                                if len(trailingOther) >= MaxMessagesPerPoll:
                                    break
                            trailingOther.reverse()
                            previewSender = extractPreviewSender(session.preview) if (session and actual == "group") else ""
                            resumedMessages.extend(
                                self._messagesFromRows(page, conv, trailingOther, actual, previewSender=previewSender)
                            )
                finally:
                    if scrolledSteps > 0:
                        self._scrollSessionsToTop(topOrder, scrolledSteps)
                    if getattr(page, "isMainPage", lambda: False)():
                        self._parkMainWindow(conv, None if scrolledSteps > 0 else sessions)
                    page.finish()
        return resumedMessages

    def _scanSessionsBatch(self, sessions, scanAllowed, epochGuard, allowPark=True):
        """处理一批可见会话的手机活动检测与未读读取，返回 (消息列表, 待停靠会话名或 None)。"""
        messages = []
        openedMainName = None
        now = time.monotonic()
        for session in sessions:
            if not epochGuard():
                break
            self._detectSessionPhoneActivity(session, now)
        if self.phoneWatches:
            return [], None

        for session in sessions:
            if not epochGuard():
                break
            delta, fromNew = self._newUnreadDelta(session)
            if delta <= 0:
                self.skipped.pop(session.name, None)
                continue
            signature = (session.unread, session.preview)
            if self.skipped.get(session.name) == signature:
                continue
            if not self.allows(session.name) or not scanAllowed(session.name):
                self.baseline.setdefault(session.name, signature)
                continue
            kind = self.guessKind(session)
            if not self.allows(session.name, kind):
                self.skipped[session.name] = signature
                self.baseline.setdefault(session.name, signature)
                continue
            if kind == "group" and session.name not in self.alwaysReplyGroups:
                if not session.mention:
                    self.skipped[session.name] = signature
                    self.baseline.setdefault(session.name, signature)
                    continue
                if (
                    session.unread <= 1
                    and ("@所有人" in session.preview or "＠所有人" in session.preview)
                    and not isGroupMention(self.config, session.name, session.preview)
                ):
                    self.skipped[session.name] = signature
                    self.baseline.setdefault(session.name, signature)
                    continue

            self.botOpened[session.name] = time.monotonic()
            prevFg = getForegroundWindow()
            mainHandle, _ = self.mainRoot()
            with suppressActivation(mainHandle, keepBehind=prevFg):
                page = self.openChat(session.name, session, epochGuard)
                if page is None:
                    self.botOpened.pop(session.name, None)
                    if epochGuard():
                        log("有未读消息的会话没能打开，跳过。")
                        self.skipped[session.name] = signature
                    continue
                try:
                    actual = "group" if page.isGroup() else "friend"
                    if (
                        actual == "friend"
                        and session.name not in self.privateNames
                        and hasattr(page, "hasChatInput")
                        and not page.hasChatInput()
                    ):
                        log(f"UIA 跳过：「{session.name}」无聊天输入框（可能为公众号/服务号）。")
                        self.skipped[session.name] = signature
                    elif self.allows(session.name, actual):
                        previewSender = extractPreviewSender(session.preview) if actual == "group" else ""
                        messages.extend(
                            self.readTail(
                                page,
                                session.name,
                                delta,
                                actual,
                                fromNewSession=fromNew,
                                previewSender=previewSender,
                            )
                        )
                    # 打开会话本身就会清未读。读取慢时不能依赖 8 秒的点击豁免窗口。
                    self.phoneObservations[session.name] = (0, session.preview)
                    self.baseline[session.name] = (session.unread, session.preview)
                    if self.phoneWatches:
                        return [], openedMainName
                finally:
                    if getattr(page, "isMainPage", lambda: False)():
                        if allowPark:
                            self._parkMainWindow(session.name, sessions)
                        else:
                            openedMainName = session.name
                    page.finish()
        return messages, openedMainName

    def poll(self, scanAllowed, epochGuard):
        self._syncEpoch(epochGuard)
        messages, self.stash = self.stash, []
        sessions = self.sessions() if epochGuard() else None
        if not sessions:
            return messages

        if self.baseline is None:
            self._nextScrollScan = 0.0
            if not self.replyExistingUnread:
                self.baseline = {session.name: (session.unread, session.preview) for session in sessions}
                self.phoneObservations.update(self.baseline)
                existingUnread = sum(1 for session in sessions if session.unread > 0)
                log(f"已记录未读基线（跳过接管前已有的 {existingUnread} 个未读会话），等待新消息。")
                return messages
            self.baseline = {}
            existingUnread = sum(1 for session in sessions if session.unread > 0)
            log(f"已开始接管，将一并检查当前视野内已有的 {existingUnread} 个未读会话。")

        if time.monotonic() < self.replyResumeAt:
            for session in sessions:
                self._detectSessionPhoneActivity(session, time.monotonic())
            return messages

        if self.phoneWatches:
            for session in sessions:
                self._detectSessionPhoneActivity(session, time.monotonic())
            messages.extend(self._checkExpiredWatches(sessions, scanAllowed, epochGuard))
            if self.phoneWatches:
                return []
            sessions = self.sessions() if epochGuard() else None
            if not sessions:
                return messages

        topMsgs, _ = self._scanSessionsBatch(sessions, scanAllowed, epochGuard, allowPark=True)
        if self.phoneWatches:
            return []
        messages.extend(topMsgs)
        if messages or not epochGuard():
            return messages

        # 周期性静默向下滚动会话列表，巡检被置顶会话挤出首屏的未读消息
        nowMono = time.monotonic()
        if self.scrollPages > 0 and nowMono >= self._nextScrollScan:
            self._nextScrollScan = nowMono + self.scrollInterval
            topOrder = [s.name for s in sessions]
            visited = set(topOrder)
            scrolledSteps = 0
            pendingParkName = None
            try:
                for _ in range(self.scrollPages):
                    if not epochGuard():
                        break
                    moved, pageSessions = self._scrollSessionList(-360)
                    if not moved or not pageSessions:
                        break
                    scrolledSteps += 1
                    unseen = [s for s in pageSessions if s.name not in visited]
                    visited.update(s.name for s in pageSessions)
                    if not unseen:
                        continue
                    if not self.replyExistingUnread and not self._scrollBaselineDone:
                        for s in unseen:
                            self.baseline.setdefault(s.name, (s.unread, s.preview))
                        continue
                    pageMsgs, openedMain = self._scanSessionsBatch(unseen, scanAllowed, epochGuard, allowPark=False)
                    if openedMain:
                        pendingParkName = openedMain
                    if self.phoneWatches:
                        return []
                    if pageMsgs:
                        messages.extend(pageMsgs)
                        break
                self._scrollBaselineDone = True
            finally:
                if scrolledSteps > 0:
                    self._scrollSessionsToTop(topOrder, scrolledSteps)
                if pendingParkName:
                    self._parkMainWindow(pendingParkName)
        return messages

    # ---------- 发送 ----------

    def _hasUserRepliedInPage(self, page, conversation, allowTrailingBotSelf=False):
        ok, rows = page.messageItemsWithDirection(seconds=1.0)
        if not ok or not rows:
            return True
        latestSelf = self._extractLatestSelf(page, rows)
        if latestSelf is not None:
            selfText, selfTs, selfHash = latestSelf
            if not self._isExpectedSelf(conversation, selfText, selfTs, selfHash):
                self._startOrRestartWatch(
                    conversation,
                    selfText,
                    selfTs,
                    selfHash,
                    self._otherSnapshot(rows),
                    f"发送前检测到「{conversation}」上一句己方发言不是助手所发",
                )
                return True
        lastKnown = next((r[1] for r in reversed(rows) if r[1] in ("self", "other")), "unknown")
        if allowTrailingBotSelf and lastKnown == "self":
            return False
        return lastKnown != "other"

    def _waitCleared(self, value, seconds=0.5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if not (value.Value or "").strip():
                return True
            time.sleep(0.05)
        return not (value.Value or "").strip()

    @staticmethod
    def _inputMatches(actual, expected):
        a = (actual or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        b = (expected or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        return bool(a) and a == b

    def typeAndSend(self, page, text, epochGuard, conversation=None, allowTrailingBotSelf=False):
        """返回 (是否成功, 说明)。"""
        edit = findControl(page.control, 1.0, AutomationId="chat_input_field")
        if edit is None:
            return False, "找不到输入框"
        value = edit.GetPattern(uia.PatternId.ValuePattern)
        if value is None:
            return False, "输入框不支持 ValuePattern"
        if (value.Value or "").strip():
            return False, "输入框里已有草稿，为避免覆盖已跳过"
        if not epochGuard():
            return False, "检测到键鼠输入"
        value.SetValue(text, waitTime=0)
        time.sleep(0.15)
        if not (value.Value or "").strip():
            return False, "写入输入框失败"
        if not epochGuard():
            value.SetValue("", waitTime=0)
            return False, "检测到键鼠输入"

        button = findControl(page.control, 1.0, ClassName="mmui::XOutlineButton", Name="发送")
        def canSubmit():
            if not epochGuard() or not self._inputMatches(value.Value, text):
                return False
            if self.phoneWatches or (
                conversation is not None
                and self._hasUserRepliedInPage(page, conversation, allowTrailingBotSelf=allowTrailingBotSelf)
            ):
                return False
            return epochGuard() and self._inputMatches(value.Value, text)

        if button and page.handle and canSubmit():
            center = self._centerOf(button)
            if center:
                postClick(page.handle, *center)
                if self._waitCleared(value):
                    return True, "已通过“发送”按钮 PostMessage 发送"

        invoke = button.GetPattern(uia.PatternId.InvokePattern) if button else None
        if invoke and canSubmit():
            invoke.Invoke(waitTime=0)
            if self._waitCleared(value):
                return True, "已通过“发送”按钮 Invoke 发送"

        if page.handle and canSubmit():
            try:
                edit.SetFocus()
            except Exception:
                pass
            pressEnter(page.handle)
            if self._waitCleared(value):
                return True, "已通过回车发送"
        if self._inputMatches(value.Value, text):
            value.SetValue("", waitTime=0)
        return False, "未能确认仍可发送或消息已提交"

    def send(self, conversation, reply, epochGuard):
        self._syncEpoch(epochGuard)
        if self.phoneWatches or not epochGuard():
            return False
        sessions = self.sessions() or []
        if self.baseline is not None:
            for entry in sessions:
                self._detectSessionPhoneActivity(entry, time.monotonic())
            if self.phoneWatches:
                return False
        topOrder = [s.name for s in sessions]
        session = next((entry for entry in sessions if entry.name == conversation), None)
        scrolledSteps = 0
        self.botOpened[conversation] = time.monotonic()
        prevFg = getForegroundWindow()
        mainHandle, _ = self.mainRoot()
        with suppressActivation(mainHandle, keepBehind=prevFg):
            if (
                session is None
                and self.scrollPages > 0
                and self.findChatWindow(conversation) is None
                and self.mainShows(conversation) is None
            ):
                for _ in range(self.scrollPages):
                    if not epochGuard():
                        break
                    moved, pageSessions = self._scrollSessionList(-360)
                    if not moved or not pageSessions:
                        break
                    scrolledSteps += 1
                    session = next((entry for entry in pageSessions if entry.name == conversation), None)
                    if session is not None:
                        break
            page = self.openChat(conversation, session, epochGuard)
            if page is None:
                self.botOpened.pop(conversation, None)
                if scrolledSteps > 0:
                    self._scrollSessionsToTop(topOrder, scrolledSteps)
                log("发送前没能打开会话。")
                return False
            try:
                allowTrailingBotSelf = conversation in self._stashedAfterBotSend
                self._stashedAfterBotSend.discard(conversation)
                if self._hasUserRepliedInPage(page, conversation, allowTrailingBotSelf=allowTrailingBotSelf):
                    return False
                stashedFollowUp = False
                if session and session.unread > 0 and self.baseline is not None:
                    delta, fromNew = self._newUnreadDelta(session)
                    if delta > 0:
                        actual = "group" if page.isGroup() else "friend"
                        previewSender = extractPreviewSender(session.preview) if actual == "group" else ""
                        extraMsgs = self.readTail(
                            page,
                            conversation,
                            delta,
                            actual,
                            fromNewSession=fromNew,
                            previewSender=previewSender,
                        )
                        if extraMsgs:
                            self.stash.extend(extraMsgs)
                            stashedFollowUp = True
                    self.baseline[conversation] = (session.unread, session.preview)
                    if self.phoneWatches:
                        return False
                sent, reason = self.typeAndSend(
                    page, reply, epochGuard, conversation, allowTrailingBotSelf=allowTrailingBotSelf
                )
                if sent:
                    if stashedFollowUp:
                        self._stashedAfterBotSend.add(conversation)
                    cleaned = reply.strip()
                    self.recordBotReply(conversation, cleaned)
                    self.botSentAt[conversation] = time.monotonic()
                    if self.baseline is not None:
                        self.baseline[conversation] = (0, cleaned)
                    self.phoneObservations[conversation] = (0, cleaned)
                else:
                    log(f"发送未完成：{reason}。")
                return sent
            finally:
                if scrolledSteps > 0:
                    self._scrollSessionsToTop(topOrder, scrolledSteps)
                if getattr(page, "isMainPage", lambda: False)():
                    self._parkMainWindow(conversation, None if scrolledSteps > 0 else sessions)
                page.finish()
