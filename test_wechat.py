"""分步验证微信适配器和 DeepSeek 接口，不进入空闲接管循环。

    python test_wechat.py sessions                      # 列出会话列表解析结果（未读数、类型推断）
    python test_wechat.py read 文件传输助手              # 打开会话，打印最后几条消息及收发方向
    python test_wechat.py inspect 示例群聊              # 详细诊断收发方向识别（头像/气泡像素与 UIA 属性）
    python test_wechat.py send 文件传输助手 测试一下      # 打开会话并发送一条消息
    python test_wechat.py silent 文件传输助手 测试静默    # 测试全程不弹窗、不抢焦点的静默收发能力
    python test_wechat.py vision 示例群聊               # 裁剪该会话最近一张图片/表情包，测试多模态看图回复（不发送到微信）
    python test_wechat.py visual                        # 免 UIA 视觉模式诊断（窗口布局、红点检测、左右头像识别）
    python test_wechat.py models                        # 列出当前配置的 API 网关支持的可用模型列表
    python test_wechat.py api                           # 用 config.json 调一次大模型接口并打印用量
    python test_wechat.py gateway                       # 仅用合成色块和固定文字测试三条接口路径
"""

import argparse
import sys

from main import prepareWechat, readConfig


def always():
    return True


def adapter(config):
    from uia_adapter import WeChatAdapter
    return WeChatAdapter(config)


def cmdSessions(config):
    wechat = adapter(config)
    sessions = wechat.sessions()
    if sessions is None:
        print("读不到会话列表。")
        return 1
    for session in sessions:
        kind = wechat.guessKind(session)
        allowed = wechat.allows(session.name) and wechat.allows(session.name, kind)
        mode = "免@直回" if session.name in wechat.alwaysReplyGroups else ("在接管范围内" if allowed else "不接管")
        print(f"- {session.name} | 未读 {session.unread} | 推断 {kind} | @我 {session.mention} | "
              f"{mode} | 预览 {session.preview.splitlines()[:1]}")
    return 0


def openPage(wechat, name):
    sessions = wechat.sessions() or []
    session = next((entry for entry in sessions if entry.name == name), None)
    if session is None:
        print(f"会话列表当前显示的项里没有「{name}」，只能尝试已打开的窗口。")
    report = []
    page = wechat.openChat(name, session, always, report=report)
    if report:
        print("打开过程：" + " -> ".join(report))
    if page is None:
        print("没能打开这个会话。")
        return None
    where = "独立窗口" if page.windowControl.ClassName == "mmui::ChatSingleWindow" else "主窗口右侧"
    print(f"已打开：{where}，标题 {page.title()!r}，群聊 {page.isGroup()}，本程序打开的窗口 {page.ownsWindow}")
    return page


def cmdRead(config, name):
    wechat = adapter(config)
    page = openPage(wechat, name)
    if page is None:
        return 1
    try:
        ok, rows = page.messageItemsWithDirection()
        print(f"截图方向识别：{'可用' if ok else '不可用'}，消息列表可见 {len(rows)} 项，最后 6 项：")
        labels = {"self": "我发", "other": "对方", "unknown": "未知"}
        for item, direction, stats, itemTs in rows[-6:]:
            text = (item.Name or "").replace("\n", "\\n")
            tsText = itemTs.strftime("%H:%M") if hasattr(itemTs, "strftime") else (str(itemTs) if itemTs else "-")
            print(f"  [{labels.get(direction, direction)} | {tsText}] {item.ClassName}: {text[:50]}  {stats}")
    finally:
        page.finish()
    return 0


def cmdInspect(config, name):
    import uiautomation as uia

    wechat = adapter(config)
    page = openPage(wechat, name)
    if page is None:
        return 1
    try:
        ok, rows = page.messageItemsWithDirection()
        print(f"截图方向识别：{'可用' if ok else '不可用'}，共 {len(rows)} 项，详细检查最后 8 项：")
        rawWalker = uia.uiautomation._AutomationClient.instance().IUIAutomation.RawViewWalker
        for item, direction, stats, itemTs in rows[-8:]:
            text = (item.Name or "").replace("\n", "\\n")
            rect = item.BoundingRectangle
            tsText = itemTs.strftime("%H:%M") if hasattr(itemTs, "strftime") else (str(itemTs) if itemTs else "-")
            meta = []
            try:
                vp = item.GetPattern(uia.PatternId.ValuePattern)
                if vp and vp.Value:
                    meta.append(f"Val={vp.Value[:25]!r}")
            except Exception:
                pass
            try:
                leg = item.GetPattern(uia.PatternId.LegacyIAccessiblePattern)
                if leg:
                    for field in ("Description", "Value", "Help"):
                        val = getattr(leg, field, "")
                        if val:
                            meta.append(f"Leg.{field}={val[:25]!r}")
            except Exception:
                pass
            for attr in ("HelpText", "ItemStatus", "AriaProperties"):
                try:
                    val = getattr(item, attr, None)
                    if val:
                        meta.append(f"{attr}={val[:25]!r}")
                except Exception:
                    pass
            try:
                rawChild = rawWalker.GetFirstChildElement(item.Element)
                if rawChild:
                    meta.append("hasRawChild=True")
            except Exception:
                pass
            print(
                f"  dir={direction:<7} ts={tsText:<5} {item.ClassName} rect=({rect.left},{rect.top},{rect.right},{rect.bottom}) "
                f"stats={stats} text={text[:25]!r} {' '.join(meta)}"
            )
    finally:
        page.finish()
    return 0


def cmdSend(config, name, text):
    wechat = adapter(config)
    page = openPage(wechat, name)
    if page is None:
        return 1
    try:
        sent, reason = wechat.typeAndSend(page, text, always)
        print(("成功：" if sent else "失败：") + reason)
        return 0 if sent else 1
    finally:
        page.finish()


def cmdSilent(config, name, text):
    import time
    import uiautomation as uia
    from wechat import findControl, getForegroundWindow, postClick, suppressActivation, windowTitle

    wechat = adapter(config)
    beforeFg = getForegroundWindow()
    print(f"测试前前台窗口：hwnd={beforeFg:#x} title={windowTitle(beforeFg)!r}")

    sessions = wechat.sessions() or []
    session = next((entry for entry in sessions if entry.name == name), None)
    if session is None:
        print(f"会话列表当前视野里没有「{name}」，请先把微信左侧会话列表滚回顶部。")
        return 1

    mainHandle, _ = wechat.mainRoot()
    center = wechat._centerOf(session.control)
    if not mainHandle or not center:
        print("无法获取主窗口句柄或会话行坐标。")
        return 1

    other = next((s for s in sessions if s.name != name and s.name in ("微信支付", "公众号", "文件传输助手")), None)
    with suppressActivation(mainHandle, keepBehind=beforeFg) as (styled, locked):
        print(f"静默保护开启：SWP_FRAMECHANGED+noAct={styled}, lockFg={locked}")
        if wechat.mainShows(name) is not None and other is not None:
            otherCenter = wechat._centerOf(other.control)
            if otherCenter:
                postClick(mainHandle, *otherCenter, double=False, toChild=False)
                time.sleep(0.25)
                print(f"0. 预切到「{other.name}」| 中途前台={windowTitle(getForegroundWindow())!r}")

        postClick(mainHandle, *center, double=False, toChild=False)
        page = None
        for _ in range(10):
            page = wechat.mainShows(name)
            if page is not None:
                break
            time.sleep(0.1)
        print(f"1. 主窗口单击 -> {'切换成功' if page else '未切换'} | 中途抢焦点={getForegroundWindow() != beforeFg} (前台={windowTitle(getForegroundWindow())!r})")
        if page is None:
            return 1

        edit = findControl(page.control, 1.0, AutomationId="chat_input_field")
        value = edit.GetPattern(uia.PatternId.ValuePattern) if edit else None
        if value is None or (value.Value or "").strip():
            print("2. 输入框不可用或已有草稿。")
            return 1
        value.SetValue(text, waitTime=0)
        time.sleep(0.25)
        print(f"2. SetValue -> {'成功' if (value.Value or '').strip() else '失败'} | 中途抢焦点={getForegroundWindow() != beforeFg} (前台={windowTitle(getForegroundWindow())!r})")

        button = findControl(page.control, 1.0, ClassName="mmui::XOutlineButton", Name="发送")
        btnCenter = wechat._centerOf(button) if button else None
        sent = False
        if btnCenter:
            postClick(page.handle, *btnCenter, double=False, toChild=False)
            time.sleep(0.5)
            sent = not (value.Value or "").strip()
        print(f"3. 发送按钮 PostMessage -> {'已发送' if sent else '未发送'} | 中途抢焦点={getForegroundWindow() != beforeFg} (前台={windowTitle(getForegroundWindow())!r})")
        if not sent:
            value.SetValue("", waitTime=0)

    time.sleep(0.1)
    endFg = getForegroundWindow()
    print(f"4. 结束后前台窗口：{windowTitle(endFg)!r} | 最终仍保持原窗口={endFg == beforeFg}")
    return 0 if sent else 1


def cmdVision(config, name):
    import asyncio
    from core import getApiKey
    from openai import AsyncOpenAI
    from uia_adapter import visualLabel
    from wechat import cropMessagePng

    key = getApiKey(config)
    if not key:
        print("没有 DeepSeek API Key。")
        return 1
    wechat = adapter(config)
    page = openPage(wechat, name)
    if page is None:
        return 1
    try:
        ok, rows = page.messageItemsWithDirection()
        if not ok or page.lastCapture is None:
            print("截图失败，无法裁剪图片/表情包。")
            return 1
        target = None
        for item, direction, _, _ in reversed(rows):
            label = visualLabel(item)
            if label:
                target = (item, direction, label)
                break
        if target is None:
            print("该会话当前可见消息里没有找到图片或表情包。")
            return 1
        item, direction, label = target
        dataUrl, size = cropMessagePng(page.lastCapture, item.BoundingRectangle, page.lastListRect, direction)
        if not dataUrl:
            print("找到图片/表情包，但裁剪区域太小（可能滚出视口）。")
            return 1
        print(f"已裁剪最近一条{label}（方向={direction}，尺寸={size[0]}x{size[1]}，Base64 长度={len(dataUrl)}），正在调用 DeepSeek 识图……")
    finally:
        page.finish()

    async def ask():
        from core import apiExtraBody, getBaseUrl
        async with AsyncOpenAI(api_key=key, base_url=getBaseUrl(config),
                               timeout=config["requestTimeout"], max_retries=0) as client:
            kwargs = {
                "model": config["deepseekModel"],
                "messages": [
                    {"role": "system", "content": config["systemPrompt"]},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": label},
                            {"type": "image_url", "image_url": {"url": dataUrl}},
                        ],
                    },
                ],
            }
            extra = apiExtraBody(config)
            if extra:
                kwargs["extra_body"] = extra
            response = await client.chat.completions.create(**kwargs)
            return response.choices[0].message.content

    try:
        print("助手看图回复：", asyncio.run(ask()))
        return 0
    except Exception as error:
        print(f"多模态接口调用失败：{type(error).__name__}: {error}")
        return 1


def cmdVisual(config):
    from visual_adapter import VisualWeChatAdapter, findUnreadRows, scanMessageAvatars

    adapter = VisualWeChatAdapter(config)
    handle, capture, layout = adapter._captureAndLayout()
    if not handle:
        print("没找到微信 4.x 主窗口。请先登录微信。")
        return 1
    if capture is None or layout is None:
        print(f"找到微信主窗口 hwnd={handle:#x}，但截图失败（请确认微信未最小化）。")
        return 1
    scale = layout.scale
    print(
        f"截图成功：source={capture.source} {capture.width}x{capture.height} scale={scale:g} "
        f"| sessionLeft={layout.sessionLeft} sessionTop={layout.sessionTop} splitterX={layout.splitterX} "
        f"rowH={layout.rowH} badgeX=({layout.badgeX1},{layout.badgeX2}) "
        f"| msgTopY={layout.msgTopY} inputTopY={layout.inputTopY} "
        f"| inputClick=({layout.splitterX + int(120 * scale)},{layout.inputTopY + int(34 * scale)})"
    )
    parkY = adapter._ensureParkY(capture, layout)
    print(f"停靠会话 Y={parkY}（0 表示前 5 行未找到文件传输助手）")
    rows = findUnreadRows(capture, layout)
    print(f"检测到红色未读角标：{len(rows)} 个")
    for idx, row in enumerate(rows, 1):
        meta = adapter._identifyRow(capture, layout, row)
        decision = "未识别"
        if meta:
            name, kind, mention = meta["name"], meta["kind"], meta["mention"]
            if not meta.get("unread", True):
                decision = "跳过(头像偏红非真实未读)"
            elif not adapter.allows(name) or not adapter.allows(name, kind):
                decision = "跳过(不在接管范围)"
            elif kind == "group" and name not in adapter.alwaysReplyGroups and not mention:
                decision = "跳过(群聊未@我)"
            elif kind == "group" and name not in adapter.alwaysReplyGroups and ("@所有人" in meta.get("preview", "") or "＠所有人" in meta.get("preview", "")):
                decision = "跳过(群聊@所有人)"
            else:
                decision = "会接管回复"
        print(f"  #{idx} y={row.rowCenterY} redMention={row.hasRedMention} -> {meta} | {decision}")
    avatars = scanMessageAvatars(capture, layout)
    print(f"当前右侧聊天区检测到消息头像：{len(avatars)} 个 -> {[(s, a, b) for a, b, s in avatars[-6:]]}")
    return 0


def cmdModels(config):
    from core import getApiKey, getBaseUrl
    from openai import OpenAI

    key = getApiKey(config)
    if not key:
        print("没有 API Key（config.json 的 deepseekApiKey 或环境变量 DEEPSEEK_API_KEY）。")
        return 1
    baseUrl = getBaseUrl(config)
    print(f"正在查询可用模型列表：{baseUrl}/models")
    try:
        client = OpenAI(api_key=key, base_url=baseUrl, timeout=config["requestTimeout"], max_retries=0)
        models = client.models.list()
        ids = sorted({m.id for m in models.data if getattr(m, "id", None)})
        print(f"共获取 {len(ids)} 个模型：")
        for mid in ids:
            print(f"  - {mid}")
        return 0
    except Exception as error:
        print(f"查询模型列表失败：{type(error).__name__}: {error}")
        return 1


def cmdGateway(config):
    """不连接微信，不读取聊天记录、联系人或人设。"""
    import base64
    import time
    from core import apiExtraBody, formatApiError
    from visual_adapter import VisualWeChatAdapter
    from wechat import encodeRgbPng

    backend = VisualWeChatAdapter(config)
    png = encodeRgbPng(240, 72, [b"\xfa\x51\x51" * 240] * 72)
    image = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    blocks = [
        {"type": "text", "text": "请用英文说出图片颜色，只输出一个英文单词。"},
        {"type": "image_url", "image_url": {"url": image}},
    ]
    mainModel = config["deepseekModel"]
    visionModel = config.get("visionModel") or mainModel
    failures = 0
    with backend.visionClient as client:
        for label, model, content, expected in (
            ("文字回复", mainModel, "仅输出 OK", "ok"),
            ("视觉识图", visionModel, blocks, "red"),
            ("带图回复", mainModel, blocks, "red"),
        ):
            started = time.monotonic()
            messages = [{"role": "user", "content": content}]
            try:
                if label == "视觉识图":
                    response = backend._visionRequest(messages, maxTokens=160)
                else:
                    response = client.chat.completions.create(
                        model=model, messages=messages, extra_body=apiExtraBody(config),
                    )
                answer = (response.choices[0].message.content or "").strip().lower().rstrip("。.")
                if answer != expected:
                    raise ValueError("接口返回成功，但结果为空或未通过内容校验")
                status = "通过"
            except Exception as error:
                failures += 1
                status = formatApiError(error)
            print(f"{label} {model}  {time.monotonic() - started:.1f}s  {status}", flush=True)
    return int(bool(failures))


def cmdApi(config):
    import asyncio
    from core import apiExtraBody, getApiKey, getBaseUrl
    from openai import AsyncOpenAI

    key = getApiKey(config)
    if not key:
        print("没有 API Key（config.json 的 deepseekApiKey 或环境变量 DEEPSEEK_API_KEY）。")
        return 1
    baseUrl = getBaseUrl(config)
    print(f"测试接口：{baseUrl} | 模型：{config['deepseekModel']} | extra_body={apiExtraBody(config)}")

    async def ask():
        async with AsyncOpenAI(api_key=key, base_url=baseUrl,
                               timeout=config["requestTimeout"], max_retries=0) as client:
            kwargs = {
                "model": config["deepseekModel"],
                "messages": [{"role": "system", "content": config["systemPrompt"]},
                             {"role": "user", "content": "在吗"}],
            }
            extra = apiExtraBody(config)
            if extra:
                kwargs["extra_body"] = extra
            response = await client.chat.completions.create(**kwargs)
            return response.choices[0].message.content, getattr(response, "usage", None)

    try:
        content, usage = asyncio.run(ask())
        print("模型回复：", content)
        if usage is not None:
            print("Token 用量：", usage)
        return 0
    except Exception as error:
        print(f"接口调用失败：{type(error).__name__}: {error}")
        return 1


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sessions")
    sub.add_parser("read").add_argument("name")
    sub.add_parser("inspect").add_argument("name")
    sender = sub.add_parser("send")
    sender.add_argument("name")
    sender.add_argument("text")
    silent = sub.add_parser("silent")
    silent.add_argument("name")
    silent.add_argument("text")
    sub.add_parser("vision").add_argument("name")
    sub.add_parser("visual")
    sub.add_parser("models")
    sub.add_parser("api")
    sub.add_parser("gateway")
    args = parser.parse_args()

    config = readConfig()
    if args.command == "gateway":
        return cmdGateway(config)
    if args.command == "models":
        return cmdModels(config)
    if args.command == "api":
        return cmdApi(config)
    if args.command == "visual":
        return cmdVisual(config)
    if not prepareWechat():
        return 2
    if args.command == "sessions":
        return cmdSessions(config)
    if args.command == "read":
        return cmdRead(config, args.name)
    if args.command == "inspect":
        return cmdInspect(config, args.name)
    if args.command == "silent":
        return cmdSilent(config, args.name, args.text)
    if args.command == "vision":
        return cmdVision(config, args.name)
    return cmdSend(config, args.name, args.text)


if __name__ == "__main__":
    sys.exit(main())
