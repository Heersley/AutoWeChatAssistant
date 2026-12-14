"""离线验证手机活动与自动回复之间的互斥，不连接微信或模型。"""
import asyncio
import time
import unittest
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from openai import BadRequestError, InternalServerError

import core
from main import readConfig as _loadConfig
from uia_adapter import Session, WeChatAdapter
from visual_adapter import Layout, VisualWeChatAdapter, _selfBubbleInkFingerprint, _titleFingerprint, findUnreadRows
from wechat import WindowCapture


def readConfig():
    cfg = _loadConfig(Path(__file__).with_name("config.example.json"))
    cfg.update(
        whitelistEnabled=False,
        whitelist=[],
        blacklistEnabled=True,
        blacklist=[],
        privateChats=[],
        groupChats=[],
        alwaysReplyGroups=[],
        groupNicknames={},
        nickname="",
    )
    return cfg


def _makeCapture(width, height, bg=(245, 245, 245), scale=1.0):
    buf = bytearray(width * height * 4)
    b, g, r = bg
    for i in range(0, len(buf), 4):
        buf[i] = b
        buf[i + 1] = g
        buf[i + 2] = r
        buf[i + 3] = 255
    return buf


def _fillRect(buf, width, x1, y1, x2, y2, bgr):
    b, g, r = bgr
    for y in range(y1, y2):
        row = y * width * 4
        for x in range(x1, x2):
            off = row + x * 4
            buf[off] = b
            buf[off + 1] = g
            buf[off + 2] = r


def _makeBadRequest(body):
    req = httpx.Request("POST", "https://example.test/v1/chat/completions")
    resp = httpx.Response(400, request=req, json=body)
    return BadRequestError("bad request", response=resp, body=body)


def active():
    return True


def _response(text):
    return Mock(choices=[Mock(message=Mock(content=text))])


def _visualScene():
    w, h = 760, 480
    layout = Layout(0, 0, w, h, 1.0, 60, 60, 310, 60, 400, 72, 104, 130)
    buf = _makeCapture(w, h)
    _fillRect(buf, w, 110, 72, 124, 85, (81, 81, 250))
    _fillRect(buf, w, 140, 75, 196, 90, (42, 42, 42))
    _fillRect(buf, w, 700, 160, 740, 200, (50, 60, 70))
    _fillRect(buf, w, 540, 160, 690, 200, (105, 236, 149))
    _fillRect(buf, w, 566, 170, 634, 184, (40, 40, 40))
    _fillRect(buf, w, 330, 250, 370, 290, (60, 70, 80))
    _fillRect(buf, w, 390, 260, 460, 282, (35, 35, 35))
    return WindowCapture(0, 0, w, h, bytes(buf), 1.0, "test"), layout


class PhoneWatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("visual_adapter.OpenAI"))

    def test_excluded_group_survives_preview_change_and_new_epoch(self):
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test", groupChats=["接管群"],
                                         alwaysReplyGroups=[], whitelistEnabled=False, blacklistEnabled=False))
        cap, layout = _visualScene()
        row, = findUnreadRows(cap, layout)
        self.assertTrue(row.titleHash)
        backend._identifyRow = Mock(return_value=dict(name="排除群", kind="group", unread=True,
                                                      mention=False, preview="第一条"))
        backend._clickInWindow = Mock()
        backend._syncEpoch(active)
        backend._processUnreadRows(1, cap, layout, [row], lambda _: True, active)
        backend._syncEpoch(lambda: True)
        backend.titleIdentityCache.clear()
        row.rowHash = "新的预览和时间"
        with patch("visual_adapter.time.monotonic", return_value=10**10):
            backend._processUnreadRows(1, cap, layout, [row], lambda _: True, active)
        backend._identifyRow.assert_called_once()
        backend._clickInWindow.assert_not_called()
        self.assertEqual(backend._observedUnreadTitles[row.titleHash]["name"], "排除群")
        changed = bytearray(cap.pixels)
        _fillRect(changed, cap.width, 84, 89, 102, 104, (10, 20, 30))
        cap.pixels = bytes(changed)
        backend._processUnreadRows(1, cap, layout, [row], lambda _: True, active)
        self.assertEqual(backend._identifyRow.call_count, 2)

    def test_temporary_group_filters_do_not_exclude_future_messages(self):
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test", groupChats=["接管群"],
                                         alwaysReplyGroups=[], nickname="测试", whitelistEnabled=False,
                                         blacklistEnabled=False, privateChats=[]))
        cap, layout = _visualScene()
        row, = findUnreadRows(cap, layout)
        backend._identifyRow = Mock(return_value=dict(name="接管群", kind="group", unread=True,
                                                      mention=False, preview="没有提及"))
        for i, allowed in enumerate((False, True)):
            row.rowHash = str(i)
            backend._processUnreadRows(1, cap, layout, [row], lambda _: allowed, active)
            self.assertFalse(backend._excludedGroups)
        self.assertEqual(backend._identifyRow.call_count, 2)

    def test_send_is_blocked_across_chats_and_epochs(self):
        for adapter in (WeChatAdapter, VisualWeChatAdapter):
            backend = adapter(dict(readConfig(), deepseekApiKey="test"))
            backend.phoneWatches["A"] = core.PhoneWatch("A", "手机回复", 0)
            with self.subTest(adapter=adapter.__name__):
                self.assertFalse(backend.send("B", "待发送", active))
                self.assertIn("A", backend.phoneWatches)

    def test_unavailable_chat_remains_paused_until_verified(self):
        backend = WeChatAdapter(readConfig())
        watch = core.PhoneWatch("A", "手机回复", 0)
        backend.phoneWatches["A"] = watch
        session = Session("A", 0, "手机回复", False, None)
        backend.baseline = {}
        backend.mainRoot = Mock(return_value=(1, None))
        page = Mock()
        page.messageItemsWithDirection.return_value = (True, [(Mock(), "other", {}, None)])
        page.isMainPage.return_value = False
        backend._extractLatestSelf = Mock(return_value=("手机回复", None, ""))
        backend._otherSnapshot = Mock(return_value=None)
        backend.openChat = Mock(side_effect=[None, page])
        with patch("uia_adapter.getForegroundWindow"), patch("uia_adapter.suppressActivation", return_value=nullcontext()):
            backend._checkExpiredWatches([session], active, active)
            self.assertGreater(watch.deadline, time.monotonic())
            watch.deadline = 0
            backend._checkExpiredWatches([session], active, active)
            self.assertFalse(backend.phoneWatches)

        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        watch = core.PhoneWatch("A", "手机回复", 0)
        backend.phoneWatches["A"] = watch
        backend._locateConversationY = Mock(return_value=(None, None, None, 0, None))
        backend._checkExpiredWatches(None, None, None, active, active)
        self.assertIs(backend.phoneWatches["A"], watch)
        self.assertGreater(watch.deadline, time.monotonic())
        # 连续多次找不到（如未置顶会话被挤出首屏且 sessionScrollPages=0）后自动恢复，避免永久死锁
        watch.deadline = 0
        backend._checkExpiredWatches(None, None, None, active, active)
        self.assertNotIn("A", backend.phoneWatches)

    def test_vision_400_retries_without_extra_body_and_falls_back_to_main_model(self):
        cfg = dict(
            readConfig(),
            deepseekApiKey="test",
            deepseekModel="glm-5.4",
            disableThinking=False,
            visionModel="glm-5.3-flash",
            visionDisableThinking=True,
        )
        backend = VisualWeChatAdapter(cfg)
        err = _makeBadRequest({"type": "error", "error": {"type": "bad_request_error", "message": "thinking unsupported"}})
        okResp = _response("OK")

        # 1) 传 extra_body 报 400 -> 自动去掉 extra_body 重试成功
        backend.visionClient = Mock()
        backend.visionClient.chat.completions.create.side_effect = [err, okResp]
        res = backend._visionCreate([{"role": "user", "content": "hi"}], maxTokens=160)
        self.assertIs(res, okResp)
        calls = backend.visionClient.chat.completions.create.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIn("extra_body", calls[0].kwargs)
        self.assertNotIn("extra_body", calls[1].kwargs)

        # 2) visionModel 去 extra_body 后仍 400 -> 自动回退主模型 glm-5.4 成功
        backend.visionClient.chat.completions.create.reset_mock()
        backend.visionClient.chat.completions.create.side_effect = [err, err, okResp]
        res = backend._visionCreate([{"role": "user", "content": "hi"}], maxTokens=160)
        self.assertIs(res, okResp)
        calls = backend.visionClient.chat.completions.create.call_args_list
        self.assertEqual(calls[2].kwargs["model"], "glm-5.4")

    def test_format_api_error_extracts_nested_message(self):
        err = _makeBadRequest(
            {"type": "error", "error": {"type": "bad_request_error", "message": "unsupported parameter: thinking"}}
        )
        formatted = core.formatApiError(err)
        self.assertIn("bad_request_error", formatted)
        self.assertIn("unsupported parameter: thinking", formatted)

    def test_self_bubble_ink_fingerprint_survives_scroll_and_distinguishes_text(self):
        w, h = 400, 400
        green = (105, 236, 149)  # BGR of #95EC69
        ink = (20, 20, 20)

        def renderBubble(topY, strokeA=True):
            buf = _makeCapture(w, h)
            box = (180, topY, 320, topY + 46)
            _fillRect(buf, w, *box, green)
            if strokeA:
                _fillRect(buf, w, 200, topY + 14, 240, topY + 20, ink)
                _fillRect(buf, w, 250, topY + 14, 290, topY + 28, ink)
            else:
                _fillRect(buf, w, 200, topY + 24, 240, topY + 30, ink)
                _fillRect(buf, w, 260, topY + 12, 295, topY + 32, ink)
            return WindowCapture(0, 0, w, h, bytes(buf), 1.0, "test"), box

        cap1, box1 = renderBubble(280, strokeA=True)
        cap2, box2 = renderBubble(165, strokeA=True)  # 向上滚动 115px
        cap3, box3 = renderBubble(165, strokeA=False)  # 同尺寸不同内容（主人手机新发言）

        fp1 = _selfBubbleInkFingerprint(cap1, box1, 1.0)
        fp2 = _selfBubbleInkFingerprint(cap2, box2, 1.0)
        fp3 = _selfBubbleInkFingerprint(cap3, box3, 1.0)
        self.assertTrue(fp1)
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(fp1, fp3)

    def test_title_fingerprint_ignores_right_timestamp_changes(self):
        w, h = 360, 200
        layout = Layout(0, 0, w, h, 1.0, sessionLeft=60, sessionTop=60, splitterX=350, msgTopY=60, inputTopY=180, rowH=70, badgeX1=100, badgeX2=126)

        def renderRow(tsShift):
            buf = _makeCapture(w, h, bg=(240, 240, 240))
            # 左侧标题墨迹（固定）
            _fillRect(buf, w, 138, 74, 178, 88, (30, 30, 30))
            # 右侧时间戳墨迹（变化）
            _fillRect(buf, w, 250 + tsShift, 74, 276 + tsShift, 86, (120, 120, 120))
            return WindowCapture(0, 0, w, h, bytes(buf), 1.0, "test")

        fpA = _titleFingerprint(renderRow(0), layout, 60, 130)
        fpB = _titleFingerprint(renderRow(6), layout, 60, 130)
        self.assertTrue(fpA)
        self.assertEqual(fpA, fpB)

    def test_visual_ocr_failure_returns_none_instead_of_empty_watch(self):
        w, h = 400, 300
        buf = _makeCapture(w, h)
        _fillRect(buf, w, 220, 140, 320, 180, (105, 236, 149))
        cap = WindowCapture(0, 0, w, h, bytes(buf), 1.0, "test")
        layout = Layout(0, 0, w, h, 1.0, sessionLeft=40, sessionTop=40, splitterX=140, msgTopY=40, inputTopY=260)
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        backend._readSelfBubbleText = Mock(return_value="")
        res = backend._extractLatestSelfBubble("A", cap, layout, [(145, 175, "self")])
        self.assertIsNone(res)

    def test_visual_badge_vanished_triggers_global_phone_cooldown_and_ignores_bot_click(self):
        w, h = 360, 260
        layout = Layout(0, 0, w, h, 1.0, sessionLeft=60, sessionTop=60, splitterX=350, msgTopY=60, inputTopY=240, rowH=70, badgeX1=100, badgeX2=126)
        buf = _makeCapture(w, h, bg=(240, 240, 240))
        _fillRect(buf, w, 138, 74, 185, 88, (30, 30, 30))
        cap = WindowCapture(0, 0, w, h, bytes(buf), 1.0, "test")
        th = _titleFingerprint(cap, layout, 60, 130)
        self.assertTrue(th)

        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        backend._observeUnreadTitle(th, "张三")
        # 单帧漏检不能触发暂停，红点重现会重置连续帧计数。
        self.assertFalse(backend._detectVisualBadgeVanished(cap, layout, []))
        self.assertFalse(backend._detectVisualBadgeVanished(cap, layout, [Mock(titleHash=th)]))
        self.assertFalse(backend._detectVisualBadgeVanished(cap, layout, []))
        self.assertTrue(backend._detectVisualBadgeVanished(cap, layout, []))
        self.assertTrue(backend.isPhonePaused())
        self.assertFalse(backend.send("其他群", "测试", active))

        # 2) 本程序自己点击导致的红点消失 -> 不误判为手机在线
        backend2 = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        backend2._observeUnreadTitle(th, "张三")
        backend2._markBotTouched("张三", th)
        self.assertFalse(backend2._detectVisualBadgeVanished(cap, layout, []))
        self.assertFalse(backend2._detectVisualBadgeVanished(cap, layout, []))
        self.assertFalse(backend2.isPhonePaused())

    def test_visual_send_clears_draft_if_phone_replies_during_paste(self):
        w, h = 500, 400
        layout = Layout(0, 0, w, h, 1.0, sessionLeft=40, sessionTop=40, splitterX=180, msgTopY=60, inputTopY=300)
        chatBuf = _makeCapture(w, h)
        chatCap = WindowCapture(0, 0, w, h, bytes(chatBuf), 1.0, "test")
        pasteBuf = bytearray(chatBuf)
        _fillRect(pasteBuf, w, 210, 315, 320, 335, (30, 30, 30))  # 模拟粘贴进输入框
        pasteCap = WindowCapture(0, 0, w, h, bytes(pasteBuf), 1.0, "test")

        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        backend._captureAndLayout = Mock(
            side_effect=[
                (1, chatCap, layout),
                (1, chatCap, layout),
                (1, pasteCap, layout),
            ]
        )
        backend._locateConversationY = Mock(return_value=(100, chatCap, layout, 0, None))
        backend._clickInWindow = Mock()
        backend._sendCtrlV = Mock()
        backend._sendClearInput = Mock()
        backend._sendEnterKey = Mock()
        backend._park = Mock()
        backend._extractLatestSelfBubble = Mock(return_value=None)

        with patch("visual_adapter.setClipboardText", return_value=True), patch(
            "visual_adapter.scanMessageAvatars",
            side_effect=[[(120, 155, "other")], [(120, 155, "other"), (200, 235, "self")]],
        ):
            self.assertFalse(backend.send("A", "准备回复", active))
        backend._sendClearInput.assert_called_once()
        backend._sendEnterKey.assert_not_called()
        self.assertTrue(backend.isPhonePaused())

    def test_uia_muted_chat_does_not_false_trigger_and_multiline_matches(self):
        backend = WeChatAdapter(readConfig())
        backend.baseline = {}
        backend.mainShows = Mock(return_value=None)
        backend.findChatWindow = Mock(return_value=None)
        s1 = Session("某服务通知号", 0, "旧推送", False, None, muted=True)
        s2 = Session("某服务通知号", 0, "新推送来了", False, None, muted=True)
        backend._detectSessionPhoneActivity(s1, 100.0)
        backend._detectSessionPhoneActivity(s2, 101.0)
        self.assertFalse(backend.phoneWatches)

        backend.recordBotReply("A", "第一句\n第二句")
        self.assertTrue(backend._matchesBotPreview("A", "第一句 第二句"))
        self.assertTrue(backend._inputMatches("第一句\r\n第二句", "第一句\n第二句"))

    def test_similar_phone_reply_cannot_match_the_previous_bot_reply(self):
        backend = WeChatAdapter(readConfig())
        backend.recordBotReply("A", "我明天上午十点到车站")
        self.assertFalse(backend._isExpectedSelf("A", "我明天上午十点到车站不了", None, ""))
        backend.recordBotReply("A", "那我们下次再约")
        self.assertFalse(backend._isExpectedSelf("A", "我明天上午十点到车站", None, ""))

    def test_uia_history_is_baselined_but_new_self_interrupts(self):
        backend = WeChatAdapter(readConfig())
        backend.seedBotReplies({"A": "上次机器发的消息"})
        page = Mock()
        item = Mock(ClassName="mmui::ChatTextItemView", Name="旧的人工发言")
        incoming = Mock(ClassName="mmui::ChatTextItemView", Name="现在有空吗")
        rows = [(item, "self", {}, None), (incoming, "other", {}, None)]
        page.messageItemsWithDirection.return_value = True, rows
        self.assertEqual(backend.readTail(page, "A", 1, "friend")[0].text, incoming.Name)
        self.assertFalse(backend._hasUserRepliedInPage(page, "A"))
        item.Name = "新的人工发言"
        self.assertTrue(backend._hasUserRepliedInPage(page, "A"))
        self.assertIn("A", backend.phoneWatches)
        rows[0] = (item, "self", {}, datetime.now())
        self.assertEqual(backend.readTail(page, "B", 1, "friend"), [])
        self.assertIn("B", backend.phoneWatches)

    def test_uia_preview_change_alone_is_not_phone_activity(self):
        backend = WeChatAdapter(readConfig())
        backend.mainShows = Mock(return_value=None)
        backend.findChatWindow = Mock(return_value=None)
        backend.baseline = {}
        for count in (0, 2):
            for text in ("旧消息", "更新后的预览"):
                backend._detectSessionPhoneActivity(Session(str(count), count, text, False, None), 100)
        self.assertFalse(backend.phoneWatches)
        backend._detectSessionPhoneActivity(Session("2", 0, "更新后的预览", False, None), 101)
        self.assertFalse(backend._selfUpdatedSinceWatch(backend.phoneWatches["2"], "历史消息", None, ""))

    def test_visual_negative_cache_expires_and_string_false_is_false(self):
        cap, layout = _visualScene()
        row, = findUnreadRows(cap, layout)
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        backend._visionCreate = Mock(side_effect=[
            _response('{"name":"A","kind":"friend","unread":"false","mention":"false"}'),
            _response('{"name":"A","kind":"friend","unread":true,"mention":false}'),
        ])
        with patch("visual_adapter.time.monotonic", return_value=100) as clock:
            meta = backend._identifyRow(cap, layout, row)
            self.assertFalse(meta["unread"] or meta["mention"])
            self.assertNotIn(row.titleHash, backend.titleIdentityCache)
            clock.return_value = 131
            self.assertTrue(backend._identifyRow(cap, layout, row)["unread"])
        self.assertEqual(backend.titleIdentityCache[row.titleHash]["name"], "A")

    def test_vision_empty_reply_retries_and_gateway_denial_stops_all_rows(self):
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        error = InternalServerError("blocked", response=httpx.Response(567, request=httpx.Request(
            "POST", "https://example.test")), body="<html>请求已被站点的安全策略拦截</html>")
        backend._visionRequest = Mock(side_effect=[_response(""), _response("OK"), error])
        with patch("visual_adapter.time.sleep"):
            self.assertEqual(backend._visionCreate([], 100).choices[0].message.content, "OK")
            with self.assertRaises(InternalServerError):
                backend._visionCreate([], 100)
            with self.assertRaises(RuntimeError):
                backend._visionCreate([], 100)
        self.assertEqual(backend._visionRequest.call_count, 3)
        self.assertIn("HTTP 567", core.formatApiError(error))
        self.assertNotIn("<html>", core.formatApiError(error))

    def test_visual_stale_unread_position_is_not_clicked(self):
        cap, layout = _visualScene()
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test", privateChats=["A"]))
        backend._identifyRow = Mock(return_value=dict(name="A", kind="friend", unread=True, mention=False, preview="hi"))
        backend._clickInWindow = Mock()
        blank = WindowCapture(0, 0, cap.width, cap.height, bytes(len(cap.pixels)), 1.0, "test")
        backend._captureAndLayout = Mock(side_effect=[(1, cap, layout), (1, blank, layout)])
        self.assertEqual(backend.poll(lambda _: True, active), [])
        backend._clickInWindow.assert_not_called()

    def test_title_requires_name_and_literal_member_count(self):
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        cap, layout = _visualScene()
        backend._readLocal = Mock(side_effect=["小林（23）", "小林", "小琳", "小林…", None])
        backend._visionCreate = Mock(return_value=_response('{"isGroup": true}'))
        for expected in ("group", "friend", None, None, None):
            self.assertEqual(backend._verifyChatKindFromTitleBar(cap, layout, "小林"), expected)
        backend._visionCreate.assert_called_once()

    def test_local_row_and_title_can_bypass_gateway(self):
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        cap, layout = _visualScene()
        row, = findUnreadRows(cap, layout)
        row.badgeConfirmed = True
        backend._readLocal = Mock(side_effect=[("小林", "你好"), "小林"])
        backend._visionCreate = Mock()
        meta = backend._identifyRow(cap, layout, row)
        self.assertEqual(meta["name"], "小林")
        self.assertTrue(meta["unread"])
        self.assertEqual(backend._verifyChatKindFromTitleBar(cap, layout, meta["name"]), "friend")
        backend._visionCreate.assert_not_called()

    @unittest.skipUnless(Path("C:/Windows/Fonts/msyh.ttc").is_file(), "需要微软雅黑字体")
    def test_local_ocr_on_rendered_wechat_text(self):
        from PIL import Image, ImageDraw, ImageFont
        from local_ocr import LocalOCR

        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        backend._localReader = LocalOCR()
        backend._visionCreate = Mock(side_effect=AssertionError("不应调用远程接口"))
        layout = Layout(0, 0, 960, 700, 1, 60, 60, 320, 70, 560, 72, 104, 130)
        for name, header, kind in (("小林同学", "小林同学", "friend"),
                                   ("周末读书群", "周末读书群 (23)", "group")):
            im = Image.new("RGB", (960, 700), "#f4f4f4")
            draw = ImageDraw.Draw(im)
            draw.rectangle((72, 74, 114, 116), fill="#465870")
            draw.ellipse((106, 70, 122, 86), fill="#fa5151")
            draw.text((129, 68), name, fill="#141414", font=ImageFont.truetype("msyh.ttc", 15))
            draw.text((263, 69), "14:46", fill="#aaa", font=ImageFont.truetype("msyh.ttc", 12))
            draw.text((129, 99), "周日有空吗", fill="#999", font=ImageFont.truetype("msyh.ttc", 13))
            draw.text((338, 24), header, fill="#222", font=ImageFont.truetype("msyh.ttc", 18))
            cap = WindowCapture(0, 0, 960, 700, im.convert("RGBA").tobytes("raw", "BGRA"), 1, "test")
            row, = findUnreadRows(cap, layout)
            self.assertTrue(row.badgeConfirmed)
            self.assertEqual(backend._identifyRow(cap, layout, row)["name"], name)
            self.assertEqual(backend._verifyChatKindFromTitleBar(cap, layout, name), kind)
        backend._visionCreate.assert_not_called()

    def test_local_ocr_missing_uses_remote_path(self):
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        cap, layout = _visualScene()
        row, = findUnreadRows(cap, layout)
        row.badgeConfirmed = True
        backend._visionCreate = Mock(return_value=_response(
            '{"name":"小林","kind":"friend","unread":true,"mention":false,"preview":"你好"}'))
        with patch.dict("sys.modules", {"local_ocr": None}):
            self.assertEqual(backend._identifyRow(cap, layout, row)["source"], "视觉接口")
        backend._visionCreate.assert_called_once()

    def test_changed_header_blocks_paste(self):
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        backend._syncEpoch(active)
        cap, layout = _visualScene()
        backend._readKinds["小林"] = "friend"
        backend._captureAndLayout = Mock(return_value=(1, cap, layout))
        backend._locateConversationY = Mock(return_value=(100, cap, layout, 0, None))
        backend._clickInWindow = Mock()
        backend._park = Mock()
        backend._readLocal = Mock(return_value="小琳")
        with patch("visual_adapter.time.sleep"), patch("visual_adapter.setClipboardText") as clipboard:
            self.assertFalse(backend.send("小林", "草稿", active))
            clipboard.assert_not_called()

    def test_visual_send_rechecks_target_after_location(self):
        cap, layout = _visualScene()
        row, = findUnreadRows(cap, layout)
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        backend.titleIdentityCache[row.titleHash] = {"name": "A", "kind": "friend"}
        blank = WindowCapture(0, 0, cap.width, cap.height, bytes(len(cap.pixels)), 1.0, "test")
        backend._captureAndLayout = Mock(side_effect=[(1, cap, layout), (1, blank, layout)])
        backend._clickInWindow = Mock()
        self.assertFalse(backend.send("A", "草稿", active))
        backend._clickInWindow.assert_not_called()

    def test_gateway_pause_keeps_phone_monitor_active_and_does_not_open_unread(self):
        backend = WeChatAdapter(readConfig())
        backend._syncEpoch(active)
        backend.baseline = {}
        backend.replyResumeAt = time.monotonic() + 60
        backend.phoneObservations["A"] = (1, "old")
        backend.sessions = Mock(return_value=[
            Session("A", 0, "old", False, None), Session("B", 1, "new", False, None),
        ])
        backend.openChat = Mock()
        self.assertEqual(backend.poll(lambda _: True, active), [])
        self.assertIn("A", backend.phoneWatches)
        backend.openChat.assert_not_called()
        self.assertNotIn("B", backend.baseline)

    def test_visual_new_self_after_history_baseline_pauses_all(self):
        cap, layout = _visualScene()
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test", privateChats=["A"]))
        backend._captureAndLayout = Mock(return_value=(1, cap, layout))
        backend._identifyRow = Mock(return_value=dict(name="A", kind="friend", unread=True, mention=False, preview="hi"))
        backend._clickInWindow = Mock()
        backend._park = Mock()
        backend._verifyChatKindFromTitleBar = Mock(return_value="friend")
        backend._extractLatestSelfBubble = Mock(side_effect=[
            ("", "old", None, ""), ("手机回复", "new", None, ""),
        ])
        with patch("visual_adapter.time.sleep"):
            self.assertEqual(len(backend.poll(lambda _: True, active)), 1)
            self.assertEqual(backend.poll(lambda _: True, active), [])
        self.assertEqual(backend.phoneWatches["A"].watchedSelf, "手机回复")
        self.assertFalse(backend.send("B", "草稿", active))

    def test_unreadable_page_blocks_submission(self):
        backend = WeChatAdapter(readConfig())
        page = Mock()
        page.messageItemsWithDirection.return_value = (False, [])
        self.assertTrue(backend._hasUserRepliedInPage(page, "A"))

    def test_mobile_read_extends_watch_with_unchanged_preview(self):
        backend = WeChatAdapter(readConfig())
        backend.baseline = {}
        watch = core.PhoneWatch("A", "手机回复", 100)
        backend.phoneWatches["A"] = watch
        for unread, now in ((1, 90), (0, 99), (0, 100)):
            backend._detectSessionPhoneActivity(Session("A", unread, "同一条消息", False, None), now)
        self.assertEqual(watch.deadline, 99 + backend.phoneWatchSeconds)


class ReplyLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_interruption_during_empty_reply_retry(self):
        client = Mock()
        client.chat.completions.create = AsyncMock(return_value=_response(""))
        with patch("core.asyncio.sleep", new=AsyncMock()):
            reply = await core.requestReply(client, readConfig(), [], Mock(side_effect=[True, False]))
        self.assertIsNone(reply)
        client.chat.completions.create.assert_awaited_once()

    async def test_visual_unread_to_mock_submission_after_blank_frame_and_old_self(self):
        config = dict(readConfig(), deepseekApiKey="test", privateChats=["A"], bufferSeconds=0,
                      pollSeconds=0.005, minSendDelay=0, maxSendDelay=0, sessionScrollPages=0)
        with patch("visual_adapter.OpenAI"):
            backend = VisualWeChatAdapter(config)
        cap, layout = _visualScene()
        blank = WindowCapture(0, 0, cap.width, cap.height, bytes(len(cap.pixels)), 1.0, "test")
        frames = iter([cap, cap, blank, cap])
        backend._captureAndLayout = Mock(side_effect=lambda: (1, next(frames, blank), layout))
        backend._visionRequest = Mock(return_value=_response(
            '{"name":"A","kind":"friend","unread":true,"mention":false,"preview":"你好"}'))
        backend._verifyChatKindFromTitleBar = Mock(return_value="friend")
        backend._park = Mock()
        backend._clickInWindow = Mock()
        sent = asyncio.Event()
        backend.send = Mock(return_value=True)
        db = Mock(path=Path("unused.db"))
        db.latestAssistantMessages.return_value = {"A": "旧的机器回复"}
        db.recentMessages.return_value = []
        db.formatProfilePrompt.return_value = ""
        db.appendTurn.side_effect = lambda *args: sent.set()
        client = Mock()
        client.chat.completions.create = AsyncMock(return_value=_response("你好呀"))
        with patch("core.startRemoteProfileSync", return_value=None), patch("visual_adapter.time.sleep"):
            loop = asyncio.create_task(core.runLoop(config, backend, lambda: (100, 1), client, db=db))
            try:
                await asyncio.wait_for(sent.wait(), 2)
                self.assertFalse(backend.isPhonePaused())
                backend._visionRequest.assert_called_once()
                backend._clickInWindow.assert_called_once()
                self.assertEqual(backend.send.call_args.args[:2], ("A", "你好呀"))
                db.appendTurn.assert_called_once_with("A", "你好", "你好呀")
            finally:
                loop.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await loop

    async def test_phone_activity_discards_other_chats_pending_reply(self):
        config = readConfig()
        config.update(whitelistEnabled=False, blacklistEnabled=False, privateChats=[], groupChats=[],
                      onlyWhenPcIdle=False, pollSeconds=0.005, bufferSeconds=0)
        db = Mock(path=Path("unused.db"))
        db.recentMessages.return_value = []
        db.formatProfilePrompt.return_value = ""
        backend = Mock(phoneWatches={}, usesSyntheticInput=False)
        started = asyncio.Event()
        cancelled = asyncio.Event()
        resumed = asyncio.Event()

        async def reply(*args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        message = core.Message("B", "B", "测试消息", 1, "friend")

        def poll(*args):
            if cancelled.is_set():
                backend.phoneWatches.clear()
                resumed.set()
                return []
            if started.is_set():
                backend.phoneWatches["A"] = core.PhoneWatch("A", "手机回复", 0)
                return [core.Message("C", "C", "同一批消息", 2, "friend")]
            return [message]

        backend.poll.side_effect = poll
        with patch("core.startRemoteProfileSync", return_value=None), patch("core.requestReply", new=AsyncMock(side_effect=reply)) as model:
            loop = asyncio.create_task(core.runLoop(config, backend, lambda: (100, 1), None, db=db))
            try:
                await asyncio.wait_for(resumed.wait(), 2)
                model.assert_awaited_once()
                backend.send.assert_not_called()
                db.appendTurn.assert_not_called()
            finally:
                loop.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await loop

    async def test_phone_cooldown_blocks_replies_in_core_loop(self):
        config = readConfig()
        config.update(whitelistEnabled=False, blacklistEnabled=False, privateChats=[], groupChats=[],
                      onlyWhenPcIdle=False, pollSeconds=0.005, bufferSeconds=0)
        db = Mock(path=Path("unused.db"))
        db.recentMessages.return_value = []
        db.formatProfilePrompt.return_value = ""
        backend = Mock(phoneWatches={}, phoneCooldownUntil=time.monotonic() + 60.0, usesSyntheticInput=True)
        done = asyncio.Event()

        def poll(*args):
            done.set()
            return [core.Message("B", "B", "测试消息", 1, "friend")]

        backend.poll.side_effect = poll
        with patch("core.startRemoteProfileSync", return_value=None), patch("core.requestReply", new=AsyncMock()) as model:
            loop = asyncio.create_task(core.runLoop(config, backend, lambda: (100, 1), None, db=db))
            try:
                await asyncio.wait_for(done.wait(), 2)
                await asyncio.sleep(0.05)
                model.assert_not_awaited()
                backend.send.assert_not_called()
            finally:
                loop.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await loop

    async def test_group_mention_followup_text_merged_and_non_mention_other_filtered(self):
        config = dict(
            readConfig(),
            deepseekApiKey="test",
            groupChats=["示例干饭群"],
            alwaysReplyGroups=[],
            groupNicknames={"示例干饭群": "TestBot"},
            whitelistEnabled=False,
            blacklistEnabled=False,
            onlyWhenPcIdle=False,
            pollSeconds=0.005,
            bufferSeconds=0.03,
            minSendDelay=0,
            maxSendDelay=0,
        )
        db = Mock(path=Path("unused.db"))
        db.recentMessages.return_value = []
        db.formatProfilePrompt.return_value = ""
        done = asyncio.Event()
        db.appendTurn.side_effect = lambda *args: done.set()
        backend = Mock(phoneWatches={}, phoneCooldownUntil=0.0, usesSyntheticInput=False)
        batches = iter([
            [
                core.Message("示例干饭群", "avatar:1", "@TestBot", 1, "group", senderName="王五"),
                core.Message("示例干饭群", "avatar:1", "中午去吃麻辣烫吗", 2, "group", senderName="王五"),
                core.Message("示例干饭群", "avatar:2", "路过哈哈", 3, "group", senderName="路人"),
            ],
        ])
        backend.poll.side_effect = lambda *args: next(batches, [])
        backend.send.return_value = True
        client = Mock()
        client.chat.completions.create = AsyncMock(return_value=_response("走起"))
        with patch("core.startRemoteProfileSync", return_value=None):
            loop = asyncio.create_task(core.runLoop(config, backend, lambda: (100, 1), client, db=db))
            try:
                await asyncio.wait_for(done.wait(), 2)
                sentMsgs = client.chat.completions.create.await_args.kwargs["messages"]
                userText = sentMsgs[-1]["content"]
                self.assertIn("中午去吃麻辣烫吗", userText)
                self.assertNotIn("路过哈哈", userText)
            finally:
                loop.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await loop

    async def test_api_outage_retries_opened_batch_before_consuming_new_unread(self):
        config = dict(
            readConfig(),
            deepseekApiKey="test",
            privateChats=["A"],
            whitelistEnabled=False,
            blacklistEnabled=False,
            onlyWhenPcIdle=False,
            pollSeconds=0.005,
            bufferSeconds=0,
            minSendDelay=0,
            maxSendDelay=0,
        )
        db = Mock(path=Path("unused.db"))
        db.recentMessages.return_value = []
        db.formatProfilePrompt.return_value = ""
        done = asyncio.Event()
        db.appendTurn.side_effect = lambda *args: done.set()
        backend = Mock(phoneWatches={}, phoneCooldownUntil=0.0, usesSyntheticInput=True, replyResumeAt=0.0)
        firstBatch = [core.Message("A", "A", "第一条已消红点的消息", 1, "friend")]
        polledDuringOutage = []

        def poll(*args):
            nonlocal firstBatch
            if firstBatch:
                out, firstBatch = firstBatch, []
                return out
            if backend.replyResumeAt > time.monotonic():
                polledDuringOutage.append("frozen")
            return []

        backend.poll.side_effect = poll
        backend.send.return_value = True
        err567 = InternalServerError(
            "blocked",
            response=httpx.Response(567, request=httpx.Request("POST", "https://example.test")),
            body="<html>请求已被站点的安全策略拦截</html>",
        )
        client = Mock()
        client.chat.completions.create = AsyncMock(side_effect=[err567, _response("恢复后的回复")])
        with patch("core.startRemoteProfileSync", return_value=None), patch("core.apiBackoffSeconds", return_value=0.03):
            loop = asyncio.create_task(core.runLoop(config, backend, lambda: (100, 1), client, db=db))
            try:
                await asyncio.wait_for(done.wait(), 2)
                self.assertTrue(polledDuringOutage)
                backend.send.assert_called_once()
                self.assertEqual(backend.send.call_args.args[:2], ("A", "恢复后的回复"))
            finally:
                loop.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await loop


class AuditRegressionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("visual_adapter.OpenAI"))

    def test_local_ocr_fuzzy_truncated_and_fullwidth_colon_classification(self):
        cfg = dict(
            readConfig(),
            deepseekApiKey="test",
            privateChats=[],
            groupChats=["示例常驻群A", "示例超长名称好友聊天群", "示例常驻群B", "示例干饭群"],
            alwaysReplyGroups=["示例常驻群A", "示例常驻群B", "示例超长名称好友聊天群"],
            whitelistEnabled=False,
            blacklistEnabled=False,
        )
        backend = VisualWeChatAdapter(cfg)
        cap, layout = _visualScene()
        row, = findUnreadRows(cap, layout)
        row.badgeConfirmed = True

        # 1) 形近字 "平饭" -> 自动归并到 "示例干饭群"，绝不拉黑进 _excludedGroups
        backend._readLocal = Mock(return_value=("示例平饭群", "[有人@我]王五：@TestBot 约饭"))
        row.hasRedMention = True
        row.rowHash = "r1"
        meta1 = backend._identifyRow(cap, layout, row)
        self.assertEqual(meta1["name"], "示例干饭群")
        self.assertEqual(meta1["kind"], "group")
        self.assertTrue(meta1["mention"])
        self.assertFalse(backend._excludedGroups)

        # 2) 窄栏截断 + 时间戳残片 "示例超长名称好友1." -> 自动归并到 "示例超长名称好友聊天群"
        backend._readLocal = Mock(return_value=("示例超长名称好友1.", "[2条]李四：冲冲冲"))
        row.hasRedMention = False
        row.rowHash = "r2"
        meta2 = backend._identifyRow(cap, layout, row)
        self.assertEqual(meta2["name"], "示例超长名称好友聊天群")
        self.assertEqual(meta2["kind"], "group")

        # 3) 全角冒号无空格非白名单群 -> 准确识别为 group 并在不点开的情况下直接过滤
        self.assertEqual(core.extractPreviewSender("[3条 群友甲：晚上吃啥"), "群友甲")
        backend._readLocal = Mock(return_value=("示例家庭群", "[3条 群友甲：晚上吃啥"))
        row.rowHash = "r3"
        backend._clickInWindow = Mock()
        backend._processUnreadRows(1, cap, layout, [row], lambda _: True, active)
        backend._clickInWindow.assert_not_called()
        self.assertIn(row.titleHash, backend._excludedGroups)

    def test_vision_backoff_does_not_paralyze_local_ocr_or_send_locating(self):
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        cap, layout = _visualScene()
        buf = bytearray(cap.pixels)
        _fillRect(buf, cap.width, 140, 147, 205, 162, (35, 35, 35))
        cap = WindowCapture(0, 0, cap.width, cap.height, bytes(buf), 1.0, "test")
        backend._visionResumeAt = time.monotonic() + 60.0
        backend._readLocal = Mock(side_effect=[
            None,
            ("示例常驻群A", "张三：在吗"),
        ])
        backend._visionCreate = Mock(side_effect=AssertionError("退避期不应调用远程视觉接口"))
        foundY = backend._findConversationInCurrentPage(cap, layout, "示例常驻群A")
        self.assertIsNotNone(foundY)
        self.assertTrue(any(v["name"] == "示例常驻群A" for v in backend.titleIdentityCache.values()))
        self.assertFalse(backend._rowFailBackoff)

    def test_service_account_menu_bar_excluded_when_private_chats_empty(self):
        cfg = dict(readConfig(), deepseekApiKey="test", privateChats=[], whitelistEnabled=False, blacklistEnabled=False)
        backend = VisualWeChatAdapter(cfg)
        cap, layout = _visualScene()
        serviceLayout = Layout(
            layout.ox, layout.oy, layout.cw, layout.ch, layout.scale,
            layout.sessionLeft, layout.sessionTop, layout.splitterX,
            layout.msgTopY, layout.inputTopY, layout.rowH, layout.badgeX1, layout.badgeX2,
            isServiceMenu=True,
        )
        row, = findUnreadRows(cap, layout)
        backend._identifyRow = Mock(return_value={"name": "某服务通知号", "kind": "friend", "unread": True, "mention": False, "preview": "通知"})
        backend._captureAndLayout = Mock(side_effect=[(1, cap, layout), (1, cap, serviceLayout)])
        backend._verifyChatKindFromTitleBar = Mock(return_value="friend")
        backend._clickInWindow = Mock()
        backend._park = Mock()
        with patch("visual_adapter.time.sleep"):
            msgs, _ = backend._processUnreadRows(1, cap, layout, [row], lambda _: True, active)
        self.assertEqual(msgs, [])
        self.assertIn(row.titleHash, backend._excludedGroups)

    def test_baselined_historical_sticker_shift_does_not_false_pause(self):
        backend = VisualWeChatAdapter(dict(readConfig(), deepseekApiKey="test"))
        sig = tuple([120] * 48)
        backend.acknowledgedSelf["A"] = ("", "old_fp", sig, "")
        self.assertTrue(backend._isExpectedSelf("A", "[表情包：狗头]", "shifted_fp", sig, ""))
        diffSig = tuple([200] * 48)
        self.assertFalse(backend._isExpectedSelf("A", "[表情包：另一个]", "shifted_fp", diffSig, ""))
        self.assertFalse(backend._isExpectedSelf("A", "手机新发的文字", "shifted_fp", sig, ""))

    def test_uia_refer_voice_and_card_items_and_stashed_followup_send(self):
        backend = WeChatAdapter(readConfig())
        page = Mock()
        page.lastCapture = None
        page.lastListRect = None
        rows = [
            (Mock(ClassName="mmui::ChatBubbleReferItemView", Name="@TestBot 引用回复正文"), "other", {}, None),
            (Mock(ClassName="mmui::ChatVoiceItemView", Name='语音5"秒 你好呀'), "other", {}, None),
            (Mock(ClassName="mmui::ChatBubbleItemView", Name="[链接] 系统通知"), "other", {}, None),
        ]
        msgs = backend._messagesFromRows(page, "测试好友", rows, "friend")
        self.assertEqual(len(msgs), 3)
        self.assertIn("引用回复正文", msgs[0].text)
        self.assertTrue(msgs[1].text.startswith("[语音消息]"))
        self.assertIn("[链接]", msgs[2].text)

        # 发送期间暂存了新消息时，下一轮发送不应因助手上一条 self 气泡而自锁；但若手机发出新消息仍须拦截
        backend.recordBotReply("测试好友", "第一句回复")
        backend._stashedAfterBotSend.add("测试好友")
        selfBotRow = (Mock(ClassName="mmui::ChatTextItemView", Name="第一句回复"), "self", {}, None)
        page.messageItemsWithDirection.return_value = (True, [rows[0], selfBotRow])
        self.assertFalse(backend._hasUserRepliedInPage(page, "测试好友", allowTrailingBotSelf=True))
        self.assertTrue(backend._hasUserRepliedInPage(page, "测试好友", allowTrailingBotSelf=False))
        phoneSelfRow = (Mock(ClassName="mmui::ChatTextItemView", Name="我自己在手机回了"), "self", {}, None)
        page.messageItemsWithDirection.return_value = (True, [rows[0], phoneSelfRow])
        self.assertTrue(backend._hasUserRepliedInPage(page, "测试好友", allowTrailingBotSelf=True))
        self.assertIn("测试好友", backend.phoneWatches)

    def test_memory_db_does_not_resurrect_deleted_profile_from_stale_local_json(self):
        import json
        import tempfile
        from memory_db import MemoryDB

        with tempfile.TemporaryDirectory() as tmp:
            dbPath = Path(tmp) / "contacts.db"
            jsonPath = Path(tmp) / "profiles.json"
            jsonPath.write_text(
                json.dumps({"旧对象": {"relation": "同学", "style": "礼貌", "notes": "", "updated_at": "2026-12-09 10:00:00"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            db1 = MemoryDB(path=dbPath, jsonPath=jsonPath)
            self.assertIsNotNone(db1.getProfile("旧对象"))
            # 模拟服务器后台线程从 GitHub 同步删除了 "旧对象"（mirror=False，磁盘 profiles.json 未改动）
            db1.importFromDict({}, replaceAll=True, mirror=False)
            self.assertIsNone(db1.getProfile("旧对象"))
            # 模拟服务器重启进程：未改动的旧 profiles.json 不得复活已删除对象
            db2 = MemoryDB(path=dbPath, jsonPath=jsonPath)
            self.assertIsNone(db2.getProfile("旧对象"))
            # 若磁盘 profiles.json 确实发生新变更（如 git pull），则正常导入新内容
            jsonPath.write_text(
                json.dumps({"新对象": {"relation": "好友", "style": "随意", "notes": "", "updated_at": "2026-12-13 10:00:00"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            db3 = MemoryDB(path=dbPath, jsonPath=jsonPath)
            self.assertIsNotNone(db3.getProfile("新对象"))

    def test_excluded_group_phone_read_pauses_globally_without_opening_chat_on_expiry(self):
        from uia_adapter import parseSession

        # 1) [群公告] / [微信红包] 前缀不得导致 [N条] 未读数漏解析为 0 而误报手机在线
        ctrl = Mock(
            AutomationId="session_item_示例同学群",
            Name="示例同学群\n[微信红包] [3条] 同学甲: [微信红包]\n15:55\n消息免打扰\n",
        )
        parsed = parseSession(ctrl)
        self.assertEqual(parsed.unread, 3)
        self.assertIn("[微信红包]", parsed.preview)

        # 2) 非白名单群「示例同学群」真正在手机端已读清零时：全局暂停 120s，但到期绝不调用 openChat 点开该群消新未读
        cfg = dict(readConfig(), groupChats=["示例常驻群A"], privateChats=[])
        backend = WeChatAdapter(cfg)
        backend._syncEpoch(active)
        backend.baseline = {}
        backend.openChat = Mock()

        backend._detectSessionPhoneActivity(Session("示例同学群", 2, "同学甲: 哈哈", False, None), 10.0)
        backend._detectSessionPhoneActivity(Session("示例同学群", 0, "同学甲: 哈哈", False, None), 12.0)
        self.assertIn("示例同学群", backend.phoneWatches)
        self.assertFalse(backend.send("示例常驻群A", "测试回复", active))

        # 模拟 120s 到期时「示例同学群」又收到了 4 条新未读
        backend.phoneWatches["示例同学群"].deadline = 0.0
        newSessions = [Session("示例同学群", 4, "同学乙: 新消息", False, None)]
        resumed = backend._checkExpiredWatches(newSessions, lambda _: True, active)
        self.assertEqual(resumed, [])
        self.assertNotIn("示例同学群", backend.phoneWatches)
        backend.openChat.assert_not_called()


if __name__ == "__main__":
    unittest.main()
