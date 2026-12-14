"""微信 4.x（Windows）的窗口查找、无障碍标志和键鼠空闲检测。"""

import base64
import ctypes as ct
import functools
import os
import struct
import time
import zlib
from contextlib import contextmanager
from ctypes import wintypes as win

import uiautomation as uia


user32 = ct.WinDLL("user32", use_last_error=True)
gdi32 = ct.WinDLL("gdi32", use_last_error=True)
kernel32 = ct.WinDLL("kernel32", use_last_error=True)
versionDll = ct.WinDLL("version", use_last_error=True)
windowCallback = ct.WINFUNCTYPE(win.BOOL, win.HWND, win.LPARAM)


class Point(ct.Structure):
    _fields_ = [("x", ct.c_long), ("y", ct.c_long)]


class LastInputInfo(ct.Structure):
    _fields_ = [("size", win.UINT), ("tick", win.DWORD)]


class BitmapInfoHeader(ct.Structure):
    _fields_ = [
        ("biSize", win.DWORD), ("biWidth", ct.c_long), ("biHeight", ct.c_long),
        ("biPlanes", win.WORD), ("biBitCount", win.WORD), ("biCompression", win.DWORD),
        ("biSizeImage", win.DWORD), ("biXPelsPerMeter", ct.c_long), ("biYPelsPerMeter", ct.c_long),
        ("biClrUsed", win.DWORD), ("biClrImportant", win.DWORD),
    ]


class MouseInput(ct.Structure):
    _fields_ = [
        ("dx", ct.c_long), ("dy", ct.c_long), ("mouseData", win.DWORD),
        ("dwFlags", win.DWORD), ("time", win.DWORD), ("dwExtraInfo", ct.c_size_t),
    ]


class KeybdInput(ct.Structure):
    _fields_ = [
        ("wVk", win.WORD), ("wScan", win.WORD), ("dwFlags", win.DWORD),
        ("time", win.DWORD), ("dwExtraInfo", ct.c_size_t),
    ]


class HardwareInput(ct.Structure):
    _fields_ = [("uMsg", win.DWORD), ("wParamL", win.WORD), ("wParamH", win.WORD)]


class _InputUnion(ct.Union):
    _fields_ = [("mi", MouseInput), ("ki", KeybdInput), ("hi", HardwareInput)]


class WinInput(ct.Structure):
    _fields_ = [("type", win.DWORD), ("union", _InputUnion)]


user32.EnumWindows.argtypes = (windowCallback, win.LPARAM)
user32.ShowWindow.argtypes = (win.HWND, ct.c_int)
user32.PostMessageW.argtypes = (win.HWND, win.UINT, win.WPARAM, win.LPARAM)
user32.SendMessageTimeoutW.argtypes = (
    win.HWND, win.UINT, win.WPARAM, win.LPARAM, win.UINT, win.UINT, ct.POINTER(ct.c_size_t)
)
user32.SendMessageTimeoutW.restype = win.LPARAM
user32.GetWindowTextW.argtypes = (win.HWND, win.LPWSTR, ct.c_int)
user32.SystemParametersInfoW.argtypes = (win.UINT, win.UINT, ct.c_void_p, win.UINT)
user32.GetWindowThreadProcessId.argtypes = (win.HWND, ct.POINTER(win.DWORD))
user32.GetClassNameW.argtypes = (win.HWND, win.LPWSTR, ct.c_int)
user32.IsWindow.argtypes = user32.IsWindowVisible.argtypes = user32.IsIconic.argtypes = (win.HWND,)
user32.GetForegroundWindow.restype = win.HWND
user32.SetForegroundWindow.argtypes = (win.HWND,)
user32.SetForegroundWindow.restype = win.BOOL
user32.BringWindowToTop.argtypes = (win.HWND,)
user32.BringWindowToTop.restype = win.BOOL
user32.AttachThreadInput.argtypes = (win.DWORD, win.DWORD, win.BOOL)
user32.AttachThreadInput.restype = win.BOOL
kernel32.GetCurrentThreadId.restype = win.DWORD
user32.LockSetForegroundWindow.argtypes = (win.UINT,)
user32.LockSetForegroundWindow.restype = win.BOOL
_getWinLong = user32.GetWindowLongPtrW if hasattr(user32, "GetWindowLongPtrW") else user32.GetWindowLongW
_setWinLong = user32.SetWindowLongPtrW if hasattr(user32, "SetWindowLongPtrW") else user32.SetWindowLongW
_getWinLong.argtypes = (win.HWND, ct.c_int)
_getWinLong.restype = ct.c_ssize_t
_setWinLong.argtypes = (win.HWND, ct.c_int, ct.c_ssize_t)
_setWinLong.restype = ct.c_ssize_t
user32.SetWindowPos.argtypes = (win.HWND, win.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, win.UINT)
user32.GetWindowRect.argtypes = (win.HWND, ct.POINTER(win.RECT))
user32.GetClientRect.argtypes = (win.HWND, ct.POINTER(win.RECT))
user32.ClientToScreen.argtypes = (win.HWND, ct.POINTER(Point))
user32.ScreenToClient.argtypes = (win.HWND, ct.POINTER(Point))
user32.GetCursorPos.argtypes = (ct.POINTER(Point),)
user32.GetCursorPos.restype = win.BOOL
user32.SetCursorPos.argtypes = (ct.c_int, ct.c_int)
user32.SetCursorPos.restype = win.BOOL
user32.SendInput.argtypes = (win.UINT, ct.POINTER(WinInput), ct.c_int)
user32.SendInput.restype = win.UINT
user32.OpenClipboard.argtypes = (win.HWND,)
user32.OpenClipboard.restype = win.BOOL
user32.EmptyClipboard.restype = win.BOOL
user32.SetClipboardData.argtypes = (win.UINT, win.HANDLE)
user32.SetClipboardData.restype = win.HANDLE
user32.CloseClipboard.restype = win.BOOL
user32.WindowFromPoint.argtypes = (Point,)
user32.WindowFromPoint.restype = win.HWND
user32.ChildWindowFromPoint.argtypes = (win.HWND, Point)
user32.ChildWindowFromPoint.restype = win.HWND
user32.GetLastInputInfo.argtypes = (ct.POINTER(LastInputInfo),)
user32.GetWindowDC.argtypes = user32.GetDC.argtypes = (win.HWND,)
user32.GetWindowDC.restype = user32.GetDC.restype = win.HDC
user32.ReleaseDC.argtypes = (win.HWND, win.HDC)
user32.PrintWindow.argtypes = (win.HWND, win.HDC, win.UINT)
user32.PrintWindow.restype = win.BOOL
if hasattr(user32, "GetDpiForWindow"):
    user32.GetDpiForWindow.argtypes = (win.HWND,)
    user32.GetDpiForWindow.restype = win.UINT
gdi32.CreateCompatibleDC.argtypes = (win.HDC,)
gdi32.CreateCompatibleDC.restype = win.HDC
gdi32.CreateCompatibleBitmap.argtypes = (win.HDC, ct.c_int, ct.c_int)
gdi32.CreateCompatibleBitmap.restype = win.HBITMAP
gdi32.SelectObject.argtypes = (win.HDC, win.HGDIOBJ)
gdi32.SelectObject.restype = win.HGDIOBJ
gdi32.DeleteObject.argtypes = (win.HGDIOBJ,)
gdi32.DeleteDC.argtypes = (win.HDC,)
gdi32.GetDIBits.argtypes = (win.HDC, win.HBITMAP, win.UINT, win.UINT, ct.c_void_p, ct.c_void_p, win.UINT)
gdi32.BitBlt.argtypes = (win.HDC, ct.c_int, ct.c_int, ct.c_int, ct.c_int, win.HDC, ct.c_int, ct.c_int, win.DWORD)
kernel32.OpenProcess.argtypes = (win.DWORD, win.BOOL, win.DWORD)
kernel32.OpenProcess.restype = win.HANDLE
kernel32.GlobalAlloc.argtypes = (win.UINT, ct.c_size_t)
kernel32.GlobalAlloc.restype = win.HANDLE
kernel32.GlobalLock.argtypes = (win.HANDLE,)
kernel32.GlobalLock.restype = ct.c_void_p
kernel32.GlobalUnlock.argtypes = (win.HANDLE,)
kernel32.GlobalFree.argtypes = (win.HANDLE,)
kernel32.QueryFullProcessImageNameW.argtypes = (win.HANDLE, win.DWORD, win.LPWSTR, ct.POINTER(win.DWORD))
kernel32.CloseHandle.argtypes = (win.HANDLE,)
kernel32.GetTickCount64.restype = ct.c_uint64
versionDll.GetFileVersionInfoSizeW.argtypes = (win.LPCWSTR, ct.POINTER(win.DWORD))
versionDll.GetFileVersionInfoSizeW.restype = win.DWORD
versionDll.GetFileVersionInfoW.argtypes = (win.LPCWSTR, win.DWORD, win.DWORD, ct.c_void_p)
versionDll.VerQueryValueW.argtypes = (ct.c_void_p, win.LPCWSTR, ct.POINTER(ct.c_void_p), ct.POINTER(win.UINT))

SW_SHOWNOACTIVATE, SW_SHOWMINNOACTIVE, SW_RESTORE = 4, 7, 9
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x0001, 0x0002, 0x0004, 0x0010, 0x0020
GWL_EXSTYLE, WS_EX_NOACTIVATE = -20, 0x08000000
LSFW_LOCK, LSFW_UNLOCK = 1, 2
WM_CLOSE, WM_KEYDOWN, WM_KEYUP, VK_RETURN = 0x0010, 0x0100, 0x0101, 0x0D
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK, MK_LBUTTON = 0x0201, 0x0202, 0x0203, 0x0001
WM_MOUSEWHEEL = 0x020A
SPI_GETSCREENREADER, SPI_SETSCREENREADER, SPIF_SENDCHANGE = 0x0046, 0x0047, 0x0002
PW_RENDERFULLCONTENT, SRCCOPY, BI_RGB, DIB_RGB_COLORS = 2, 0x00CC0020, 0, 0
CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_WHEEL = 0x0002, 0x0004, 0x0800
KEYEVENTF_KEYUP, VK_BACK, VK_CONTROL, VK_A, VK_V = 0x0002, 0x08, 0x11, 0x41, 0x56
MainTitles = {"微信", "Weixin", "WeChat"}


def idleFromTicks(now, marker):
    elapsed = (now - marker) & 0xFFFFFFFF
    return elapsed / 1000 if elapsed < 0x80000000 else 0.0


def lastInput():
    info = LastInputInfo(ct.sizeof(LastInputInfo), 0)
    if not user32.GetLastInputInfo(ct.byref(info)):
        raise ct.WinError(ct.get_last_error())
    return idleFromTicks(kernel32.GetTickCount64(), info.tick), info.tick


def imagePath(pid):
    process = kernel32.OpenProcess(0x1000, False, pid)
    if not process:
        return ""
    try:
        path = ct.create_unicode_buffer(1024)
        size = win.DWORD(len(path))
        if kernel32.QueryFullProcessImageNameW(process, 0, path, ct.byref(size)):
            return path.value
        return ""
    finally:
        kernel32.CloseHandle(process)


@functools.lru_cache(maxsize=8)
def fileVersion(path):
    if not path:
        return None
    dataSize = versionDll.GetFileVersionInfoSizeW(path, None)
    if not dataSize:
        return None
    data = ct.create_string_buffer(dataSize)
    value = ct.c_void_p()
    valueSize = win.UINT()
    if not versionDll.GetFileVersionInfoW(path, 0, dataSize, data):
        return None
    if not versionDll.VerQueryValueW(data, "\\", ct.byref(value), ct.byref(valueSize)) or valueSize.value < 16:
        return None
    fields = ct.cast(value, ct.POINTER(win.DWORD * 4)).contents
    if fields[0] != 0xFEEF04BD:
        return None
    return fields[2] >> 16, fields[2] & 0xFFFF, fields[3] >> 16, fields[3] & 0xFFFF


def wechatWindows():
    windows = []
    paths = {}

    @windowCallback
    def collect(handle, _):
        pid = win.DWORD()
        user32.GetWindowThreadProcessId(handle, ct.byref(pid))
        if pid.value not in paths:
            paths[pid.value] = imagePath(pid.value)
        image = paths[pid.value]
        if os.path.basename(image).lower() in {"weixin.exe", "wechat.exe"}:
            windowClass = ct.create_unicode_buffer(256)
            user32.GetClassNameW(handle, windowClass, len(windowClass))
            windows.append((handle, windowClass.value, image))
        return True

    ct.set_last_error(0)
    if not user32.EnumWindows(collect, 0) and ct.get_last_error():
        raise ct.WinError(ct.get_last_error())
    return windows


def isWindow(handle):
    return bool(handle and user32.IsWindow(handle))


def isMinimized(handle):
    return bool(handle and user32.IsIconic(handle))


def getForegroundWindow():
    return user32.GetForegroundWindow()


def isWechatHandle(handle):
    if not handle:
        return False
    pid = win.DWORD()
    user32.GetWindowThreadProcessId(handle, ct.byref(pid))
    if not pid.value:
        return False
    return os.path.basename(imagePath(pid.value)).lower() in {"weixin.exe", "wechat.exe"}


def isWechatForeground():
    return isWechatHandle(getForegroundWindow())


def getCursorPos():
    point = Point(0, 0)
    if user32.GetCursorPos(ct.byref(point)):
        return point.x, point.y
    return 0, 0


def setCursorPos(screenX, screenY):
    return bool(user32.SetCursorPos(int(screenX), int(screenY)))


def isCursorOverWechat(pos=None):
    x, y = pos if pos is not None else getCursorPos()
    hwnd = user32.WindowFromPoint(Point(x, y))
    return isWechatHandle(hwnd)


def pcWechatStatus():
    """返回 (微信是否在前台, 鼠标指针是否在微信窗口内, 当前光标坐标)。"""
    pos = getCursorPos()
    return isWechatForeground(), isCursorOverWechat(pos), pos


def sendWindowBehind(handle, afterHandle):
    """把新弹出的窗口放到用户当前工作窗口之后，避免遮挡或打扰。"""
    if handle and afterHandle and handle != afterHandle:
        user32.SetWindowPos(handle, afterHandle, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


@contextmanager
def suppressActivation(handle, keepBehind=None):
    """在操作期间给微信窗口刷新 WS_EX_NOACTIVATE，结束后压回原窗口后方并尽量把焦点还给原窗口。"""
    if not handle:
        yield False, False
        return
    oldStyle = _getWinLong(handle, GWL_EXSTYLE)
    addedStyle = not (oldStyle & WS_EX_NOACTIVATE)
    if addedStyle:
        _setWinLong(handle, GWL_EXSTYLE, oldStyle | WS_EX_NOACTIVATE)
        user32.SetWindowPos(
            handle, None, 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
    locked = bool(user32.LockSetForegroundWindow(LSFW_LOCK))
    try:
        yield addedStyle, locked
    finally:
        if locked:
            user32.LockSetForegroundWindow(LSFW_UNLOCK)
        if addedStyle:
            _setWinLong(handle, GWL_EXSTYLE, oldStyle)
            user32.SetWindowPos(
                handle, None, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
        if keepBehind and not isWechatHandle(keepBehind) and isWindow(keepBehind):
            sendWindowBehind(handle, keepBehind)
            if isWechatHandle(getForegroundWindow()):
                user32.SetForegroundWindow(keepBehind)


def postClickSilent(handle, screenX, screenY, double=False, toChild=False, waitMs=80, keepBehind=None):
    """临时加上 WS_EX_NOACTIVATE（含 SWP_FRAMECHANGED 刷新）并锁前台后投递点击。"""
    with suppressActivation(handle, keepBehind=keepBehind) as (addedStyle, locked):
        ok = postClick(handle, screenX, screenY, double=double, toChild=toChild)
        if waitMs > 0:
            time.sleep(waitMs / 1000.0)
        return ok, addedStyle, locked


def windowTitle(handle):
    buffer = ct.create_unicode_buffer(512)
    user32.GetWindowTextW(handle, buffer, len(buffer))
    return buffer.value


def screenReaderOn():
    flag = win.BOOL()
    user32.SystemParametersInfoW(SPI_GETSCREENREADER, 0, ct.byref(flag), 0)
    return bool(flag.value)


def enableScreenReader():
    """打开系统“屏幕阅读器”标志（到注销为止）。微信 4.x 启动时检测到它才会暴露控件树。"""
    return bool(user32.SystemParametersInfoW(SPI_SETSCREENREADER, 1, None, SPIF_SENDCHANGE))


def pokeWechatUia():
    """向已运行的微信 4.x Qt 顶层窗口发送 WM_GETOBJECT，尝试热唤醒 UIA 控件树。"""
    WM_GETOBJECT, UIA_ROOT_OBJECT_ID, OBJID_CLIENT, SMTO_ABORTIFHUNG = 0x003D, -25, -4, 0x0002
    for handle, windowClass, path in wechatWindows():
        if not windowClass.startswith("Qt") or "TrayIcon" in windowClass:
            continue
        release = fileVersion(path)
        if not release or release[0] != 4:
            continue
        res = ct.c_size_t(0)
        for objId in (UIA_ROOT_OBJECT_ID, OBJID_CLIENT):
            user32.SendMessageTimeoutW(handle, WM_GETOBJECT, 0, objId, SMTO_ABORTIFHUNG, 300, ct.byref(res))


def restoreWindow(handle):
    """把最小化或隐藏的窗口还原（优先不抢焦点）。返回是否执行了还原。"""
    if not handle:
        return False
    if not user32.IsIconic(handle) and user32.IsWindowVisible(handle):
        return False
    user32.ShowWindow(handle, SW_SHOWNOACTIVATE)
    time.sleep(0.5)
    if user32.IsIconic(handle) or not user32.IsWindowVisible(handle):
        user32.ShowWindow(handle, SW_RESTORE)
        time.sleep(0.5)
    return True


def minimizeWindow(handle):
    if handle:
        user32.ShowWindow(handle, SW_SHOWMINNOACTIVE)


def uiaWindows():
    """微信 4.x 的 Qt 顶层窗口：(句柄, UIA 控件, 标题)。"""
    result = []
    for handle, windowClass, path in wechatWindows():
        if not windowClass.startswith("Qt") or "TrayIcon" in windowClass:
            continue
        release = fileVersion(path)
        if not release or release[0] != 4:
            continue
        try:
            control = uia.ControlFromHandle(handle)
        except Exception:
            continue
        if control:
            result.append((handle, control, windowTitle(handle)))
    return result


def findWechatMainHandle(restore=False):
    """不依赖 UIA，仅靠 Win32 查找微信 4.x 主窗口句柄。"""
    candidates = []
    for handle, windowClass, path in wechatWindows():
        if not windowClass.startswith("Qt") or "TrayIcon" in windowClass:
            continue
        release = fileVersion(path)
        if not release or release[0] != 4:
            continue
        title = windowTitle(handle)
        if title not in MainTitles:
            continue
        visible = bool(user32.IsWindowVisible(handle))
        iconic = bool(user32.IsIconic(handle))
        score = (10 if visible else 0) + (5 if not iconic else 0)
        candidates.append((score, handle))
    if not candidates:
        return None
    handle = max(candidates)[1]
    if restore:
        restoreWindow(handle)
    return handle


def ensureWindowSize(handle, minWidth=960, minHeight=700):
    """确保微信主窗口足够宽，左右两栏（会话列表 + 聊天区）都能显示。"""
    if not handle:
        return
    scale = getWindowScale(handle)
    needW, needH = int(minWidth * scale), int(minHeight * scale)
    rect = win.RECT()
    if not user32.GetWindowRect(handle, ct.byref(rect)):
        return
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w >= needW and h >= needH:
        return
    left = max(10, rect.left) if rect.left >= 0 else rect.left
    top = max(10, rect.top) if rect.top >= 0 else rect.top
    user32.SetWindowPos(handle, None, left, top, max(w, needW), max(h, needH), SWP_NOZORDER | SWP_NOACTIVATE)
    time.sleep(0.5)


def clientOriginInCapture(handle, capture):
    """返回客户区在 WindowCapture 截图中的 (ox, oy, clientW, clientH)。"""
    crect = win.RECT()
    if not user32.GetClientRect(handle, ct.byref(crect)):
        return 0, 0, capture.width, capture.height
    pt = Point(0, 0)
    if not user32.ClientToScreen(handle, ct.byref(pt)):
        return 0, 0, capture.width, capture.height
    ox = max(0, pt.x - capture.left)
    oy = max(0, pt.y - capture.top)
    cw = min(capture.width - ox, crect.right - crect.left)
    ch = min(capture.height - oy, crect.bottom - crect.top)
    return ox, oy, max(1, cw), max(1, ch)


def setClipboardText(text):
    """将 Unicode 文本写入 Windows 剪贴板。"""
    encoded = (text + "\0").encode("utf-16-le")
    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    hMem = None
    try:
        user32.EmptyClipboard()
        hMem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not hMem:
            return False
        ptr = kernel32.GlobalLock(hMem)
        if not ptr:
            kernel32.GlobalFree(hMem)
            return False
        try:
            ct.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hMem)
        if not user32.SetClipboardData(CF_UNICODETEXT, hMem):
            kernel32.GlobalFree(hMem)
            return False
        hMem = None  # 系统接管内存
        return True
    finally:
        user32.CloseClipboard()


def _sendKeyEvent(vk, up=False):
    inp = WinInput(type=INPUT_KEYBOARD)
    inp.union.ki = KeybdInput(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP if up else 0, time=0, dwExtraInfo=0)
    return inp


def bringToFront(handle):
    """尽量把微信主窗口带到最前面并获取输入焦点，避免被终端等窗口遮挡导致点击失效。"""
    if not handle or not isWindow(handle):
        return False
    if user32.IsIconic(handle) or not user32.IsWindowVisible(handle):
        user32.ShowWindow(handle, SW_RESTORE)
        time.sleep(0.15)
    if user32.GetForegroundWindow() == handle:
        return True
    fg = user32.GetForegroundWindow()
    curTid = kernel32.GetCurrentThreadId()
    fgTid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    tgtTid = user32.GetWindowThreadProcessId(handle, None)
    attachedFg = attachedTgt = False
    try:
        if fgTid and fgTid != curTid:
            attachedFg = bool(user32.AttachThreadInput(curTid, fgTid, True))
        if tgtTid and tgtTid != curTid:
            attachedTgt = bool(user32.AttachThreadInput(curTid, tgtTid, True))
        user32.BringWindowToTop(handle)
        user32.SetForegroundWindow(handle)
    finally:
        if attachedTgt:
            user32.AttachThreadInput(curTid, tgtTid, False)
        if attachedFg:
            user32.AttachThreadInput(curTid, fgTid, False)
    if user32.GetForegroundWindow() == handle:
        return True
    # 兜底：短暂置顶再取消，确保窗口浮到最上层
    HWND_TOPMOST = win.HWND(-1)
    HWND_NOTOPMOST = win.HWND(-2)
    flags = 0x0001 | 0x0002  # SWP_NOSIZE | SWP_NOMOVE
    user32.SetWindowPos(handle, HWND_TOPMOST, 0, 0, 0, 0, flags)
    user32.SetWindowPos(handle, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
    user32.SetForegroundWindow(handle)
    return user32.GetForegroundWindow() == handle


def clickScreen(screenX, screenY):
    """移动光标并发送左键点击（用于免 UIA 视觉模式）。"""
    user32.SetCursorPos(int(screenX), int(screenY))
    time.sleep(0.03)
    events = (WinInput * 2)(
        WinInput(type=INPUT_MOUSE, union=_InputUnion(mi=MouseInput(dwFlags=MOUSEEVENTF_LEFTDOWN))),
        WinInput(type=INPUT_MOUSE, union=_InputUnion(mi=MouseInput(dwFlags=MOUSEEVENTF_LEFTUP))),
    )
    user32.SendInput(2, events, ct.sizeof(WinInput))
    time.sleep(0.08)


def wheelScreen(screenX, screenY, delta):
    """移动光标并发送滚轮事件（delta < 0 向下滚动，delta > 0 向上滚动）。"""
    user32.SetCursorPos(int(screenX), int(screenY))
    time.sleep(0.03)
    event = WinInput(
        type=INPUT_MOUSE,
        union=_InputUnion(mi=MouseInput(mouseData=int(delta) & 0xFFFFFFFF, dwFlags=MOUSEEVENTF_WHEEL)),
    )
    user32.SendInput(1, ct.byref(event), ct.sizeof(WinInput))
    time.sleep(0.12)


def postWheel(handle, screenX, screenY, delta, toChild=False):
    """向窗口静默投递滚轮消息（不移动光标、不刷新 GetLastInputInfo）。"""
    if not handle:
        return False
    target = handle
    if toChild:
        point = Point(int(screenX), int(screenY))
        if user32.ScreenToClient(handle, ct.byref(point)):
            child = user32.ChildWindowFromPoint(handle, point)
            if child and child != handle:
                target = child
    wparam = (int(delta) & 0xFFFF) << 16
    lparam = (int(screenX) & 0xFFFF) | ((int(screenY) & 0xFFFF) << 16)
    return bool(user32.PostMessageW(target, WM_MOUSEWHEEL, wparam, lparam))


def sendCtrlV():
    events = (WinInput * 4)(
        _sendKeyEvent(VK_CONTROL, False),
        _sendKeyEvent(VK_V, False),
        _sendKeyEvent(VK_V, True),
        _sendKeyEvent(VK_CONTROL, True),
    )
    user32.SendInput(4, events, ct.sizeof(WinInput))
    time.sleep(0.1)


def sendEnterKey():
    events = (WinInput * 2)(
        _sendKeyEvent(VK_RETURN, False),
        _sendKeyEvent(VK_RETURN, True),
    )
    user32.SendInput(2, events, ct.sizeof(WinInput))
    time.sleep(0.08)


def sendClearInput():
    """发送 Ctrl+A + Backspace 清空当前获得焦点的输入框，防止中止发送后残留草稿。"""
    events = (WinInput * 6)(
        _sendKeyEvent(VK_CONTROL, False),
        _sendKeyEvent(VK_A, False),
        _sendKeyEvent(VK_A, True),
        _sendKeyEvent(VK_CONTROL, True),
        _sendKeyEvent(VK_BACK, False),
        _sendKeyEvent(VK_BACK, True),
    )
    user32.SendInput(6, events, ct.sizeof(WinInput))
    time.sleep(0.08)


def cropCapturePng(capture, x1, y1, x2, y2, maxSide=768):
    """按窗口截图内部坐标裁剪矩形并编码为 data:image/png;base64,...。"""
    if capture is None:
        return None, (0, 0)
    x1, y1 = max(0, int(x1)), max(0, int(y1))
    x2, y2 = min(capture.width, int(x2)), min(capture.height, int(y2))
    cropW, cropH = x2 - x1, y2 - y1
    if cropW < 8 or cropH < 8:
        return None, (0, 0)
    stride = 1
    while max(cropW // stride, cropH // stride) > maxSide:
        stride += 1
    outW = (cropW + stride - 1) // stride
    outH = (cropH + stride - 1) // stride
    pixels, winW, step4 = capture.pixels, capture.width, 4 * stride
    rgbRows = []
    for y in range(y1, y2, stride):
        rowStart = (y * winW + x1) * 4
        rowEnd = (y * winW + x2) * 4
        rowBgra = pixels[rowStart:rowEnd]
        rgb = bytearray(outW * 3)
        rgb[0::3] = rowBgra[2::step4]
        rgb[1::3] = rowBgra[1::step4]
        rgb[2::3] = rowBgra[0::step4]
        rgbRows.append(bytes(rgb))
    pngBytes = encodeRgbPng(outW, outH, rgbRows)
    return "data:image/png;base64," + base64.b64encode(pngBytes).decode("ascii"), (outW, outH)


def hasUnexposedMainWindow():
    """微信 4.x 主窗口存在，但因未开启无障碍树，UIA 类名仍为 Qt...QWindowIcon。"""
    for _, control, title in uiaWindows():
        if title in MainTitles and control.ClassName != "mmui::MainWindow":
            return True
    return False


def mainWindow(restore=False):
    """返回 (句柄, UIA 控件)。restore=True 时把最小化或隐藏的主窗口还原。"""
    roots = [(handle, control) for handle, control, _ in uiaWindows() if control.ClassName == "mmui::MainWindow"]
    if len(roots) != 1:
        return None
    handle, control = roots[0]
    if restore and restoreWindow(handle):
        control = uia.ControlFromHandle(handle)
    return handle, control


def chatWindows():
    """独立聊天窗口：(句柄, UIA 控件, 标题)。"""
    return [entry for entry in uiaWindows() if entry[1].ClassName == "mmui::ChatSingleWindow"]


def closeWindow(handle):
    user32.PostMessageW(handle, WM_CLOSE, 0, 0)


def pressEnter(handle):
    """向窗口投递回车（PostMessage 不经过系统输入队列，不会刷新键鼠空闲计时）。"""
    user32.PostMessageW(handle, WM_KEYDOWN, VK_RETURN, 0x001C0001)
    user32.PostMessageW(handle, WM_KEYUP, VK_RETURN, 0xC01C0001)


def postClick(handle, screenX, screenY, double=False, toChild=False):
    """向窗口投递鼠标点击消息（不移动系统光标、不刷新键鼠空闲计时）。"""
    point = Point(int(screenX), int(screenY))
    if not user32.ScreenToClient(handle, ct.byref(point)):
        return False
    target = handle
    if toChild:
        child = user32.ChildWindowFromPoint(handle, point)
        if child and child != handle:
            point = Point(int(screenX), int(screenY))
            if user32.ScreenToClient(child, ct.byref(point)):
                target = child
    lparam = (point.x & 0xFFFF) | ((point.y & 0xFFFF) << 16)
    user32.PostMessageW(target, WM_LBUTTONDOWN, MK_LBUTTON, lparam)
    user32.PostMessageW(target, WM_LBUTTONUP, 0, lparam)
    if double:
        user32.PostMessageW(target, WM_LBUTTONDBLCLK, MK_LBUTTON, lparam)
        user32.PostMessageW(target, WM_LBUTTONUP, 0, lparam)
    return True


def wechatRoot():
    found = mainWindow(restore=True)
    return found[1] if found else None


def getWindowScale(handle):
    if handle and hasattr(user32, "GetDpiForWindow"):
        dpi = user32.GetDpiForWindow(handle)
        if dpi:
            return dpi / 96.0
    return 1.0


class WindowCapture:
    """窗口像素快照（BGRA，从上到下存储），用于通过头像与气泡位置区分消息收发方向。"""

    def __init__(self, left, top, width, height, pixels, scale, source):
        self.left, self.top = left, top
        self.width, self.height = width, height
        self.pixels = pixels
        self.scale = scale
        self.source = source

    def pixel(self, x, y):
        offset = (y * self.width + x) * 4
        return self.pixels[offset], self.pixels[offset + 1], self.pixels[offset + 2]


def _hasContent(pixels, width, height):
    """检查截图内部客户区是否不全是纯黑、全零或纯单色（防止硬件加速层黑屏被标题栏边框放行）。"""
    x1, x2 = max(1, width // 8), max(2, width - width // 8)
    y1, y2 = max(1, height // 8), max(2, height - height // 8)
    stepX = max(1, (x2 - x1) // 16)
    stepY = max(1, (y2 - y1) // 16)
    first = None
    hasVariance = False
    nonBlack = total = 0
    for y in range(y1, y2, stepY):
        rowBase = y * width * 4
        for x in range(x1, x2, stepX):
            off = rowBase + x * 4
            b, g, r = pixels[off], pixels[off + 1], pixels[off + 2]
            total += 1
            if b + g + r > 15:
                nonBlack += 1
            rgb = (b, g, r)
            if first is None:
                first = rgb
            elif rgb != first:
                hasVariance = True
    return bool(total and hasVariance and (nonBlack / total) >= 0.05)


def captureWindow(handle):
    """截取窗口画面（优先 PrintWindow，不抢焦点；失败或全黑时回退屏幕 BitBlt）。"""
    if not handle or user32.IsIconic(handle) or not user32.IsWindowVisible(handle):
        return None
    rect = win.RECT()
    if not user32.GetWindowRect(handle, ct.byref(rect)):
        return None
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return None

    screenDC = user32.GetDC(None)
    if not screenDC:
        return None
    memDC = bitmap = oldObj = None
    try:
        memDC = gdi32.CreateCompatibleDC(screenDC)
        bitmap = gdi32.CreateCompatibleBitmap(screenDC, width, height)
        if not memDC or not bitmap:
            return None
        oldObj = gdi32.SelectObject(memDC, bitmap)

        bmi = BitmapInfoHeader()
        bmi.biSize = ct.sizeof(BitmapInfoHeader)
        bmi.biWidth = width
        bmi.biHeight = -height  # top-down
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = BI_RGB
        buf = (ct.c_ubyte * (width * height * 4))()

        source = None
        if user32.PrintWindow(handle, memDC, PW_RENDERFULLCONTENT):
            if gdi32.GetDIBits(memDC, bitmap, 0, height, buf, ct.byref(bmi), DIB_RGB_COLORS):
                if _hasContent(buf, width, height):
                    source = "PrintWindow"
        if source is None:
            if gdi32.BitBlt(memDC, 0, 0, width, height, screenDC, rect.left, rect.top, SRCCOPY):
                if gdi32.GetDIBits(memDC, bitmap, 0, height, buf, ct.byref(bmi), DIB_RGB_COLORS):
                    if _hasContent(buf, width, height):
                        source = "BitBlt"
        if source is None:
            return None
        return WindowCapture(rect.left, rect.top, width, height, bytes(buf), getWindowScale(handle), source)
    finally:
        if oldObj and memDC:
            gdi32.SelectObject(memDC, oldObj)
        if bitmap:
            gdi32.DeleteObject(bitmap)
        if memDC:
            gdi32.DeleteDC(memDC)
        user32.ReleaseDC(None, screenDC)


def _median(values):
    values.sort()
    return values[len(values) // 2]


def classifyMessageRow(capture, itemRect, listRect=None):
    """根据消息行左右头像区与绿色气泡判断方向，返回 (方向, 诊断字典)。

    方向为 'self'（我发出的，右对齐）、'other'（对方发出的，左对齐）或 'unknown'。
    """
    if capture is None or itemRect is None:
        return "unknown", {}
    scale = capture.scale
    left = itemRect.left - capture.left
    top = itemRect.top - capture.top
    right = itemRect.right - capture.left
    bottom = itemRect.bottom - capture.top
    if listRect is not None:
        left = max(left, listRect.left - capture.left)
        top = max(top, listRect.top - capture.top)
        right = min(right, listRect.right - capture.left)
        bottom = min(bottom, listRect.bottom - capture.top)
    left, top = max(0, left), max(0, top)
    right, bottom = min(capture.width, right), min(capture.height, bottom)
    rowW, rowH = right - left, bottom - top
    if rowW < int(160 * scale) or rowH < int(20 * scale):
        return "unknown", {"row": (rowW, rowH)}

    # 采样最左侧纯背景条，取中位数作为聊天背景色（兼容浅色/深色主题）
    bgX = min(right - 1, left + max(2, int(5 * scale)))
    bgB, bgG, bgR = [], [], []
    stepBg = max(1, rowH // 8)
    for y in range(top + 2, bottom - 2, stepBg):
        b, g, r = capture.pixel(bgX, y)
        bgB.append(b)
        bgG.append(g)
        bgR.append(r)
    if not bgB:
        return "unknown", {}
    refB, refG, refR = _median(bgB), _median(bgG), _median(bgR)

    # 头像区：距左/右边缘 16..72 逻辑像素，位于消息行顶部 8..58 逻辑像素
    rawTop = itemRect.top - capture.top
    yStart = max(top + 1, rawTop + int(8 * scale))
    yEnd = min(bottom - 1, rawTop + int(58 * scale))
    if yEnd <= yStart + 2:
        yStart, yEnd = top + 1, bottom - 1
    step = max(2, int(3 * scale))

    def diffRatio(x1, x2):
        x1, x2 = max(left, x1), min(right, x2)
        total = diff = 0
        for y in range(yStart, yEnd, step):
            for x in range(x1, x2, step):
                b, g, r = capture.pixel(x, y)
                total += 1
                if abs(b - refB) + abs(g - refG) + abs(r - refR) > 24:
                    diff += 1
        return diff / total if total else 0.0

    inMin, inMax = int(16 * scale), int(72 * scale)
    leftDiff = diffRatio(left + inMin, left + inMax)
    rightDiff = diffRatio(right - inMax, right - inMin)

    # 微信己方文字气泡为绿色（浅色 #95EC69，深色 #28B561 / #3EB575）
    midX1, midX2 = left + inMax, right - inMax
    greenTotal = greenHits = 0
    if midX2 > midX1 + step:
        for y in range(top + step, bottom - step, step * 2):
            for x in range(midX1, midX2, step * 2):
                b, g, r = capture.pixel(x, y)
                greenTotal += 1
                if g >= 110 and g - r >= 20 and g - b >= 20:
                    greenHits += 1
    greenRatio = greenHits / greenTotal if greenTotal else 0.0

    stats = {
        "src": capture.source,
        "bg": (refR, refG, refB),
        "L": round(leftDiff, 3),
        "R": round(rightDiff, 3),
        "G": round(greenRatio, 3),
    }
    if rightDiff >= 0.12 and leftDiff < 0.05:
        return "self", stats
    if leftDiff >= 0.12 and rightDiff < 0.05:
        return "other", stats
    if rightDiff >= 0.08 and rightDiff >= leftDiff * 2.5:
        return "self", stats
    if leftDiff >= 0.08 and leftDiff >= rightDiff * 2.5:
        return "other", stats
    if greenRatio >= 0.04 and leftDiff < 0.08:
        return "self", stats
    # 超长消息顶部滚出消息列表上边界时头像被裁掉，按气泡左右停靠不对称性兜底判定
    if listRect is not None and itemRect.top < listRect.top and midX2 > midX1 + int(120 * scale):
        yStart, yEnd = top + 1, bottom - 1
        span = min(int(110 * scale), (midX2 - midX1) // 2)
        innerLeft = diffRatio(midX1, midX1 + span)
        innerRight = diffRatio(midX2 - span, midX2)
        if innerLeft >= 0.14 and rightDiff < 0.04 and innerLeft >= max(0.01, innerRight) * 1.8:
            return "other", stats
        if innerRight >= 0.14 and leftDiff < 0.04 and innerRight >= max(0.01, innerLeft) * 1.8:
            return "self", stats
    return "unknown", stats


def computeAvatarSignature(capture, x1, y1, x2, y2):
    """对头像矩形内部区域计算 4x4 网格 RGB 均值特征（48 元整数元组），抗轻微位移与圆角背景干扰。"""
    if capture is None:
        return None
    x1, y1 = max(0, int(x1)), max(0, int(y1))
    x2, y2 = min(capture.width, int(x2)), min(capture.height, int(y2))
    w, h = x2 - x1, y2 - y1
    if w < 12 or h < 12:
        return None
    # 向内收缩 12% 以排除圆角和边缘抗锯齿背景
    padX, padY = max(1, w // 8), max(1, h // 8)
    ix1, iy1 = x1 + padX, y1 + padY
    ix2, iy2 = x2 - padX, y2 - padY
    iw, ih = ix2 - ix1, iy2 - iy1
    if iw < 8 or ih < 8:
        ix1, iy1, ix2, iy2, iw, ih = x1, y1, x2, y2, w, h

    pixels, winW = capture.pixels, capture.width
    sig = []
    for gy in range(4):
        cy1 = iy1 + (ih * gy) // 4
        cy2 = max(cy1 + 1, iy1 + (ih * (gy + 1)) // 4)
        for gx in range(4):
            cx1 = ix1 + (iw * gx) // 4
            cx2 = max(cx1 + 1, ix1 + (iw * (gx + 1)) // 4)
            stepX = max(1, (cx2 - cx1) // 4)
            stepY = max(1, (cy2 - cy1) // 4)
            sr = sg = sb = cnt = 0
            for y in range(cy1, cy2, stepY):
                row = y * winW * 4
                for x in range(cx1, cx2, stepX):
                    off = row + x * 4
                    sb += pixels[off]
                    sg += pixels[off + 1]
                    sr += pixels[off + 2]
                    cnt += 1
            if cnt == 0:
                return None
            sig.extend((sr // cnt, sg // cnt, sb // cnt))
    return tuple(sig)


def avatarDistance(sigA, sigB):
    """计算两个 4x4 头像特征的平均单通道 L1 距离（0..255）。"""
    if not sigA or not sigB or len(sigA) != len(sigB):
        return 255.0
    return sum(abs(a - b) for a, b in zip(sigA, sigB)) / len(sigA)


def extractLaneAvatarSignature(capture, laneX1, laneX2, y1, y2, bgColor=None):
    """在指定头像通道矩形内定位头像紧包围盒并计算头像特征。"""
    if capture is None:
        return None
    x1, y1 = max(0, int(laneX1)), max(0, int(y1))
    x2, y2 = min(capture.width, int(laneX2)), min(capture.height, int(y2))
    if x2 - x1 < 12 or y2 - y1 < 12:
        return None
    if bgColor is None:
        bgX = max(0, x1 - 4)
        bgB, bgG, bgR = [], [], []
        stepBg = max(1, (y2 - y1) // 8)
        for y in range(y1, y2, stepBg):
            b, g, r = capture.pixel(bgX, y)
            bgB.append(b)
            bgG.append(g)
            bgR.append(r)
        if not bgB:
            return None
        refB, refG, refR = _median(bgB), _median(bgG), _median(bgR)
    else:
        refB, refG, refR = bgColor

    pixels, winW = capture.pixels, capture.width
    step = max(1, int(2 * capture.scale))
    minX, minY, maxX, maxY = x2, y2, x1, y1
    hits = 0
    for y in range(y1, y2, step):
        row = y * winW * 4
        for x in range(x1, x2, step):
            off = row + x * 4
            if abs(pixels[off] - refB) + abs(pixels[off + 1] - refG) + abs(pixels[off + 2] - refR) > 24:
                hits += 1
                if x < minX:
                    minX = x
                if x > maxX:
                    maxX = x
                if y < minY:
                    minY = y
                if y > maxY:
                    maxY = y
    if hits < 8 or (maxX - minX) < 12 or (maxY - minY) < 12:
        return None
    return computeAvatarSignature(capture, minX, minY, maxX + 1, maxY + 1)


def extractRowAvatarSignature(capture, itemRect, listRect=None, direction="other"):
    """从 UIA 消息行截图中提取头像特征，用于区分群聊中不同发送者。"""
    if capture is None or itemRect is None:
        return None
    scale = capture.scale
    left = itemRect.left - capture.left
    top = itemRect.top - capture.top
    right = itemRect.right - capture.left
    bottom = itemRect.bottom - capture.top
    if listRect is not None:
        left = max(left, listRect.left - capture.left)
        top = max(top, listRect.top - capture.top)
        right = min(right, listRect.right - capture.left)
        bottom = min(bottom, listRect.bottom - capture.top)
    left, top = max(0, left), max(0, top)
    right, bottom = min(capture.width, right), min(capture.height, bottom)
    if right - left < int(160 * scale) or bottom - top < int(20 * scale):
        return None

    bgX = min(right - 1, left + max(2, int(5 * scale)))
    bgB, bgG, bgR = [], [], []
    stepBg = max(1, (bottom - top) // 8)
    for y in range(top + 2, bottom - 2, stepBg):
        b, g, r = capture.pixel(bgX, y)
        bgB.append(b)
        bgG.append(g)
        bgR.append(r)
    if not bgB:
        return None
    bgColor = (_median(bgB), _median(bgG), _median(bgR))

    rawTop = itemRect.top - capture.top
    yStart = max(top + 1, rawTop + int(6 * scale))
    yEnd = min(bottom - 1, rawTop + int(60 * scale))
    if yEnd - yStart < int(16 * scale):
        yStart, yEnd = top + 1, bottom - 1
    inMin, inMax = int(14 * scale), int(72 * scale)
    if direction == "self":
        laneX1, laneX2 = right - inMax, right - inMin
    else:
        laneX1, laneX2 = left + inMin, left + inMax
    return extractLaneAvatarSignature(capture, laneX1, laneX2, yStart, yEnd, bgColor=bgColor)


class SenderTracker:
    """基于头像视觉聚类 + 预览昵称绑定，为群聊中的不同发送者分配稳定 senderKey 与可读昵称。"""

    def __init__(self, threshold=14.0, maxPerChat=60):
        self.threshold = float(threshold)
        self.maxPerChat = int(maxPerChat)
        self._clusters = {}  # conversation -> list of dict(id, sig, name)
        self._nextId = {}

    def resolve(self, conversation, signature, hintName=""):
        hint = (hintName or "").strip()
        if signature is None:
            return (f"name:{hint}" if hint else ""), hint
        clusters = self._clusters.setdefault(conversation, [])
        bestCluster = None
        bestDist = self.threshold + 1.0
        for cluster in clusters:
            dist = avatarDistance(signature, cluster["sig"])
            if dist <= self.threshold and dist < bestDist:
                bestDist = dist
                bestCluster = cluster
        if bestCluster is not None:
            if hint:
                bestCluster["name"] = hint
            return bestCluster["id"], bestCluster["name"]

        idx = self._nextId.get(conversation, 0) + 1
        self._nextId[conversation] = idx
        senderId = f"avatar:{idx}"
        entry = {"id": senderId, "sig": signature, "name": hint}
        clusters.append(entry)
        if len(clusters) > self.maxPerChat:
            clusters.pop(0)
        return senderId, hint

    def bindName(self, conversation, senderId, name):
        cleaned = (name or "").strip()
        if not cleaned or not senderId:
            return
        for cluster in self._clusters.get(conversation, ()):
            if cluster["id"] == senderId:
                cluster["name"] = cleaned
                return


def _pngChunk(chunkType, data):
    return struct.pack(">I", len(data)) + chunkType + data + struct.pack(">I", zlib.crc32(chunkType + data) & 0xFFFFFFFF)


def encodeRgbPng(width, height, rgbRows):
    """用标准库把 RGB 行数据编码为 PNG 字节串。"""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rgbRows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _pngChunk(b"IHDR", ihdr)
        + _pngChunk(b"IDAT", zlib.compress(raw, 6))
        + _pngChunk(b"IEND", b"")
    )


def cropMessagePng(capture, itemRect, listRect=None, direction="other", maxSide=768):
    """从窗口截图中裁剪消息行内的图片/表情包区域，返回 (dataUrl, (宽, 高)) 或 (None, (0, 0))。"""
    if capture is None or itemRect is None:
        return None, (0, 0)
    scale = capture.scale
    left = itemRect.left - capture.left
    top = itemRect.top - capture.top
    right = itemRect.right - capture.left
    bottom = itemRect.bottom - capture.top
    if listRect is not None:
        left = max(left, listRect.left - capture.left)
        top = max(top, listRect.top - capture.top)
        right = min(right, listRect.right - capture.left)
        bottom = min(bottom, listRect.bottom - capture.top)
    left, top = max(0, left), max(0, top)
    right, bottom = min(capture.width, right), min(capture.height, bottom)
    if right - left < int(40 * scale) or bottom - top < int(24 * scale):
        return None, (0, 0)

    # 先按最左侧纯背景条估背景色，再用紧包围盒裁掉头像和右侧大块空白
    bgX = min(right - 1, left + max(2, int(5 * scale)))
    bgB, bgG, bgR = [], [], []
    stepBg = max(1, (bottom - top) // 8)
    for y in range(top + 2, bottom - 2, stepBg):
        b, g, r = capture.pixel(bgX, y)
        bgB.append(b)
        bgG.append(g)
        bgR.append(r)
    refB, refG, refR = (_median(bgB), _median(bgG), _median(bgR)) if bgB else (245, 245, 245)

    avatarPad = int(68 * scale)
    edgePad = int(16 * scale)
    if direction == "self":
        searchX1, searchX2 = left + edgePad, max(left + edgePad + 1, right - avatarPad)
    else:
        searchX1, searchX2 = min(right - edgePad - 1, left + avatarPad), right - edgePad
    if searchX2 - searchX1 < 16:
        searchX1, searchX2 = left, right

    step = max(2, int(3 * scale))
    minX, minY, maxX, maxY = searchX2, bottom, searchX1, top
    for y in range(top + 1, bottom - 1, step):
        rowBase = y * capture.width * 4
        for x in range(searchX1, searchX2, step):
            off = rowBase + x * 4
            if abs(capture.pixels[off] - refB) + abs(capture.pixels[off + 1] - refG) + abs(capture.pixels[off + 2] - refR) > 18:
                if x < minX:
                    minX = x
                if x > maxX:
                    maxX = x
                if y < minY:
                    minY = y
                if y > maxY:
                    maxY = y

    pad = max(4, int(6 * scale))
    if maxX - minX >= 16 and maxY - minY >= 16:
        x1 = max(searchX1, minX - pad)
        y1 = max(top, minY - pad)
        x2 = min(searchX2, maxX + pad)
        y2 = min(bottom, maxY + pad)
    else:
        x1 = searchX1
        y1 = top
        x2 = min(searchX2, searchX1 + int(520 * scale)) if direction != "self" else searchX2
        y2 = bottom

    cropW, cropH = x2 - x1, y2 - y1
    if cropW < 12 or cropH < 12:
        return None, (0, 0)

    stride = 1
    while max(cropW // stride, cropH // stride) > maxSide:
        stride += 1

    outW = (cropW + stride - 1) // stride
    outH = (cropH + stride - 1) // stride
    pixels = capture.pixels
    winW = capture.width
    rgbRows = []
    for y in range(y1, y2, stride):
        rowStart = (y * winW + x1) * 4
        rowEnd = (y * winW + x2) * 4
        rowBgra = pixels[rowStart:rowEnd]
        step4 = 4 * stride
        rgb = bytearray(outW * 3)
        rgb[0::3] = rowBgra[2::step4]
        rgb[1::3] = rowBgra[1::step4]
        rgb[2::3] = rowBgra[0::step4]
        rgbRows.append(bytes(rgb))

    pngBytes = encodeRgbPng(outW, outH, rgbRows)
    return "data:image/png;base64," + base64.b64encode(pngBytes).decode("ascii"), (outW, outH)


def describeRoot(handle, root):
    """返回主窗口状态和浅层控件摘要，用于排查找不到 session_list 的原因。"""
    rect = win.RECT()
    user32.GetWindowRect(handle, ct.byref(rect))
    info = [
        f"主窗口 hwnd={handle:#x} class={root.ClassName!r} visible={bool(user32.IsWindowVisible(handle))} "
        f"iconic={bool(user32.IsIconic(handle))} rect=({rect.left},{rect.top},{rect.right},{rect.bottom})"
    ]
    count, samples = 0, []

    def walk(control, depth):
        nonlocal count
        if count >= 400 or depth > 18:
            return
        count += 1
        aid = control.AutomationId or ""
        cls = control.ClassName or ""
        if depth <= 4 or aid or cls in ("mmui::MainTabBar", "mmui::ChatSessionList", "mmui::XTableView"):
            if len(samples) < 25:
                samples.append(f"d={depth} {control.ControlTypeName} class={cls!r} aid={aid!r}")
        try:
            children = control.GetChildren()
        except Exception:
            return
        for child in children:
            walk(child, depth + 1)

    walk(root, 0)
    info.append(f"遍历节点数：{count}（上限 400）")
    info.extend("  " + line for line in samples)
    return "\n".join(info)


def findControl(parent, seconds=1.0, depth=25, **properties):
    if parent is None:
        return None
    control = parent.Control(searchDepth=depth, **properties)
    return control if control.Exists(seconds, 0.1) else None


def treeExposed(root, seconds=2.0):
    return findControl(root, seconds, AutomationId="session_list") is not None


def probe():
    print(f"Win32 GetLastInputInfo 通过，当前空闲 {lastInput()[0]:.1f} 秒。")
    print(f"UIA 桌面根控件可访问（{uia.GetRootControl().ControlTypeName}）。")
    print(f"系统屏幕阅读器标志：{'已开启' if screenReaderOn() else '未开启'}")
    windows = wechatWindows()
    for path in sorted({path for _, _, path in windows}):
        release = fileVersion(path)
        version = ".".join(map(str, release)) if release else "未知版本"
        architecture = {3: "3.x 旧版", 4: "4.x NT"}.get((release or (0,))[0], "未知架构")
        print(f"微信进程 {version}（{architecture}），{path}")
    print(f"微信顶层窗口 {len(windows)} 个，独立聊天窗口 {len(chatWindows())} 个。")
    found = mainWindow(restore=True)
    if found is None:
        if hasUnexposedMainWindow():
            print("找到微信 4.x 主窗口，但它启动时未开启无障碍树，控件不可读。")
        else:
            print("未找到唯一的微信 4.x 主窗口（mmui::MainWindow）。请确认微信已登录。")
        return False
    if not treeExposed(found[1]):
        print("找到主窗口，但微信没有暴露控件树（读不到会话列表）。")
        return False
    print("找到微信主窗口，会话列表可读。")
    return True
