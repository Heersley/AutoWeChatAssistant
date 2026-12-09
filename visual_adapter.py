"""微信 4.x 免 UIA 纯视觉适配器（适用于 Windows Server 2022 等无法暴露 UIA 控件树的环境）。

工作流程（零 UIA 依赖、零额外 OCR 包依赖）：
1. 仅通过 Win32 定位微信 4.x 顶层窗口并截取画面（PrintWindow，失败回退 BitBlt）。
2. 自动检测三栏边界（左侧导航栏、会话列表分隔线 splitterX、聊天标题底线 msgTopY、输入框顶线 inputTopY）。
3. 本地纯像素扫描会话列表头像右上角的微信红点/数字角标（无新未读时 0 次 API 调用）。
4. 仅对出现新红点（或像素变化）的会话行裁剪 3KB 小图，调一次 deepseek-flash 解析会话名与是否 [有人@我] 并缓存。
5. 点击进入符合规则的会话，按左右头像通道精确区分对方消息（other）与己方消息（self），
   截取尾部连续对方消息整块画面直接送给 deepseek-flash 多模态回复（文字、图片、表情包一并看懂）。
6. 通过剪贴板粘贴（Ctrl+V）+ 回车发送回复，完成后切回「文件传输助手」避免占用会话。
"""

import hashlib
import itertools
import json
import re
import time
from collections import deque
from dataclasses import dataclass

from openai import OpenAI

from core import Message, chatFilter, getApiKey, groupNickname, log, systemChats
from wechat import (
    bringToFront,
    captureWindow,
    clickScreen,
    clientOriginInCapture,
    cropCapturePng,
    ensureWindowSize,
    findWechatMainHandle,
    isWindow,
    restoreWindow,
    sendCtrlV,
    sendEnterKey,
    setClipboardText,
    user32,
)


@dataclass
class Layout:
    ox: int
    oy: int
    cw: int
    ch: int
    scale: float
    sessionLeft: int
    sessionTop: int
    splitterX: int
    msgTopY: int
    inputTopY: int


@dataclass
class RedRow:
    rowTop: int
    rowBottom: int
    rowCenterY: int
    badgeY: int
    hasRedMention: bool
    rowHash: str


def _medianByte(values):
    values.sort()
    return values[len(values) // 2]


def _colStats(capture, x, y1, y2, step=6):
    """采样列 x，返回 (纵向一致性 0..1, 与左右 3px 像素的平均色差)。"""
    bs, gs, rs = [], [], []
    diffs = []
    pixels, w = capture.pixels, capture.width
    xL, xR = max(0, x - 3), min(w - 1, x + 3)
    for y in range(y1, y2, step):
        row = y * w * 4
        off = row + x * 4
        b, g, r = pixels[off], pixels[off + 1], pixels[off + 2]
        bs.append(b)
        gs.append(g)
        rs.append(r)
        oL, oR = row + xL * 4, row + xR * 4
        dL = abs(b - pixels[oL]) + abs(g - pixels[oL + 1]) + abs(r - pixels[oL + 2])
        dR = abs(b - pixels[oR]) + abs(g - pixels[oR + 1]) + abs(r - pixels[oR + 2])
        diffs.append(min(dL, dR))
    if not bs:
        return 0.0, 0.0
    mb, mg, mr = _medianByte(bs[:]), _medianByte(gs[:]), _medianByte(rs[:])
    consistent = sum(1 for b, g, r in zip(bs, gs, rs) if abs(b - mb) + abs(g - mg) + abs(r - mr) <= 14)
    return consistent / len(bs), sum(diffs) / len(diffs)


def _rowStats(capture, y, x1, x2, step=10):
    """采样行 y，返回 (横向一致性 0..1, 与上下 4px 像素的平均色差, 上下背景一致性 0..1)。"""
    bs, gs, rs = [], [], []
    upB, upG, upR, dnB, dnG, dnR = [], [], [], [], [], []
    diffs = []
    pixels, w, h = capture.pixels, capture.width, capture.height
    yU, yD = max(0, y - 4), min(h - 1, y + 4)
    row, rowU, rowD = y * w * 4, yU * w * 4, yD * w * 4
    for x in range(x1, x2, step):
        off = row + x * 4
        b, g, r = pixels[off], pixels[off + 1], pixels[off + 2]
        bs.append(b)
        gs.append(g)
        rs.append(r)
        oU, oD = rowU + x * 4, rowD + x * 4
        ub, ug, ur = pixels[oU], pixels[oU + 1], pixels[oU + 2]
        db, dg, dr = pixels[oD], pixels[oD + 1], pixels[oD + 2]
        upB.append(ub); upG.append(ug); upR.append(ur)
        dnB.append(db); dnG.append(dg); dnR.append(dr)
        dU = abs(b - ub) + abs(g - ug) + abs(r - ur)
        dD = abs(b - db) + abs(g - dg) + abs(r - dr)
        diffs.append(min(dU, dD))
    if not bs:
        return 0.0, 0.0, 0.0
    mb, mg, mr = _medianByte(bs[:]), _medianByte(gs[:]), _medianByte(rs[:])
    consistent = sum(1 for b, g, r in zip(bs, gs, rs) if abs(b - mb) + abs(g - mg) + abs(r - mr) <= 14) / len(bs)
    mub, mug, mur = _medianByte(upB[:]), _medianByte(upG[:]), _medianByte(upR[:])
    mdb, mdg, mdr = _medianByte(dnB[:]), _medianByte(dnG[:]), _medianByte(dnR[:])
    upCons = sum(1 for b, g, r in zip(upB, upG, upR) if abs(b - mub) + abs(g - mug) + abs(r - mur) <= 22) / len(bs)
    dnCons = sum(1 for b, g, r in zip(dnB, dnG, dnR) if abs(b - mdb) + abs(g - mdg) + abs(r - mdr) <= 22) / len(bs)
    return consistent, sum(diffs) / len(diffs), min(upCons, dnCons)


def detectLayout(capture, ox=0, oy=0, cw=None, ch=None):
    """从微信 4.x 主窗口截图自动检测各区域边界。"""
    cw = cw if cw is not None else capture.width - ox
    ch = ch if ch is not None else capture.height - oy
    scale = capture.scale
    sessionLeft = ox + int(60 * scale)
    sessionTop = oy + int(88 * scale)

    # 1) 检测会话列表与右侧聊天区的竖向分隔线 splitterX
    splitMin = ox + int(220 * scale)
    splitMax = min(ox + int(480 * scale), ox + cw // 2)
    bestSplit, bestScore = ox + int(280 * scale), 0.0
    y1, y2 = oy + int(90 * scale), oy + ch - int(30 * scale)
    for x in range(splitMin, splitMax):
        cons, diff = _colStats(capture, x, y1, y2, step=max(4, int(12 * scale)))
        if cons >= 0.80 and diff >= 8.0:
            score = cons * min(diff, 60.0)
            if score > bestScore:
                bestScore, bestSplit = score, x

    # 2) 检测右侧聊天区底部的输入框顶部分隔线 inputTopY（要求分隔线及上下均为均匀纯色背景，排除聊天图片误判）
    rx1 = bestSplit + int(30 * scale)
    rx2 = ox + cw - int(30 * scale)
    inMin = oy + ch - int(260 * scale)
    inMax = oy + ch - int(78 * scale)
    bestInputY, bestInScore = oy + ch - int(118 * scale), 0.0
    if rx2 > rx1 + 40:
        for y in range(max(oy + int(200 * scale), inMin), min(oy + ch - 20, inMax)):
            cons, diff, bgCons = _rowStats(capture, y, rx1, rx2, step=max(6, int(14 * scale)))
            if cons >= 0.88 and bgCons >= 0.78 and diff >= 8.0:
                score = cons * bgCons * min(diff, 60.0)
                if score > bestInScore:
                    bestInScore, bestInputY = score, y

    # 3) 检测右侧标题栏底部分隔线 msgTopY（群聊有公告条时可能稍低）
    msgTopY = oy + int(88 * scale)
    if rx2 > rx1 + 40:
        for y in range(oy + int(68 * scale), min(bestInputY - int(80 * scale), oy + int(170 * scale))):
            cons, diff, bgCons = _rowStats(capture, y, rx1, rx2, step=max(6, int(14 * scale)))
            if cons >= 0.88 and bgCons >= 0.72 and diff >= 8.0:
                msgTopY = y + 2

    return Layout(ox, oy, cw, ch, scale, sessionLeft, sessionTop, bestSplit, msgTopY, bestInputY)


def _isWechatRed(b, g, r):
    """[有人@我] 提示文字的红色判断（较宽容，兼容字体抗锯齿）。"""
    return r >= 200 and g <= 105 and b <= 105 and (r - g) >= 100 and (r - b) >= 100


def _isWechatBadgeRed(b, g, r):
    """微信未读角标精确底色（#FA5151 / #F85454 附近），排除普通红/橙/暗红色头像误判。"""
    return r >= 230 and 55 <= g <= 112 and 55 <= b <= 112 and abs(g - b) <= 20 and (r - g) >= 125


def _regionFingerprint(capture, x1, y1, x2, y2, step=4):
    """对区域做低采样字节哈希，用于快速判断画面是否变化。"""
    x1, y1 = max(0, int(x1)), max(0, int(y1))
    x2, y2 = min(capture.width, int(x2)), min(capture.height, int(y2))
    pixels, w = capture.pixels, capture.width
    buf = bytearray()
    for y in range(y1, y2, step):
        row = y * w * 4
        for x in range(x1, x2, step):
            off = row + x * 4
            # 量化到 16 级避免亚像素渲染抖动导致哈希误变
            buf.append(pixels[off] >> 4)
            buf.append(pixels[off + 1] >> 4)
            buf.append(pixels[off + 2] >> 4)
    return hashlib.md5(bytes(buf)).hexdigest()


def findUnreadRows(capture, layout):
    """在会话列表头像右上角扫描微信红色未读角标（#FA5151），返回 RedRow 列表。"""
    scale = layout.scale
    rowH = int(73 * scale)
    x1 = max(0, layout.sessionLeft + int(44 * scale))
    x2 = min(layout.splitterX - 4, layout.sessionLeft + int(70 * scale))
    yStart = layout.sessionTop
    yEnd = layout.oy + layout.ch - int(16 * scale)
    if x2 <= x1 or yEnd <= yStart:
        return []

    pixels, w = capture.pixels, capture.width
    redYs = []
    for y in range(yStart, yEnd):
        row = y * w * 4
        hits = 0
        for x in range(x1, x2):
            off = row + x * 4
            if _isWechatBadgeRed(pixels[off], pixels[off + 1], pixels[off + 2]):
                hits += 1
        if hits >= 2:
            redYs.append((y, hits))

    clusters = []
    for y, hits in redYs:
        if clusters and y - clusters[-1][1] <= int(10 * scale):
            clusters[-1] = (clusters[-1][0], y, clusters[-1][2] + hits)
        else:
            clusters.append((y, y, hits))

    rows = []
    for cTop, cBot, totalHits in clusters:
        if totalHits < 6 or (cBot - cTop) > int(30 * scale):
            continue
        badgeY = (cTop + cBot) // 2
        rowTop = max(yStart, badgeY - int(18 * scale))
        rowBottom = min(layout.oy + layout.ch, rowTop + rowH)
        if rowBottom - rowTop < int(40 * scale):
            continue
        # 检查预览文字区是否有红色（[有人@我]）
        mx1 = layout.sessionLeft + int(66 * scale)
        mx2 = layout.splitterX - int(8 * scale)
        my1 = rowTop + int(28 * scale)
        my2 = rowBottom - int(6 * scale)
        mentionHits = 0
        for y in range(my1, my2, 2):
            row = y * w * 4
            for x in range(mx1, mx2, 2):
                off = row + x * 4
                if _isWechatRed(pixels[off], pixels[off + 1], pixels[off + 2]):
                    mentionHits += 1
                    if mentionHits >= 4:
                        break
            if mentionHits >= 4:
                break
        rowHash = _regionFingerprint(
            capture,
            layout.sessionLeft + int(48 * scale),
            rowTop + int(6 * scale),
            layout.splitterX - int(6 * scale),
            rowBottom - int(6 * scale),
            step=max(3, int(4 * scale)),
        )
        rows.append(RedRow(rowTop, rowBottom, (rowTop + rowBottom) // 2, badgeY, mentionHits >= 4, rowHash))
    return rows


def scanMessageAvatars(capture, layout):
    """在右侧消息区按左右头像通道找出所有可见消息，返回 [(topY, botY, 'other'|'self'), ...]。"""
    scale = layout.scale
    chatLeft = layout.splitterX + 2
    chatRight = layout.ox + layout.cw - 2
    y1 = layout.msgTopY + int(4 * scale)
    y2 = layout.inputTopY - int(4 * scale)
    if chatRight - chatLeft < int(180 * scale) or y2 - y1 < int(40 * scale):
        return []

    pixels, w = capture.pixels, capture.width
    bgX = min(chatRight - 1, chatLeft + max(3, int(6 * scale)))
    bgB, bgG, bgR = [], [], []
    stepBg = max(2, (y2 - y1) // 16)
    for y in range(y1, y2, stepBg):
        off = (y * w + bgX) * 4
        bgB.append(pixels[off])
        bgG.append(pixels[off + 1])
        bgR.append(pixels[off + 2])
    if not bgB:
        return []
    refB, refG, refR = _medianByte(bgB), _medianByte(bgG), _medianByte(bgR)

    def detectLane(lx1, lx2, side):
        lx1, lx2 = max(chatLeft, lx1), min(chatRight, lx2)
        if lx2 <= lx1 + 4:
            return []
        stepX = max(2, int(3 * scale))
        activeYs = []
        for y in range(y1, y2):
            row = y * w * 4
            total = diff = 0
            for x in range(lx1, lx2, stepX):
                off = row + x * 4
                total += 1
                if abs(pixels[off] - refB) + abs(pixels[off + 1] - refG) + abs(pixels[off + 2] - refR) > 24:
                    diff += 1
            if total and (diff / total) >= 0.25:
                activeYs.append(y)
        runs = []
        for y in activeYs:
            if runs and y - runs[-1][1] <= max(2, int(3 * scale)):
                runs[-1] = (runs[-1][0], y)
            else:
                runs.append((y, y))
        minH, maxH = int(20 * scale), int(58 * scale)
        return [(a, b, side) for a, b in runs if minH <= (b - a) <= maxH]

    inMin, inMax = int(16 * scale), int(64 * scale)
    avatars = detectLane(chatLeft + inMin, chatLeft + inMax, "other") + detectLane(
        chatRight - inMax, chatRight - inMin, "self"
    )
    avatars.sort(key=lambda item: item[0])
    return avatars


def _parseJsonObject(text):
    cleaned = (text or "").strip()
    match = re.search(r"\{.*\}", cleaned, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


class VisualWeChatAdapter:
    """免 UIA 纯视觉适配器，实现与 WeChatAdapter 相同的 poll / send / consumePhoneActivity 接口。"""

    def __init__(self, config):
        self.config = config
        self.allows = chatFilter(config)
        self.alwaysReplyGroups = set(config.get("alwaysReplyGroups", ()))
        self.replyExistingUnread = bool(config.get("replyExistingUnread", True))
        self.groupNames = set(config["groupChats"]) | set(config.get("groupNicknames", {})) | self.alwaysReplyGroups
        self.privateNames = set(config["privateChats"])
        self.knownNames = list(self.groupNames | self.privateNames | systemChats)
        self.counter = itertools.count()

        apiKey = getApiKey(config)
        if not apiKey:
            raise ValueError("请填写 deepseekApiKey 或设置 DEEPSEEK_API_KEY。")
        self.visionClient = OpenAI(
            api_key=apiKey,
            base_url=config.get("deepseekBaseUrl", "https://api.deepseek.com"),
            timeout=config["requestTimeout"],
            max_retries=0,
        )

        self.epochGuard = None
        self.initialized = False
        self.skippedHashes = set()
        self.rowMetaCache = {}
        self.lastMsgHash = {}
        self.lastSelfHash = {}
        self.lastRowY = {}
        self.botSentAt = {}
        self.lastAnyBotSentAt = 0.0
        self.seenOtherChats = set()
        self.ignoredPreviews = {}
        self.parkY = None
        self._phoneReason = None
        self._mainHandle = None
        self._lastStatus = None
        self.recentVisualKeys = deque(maxlen=100)

    def _syncEpoch(self, epochGuard):
        if self.epochGuard is not epochGuard:
            self.epochGuard = epochGuard
            self.initialized = False
            self.skippedHashes.clear()
            self._phoneReason = None

    def _markPhoneActivity(self, reason):
        if self._phoneReason is None:
            self._phoneReason = reason

    def consumePhoneActivity(self):
        reason, self._phoneReason = self._phoneReason, None
        return reason

    def _getHandle(self):
        if self._mainHandle and isWindow(self._mainHandle):
            restoreWindow(self._mainHandle)
            return self._mainHandle
        self._mainHandle = None
        handle = findWechatMainHandle(restore=True)
        if handle:
            ensureWindowSize(handle)
            self._mainHandle = handle
        return handle

    def _captureAndLayout(self):
        handle = self._getHandle()
        if not handle:
            if self._lastStatus != "no_window":
                log("未检测到微信 4.x 主窗口（微信可能已退出或掉登录），等待恢复。")
                self._lastStatus = "no_window"
            return None, None, None
        capture = captureWindow(handle)
        if capture is None:
            if self._lastStatus != "no_capture":
                log("截取微信画面失败（窗口可能最小化或系统锁屏），等待恢复。")
                self._lastStatus = "no_capture"
            return handle, None, None
        if self._lastStatus in ("no_window", "no_capture"):
            log("已恢复检测到微信 4.x 主窗口，继续视觉接管。")
        self._lastStatus = "ok"
        ox, oy, cw, ch = clientOriginInCapture(handle, capture)
        layout = detectLayout(capture, ox, oy, cw, ch)
        return handle, capture, layout

    def _matchKnownName(self, rawName):
        name = (rawName or "").strip()
        if not name:
            return ""
        if name in self.knownNames:
            return name
        trimmed = name.strip("….· ")
        if len(trimmed) >= 3:
            for matcher in (
                lambda k: k.startswith(trimmed),
                lambda k: k.endswith(trimmed),
                lambda k: trimmed in k or (len(k) >= 3 and k in trimmed),
            ):
                matches = [k for k in self.knownNames if matcher(k)]
                if len(matches) == 1:
                    return matches[0]
            # 容错：首字或个别字符识别偏差时，按字符集合重合度唯一归并到已知名称
            tSet = set(trimmed)
            scored = []
            for k in self.knownNames:
                if len(k) < 3:
                    continue
                kSet = set(k)
                overlap = len(tSet & kSet) / max(len(tSet), len(kSet))
                if overlap >= 0.72 and abs(len(trimmed) - len(k)) <= 3:
                    scored.append((overlap, k))
            if len(scored) == 1:
                return scored[0][1]
            if len(scored) > 1:
                scored.sort(reverse=True)
                if scored[0][0] - scored[1][0] >= 0.15:
                    return scored[0][1]
        return name

    def _identifyRow(self, capture, layout, row):
        cached = self.rowMetaCache.get(row.rowHash)
        if cached is not None:
            return cached
        scale = layout.scale
        # 保留完整会话行（含左侧头像留白），彻底避免切掉会话名称首字
        pngUrl, _ = cropCapturePng(
            capture,
            layout.sessionLeft + int(4 * scale),
            row.rowTop,
            layout.splitterX - int(4 * scale),
            row.rowBottom,
            maxSide=512,
        )
        if not pngUrl:
            return None
        hints = [n for n in sorted(self.groupNames | self.privateNames) if n]
        hintPart = f"；常见群/联系人参考名：{', '.join(hints[:12])}（若画面文字与其中某项一致或仅因宽度省略，请输出完整原名）" if hints else ""
        prompt = (
            "请识别这张微信左侧会话列表单行截图（左侧为头像，中间上方为完整会话名，下方为最新消息预览），只输出严格 JSON，不要额外文字："
            '{"name":"完整会话名称","kind":"friend或group","unread":true或false,"mention":true或false,"preview":"最新消息预览"}'
            "。规则："
            "1) name 必须从头完整读出不要漏首字；"
            "2) unread 仅当头像右上角确实贴有微信红色圆形红点或红底白字数字角标时为 true，若只是头像图片本身带红色则必须为 false；"
            "3) mention 仅在预览区出现红色[有人@我]字样时为 true；"
            "4) kind 仅当头像明显为多人拼图群头像、或名称明显为群聊、或预览明确以“群成员昵称: 消息”开头时为 group，单人头像及个人网名（含颜文字等）务必判为 friend"
            f"{hintPart}。"
        )
        try:
            resp = self.visionClient.chat.completions.create(
                model=self.config["deepseekModel"],
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": pngUrl}},
                        ],
                    }
                ],
                extra_body={"thinking": {"type": "disabled"}},
                max_tokens=160,
            )
            data = _parseJsonObject(resp.choices[0].message.content)
        except Exception as error:
            log(f"视觉识别会话行失败（{type(error).__name__}）。")
            return None
        if not data or not isinstance(data.get("name"), str) or not data["name"].strip():
            return None

        name = self._matchKnownName(data["name"])
        kind = "group" if name in self.groupNames else (
            "friend" if name in self.privateNames else ("group" if data.get("kind") == "group" else "friend")
        )
        unread = data.get("unread")
        unreadBool = True if unread is None else bool(unread)
        mention = bool(data.get("mention")) or row.hasRedMention
        preview = str(data.get("preview") or "").strip()
        meta = {"name": name, "kind": kind, "unread": unreadBool, "mention": mention, "preview": preview}
        if len(self.rowMetaCache) > 300:
            self.rowMetaCache.clear()
        self.rowMetaCache[row.rowHash] = meta
        return meta

    def _clickInWindow(self, handle, capture, bx, by):
        bringToFront(handle)
        time.sleep(0.06)
        clickScreen(capture.left + bx, capture.top + by)

    def _ensureParkY(self, capture, layout):
        """扫描会话列表前 5 行寻找「文件传输助手」等中立系统会话，供读发完后停靠。"""
        if self.parkY is not None:
            return self.parkY
        scale = layout.scale
        rowH = int(73 * scale)
        for idx in range(5):
            rTop = layout.sessionTop + idx * rowH
            rBot = min(layout.oy + layout.ch, rTop + rowH)
            if rBot - rTop < int(45 * scale):
                break
            row = RedRow(
                rTop,
                rBot,
                (rTop + rBot) // 2,
                rTop + int(18 * scale),
                False,
                _regionFingerprint(
                    capture,
                    layout.sessionLeft + int(48 * scale),
                    rTop + int(6 * scale),
                    layout.splitterX - int(6 * scale),
                    rBot - int(6 * scale),
                ),
            )
            meta = self._identifyRow(capture, layout, row)
            if meta and meta["name"] in systemChats:
                self.parkY = row.rowCenterY
                log(f"视觉模式已锁定停靠会话：「{meta['name']}」（第 {idx + 1} 行）。")
                return self.parkY
        self.parkY = 0
        log("提示：前 5 行未发现「文件传输助手」，建议将其置顶以便回复后自动停靠。")
        return self.parkY

    def _park(self, handle, capture, layout):
        parkY = self._ensureParkY(capture, layout)
        if parkY:
            clickX = (layout.sessionLeft + layout.splitterX) // 2
            self._clickInWindow(handle, capture, clickX, parkY)
            time.sleep(0.15)

    def poll(self, scanAllowed, epochGuard):
        self._syncEpoch(epochGuard)
        if not epochGuard():
            return []
        handle, capture, layout = self._captureAndLayout()
        if capture is None or layout is None:
            return []

        unreadRows = findUnreadRows(capture, layout)
        if not self.initialized:
            self.initialized = True
            self._ensureParkY(capture, layout)
            if not self.replyExistingUnread:
                for row in unreadRows:
                    self.skippedHashes.add(row.rowHash)
                log(f"免 UIA 视觉模式已启动（跳过已有 {len(unreadRows)} 个红点会话），等待新消息。")
                return []
            log(f"免 UIA 视觉模式已启动，检测到当前 {len(unreadRows)} 个未读红点会话。")

        messages = []
        for row in unreadRows:
            if not epochGuard():
                break
            if row.rowHash in self.skippedHashes:
                continue
            meta = self._identifyRow(capture, layout, row)
            if meta is None:
                continue
            name, kind, mention, preview = meta["name"], meta["kind"], meta["mention"], meta["preview"]
            if not meta.get("unread", True):
                log(f"视觉跳过：「{name}」头像本身偏红，并非真实未读角标。")
                self.skippedHashes.add(row.rowHash)
                self.ignoredPreviews[name] = preview
                continue
            if preview and self.ignoredPreviews.get(name) == preview:
                self.skippedHashes.add(row.rowHash)
                continue
            if not self.allows(name) or not scanAllowed(name) or not self.allows(name, kind):
                log(f"视觉跳过未读：「{name}」({kind}) -> 不在接管范围或系统会话。")
                self.skippedHashes.add(row.rowHash)
                continue
            if kind == "group" and name not in self.alwaysReplyGroups and not mention:
                log(f"视觉跳过未读：「{name}」(group) -> 未检测到 @ 我。")
                self.skippedHashes.add(row.rowHash)
                continue
            log(f"视觉发现未读：「{name}」({kind}, @我={mention}) -> 正在打开读取。")

            # 点击打开该会话
            clickX = (layout.sessionLeft + layout.splitterX) // 2
            self._clickInWindow(handle, capture, clickX, row.rowCenterY)
            time.sleep(0.35)
            _, chatCap, chatLayout = self._captureAndLayout()
            if chatCap is None or chatLayout is None:
                continue
            self.lastRowY[name] = row.rowCenterY

            avatars = scanMessageAvatars(chatCap, chatLayout)
            if not avatars:
                log(f"视觉跳过：「{name}」右侧消息区未检测到消息头像。")
                self.skippedHashes.add(row.rowHash)
                self.ignoredPreviews[name] = preview
                self._park(handle, chatCap, chatLayout)
                continue

            # 检查最后一条消息是否为己方发出（防止回自己或漏检手机回复）
            lastTop, lastBot, lastSide = avatars[-1]
            if lastSide == "self":
                selfHash = _regionFingerprint(
                    chatCap,
                    chatLayout.splitterX + int(64 * chatLayout.scale),
                    max(chatLayout.msgTopY, lastTop - int(10 * chatLayout.scale)),
                    chatLayout.ox + chatLayout.cw - int(64 * chatLayout.scale),
                    chatLayout.inputTopY - int(4 * chatLayout.scale),
                )
                prevSelfHash = self.lastSelfHash.get(name)
                self.lastSelfHash[name] = selfHash
                self.skippedHashes.add(row.rowHash)
                if preview:
                    self.ignoredPreviews[name] = preview
                nowMono = time.monotonic()
                recentBotSend = (nowMono - self.botSentAt.get(name, 0.0) <= 15.0) or (
                    nowMono - self.lastAnyBotSentAt <= 12.0
                )
                # 仅当本轮已活跃跟进过该会话且出现新的己方气泡，才判定为手机端新回复；
                # 首次打开就已有旧的己方消息（或误判红点）只跳过不暂停，避免误杀其他会话队列。
                if name in self.seenOtherChats and selfHash != prevSelfHash and not recentBotSend:
                    self._markPhoneActivity(f"「{name}」最新气泡为你从手机发出的回复")
                    self._park(handle, chatCap, chatLayout)
                    return []
                log(f"视觉跳过：「{name}」最新一条为己方发出，不重复回复。")
                self._park(handle, chatCap, chatLayout)
                continue

            self.seenOtherChats.add(name)
            self.ignoredPreviews.pop(name, None)

            # 收集尾部连续的对方消息区域，整块截图交给 deepseek-flash 多模态理解
            trailingOther = []
            for av in reversed(avatars):
                if av[2] != "other":
                    break
                trailingOther.append(av)
                if len(trailingOther) >= 4:
                    break
            firstTop = trailingOther[-1][0]
            scale = chatLayout.scale
            cropX1 = chatLayout.splitterX + int(64 * scale)
            cropX2 = chatLayout.ox + chatLayout.cw - int(20 * scale)
            cropY1 = max(chatLayout.msgTopY, firstTop - int(16 * scale))
            cropY2 = chatLayout.inputTopY - int(4 * scale)

            msgHash = _regionFingerprint(chatCap, cropX1, cropY1, cropX2, cropY2)
            if msgHash == self.lastMsgHash.get(name):
                self.skippedHashes.add(row.rowHash)
                self._park(handle, chatCap, chatLayout)
                continue
            self.lastMsgHash[name] = msgHash

            msgPng, _ = cropCapturePng(chatCap, cropX1, cropY1, cropX2, cropY2, maxSide=768)
            self._park(handle, chatCap, chatLayout)
            if not msgPng:
                continue

            if kind == "group" and name not in self.alwaysReplyGroups:
                nick = groupNickname(self.config, name)
                textHint = f"@{nick} 群里有人@你（最新预览：{preview}），请结合下方聊天截图直接回复对方。"
            else:
                previewPart = f"（最新预览：{preview}）" if preview else ""
                textHint = f"对方发来了新消息{previewPart}，请直接看下方聊天截图回复对方发来的文字、图片或表情包。"

            key = (name, msgHash, next(self.counter))
            messages.append(Message(name, "", textHint, key, kind, images=(msgPng,)))
            # 处理完一条刷新截图，避免列表顺序变化导致坐标错位
            break

        return messages

    def _makeRowAt(self, capture, layout, rowCenterY):
        scale = layout.scale
        rowH = int(73 * scale)
        rowTop = max(layout.sessionTop, int(rowCenterY - rowH // 2))
        rowBottom = min(layout.oy + layout.ch, rowTop + rowH)
        rowHash = _regionFingerprint(
            capture,
            layout.sessionLeft + int(48 * scale),
            rowTop + int(6 * scale),
            layout.splitterX - int(6 * scale),
            rowBottom - int(6 * scale),
            step=max(3, int(4 * scale)),
        )
        return RedRow(rowTop, rowBottom, (rowTop + rowBottom) // 2, rowTop + int(18 * scale), False, rowHash)

    def _locateConversationY(self, capture, layout, conversation):
        """确认目标会话当前在会话列表中的精确纵坐标，防止列表顺序变动导致发错人。"""
        scale = layout.scale
        rowH = int(73 * scale)
        savedY = self.lastRowY.get(conversation)
        candidates = []
        if savedY is not None:
            candidates.append(savedY)
            for step in (1, -1, 2, -2, 3):
                y = savedY + step * rowH
                if layout.sessionTop + int(20 * scale) <= y <= layout.oy + layout.ch - int(20 * scale):
                    candidates.append(y)
        else:
            y = layout.sessionTop + rowH // 2
            while y <= layout.oy + layout.ch - int(20 * scale):
                candidates.append(y)
                y += rowH

        for y in candidates:
            row = self._makeRowAt(capture, layout, y)
            meta = self._identifyRow(capture, layout, row)
            if meta and meta["name"] == conversation:
                self.lastRowY[conversation] = row.rowCenterY
                return row.rowCenterY
        return None

    def send(self, conversation, reply, epochGuard):
        self._syncEpoch(epochGuard)
        if not reply or not epochGuard():
            return False
        handle, capture, layout = self._captureAndLayout()
        if capture is None or layout is None:
            log("视觉发送失败：无法截取微信主窗口。")
            return False

        rowY = self._locateConversationY(capture, layout, conversation)
        if rowY is None:
            log(f"视觉发送已中止：在当前会话列表中未能确认「{conversation}」，避免发错人。")
            return False

        clickX = (layout.sessionLeft + layout.splitterX) // 2
        self._clickInWindow(handle, capture, clickX, rowY)
        time.sleep(0.35)
        _, chatCap, chatLayout = self._captureAndLayout()
        if chatCap is None or chatLayout is None:
            return False

        # 发送前再次检查最新气泡是否为手机端刚发的己方回复
        beforeAvatars = scanMessageAvatars(chatCap, chatLayout)
        if beforeAvatars and beforeAvatars[-1][2] == "self":
            lastTop = beforeAvatars[-1][0]
            selfHash = _regionFingerprint(
                chatCap,
                chatLayout.splitterX + int(64 * chatLayout.scale),
                max(chatLayout.msgTopY, lastTop - int(10 * chatLayout.scale)),
                chatLayout.ox + chatLayout.cw - int(64 * chatLayout.scale),
                chatLayout.inputTopY - int(4 * chatLayout.scale),
            )
            if selfHash != self.lastSelfHash.get(conversation):
                self._markPhoneActivity(f"发送前检测到你已在手机上回复「{conversation}」")
                self._park(handle, chatCap, chatLayout)
                return False

        if not epochGuard():
            self._park(handle, chatCap, chatLayout)
            return False

        # 发送前快照聊天区与输入框区域，用于确认粘贴和发送真的生效
        scale = chatLayout.scale
        msgBox = (
            chatLayout.splitterX + int(16 * scale),
            chatLayout.msgTopY,
            chatLayout.ox + chatLayout.cw - int(16 * scale),
            chatLayout.inputTopY - int(4 * scale),
        )
        inBox = (
            chatLayout.splitterX + int(16 * scale),
            chatLayout.inputTopY + int(4 * scale),
            chatLayout.ox + chatLayout.cw - int(16 * scale),
            chatLayout.oy + chatLayout.ch - int(48 * scale),
        )
        msgBeforeHash = _regionFingerprint(chatCap, *msgBox)
        inBeforeHash = _regionFingerprint(chatCap, *inBox)

        if not setClipboardText(reply):
            log("视觉发送失败：写入剪贴板失败。")
            self._park(handle, chatCap, chatLayout)
            return False

        # 点击输入框并粘贴：优先 inputTopY + 34px，若输入框像素未变化则回退到底部上方 78px 重试一次
        inputX = chatLayout.splitterX + int(120 * scale)
        candidateYs = [
            chatLayout.inputTopY + int(34 * scale),
            chatLayout.oy + chatLayout.ch - int(78 * scale),
        ]
        pasted = False
        for idxY, inputY in enumerate(candidateYs):
            if idxY > 0 and abs(inputY - candidateYs[0]) < int(14 * scale):
                continue
            self._clickInWindow(handle, chatCap, inputX, inputY)
            time.sleep(0.12)
            sendCtrlV()
            time.sleep(0.18)
            _, pasteCap, _ = self._captureAndLayout()
            if pasteCap is not None and _regionFingerprint(pasteCap, *inBox) != inBeforeHash:
                pasted = True
                break

        sendEnterKey()
        time.sleep(0.45)

        _, afterCap, afterLayout = self._captureAndLayout()
        if afterCap is not None and afterLayout is not None:
            afterAvatars = scanMessageAvatars(afterCap, afterLayout)
            msgAfterHash = _regionFingerprint(afterCap, *msgBox)
            sentNow = (msgAfterHash != msgBeforeHash) and bool(afterAvatars and afterAvatars[-1][2] == "self")
            # 若回车后聊天区尚未出现己方新消息，兜底点击右下角“发送”按钮
            if not sentNow:
                btnX = afterLayout.ox + afterLayout.cw - int(50 * scale)
                btnY = afterLayout.oy + afterLayout.ch - int(31 * scale)
                self._clickInWindow(handle, afterCap, btnX, btnY)
                time.sleep(0.45)
                _, afterCap, afterLayout = self._captureAndLayout()
                if afterCap is not None and afterLayout is not None:
                    afterAvatars = scanMessageAvatars(afterCap, afterLayout)
                    msgAfterHash = _regionFingerprint(afterCap, *msgBox)
                    sentNow = (msgAfterHash != msgBeforeHash) and bool(afterAvatars and afterAvatars[-1][2] == "self")

            if sentNow:
                self.lastSelfHash[conversation] = _regionFingerprint(
                    afterCap,
                    afterLayout.splitterX + int(64 * afterLayout.scale),
                    max(afterLayout.msgTopY, afterAvatars[-1][0] - int(10 * afterLayout.scale)),
                    afterLayout.ox + afterLayout.cw - int(64 * afterLayout.scale),
                    afterLayout.inputTopY - int(4 * afterLayout.scale),
                )
                nowMono = time.monotonic()
                self.botSentAt[conversation] = nowMono
                self.lastAnyBotSentAt = nowMono
                self._park(handle, afterCap, afterLayout)
                return True

            fgOk = user32.GetForegroundWindow() == handle
            log(
                f"视觉发送未确认生效：「{conversation}」(pasted={pasted}, fg={fgOk}, "
                f"inputTopY={chatLayout.inputTopY}, msgChanged={msgAfterHash != msgBeforeHash})。"
            )
            self._park(handle, afterCap, afterLayout)
            return False
        return False
