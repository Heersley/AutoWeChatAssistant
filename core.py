import asyncio
from difflib import SequenceMatcher
import os
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Hashable

from openai import APIConnectionError, APIStatusError, AsyncOpenAI, BadRequestError

from memory_db import MemoryDB, startRemoteProfileSync


systemChats = {
    "文件传输助手", "filehelper", "微信支付", "微信团队", "微信公众平台",
    "公众号", "服务号", "订阅号", "订阅号消息", "服务通知", "折叠的群聊", "折叠群聊", "折叠的聊天",
}


MaxImagesPerBatch = 4
MaxRetryAgeSeconds = 180.0

nonSenderPreviewTokens = (
    "[图片]", "[动画表情]", "[表情]", "[语音]", "[视频]", "[文件]",
    "[链接]", "[聊天记录]", "[引用]", "[小程序]", "[音乐]", "[位置]", "[视频号]",
    "[转账]", "[红包]", "[群公告]", "[服务通知]",
)
previewPrefixPattern = re.compile(
    r"^(?:(?:\[?有人[@＠]我\]?|\[?草稿\]?|\[\d+\+?条\]?|\d+\+?条\])\s*)+"
)
previewSenderExtractPattern = re.compile(r"^([^:\n：]{1,32}?)\s*[:：]\s*(?=\S)")
previewTimeCandidatePattern = re.compile(r"^(?:昨天|前天)?\s*\d{1,2}$")


def stripPreviewPrefix(preview):
    """剥离会话预览开头的 [有人@我]、[N条]（兼容 OCR 漏括号与全角＠）等界面标签，返回纯正文预览。"""
    text = (preview or "").strip()
    if not text:
        return ""
    firstLine = text.splitlines()[0].strip()
    return previewPrefixPattern.sub("", firstLine).strip()


def extractPreviewSender(preview):
    """从群聊会话预览（如 '张三: 哈哈'、'张三：哈哈' 或 '[2条]李四：...'）中提取发送者昵称。"""
    text = (preview or "").strip()
    if not text:
        return ""
    firstLine = text.splitlines()[0].strip()
    if firstLine.startswith(("[草稿]", "草稿]")):
        return ""
    cleaned = previewPrefixPattern.sub("", firstLine).strip()
    if not cleaned or any(cleaned.startswith(tok) for tok in nonSenderPreviewTokens):
        return ""
    match = previewSenderExtractPattern.match(cleaned)
    if not match:
        return ""
    candidate = match.group(1).strip()
    if (
        not candidate
        or candidate.isdigit()
        or previewTimeCandidatePattern.fullmatch(candidate)
        or candidate.lower() in ("http", "https", "ftp", "mailto", "weixin")
        or (candidate.startswith("[") and "]" not in candidate)
    ):
        return ""
    return candidate


def _formatWithSender(kind, senderName, text):
    cleaned = (text or "").strip()
    name = (senderName or "").strip()
    if kind == "group" and name and cleaned:
        if not (cleaned.startswith(f"{name}:") or cleaned.startswith(f"{name}：")):
            return f"{name}: {cleaned}"
    return cleaned


_punctTrans = str.maketrans({
    "，": ",", "。": ".", "！": "!", "？": "?", "：": ":", "；": ";",
    "～": "~", "（": "(", "）": ")", "“": '"', "”": '"', "‘": "'", "’": "'",
    "＠": "@", "　": " ", "—": "-", "–": "-", "·": ".",
})


def normalizeMessageText(text):
    """归一化消息正文（去空白与全半角标点差异），用于比对气泡文本与助手上一句回复 s。"""
    cleaned = (text or "").strip().replace("…", "...").translate(_punctTrans)
    return re.sub(r"\s+", "", cleaned)


def sameMessageText(actual, expected, fuzzy=False):
    """判断实际己方消息文本是否与预期字符串（助手上一句 s 或已监测过期的旧发言）一致。"""
    a = normalizeMessageText(actual)
    b = normalizeMessageText(expected)
    if not a or not b:
        return False
    if a == b:
        return True
    if not fuzzy:
        return False
    # 仅视觉 OCR 模式允许极窄容错：长度 >= 10 且差值 <= 1 字、相似度 >= 0.92，防止漏检主人新回复
    if min(len(a), len(b)) >= 10 and abs(len(a) - len(b)) <= 1:
        return SequenceMatcher(None, a, b).ratio() >= 0.92
    return False


def formatApiError(error, limit=220):
    """提取 OpenAI/兼容网关异常中的核心错误信息，避免前 80 字符被外层 JSON 键占满。"""
    body = getattr(error, "body", None)
    if getattr(error, "status_code", None) == 567 and isinstance(body, str) and "安全策略拦截" in body:
        return "HTTP 567 请求被网关站点安全策略拦截，请联系站点管理员核查"
    detail = ""
    if isinstance(body, dict):
        inner = body.get("error")
        if isinstance(inner, dict):
            msg = inner.get("message") or inner.get("msg") or ""
            errType = inner.get("type") or inner.get("code") or ""
            detail = f"{errType}: {msg}" if (errType and msg) else str(msg or inner)
        elif body.get("message") or body.get("msg"):
            detail = str(body.get("message") or body.get("msg"))
    status = getattr(error, "status_code", None)
    if detail:
        prefix = f"HTTP {status} " if status else ""
        text = f"{type(error).__name__}: {prefix}{detail}"
    else:
        text = f"{type(error).__name__}: {error}"
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def transientApiError(error):
    return isinstance(error, APIConnectionError) or getattr(error, "status_code", None) in (408, 500, 502, 503, 504)


def apiBackoffSeconds(error):
    status = getattr(error, "status_code", None)
    if status in (401, 403, 429, 567):
        return 60
    return 5 if transientApiError(error) else 0


@dataclass
class PhoneWatch:
    conversation: str
    watchedSelf: str
    deadline: float
    watchedSelfHash: str = ""
    watchedSelfSig: tuple[int, ...] | None = None
    watchedSelfTs: object = None
    otherSnapshot: object = None
    watchedSelfInk: str = ""
    verifyFailures: int = 0


@dataclass(frozen=True)
class Message:
    conversation: str
    sender: str
    text: str
    key: Hashable
    kind: str
    images: tuple[str, ...] = ()
    memoryText: str | None = None
    senderName: str = ""
    needsSummary: bool = False


@dataclass
class Batch:
    sender: str
    deadline: float
    parts: list[str]
    images: list[str] = field(default_factory=list)
    kind: str = "friend"
    senderName: str = ""
    memoryParts: list[str] = field(default_factory=list)
    needsSummary: bool = False
    senders: set[str] = field(default_factory=set)
    createdAt: float = 0.0
    retries: int = 0


@dataclass
class PendingReply:
    task: asyncio.Task[str | None]
    fallbackUserText: str
    summaryTask: asyncio.Task[str | None] | None = None
    kind: str = "friend"
    senderName: str = ""
    batch: Batch | None = None


@dataclass
class Conversation:
    batches: deque[Batch] = field(default_factory=deque)
    seen: set[Hashable] = field(default_factory=set)
    pending: PendingReply | None = None
    turns: int = 0


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def getBaseUrl(config):
    return (config.get("deepseekBaseUrl") or "https://api.deepseek.com").strip().rstrip("/")


def apiExtraBody(config, model=None, modeKey="disableThinking"):
    """按配置或目标模型决定是否附带关闭深度思考参数，兼容不同 OpenAI 网关与模型。"""
    mode = config.get(modeKey, config.get("disableThinking", "auto"))
    if mode is False:
        return None
    targetModel = (model or config.get("deepseekModel") or "").lower()
    if mode is True:
        if "qwen" in targetModel:
            return {"chat_template_kwargs": {"enable_thinking": False}}
        return {"thinking": {"type": "disabled"}}
    baseUrl = getBaseUrl(config).lower()
    if "deepseek" in baseUrl or "deepseek" in targetModel:
        return {"thinking": {"type": "disabled"}}
    return None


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
    extra = apiExtraBody(config)
    kwargs = {
        "model": config["deepseekModel"],
        "messages": contents,
        "max_tokens": 512 if extra else 4096,
    }
    if extra:
        kwargs["extra_body"] = extra
    reply = ""
    for attempt in range(2):
        try:
            try:
                response = await client.chat.completions.create(**kwargs)
            except BadRequestError:
                if "max_tokens" not in kwargs:
                    raise
                kwargs.pop("max_tokens", None)
                response = await client.chat.completions.create(**kwargs)
            reply = (response.choices[0].message.content or "").strip() if response.choices else ""
            if reply:
                break
            if attempt:
                raise ValueError("模型连续返回空回复")
        except (APIConnectionError, APIStatusError) as error:
            if attempt or not transientApiError(error):
                raise
        log("生成回复暂时失败或内容为空，2 秒后重试一次。")
        await asyncio.sleep(2)
        if not epochGuard():
            return None
    if reply and epochGuard():
        await asyncio.sleep(random.uniform(config["minSendDelay"], config["maxSendDelay"]))
        return reply
    return None


async def probeGatewayRecovery(client, config):
    """在接口曾发生 567/429/5xx 熔断后执行极轻量恢复探测，探测通过前绝不继续打开新未读消红点。"""
    if client is None:
        return True
    extra = apiExtraBody(config)
    kwargs = {
        "model": config["deepseekModel"],
        "messages": [{"role": "user", "content": "OK"}],
        "max_tokens": 16 if extra else 256,
    }
    if extra:
        kwargs["extra_body"] = extra
    try:
        resp = await client.chat.completions.create(**kwargs)
    except BadRequestError:
        kwargs.pop("max_tokens", None)
        resp = await client.chat.completions.create(**kwargs)
    text = (resp.choices[0].message.content or "").strip() if getattr(resp, "choices", None) else ""
    if not text:
        raise ValueError("恢复探测返回空内容")
    return True


async def summarizeVisualBatch(client, config, images, fallbackText, epochGuard):
    """并发提炼视觉截图/图片/表情包的客观内容摘要，写入长期记忆，避免提示词污染与语义丢失。"""
    if not images or not epochGuard():
        return None
    hintLine = f"参考预览：{fallbackText}\n" if fallbackText else ""
    prompt = (
        f"{hintLine}"
        "请客观简短地转写或概括下方微信聊天截图/图片中对方发来的核心内容（仅用于写入聊天记忆，绝不要回复对方）：\n"
        "1) 若是文字消息，合并转写对方的原话要点；\n"
        "2) 若是图片或表情包，用简短中文说明画面与配字（如“[图片：一只橘猫躺在键盘上]”或“[表情包：柴犬配文‘真的假的’]”）；\n"
        "3) 严禁使用 Markdown、引号或开场白，控制在 80 字以内。"
    )
    imageBlocks = [{"type": "image_url", "image_url": {"url": url}} for url in images]
    try:
        extra = apiExtraBody(config)
        kwargs = {
            "model": config["deepseekModel"],
            "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}, *imageBlocks]}],
            "max_tokens": 120 if extra else 8192,
        }
        if extra:
            kwargs["extra_body"] = extra
        response = await client.chat.completions.create(**kwargs)
        summary = (response.choices[0].message.content or "").strip()
        summary = re.sub(r"\s+", " ", summary)
        return summary or None
    except asyncio.CancelledError:
        raise
    except Exception:
        return None


async def _cancelTask(task):
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except BaseException:
        pass


async def cancelReplies(states):
    tasks = []
    for state in states.values():
        if state.pending is not None:
            tasks.append(state.pending.task)
            if state.pending.summaryTask is not None:
                tasks.append(state.pending.summaryTask)
            state.pending = None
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
    seedReplies = getattr(backend, "seedBotReplies", None)
    if seedReplies and hasattr(db, "latestAssistantMessages"):
        try:
            seedReplies(db.latestAssistantMessages())
        except Exception:
            pass
    history = {}
    baseSystemPrompt = config["systemPrompt"]
    contextLimit = config["contextLimit"]
    replyLimit = config["maxRepliesPerIdle"]
    states = {}
    usesSyntheticInput = bool(getattr(backend, "usesSyntheticInput", False))
    epochGuard = None
    epochSyncSynthetic = lambda: None
    epochActive = [False]
    inBackend = False
    botFocusedWechat = False
    nextPoll = 0.0
    replyResumeAt = 0.0
    apiOutage = False
    probeTask = None
    resumeAt = 0.0
    lastPollError = None

    def readSyntheticState():
        getter = getattr(backend, "syntheticInputState", None)
        return getter() if getter else (0, None)

    def getHistory(name):
        if name in history and history[name] and isinstance(db, MemoryDB):
            if not db.recentMessages(name, limit=1):
                history[name].clear()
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
        log(f"后台接管模式（操作其他软件不影响回复；操作电脑微信后暂停 {idleThreshold:g} 秒）。")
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
        if onlyWhenPcIdle:
            if usesSyntheticInput:
                epochSyncSynthetic()
            return
        fgNow, _, curNow = readWechatStatus()
        if not fgBefore and fgNow:
            botFocusedWechat = True
        elif not fgNow:
            botFocusedWechat = False
        wasWechatFg = fgNow
        lastMarker = lastInput()[1]
        lastCursor = curNow

    def newPcIdleGuard(marker):
        acceptedMarker = [marker]
        lastSynSeq = [readSyntheticState()[0]]
        syntheticUsed = [False]

        def syncSynthetic():
            if not usesSyntheticInput:
                return
            seq, synMarker = readSyntheticState()
            if seq != lastSynSeq[0]:
                lastSynSeq[0] = seq
                if synMarker is not None:
                    acceptedMarker[0] = synMarker
                    syntheticUsed[0] = True

        def isSameIdle():
            syncSynthetic()
            idle, currentMarker = lastInput()
            if currentMarker != acceptedMarker[0]:
                return False
            if not syntheticUsed[0] and idle < idleThreshold:
                return False
            return True

        return isSameIdle, syncSynthetic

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
        nonlocal epochGuard, epochSyncSynthetic, resumeAt, probeTask
        epochActive[0] = False
        await _cancelTask(probeTask)
        probeTask = None
        await cancelReplies(states)
        states.clear()
        epochGuard = None
        epochSyncSynthetic = lambda: None
        resumeAt = (time.monotonic() + idleThreshold) if cooldown else 0.0
        log(message)

    async def phoneBlocksReplies():
        hasWatches = bool(getattr(backend, "phoneWatches", None))
        cooldownUntil = getattr(backend, "phoneCooldownUntil", 0.0)
        inCooldown = isinstance(cooldownUntil, (int, float)) and time.monotonic() < cooldownUntil
        if not hasWatches and not inCooldown:
            return False
        await cancelReplies(states)
        for state in states.values():
            state.batches.clear()
        return True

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
                if epochGuard is None:
                    if idle < idleThreshold or now < resumeAt:
                        await asyncio.sleep(0.1)
                        continue
                    epochActive = [True]
                    epochGuard, epochSyncSynthetic = newPcIdleGuard(marker)
                    nextPoll = 0.0
                    log("已达到空闲阈值，开始检查接管条件。")
                elif now < resumeAt:
                    await asyncio.sleep(0.1)
                    continue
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
                    epochSyncSynthetic = lambda: None
                    nextPoll = 0.0
                    log("开始后台接管微信消息。")

            now = time.monotonic()
            if apiOutage and now >= replyResumeAt and epochGuard():
                hasRetryableBatch = any(s.batches or s.pending is not None for s in states.values())
                if not hasRetryableBatch:
                    if probeTask is None:
                        probeTask = asyncio.create_task(probeGatewayRecovery(client, config))
                    if probeTask.done():
                        taskRef = probeTask
                        probeTask = None
                        try:
                            taskRef.result()
                            apiOutage = False
                            backend.replyResumeAt = 0.0
                            log("回复模型接口恢复正常，继续接管未读消息。")
                        except Exception as error:
                            delay = apiBackoffSeconds(error) or 30
                            replyResumeAt = time.monotonic() + delay
                            backend.replyResumeAt = replyResumeAt
                            log(f"回复模型接口仍未恢复（{formatApiError(error)}），{delay} 秒后再检测，期间保留所有未读红点。")
                    else:
                        backend.replyResumeAt = now + 5.0
                else:
                    # 优先重试已打开的那批消息，成功前暂不打开其他会话的新红点
                    backend.replyResumeAt = now + 5.0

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
                        modeLabel = "视觉" if usesSyntheticInput else "UIA"
                        log(f"{modeLabel}读取暂停（{errorName}）。")
                    lastPollError = errorName
                    matches = []
                finally:
                    finishBackendCall(fgBefore)

                if await phoneBlocksReplies():
                    matches = []

                now = time.monotonic()
                for message in matches:
                    if not epochGuard():
                        break
                    if not scanAllowed(message.conversation) or not allows(message.conversation, message.kind) or not message.text.strip():
                        continue
                    existingState = states.get(message.conversation)
                    activeBatch = (
                        existingState.batches[-1]
                        if (existingState and existingState.batches and now < existingState.batches[-1].deadline)
                        else None
                    )
                    sameActiveSender = bool(
                        activeBatch is not None
                        and message.sender
                        and (message.sender == activeBatch.sender or message.sender in activeBatch.senders)
                    )
                    if (
                        message.kind == "group"
                        and message.conversation not in alwaysReplyGroups
                        and not isGroupMention(config, message.conversation, message.text)
                        and not sameActiveSender
                    ):
                        log("已过滤群消息，缺少个人 @ 或包含 @所有人。")
                        continue
                    state = states.setdefault(message.conversation, Conversation())
                    if message.key in state.seen:
                        continue
                    state.seen.add(message.key)

                    formattedText = _formatWithSender(message.kind, message.senderName, message.text)
                    rawMemory = message.memoryText if message.memoryText is not None else message.text
                    formattedMemory = _formatWithSender(message.kind, message.senderName, rawMemory)
                    if state.batches and now < state.batches[-1].deadline:
                        batch = state.batches[-1]
                        batch.parts.append(formattedText)
                        batch.memoryParts.append(formattedMemory)
                        batch.images.extend(message.images)
                        if message.sender:
                            batch.senders.add(message.sender)
                        if message.senderName and not batch.senderName:
                            batch.senderName = message.senderName
                        elif message.senderName and batch.senderName != message.senderName:
                            batch.senderName = ""
                        batch.needsSummary = batch.needsSummary or message.needsSummary
                    else:
                        senderSet = {message.sender} if message.sender else set()
                        state.batches.append(
                            Batch(
                                message.sender,
                                now + config["bufferSeconds"],
                                [formattedText],
                                list(message.images),
                                kind=message.kind,
                                senderName=message.senderName,
                                memoryParts=[formattedMemory],
                                needsSummary=message.needsSummary,
                                senders=senderSet,
                                createdAt=now,
                            )
                        )
                    log("已接收符合规则的消息，等待缓冲窗口结束。")

            phonePaused = False
            for name, state in list(states.items()):
                if not epochGuard():
                    break
                if state.pending is not None and state.pending.task.done():
                    pending = state.pending
                    state.pending = None
                    try:
                        reply = pending.task.result()
                        if apiOutage and reply:
                            apiOutage = False
                            backend.replyResumeAt = 0.0
                    except Exception as error:
                        log(f"回复模型请求失败（{formatApiError(error)}）。")
                        delay = apiBackoffSeconds(error)
                        if delay:
                            apiOutage = True
                            # 继续轮询手机活动，同时冻结打开新未读，直至接口确认恢复
                            replyResumeAt = max(replyResumeAt, time.monotonic() + delay)
                            backend.replyResumeAt = replyResumeAt
                            failedBatch = pending.batch
                            if (
                                failedBatch is not None
                                and failedBatch.retries < 2
                                and (time.monotonic() - (failedBatch.createdAt or time.monotonic())) <= MaxRetryAgeSeconds
                            ):
                                failedBatch.retries += 1
                                failedBatch.deadline = replyResumeAt
                                state.batches.appendleft(failedBatch)
                                log(f"暂停打开新未读 {delay} 秒，将在恢复后优先重试该条已打开消息（第 {failedBatch.retries} 次）。")
                            else:
                                log(f"暂停打开新未读 {delay} 秒，接口恢复前不再消耗其他会话红点。")
                        reply = None
                    if reply and epochGuard():
                        fgBefore = readWechatStatus()[0] if not onlyWhenPcIdle else False
                        inBackend = True
                        try:
                            sent = backend.send(name, reply, epochGuard)
                        except Exception as error:
                            modeLabel = "视觉" if usesSyntheticInput else "UIA"
                            log(f"{modeLabel}发送失败（{type(error).__name__}）。")
                            sent = False
                        finally:
                            finishBackendCall(fgBefore)
                        if await phoneBlocksReplies():
                            await _cancelTask(pending.summaryTask)
                            phonePaused = True
                            break
                        if sent:
                            recordBotReply = getattr(backend, "recordBotReply", None)
                            if recordBotReply:
                                recordBotReply(name, reply)
                            summaryText = None
                            if pending.summaryTask is not None:
                                try:
                                    summaryText = await asyncio.wait_for(pending.summaryTask, timeout=1.5)
                                except BaseException:
                                    await _cancelTask(pending.summaryTask)
                                    summaryText = None
                            savedUserText = _formatWithSender(
                                pending.kind,
                                pending.senderName,
                                summaryText or pending.fallbackUserText,
                            )
                            state.turns += 1
                            convHistory = getHistory(name)
                            if savedUserText:
                                convHistory.append({"role": "user", "content": savedUserText})
                            convHistory.append({"role": "assistant", "content": reply})
                            appendTurn = getattr(db, "appendTurn", None)
                            if appendTurn and savedUserText:
                                appendTurn(name, savedUserText, reply)
                            else:
                                if savedUserText:
                                    db.appendMessage(name, "user", savedUserText)
                                db.appendMessage(name, "assistant", reply)
                            log(f"已向微信提交自动回复，本空闲周期该会话 {state.turns}/{replyLimit} 轮。")
                        else:
                            await _cancelTask(pending.summaryTask)
                            log("本批回复未确认提交，已结束该次尝试（未写入对话记忆）。")
                        if state.turns >= replyLimit:
                            state.batches.clear()
                            log("该会话已达到本空闲周期的回复上限。")
                    else:
                        await _cancelTask(pending.summaryTask)

                if (state.pending is None and state.batches and now >= replyResumeAt
                        and now >= state.batches[0].deadline and epochGuard()):
                    batch = state.batches.popleft()
                    promptText = "\n".join(part for part in batch.parts if part)
                    userPrompt = _formatWithSender(batch.kind, batch.senderName, promptText)
                    fallbackUserText = "\n".join(part for part in batch.memoryParts if part) or promptText
                    picked = batch.images[-MaxImagesPerBatch:] if batch.images else []
                    if picked:
                        imageBlocks = [{"type": "image_url", "image_url": {"url": url}} for url in picked]
                        currentUser = {"role": "user", "content": [{"type": "text", "text": userPrompt}, *imageBlocks]}
                        log(f"缓冲完成，已合并 {len(batch.parts)} 条消息（含 {len(picked)} 张图片/表情包）。")
                    else:
                        currentUser = {"role": "user", "content": userPrompt}
                        log(f"缓冲完成，已合并 {len(batch.parts)} 条消息。")
                    histItems = list(getHistory(name))
                    while histItems and histItems[0].get("role") != "user":
                        histItems.pop(0)
                    contents = [systemMessageFor(name), *histItems, currentUser]
                    replyTask = asyncio.create_task(requestReply(client, config, contents, epochGuard))
                    summaryEnabled = bool(config.get("enableVisualSummary", False))
                    summaryTask = (
                        asyncio.create_task(summarizeVisualBatch(client, config, picked, fallbackUserText, epochGuard))
                        if summaryEnabled and picked and batch.needsSummary
                        else None
                    )
                    state.pending = PendingReply(
                        task=replyTask,
                        fallbackUserText=fallbackUserText,
                        summaryTask=summaryTask,
                        kind=batch.kind,
                        senderName=batch.senderName,
                        batch=batch,
                    )

            if phonePaused:
                continue
            await asyncio.sleep(min(0.1, config["pollSeconds"]))
    finally:
        if stopProfileSync is not None:
            stopProfileSync.set()
        await _cancelTask(probeTask)
        await cancelReplies(states)


def run(config, backend, lastInput, pcWechatStatus=lambda: (False, False, (0, 0)), db=None):
    apiKey = getApiKey(config)
    if not apiKey:
        raise ValueError("请填写 deepseekApiKey 或设置 DEEPSEEK_API_KEY。")

    async def serve():
        async with AsyncOpenAI(
            api_key=apiKey, base_url=getBaseUrl(config), timeout=config["requestTimeout"], max_retries=0,
        ) as client:
            await runLoop(config, backend, lastInput, client, pcWechatStatus, db=db)

    asyncio.run(serve())
