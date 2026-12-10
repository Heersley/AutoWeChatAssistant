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

from core import (
    Message,
    PhoneWatch,
    chatFilter,
    extractPreviewSender,
    getApiKey,
    groupNickname,
    isGroupMention,
    log,
    sameMessageText,
    stripPreviewPrefix,
    systemChats,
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
    isWindow,
    lastInput,
    postWheel,
    restoreWindow,
    sendCtrlV,
    sendEnterKey,
    setClipboardText,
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


@dataclass
class RedRow:
    rowTop: int
    rowBottom: int
    rowCenterY: int
    badgeY: int
    hasRedMention: bool
    rowHash: str
    titleHash: str = ""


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
        rowH=rowH, badgeX1=badgeX1, badgeX2=badgeX2,
    )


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

    stepScan = max(1, int(scale))
    minX, minY, maxX, maxY = x2, y2, x1, y1
    inkHits = 0
    for y in range(y1, y2, stepScan):
        row = y * w * 4
        for x in range(x1, x2, stepScan):
            off = row + x * 4
            b, g, r = pixels[off], pixels[off + 1], pixels[off + 2]
            if _isWechatBadgeRed(b, g, r):
                continue
            if abs(b - refB) + abs(g - refG) + abs(r - refR) > 30:
                inkHits += 1
                if x < minX:
                    minX = x
                if x > maxX:
                    maxX = x
                if y < minY:
                    minY = y
                if y > maxY:
                    maxY = y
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
    for cTop, cBot, totalHits in clusters:
        if totalHits < 6 or (cBot - cTop) > int(30 * scale):
            continue
        badgeY = (cTop + cBot) // 2
        rowTop = max(yStart, badgeY - badgeOffsetY)
        rowBottom = min(layout.oy + layout.ch, rowTop + rowH)
        if rowBottom - rowTop < minRowH:
            continue
        # 检查预览文字区是否有红色（[有人@我]），严格限定下半行预览区避免被宽红点（如 99+）误触发
        mx1 = max(layout.sessionLeft + int(68 * scale), layout.badgeX2 + int(4 * scale))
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
        rows.append(RedRow(rowTop, rowBottom, (rowTop + rowBottom) // 2, badgeY, mentionHits >= 4, rowHash, titleHash))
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
    """免 UIA 纯视觉适配器，实现与 WeChatAdapter 相同的 poll / send / consumePhoneActivity 接口。"""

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
            api_key=apiKey,
            base_url=config.get("deepseekBaseUrl", "https://api.deepseek.com"),
            timeout=config["requestTimeout"],
            max_retries=0,
        )

        self.epochGuard = None
        self.initialized = False
        self._scrollBaselineDone = False
        self._nextScrollScan = 0.0
        self.skippedHashes = set()
        self.rowMetaCache = {}
        self.titleIdentityCache = {}
        self._gridCache = {}
        self.verifiedChatKind = {}
        self.detectedGroupNames = set()
        self.lastMsgHash = {}
        self.lastSelfHash = {}
        self.lastBotSelfHash = {}
        self.lastBotSelfSig = {}
        self._selfBubbleTextCache = {}
        self.lastBotReply = {}
        self.acknowledgedSelf = {}
        self.phoneWatches = {}
        self._watchedNotify = []
        self.lastRowY = {}
        self.botSentAt = {}
        self.lastAnyBotSentAt = 0.0
        self.seenOtherChats = set()
        self.ignoredPreviews = {}
        self.parkY = None
        self._phoneReason = None
        self._mainHandle = None
        self._lastStatus = None
        self._syntheticSeq = 0
        self._syntheticMarker = None
        self.senderTracker = SenderTracker()
        self.recentVisualKeys = deque(maxlen=100)

    def seedBotReplies(self, mapping):
        """从持久化数据库恢复每个会话中助手上一句回复 s。"""
        for conv, text in (mapping or {}).items():
            cleaned = (text or "").strip()
            if conv and cleaned and conv not in self.lastBotReply:
                self.lastBotReply[conv] = cleaned

    def recordBotReply(self, conversation, reply):
        """助手成功发出一句回复后，更新该会话的 s 并解除过期/监测状态。"""
        cleaned = (reply or "").strip()
        if not conversation or not cleaned:
            return
        self.lastBotReply[conversation] = cleaned
        self.acknowledgedSelf.pop(conversation, None)
        self.phoneWatches.pop(conversation, None)
        self.ignoredPreviews.pop(conversation, None)

    def consumeWatchedChats(self):
        items, self._watchedNotify = self._watchedNotify, []
        return items

    def _syncEpoch(self, epochGuard):
        if self.epochGuard is not epochGuard:
            self.epochGuard = epochGuard
            self.initialized = False
            self._scrollBaselineDone = False
            self._nextScrollScan = 0.0
            self.skippedHashes.clear()
            self._phoneReason = None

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
            "4) kind：只要头像为多人拼图、名称明显为群聊、或预览含[有人@我]/@所有人/“群成员昵称: 消息”前缀，务必判为 group；仅确认是单人私聊时才判为 friend"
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
        unread = data.get("unread")
        unreadBool = True if unread is None else bool(unread)
        preview = str(data.get("preview") or "").strip()
        mention = bool(data.get("mention")) or row.hasRedMention or ("[有人@我]" in preview)

        # 强规则防漏判：私聊绝不会出现 [有人@我]、@所有人 或 “群成员: 消息” 预览
        hardGroupSignal = (
            name in self.groupNames
            or name in self.detectedGroupNames
            or mention
            or "@所有人" in preview
            or "＠所有人" in preview
            or "[有人@我]" in preview
            or bool(extractPreviewSender(preview))
            or bool(groupCountSuffixPattern.search(name))
        )
        if name in self.groupNames:
            kind = "group"
        elif name in self.privateNames:
            kind = "friend"
        elif hardGroupSignal:
            kind = "group"
        elif name in self.verifiedChatKind:
            kind = self.verifiedChatKind[name]
        else:
            kind = "group" if data.get("kind") == "group" else "friend"

        meta = {"name": name, "kind": kind, "unread": unreadBool, "mention": mention, "preview": preview}
        if len(self.rowMetaCache) > 400:
            for oldKey in list(self.rowMetaCache)[:100]:
                self.rowMetaCache.pop(oldKey, None)
        self.rowMetaCache[row.rowHash] = meta
        if row.titleHash:
            if len(self.titleIdentityCache) > 600:
                for oldKey in list(self.titleIdentityCache)[:100]:
                    self.titleIdentityCache.pop(oldKey, None)
            self.titleIdentityCache[row.titleHash] = {"name": name, "kind": kind}
        return meta

    def _verifyChatKindFromTitleBar(self, chatCap, chatLayout, name):
        """打开未在 privateChats 登记的会话后，通过右侧标题栏是否带 (人数) 二次确认是否为群聊。"""
        if name in self.groupNames or name in self.detectedGroupNames:
            return "group"
        if name in self.privateNames:
            return "friend"
        if name in self.verifiedChatKind:
            return self.verifiedChatKind[name]
        scale = chatLayout.scale
        tx1 = chatLayout.splitterX + int(10 * scale)
        ty1 = chatLayout.oy + int(4 * scale)
        tx2 = chatLayout.ox + chatLayout.cw - int(10 * scale)
        ty2 = min(chatLayout.msgTopY, chatLayout.oy + int(90 * scale))
        titlePng, _ = cropCapturePng(chatCap, tx1, ty1, tx2, ty2, maxSide=512)
        if not titlePng:
            return "friend"
        prompt = (
            "请看这张微信右侧聊天窗口顶部标题栏截图，判断它是不是群聊（微信群聊标题右侧通常会带括号人数，如 “(3)” 或 “(42)”）。"
            '只输出严格 JSON：{"isGroup":true或false}，不要其他文字。'
        )
        try:
            resp = self.visionClient.chat.completions.create(
                model=self.config["deepseekModel"],
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": titlePng}},
                        ],
                    }
                ],
                extra_body={"thinking": {"type": "disabled"}},
                max_tokens=40,
            )
            data = _parseJsonObject(resp.choices[0].message.content)
        except Exception:
            return "friend"
        if not data or not isinstance(data.get("isGroup"), bool):
            return "friend"
        actual = "group" if data["isGroup"] else "friend"
        self.verifiedChatKind[name] = actual
        if actual == "group":
            self.detectedGroupNames.add(name)
        return actual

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
            resp = self.visionClient.chat.completions.create(
                model=self.config["deepseekModel"],
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": msgPng}},
                        ],
                    }
                ],
                extra_body={"thinking": {"type": "disabled"}},
                max_tokens=50,
            )
            data = _parseJsonObject(resp.choices[0].message.content)
        except Exception as error:
            log(f"视觉核验群 @ 归属失败（{type(error).__name__}），为防误回 @所有人 已保守跳过。")
            return False
        if not data:
            return False
        if bool(data.get("atAll")):
            return False
        return bool(data.get("atMe"))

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
            resp = self.visionClient.chat.completions.create(
                model=self.config["deepseekModel"],
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": bubblePng}},
                        ],
                    }
                ],
                extra_body={"thinking": {"type": "disabled"}},
                max_tokens=100,
            )
            return (resp.choices[0].message.content or "").strip()
        except Exception as error:
            log(f"视觉读取己方气泡文本失败（{type(error).__name__}）。")
            return ""

    def _extractLatestSelfBubble(self, conversation, chatCap, chatLayout, avatars):
        """找出聊天区可见消息中最后一条己方（self）气泡，返回 (文本, 紧指纹, 4x4特征) 或 None。"""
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

        # 命中本地缓存、刚发出的气泡指纹或滚动后尺寸/视觉特征一致的己方气泡时 0 次 VLM 调用
        cached = self._selfBubbleTextCache.get(bubbleFp)
        if cached is not None:
            return cached, bubbleFp, bubbleSig
        botReply = self.lastBotReply.get(conversation, "")
        if botReply and bubbleFp == self.lastBotSelfHash.get(conversation):
            self._cacheSelfBubbleText(bubbleFp, botReply)
            return botReply, bubbleFp, bubbleSig
        savedSigInfo = self.lastBotSelfSig.get(conversation)
        if botReply and savedSigInfo is not None and bubbleSig is not None:
            savedSig, sw, sh = savedSigInfo
            if (
                abs((x2 - x1) - sw) <= 6
                and abs((y2 - y1) - sh) <= 6
                and avatarDistance(bubbleSig, savedSig) <= 8.0
            ):
                self.lastBotSelfHash[conversation] = bubbleFp
                self._cacheSelfBubbleText(bubbleFp, botReply)
                return botReply, bubbleFp, bubbleSig
        ack = self.acknowledgedSelf.get(conversation)
        if ack is not None and ack[1] and ack[1] == bubbleFp:
            return ack[0], bubbleFp, bubbleSig

        bubblePng, _ = cropCapturePng(chatCap, x1, y1, x2, y2, maxSide=512)
        text = self._readSelfBubbleText(bubblePng)
        if text:
            self._cacheSelfBubbleText(bubbleFp, text)
            if botReply and sameMessageText(text, botReply) and bubbleSig is not None:
                self.lastBotSelfSig[conversation] = (bubbleSig, x2 - x1, y2 - y1)
        return text, bubbleFp, bubbleSig

    def _cacheSelfBubbleText(self, bubbleFp, text):
        if len(self._selfBubbleTextCache) > 300:
            self._selfBubbleTextCache.clear()
        self._selfBubbleTextCache[bubbleFp] = text

    def _isExpectedSelf(self, conversation, selfText, selfFp, selfSig):
        if selfFp and selfFp == self.lastBotSelfHash.get(conversation):
            return True
        s = self.lastBotReply.get(conversation, "")
        if s and selfText and sameMessageText(selfText, s):
            if selfFp:
                self.lastBotSelfHash[conversation] = selfFp
            return True
        ack = self.acknowledgedSelf.get(conversation)
        if ack is not None:
            ackText, ackFp, ackSig = ack
            if ackFp and selfFp == ackFp:
                return True
            if ackText and selfText and sameMessageText(selfText, ackText):
                return True
            if (
                ackText.startswith("[")
                and selfText.startswith("[")
                and ackSig is not None
                and selfSig is not None
                and avatarDistance(ackSig, selfSig) <= 14.0
            ):
                return True
        return False

    def _selfUpdatedSinceWatch(self, watch, curText, curFp, curSig):
        if curFp and watch.watchedSelfHash and curFp == watch.watchedSelfHash:
            return False
        if curText and watch.watchedSelf and sameMessageText(curText, watch.watchedSelf):
            return False
        if (
            curText.startswith("[")
            and watch.watchedSelf.startswith("[")
            and curSig is not None
            and watch.watchedSelfSig is not None
            and avatarDistance(curSig, watch.watchedSelfSig) <= 14.0
        ):
            return False
        return bool(curText or curFp)

    def _startOrRestartWatch(self, conversation, selfText, selfFp, selfSig, otherSnap, reason, restarted=False):
        self.phoneWatches[conversation] = PhoneWatch(
            conversation=conversation,
            watchedSelf=selfText or "",
            deadline=time.monotonic() + self.phoneWatchSeconds,
            watchedSelfHash=selfFp or "",
            watchedSelfSig=selfSig,
            otherSnapshot=otherSnap,
        )
        self._watchedNotify.append((conversation, reason))
        if restarted:
            log(f"「{conversation}」监测期间检测到你从手机发出了新消息，重新开启 {self.phoneWatchSeconds:g} 秒监测。")
        else:
            log(f"检测到手机在线（{reason}），暂停「{conversation}」自动回复并开启 {self.phoneWatchSeconds:g} 秒监测。")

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
        cropX1 = chatLayout.splitterX + int(64 * scale)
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
            meta = self._identifyRow(capture, layout, row)
            if meta and meta["name"] in systemChats:
                self.parkY = row.rowCenterY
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
            rowY, locCap, locLayout, scrolledSteps, topFp = self._locateConversationY(
                handle, curCap, curLayout, conv, epochGuard=epochGuard
            )
            if rowY is None:
                if watch.watchedSelf or watch.watchedSelfHash:
                    self.acknowledgedSelf[conv] = (watch.watchedSelf, watch.watchedSelfHash, watch.watchedSelfSig)
                self.phoneWatches.pop(conv, None)
                self.ignoredPreviews.pop(conv, None)
                log(f"「{conv}」监测已满 {self.phoneWatchSeconds:g} 秒且会话未活跃，恢复自动接管。")
                continue

            clickX = (locLayout.sessionLeft + locLayout.splitterX) // 2
            self._clickInWindow(handle, locCap, clickX, rowY)
            time.sleep(0.35)
            _, chatCap, chatLayout = self._captureAndLayout()
            if chatCap is None or chatLayout is None:
                if scrolledSteps > 0 and topFp is not None:
                    self._scrollSessionToTop(handle, locCap, locLayout, topFp, scrolledSteps)
                continue

            avatars = scanMessageAvatars(chatCap, chatLayout)
            latestSelf = self._extractLatestSelfBubble(conv, chatCap, chatLayout, avatars) if avatars else None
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
                )
                self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                _, curCap, curLayout = self._captureAndLayout()
                if curCap is None or curLayout is None:
                    break
                continue

            # 满 2 分钟未更新，恢复自动接管
            if latestSelf is not None:
                self.acknowledgedSelf[conv] = latestSelf
            elif watch.watchedSelf or watch.watchedSelfHash:
                self.acknowledgedSelf[conv] = (watch.watchedSelf, watch.watchedSelfHash, watch.watchedSelfSig)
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
                kind = "group" if (conv in self.groupNames or conv in self.detectedGroupNames) else (
                    self.verifiedChatKind.get(conv) or self._verifyChatKindFromTitleBar(chatCap, chatLayout, conv)
                )
                if self.allows(conv, kind):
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

    def _processUnreadRows(self, handle, capture, layout, unreadRows, scanAllowed, epochGuard, scrolledSteps=0, topFp=None):
        """处理当前视口内检测到的红点会话行，返回 (消息列表, 是否已处理并恢复顶部)。"""
        messages = []
        restoredTop = False
        for row in unreadRows:
            if not epochGuard():
                break
            if row.rowHash in self.skippedHashes:
                continue
            # 0-API 名字墨迹快滤：已认过名字的非白名单群、系统会话、免@群无红字@我或监测中会话直接跳过
            if row.titleHash:
                known = self.titleIdentityCache.get(row.titleHash)
                if known is not None:
                    kName, kKind = known["name"], known["kind"]
                    if kName in self.phoneWatches:
                        continue
                    if not self.allows(kName) or not scanAllowed(kName) or not self.allows(kName, kKind):
                        self.skippedHashes.add(row.rowHash)
                        continue
                    if kKind == "group" and kName not in self.alwaysReplyGroups and not row.hasRedMention:
                        self.skippedHashes.add(row.rowHash)
                        continue
            meta = self._identifyRow(capture, layout, row)
            if meta is None:
                continue
            name, kind, mention, preview = meta["name"], meta["kind"], meta["mention"], meta["preview"]
            if name in self.phoneWatches:
                # 正在 2 分钟手机监测期内：不点开该会话以免抢掉手机端未读提醒
                continue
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
            if kind == "group" and name not in self.alwaysReplyGroups:
                if not mention:
                    log(f"视觉跳过未读：「{name}」(group) -> 未检测到 @ 我。")
                    self.skippedHashes.add(row.rowHash)
                    continue
                if ("@所有人" in preview or "＠所有人" in preview) and not isGroupMention(self.config, name, preview):
                    log(f"视觉跳过未读：「{name}」(group) -> 预览为 @所有人，忽略。")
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
            if scrolledSteps == 0:
                self.lastRowY[name] = row.rowCenterY

            # 未登记在 privateChats 的会话：通过右侧标题栏二次核验是否为白名单外群聊
            if kind == "friend" and name not in self.privateNames:
                actualKind = self._verifyChatKindFromTitleBar(chatCap, chatLayout, name)
                if actualKind == "group":
                    kind = "group"
                    self.rowMetaCache.pop(row.rowHash, None)
                    if row.titleHash:
                        self.titleIdentityCache[row.titleHash] = {"name": name, "kind": "group"}
                    if not self.allows(name, "group"):
                        log(f"视觉二次拦截：「{name}」标题栏显示为白名单外群聊，已跳过。")
                        self.skippedHashes.add(row.rowHash)
                        self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                        restoredTop = scrolledSteps > 0
                        if restoredTop:
                            break
                        continue

            avatars = scanMessageAvatars(chatCap, chatLayout)
            if not avatars:
                log(f"视觉跳过：「{name}」右侧消息区未检测到消息头像。")
                self.skippedHashes.add(row.rowHash)
                self.ignoredPreviews[name] = preview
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
            latestSelf = self._extractLatestSelfBubble(name, chatCap, chatLayout, avatars)
            if latestSelf is not None:
                selfText, selfFp, selfSig = latestSelf
                if not self._isExpectedSelf(name, selfText, selfFp, selfSig):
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
        handle, capture, layout = self._captureAndLayout()
        if capture is None or layout is None:
            return []

        unreadRows = findUnreadRows(capture, layout)
        if not self.initialized:
            self.initialized = True
            self._ensureParkY(capture, layout)
            self._nextScrollScan = 0.0
            if not self.replyExistingUnread:
                for row in unreadRows:
                    self.skippedHashes.add(row.rowHash)
                log(f"免 UIA 视觉模式已启动（跳过已有 {len(unreadRows)} 个红点会话），等待新消息。")
                return []
            log(f"免 UIA 视觉模式已启动，检测到当前 {len(unreadRows)} 个未读红点会话。")

        if self.phoneWatches:
            watchMsgs = self._checkExpiredWatches(handle, capture, layout, scanAllowed, epochGuard)
            if watchMsgs or not epochGuard():
                return watchMsgs
            handle, capture, layout = self._captureAndLayout()
            if capture is None or layout is None:
                return []
            unreadRows = findUnreadRows(capture, layout)

        messages, _ = self._processUnreadRows(handle, capture, layout, unreadRows, scanAllowed, epochGuard)
        if messages or self._phoneReason or not epochGuard():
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
                    if pageMsgs or self._phoneReason or restoredTop:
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

        # 第 1 遍：仅靠本地名字墨迹缓存 0-API 定位目标会话
        for row in rows:
            known = self.titleIdentityCache.get(row.titleHash) if row.titleHash else None
            if known and known["name"] == conversation:
                if useSavedHint:
                    self.lastRowY[conversation] = row.rowCenterY
                return row.rowCenterY

        # 第 2 遍：仅对尚未认识的未知行调识图 API，跳过已确认属于其他人的行
        for row in rows:
            known = self.titleIdentityCache.get(row.titleHash) if row.titleHash else None
            if known and known["name"] != conversation:
                continue
            meta = self._identifyRow(capture, layout, row)
            if meta and meta["name"] == conversation:
                if useSavedHint:
                    self.lastRowY[conversation] = row.rowCenterY
                return row.rowCenterY
        return None

    def _locateConversationY(self, handle, capture, layout, conversation, epochGuard=lambda: True):
        """确认目标会话当前在会话列表中的精确纵坐标（首屏找不到时支持向下滚动查找）。"""
        rowY = self._findConversationInCurrentPage(capture, layout, conversation, useSavedHint=True)
        if rowY is not None:
            return rowY, capture, layout, 0, None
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
                return rowY, curCap, curLayout, scrolledSteps, topFp

        if scrolledSteps > 0:
            self._scrollSessionToTop(handle, curCap, curLayout, topFp, scrolledSteps)
        return None, capture, layout, 0, None

    def send(self, conversation, reply, epochGuard):
        self._syncEpoch(epochGuard)
        if not reply or not epochGuard():
            return False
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

        clickX = (locLayout.sessionLeft + locLayout.splitterX) // 2
        self._clickInWindow(handle, locCap, clickX, rowY)
        time.sleep(0.35)
        _, chatCap, chatLayout = self._captureAndLayout()
        if chatCap is None or chatLayout is None:
            if scrolledSteps > 0 and topFp is not None:
                self._scrollSessionToTop(handle, locCap, locLayout, topFp, scrolledSteps)
            return False

        # 发送前再次核对“上一句己方发言”是否为助手上一句 s（即使对方之后又发了消息也能拦住）
        beforeAvatars = scanMessageAvatars(chatCap, chatLayout)
        if beforeAvatars:
            latestSelf = self._extractLatestSelfBubble(conversation, chatCap, chatLayout, beforeAvatars)
            if latestSelf is not None:
                selfText, selfFp, selfSig = latestSelf
                if not self._isExpectedSelf(conversation, selfText, selfFp, selfSig):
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
                    )
                    self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                    return False

        if not epochGuard():
            self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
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
            self._park(handle, chatCap, chatLayout, scrolledSteps=scrolledSteps, topFp=topFp)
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
            self._sendCtrlV()
            time.sleep(0.18)
            _, pasteCap, _ = self._captureAndLayout()
            if pasteCap is not None and _regionFingerprint(pasteCap, *inBox) != inBeforeHash:
                pasted = True
                break

        self._sendEnterKey()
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
                cleaned = reply.strip()
                self.recordBotReply(conversation, cleaned)
                sentBox = self._tightSelfBubbleBox(afterCap, afterLayout, afterAvatars, len(afterAvatars) - 1)
                if sentBox is not None:
                    sentFp = _regionFingerprint(
                        afterCap, *sentBox, step=max(2, int(3 * afterLayout.scale))
                    )
                    sentSig = computeAvatarSignature(afterCap, *sentBox)
                    self.lastBotSelfHash[conversation] = sentFp
                    self.lastSelfHash[conversation] = sentFp
                    if sentSig is not None:
                        self.lastBotSelfSig[conversation] = (
                            sentSig,
                            sentBox[2] - sentBox[0],
                            sentBox[3] - sentBox[1],
                        )
                    self._cacheSelfBubbleText(sentFp, cleaned)
                nowMono = time.monotonic()
                self.botSentAt[conversation] = nowMono
                self.lastAnyBotSentAt = nowMono
                self._park(handle, afterCap, afterLayout, scrolledSteps=scrolledSteps, topFp=topFp)
                return True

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
