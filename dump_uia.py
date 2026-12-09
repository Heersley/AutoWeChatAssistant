"""导出微信 4.x 主窗口的 UIA 控件树，用于编写适配器。

用法：
    python dump_uia.py           # 导出到 uia_dump.txt
    python dump_uia.py --mask    # 把控件 Name 中的文字打码，只保留结构和标点
"""

import argparse
import ctypes as ct
import re
import sys
import time
from pathlib import Path

import uiautomation as uia

from ctypes import wintypes as win

from wechat import fileVersion, user32, wechatWindows

user32.ShowWindow.argtypes = (win.HWND, ct.c_int)
user32.SystemParametersInfoW.argtypes = (win.UINT, win.UINT, ct.c_void_p, win.UINT)

SW_RESTORE = 9
SPI_GETSCREENREADER, SPI_SETSCREENREADER = 0x0046, 0x0047
outputPath = Path(__file__).with_name("uia_dump.txt")


keepWords = (
    "已置顶", "消息免打扰", "有人@我", "@所有人", "条", "未读", "星期", "昨天", "前天", "图片", "动画表情",
    "聊天记录", "语音", "视频", "文件", "链接", "撤回了一条消息", "发送", "输入", "搜索", "我", "微信",
    "会话", "消息", "折叠的群聊", "文件传输助手", "草稿", "拍了拍", "红包", "转账", "表情",
)
keepPattern = re.compile("|".join(map(re.escape, sorted(keepWords, key=len, reverse=True))))


def maskText(text):
    """保留数字、标点和界面固定用词，其余文字只留首字。"""
    parts, position = [], 0
    for match in keepPattern.finditer(text):
        parts.append(maskPlain(text[position:match.start()]))
        parts.append(match.group(0))
        position = match.end()
    parts.append(maskPlain(text[position:]))
    return "".join(parts)


def maskPlain(text):
    def mask(match):
        word = match.group(0)
        return word[0] + "*" * (len(word) - 1)
    return re.sub(r"[A-Za-z_\u4e00-\u9fff]+", mask, text)


user32.GetWindowTextW.argtypes = (win.HWND, win.LPWSTR, ct.c_int)
user32.GetWindowRect.argtypes = (win.HWND, ct.POINTER(win.RECT))
user32.SetForegroundWindow.argtypes = (win.HWND,)
user32.SetWindowPos.argtypes = (win.HWND, win.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, win.UINT)


def ensureWide(handle, minWidth=1100, minHeight=800):
    rect = win.RECT()
    user32.GetWindowRect(handle, ct.byref(rect))
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width >= minWidth and height >= minHeight:
        return
    print(f"微信窗口只有 {width}x{height}，正在拉宽到能显示聊天区……")
    user32.SetWindowPos(handle, None, rect.left, rect.top, max(width, minWidth), max(height, minHeight), 0x0014)
    time.sleep(1.5)


def openChat(root, name):
    sessionList = root.ListControl(AutomationId="session_list", searchDepth=20)
    if not sessionList.Exists(3):
        print("没找到会话列表 session_list。")
        return False
    for item in sessionList.GetChildren():
        if item.AutomationId != f"session_item_{name}":
            continue

        def chatOpened():
            if any(title == name for _, title in chatWindows()):
                return True
            page = root.GroupControl(ClassName="mmui::ChatPage", searchDepth=20)
            if not page.Exists(1):
                return False
            return len(page.GetChildren()) > 1

        if chatOpened():
            print(f"会话「{name}」已经打开（独立窗口或主窗口右侧）。")
            return True

        attempts = (
            ("SelectionItem.Select", lambda: item.GetPattern(uia.PatternId.SelectionItemPattern).Select()),
            ("Invoke", lambda: item.GetPattern(uia.PatternId.InvokePattern).Invoke()),
            ("鼠标点击", lambda: item.Click(simulateMove=False)),
        )
        for label, action in attempts:
            try:
                action()
            except Exception as error:
                print(f"  {label} 失败：{type(error).__name__}")
                continue
            time.sleep(2)
            if chatOpened():
                print(f"已打开会话：{name}（方式：{label}）")
                return True
            print(f"  {label} 执行了，但聊天页没有出现内容。")
        print("所有方式都没能打开聊天页。")
        return False
    print(f"会话列表当前显示的项里没有「{name}」，请换一个列表里看得到的会话名。")
    return False


def chatWindows():
    """独立聊天窗口：(句柄, 标题)。"""
    result = []
    for handle, windowClass, _ in wechatWindows():
        if not windowClass.startswith("Qt"):
            continue
        try:
            control = uia.ControlFromHandle(handle)
        except Exception:
            continue
        if control and control.ClassName == "mmui::ChatSingleWindow":
            result.append((handle, windowTitle(handle)))
    return result


def windowTitle(handle):
    buffer = ct.create_unicode_buffer(256)
    user32.GetWindowTextW(handle, buffer, len(buffer))
    return buffer.value


def listWindows():
    """打印全部微信顶层窗口，返回可能是主窗口的句柄（按优先级排序）。"""
    rows = []
    print("微信顶层窗口：")
    for handle, windowClass, path in wechatWindows():
        release = fileVersion(path)
        rect = win.RECT()
        user32.GetWindowRect(handle, ct.byref(rect))
        visible, iconic = bool(user32.IsWindowVisible(handle)), bool(user32.IsIconic(handle))
        title = windowTitle(handle)
        try:
            control = uia.ControlFromHandle(handle)
            uiaClass = control.ClassName if control else None
        except Exception as error:
            uiaClass = f"<{type(error).__name__}>"
        print(f"  hwnd={handle:#x} class={windowClass!r} title={title!r} visible={visible} iconic={iconic} "
              f"rect=({rect.left},{rect.top},{rect.right},{rect.bottom}) uiaClass={uiaClass!r}")
        if not release or release[0] != 4:
            continue
        score = 0
        if uiaClass == "mmui::MainWindow" or windowClass == "mmui::MainWindow":
            score += 100
        if windowClass.startswith("Qt") and windowClass.endswith("QWindowIcon"):
            score += 10
        if title in ("微信", "Weixin", "WeChat"):
            score += 50
        if visible:
            score += 5
        if score >= 50:
            rows.append((score, handle))
    return [handle for _, handle in sorted(rows, reverse=True)]


def patterns(control):
    names = []
    for label, pattern in (("Value", uia.PatternId.ValuePattern), ("Invoke", uia.PatternId.InvokePattern),
                           ("SelItem", uia.PatternId.SelectionItemPattern), ("Scroll", uia.PatternId.ScrollPattern)):
        try:
            if control.GetPattern(pattern):
                names.append(label)
        except Exception:
            pass
    return ",".join(names)


def dump(root, mask, limit=4000, maxDepth=40):
    lines, count = [], 0

    def walk(control, depth):
        nonlocal count
        if count >= limit or depth > maxDepth:
            return
        count += 1
        try:
            name = control.Name or ""
            rect = control.BoundingRectangle
            rectText = f"({rect.left},{rect.top},{rect.right},{rect.bottom})"
        except Exception:
            name, rectText = "?", "?"
        if mask:
            name = maskText(name)
        name = name.replace("\r", "\\r").replace("\n", "\\n")
        if len(name) > 80:
            name = name[:80] + "…"
        lines.append(
            f"{'  ' * depth}{control.ControlTypeName} class={control.ClassName!r} "
            f"aid={control.AutomationId!r} name={name!r} rect={rectText} pat=[{patterns(control)}]"
        )
        try:
            children = control.GetChildren()
        except Exception:
            return
        for child in children:
            walk(child, depth + 1)

    walk(root, 0)
    return lines, count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mask", action="store_true", help="对 Name 文字打码")
    parser.add_argument("--chat", help="导出前先打开这个会话（会话列表里的显示名）")
    args = parser.parse_args()

    candidates = listWindows()
    if not candidates:
        print("没在上面的窗口里找到像微信主窗口的（标题为“微信”）。请把上面的窗口列表发给我。")
        return 1
    handle = candidates[0]
    print(f"选中窗口 hwnd={handle:#x}")
    if user32.IsIconic(handle) or not user32.IsWindowVisible(handle):
        print("微信主窗口处于最小化或隐藏状态，正在还原……")
        user32.ShowWindow(handle, SW_RESTORE)
        user32.SetForegroundWindow(handle)
        time.sleep(1.5)
    ensureWide(handle)
    root = uia.ControlFromHandle(handle)
    print(f"UIA 根控件：{root.ControlTypeName} class={root.ClassName!r}")
    if args.chat:
        openChat(root, args.chat)
        root = uia.ControlFromHandle(handle)

    lines, count = dump(root, args.mask)
    reader = ct.c_int()
    user32.SystemParametersInfoW(SPI_GETSCREENREADER, 0, ct.byref(reader), 0)
    if count < 40 and not reader.value:
        print(f"控件树只有 {count} 个节点，微信可能没有开启无障碍树。正在设置系统“屏幕阅读器”标志后重试……")
        user32.SystemParametersInfoW(SPI_SETSCREENREADER, 1, None, 2)
        time.sleep(3)
        root = uia.ControlFromHandle(handle)
        lines, count = dump(root, args.mask)
        print(f"重试后 UIA 根控件：class={root.ClassName!r}，节点数 {count}")

    header = [f"# 微信主窗口数量：{len(candidates)}，节点数：{count}，屏幕阅读器标志：{bool(reader.value)}"]
    output = header + lines
    for chatHandle, title in chatWindows():
        if args.chat and title != args.chat:
            continue
        if user32.IsIconic(chatHandle):
            user32.ShowWindow(chatHandle, SW_RESTORE)
            time.sleep(1.5)
        chatLines, chatCount = dump(uia.ControlFromHandle(chatHandle), args.mask)
        shown = maskText(title) if args.mask else title
        output += ["", f"# 独立聊天窗口：{shown}，节点数：{chatCount}"] + chatLines
        count += chatCount
        print(f"已导出独立聊天窗口（{chatCount} 个节点）。")
    outputPath.write_text("\n".join(output), encoding="utf-8")
    print(f"共导出 {count} 个节点到 {outputPath}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
