"""在 Windows Server 上激活微信 4.x 无障碍树（注册 UIA 监听 + WM_GETOBJECT + 必要时带监听重启微信）。"""

import ctypes as ct
import os
import subprocess
import sys
import time
from ctypes import wintypes as win

import comtypes
import comtypes.client
import uiautomation as uia

from wechat import enableScreenReader, mainWindow, screenReaderOn, treeExposed, uiaWindows, user32

WM_GETOBJECT = 0x003D
UIA_ROOT_OBJECT_ID = -25
OBJID_CLIENT = -4
SMTO_ABORTIFHUNG = 0x0002

uiaCore = ct.WinDLL("UIAutomationCore")
uiaCore.UiaClientsAreListening.restype = ct.c_int
user32.SendMessageTimeoutW.argtypes = (
    win.HWND, win.UINT, win.WPARAM, win.LPARAM, win.UINT, win.UINT, ct.POINTER(ct.c_size_t)
)
user32.SendMessageTimeoutW.restype = win.LPARAM


def startUiaListener():
    """注册一个轻量 UIA 焦点事件监听，让系统的 UiaClientsAreListening() 保持为 1。"""
    iuia = uia.uiautomation._AutomationClient.instance().IUIAutomation
    mod = comtypes.client.GetModule("UIAutomationCore.dll")

    class DummyFocusHandler(comtypes.COMObject):
        _com_interfaces_ = [mod.IUIAutomationFocusChangedEventHandler]

        def HandleFocusChangedEvent(self, sender):
            return 0

    handler = DummyFocusHandler()
    iuia.AddFocusChangedEventHandler(None, handler)
    return iuia, handler


def pokeWindows():
    """向所有微信 Qt 窗口发送 WM_GETOBJECT，并打印每个窗口当前的 UIA 类名与子节点数。"""
    for handle, control, title in uiaWindows():
        res = ct.c_size_t(0)
        for objId in (UIA_ROOT_OBJECT_ID, OBJID_CLIENT):
            user32.SendMessageTimeoutW(handle, WM_GETOBJECT, 0, objId, SMTO_ABORTIFHUNG, 1000, ct.byref(res))
        refreshed = uia.ControlFromHandle(handle)
        cls = refreshed.ClassName if refreshed else None
        try:
            childCount = len(refreshed.GetChildren()) if refreshed else 0
        except Exception:
            childCount = -1
        print(f"  hwnd={handle:#x} title={title!r} uiaClass={cls!r} children={childCount}")


def checkReady():
    found = mainWindow(restore=True)
    if found and treeExposed(found[1], seconds=2.0):
        print("成功！微信已暴露 mmui::MainWindow 且 session_list 可读！")
        return True
    return False


def main():
    print(f"初始状态：SPI_GETSCREENREADER={screenReaderOn()}，UiaClientsAreListening={uiaCore.UiaClientsAreListening()}")
    enableScreenReader()
    iuia, handler = startUiaListener()
    try:
        print(f"开启后：SPI_GETSCREENREADER={screenReaderOn()}，UiaClientsAreListening={uiaCore.UiaClientsAreListening()}")
        print("1) 尝试向当前微信窗口热激活（WM_GETOBJECT）：")
        pokeWindows()
        time.sleep(1.0)
        if checkReady():
            return 0

        # 找到微信可执行文件路径，准备在 UIA 监听器运行状态下重启微信
        exePaths = [
            r"C:\Program Files\Tencent\Weixin\Weixin.exe",
            r"C:\Program Files (x86)\Tencent\Weixin\Weixin.exe",
            r"D:\Weixin\Weixin.exe",
        ]
        wxExe = next((p for p in exePaths if os.path.exists(p)), None)
        if not wxExe:
            print("未找到 Weixin.exe 路径，请手动退出并重开微信（保持本窗口开着）。")
        else:
            print(f"\n2) 热激活未生效，正在保持 UIA 监听的同时重启微信（{wxExe}）...")
            subprocess.run(["taskkill", "/f", "/im", "Weixin.exe"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(2.0)
            env = os.environ.copy()
            env["QT_ACCESSIBILITY"] = "1"
            subprocess.Popen([wxExe], env=env)
            print("微信已重新启动！请在微信窗口里完成登录，本脚本将持续检测 90 秒...")

        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            time.sleep(3.0)
            for handle, _, _ in uiaWindows():
                res = ct.c_size_t(0)
                user32.SendMessageTimeoutW(handle, WM_GETOBJECT, 0, UIA_ROOT_OBJECT_ID, SMTO_ABORTIFHUNG, 500, ct.byref(res))
                user32.SendMessageTimeoutW(handle, WM_GETOBJECT, 0, OBJID_CLIENT, SMTO_ABORTIFHUNG, 500, ct.byref(res))
            if checkReady():
                return 0
        print("90 秒内仍未检测到 mmui::MainWindow。当前微信窗口：")
        pokeWindows()
        return 1
    finally:
        try:
            iuia.RemoveFocusChangedEventHandler(handler)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
