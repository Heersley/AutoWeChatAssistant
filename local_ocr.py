"""微信列表与标题栏的本地文字识别。只读取内存中的局部画面，不保存图片。"""
import re

import cv2
import numpy as np
from rapidocr_onnxruntime import RapidOCR


_sessionTimeBoxPattern = re.compile(
    r"^(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|(?:[012]?\d)[:：][0-5]\d|\d{1,2}/\d{1,2}(?:/\d{1,2})?)$"
)
_trailingTimePattern = re.compile(
    r"\s*(?:昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|(?:[012]\s*)?\d\s*[:：]\s*[0-5]\s*\d)$"
)
_groupCountPattern = re.compile(r"[（(]\s*\d{1,6}\s*[)）]$")


def _joinLineBoxes(boxes):
    if not boxes:
        return ""
    parts = [boxes[0][3]]
    for prev, cur in zip(boxes, boxes[1:]):
        gap = cur[0] - prev[2]
        if gap > 4 and prev[3][-1:].isascii() and cur[3][:1].isascii() and prev[3][-1:].isalnum() and cur[3][:1].isalnum():
            parts.append(" ")
        parts.append(cur[3])
    return "".join(parts).strip()


class LocalOCR:
    def __init__(self):
        self.engine = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1,
                               det_limit_type="max", det_limit_side_len=960)

    def _read(self, capture, rect, scale):
        x1, y1, x2, y2 = rect
        pixels = np.frombuffer(capture.pixels, dtype=np.uint8).reshape(capture.height, capture.width, 4)
        region = pixels[max(0, y1):y2, max(0, x1):x2, :3]
        if min(region.shape[:2]) < 10:
            return [], None
        # 将常见的 15 像素小字放大后再做文字检测。返回坐标还原为逻辑像素。
        factor = max(1, 2.5 / scale)
        image = cv2.resize(region, None, fx=factor, fy=factor, interpolation=cv2.INTER_CUBIC)
        result, _ = self.engine(image, use_cls=False)
        words = []
        for box, text, score in result or []:
            cleaned = text.strip()
            if not cleaned:
                continue
            points = np.array(box) / (factor * scale)
            words.append((points[:, 0].min(), points[:, 1].mean(), points[:, 0].max(),
                          cleaned, float(score)))
        return sorted(words), region

    def session(self, capture, layout, row):
        s = layout.scale
        x1 = layout.sessionLeft + int(64 * s)
        x2 = layout.splitterX - int(4 * s)
        words, _ = self._read(capture, (x1, row.rowTop, x2, row.rowBottom), s)
        height = layout.rowH / s
        colW = (x2 - x1) / s
        # 过滤右侧独立时间戳框，再从左向右链式拼接同一行姓名（支持空格或中英分框）。
        upper = [
            w for w in words
            if height * .06 <= w[1] < height * .50
            and not (w[0] > colW - 62 and _sessionTimeBoxPattern.fullmatch(w[3]))
        ]
        if not upper or upper[0][0] >= 32 or upper[0][4] < .85:
            return None
        first = upper[0]
        line = [first]
        for w in upper[1:]:
            if abs(w[1] - first[1]) <= 8 and w[0] <= line[-1][2] + 24:
                if w[4] < .85:
                    return None
                line.append(w)
        if first[4] < .88 and len( _joinLineBoxes(line) ) > 2:
            return None
        name = _joinLineBoxes(line)
        nearRightEdge = line[-1][2] > colW - 25
        if nearRightEdge:
            # 时间紧贴长名称时，检测器可能合并两个文字框；打开后仍须逐字核对独立标题。
            name = _trailingTimePattern.sub("", name).strip()
        if not name or _sessionTimeBoxPattern.fullmatch(name):
            return None
        preview = " ".join(w[3] for w in words if height * .49 <= w[1] < height * .95 and w[4] > .60)
        return name, preview

    def header(self, capture, layout):
        s = layout.scale
        x1 = layout.splitterX + int(6 * s)
        x2 = min(layout.ox + layout.cw - int(60 * s), x1 + int(520 * s))
        y1 = layout.oy + int(4 * s)
        # 限制在顶部标题带内（< 80 逻辑像素），避免切入下方群置顶/群公告横幅
        y2 = min(layout.msgTopY, layout.oy + int(80 * s))
        words, region = self._read(capture, (x1, y1, x2, y2), s)
        starts = [w for w in words if w[0] <= 42 and w[4] >= .80]
        if not starts:
            return None
        # 按纵坐标取最上方标题行，防止下方横幅框因更靠左而排在前面
        first = min(starts, key=lambda w: w[1])
        sameRow = sorted((w for w in words if abs(w[1] - first[1]) <= 9 and w[0] >= first[0] - 2), key=lambda w: w[0])
        line = [first]
        for w in sameRow:
            if w is first:
                continue
            if w[0] <= line[-1][2] + 38:
                if w[4] < .80:
                    return None
                line.append(w)
        title = _joinLineBoxes(line)
        hasGroupCount = bool(_groupCountPattern.search(title))
        if not hasGroupCount:
            # 括号人数有时是独立文字框。若未识别出括号且右边紧邻区域仍有深色文字墨迹，不轻率认定为私聊。
            end = int(line[-1][2] * s) + max(1, int(2 * s))
            band = region[max(0, int((first[1] - 10) * s)):int((first[1] + 10) * s),
                          end:end + int(42 * s)]
            if band.size == 0 or band.shape[1] < 12 * s:
                return None
            gray = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
            if np.count_nonzero(np.abs(gray - np.median(gray)) > 40) > 10 * s * s:
                return None
            if first[4] < .82:
                return None
        return title
