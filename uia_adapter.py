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
1. 每次进入空闲周期先记录当前未读基线，不碰空闲前已有的未读消息。
2. 通过 PrintWindow 截图分析消息行左右头像区与己方绿色气泡，区分对方消息（other）和
   己方消息（self），绝不回复自己发出或机器人发出的消息。
3. 监测会话列表与发送前最新气泡，发现用户在手机上阅读或回复微信时立即中止发送并通知
   核心循环暂停接管。
"""

import itertools
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta

import uiautomation as uia

from core import Message, chatFilter, log, systemChats
from wechat import (
    captureWindow,
    chatWindows,
    classifyMessageRow,
    closeWindow,
    cropMessagePng,
    findControl,
    getForegroundWindow,
    isMinimized,
    isWechatHandle,
    isWindow,
    mainWindow,
    minimizeWindow,
    postClick,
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
ImageItemClass = "mmui::ChatImageItemView"
StickerItemClasses = {"mmui::ChatEmotionItemView", "mmui::ChatEmojiItemView", "mmui::ChatStickerItemView"}
SeparatorClass = "mmui::ChatItemView"
ChatRoomTitleClass = "mmui::ChatTitleBarChatRoomView"
MaxMessagesPerPoll = 10


def visualLabel(item):
    """识别图片或表情包消息项，返回给模型的轻量中文占位描述；非图片/表情包返回 None。"""
    cls = item.ClassName or ""
    text = (item.Name or "").strip()
    if cls == ImageItemClass:
        return "[对方发了一张图片]"
    if cls in StickerItemClasses or text in ("动画表情", "[动画表情]"):
        return "[对方发了一个表情包]"
    return None

unreadPrefixPattern = re.compile(r"^(?:(?:\[有人@我\]|\[草稿\])\s*)*\[(\d+)\+?条\]\s*")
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


def previewBody(preview):
    """去掉预览末尾的时间/日期行，用于比较消息正文是否真的变化。"""
    lines = [line.strip() for line in (preview or "").splitlines() if line.strip()]
    while lines and timestampLinePattern.match(lines[-1]):
        lines.pop()
    return "\n".join(lines)


def parseSession(control):
    automationId = control.AutomationId or ""
    if not automationId.startswith(SessionPrefix):
        return None
    name = automationId[len(SessionPrefix):]
    text = control.Name or ""
    rawLines = [line.strip() for line in text.split("\n")[1:]]
    contentLines = [line for line in rawLines if line and line not in fixedLines]

    unread = 0
    mention = False
    cleanedLines = []
    for index, line in enumerate(contentLines):
        if index < 2:
            if "[有人@我]" in line:
                mention = True
            match = unreadPrefixPattern.match(line)
            if match and unread == 0:
                unread = int(match.group(1))
                rest = line[match.end():].strip()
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
    return Session(name, unread, preview, mention, control, lastTime)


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
        return findControl(self.control, 0.2, ClassName=ChatRoomTitleClass) is not None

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
    def __init__(self, config):
        self.allows = chatFilter(config)
        self.alwaysReplyGroups = set(config.get("alwaysReplyGroups", ()))
        self.replyExistingUnread = bool(config.get("replyExistingUnread", True))
        self.enableVision = bool(config.get("enableVision", True))
        self.groupNames = set(config["groupChats"]) | set(config.get("groupNicknames", {})) | self.alwaysReplyGroups
        self.privateNames = set(config["privateChats"])
        self.counter = itertools.count()
        self.epochGuard = None
        self.epochStart = None
        self.baseline = None
        self.stash = []
        self.skipped = {}
        self.botOpened = {}
        self.botSent = defaultdict(lambda: deque(maxlen=20))
        self.botSentAt = {}
        self._phoneReason = None
        self.warnedMainPage = False
        self.warnedCapture = False
        self._mainHandle = None
        self._mainControl = None

    def _syncEpoch(self, epochGuard):
        if self.epochGuard is not epochGuard:
            self.epochGuard = epochGuard
            self.epochStart = datetime.now()
            self.baseline = None
            self.stash.clear()
            self.skipped.clear()
            self.botOpened.clear()
            self._phoneReason = None

    def _markPhoneActivity(self, reason):
        if self._phoneReason is None:
            self._phoneReason = reason

    def consumePhoneActivity(self):
        reason, self._phoneReason = self._phoneReason, None
        return reason

    def _isBotMessage(self, conversation, text):
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        return cleaned in self.botSent.get(conversation, ())

    def _matchesBotPreview(self, conversation, preview):
        body = previewBody(preview)
        if not body:
            return False
        firstLine = body.splitlines()[0].strip()
        for sent in self.botSent.get(conversation, ()):
            sentFirst = sent.splitlines()[0].strip()
            if not sentFirst:
                continue
            prefix = sentFirst[:12]
            if firstLine == sentFirst or firstLine.startswith(prefix) or sentFirst.startswith(firstLine):
                return True
        return False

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

    def sessions(self):
        _, root = self.mainRoot()
        sessionList = findControl(root, 0.5, AutomationId="session_list")
        if sessionList is None:
            self._mainHandle = self._mainControl = None
            _, root = self.mainRoot()
            sessionList = findControl(root, 0.5, AutomationId="session_list")
            if sessionList is None:
                return None
        return [session for session in map(parseSession, sessionList.GetChildren()) if session]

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
        if session.mention or previewSenderPattern.search(session.preview):
            return "group"
        return "friend"

    def _detectSessionPhoneActivity(self, session, now):
        """从会话列表变化判断是否在手机上查看或回复了微信。"""
        if session.name in systemChats:
            return False
        previous = self.baseline.get(session.name)
        if previous is None:
            return False
        baseUnread, basePreview = previous
        if any(token in session.preview for token in systemNoticeTokens):
            return False

        # 1) 未读从 >0 降到 0，但不是本程序刚刚打开的
        if baseUnread > 0 and session.unread == 0:
            openedAt = self.botOpened.pop(session.name, None)
            if openedAt is not None and now - openedAt < 8.0:
                return False
            self._markPhoneActivity(f"「{session.name}」的未读消息已在手机端被查看或回复")
            return True

        # 2) 未读仍为 0（或未增长），但预览正文发生变化且不是机器人刚发出的回复
        bodyChanged = previewBody(session.preview) != previewBody(basePreview)
        if not bodyChanged:
            return False
        if session.unread > baseUnread:
            return False
        if self._matchesBotPreview(session.name, session.preview):
            return False
        if now - self.botSentAt.get(session.name, 0.0) < 3.0:
            return False
        if previewSenderPattern.search(session.preview):
            return False

        if session.unread == 0:
            # 若该会话正打开着（主窗口右侧或未最小化的独立窗口），确认最新气泡确实是己方发出再判定
            openPage = self.mainShows(session.name)
            if openPage is None:
                existing = self.findChatWindow(session.name)
                if existing and not isMinimized(existing[0]):
                    pageCtrl = findControl(existing[1], 0.2, AutomationId="chat_message_page")
                    openPage = ChatPage(existing[1], pageCtrl, existing[0], False)
            if openPage is not None:
                ok, rows = openPage.messageItemsWithDirection(seconds=0.5)
                if ok and rows:
                    lastItem, direction, *_ = rows[-1]
                    if direction != "self" or self._isBotMessage(session.name, lastItem.Name):
                        return False
                else:
                    return False
            self._markPhoneActivity(f"你在手机上向「{session.name}」发出了消息")
            return True

        if 0 < session.unread == baseUnread < 99:
            self._markPhoneActivity(f"你在手机上回复了「{session.name}」")
            return True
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

    def readTail(self, page, name, count, kind, fromNewSession=False):
        ok, rows = page.messageItemsWithDirection()
        if not ok:
            if not self.warnedCapture:
                log("无法截取微信窗口画面来区分收发方向，已跳过读取以避免回复自己发的消息。")
                self.warnedCapture = True
            return []
        self.warnedCapture = False

        tail = rows[-count:] if count > 0 else []
        oldCutoff = (self.epochStart - timedelta(minutes=6)) if self.epochStart else None
        if not self.replyExistingUnread and self.epochStart and tail:
            # 仅在关闭“接管已有未读”时，按时间分隔线过滤接管前的旧消息
            freshCutoff = self.epochStart - timedelta(minutes=1)
            if fromNewSession and len(tail) > 1:
                fresh = [row for row in tail if isinstance(row[3], datetime) and row[3] >= freshCutoff]
                tail = fresh if fresh else tail[-1:]
            tail = [row for row in tail if not isOlderThan(row[3], oldCutoff)]

        messages = []
        for item, direction, _, itemTs in tail:
            text = (item.Name or "").strip()
            if direction == "self":
                isOldSelf = oldCutoff is not None and isOlderThan(itemTs, oldCutoff)
                if text and not isOldSelf and not self._isBotMessage(name, text):
                    self._markPhoneActivity(f"「{name}」最新消息中包含你从手机发出的回复")
                    return []
                continue
            if direction != "other":
                continue
            if item.ClassName == TextItemClass and text:
                messages.append(Message(name, "", text, (name, next(self.counter)), kind))
                continue
            if self.enableVision:
                label = visualLabel(item)
                if label and getattr(page, "lastCapture", None) is not None:
                    try:
                        rect = item.BoundingRectangle
                    except Exception:
                        rect = None
                    dataUrl, _ = cropMessagePng(page.lastCapture, rect, getattr(page, "lastListRect", None), direction)
                    if dataUrl:
                        messages.append(Message(name, "", label, (name, next(self.counter)), kind, images=(dataUrl,)))
        return messages

    def poll(self, scanAllowed, epochGuard):
        self._syncEpoch(epochGuard)
        messages, self.stash = self.stash, []
        sessions = self.sessions() if epochGuard() else None
        if not sessions:
            return messages

        if self.baseline is None:
            if not self.replyExistingUnread:
                self.baseline = {session.name: (session.unread, session.preview) for session in sessions}
                existingUnread = sum(1 for session in sessions if session.unread > 0)
                log(f"已记录未读基线（跳过接管前已有的 {existingUnread} 个未读会话），等待新消息。")
                return messages
            self.baseline = {}
            existingUnread = sum(1 for session in sessions if session.unread > 0)
            log(f"已开始接管，将一并检查当前视野内已有的 {existingUnread} 个未读会话。")

        now = time.monotonic()
        for session in sessions:
            if not epochGuard():
                break
            if self._detectSessionPhoneActivity(session, now):
                return []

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
            if kind == "group" and session.name not in self.alwaysReplyGroups and not session.mention:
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
                    if self.allows(session.name, actual):
                        messages.extend(self.readTail(page, session.name, delta, actual, fromNewSession=fromNew))
                    self.baseline[session.name] = (session.unread, session.preview)
                    if self._phoneReason:
                        return []
                finally:
                    if getattr(page, "isMainPage", lambda: False)():
                        self._parkMainWindow(session.name, sessions)
                    page.finish()
        return messages

    # ---------- 发送 ----------

    def _hasUserRepliedInPage(self, page, conversation):
        ok, rows = page.messageItemsWithDirection(seconds=1.0)
        if not ok or not rows:
            return False
        lastItem, direction, *_ = rows[-1]
        if direction == "self" and not self._isBotMessage(conversation, lastItem.Name):
            self._markPhoneActivity(f"发送前检测到你已在手机上回复「{conversation}」")
            return True
        return False

    def _waitCleared(self, value, seconds=0.5):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if not (value.Value or "").strip():
                return True
            time.sleep(0.05)
        return not (value.Value or "").strip()

    def typeAndSend(self, page, text, epochGuard):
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
        if button and page.handle and epochGuard():
            center = self._centerOf(button)
            if center:
                postClick(page.handle, *center)
                if self._waitCleared(value):
                    return True, "已通过“发送”按钮 PostMessage 发送"

        invoke = button.GetPattern(uia.PatternId.InvokePattern) if button else None
        if invoke and epochGuard():
            invoke.Invoke(waitTime=0)
            if self._waitCleared(value):
                return True, "已通过“发送”按钮 Invoke 发送"

        if page.handle and epochGuard():
            try:
                edit.SetFocus()
            except Exception:
                pass
            pressEnter(page.handle)
            if self._waitCleared(value):
                return True, "已通过回车发送"
        if epochGuard():
            value.SetValue("", waitTime=0)
        return False, "尝试发送按钮和回车后输入框仍有内容，已清空"

    def send(self, conversation, reply, epochGuard):
        self._syncEpoch(epochGuard)
        sessions = self.sessions() or []
        session = next((entry for entry in sessions if entry.name == conversation), None)
        self.botOpened[conversation] = time.monotonic()
        prevFg = getForegroundWindow()
        mainHandle, _ = self.mainRoot()
        with suppressActivation(mainHandle, keepBehind=prevFg):
            page = self.openChat(conversation, session, epochGuard)
            if page is None:
                self.botOpened.pop(conversation, None)
                log("发送前没能打开会话。")
                return False
            try:
                if self._hasUserRepliedInPage(page, conversation):
                    return False
                if session and session.unread > 0 and self.baseline is not None:
                    delta, fromNew = self._newUnreadDelta(session)
                    if delta > 0:
                        actual = "group" if page.isGroup() else "friend"
                        self.stash.extend(self.readTail(page, conversation, delta, actual, fromNewSession=fromNew))
                    self.baseline[conversation] = (session.unread, session.preview)
                    if self._phoneReason:
                        return False
                sent, reason = self.typeAndSend(page, reply, epochGuard)
                if sent:
                    cleaned = reply.strip()
                    self.botSent[conversation].append(cleaned)
                    self.botSentAt[conversation] = time.monotonic()
                    if self.baseline is not None:
                        self.baseline[conversation] = (0, cleaned)
                else:
                    log(f"发送未完成：{reason}。")
                return sent
            finally:
                if getattr(page, "isMainPage", lambda: False)():
                    self._parkMainWindow(conversation, sessions)
                page.finish()
