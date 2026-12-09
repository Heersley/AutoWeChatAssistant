import asyncio
import os
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Hashable

from openai import APIStatusError, AsyncOpenAI

from memory_db import MemoryDB, startRemoteProfileSync


systemChats = {
    "文件传输助手", "filehelper", "微信支付", "微信团队", "微信公众平台",
    "公众号", "服务号", "订阅号", "订阅号消息", "服务通知", "折叠的群聊", "折叠群聊", "折叠的聊天",
}


MaxImagesPerBatch = 4


@dataclass(frozen=True)
class Message:
    conversation: str
    sender: str
    text: str
    key: Hashable
    kind: str
    images: tuple[str, ...] = ()


@dataclass
class Batch:
    sender: str
    deadline: float
    parts: list[str]
    images: list[str] = field(default_factory=list)


@dataclass
class Conversation:
    batches: deque[Batch] = field(default_factory=deque)
    seen: set[Hashable] = field(default_factory=set)
    task: asyncio.Task[str | None] | None = None
    turns: int = 0


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def getApiKey(config):
    name = "DEEPSEEK_API_KEY"
    key = config.get("deepseekApiKey", "").strip() or os.getenv(name, "").strip()
    if key or os.name != "nt":
        return key

    import winreg

    locations = (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    )
    for hive, path in locations:
        try:
            with winreg.OpenKey(hive, path) as environment:
                value, valueType = winreg.QueryValueEx(environment, name)
        except OSError:
            continue
        if valueType == winreg.REG_EXPAND_SZ:
            value = winreg.ExpandEnvironmentStrings(value)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def mentionPattern(nickname):
    boundary = r"(?=$|[\s\u200b\u200c\u200d\ufeff，。！？；：、,.!?;:）)】\]》])"
    return re.compile(r"(?<![A-Za-z0-9._%+@＠-])[@＠]" + re.escape(nickname) + boundary)


def isPersonalMention(text, pattern):
    return not any(token in text for token in ("@所有人", "＠所有人")) and bool(pattern.search(text))


def groupNickname(config, name):
    return config.get("groupNicknames", {}).get(name, config["nickname"])


def isGroupMention(config, name, text):
    nickname = groupNickname(config, name)
    return bool(nickname) and isPersonalMention(text, mentionPattern(nickname))


def chatFilter(config):
    privateChats, groupChats = set(config["privateChats"]), set(config["groupChats"])
    alwaysReplyGroups = set(config.get("alwaysReplyGroups", ()))
    whitelist = set(config["whitelist"]) if config["whitelistEnabled"] else None
    excluded = systemChats | (set(config["blacklist"]) if config["blacklistEnabled"] else set())

    def allows(name, kind=None):
        if name in excluded or (whitelist is not None and name not in whitelist):
            return False
        if kind is None:
            return True
        if kind == "friend":
            return name not in groupChats and (not privateChats or name in privateChats)
        if kind == "group":
            return (
                (name in alwaysReplyGroups or bool(groupNickname(config, name)))
                and name not in privateChats
                and (not groupChats or name in groupChats)
            )
        return False

    return allows


async def requestReply(client, config, contents, epochGuard):
    if not epochGuard():
        return None
    response = await client.chat.completions.create(
        model=config["deepseekModel"], messages=contents,
        extra_body={"thinking": {"type": "disabled"}},
    )
    reply = (response.choices[0].message.content or "").strip()
    if reply and epochGuard():
        await asyncio.sleep(random.uniform(config["minSendDelay"], config["maxSendDelay"]))
        return reply
    return None


async def cancelReplies(states):
    tasks = [state.task for state in states.values() if state.task is not None]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def runLoop(config, backend, lastInput, client, pcWechatStatus=lambda: (False, False, (0, 0)), db=None):
    idleThreshold = config["idleSeconds"]
    onlyWhenPcIdle = bool(config.get("onlyWhenPcIdle", False))
    allows = chatFilter(config)
    alwaysReplyGroups = set(config.get("alwaysReplyGroups", ()))
    db = db if db is not None else MemoryDB()
    db.ensureSeedProfiles(list(config["groupChats"]) + list(config["privateChats"]))
    history = {}
    baseSystemPrompt = config["systemPrompt"]
    contextLimit = config["contextLimit"]
    replyLimit = config["maxRepliesPerIdle"]
    states = {}
    epochGuard = None
    epochActive = [False]
    inBackend = False
    botFocusedWechat = False
    nextPoll = 0.0
    resumeAt = 0.0
    lastPollError = None

    def getHistory(name):
        if name not in history:
            saved = db.recentMessages(name, limit=contextLimit)
            history[name] = deque(
                ({"role": row["role"], "content": row["content"]} for row in saved),
                maxlen=contextLimit,
            )
        return history[name]

    def systemMessageFor(name):
        profileBlock = db.formatProfilePrompt(name)
        return {"role": "system", "content": baseSystemPrompt + profileBlock}

    def readWechatStatus():
        result = pcWechatStatus()
        if isinstance(result, tuple):
            return result
        fg = bool(result)
        return fg, fg, (0, 0)

    initIdle, lastMarker = lastInput()
    wasWechatFg, initOverWechat, lastCursor = readWechatStatus()
    if onlyWhenPcIdle:
        log(f"等待键鼠空闲 {idleThreshold:g} 秒。")
    else:
        log(f"后台接管模式（操作其他软件不影响回复；操作电脑或手机微信后暂停 {idleThreshold:g} 秒）。")
        if wasWechatFg and initOverWechat and initIdle < idleThreshold:
            resumeAt = time.monotonic() + (idleThreshold - initIdle)
            log(f"当前正在电脑端微信窗口中，切走或停止操作微信 {idleThreshold:g} 秒后开始接管。")

    def checkPcWechatInput():
        nonlocal lastMarker, lastCursor, wasWechatFg, botFocusedWechat
        idle, currentMarker = lastInput()
        wechatFg, cursorOverWechat, cursorPos = readWechatStatus()
        if not wechatFg:
            botFocusedWechat = False
            lastMarker, lastCursor, wasWechatFg = currentMarker, cursorPos, False
            return False

        markerChanged = currentMarker != lastMarker
        mouseMoved = cursorPos != lastCursor
        switchedByUser = (not wasWechatFg) and idle < 1.0
        lastMarker, lastCursor, wasWechatFg = currentMarker, cursorPos, True

        if botFocusedWechat:
            # 微信是被本程序读写时短暂带到前台的：只有鼠标移进微信窗口内实际操作才算你在用微信
            if cursorOverWechat and markerChanged:
                botFocusedWechat = False
                return True
            return False

        if switchedByUser:
            return True
        if not markerChanged:
            return False
        # 鼠标在别的屏幕上移动不算操控微信；只有在微信窗口内动鼠标/点击，或光标静止时键盘输入才算
        if mouseMoved:
            return cursorOverWechat
        return True

    def finishBackendCall(fgBefore):
        nonlocal inBackend, wasWechatFg, botFocusedWechat, lastMarker, lastCursor
        inBackend = False
        if not onlyWhenPcIdle:
            fgNow, _, curNow = readWechatStatus()
            if not fgBefore and fgNow:
                botFocusedWechat = True
            elif not fgNow:
                botFocusedWechat = False
            wasWechatFg = fgNow
            lastMarker = lastInput()[1]
            lastCursor = curNow

    def newPcIdleGuard(marker):
        def isSameIdle():
            idle, currentMarker = lastInput()
            return idle >= idleThreshold and currentMarker == marker

        return isSameIdle

    def newBackgroundGuard(activeFlag):
        def isActive():
            if not activeFlag[0]:
                return False
            if not inBackend and checkPcWechatInput():
                activeFlag[0] = False
                return False
            return True

        return isActive

    def scanAllowed(name):
        state = states.get(name)
        return allows(name) and (state is None or state.turns < replyLimit)

    async def pauseTakeover(message, cooldown=True):
        nonlocal epochGuard, resumeAt
        epochActive[0] = False
        await cancelReplies(states)
        states.clear()
        epochGuard = None
        resumeAt = (time.monotonic() + idleThreshold) if cooldown else 0.0
        log(message)

    def takePhoneActivity():
        consumer = getattr(backend, "consumePhoneActivity", None)
        return consumer() if consumer else None

    stopProfileSync = startRemoteProfileSync(
        db,
        repoDir=db.path.resolve().parent,
        intervalSeconds=config.get("profileSyncSeconds", 0),
        logger=log,
        branch=config.get("profileSyncBranch", "main"),
    )

    try:
        while True:
            now = time.monotonic()
            if onlyWhenPcIdle:
                idle, marker = lastInput()
                if epochGuard is not None and not epochGuard():
                    await pauseTakeover(
                        f"检测到键鼠输入，已暂停接管并清空待回复队列，键鼠再次空闲 {idleThreshold:g} 秒后恢复。",
                        cooldown=False,
                    )
                    idle, marker = lastInput()
                if idle < idleThreshold or now < resumeAt:
                    await asyncio.sleep(0.1)
                    continue
                if epochGuard is None:
                    epochActive = [True]
                    epochGuard = newPcIdleGuard(marker)
                    nextPoll = 0.0
                    log("已达到空闲阈值，开始检查接管条件。")
            else:
                pcWechatUsed = checkPcWechatInput()
                if epochGuard is not None and (pcWechatUsed or not epochGuard()):
                    await pauseTakeover(
                        f"检测到你在电脑端操作微信，已暂停接管并清空待回复队列，停止操作微信 {idleThreshold:g} 秒后恢复。"
                    )
                    continue
                if pcWechatUsed:
                    resumeAt = now + idleThreshold
                if now < resumeAt:
                    await asyncio.sleep(0.1)
                    continue
                if epochGuard is None:
                    epochActive = [True]
                    epochGuard = newBackgroundGuard(epochActive)
                    nextPoll = 0.0
                    log("开始后台接管微信消息。")

            now = time.monotonic()
            if now >= nextPoll and epochGuard():
                nextPoll = now + config["pollSeconds"]
                fgBefore = readWechatStatus()[0] if not onlyWhenPcIdle else False
                inBackend = True
                try:
                    matches = backend.poll(scanAllowed, epochGuard)
                    lastPollError = None
                except Exception as error:
                    errorName = type(error).__name__
                    if errorName != lastPollError:
                        log(f"UIA 读取暂停（{errorName}）。")
                    lastPollError = errorName
                    matches = []
                finally:
                    finishBackendCall(fgBefore)

                phoneReason = takePhoneActivity()
                if phoneReason:
                    await pauseTakeover(
                        f"检测到手机微信操作（{phoneReason}），已暂停接管并清空待回复队列，{idleThreshold:g} 秒后恢复。"
                    )
                    continue

                now = time.monotonic()
                for message in matches:
                    if not epochGuard():
                        break
                    if not scanAllowed(message.conversation) or not allows(message.conversation, message.kind) or not message.text.strip():
                        continue
                    existingState = states.get(message.conversation)
                    hasActiveBatch = bool(
                        existingState
                        and existingState.batches
                        and existingState.batches[-1].sender == message.sender
                        and now < existingState.batches[-1].deadline
                    )
                    if (
                        message.kind == "group"
                        and message.conversation not in alwaysReplyGroups
                        and not isGroupMention(config, message.conversation, message.text)
                        and not (message.images and hasActiveBatch)
                    ):
                        log("已过滤群消息，缺少个人 @ 或包含 @所有人。")
                        continue
                    state = states.setdefault(message.conversation, Conversation())
                    if message.key in state.seen:
                        continue
                    state.seen.add(message.key)

                    if state.batches and state.batches[-1].sender == message.sender and now < state.batches[-1].deadline:
                        state.batches[-1].parts.append(message.text)
                        state.batches[-1].images.extend(message.images)
                    else:
                        state.batches.append(
                            Batch(message.sender, now + config["bufferSeconds"], [message.text], list(message.images))
                        )
                    log("已接收符合规则的消息，等待缓冲窗口结束。")

            phonePaused = False
            for name, state in list(states.items()):
                if not epochGuard():
                    break
                if state.task is not None and state.task.done():
                    try:
                        reply = state.task.result()
                    except APIStatusError as error:
                        log(f"DeepSeek 请求失败（HTTP {error.status_code}）。")
                        reply = None
                    except Exception as error:
                        log(f"DeepSeek 请求失败（{type(error).__name__}）。")
                        reply = None
                    state.task = None
                    if reply and epochGuard():
                        fgBefore = readWechatStatus()[0] if not onlyWhenPcIdle else False
                        inBackend = True
                        try:
                            sent = backend.send(name, reply, epochGuard)
                        except Exception as error:
                            log(f"UIA 发送失败（{type(error).__name__}）。")
                            sent = False
                        finally:
                            finishBackendCall(fgBefore)
                        phoneReason = takePhoneActivity()
                        if phoneReason:
                            await pauseTakeover(
                                f"检测到手机微信操作（{phoneReason}），已暂停接管并清空待回复队列，{idleThreshold:g} 秒后恢复。"
                            )
                            phonePaused = True
                            break
                        state.turns += 1
                        if sent:
                            getHistory(name).append({"role": "assistant", "content": reply})
                            db.appendMessage(name, "assistant", reply)
                            log(f"已向微信提交自动回复，本空闲周期该会话 {state.turns}/{replyLimit} 轮。")
                        else:
                            log("本批回复未确认提交，已结束该次尝试。")
                        if state.turns >= replyLimit:
                            state.batches.clear()
                            log("该会话已达到本空闲周期的回复上限。")

                if state.task is None and state.batches and now >= state.batches[0].deadline and epochGuard():
                    batch = state.batches.popleft()
                    userText = "\n".join(batch.parts)
                    if batch.images:
                        picked = batch.images[-MaxImagesPerBatch:]
                        imageBlocks = [{"type": "image_url", "image_url": {"url": url}} for url in picked]
                        currentUser = {"role": "user", "content": [{"type": "text", "text": userText}, *imageBlocks]}
                        log(f"缓冲完成，已合并 {len(batch.parts)} 条消息（含 {len(picked)} 张图片/表情包）。")
                    else:
                        currentUser = {"role": "user", "content": userText}
                        log(f"缓冲完成，已合并 {len(batch.parts)} 条消息。")
                    convHistory = getHistory(name)
                    contents = [systemMessageFor(name), *convHistory, currentUser]
                    convHistory.append({"role": "user", "content": userText})
                    db.appendMessage(name, "user", userText)
                    state.task = asyncio.create_task(requestReply(client, config, contents, epochGuard))

            if phonePaused:
                continue
            await asyncio.sleep(min(0.1, config["pollSeconds"]))
    finally:
        if stopProfileSync is not None:
            stopProfileSync.set()
        await cancelReplies(states)


def run(config, backend, lastInput, pcWechatStatus=lambda: (False, False, (0, 0)), db=None):
    apiKey = getApiKey(config)
    if not apiKey:
        raise ValueError("请填写 deepseekApiKey 或设置 DEEPSEEK_API_KEY。")

    async def serve():
        async with AsyncOpenAI(
            api_key=apiKey,
            base_url=config.get("deepseekBaseUrl", "https://api.deepseek.com"),
            timeout=config["requestTimeout"],
            max_retries=0,
        ) as client:
            await runLoop(config, backend, lastInput, client, pcWechatStatus, db=db)

    asyncio.run(serve())
