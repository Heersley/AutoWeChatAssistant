import argparse
import json
import math
import sys
from pathlib import Path


configPath = Path(__file__).with_name("config.json")


def readConfig(path=None):
    targetPath = Path(path) if path else configPath
    if not targetPath.exists():
        raise FileNotFoundError(
            "未找到 config.json。请先复制 config.example.json 为 config.json，并填写 API Key 与会话配置。"
        )
    with targetPath.open(encoding="utf-8-sig") as file:
        config = json.load(file)
    if not isinstance(config, dict):
        raise ValueError("config.json 需要一个 JSON 对象。")

    prompt = config.get("systemPrompt")
    if isinstance(prompt, list):
        if any(not isinstance(line, str) for line in prompt):
            raise ValueError("systemPrompt 数组中的每一项都必须是字符串。")
        config["systemPrompt"] = "\n".join(prompt)
    for name in ("deepseekApiKey", "deepseekModel", "nickname", "systemPrompt"):
        if not isinstance(config.get(name), str):
            raise ValueError(f"{name} 必须是字符串。")
        config[name] = config[name].strip()
    if not config["deepseekModel"] or not config["systemPrompt"]:
        raise ValueError("deepseekModel 和 systemPrompt 不能为空。")
    baseUrl = config.get("deepseekBaseUrl", "https://api.deepseek.com")
    if not isinstance(baseUrl, str) or not baseUrl.strip():
        raise ValueError("deepseekBaseUrl 必须是非空字符串。")
    config["deepseekBaseUrl"] = baseUrl.strip().rstrip("/")
    disableThinking = config.get("disableThinking", "auto")
    if disableThinking != "auto" and not isinstance(disableThinking, bool):
        raise ValueError('disableThinking 必须是 true、false 或 "auto"。')
    config["disableThinking"] = disableThinking
    visionModel = config.get("visionModel", "")
    if not isinstance(visionModel, str):
        raise ValueError("visionModel 必须是字符串。")
    config["visionModel"] = visionModel.strip()
    visionDisableThinking = config.get("visionDisableThinking", disableThinking)
    if visionDisableThinking != "auto" and not isinstance(visionDisableThinking, bool):
        raise ValueError('visionDisableThinking 必须是 true、false 或 "auto"。')
    config["visionDisableThinking"] = visionDisableThinking

    for name in ("privateChats", "groupChats", "whitelist", "blacklist"):
        entries = config.get(name)
        if not isinstance(entries, list) or any(not isinstance(entry, str) or not entry for entry in entries):
            raise ValueError(f"{name} 必须是会话名称数组。")
    alwaysReply = config.get("alwaysReplyGroups", [])
    if not isinstance(alwaysReply, list) or any(not isinstance(entry, str) or not entry for entry in alwaysReply):
        raise ValueError("alwaysReplyGroups 必须是群聊显示名数组。")
    config["alwaysReplyGroups"] = alwaysReply
    for name in ("whitelistEnabled", "blacklistEnabled"):
        if not isinstance(config.get(name), bool):
            raise ValueError(f"{name} 必须是 true 或 false。")
    for name, default in (
        ("onlyWhenPcIdle", False),
        ("replyExistingUnread", True),
        ("enableVision", True),
        ("enableVisualSummary", False),
    ):
        value = config.get(name, default)
        if not isinstance(value, bool):
            raise ValueError(f"{name} 必须是 true 或 false。")
        config[name] = value
    if config["nickname"].startswith(("@", "＠")) or config["nickname"] == "所有人":
        raise ValueError("nickname 必须是个人群昵称，开头不带 @。")
    groupNicknames = config.get("groupNicknames", {})
    if not isinstance(groupNicknames, dict):
        raise ValueError("groupNicknames 必须是群聊显示名到群昵称的 JSON 对象。")
    for group, nickname in groupNicknames.items():
        if not group.strip() or not isinstance(nickname, str) or not nickname.strip():
            raise ValueError("groupNicknames 的群聊显示名和群昵称必须是非空字符串。")
        nickname = nickname.strip()
        if nickname.startswith(("@", "＠")) or nickname == "所有人":
            raise ValueError("groupNicknames 只能填写个人群昵称，开头不带 @。")
        groupNicknames[group] = nickname
    config["groupNicknames"] = groupNicknames
    if set(config["privateChats"]) & set(config["groupChats"]):
        raise ValueError("同一会话名只能出现在 privateChats 或 groupChats 中。")

    bounds = {
        "idleSeconds": (1, 86400), "bufferSeconds": (0.1, 60), "pollSeconds": (0.05, 2),
        "minSendDelay": (1.5, 3), "maxSendDelay": (1.5, 3), "requestTimeout": (1, 120),
    }
    for name, (minimum, maximum) in bounds.items():
        value = config.get(name)
        if type(value) not in (float, int) or not minimum <= value <= maximum or not math.isfinite(value):
            raise ValueError(f"{name} 的取值范围是 {minimum} 至 {maximum}。")
    if config["minSendDelay"] > config["maxSendDelay"]:
        raise ValueError("minSendDelay 不能比 maxSendDelay 大。")
    for name, maximum in (("contextLimit", 200), ("maxRepliesPerIdle", 1000)):
        if type(config.get(name)) is not int or not 1 <= config[name] <= maximum:
            raise ValueError(f"{name} 必须是 1 至 {maximum} 的整数。")
    syncSeconds = config.get("profileSyncSeconds", 0)
    if type(syncSeconds) not in (float, int) or not 0 <= syncSeconds <= 86400 or not math.isfinite(syncSeconds):
        raise ValueError("profileSyncSeconds 的取值范围是 0 至 86400。")
    config["profileSyncSeconds"] = syncSeconds
    syncBranch = config.get("profileSyncBranch", "main")
    if not isinstance(syncBranch, str) or not syncBranch.strip():
        raise ValueError("profileSyncBranch 必须是非空字符串。")
    config["profileSyncBranch"] = syncBranch.strip()
    scrollPages = config.get("sessionScrollPages", 0)
    if type(scrollPages) is not int or not 0 <= scrollPages <= 10:
        raise ValueError("sessionScrollPages 必须是 0 至 10 的整数。")
    config["sessionScrollPages"] = scrollPages
    scrollInterval = config.get("sessionScrollInterval", 30)
    if type(scrollInterval) not in (float, int) or not 1 <= scrollInterval <= 300 or not math.isfinite(scrollInterval):
        raise ValueError("sessionScrollInterval 的取值范围是 1 至 300。")
    config["sessionScrollInterval"] = scrollInterval
    phoneWatch = config.get("phoneWatchSeconds", 120)
    if type(phoneWatch) not in (float, int) or not 10 <= phoneWatch <= 3600 or not math.isfinite(phoneWatch):
        raise ValueError("phoneWatchSeconds 的取值范围是 10 至 3600。")
    config["phoneWatchSeconds"] = phoneWatch
    return config


def detectBackendMode(forceVisual=False):
    """返回 'uia'、'visual' 或 None。UIA 不可用时自动回退到免 UIA 视觉模式。"""
    from wechat import (
        enableScreenReader,
        ensureWindowSize,
        findWechatMainHandle,
        mainWindow,
        pokeWechatUia,
        screenReaderOn,
        treeExposed,
    )

    if not forceVisual:
        if not screenReaderOn():
            enableScreenReader()
        found = mainWindow(restore=True)
        if found is None:
            pokeWechatUia()
            found = mainWindow(restore=True)
        if found is not None and treeExposed(found[1], seconds=1.5):
            return "uia"

    handle = findWechatMainHandle(restore=True)
    if handle is None:
        print("没找到微信 4.x 主窗口。请先打开并登录微信。")
        return None
    ensureWindowSize(handle)
    if forceVisual:
        print("已按参数启用【免 UIA 视觉模式】。")
    else:
        print("当前环境未暴露微信 UIA 控件树，自动切换为【免 UIA 视觉模式】（红点检测 + 本地 OCR + 多模态回复）。")
    return "visual"


def prepareWechat():
    """兼容 test_wechat.py：确认微信主窗口存在且暴露了 UIA 控件树。"""
    from wechat import describeRoot, enableScreenReader, hasUnexposedMainWindow, mainWindow, screenReaderOn, treeExposed

    if not screenReaderOn():
        enableScreenReader()
        print("已开启系统“屏幕阅读器”标志（注销或重启电脑后失效，到时本程序会自动重开）。")
    found = mainWindow(restore=True)
    if found is None:
        if hasUnexposedMainWindow():
            print("找到微信 4.x 主窗口，但它未暴露 UIA 控件树（可直接使用 main.py 自动进入视觉模式，或运行 test_wechat.py visual）。")
        else:
            print("没找到微信 4.x 主窗口。请先打开并登录微信。")
        return False
    if treeExposed(found[1]):
        return True
    print("找到微信主窗口，但读不到会话列表（session_list）：")
    print(describeRoot(*found))
    return False


def main():
    parser = argparse.ArgumentParser(description="微信 4.x Windows 自动回复（UIA / 视觉双模式）")
    parser.add_argument("--probe", action="store_true", help="只检查微信窗口和控件树，不读取聊天内容")
    parser.add_argument("--visual", action="store_true", help="强制使用免 UIA 纯视觉模式")
    args = parser.parse_args()
    if sys.platform != "win32":
        print("此工具需要在 Windows 桌面会话中运行。", file=sys.stderr)
        return 1

    from wechat import lastInput, pcWechatStatus, probe

    if args.probe:
        probe()
        return 0

    config = readConfig()
    mode = detectBackendMode(forceVisual=args.visual)
    if mode is None:
        return 2

    from core import chatFilter, run

    if config["whitelistEnabled"] and not any(map(chatFilter(config), config["whitelist"])):
        print("接管暂停，配置中没有启用的会话。")
        return 0

    if mode == "uia":
        from uia_adapter import WeChatAdapter
        backend = WeChatAdapter(config)
    else:
        from visual_adapter import VisualWeChatAdapter
        backend = VisualWeChatAdapter(config)

    run(config, backend, lastInput, pcWechatStatus)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已停止微信自动回复。")
    except (OSError, ValueError) as error:
        print(f"启动失败：{error}", file=sys.stderr)
        sys.exit(1)
