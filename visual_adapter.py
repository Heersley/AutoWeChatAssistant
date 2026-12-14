"""微信 4.x 免 UIA 纯视觉适配器（适用于 Windows Server 2022 等无法暴露 UIA 控件树的环境）。

工作流程（零 UIA 依赖）：
1. 仅通过 Win32 定位微信 4.x 顶层窗口并截取画面（PrintWindow，失败回退 BitBlt）。
2. 自动检测三栏边界（左侧导航栏、会话列表分隔线 splitterX、聊天标题底线 msgTopY、输入框顶线 inputTopY）。
3. 本地纯像素扫描会话列表头像右上角的微信红点/数字角标（无新未读时 0 次 API 调用）。
4. 优先本地 OCR 识别会话行与聊天标题，低置信度回退视觉接口。
5. 点击进入符合规则的会话，按左右头像通道精确区分对方消息（other）与己方消息（self），
   截取尾部连续对方消息整块画面送给配置的主模型生成回复。
6. 通过剪贴板粘贴（Ctrl+V）+ 回车发送回复，完成后切回「文件传输助手」避免占用会话。
"""

from difflib import SequenceMatcher
import hashlib
import itertools
import json
import re
import time
from collections import deque
from dataclasses import dataclass

from openai import BadRequestError, OpenAI

from core import (
    Message,
    PhoneWatch,
    apiBackoffSeconds,
    apiExtraBody,
    chatFilter,
    extractPreviewSender,
    formatApiError,
    getApiKey,
    getBaseUrl,
    groupNickname,
    isGroupMention,
    log,
    sameMessageText,
    stripPreviewPrefix,
    systemChats,
    transientApiError,
)
from wechat import (
    SenderTracker,
    avatarDistance,
    bringToFront,
    captureWindow,
    clickScreen,
    clientOriginInCapture,
    computeAvatarSignature,
    cropCapturePng,
    ensureWindowSize,
    extractLaneAvatarSignature,
    findWechatMainHandle,
    getCursorPos,
    isCursorOverWechat,
    isWindow,
    lastInput,
    postWheel,
    restoreWindow,
    sendClearInput,
    sendCtrlV,
    sendEnterKey,
    setClipboardText,
    setCursorPos,
    user32,
    wheelScreen,
)


MediaPreviewTokens = (
    "[图片]", "[动画表情]", "[表情]", "[语音]", "[视频]", "[文件]",
    "[链接]", "[聊天记录]", "[引用]", "[小程序]", "[音乐]", "[位置]", "[视频号]",
)
groupCountSuffixPattern = re.compile(r"[（(]\d+[)）]\s*$")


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
    rowH: int = 73
    badgeX1: int = 104
    badgeX2: int = 130
    isServiceMenu: bool = False


@dataclass
class RedRow:
    rowTop: int
    rowBottom: int
    rowCenterY: int
    badgeY: int
    hasRedMention: bool
    rowHash: str
    titleHash: str = ""
    badgeConfirmed: bool | None = None  # None 表示仅用于定位或停靠的普通行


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


def _colEdgeStats(capture, x, y1, y2, step=6):
    """检测列 x 两侧的色阶跳变边界（适用于导航栏与会话列表分界），返回 (两侧纵向一致性 0..1, 左右平均色差)。"""
    lB, lG, lR = [], [], []
    rB, rG, rR = [], [], []
    diffs = []
    pixels, w = capture.pixels, capture.width
    xL, xR = max(0, x - 3), min(w - 1, x + 3)
    for y in range(y1, y2, step):
        row = y * w * 4
        oL, oR = row + xL * 4, row + xR * 4
        lb, lg, lr = pixels[oL], pixels[oL + 1], pixels[oL + 2]
        rb, rg, rr = pixels[oR], pixels[oR + 1], pixels[oR + 2]
        lB.append(lb); lG.append(lg); lR.append(lr)
        rB.append(rb); rG.append(rg); rR.append(rr)
        diffs.append(abs(lb - rb) + abs(lg - rg) + abs(lr - rr))
    if not lB:
        return 0.0, 0.0
    mlb, mlg, mlr = _medianByte(lB[:]), _medianByte(lG[:]), _medianByte(lR[:])
    mrb, mrg, mrr = _medianByte(rB[:]), _medianByte(rG[:]), _medianByte(rR[:])
    lCons = sum(1 for b, g, r in zip(lB, lG, lR) if abs(b - mlb) + abs(g - mlg) + abs(r - mlr) <= 18) / len(lB)
    rCons = sum(1 for b, g, r in zip(rB, rG, rR) if abs(b - mrb) + abs(g - mrg) + abs(r - mrr) <= 18) / len(rB)
    return min(lCons, rCons), sum(diffs) / len(diffs)


def _detectSessionRowGeometry(capture, sessionLeft, sessionTop, splitterX, bottomY, scale):
    """通过会话列表头像区自适应推算单行高度 rowH 与红点角标横坐标区间 [badgeX1, badgeX2]。"""
    defaultRowH = max(40, int(73 * scale))
    defaultX1 = max(0, sessionLeft + int(44 * scale))
    defaultX2 = min(splitterX - 4, sessionLeft + int(70 * scale))
    yStart = sessionTop
    yEnd = bottomY - int(16 * scale)
    if splitterX - sessionLeft < int(100 * scale) or yEnd - yStart < defaultRowH:
        return defaultRowH, defaultX1, defaultX2

    pixels, w = capture.pixels, capture.width
    bgX = min(splitterX - 2, sessionLeft + max(2, int(4 * scale)))
    bgB, bgG, bgR = [], [], []
    stepBg = max(2, (yEnd - yStart) // 16)
    for y in range(yStart, yEnd, stepBg):
        off = (y * w + bgX) * 4
        bgB.append(pixels[off])
        bgG.append(pixels[off + 1])
        bgR.append(pixels[off + 2])
    if not bgB:
        return defaultRowH, defaultX1, defaultX2
    refB, refG, refR = _medianByte(bgB), _medianByte(bgG), _medianByte(bgR)

    lx1 = sessionLeft + int(10 * scale)
    lx2 = min(splitterX - int(20 * scale), sessionLeft + int(66 * scale))
    if lx2 <= lx1 + 8:
        return defaultRowH, defaultX1, defaultX2

    stepX = max(2, int(3 * scale))
    stepY = max(1, int(2 * scale))
    activeYs = []
    for y in range(yStart, yEnd, stepY):
        row = y * w * 4
        total = diff = 0
        for x in range(lx1, lx2, stepX):
            off = row + x * 4
            total += 1
            if abs(pixels[off] - refB) + abs(pixels[off + 1] - refG) + abs(pixels[off + 2] - refR) > 22:
                diff += 1
        if total and (diff / total) >= 0.22:
            activeYs.append(y)

    runs = []
    gapLimit = max(stepY * 2, int(5 * scale))
    for y in activeYs:
        if runs and y - runs[-1][1] <= gapLimit:
            runs[-1] = (runs[-1][0], y)
        else:
            runs.append((y, y))

    minAvH, maxAvH = int(24 * scale), int(64 * scale)
    avatars = [(a, b) for a, b in runs if minAvH <= (b - a) <= maxAvH]
    if len(avatars) < 2:
        return defaultRowH, defaultX1, defaultX2

    centers = [(a + b) // 2 for a, b in avatars]
    minRowH, maxRowH = int(52 * scale), int(98 * scale)
    spacings = [centers[i + 1] - centers[i] for i in range(len(centers) - 1)]
    validSpacings = [d for d in spacings if minRowH <= d <= maxRowH]
    rowH = _medianByte(validSpacings[:]) if validSpacings else defaultRowH

    # 采样检测到的头像右边缘，动态定位红点角标横向窗口
    rxMin = sessionLeft + int(10 * scale)
    rxMax = min(splitterX - int(16 * scale), sessionLeft + int(76 * scale))
    rightEdges = []
    for avTop, avBot in avatars[:6]:
        sampleY1 = avTop + max(2, (avBot - avTop) // 4)
        sampleY2 = avBot - max(2, (avBot - avTop) // 4)
        if sampleY2 <= sampleY1:
            continue
        lastActiveX = None
        for x in range(rxMin, rxMax, max(1, int(2 * scale))):
            hits = total = 0
            for y in range(sampleY1, sampleY2, max(2, int(3 * scale))):
                off = (y * w + x) * 4
                total += 1
                if abs(pixels[off] - refB) + abs(pixels[off + 1] - refG) + abs(pixels[off + 2] - refR) > 22:
                    hits += 1
            if total and (hits / total) >= 0.35:
                lastActiveX = x
            elif lastActiveX is not None and x - lastActiveX >= int(6 * scale):
                break
        if lastActiveX is not None:
            rightEdges.append(lastActiveX)

    if rightEdges:
        avatarRightX = _medianByte(rightEdges[:])
        badgeX1 = max(sessionLeft + int(24 * scale), avatarRightX - int(16 * scale))
        badgeX2 = min(splitterX - 4, avatarRightX + int(18 * scale))
        if badgeX2 - badgeX1 < int(14 * scale):
            badgeX1, badgeX2 = defaultX1, defaultX2
    else:
        badgeX1, badgeX2 = defaultX1, defaultX2
    return rowH, badgeX1, badgeX2


def detectLayout(capture, ox=0, oy=0, cw=None, ch=None):
    """从微信 4.x 主窗口截图自动检测各区域边界、行高与角标位置（无法自信判定时回退经验值）。"""
    cw = cw if cw is not None else capture.width - ox
    ch = ch if ch is not None else capture.height - oy
    scale = capture.scale

    # 0) 检测左侧导航栏与会话列表之间的分界 sessionLeft（兼容阶跃色差与细分隔线）
    sessionLeft = ox + int(60 * scale)
    navMin = ox + int(44 * scale)
    navMax = min(ox + int(84 * scale), ox + cw // 4)
    y1, y2 = oy + int(90 * scale), oy + ch - int(30 * scale)
    bestNavScore = 0.0
    for x in range(navMin, navMax):
        cons, diff = _colEdgeStats(capture, x, y1, y2, step=max(4, int(12 * scale)))
        if cons >= 0.72 and diff >= 12.0:
            score = cons * min(diff, 90.0)
            if score > bestNavScore:
                bestNavScore = score
                sessionLeft = x + 1

    # 1) 检测会话列表与右侧聊天区的竖向分隔线 splitterX
    splitMin = max(sessionLeft + int(150 * scale), ox + int(220 * scale))
    splitMax = min(ox + int(480 * scale), ox + cw // 2)
    bestSplit, bestScore = ox + int(280 * scale), 0.0
    for x in range(splitMin, splitMax):
        cons, diff = _colStats(capture, x, y1, y2, step=max(4, int(12 * scale)))
        if cons >= 0.80 and diff >= 8.0:
            score = cons * min(diff, 60.0)
            if score > bestScore:
                bestScore, bestSplit = score, x

    # 2) 检测搜索栏底部到会话列表顶部的水平分隔线 sessionTop
    sessionTop = oy + int(88 * scale)
    sx1 = sessionLeft + int(12 * scale)
    sx2 = bestSplit - int(12 * scale)
    if sx2 > sx1 + 40:
        for y in range(oy + int(48 * scale), min(oy + ch - int(120 * scale), oy + int(116 * scale))):
            cons, diff, bgCons = _rowStats(capture, y, sx1, sx2, step=max(4, int(10 * scale)))
            if cons >= 0.85 and bgCons >= 0.65 and diff >= 6.0:
                sessionTop = y + 1

    # 3) 检测右侧聊天区底部的输入框顶部分隔线 inputTopY（要求分隔线及上下均为均匀纯色背景，排除聊天图片误判）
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

    # 若未检出常规聊天输入框分隔线，但在底部约 36~68px 处存在服务号/公众号底部菜单栏顶线，标记为服务号页面
    isServiceMenu = False
    if bestInScore == 0.0 and rx2 > rx1 + 40:
        menuMin = max(oy + int(200 * scale), oy + ch - int(68 * scale))
        menuMax = min(oy + ch - 16, oy + ch - int(36 * scale))
        for y in range(menuMin, menuMax):
            cons, diff, bgCons = _rowStats(capture, y, rx1, rx2, step=max(6, int(14 * scale)))
            if cons >= 0.85 and bgCons >= 0.65 and diff >= 7.0:
                isServiceMenu = True
                break

    # 4) 检测右侧标题栏底部分隔线 msgTopY（群聊有公告条时可能稍低）
    msgTopY = oy + int(88 * scale)
    if rx2 > rx1 + 40:
        for y in range(oy + int(68 * scale), min(bestInputY - int(80 * scale), oy + int(170 * scale))):
            cons, diff, bgCons = _rowStats(capture, y, rx1, rx2, step=max(6, int(14 * scale)))
            if cons >= 0.88 and bgCons >= 0.72 and diff >= 8.0:
                msgTopY = y + 2

    # 5) 自适应检测会话行高与未读角标横向窗口
    rowH, badgeX1, badgeX2 = _detectSessionRowGeometry(capture, sessionLeft, sessionTop, bestSplit, oy + ch, scale)

    return Layout(
        ox, oy, cw, ch, scale, sessionLeft, sessionTop, bestSplit, msgTopY, bestInputY,
        rowH=rowH, badgeX1=badgeX1, badgeX2=badgeX2, isServiceMenu=isServiceMenu,
    )


def _isWechatRed(b, g, r):
    """[有人@我] 提示文字的红色判断（较宽容，兼容字体抗锯齿）。"""
    return r >= 200 and g <= 105 and b <= 105 and (r - g) >= 100 and (r - b) >= 100


def _isWechatBadgeRed(b, g, r):
    """微信未读角标精确底色（#FA5151 / #F85454 附近），排除普通红/橙/暗红色头像误判。"""
    return r >= 230 and 55 <= g <= 112 and 55 <= b <= 112 and abs(g - b) <= 20 and (r - g) >= 125


def _fineRegionFingerprint(capture, x1, y1, x2, y2, scale=1.0):
    """输入框专用的高灵敏度采样指纹（2px 步长、64 级量化），防止 1~2 字极短回复落入粗网格缝隙漏检。"""
    x1, y1 = max(0, int(x1)), max(0, int(y1))
    x2, y2 = min(capture.width, int(x2)), min(capture.height, int(y2))
    step = max(1, int(2 * scale))
    pixels, w = capture.pixels, capture.width
    buf = bytearray()
    for y in range(y1, y2, step):
        row = y * w * 4
        for x in range(x1, x2, step):
            off = row + x * 4
            buf.append(pixels[off] >> 2)
            buf.append(pixels[off + 1] >> 2)
            buf.append(pixels[off + 2] >> 2)
    return hashlib.md5(bytes(buf)).hexdigest()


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


def _titleFingerprint(capture, layout, rowTop, rowBottom):
    """仅对会话行左上角“会话名称”文字墨迹算抗位移指纹（排除红点角标、底部消息预览、右侧时间与选中底色）。"""
    scale = layout.scale
    rowH = max(layout.rowH, rowBottom - rowTop)
    x1 = max(layout.sessionLeft + int(74 * scale), layout.badgeX2 + int(6 * scale))
    x2 = min(capture.width, layout.splitterX - int(66 * scale))
    y1 = max(0, int(rowTop + rowH * 0.10))
    y2 = min(capture.height, int(rowTop + rowH * 0.48))
    if x2 - x1 < int(14 * scale) or y2 - y1 < int(10 * scale):
        return ""

    pixels, w = capture.pixels, capture.width
    bgB, bgG, bgR = [], [], []
    stepBg = max(2, int(4 * scale))
    for y in (y1, max(y1, y2 - 1)):
        row = y * w * 4
        for x in range(x1, x2, stepBg):
            off = row + x * 4
            bgB.append(pixels[off])
            bgG.append(pixels[off + 1])
            bgR.append(pixels[off + 2])
    if not bgB:
        return ""
    refB, refG, refR = _medianByte(bgB), _medianByte(bgG), _medianByte(bgR)

    # 逐列扫描并遇大段空白即截断，彻底避免右侧时间文字（如 21:26 / 昨天）混入标题指纹
    gapLimit = max(14, int(18 * scale))
    minX, minY, maxX, maxY = x2, y2, x1, y1
    inkHits = 0
    seenInk = False
    blankCols = 0
    for x in range(x1, x2):
        colHit = False
        for y in range(y1, y2):
            off = (y * w + x) * 4
            b, g, r = pixels[off], pixels[off + 1], pixels[off + 2]
            if _isWechatBadgeRed(b, g, r):
                continue
            if abs(b - refB) + abs(g - refG) + abs(r - refR) > 30:
                colHit = True
                inkHits += 1
                if x < minX:
                    minX = x
                if x > maxX:
                    maxX = x
                if y < minY:
                    minY = y
                if y > maxY:
                    maxY = y
        if colHit:
            seenInk = True
            blankCols = 0
        elif seenInk:
            blankCols += 1
            if blankCols >= gapLimit:
                break
    if inkHits < 6 or (maxX - minX) < int(4 * scale) or (maxY - minY) < int(4 * scale):
        return ""

    stepHash = max(1, int(2 * scale))
    bw = (maxX - minX) // stepHash
    bh = (maxY - minY) // stepHash
    buf = bytearray([bw & 0xFF, bh & 0xFF])
    for y in range(minY, maxY + 1, stepHash):
        row = y * w * 4
        for x in range(minX, maxX + 1, stepHash):
            off = row + x * 4
            b, g, r = pixels[off], pixels[off + 1], pixels[off + 2]
            if _isWechatBadgeRed(b, g, r):
                buf.append(0)
                continue
            diff = abs(b - refB) + abs(g - refG) + abs(r - refR)
            buf.append(0 if diff < 28 else (1 if diff < 85 else 2))
    return hashlib.md5(bytes(buf)).hexdigest()


def _selfBubbleInkFingerprint(capture, box, scale):
    """对己方绿色文字气泡内部文字墨迹算抗纵向滚动指纹，既实现 0-API 复核又杜绝同尺寸不同句子的碰撞。"""
    if capture is None or box is None:
        return ""
    x1, y1, x2, y2 = box
    pad = max(4, int(5 * scale))
    ix1, iy1 = max(0, x1 + pad), max(0, y1 + pad)
    ix2, iy2 = min(capture.width, x2 - pad), min(capture.height, y2 - pad)
    if ix2 - ix1 < int(12 * scale) or iy2 - iy1 < int(10 * scale):
        return ""

    pixels, w = capture.pixels, capture.width
    borderB, borderG, borderR = [], [], []
    stepX = max(2, (ix2 - ix1) // 10)
    stepY = max(2, (iy2 - iy1) // 6)
    for x in range(ix1, ix2, stepX):
        for y in (iy1, iy2 - 1):
            off = (y * w + x) * 4
            borderB.append(pixels[off])
            borderG.append(pixels[off + 1])
            borderR.append(pixels[off + 2])
    for y in range(iy1, iy2, stepY):
        for x in (ix1, ix2 - 1):
            off = (y * w + x) * 4
            borderB.append(pixels[off])
            borderG.append(pixels[off + 1])
            borderR.append(pixels[off + 2])
    if not borderB:
        return ""
    fillB, fillG, fillR = _medianByte(borderB[:]), _medianByte(borderG[:]), _medianByte(borderR[:])
    # 仅对微信己方绿色文字气泡（浅色 #95EC69 / 深色 #28B561）生成文字墨迹指纹，图片/表情包走常规路径
    if not (fillG >= 100 and fillG - fillR >= 15 and fillG - fillB >= 15):
        return ""
    uniform = sum(
        1
        for b, g, r in zip(borderB, borderG, borderR)
        if abs(b - fillB) + abs(g - fillG) + abs(r - fillR) <= 28
    )
    if uniform / len(borderB) < 0.55:
        return ""

    minX, minY, maxX, maxY = ix2, iy2, ix1, iy1
    inkHits = 0
    for y in range(iy1, iy2):
        row = y * w * 4
        for x in range(ix1, ix2):
            off = row + x * 4
            if abs(pixels[off] - fillB) + abs(pixels[off + 1] - fillG) + abs(pixels[off + 2] - fillR) > 42:
                inkHits += 1
                if x < minX:
                    minX = x
                if x > maxX:
                    maxX = x
                if y < minY:
                    minY = y
                if y > maxY:
                    maxY = y
    if inkHits < 8 or (maxX - minX) < int(3 * scale) or (maxY - minY) < int(3 * scale):
        return ""

    stepHash = max(1, int(2 * scale))
    bw = maxX - minX
    bh = maxY - minY
    buf = bytearray([(bw >> 8) & 0xFF, bw & 0xFF, (bh >> 8) & 0xFF, bh & 0xFF])
    for y in range(minY, maxY + 1, stepHash):
        row = y * w * 4
        for x in range(minX, maxX + 1, stepHash):
            off = row + x * 4
            diff = abs(pixels[off] - fillB) + abs(pixels[off + 1] - fillG) + abs(pixels[off + 2] - fillR)
            buf.append(0 if diff < 35 else (1 if diff < 110 else 2))
    return hashlib.md5(bytes(buf)).hexdigest()


def findUnreadRows(capture, layout):
    """在会话列表头像右上角扫描微信红色未读角标（#FA5151），返回 RedRow 列表。"""
    scale = layout.scale
    rowH = layout.rowH
    x1 = max(0, layout.badgeX1)
    x2 = min(layout.splitterX - 4, layout.badgeX2)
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
    badgeOffsetY = max(int(12 * scale), int(rowH * 0.25))
    minRowH = max(int(36 * scale), int(rowH * 0.55))
    minBadgeSpacing = max(int(38 * scale), int(rowH * 0.62))
    for cTop, cBot, totalHits in clusters:
        if totalHits < 5 or (cBot - cTop) > int(30 * scale):
            continue
        badgeY = (cTop + cBot) // 2
        xs = [x for y in range(cTop, cBot + 1) for x in range(x1, x2)
              if _isWechatBadgeRed(*capture.pixel(x, y))]
        if not xs:
            continue
        # 若紧跟在上方已检出红点行下半部（间距 < 0.62*rowH 且贴近右侧文本区），实为同行的红色 [有人@我] 左缘而非新行角标
        if rows and (badgeY - rows[-1].badgeY) < minBadgeSpacing and min(xs) >= x2 - int(12 * scale):
            rows[-1].hasRedMention = True
            continue
        rowTop = max(yStart, badgeY - badgeOffsetY)
        rowBottom = min(layout.oy + layout.ch, rowTop + rowH)
        if rowBottom - rowTop < minRowH:
            continue
        # 检查预览文字区是否有红色（[有人@我]），严格限定下半行预览区避免被宽红点（如 99+）误触发
        mx1 = max(layout.sessionLeft + int(64 * scale), min(layout.badgeX2, layout.sessionLeft + int(66 * scale)))
        mx2 = layout.splitterX - int(8 * scale)
        my1 = rowTop + int(rowH * 0.48)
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
            max(layout.sessionLeft + int(32 * scale), layout.badgeX1),
            rowTop + int(6 * scale),
            layout.splitterX - int(6 * scale),
            rowBottom - int(6 * scale),
            step=max(3, int(4 * scale)),
        )
        titleHash = _titleFingerprint(capture, layout, rowTop, rowBottom)
        # 只有位置、尺寸和填充率均符合角标的红块（含免打扰小红点）才走本地路径。零散红色仍交给模型核实。
        width = max(xs) - min(xs) + 1
        height = cBot - cTop + 1
        confirmed = (
            max(4.0, 4 * scale) <= height <= 24 * scale and .65 <= width / height <= 2.7
            and .35 <= len(xs) / (width * height) <= 1.0
            and abs((min(xs) + max(xs)) - (x1 + x2)) <= 20 * scale
        )
        rows.append(RedRow(rowTop, rowBottom, (rowTop + rowBottom) // 2, badgeY, mentionHits >= 4,
                           rowHash, titleHash, confirmed))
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
        clipMinH = int(10 * scale)
        topClipLimit = y1 + int(6 * scale)
        return [
            (a, b, side)
            for a, b in runs
            if minH <= (b - a) <= maxH or (a <= topClipLimit and clipMinH <= (b - a) <= maxH)
        ]

    inMin, inMax = int(16 * scale), int(64 * scale)
    avatars = detectLane(chatLeft + inMin, chatLeft + inMax, "other") + detectLane(
        chatRight - inMax, chatRight - inMin, "self"
    )
    avatars.sort(key=lambda item: item[0])
    if avatars:
        return avatars

    # 兜底：单条超长消息占满整个可视区、顶部头像已滚出 msgTopY 时，按绿色气泡或左右停靠不对称性恢复方向
    midX1, midX2 = chatLeft + inMax, chatRight - inMax
    if midX2 - midX1 >= int(140 * scale) and y2 - y1 >= int(80 * scale):
        step = max(2, int(4 * scale))
        span = min(int(110 * scale), (midX2 - midX1) // 2)

        def bandStats(bx1, bx2):
            bx1, bx2 = max(chatLeft, bx1), min(chatRight, bx2)
            tot = dif = grn = 0
            for y in range(y1 + step, y2 - step, step * 2):
                row = y * w * 4
                for x in range(bx1, bx2, step):
                    off = row + x * 4
                    b, g, r = pixels[off], pixels[off + 1], pixels[off + 2]
                    tot += 1
                    if abs(b - refB) + abs(g - refG) + abs(r - refR) > 22:
                        dif += 1
                    if g >= 110 and g - r >= 20 and g - b >= 20:
                        grn += 1
            return (dif / tot if tot else 0.0), (grn / tot if tot else 0.0)

        leftOuter, _ = bandStats(chatLeft + inMin, chatLeft + inMax)
        rightOuter, _ = bandStats(chatRight - inMax, chatRight - inMin)
        innerLeft, _ = bandStats(midX1, midX1 + span)
        innerRight, rightGreen = bandStats(midX2 - span, midX2)
        anchorBot = min(y2, y1 + int(40 * scale))
        if rightGreen >= 0.06 and leftOuter < 0.05:
            return [(y1, anchorBot, "self")]
        if innerLeft >= 0.16 and rightOuter < 0.04 and innerLeft >= max(0.01, innerRight) * 1.8:
            return [(y1, anchorBot, "other")]
        if innerRight >= 0.16 and leftOuter < 0.04 and innerRight >= max(0.01, innerLeft) * 1.8:
            return [(y1, anchorBot, "self")]
    return []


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


def _visualBool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return {"true": True, "false": False}.get(value.strip().lower())
    return None


def _cleanVisualMemory(preview):
    """提取适合持久化到长期记忆的干净预览文本，彻底剥离给模型的看图指令与界面标签。"""
    cleaned = stripPreviewPrefix(preview)
    return cleaned or "[图片/表情包或媒体消息]"


def _needsVisualSummary(preview, bubbleCount):
    """判断是否需要并发调一次轻量 VLM 摘要（多条连发、截断预览或媒体占位符）。"""
    if bubbleCount > 1:
        return True
    cleaned = stripPreviewPrefix(preview)
    if not cleaned:
        return True
    if cleaned.endswith(("…", "...")):
        return True
    if any(token in cleaned for token in MediaPreviewTokens):
        return True
    return False


class VisualWeChatAdapter:
    """免 UIA 纯视觉适配器，实现与 WeChatAdapter 相同的 poll / send 接口。"""

    usesSyntheticInput = True

    def __init__(self, config):
        self.config = config
        self.allows = chatFilter(config)
        self.alwaysReplyGroups = set(config.get("alwaysReplyGroups", ()))
        self.replyExistingUnread = bool(config.get("replyExistingUnread", True))
        self.scrollPages = int(config.get("sessionScrollPages", 0))
        self.scrollInterval = float(config.get("sessionScrollInterval", 30))
        self.phoneWatchSeconds = float(config.get("phoneWatchSeconds", 120))
        self.groupNames = set(config["groupChats"]) | set(config.get("groupNicknames", {})) | self.alwaysReplyGroups
        self.privateNames = set(config["privateChats"])
        self.knownNames = list(self.groupNames | self.privateNames | systemChats)
        self.counter = itertools.count()

        apiKey = getApiKey(config)
        if not apiKey:
            raise ValueError("请填写 deepseekApiKey 或设置 DEEPSEEK_API_KEY。")
        self.visionClient = OpenAI(
            api_key=apiKey, base_url=getBaseUrl(config), timeout=config["requestTimeout"], max_retries=0
        )

        self.epochGuard = None
        self.initialized = False
        self._scrollBaselineDone = False
        self._nextScrollScan = 0.0
        self.stash = []
        self._stashedAfterBotSend = set()
        self.skippedHashes = set()
        self.rowMetaCache = {}
        self.titleIdentityCache = {}
        self._gridCache = {}
        self._readKinds = {}
        # 接管范围随进程启动时的配置固定。仅缓存静态规则排除的群，跨接管周期保留。
        self._excludedGroups = {}
        self.lastMsgHash = {}
        self.lastSelfHash = {}
        self.lastBotSelfHash = {}
        self.lastBotSelfInk = {}
        self._selfBubbleTextCache = {}
        self._selfBubbleInkCache = {}
        self.lastBotReply = {}
        self.acknowledgedSelf = {}
        self._sampledChats = set()
        self.phoneWatches = {}
        self.phoneCooldownUntil = 0.0
        self._cooldownActive = False
        self._observedUnreadTitles = {}
        self._visionResumeAt = 0.0
        self._localReader = None
        self.replyResumeAt = 0.0
        self._botTouchedTitles = {}
        self._botTouchedNames = {}
        self._visionDropExtra = False
        self._visionExtra400Count = 0
        self._rowFailBackoff = {}
        self.lastRowY = {}
        self.botSentAt = {}
        self.lastAnyBotSentAt = 0.0
        self.seenOtherChats = set()
        self.ignoredPreviews = {}
        self.parkY = None
        self._parkTitle = ""
        self._mainHandle = None
        self._lastStatus = None
        self._syntheticSeq = 0
        self._syntheticMarker = None
        self.senderTracker = SenderTracker()
        self.recentVisualKeys = deque(maxlen=100)

    def isPhonePaused(self):
        return bool(self.phoneWatches) or time.monotonic() < self.phoneCooldownUntil

    def _markBotTouched(self, conversation="", titleHash=""):
        now = time.monotonic()
        if titleHash:
            self._botTouchedTitles[titleHash] = now
            self._observedUnreadTitles.pop(titleHash, None)
        if conversation:
            self._botTouchedNames[conversation] = now
            for th, info in list(self._observedUnreadTitles.items()):
                if info.get("name") == conversation:
                    self._observedUnreadTitles.pop(th, None)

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
        self.ignoredPreviews.pop(conversation, None)

    def _syncEpoch(self, epochGuard):
        if self.epochGuard is not epochGuard:
            self.epochGuard = epochGuard
            self.initialized = False
            self._scrollBaselineDone = False
            self._nextScrollScan = 0.0
            self.stash.clear()
            self._stashedAfterBotSend.clear()
            self.skippedHashes.clear()
            self._observedUnreadTitles.clear()
            self._rowFailBackoff.clear()
            self._sampledChats.clear()
            self.acknowledgedSelf.clear()
            self._readKinds.clear()

    def _captureExternalCursor(self):
        if self.config.get("onlyWhenPcIdle", False):
            return None, self._syntheticSeq
        try:
            pos = getCursorPos()
            if not isCursorOverWechat(pos):
                return pos, self._syntheticSeq
        except Exception:
            pass
        return None, self._syntheticSeq

    def _restoreExternalCursor(self, savedPos, startSeq):
        if savedPos is not None and self._syntheticSeq != startSeq:
            try:
                setCursorPos(*savedPos)
                self._noteSyntheticInput()
            except Exception:
                pass

    def _noteSyntheticInput(self):
        """在 SendInput 之后记录最新系统输入序号，避免 onlyWhenPcIdle 模式下误判自己操作。"""
        try:
            _, marker = lastInput()
        except Exception:
            marker = None
        self._syntheticSeq += 1
        self._syntheticMarker = marker

    def syntheticInputState(self):
        return self._syntheticSeq, self._syntheticMarker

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
        gridKey = (ox, oy, cw, ch, round(layout.scale, 2))
        savedGrid = self._gridCache.get(gridKey)
        if savedGrid is None:
            if len(self._gridCache) > 8:
                self._gridCache.clear()
            self._gridCache[gridKey] = (
                layout.sessionLeft, layout.sessionTop, layout.splitterX,
                layout.rowH, layout.badgeX1, layout.badgeX2,
            )
        else:
            # 同一窗口尺寸下锁稳左侧栏几何参数，避免 1~2px 浮动导致会话行缓存失效
            (
                layout.sessionLeft, layout.sessionTop, layout.splitterX,
                layout.rowH, layout.badgeX1, layout.badgeX2,
            ) = savedGrid
        return handle, capture, layout

    @staticmethod
    def _looksTruncated(rawName):
        s = (rawName or "").strip()
        return s.endswith(("…", "..", "."))

    def _matchKnownName(self, rawName):
        name = (rawName or "").strip()
        if not name:
            return ""
        if name in self.knownNames:
            return name
        trimmed = name.strip("….· ")
        if trimmed != name or name.endswith("."):
            trimmed = re.sub(r"[1l|]?[.…·]+$", "", name).strip()
        if len(trimmed) >= 3:
            for matcher in (
                lambda k: k.startswith(trimmed),
                lambda k: k.endswith(trimmed),
                lambda k: trimmed in k or (len(k) >= 3 and k in trimmed),
            ):
                matches = [k for k in self.knownNames if matcher(k)]
                if len(matches) == 1:
                    return matches[0]
            # 容错：首字或个别形近字识别偏差（如“干饭”->“平饭”）时，按序列相似度与字符重合度唯一归并
            tSet = set(trimmed)
            scored = []
            for k in self.knownNames:
                if len(k) < 3 or abs(len(trimmed) - len(k)) > 3:
                    continue
                kSet = set(k)
                overlap = len(tSet & kSet) / max(len(tSet), len(kSet))
                seqRatio = SequenceMatcher(None, trimmed, k).ratio()
                if overlap >= 0.72 and seqRatio >= 0.75:
                    scored.append((max(overlap, seqRatio), k))
            if len(scored) == 1:
                return scored[0][1]
            if len(scored) > 1:
                scored.sort(reverse=True)
                if scored[0][0] - scored[1][0] >= 0.12:
                    return scored[0][1]
        return name

    def _visionCreate(self, messages, maxTokens, booleanFields=()):
        if time.monotonic() < self._visionResumeAt:
            raise RuntimeError("视觉接口退避中")
        for attempt in range(2):
            try:
                response = self._visionRequest(messages, maxTokens)
                content = (response.choices[0].message.content or "").strip() if response.choices else ""
                data = _parseJsonObject(content) if booleanFields else {}
                if content and data is not None and all(_visualBool(data.get(k)) is not None for k in booleanFields):
                    return response
                if attempt:
                    raise ValueError("视觉模型连续返回空内容或无效字段")
                maxTokens = max(maxTokens, 1024)
            except Exception as error:
                if attempt or not transientApiError(error):
                    delay = apiBackoffSeconds(error)
                    if delay:
                        self._visionResumeAt = time.monotonic() + delay
                        log(f"视觉接口暂停 {delay} 秒（{formatApiError(error)}），保留尚未打开的未读。")
                    raise
            time.sleep(0.5)

    def _visionRequest(self, messages, maxTokens):
        visionModel = self.config.get("visionModel") or ""
        mainModel = self.config["deepseekModel"]
        model = visionModel or mainModel
        extra = (
            None
            if self._visionDropExtra
            else apiExtraBody(self.config, model=model, modeKey="visionDisableThinking")
        )
        effectiveMax = max(maxTokens, 300) if extra else max(maxTokens, 8192)
        kwargs = {
            "model": model,
            "messages": messages,
            "max_tokens": effectiveMax,
        }
        if extra:
            kwargs["extra_body"] = extra
        try:
            return self.visionClient.chat.completions.create(**kwargs)
        except BadRequestError:
            # 1) 网关或上游节点拒绝关闭思考参数（HTTP 400）时，立即去掉 extra_body 重试一次
            if extra:
                try:
                    resp = self.visionClient.chat.completions.create(
                        model=model,
                        messages=messages,
                        max_tokens=max(maxTokens, 8192),
                    )
                    self._visionExtra400Count += 1
                    if self._visionExtra400Count >= 2 and not self._visionDropExtra:
                        self._visionDropExtra = True
                        log(f"视觉模型「{model}」多次因关闭思考参数返回 400，已自动停用该参数继续识图。")
                    return resp
                except BadRequestError:
                    pass
            # 2) 若配置了独立 visionModel 仍报 400（如部分节点异常/不兼容），自动回退主模型重试一次
            if visionModel and visionModel != mainModel:
                mainExtra = apiExtraBody(self.config, model=mainModel, modeKey="disableThinking")
                fbKwargs = {
                    "model": mainModel,
                    "messages": messages,
                    "max_tokens": max(maxTokens, 300) if mainExtra else max(maxTokens, 8192),
                }
                if mainExtra:
                    fbKwargs["extra_body"] = mainExtra
                return self.visionClient.chat.completions.create(**fbKwargs)
            raise

    def _readLocal(self, method, *args):
        if self._localReader is False:
            return None
        try:
            if self._localReader is None:
                from local_ocr import LocalOCR
                self._localReader = LocalOCR()
                log("本地 RapidOCR 已启用，会话名称和标题优先在本机识别。")
            return getattr(self._localReader, method)(*args)
        except Exception as error:
            self._localReader = False
            log(f"本地 OCR 不可用（{type(error).__name__}），已回退视觉接口。请检查 requirements.txt 安装结果。")
            return None

    def _identifyRow(self, capture, layout, row, allowRemote=True):
        nowMono = time.monotonic()
        backoff = self._rowFailBackoff.get(row.rowHash)
        cached = self.rowMetaCache.get(row.rowHash)
        if cached and (cached["unread"] or row.badgeConfirmed is None or (backoff and nowMono < backoff[0])):
            return cached
        if backoff is not None and nowMono < backoff[0]:
            return None
        if row.badgeConfirmed is not False:
            local = self._readLocal("session", capture, layout, row)
            if local:
                rawName, preview = local
                matched = self._matchKnownName(rawName)
                truncated = self._looksTruncated(rawName) and matched not in self.knownNames
                groupHint = (
                    matched in self.groupNames
                    or rawName.endswith("群")
                    or bool(extractPreviewSender(preview))
                    or row.hasRedMention
                    or any(tok in preview for tok in ("[有人@我]", "[有人＠我]", "有人@我", "有人＠我", "@所有人", "＠所有人"))
                )
                # 若已限定 groupChats 且当前行为群聊、前缀也不匹配任何已知接管群，即使名字省略也可直接本地判定跳过
                excludedTruncatedGroup = (
                    truncated and groupHint and bool(self.config.get("groupChats")) and matched not in self.groupNames
                )
                if not truncated or excludedTruncatedGroup:
                    return self._cacheRow(
                        row,
                        {
                            "name": matched,
                            "kind": "group" if groupHint else "friend",
                            "unread": bool(row.badgeConfirmed),
                            "mention": row.hasRedMention,
                            "preview": preview,
                        },
                        local=True,
                    )
        if not allowRemote or time.monotonic() < self._visionResumeAt:
            return None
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
            '{"name":"完整会话名称","kind":"friend","unread":true,"mention":false,"preview":"最新消息预览"}'
            "。规则："
            "1) name 必须从头完整读出不要漏首字；"
            "2) unread 仅当头像右上角确实贴有微信红色圆形红点或红底白字数字角标时为 true，若只是头像图片本身带红色则必须为 false；"
            "3) mention 仅在预览区出现红色[有人@我]字样时为 true；"
            "4) kind：只要头像为多人拼图、名称明显为群聊、或预览含[有人@我]/@所有人/“群成员昵称: 消息”前缀，务必判为 group；仅确认是单人私聊时才判为 friend"
            f"{hintPart}。"
        )
        try:
            resp = self._visionCreate(
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": pngUrl}},
                        ],
                    }
                ],
                maxTokens=160, booleanFields=("unread", "mention"),
            )
            rawContent = (resp.choices[0].message.content or "").strip()
            data = _parseJsonObject(rawContent)
            if (not data or not isinstance(data.get("name"), str) or not data["name"].strip()
                    or data.get("kind") not in ("group", "friend")
                    or _visualBool(data.get("unread")) is None or _visualBool(data.get("mention")) is None):
                rcLen = len(getattr(resp.choices[0].message, "reasoning_content", None) or "")
                failCount = (backoff[1] if backoff else 0) + 1
                self._rowFailBackoff[row.rowHash] = (time.monotonic() + min(30.0, 3.0 * failCount), failCount)
                log(f"视觉识别会话字段无效（content={len(rawContent)}, thinking={rcLen}），稍后重试。")
                return None
        except Exception as error:
            failCount = (backoff[1] if backoff else 0) + 1
            delay = max(apiBackoffSeconds(error), min(30.0, 3.0 * (2 ** min(failCount - 1, 3))))
            if len(self._rowFailBackoff) > 200:
                self._rowFailBackoff.clear()
            self._rowFailBackoff[row.rowHash] = (time.monotonic() + delay, failCount)
            if failCount == 1 or failCount % 3 == 0:
                log(f"视觉识别会话行失败（{formatApiError(error)}），{delay:g} 秒后重试。")
            return None
        return self._cacheRow(row, data)

    def _cacheRow(self, row, data, local=False):
        name = self._matchKnownName(data["name"])
        unreadBool = _visualBool(data["unread"])
        preview = str(data.get("preview") or "").strip()
        mention = bool(
            _visualBool(data["mention"])
            or row.hasRedMention
            or any(tok in preview for tok in ("[有人@我]", "[有人＠我]", "有人@我", "有人＠我"))
        )

        # 强规则防漏判：私聊绝不会出现 [有人@我]、@所有人 或 “群成员: 消息” 预览
        hardGroupSignal = (
            name in self.groupNames
            or mention
            or "@所有人" in preview
            or "＠所有人" in preview
            or "[有人@我]" in preview
            or "[有人＠我]" in preview
            or bool(extractPreviewSender(preview))
            or bool(groupCountSuffixPattern.search(name))
        )
        if name in self.groupNames:
            kind = "group"
        elif name in self.privateNames:
            kind = "friend"
        elif hardGroupSignal:
            kind = "group"
        else:
            kind = "group" if data.get("kind") == "group" else "friend"

        meta = {"name": name, "kind": kind, "unread": unreadBool, "mention": mention, "preview": preview,
                "source": "本地 OCR" if local else "视觉接口"}
        if row.badgeConfirmed is None:
            # 定位会话或停靠时读取的是普通已读行：不写入失败退避，同时缓存标题墨迹加速后续 0-API 找行
            if row.titleHash and not self._looksTruncated(name):
                if len(self.titleIdentityCache) > 600:
                    for oldKey in list(self.titleIdentityCache)[:100]:
                        self.titleIdentityCache.pop(oldKey, None)
                self.titleIdentityCache[row.titleHash] = {"name": name, "kind": kind}
        elif not unreadBool:
            # 候选红点行被判定为假红点（如红色头像）：30 秒后允许复查，不污染标题缓存
            self._rowFailBackoff[row.rowHash] = (time.monotonic() + 30, 0)
        else:
            self._rowFailBackoff.pop(row.rowHash, None)
            if row.titleHash:
                if len(self.titleIdentityCache) > 600:
                    for oldKey in list(self.titleIdentityCache)[:100]:
                        self.titleIdentityCache.pop(oldKey, None)
                self.titleIdentityCache[row.titleHash] = {"name": name, "kind": kind}
        if len(self.rowMetaCache) > 400:
            for oldKey in list(self.rowMetaCache)[:100]:
                self.rowMetaCache.pop(oldKey, None)
        self.rowMetaCache[row.rowHash] = meta
        return meta

    @staticmethod
    def _normTitle(text):
        return (text or "").strip().replace("～", "~")

    def _checkHeader(self, title, name):
        if not isinstance(title, str) or not title.strip():
            return None
        title = title.strip()
        count = re.search(r"[（(]\s*(\d{1,6})\s*[)）]$", title)
        base = title[:count.start()].strip() if count else title
        if not base or base.endswith(("…", "..")) or self._normTitle(base) != self._normTitle(name):
            return None
        if count:
            log(f"标题核验：「{name}」右侧标题含人数后缀（{count[1]}）。")
            return "group"
        return "friend"

    def _verifyChatKindFromTitleBar(self, chatCap, chatLayout, name):
        """逐次核实当前页面的完整标题与人数，不缓存模型猜测。"""
        title = self._readLocal("header", chatCap, chatLayout)
        if title:
            result = self._checkHeader(title, name)
            if result is None:
                log(f"本地标题「{title}」与列表「{name}」不一致，停止操作该会话。")
            return result
        scale = chatLayout.scale
        tx1 = chatLayout.splitterX + int(10 * scale)
        ty1 = chatLayout.oy + int(4 * scale)
        tx2 = chatLayout.ox + chatLayout.cw - int(10 * scale)
        ty2 = min(chatLayout.msgTopY, chatLayout.oy + int(90 * scale))
        tx2 = min(tx2, tx1 + int(520 * scale))
        titlePng, _ = cropCapturePng(chatCap, tx1, ty1, tx2, ty2, maxSide=1024)
        if not titlePng:
            return None
        prompt = (
            "逐字抄录微信聊天窗口左上角完整标题，保留实际可见的括号和人数，禁止推断、补字或添加人数。"
            '只输出 JSON：{"title":"原文"}。看不清时 title 留空。'
        )
        try:
            resp = self._visionCreate(
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": titlePng}},
                        ],
                    }
                ],
                maxTokens=100,
            )
            data = _parseJsonObject(resp.choices[0].message.content)
        except Exception as error:
            log(f"视觉标题核验失败（{formatApiError(error)}）。")
            return None
        return self._checkHeader(data.get("title"), name) if data else None

    def _verifyPersonalMention(self, msgPng, nick):
        """核验需 @ 群聊的最新对方消息截图是否真的个人 @ 了主人，排除 @所有人 误触发。"""
        if not msgPng or not nick:
            return False
        prompt = (
            f'请严格检查这张微信群聊消息截图，判断其中对方发出的消息：'
            f'1) 是否包含"@所有人"或"＠所有人"（atAll）；'
            f'2) 是否明确"@"了个人昵称"{nick}"（atMe；注意：只有"@所有人"时 atMe 必须为 false）。'
            '只输出严格 JSON：{"atAll":true或false,"atMe":true或false}，不要其他文字。'
        )
        try:
            resp = self._visionCreate(
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": msgPng}},
                        ],
                    }
                ],
                maxTokens=50, booleanFields=("atAll", "atMe"),
            )
            data = _parseJsonObject(resp.choices[0].message.content)
        except Exception as error:
            log(f"视觉核验群 @ 归属失败（{formatApiError(error)}），为防误回 @所有人 已保守跳过。")
            return False
        return bool(data and _visualBool(data.get("atAll")) is False and _visualBool(data.get("atMe")) is True)

    def _tightSelfBubbleBox(self, capture, layout, avatars, selfIdx):
        """定位指定己方（self）消息气泡的紧包围盒，滚动位移后仍保持内容指纹稳定。"""
        scale = layout.scale
        selfTop, _, _ = avatars[selfIdx]
        chatLeft = layout.splitterX + 2
        chatRight = layout.ox + layout.cw - 2
        y1 = max(layout.msgTopY, selfTop - int(10 * scale))
        if selfIdx + 1 < len(avatars):
            y2 = min(layout.inputTopY - int(4 * scale), avatars[selfIdx + 1][0] - int(6 * scale))
        else:
            y2 = layout.inputTopY - int(4 * scale)
        x1 = chatLeft + int(24 * scale)
        x2 = chatRight - int(64 * scale)
        if x2 - x1 < int(24 * scale) or y2 - y1 < int(16 * scale):
            return None

        bgX = min(chatRight - 1, chatLeft + max(3, int(6 * scale)))
        bgB, bgG, bgR = [], [], []
        stepBg = max(1, (y2 - y1) // 8)
        for y in range(y1, y2, stepBg):
            b, g, r = capture.pixel(bgX, y)
            bgB.append(b)
            bgG.append(g)
            bgR.append(r)
        if not bgB:
            return x1, y1, x2, y2
        refB, refG, refR = _medianByte(bgB), _medianByte(bgG), _medianByte(bgR)

        pixels, w = capture.pixels, capture.width
        step = max(2, int(3 * scale))
        minX, minY, maxX, maxY = x2, y2, x1, y1
        for y in range(y1, y2, step):
            row = y * w * 4
            for x in range(x1, x2, step):
                off = row + x * 4
                if abs(pixels[off] - refB) + abs(pixels[off + 1] - refG) + abs(pixels[off + 2] - refR) > 20:
                    if x < minX:
                        minX = x
                    if x > maxX:
                        maxX = x
                    if y < minY:
                        minY = y
                    if y > maxY:
                        maxY = y
        pad = max(3, int(4 * scale))
        if maxX - minX >= int(14 * scale) and maxY - minY >= int(14 * scale):
            return max(x1, minX - pad), max(y1, minY - pad), min(x2, maxX + pad), min(y2, maxY + pad)
        return x1, y1, x2, y2

    def _readSelfBubbleText(self, bubblePng):
        if not bubblePng:
            return ""
        prompt = (
            "请原样读出这张微信己方消息气泡里的文字内容；"
            "如果气泡是图片、表情包或语音而非纯文字，请输出简短客观标签（如 [图片：内容]、[表情包：内容]、[语音]）。"
            "只输出消息内容本身，不要引号或任何多余解释。"
        )
        try:
            resp = self._visionCreate(
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": bubblePng}},
                        ],
                    }
                ],
                maxTokens=100,
            )
            return (resp.choices[0].message.content or "").strip()
        except Exception as error:
            log(f"视觉读取己方气泡文本失败（{formatApiError(error)}）。")
            return ""

    def _extractLatestSelfBubble(self, conversation, chatCap, chatLayout, avatars, baselineOnly=False):
        """找出聊天区可见消息中最后一条己方（self）气泡，返回 (文本, 紧指纹, 4x4特征, 文字墨迹指纹) 或 None。"""
        selfIdx = None
        for i in range(len(avatars) - 1, -1, -1):
            if avatars[i][2] == "self":
                selfIdx = i
                break
        if selfIdx is None:
            return None
        box = self._tightSelfBubbleBox(chatCap, chatLayout, avatars, selfIdx)
        if box is None:
            return None
        x1, y1, x2, y2 = box
        bubbleFp = _regionFingerprint(chatCap, x1, y1, x2, y2, step=max(2, int(3 * chatLayout.scale)))
        bubbleSig = computeAvatarSignature(chatCap, x1, y1, x2, y2)
        bubbleInk = _selfBubbleInkFingerprint(chatCap, box, chatLayout.scale)
        if baselineOnly:
            # 首次看到的历史气泡没有时间信息。只保存本地指纹，避免 OCR 波动触发全局暂停。
            return "", bubbleFp, bubbleSig, bubbleInk

        # 命中本地缓存、抗滚动文字墨迹指纹或刚发出的气泡指纹时 0 次 VLM 调用
        cached = self._selfBubbleTextCache.get(bubbleFp)
        if cached is not None:
            return cached, bubbleFp, bubbleSig, bubbleInk
        if bubbleInk:
            inkCached = self._selfBubbleInkCache.get(bubbleInk)
            if inkCached is not None:
                self._cacheSelfBubbleText(bubbleFp, inkCached, bubbleInk)
                return inkCached, bubbleFp, bubbleSig, bubbleInk
        botReply = self.lastBotReply.get(conversation, "")
        if botReply and (
            bubbleFp == self.lastBotSelfHash.get(conversation)
            or (bubbleInk and bubbleInk == self.lastBotSelfInk.get(conversation))
        ):
            self.lastBotSelfHash[conversation] = bubbleFp
            if bubbleInk:
                self.lastBotSelfInk[conversation] = bubbleInk
            self._cacheSelfBubbleText(bubbleFp, botReply, bubbleInk)
            return botReply, bubbleFp, bubbleSig, bubbleInk
        ack = self.acknowledgedSelf.get(conversation)
        if ack is not None:
            ackFp = ack[1] if len(ack) > 1 else ""
            ackInk = ack[3] if len(ack) > 3 else ""
            if (ackFp and ackFp == bubbleFp) or (ackInk and bubbleInk and ackInk == bubbleInk):
                return ack[0], bubbleFp, bubbleSig, bubbleInk

        bubblePng, _ = cropCapturePng(chatCap, x1, y1, x2, y2, maxSide=512)
        text = self._readSelfBubbleText(bubblePng)
        if not text:
            # OCR 失败或返回空串时返回 None，避免把接口异常误判为“手机发了新消息”并锁死全局
            return None
        self._cacheSelfBubbleText(bubbleFp, text, bubbleInk)
        return text, bubbleFp, bubbleSig, bubbleInk

    def _cacheSelfBubbleText(self, bubbleFp, text, bubbleInk=""):
        if len(self._selfBubbleTextCache) > 300:
            self._selfBubbleTextCache.clear()
        self._selfBubbleTextCache[bubbleFp] = text
        if bubbleInk:
            if len(self._selfBubbleInkCache) > 300:
                self._selfBubbleInkCache.clear()
            self._selfBubbleInkCache[bubbleInk] = text

    def _isExpectedSelf(self, conversation, selfText, selfFp, selfSig, selfInk=""):
        if selfFp and selfFp == self.lastBotSelfHash.get(conversation):
            return True
        if selfInk and selfInk == self.lastBotSelfInk.get(conversation):
            return True
        s = self.lastBotReply.get(conversation, "")
        if s and selfText and sameMessageText(selfText, s, fuzzy=True):
            if selfFp:
                self.lastBotSelfHash[conversation] = selfFp
            if selfInk:
                self.lastBotSelfInk[conversation] = selfInk
            return True
        ack = self.acknowledgedSelf.get(conversation)
        if ack is not None:
            ackText = ack[0]
            ackFp = ack[1] if len(ack) > 1 else ""
            ackSig = ack[2] if len(ack) > 2 else None
            ackInk = ack[3] if len(ack) > 3 else ""
            if ackFp and selfFp == ackFp:
                return True
            if ackInk and selfInk and selfInk == ackInk:
                return True
            if ackText and selfText and sameMessageText(selfText, ackText, fuzzy=True):
                return True
            if (
                (not ackText or ackText.startswith("["))
                and selfText.startswith("[")
                and ackSig is not None
                and selfSig is not None
                and avatarDistance(ackSig, selfSig) <= 14.0
            ):
                return True
        return False

    def _selfUpdatedSinceWatch(self, watch, curText, curFp, curSig, curInk=""):
        if curFp and watch.watchedSelfHash and curFp == watch.watchedSelfHash:
            return False
        if curInk and watch.watchedSelfInk and curInk == watch.watchedSelfInk:
            return False
        if curText and watch.watchedSelf and sameMessageText(curText, watch.watchedSelf, fuzzy=True):
            return False
        if (
            curText.startswith("[")
            and watch.watchedSelf.startswith("[")
            and curSig is not None
            and watch.watchedSelfSig is not None
            and avatarDistance(curSig, watch.watchedSelfSig) <= 14.0
        ):
            return False
        return bool(curText)

    def _startOrRestartWatch(
        self, conversation, selfText, selfFp, selfSig, otherSnap, reason, restarted=False, selfInk=""
    ):
        self._sampledChats.add(conversation)
        self.phoneWatches[conversation] = PhoneWatch(
            conversation=conversation,
            watchedSelf=selfText or "",
            deadline=time.monotonic() + self.phoneWatchSeconds,
            watchedSelfHash=selfFp or "",
            watchedSelfSig=selfSig,
            otherSnapshot=otherSnap,
            watchedSelfInk=selfInk or "",
        )
        if restarted:
            log(f"「{conversation}」监测期间检测到你从手机发出了新消息，重新开启 {self.phoneWatchSeconds:g} 秒监测。")
        else:
            log(f"检测到手机在线（{reason}），暂停全部会话的自动回复并开启 {self.phoneWatchSeconds:g} 秒监测。")

    def _trailingOtherCrop(self, chatCap, chatLayout, avatars):
        """返回尾部连续对方消息的 (trailingOther列表, cropRect, msgHash)。"""
        trailingOther = []
        for av in reversed(avatars):
            if av[2] != "other":
                break
            trailingOther.append(av)
            if len(trailingOther) >= 4:
                break
        if not trailingOther:
            return [], None, ""
        firstTop = trailingOther[-1][0]
        scale = chatLayout.scale
        # 多条连续消息时保留左侧头像与群成员昵称区，避免把不同群成员的多条发言裁成同一人的无头像气泡
        leftOffset = 12 if len(trailingOther) > 1 else 64
        cropX1 = chatLayout.splitterX + int(leftOffset * scale)
        cropX2 = chatLayout.ox + chatLayout.cw - int(20 * scale)
        cropY1 = max(chatLayout.msgTopY, firstTop - int(16 * scale))
        cropY2 = chatLayout.inputTopY - int(4 * scale)
        msgHash = _regionFingerprint(chatCap, cropX1, cropY1, cropX2, cropY2)
        return trailingOther, (cropX1, cropY1, cropX2, cropY2), msgHash

    def _clickInWindow(self, handle, capture, bx, by):
        bringToFront(handle)
        time.sleep(0.06)
        clickScreen(capture.left + bx, capture.top + by)
        self._noteSyntheticInput()

    def _sendCtrlV(self):
        sendCtrlV()
        self._noteSyntheticInput()

    def _sendEnterKey(self):
        sendEnterKey()
        self._noteSyntheticInput()

    def _sendClearInput(self):
        sendClearInput()
        self._noteSyntheticInput()

    def _observeUnreadTitle(self, titleHash, name):
        if not titleHash or not name or name in systemChats:
            return
        if len(self._observedUnreadTitles) > 80:
            self._observedUnreadTitles.clear()
        self._observedUnreadTitles[titleHash] = {"name": name, "miss": 0, "readFrames": 0}

    def _detectVisualBadgeVanished(self, capture, layout, unreadRows):
        """0-API 检测：已确认的未读红点在并非本程序点击的情况下自行消失 -> 说明你在手机上已读或已回复。"""
        now = time.monotonic()
        for cache in (self._botTouchedTitles, self._botTouchedNames):
            for k, ts in list(cache.items()):
                if now - ts > 15.0:
                    cache.pop(k, None)

        if self._cooldownActive and now >= self.phoneCooldownUntil:
            self._cooldownActive = False
            self.phoneCooldownUntil = 0.0
            self._sampledChats.clear()
            if not self.phoneWatches:
                log(f"已满 {self.phoneWatchSeconds:g} 秒未检测到手机端新活动，恢复自动接管。")

        if not self._observedUnreadTitles:
            return False

        currentUnreadTitles = {r.titleHash for r in unreadRows if r.titleHash}
        missing = []
        for th, info in list(self._observedUnreadTitles.items()):
            if th in currentUnreadTitles:
                info["miss"] = 0
                info["readFrames"] = 0
            else:
                missing.append((th, info))
        if not missing:
            return False

        # 仅在有曾观测到的未读红点消失时，扫描首屏当前“无红点”会话行的标题指纹（0 API）
        scale = layout.scale
        rowH = layout.rowH
        minY = layout.sessionTop + max(int(16 * scale), rowH // 4)
        maxY = layout.oy + layout.ch - max(int(16 * scale), rowH // 4)
        unreadYs = [r.rowCenterY for r in unreadRows]
        visibleReadTitles = set()
        y = layout.sessionTop + rowH // 2
        while y <= maxY:
            if y >= minY and all(abs(y - uy) >= rowH // 2 for uy in unreadYs):
                rTop = max(layout.sessionTop, int(y - rowH // 2))
                rBot = min(layout.oy + layout.ch, rTop + rowH)
                th = _titleFingerprint(capture, layout, rTop, rBot)
                if th:
                    visibleReadTitles.add(th)
            y += rowH

        detected = False
        for th, info in missing:
            convName = info.get("name", "")
            if th in visibleReadTitles:
                info["readFrames"] += 1
                if info["readFrames"] < 2:
                    continue
                self._observedUnreadTitles.pop(th, None)
                if convName in systemChats:
                    continue
                if (
                    now - self._botTouchedTitles.get(th, 0.0) < 12.0
                    or now - self._botTouchedNames.get(convName, 0.0) < 12.0
                ):
                    continue
                wasPaused = self.isPhonePaused()
                self.phoneCooldownUntil = max(self.phoneCooldownUntil, now + self.phoneWatchSeconds)
                self._cooldownActive = True
                detected = True
                if wasPaused:
                    log(f"监测期间检测到你在手机端查看或回复了「{convName}」，已重新计时 {self.phoneWatchSeconds:g} 秒。")
                else:
                    log(
                        f"检测到手机在线（「{convName}」的未读红点在手机端已查看或回复），"
                        f"暂停全部会话的自动回复 {self.phoneWatchSeconds:g} 秒。"
                    )
            else:
                info["readFrames"] = 0
                info["miss"] = info.get("miss", 0) + 1
                if info["miss"] >= 3:
                    self._observedUnreadTitles.pop(th, None)
        return detected

    def _sessionListFingerprint(self, capture, layout):
        scale = layout.scale
        return _regionFingerprint(
            capture,
            layout.sessionLeft + int(8 * scale),
            layout.sessionTop + int(6 * scale),
            layout.splitterX - int(8 * scale),
            layout.oy + layout.ch - int(16 * scale),
            step=max(4, int(6 * scale)),
        )

    def _scrollSessionList(self, handle, capture, layout, delta):
        """滚动左侧会话列表（优先静默 WM_MOUSEWHEEL，无响应时回退前台滚轮），返回 (是否移动, 新截图, 新布局)。"""
        sx = capture.left + (layout.sessionLeft + layout.splitterX) // 2
        sy = capture.top + (layout.sessionTop + layout.oy + layout.ch) // 2
        beforeFp = self._sessionListFingerprint(capture, layout)

        postWheel(handle, sx, sy, delta)
        time.sleep(0.2)
        _, nextCap, nextLayout = self._captureAndLayout()
        if nextCap is not None and nextLayout is not None:
            if self._sessionListFingerprint(nextCap, nextLayout) != beforeFp:
                return True, nextCap, nextLayout

        bringToFront(handle)
        time.sleep(0.05)
        wheelScreen(sx, sy, delta)
        self._noteSyntheticInput()
        time.sleep(0.2)
        _, nextCap, nextLayout = self._captureAndLayout()
        if nextCap is None or nextLayout is None:
            return False, capture, layout
        moved = self._sessionListFingerprint(nextCap, nextLayout) != beforeFp
        return moved, nextCap, nextLayout

    def _scrollSessionToTop(self, handle, capture, layout, topFp, maxSteps):
        """将滚动过的会话列表恢复到顶部，确保停靠坐标和常规视口一致。"""
        curCap, curLayout = capture, layout
        if curCap is None or curLayout is None or maxSteps <= 0:
            return curCap, curLayout
        for _ in range(maxSteps + 3):
            if self._sessionListFingerprint(curCap, curLayout) == topFp:
                break
            moved, curCap, curLayout = self._scrollSessionList(handle, curCap, curLayout, 480)
            if not moved:
                break
        return curCap, curLayout

    def _ensureParkY(self, capture, layout):
        """扫描会话列表前 5 行寻找「文件传输助手」等中立系统会话，供读发完后停靠。"""
        if self.parkY and self._makeRowAt(capture, layout, self.parkY).titleHash != self._parkTitle:
            self.parkY = None
        if self.parkY is not None:
            return self.parkY
        scale = layout.scale
        rowH = layout.rowH
        minRowH = max(int(36 * scale), int(rowH * 0.55))
        badgeOffsetY = max(int(12 * scale), int(rowH * 0.25))
        hashX1 = max(layout.sessionLeft + int(32 * scale), layout.badgeX1)
        for idx in range(5):
            rTop = layout.sessionTop + idx * rowH
            rBot = min(layout.oy + layout.ch, rTop + rowH)
            if rBot - rTop < minRowH:
                break
            row = RedRow(
                rTop,
                rBot,
                (rTop + rBot) // 2,
                rTop + badgeOffsetY,
                False,
                _regionFingerprint(
                    capture,
                    hashX1,
                    rTop + int(6 * scale),
                    layout.splitterX - int(6 * scale),
                    rBot - int(6 * scale),
                    step=max(3, int(4 * scale)),
                ),
                _titleFingerprint(capture, layout, rTop, rBot),
            )
            if self._excludedGroupName(capture, layout, row):
                continue
            # 停靠属于辅助动作，不为找文件传输助手串行请求五次远程模型。
            local = self._readLocal("session", capture, layout, row)
            if local:
                meta = {"name": local[0]}
            elif self._localReader is False:
                meta = self._identifyRow(capture, layout, row)
            else:
                continue
            if time.monotonic() < self._visionResumeAt:
                return 0
            if meta and meta["name"] in systemChats and row.titleHash:
                self.parkY = row.rowCenterY
                self._parkTitle = row.titleHash
                log(f"视觉模式已锁定停靠会话：「{meta['name']}」（第 {idx + 1} 行）。")
                return self.parkY
        self.parkY = 0
        log("提示：前 5 行未发现「文件传输助手」，建议将其置顶以便回复后自动停靠。")
        return self.parkY

    def _park(self, handle, capture, layout, scrolledSteps=0, topFp=None):
        curCap, curLayout = capture, layout
        if scrolledSteps > 0 and topFp is not None:
            curCap, curLayout = self._scrollSessionToTop(handle, curCap, curLayout, topFp, scrolledSteps)
        if curCap is None or curLayout is None:
            return
        parkY = self._ensureParkY(curCap, curLayout)
        if parkY:
            _, curCap, curLayout = self._captureAndLayout()
            if curCap is None or self._makeRowAt(curCap, curLayout, parkY).titleHash != self._parkTitle:
                return
            clickX = (curLayout.sessionLeft + curLayout.splitterX) // 2
            self._clickInWindow(handle, curCap, clickX, parkY)
            time.sleep(0.15)

    def _buildOtherMessage(self, name, kind, preview, chatCap, chatLayout, avatars, trailingOther, cropRect, msgHash):
        """对已确认的对方尾部消息进行群 @ 核验、群发送者聚类与消息封装；被过滤时返回 None。"""
        msgPng, _ = cropCapturePng(chatCap, *cropRect, maxSide=768)
        if not msgPng:
            return None
        if kind == "group" and name not in self.alwaysReplyGroups:
            nick = groupNickname(self.config, name)
            if not self._verifyPersonalMention(msgPng, nick):
                log(f"视觉跳过：「{name}」最新消息实为 @所有人 或未明确 @「{nick}」。")
                return None

        lastTop, lastBot, _ = avatars[-1]
        scale = chatLayout.scale
        if kind == "group":
            chatLeft = chatLayout.splitterX + 2
            avSig = extractLaneAvatarSignature(
                chatCap,
                chatLeft + int(16 * scale),
                chatLeft + int(64 * scale),
                lastTop,
                lastBot,
            )
            previewSender = extractPreviewSender(preview)
            senderKey, senderName = self.senderTracker.resolve(name, avSig, hintName=previewSender)
        else:
            senderKey, senderName = name, ""

        cleanMem = _cleanVisualMemory(preview)
        needsSum = _needsVisualSummary(preview, len(trailingOther))

        if kind == "group" and name not in self.alwaysReplyGroups:
            nick = groupNickname(self.config, name)
            textHint = f"@{nick} 群里有人@你（最新预览：{preview}），请结合下方聊天截图直接回复对方。"
        else:
            previewPart = f"（最新预览：{preview}）" if preview else ""
            textHint = f"对方发来了新消息{previewPart}，请直接看下方聊天截图回复对方发来的文字、图片或表情包。"

        key = (name, msgHash, next(self.counter))
        return Message(
            name,
            senderKey,
            textHint,
            key,
            kind,
            images=(msgPng,),
            memoryText=cleanMem,
            senderName=senderName,
            needsSummary=needsSum,
        )

    def _releaseUnavailableWatch(self, conv, watch, reason):
        watch.verifyFailures += 1
        if watch.verifyFailures >= 2:
            if watch.watchedSelf or watch.watchedSelfHash or watch.watchedSelfInk:
                self.acknowledgedSelf[conv] = (
                    watch.watchedSelf,
                    watch.watchedSelfHash,
                    watch.watchedSelfSig,
                    watch.watchedSelfInk,
                )
            self.phoneWatches.pop(conv, None)
            self.ignoredPreviews.pop(conv, None)
            log(f"「{conv}」监测已满 {self.phoneWatchSeconds:g} 秒且{reason}，自动恢复接管。")
            return True
        watch.deadline = time.monotonic() + min(15.0, self.phoneWatchSeconds)
        return False

    def _checkExpiredWatches(self, handle, capture, layout, scanAllowed, epochGuard):
        """复核已到期的 2 分钟手机监测会话：若最新己方气泡更新则重启 2 分钟，否则恢复接管。"""
        now = time.monotonic()
        expired = [(conv, w) for conv, w in list(self.phoneWatches.items()) if now >= w.deadline]
        if not expired:
            return []
        messages = []
        curCap, curLayout = capture, layout
        for conv, watch in expired:
            if not epochGuard():
                break
            if (not watch.watchedSelf and not watch.watchedSelfHash and not watch.watchedSelfInk) or not self.allows(conv):
                self.phoneWatches.pop(conv, None)
                self.ignoredPreviews.pop(conv, None)
                self._sampledChats.discard(conv)
                log(f"「{conv}」触发的 {self.phoneWatchSeconds:g} 秒手机在线暂停已到期，恢复自动接管。")
                continue
            rowY, locCap, locLayout, scrolledSteps, topFp = self._locateConversationY(
                handle, curCap, curLayout, conv, epochGuard=epochGuard
            )
            if rowY is None:
                self._releaseUnavailableWatch(conv, watch, "会话已不在当前视野列表")
                continue
            self._markBotTouched(conv)
            clickX = (locLayout.sessionLeft + locLayout.splitterX) // 2
            self._clickInWindow(handle, locCap, clickX, rowY)
            time.sleep(0.35)
            _, chatCap, chatLayout = self._captureAndLayout()
            if chatCap is None or chatLayout is None:
                if scrolledSteps > 0 and topFp is not None:
                    self._scrollSessionToTop(handle, locCap, locLayout, topFp, scrolledSteps)
                self._releaseUnavailableWatch(conv, watch, "暂时无法截取会话画面")
                continue

            avatars = scanMessageAvatars(chatCap, chatLayout)
            if not avatars:
                self._releaseUnavailableWatch(conv, watch, "会话区未检测到消息头像")
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                _, curCap, curLayout = self._captureAndLayout()
                if curCap is None or curLayout is None:
                    break
                continue
            latestSelf = self._extractLatestSelfBubble(conv, chatCap, chatLayout, avatars)
            if latestSelf is None and any(a[2] == "self" for a in avatars):
                self._releaseUnavailableWatch(conv, watch, "暂未能识别己方气泡")
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                _, curCap, curLayout = self._captureAndLayout()
                if curCap is None or curLayout is None:
                    break
                continue
            watch.verifyFailures = 0
            trailingOther, cropRect, otherHash = (
                self._trailingOtherCrop(chatCap, chatLayout, avatars)
                if avatars and avatars[-1][2] == "other"
                else ([], None, "")
            )
            if latestSelf is not None and self._selfUpdatedSinceWatch(watch, *latestSelf):
                self._startOrRestartWatch(
                    conv,
                    latestSelf[0],
                    latestSelf[1],
                    latestSelf[2],
                    otherHash,
                    f"「{conv}」监测期内最新己方发言已更新",
                    restarted=True,
                    selfInk=latestSelf[3],
                )
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                _, curCap, curLayout = self._captureAndLayout()
                if curCap is None or curLayout is None:
                    break
                continue

            # 满 2 分钟未更新，恢复自动接管
            if latestSelf is not None:
                self.acknowledgedSelf[conv] = latestSelf
            elif watch.watchedSelf or watch.watchedSelfHash or watch.watchedSelfInk:
                self.acknowledgedSelf[conv] = (
                    watch.watchedSelf,
                    watch.watchedSelfHash,
                    watch.watchedSelfSig,
                    watch.watchedSelfInk,
                )
            self.phoneWatches.pop(conv, None)
            self.ignoredPreviews.pop(conv, None)
            log(f"「{conv}」已满 {self.phoneWatchSeconds:g} 秒未检测到你从手机发新消息，恢复自动接管。")

            if (
                trailingOther
                and otherHash
                and otherHash != watch.otherSnapshot
                and otherHash != self.lastMsgHash.get(conv)
                and self.allows(conv)
                and scanAllowed(conv)
            ):
                kind = self._verifyChatKindFromTitleBar(chatCap, chatLayout, conv)
                if kind and self.allows(conv, kind):
                    self._readKinds[conv] = kind
                    msg = self._buildOtherMessage(
                        conv, kind, "", chatCap, chatLayout, avatars, trailingOther, cropRect, otherHash
                    )
                    if msg is not None:
                        self.lastMsgHash[conv] = otherHash
                        messages.append(msg)

            self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
            if messages:
                break
            _, curCap, curLayout = self._captureAndLayout()
            if curCap is None or curLayout is None:
                break
        return messages

    @staticmethod
    def _sessionAvatarHash(capture, layout, row):
        # 标题可能被省略成相同的前缀。取头像中心，避开角标、时间和消息预览。
        s = layout.scale
        x = layout.sessionLeft + int(33 * s)
        y = row.rowCenterY
        radius = int(10 * s)
        return _regionFingerprint(capture, x - radius, y - radius, x + radius, y + radius, step=3)

    def _excludedGroupName(self, capture, layout, row):
        entry = self._excludedGroups.get(row.titleHash)
        if entry and entry[1] == self._sessionAvatarHash(capture, layout, row):
            return entry[0]
        return None

    def _rememberExcludedGroup(self, capture, layout, row, name, verified=False):
        if not row.titleHash or self.allows(name, "group"):
            return
        if not verified:
            matched = self._matchKnownName(name)
            if self.allows(matched, "group"):
                return
        self._excludedGroups[row.titleHash] = (name, self._sessionAvatarHash(capture, layout, row))

    def _processUnreadRows(self, handle, capture, layout, unreadRows, scanAllowed, epochGuard, scrolledSteps=0, topFp=None):
        """处理当前视口内检测到的红点会话行，返回 (消息列表, 是否已处理并恢复顶部)。"""
        messages = []
        restoredTop = False
        for row in unreadRows:
            if self.isPhonePaused() or not epochGuard():
                break
            excluded = self._excludedGroupName(capture, layout, row)
            if excluded:
                self._observeUnreadTitle(row.titleHash, excluded)
                continue
            if row.titleHash in self._excludedGroups:
                # 同名不同头像时，旧行缓存可能仍命中（原行哈希不包含头像中心）。
                self._excludedGroups.pop(row.titleHash)
                self.skippedHashes.discard(row.rowHash)
                self.rowMetaCache.pop(row.rowHash, None)
                self.titleIdentityCache.pop(row.titleHash, None)
            if row.rowHash in self.skippedHashes:
                if row.titleHash:
                    known = self.titleIdentityCache.get(row.titleHash)
                    if known is not None:
                        self._observeUnreadTitle(row.titleHash, known["name"])
                continue
            # 临时限制（如回复次数上限）只在当前接管周期生效。
            if row.titleHash:
                known = self.titleIdentityCache.get(row.titleHash)
                if known is not None and known["name"] in (self.groupNames | self.privateNames | systemChats):
                    kName, kKind = known["name"], known["kind"]
                    self._observeUnreadTitle(row.titleHash, kName)
                    if not self.allows(kName) or not scanAllowed(kName) or not self.allows(kName, kKind):
                        self.skippedHashes.add(row.rowHash)
                        continue
            negative = self._rowFailBackoff.get(row.rowHash)
            if negative and time.monotonic() < negative[0]:
                continue
            meta = self._identifyRow(capture, layout, row)
            if meta is None:
                continue
            name, kind, mention, preview = meta["name"], meta["kind"], meta["mention"], meta["preview"]
            if not meta.get("unread", True):
                log(f"视觉暂未确认「{name}」红点，若仍存在将在 30 秒后复查。")
                continue
            self._observeUnreadTitle(row.titleHash, name)
            if preview and self.ignoredPreviews.get(name) == preview:
                self.skippedHashes.add(row.rowHash)
                continue
            if not self.allows(name) or not scanAllowed(name) or not self.allows(name, kind):
                log(f"视觉跳过未读：「{name}」({kind}, {meta.get('source', '识图')}) -> 不在接管范围或系统会话。")
                if kind == "group":
                    self._rememberExcludedGroup(capture, layout, row, name)
                self.skippedHashes.add(row.rowHash)
                continue
            if kind == "group" and name not in self.alwaysReplyGroups:
                if not mention:
                    log(f"视觉跳过未读：「{name}」(group) -> 未检测到 @ 我。")
                    self.skippedHashes.add(row.rowHash)
                    continue
                if ("@所有人" in preview or "＠所有人" in preview) and not isGroupMention(self.config, name, preview):
                    log(f"视觉跳过未读：「{name}」(group) -> 预览为 @所有人，忽略。")
                    self.skippedHashes.add(row.rowHash)
                    continue

            # OCR 期间列表可能重排或已被手机读掉，旧坐标不能用于点击。
            freshHandle, freshCap, freshLayout = self._captureAndLayout()
            if freshHandle != handle or freshCap is None or not epochGuard():
                break
            if not any(r.rowHash == row.rowHash and r.rowCenterY == row.rowCenterY
                       for r in findUnreadRows(freshCap, freshLayout)):
                log(f"识别后「{name}」会话行已变化，本轮未点击，将重新定位。")
                break
            log(f"视觉发现未读：「{name}」({kind}, {meta.get('source', '识图')}, @我={mention}) -> 正在打开读取。")
            # 点击打开该会话（提前登记为本程序点击，避免被红点消失检测误判为手机已读）
            self._markBotTouched(name, row.titleHash)
            clickX = (freshLayout.sessionLeft + freshLayout.splitterX) // 2
            self._clickInWindow(handle, freshCap, clickX, row.rowCenterY)
            # 此时红点可能已清零，必须在离开会话前重试加载中的空白帧。
            for delay in (0.35, 0.3, 0.5):
                time.sleep(delay)
                if not epochGuard():
                    return [], restoredTop
                _, chatCap, chatLayout = self._captureAndLayout()
                avatars = scanMessageAvatars(chatCap, chatLayout) if chatCap is not None else []
                if avatars:
                    break
            if chatCap is None or chatLayout is None:
                log("视觉读取失败：打开会话后连续截图失败。")
                break
            if scrolledSteps == 0:
                self.lastRowY[name] = row.rowCenterY

            # 只接受可核对的标题原文，不把模型的一次群聊猜测永久绑定到名字。
            actualKind = self._verifyChatKindFromTitleBar(chatCap, chatLayout, name)
            if actualKind is None or not self.allows(name, actualKind) or (kind == "group" and actualKind != kind):
                if actualKind == "group":
                    self._rememberExcludedGroup(freshCap, freshLayout, row, name, verified=True)
                log(f"标题复核未通过：「{name}」列表类型={kind}，标题类型={actualKind or '未确认'}，本次不回复。")
                self.rowMetaCache.pop(row.rowHash, None)
                self.titleIdentityCache.pop(row.titleHash, None)
                self._rowFailBackoff[row.rowHash] = (time.monotonic() + 10, 0)
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                return [], scrolledSteps > 0
            kind = actualKind
            if kind == "friend" and getattr(chatLayout, "isServiceMenu", False) and name not in self.privateNames:
                log(f"视觉跳过：「{name}」检测到服务号/公众号底部菜单栏（无聊天输入框），已自动排除。")
                if row.titleHash:
                    self._excludedGroups[row.titleHash] = (name, self._sessionAvatarHash(freshCap, freshLayout, row))
                self.skippedHashes.add(row.rowHash)
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                return [], scrolledSteps > 0
            self._readKinds[name] = kind

            if not avatars:
                log(f"视觉跳过：「{name}」右侧消息区未检测到消息头像。")
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                restoredTop = scrolledSteps > 0
                if restoredTop:
                    break
                continue

            # 核对可见聊天区中“上一句己方发言”是否为助手上一句 s（即使对方之后又发了消息也能抓到手机在线！）
            trailingOther, cropRect, otherHash = (
                self._trailingOtherCrop(chatCap, chatLayout, avatars)
                if avatars[-1][2] == "other"
                else ([], None, "")
            )
            baselineOnly = name not in self._sampledChats and bool(trailingOther)
            latestSelf = self._extractLatestSelfBubble(name, chatCap, chatLayout, avatars, baselineOnly=baselineOnly)
            if latestSelf is None and any(a[2] == "self" for a in avatars):
                log(f"视觉跳过：「{name}」无法核验己方气泡，已中止本次回复。")
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                restoredTop = scrolledSteps > 0
                if restoredTop:
                    break
                continue
            self._sampledChats.add(name)
            if latestSelf is not None:
                selfText, selfFp, selfSig, selfInk = latestSelf
                if baselineOnly:
                    self.acknowledgedSelf[name] = latestSelf
                if not self._isExpectedSelf(name, selfText, selfFp, selfSig, selfInk):
                    self.skippedHashes.add(row.rowHash)
                    if preview:
                        self.ignoredPreviews[name] = preview
                    self._startOrRestartWatch(
                        name,
                        selfText,
                        selfFp,
                        selfSig,
                        otherHash,
                        f"「{name}」上一句己方发言不是助手所发",
                        selfInk=selfInk,
                    )
                    self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                    restoredTop = scrolledSteps > 0
                    if restoredTop:
                        break
                    continue

            # 若最新一条气泡仍是己方发出（且已确认是助手所发或已监测过期），不重复回复
            if avatars[-1][2] == "self":
                self.skippedHashes.add(row.rowHash)
                if preview:
                    self.ignoredPreviews[name] = preview
                log(f"视觉跳过：「{name}」最新一条为己方发出，不重复回复。")
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                restoredTop = scrolledSteps > 0
                if restoredTop:
                    break
                continue

            self.seenOtherChats.add(name)
            self.ignoredPreviews.pop(name, None)

            if not trailingOther or cropRect is None:
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                restoredTop = scrolledSteps > 0
                if restoredTop:
                    break
                continue

            msgHash = otherHash
            if msgHash == self.lastMsgHash.get(name):
                self.skippedHashes.add(row.rowHash)
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                restoredTop = scrolledSteps > 0
                if restoredTop:
                    break
                continue

            msg = self._buildOtherMessage(
                name, kind, preview, chatCap, chatLayout, avatars, trailingOther, cropRect, msgHash
            )
            self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
            restoredTop = scrolledSteps > 0
            if msg is None:
                self.skippedHashes.add(row.rowHash)
                if preview:
                    self.ignoredPreviews[name] = preview
                if restoredTop:
                    break
                continue

            self.lastMsgHash[name] = msgHash
            messages.append(msg)
            # 处理完一条刷新截图，避免列表顺序变化导致坐标错位
            break

        return messages, restoredTop

    def poll(self, scanAllowed, epochGuard):
        self._syncEpoch(epochGuard)
        if not epochGuard():
            return []
        savedCursor, startSeq = self._captureExternalCursor()
        try:
            return self._pollInner(scanAllowed, epochGuard)
        finally:
            self._restoreExternalCursor(savedCursor, startSeq)

    def _pollInner(self, scanAllowed, epochGuard):
        stashed, self.stash = getattr(self, "stash", []), []
        handle, capture, layout = self._captureAndLayout()
        if capture is None or layout is None:
            return stashed

        unreadRows = findUnreadRows(capture, layout)
        if not self.initialized:
            self.initialized = True
            self._nextScrollScan = 0.0
            if not self.replyExistingUnread:
                for row in unreadRows:
                    self.skippedHashes.add(row.rowHash)
                log(f"免 UIA 视觉模式已启动（跳过已有 {len(unreadRows)} 个红点会话），等待新消息。")
                return stashed
            log(f"免 UIA 视觉模式已启动，检测到当前 {len(unreadRows)} 个未读红点会话。")

        self._detectVisualBadgeVanished(capture, layout, unreadRows)
        if time.monotonic() < self.replyResumeAt:
            return stashed

        if self.phoneWatches:
            watchMsgs = self._checkExpiredWatches(handle, capture, layout, scanAllowed, epochGuard)
            if self.isPhonePaused():
                return []
            if watchMsgs or not epochGuard():
                return watchMsgs
            handle, capture, layout = self._captureAndLayout()
            if capture is None or layout is None:
                return []
            unreadRows = findUnreadRows(capture, layout)

        if self.isPhonePaused():
            return []

        messages, _ = self._processUnreadRows(handle, capture, layout, unreadRows, scanAllowed, epochGuard)
        messages = stashed + messages
        if messages or self.isPhonePaused() or not epochGuard():
            return messages

        # 周期性向下滚动会话列表，发现被置顶会话挤出首屏的未读红点
        nowMono = time.monotonic()
        if self.scrollPages > 0 and nowMono >= self._nextScrollScan:
            self._nextScrollScan = nowMono + self.scrollInterval
            topFp = self._sessionListFingerprint(capture, layout)
            curCap, curLayout = capture, layout
            scrolledSteps = 0
            restoredTop = False
            try:
                for _ in range(self.scrollPages):
                    if not epochGuard():
                        break
                    moved, curCap, curLayout = self._scrollSessionList(handle, curCap, curLayout, -360)
                    if not moved:
                        break
                    scrolledSteps += 1
                    pageRows = findUnreadRows(curCap, curLayout)
                    if not self.replyExistingUnread and not self._scrollBaselineDone:
                        for row in pageRows:
                            self.skippedHashes.add(row.rowHash)
                        continue
                    if not pageRows:
                        continue
                    pageMsgs, restoredTop = self._processUnreadRows(
                        handle,
                        curCap,
                        curLayout,
                        pageRows,
                        scanAllowed,
                        epochGuard,
                        scrolledSteps=scrolledSteps,
                        topFp=topFp,
                    )
                    if pageMsgs or self.isPhonePaused() or restoredTop:
                        messages.extend(pageMsgs)
                        break
                self._scrollBaselineDone = True
            finally:
                if scrolledSteps > 0 and not restoredTop:
                    self._scrollSessionToTop(handle, curCap, curLayout, topFp, scrolledSteps)

        return messages

    def _makeRowAt(self, capture, layout, rowCenterY):
        scale = layout.scale
        rowH = layout.rowH
        badgeOffsetY = max(int(12 * scale), int(rowH * 0.25))
        hashX1 = max(layout.sessionLeft + int(32 * scale), layout.badgeX1)
        rowTop = max(layout.sessionTop, int(rowCenterY - rowH // 2))
        rowBottom = min(layout.oy + layout.ch, rowTop + rowH)
        rowHash = _regionFingerprint(
            capture,
            hashX1,
            rowTop + int(6 * scale),
            layout.splitterX - int(6 * scale),
            rowBottom - int(6 * scale),
            step=max(3, int(4 * scale)),
        )
        titleHash = _titleFingerprint(capture, layout, rowTop, rowBottom)
        return RedRow(rowTop, rowBottom, (rowTop + rowBottom) // 2, rowTop + badgeOffsetY, False, rowHash, titleHash)

    def _findConversationInCurrentPage(self, capture, layout, conversation, useSavedHint=True):
        scale = layout.scale
        rowH = layout.rowH
        minY = layout.sessionTop + max(int(16 * scale), rowH // 4)
        maxY = layout.oy + layout.ch - max(int(16 * scale), rowH // 4)

        candidates = []
        seenY = set()

        def addCandidate(y):
            y = int(y)
            if minY <= y <= maxY and all(abs(y - old) >= rowH // 2 for old in seenY):
                seenY.add(y)
                candidates.append(y)

        savedY = self.lastRowY.get(conversation) if useSavedHint else None
        if savedY is not None:
            addCandidate(savedY)
            for step in (1, -1, 2, -2, 3):
                addCandidate(savedY + step * rowH)

        y = layout.sessionTop + rowH // 2
        while y <= maxY:
            addCandidate(y)
            y += rowH

        rows = [self._makeRowAt(capture, layout, y) for y in candidates]
        rows = [row for row in rows if not self._excludedGroupName(capture, layout, row)]

        # 第 1 遍：仅靠本地名字墨迹缓存 0-API 定位目标会话
        for row in rows:
            known = self.titleIdentityCache.get(row.titleHash) if row.titleHash else None
            if known and known["name"] == conversation:
                if useSavedHint:
                    self.lastRowY[conversation] = row.rowCenterY
                return row.rowCenterY

        # 第 2 遍：优先仅用本地 RapidOCR 扫描未知行，不因上方个别难认备注触发远程识图或被 _visionResumeAt 卡死
        for row in rows:
            known = self.titleIdentityCache.get(row.titleHash) if row.titleHash else None
            if known and known["name"] != conversation:
                continue
            meta = self._identifyRow(capture, layout, row, allowRemote=False)
            if meta and meta["name"] == conversation:
                if useSavedHint:
                    self.lastRowY[conversation] = row.rowCenterY
                return row.rowCenterY

        # 第 3 遍：本地 OCR 未找到且远程视觉接口未处于退避期时，才对剩余未知行调用视觉接口
        if time.monotonic() >= self._visionResumeAt:
            for row in rows:
                known = self.titleIdentityCache.get(row.titleHash) if row.titleHash else None
                if known and known["name"] != conversation:
                    continue
                if row.rowHash in self.rowMetaCache:
                    continue
                meta = self._identifyRow(capture, layout, row, allowRemote=True)
                if meta and meta["name"] == conversation:
                    if useSavedHint:
                        self.lastRowY[conversation] = row.rowCenterY
                    return row.rowCenterY
        return None

    def _refreshLocatedRow(self, handle, capture, layout, rowY, epochGuard):
        # 发送和到期核验共用：识图耗时期间会话可能换位，必须再次匹配标题或整行。
        before = self._makeRowAt(capture, layout, rowY)
        freshHandle, freshCap, freshLayout = self._captureAndLayout()
        if freshHandle != handle or freshCap is None or not epochGuard():
            return None
        after = self._makeRowAt(freshCap, freshLayout, rowY)
        if before.rowHash == after.rowHash or (before.titleHash and before.titleHash == after.titleHash):
            return rowY, freshCap, freshLayout
        return None

    def _locateConversationY(self, handle, capture, layout, conversation, epochGuard=lambda: True):
        """确认目标会话当前在会话列表中的精确纵坐标（首屏找不到时支持向下滚动查找）。"""
        rowY = self._findConversationInCurrentPage(capture, layout, conversation, useSavedHint=True)
        if rowY is not None:
            fresh = self._refreshLocatedRow(handle, capture, layout, rowY, epochGuard)
            if fresh:
                return (*fresh, 0, None)
            return None, capture, layout, 0, None
        if self.scrollPages <= 0:
            return None, capture, layout, 0, None

        topFp = self._sessionListFingerprint(capture, layout)
        curCap, curLayout = capture, layout
        scrolledSteps = 0
        for _ in range(self.scrollPages):
            if not epochGuard():
                break
            moved, curCap, curLayout = self._scrollSessionList(handle, curCap, curLayout, -360)
            if not moved:
                break
            scrolledSteps += 1
            rowY = self._findConversationInCurrentPage(curCap, curLayout, conversation, useSavedHint=False)
            if rowY is not None:
                fresh = self._refreshLocatedRow(handle, curCap, curLayout, rowY, epochGuard)
                if fresh:
                    return (*fresh, scrolledSteps, topFp)
                break

        if scrolledSteps > 0:
            self._scrollSessionToTop(handle, curCap, curLayout, topFp, scrolledSteps)
        return None, capture, layout, 0, None

    def send(self, conversation, reply, epochGuard):
        self._syncEpoch(epochGuard)
        if self.isPhonePaused() or not reply or not epochGuard():
            return False
        savedCursor, startSeq = self._captureExternalCursor()
        try:
            return self._sendInner(conversation, reply, epochGuard)
        finally:
            self._restoreExternalCursor(savedCursor, startSeq)

    def _sendInner(self, conversation, reply, epochGuard):
        handle, capture, layout = self._captureAndLayout()
        if capture is None or layout is None:
            log("视觉发送失败：无法截取微信主窗口。")
            return False

        rowY, locCap, locLayout, scrolledSteps, topFp = self._locateConversationY(
            handle, capture, layout, conversation, epochGuard=epochGuard
        )
        if rowY is None:
            log(f"视觉发送已中止：在当前会话列表中未能确认「{conversation}」，避免发错人。")
            return False

        self._markBotTouched(conversation)
        clickX = (locLayout.sessionLeft + locLayout.splitterX) // 2
        self._clickInWindow(handle, locCap, clickX, rowY)
        time.sleep(0.35)
        _, chatCap, chatLayout = self._captureAndLayout()
        if chatCap is None or chatLayout is None:
            if scrolledSteps > 0 and topFp is not None:
                self._scrollSessionToTop(handle, locCap, locLayout, topFp, scrolledSteps)
            return False

        expectedKind = self._readKinds.get(conversation)
        if expectedKind and self._verifyChatKindFromTitleBar(chatCap, chatLayout, conversation) != expectedKind:
            log(f"视觉发送中止：「{conversation}」当前标题或类型与读取时不一致。")
            self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
            return False
        if getattr(chatLayout, "isServiceMenu", False) and conversation not in self.privateNames:
            log(f"视觉发送中止：「{conversation}」为服务号/公众号菜单页，无聊天输入框。")
            self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
            return False

        # 发送前再次核对“上一句己方发言”是否为助手上一句 s（即使对方之后又发了消息也能拦住）
        beforeAvatars = scanMessageAvatars(chatCap, chatLayout)
        if beforeAvatars:
            latestSelf = self._extractLatestSelfBubble(conversation, chatCap, chatLayout, beforeAvatars)
            if latestSelf is None and any(a[2] == "self" for a in beforeAvatars):
                log(f"视觉发送已中止：「{conversation}」暂未能核验上一句己方气泡。")
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                return False
            if latestSelf is not None:
                selfText, selfFp, selfSig, selfInk = latestSelf
                if not self._isExpectedSelf(conversation, selfText, selfFp, selfSig, selfInk):
                    _, _, otherHash = (
                        self._trailingOtherCrop(chatCap, chatLayout, beforeAvatars)
                        if beforeAvatars[-1][2] == "other"
                        else ([], None, "")
                    )
                    self._startOrRestartWatch(
                        conversation,
                        selfText,
                        selfFp,
                        selfSig,
                        otherHash,
                        f"发送前检测到「{conversation}」上一句己方发言不是助手所发",
                        selfInk=selfInk,
                    )
                    self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                    return False

        allowTrailingBotSelf = conversation in self._stashedAfterBotSend
        self._stashedAfterBotSend.discard(conversation)
        if not beforeAvatars or (beforeAvatars[-1][2] != "other" and not allowTrailingBotSelf) or not epochGuard():
            self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
            return False

        # 若在模型生成回复期间对方又追发了新消息（本次点击刚消掉红点），先暂存进 stash 供下一轮继续回复
        stashedFollowUp = False
        if beforeAvatars[-1][2] == "other" and self.lastMsgHash.get(conversation):
            trOther, crRect, curOtherHash = self._trailingOtherCrop(chatCap, chatLayout, beforeAvatars)
            if trOther and crRect and curOtherHash and curOtherHash != self.lastMsgHash.get(conversation):
                actualKind = expectedKind or ("group" if conversation in self.groupNames else "friend")
                followMsg = self._buildOtherMessage(
                    conversation, actualKind, "", chatCap, chatLayout, beforeAvatars, trOther, crRect, curOtherHash
                )
                self.lastMsgHash[conversation] = curOtherHash
                if followMsg is not None:
                    self.stash.append(followMsg)
                    stashedFollowUp = True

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
        inBeforeHash = _fineRegionFingerprint(chatCap, *inBox, scale=scale)

        if not setClipboardText(reply):
            log("视觉发送失败：写入剪贴板失败。")
            self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
            return False

        # 点击输入框并粘贴：优先 inputTopY + 34px，若输入框像素未变化则回退到底部上方 78px 重试一次
        inputX = chatLayout.splitterX + int(120 * scale)
        candidateYs = [
            chatLayout.inputTopY + int(34 * scale),
            chatLayout.oy + chatLayout.ch - int(78 * scale),
        ]
        pasted = False
        pasteCap = None
        pasteLayout = None
        usedInputY = candidateYs[0]
        for idxY, inputY in enumerate(candidateYs):
            if idxY > 0 and abs(inputY - candidateYs[0]) < int(14 * scale):
                continue
            usedInputY = inputY
            self._clickInWindow(handle, chatCap, inputX, inputY)
            time.sleep(0.12)
            self._sendCtrlV()
            time.sleep(0.18)
            _, pasteCap, pasteLayout = self._captureAndLayout()
            if pasteCap is not None and _fineRegionFingerprint(pasteCap, *inBox, scale=scale) != inBeforeHash:
                pasted = True
                break

        if not pasted:
            self._sendClearInput()
            log(f"视觉发送未确认粘贴：「{conversation}」，已清空草稿并中止发送。")
            self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
            return False

        # 粘贴后若人工打断或聊天区底部刚出现新的己方手机发言，立即清空输入框避免残留草稿
        pasteAvatars = scanMessageAvatars(pasteCap, pasteLayout or chatLayout) if pasteCap is not None else []
        phoneSentDuringPaste = bool(
            pasteAvatars
            and pasteAvatars[-1][2] == "self"
            and (not allowTrailingBotSelf or len(pasteAvatars) > len(beforeAvatars))
        )
        if not epochGuard() or phoneSentDuringPaste:
            self._sendClearInput()
            if phoneSentDuringPaste:
                latestAfter = self._extractLatestSelfBubble(conversation, pasteCap, pasteLayout or chatLayout, pasteAvatars)
                if latestAfter is not None:
                    self._startOrRestartWatch(
                        conversation,
                        latestAfter[0],
                        latestAfter[1],
                        latestAfter[2],
                        "",
                        f"发送瞬间检测到「{conversation}」出现新的己方手机发言",
                        selfInk=latestAfter[3],
                    )
                else:
                    self.phoneCooldownUntil = max(self.phoneCooldownUntil, time.monotonic() + self.phoneWatchSeconds)
                    self._cooldownActive = True
                    log(
                        f"检测到手机在线（发送瞬间「{conversation}」出现新的己方发言），"
                        f"已清空草稿并暂停全部会话自动回复 {self.phoneWatchSeconds:g} 秒。"
                    )
            self._park(handle, pasteCap or chatCap, pasteLayout or chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
            return False

        self._sendEnterKey()
        time.sleep(0.45)

        _, afterCap, afterLayout = self._captureAndLayout()
        if afterCap is not None and afterLayout is not None:
            afterAvatars = scanMessageAvatars(afterCap, afterLayout)
            msgAfterHash = _regionFingerprint(afterCap, *msgBox)
            inAfterHash = _fineRegionFingerprint(afterCap, *inBox, scale=scale)
            sentNow = bool(afterAvatars and afterAvatars[-1][2] == "self") and (
                msgAfterHash != msgBeforeHash or inAfterHash == inBeforeHash
            )
            # 若回车后聊天区尚未出现己方新消息且输入框仍有粘贴内容，兜底点击右下角“发送”按钮
            if (
                not sentNow
                and not (afterAvatars and afterAvatars[-1][2] == "self" and msgAfterHash != msgBeforeHash)
                and inAfterHash != inBeforeHash
                and epochGuard()
            ):
                btnX = afterLayout.ox + afterLayout.cw - int(50 * scale)
                btnY = afterLayout.oy + afterLayout.ch - int(31 * scale)
                self._clickInWindow(handle, afterCap, btnX, btnY)
                time.sleep(0.45)
                _, afterCap, afterLayout = self._captureAndLayout()
                if afterCap is not None and afterLayout is not None:
                    afterAvatars = scanMessageAvatars(afterCap, afterLayout)
                    msgAfterHash = _regionFingerprint(afterCap, *msgBox)
                    inAfterHash = _fineRegionFingerprint(afterCap, *inBox, scale=scale)
                    sentNow = bool(afterAvatars and afterAvatars[-1][2] == "self") and (
                        msgAfterHash != msgBeforeHash or inAfterHash == inBeforeHash
                    )

            if sentNow:
                if stashedFollowUp:
                    self._stashedAfterBotSend.add(conversation)
                cleaned = reply.strip()
                self.recordBotReply(conversation, cleaned)
                sentBox = self._tightSelfBubbleBox(afterCap, afterLayout, afterAvatars, len(afterAvatars) - 1)
                if sentBox is not None:
                    sentFp = _regionFingerprint(
                        afterCap, *sentBox, step=max(2, int(3 * afterLayout.scale))
                    )
                    sentInk = _selfBubbleInkFingerprint(afterCap, sentBox, afterLayout.scale)
                    self.lastBotSelfHash[conversation] = sentFp
                    self.lastSelfHash[conversation] = sentFp
                    if sentInk:
                        self.lastBotSelfInk[conversation] = sentInk
                    self._cacheSelfBubbleText(sentFp, cleaned, sentInk)
                nowMono = time.monotonic()
                self.botSentAt[conversation] = nowMono
                self.lastAnyBotSentAt = nowMono
                self._park(handle, afterCap, afterLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                return True

            # 发送未确认生效且输入框仍留有草稿时主动清空，防止留下 [草稿] 卡死后续发送
            if inAfterHash != inBeforeHash and epochGuard():
                self._clickInWindow(handle, afterCap, inputX, usedInputY)
                time.sleep(0.08)
                self._sendClearInput()
            fgOk = user32.GetForegroundWindow() == handle
            log(
                f"视觉发送未确认生效：「{conversation}」(pasted={pasted}, fg={fgOk}, "
                f"inputTopY={chatLayout.inputTopY}, msgChanged={msgAfterHash != msgBeforeHash})。"
            )
            self._park(handle, afterCap, afterLayout, scrolledSteps=scrolledSteps, topFp=topFp)
            return False
        if scrolledSteps > 0 and topFp is not None:
            self._scrollSessionToTop(handle, chatCap, chatLayout, topFp, scrolledSteps)
        return False
