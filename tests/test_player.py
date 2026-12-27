"""离线验证指令、模型工具、媒体交付。仅使用合成的媒体与模拟事件。"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer
from aiohttp.web import Application

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
api = import_module(f"{ROOT.name}.parser")
player = import_module(f"{ROOT.name}.player")
media = import_module(f"{ROOT.name}.media")
ai = import_module(f"{ROOT.name}.understanding")
BV = "BV1xx411c7mD"
BV2 = "BV1xx411c7mE"
URL = f"https://www.bilibili.com/video/{BV}"
ROWS = [
    dict(id=bv, title=f"样例 {i}", author="虚拟乐队", duration="1:00", page=1)
    for i, bv in enumerate([BV, BV2], 1)
]


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = api.BilibiliClient({})
        self.addAsyncCleanup(self.client.aclose)

    async def test_plain_search_titles(self):
        self.client.api = AsyncMock(
            return_value={
                "result": [
                    {"bvid": BV, "title": "<em>浪</em>&amp;海", "author": "测试"},
                    {"bvid": BV, "title": "重复"},
                    {"bvid": "invalid"},
                ]
            }
        )
        result = await self.client.search("  海  浪  ", 2)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["title"], "浪&海")
        self.assertEqual(self.client.api.await_args.args[1]["page"], 2)
        self.assertEqual(self.client.api.await_args.args[1]["keyword"], "海 浪")

    async def test_reject_empty_or_long(self):
        self.client.api = AsyncMock(return_value={})
        for q in ["", "a" * 101]:
            with self.assertRaises(api.BiliError):
                await self.client.search(q)
        self.client.api.assert_not_called()
        with self.assertRaises(api.BiliError):
            await self.client.search("未命中")

    async def test_search_api_errors_and_real_empty(self):
        for code, data, expected in [
            (0, {"v_voucher": "private-fixture"}, "verification"),
            (-352, None, "verification"),
            (-101, None, "login"),
            (-412, None, "restricted"),
            (0, {"result": []}, "empty"),
            (0, {"numResults": 0, "result": None}, "empty"),
            (0, {"result": [{"id": 1}]}, "search_data"),
            (0, {}, "search_data"),
        ]:
            with self.subTest(expected=expected):
                body = json.dumps({"code": code, "data": data}).encode()
                self.client.fetch = AsyncMock(return_value=(body, "", "application/json"))
                with self.assertRaises(api.BiliError) as caught:
                    await self.client.search("海浪")
                self.assertEqual(caught.exception.code, expected)
                self.assertNotIn("private-fixture", str(caught.exception))

    async def test_chinese_subtitle_track_only(self):
        self.client.api = AsyncMock(
            return_value={
                "subtitle": {
                    "subtitles": [
                        {"lan": "en", "subtitle_url": "//i.hdslb.com/en"},
                        {"lan": "zh-CN", "subtitle_url": "//i.hdslb.com/zh"},
                    ]
                }
            }
        )
        self.client.fetch = AsyncMock(
            return_value=(b'{"body":[{"from":65.7,"content":"wave"}]}', "", "")
        )
        self.assertEqual(await self.client.subtitles({"bvid": BV, "cid": 2}), "[01:05] wave")
        self.client.fetch.assert_awaited_once_with("https://i.hdslb.com/zh", media=True)

    async def test_subtitle_url_validation(self):
        self.client.api = AsyncMock(
            return_value={
                "subtitle": {
                    "subtitles": [{"lan": "zh-CN", "subtitle_url": "https://invalid.example/test"}]
                }
            }
        )
        with self.assertRaises(api.BiliError):
            await self.client.subtitles({"bvid": BV, "cid": 2})


class PlayerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with patch.dict(os.environ, ASTRBOT_ROOT=tmp.name):
            self.mod = import_module(f"{ROOT.name}.main")
        self.ctx = Mock()
        self.gen = AsyncMock(return_value=SimpleNamespace(text="先蓝后黄。"))
        self.provider = Mock()
        self.provider.meta.return_value.type = "googlegenai_chat_completion"
        self.provider.get_model.return_value = "test-gemini"
        self.provider.client.models.generate_content = self.gen
        self.ctx.get_using_provider_async = AsyncMock(return_value=self.provider)
        self.ctx.get_provider_by_id.return_value = self.provider
        with patch.object(self.mod.StarTools, "get_data_dir", return_value=self.root):
            self.p = self.mod.BilibiliPlugin(
                self.ctx, dict(arbiter=False, send_card=False, media_origin="http://local.invalid")
            )
        self.addAsyncCleanup(self.p.terminate)
        self.p.client.search = AsyncMock(return_value=ROWS)
        self.p.client.subtitles = AsyncMock(return_value="[00:00] 海浪")
        self.p.client.info = AsyncMock(
            side_effect=lambda ref: dict(
                bvid=ref["id"],
                cid=5,
                title="样例",
                page=ref["page"],
                pages=3,
                author="测试",
                duration=60,
                url=URL,
                description="海边",
            )
        )
        (self.root / "sample").write_bytes(b"media sample")
        self.p.store.acquire = AsyncMock(
            return_value={"token": "mock", "size": 12, "path": str(self.root / "sample")}
        )

    def event(self, text, sender="viewer", group="100", quote=None):
        msg = [self.mod.Plain(text)]
        if quote:
            msg.insert(0, self.mod.Reply(id="test", message_str=quote))
        event = Mock(
            message_obj=SimpleNamespace(message=msg, raw_message={}), unified_msg_origin="test"
        )
        event.get_message_str.return_value = text
        event.get_platform_name.return_value = "aiocqhttp"
        event.get_group_id.return_value = group
        event.get_sender_id.return_value = sender
        event.get_self_id.return_value = "bot"
        event.bot.api.call_action = AsyncMock()
        event.send = AsyncMock()
        extras = {}
        event.set_extra.side_effect = extras.__setitem__
        event.get_extra.side_effect = extras.get
        return event

    async def command(self, *args, **kwargs):
        e = self.event(*args, **kwargs)
        await self.p.on_group_message(e)
        return e

    async def forward(self, bvid=BV, page=2, receipt=None):
        self.p.config["send_card"] = True
        image = self.mod.Image.fromBytes(b"synthetic-card")
        self.p._build_card = AsyncMock(return_value=image)
        e = self.event(f"{bvid} {page}", sender="poster")
        e.bot.api.call_action.return_value = (
            {"message_id": -21, "forward_id": "fid"} if receipt is None else receipt
        )
        await self.p.on_group_message(e)
        return e

    def reply(self, text, *, group="100", bot="bot", author="bot", msg="-21", fid="fid"):
        e = self.event(text, sender="other", group=group)
        e.get_self_id.return_value = bot
        chain = [self.mod.Forward(id=fid)] if fid else []
        e.message_obj.message.insert(
            0,
            self.mod.Reply(
                id=msg, sender_id=author, time=1, chain=chain, message_str="[Forward Message]"
            ),
        )
        e.message_str = text
        return e

    async def test_forward_cross_user_and_astrbot_quoted_image(self):
        from astrbot.core.astr_agent_runtime.main_agent.request import collect_initial_request
        from astrbot.core.utils.quoted_message_parser import extract_quoted_message_text

        posted = await self.forward()
        posted.send.assert_not_called()
        posted.bot.api.call_action.assert_awaited_once()
        args = posted.bot.api.call_action.await_args
        self.assertEqual(args.args, ("send_group_forward_msg",))
        self.assertEqual(args.kwargs["group_id"], "100")
        self.assertEqual(args.kwargs["self_id"], "bot")
        self.assertEqual(
            [n["data"]["content"][0]["type"] for n in args.kwargs["messages"]], ["image", "video"]
        )

        # The second user has no player session. Re-open the index as on reload.
        self.p.player.sessions.clear()
        self.p.forwards = self.mod.ForwardCache(self.root)
        e = self.reply("这个挺有意思")
        await self.p.on_group_message(e)
        e.stop_event.assert_not_called()
        e.send.assert_not_called()
        self.assertIsNone(self.p.player.state(e).current)
        self.assertEqual(self.p.store.acquire.await_count, 1)
        reply = e.message_obj.message[0]
        self.assertEqual((reply.id, reply.sender_id, reply.time), ("-21", "bot", 1))
        quote = await extract_quoted_message_text(e, reply)
        self.assertIn("第 2 P", quote)
        self.assertIn("[Image]", quote)
        settings = SimpleNamespace(
            provider_wake_prefix="", provider_settings={}, max_quoted_fallback_images=3
        )
        refs = set()
        req, ref = await collect_initial_request(e, self.ctx, settings, quoted_image_refs=refs)
        self.assertTrue(ref)
        self.assertEqual(len(req.image_urls), 1)
        self.assertEqual(refs, set(req.image_urls))
        self.assertEqual(Path(req.image_urls[0]).read_bytes(), b"synthetic-card")
        e.bot.api.call_action.assert_not_called()
        self.assertIn("第 2/3 P", await self.p.bili_info(e))
        self.assertEqual(self.p.client.info.await_args.args[0], {"id": BV, "page": 2})

    async def test_forward_exact_target_and_native_media(self):
        await self.forward()
        await self.forward(BV2, 1, {"data": {"message_id": 22, "res_id": "second"}})
        native = SimpleNamespace(
            media_api=1,
            queue=AsyncMock(return_value=True),
            turn=Mock(return_value=True),
            watch=AsyncMock(return_value="[nm:ok]"),
        )
        self.ctx.get_registered_star.return_value = SimpleNamespace(star_cls=native)
        other = self.reply("聊聊这个", msg=22, fid="second")
        self.p.player.remember(other, {"bvid": BV2, "page": 1})
        e = self.reply("分析视频")
        await self.p.on_group_message(e)
        native.queue.assert_awaited_once()
        e.send.assert_not_called()
        self.assertIn("[nm:ok]", await native.queue.await_args.args[1]())
        self.assertEqual(self.p.client.info.await_args.args[0], {"id": BV, "page": 2})
        native.watch.assert_awaited_once()
        await self.p.on_group_message(other)
        await self.p.bili_understand(other)
        self.assertEqual(self.p.client.info.await_args.args[0], {"id": BV2, "page": 1})
        self.assertEqual(self.p.player.state(self.event("", sender="poster")).current["id"], BV2)

    async def test_forward_isolation_and_expiry(self):
        await self.forward()
        for fields in (
            {"group": "101"},
            {"bot": "otherbot", "author": "otherbot"},
            {"author": "third"},
            {"fid": "different"},
            {"msg": 323, "fid": ""},
        ):
            e = self.reply("聊聊", **fields)
            await self.p.on_group_message(e)
            self.assertIsNone(e.get_extra(self.mod.QUOTED), fields)
        self.p.config["enable_reply_parse"] = False
        e = self.reply("聊聊")
        await self.p.on_group_message(e)
        self.assertIsNone(e.get_extra(self.mod.QUOTED))
        self.p.config["enable_reply_parse"] = True
        with patch("time.time", return_value=20000000000):
            await self.p.on_group_message(e)
            self.assertIsNone(e.get_extra(self.mod.QUOTED))
            self.p.forwards.cleanup()
        self.assertIsNone(self.p.forwards.lookup("bot", "100", "-21", "fid"))

    async def test_forward_id_fallback_and_live_link_precedence(self):
        await self.forward()
        for fields in ({"fid": ""}, {"msg": 333}):
            e = self.reply("发视频", **fields)
            await self.p.on_group_message(e)
            e.send.assert_awaited_once()
            self.assertEqual(self.p.client.info.await_args.args[0], {"id": BV, "page": 2})
        e = self.reply("只听声音 " + BV2)
        await self.p.on_group_message(e)
        self.assertEqual(self.p.client.info.await_args.args[0]["id"], BV2)
        e = self.reply("搜视频 海浪")
        await self.p.on_group_message(e)
        self.p.client.search.assert_awaited_once()

    async def test_forward_missing_receipt_or_cache_failure_never_resends(self):
        e = await self.forward(receipt={})
        e.send.assert_not_called()
        e.bot.api.call_action.assert_awaited_once()
        self.assertFalse(self.p.forwards.path.exists())
        with patch.object(self.p.forwards, "save", side_effect=OSError):
            e = await self.forward(BV2)
        e.send.assert_not_called()
        e.bot.api.call_action.assert_awaited_once()

    async def test_forward_miss_does_not_play_prior_personal_target(self):
        await self.forward()
        e = self.reply("这个我没看懂", msg=300, fid="unrelated")
        self.p.player.remember(e, {"bvid": BV2, "page": 1})
        await self.p.on_group_message(e)
        self.p.client.info.reset_mock()
        result = await self.p.bili_info(e)
        self.assertIn("请附上", result)
        self.p.client.info.assert_not_called()
        self.assertEqual(self.p.player.state(e).current["id"], BV2)

    async def test_forward_text_card_and_bounded_storage(self):
        self.p.config["send_card"] = True
        self.p._build_card = AsyncMock(return_value=self.mod.Plain("文字卡"))
        post = self.event(URL)
        post.bot.api.call_action.return_value = {"message_id": -21}
        await self.p.on_group_message(post)
        e = self.reply("聊聊这个")
        await self.p.on_group_message(e)
        self.assertEqual(e.get_extra(self.mod.QUOTED), {"id": BV, "page": 1})
        self.assertEqual(len(e.message_obj.message[0].chain), 1)
        cache = self.p.forwards
        cache.LIMIT = 1
        cache.MAX_CARD = 2
        cache.save(
            "bot", "100", {"res_id": "new"}, self.mod.QuotedVideo(BV2, 1, "新视频", b"oversize")
        )
        self.assertIsNone(cache.lookup("bot", "100", "-21", ""))
        self.assertEqual(cache.lookup("bot", "100", "0", "new").card, b"")

    async def test_native_media_command_and_tool(self):
        native = SimpleNamespace(
            media_api=1, queue=AsyncMock(return_value=True),
            turn=Mock(return_value=True), watch=AsyncMock(return_value="[nm:example]"),
        )
        self.ctx.get_registered_star.return_value = SimpleNamespace(star_cls=native)
        event = await self.command("分析视频 " + BV)
        event.stop_event.assert_not_called()
        event.send.assert_not_called()
        self.assertTrue(event.is_at_or_wake_command)
        self.p.store.acquire.assert_not_called()
        load = native.queue.await_args.args[1]
        self.assertEqual(await load(), "[nm:example]")
        self.assertIn("[nm:example]", await self.p.bili_understand(event, kind="audio"))
        self.assertTrue(self.p.store.acquire.await_args.kwargs["audio"])
        quoted = self.event("分析视频", quote="[视频]")
        await self.p.on_group_message(quoted)
        quoted.stop_event.assert_not_called()
        native.queue.assert_awaited_once()
        self.gen.assert_not_called()
        self.p.client.subtitles.assert_not_called()

    async def test_understand_schema_per_request(self):
        from astrbot.core.provider.register import llm_tools

        tool = llm_tools.get_func("bili_understand")
        other = llm_tools.get_func("bili_info")
        shared = self.mod.ToolSet(tools=[other, tool])
        native = SimpleNamespace(star_cls=SimpleNamespace(media_api=1), activated=True)
        event = self.event(BV)
        for plugin in (native, None, native):
            self.ctx.get_registered_star.return_value = plugin
            req = self.mod.ProviderRequest(func_tool=shared)
            await self.p.prepare_understand_tool(event, req)
            tools = req.func_tool
            expected = {"target", "kind"} if plugin else {"target", "kind", "question"}
            gemini = tools.google_schema()["function_declarations"][1]
            openai = tools.openai_schema()[1]["function"]
            for schema in (gemini, openai):
                self.assertEqual(schema["name"], "bili_understand")
                self.assertEqual(set(schema["parameters"]["properties"]), expected)
            self.assertIs(tools.get_tool("bili_info"), other)
            self.assertIs(tools.get_tool("bili_understand").handler, tool.handler)
            self.assertEqual(set(tool.parameters["properties"]), {"target", "kind"})

        self.ctx.get_registered_star.return_value = None
        restricted = self.mod.ToolSet(tools=[other])
        req = self.mod.ProviderRequest(func_tool=restricted)
        await self.p.prepare_understand_tool(event, req)
        self.assertIs(req.func_tool, restricted)

    async def test_standalone_understand_forwards_question(self):
        self.ctx.get_registered_star.return_value = None
        await self.p.bili_understand(self.event(BV), question="画面里有什么？")
        self.assertEqual(self.gen.await_args.kwargs["contents"][1], "画面里有什么？")

    async def test_search_scoped_and_one_selection(self):
        first = await self.command("搜视频 海风")
        self.assertIn("样例 2", first.send.await_args.args[0].chain[0].text)
        self.p.store.acquire.assert_not_called()
        for extra in [dict(sender="another"), dict(group="elsewhere")]:
            (await self.command("2", **extra)).stop_event.assert_not_called()
        result = await self.command("2")
        self.assertEqual(self.p.client.info.await_args.args[0]["id"], BV2)
        self.assertIsInstance(result.send.await_args.args[0].chain[0], self.mod.Video)
        (await self.command("1")).stop_event.assert_not_called()

    async def test_paginate_cancel_and_expire(self):
        await self.command("搜歌 合奏")
        await self.command("换一批")
        self.p.client.search.assert_awaited_with("合奏", 2)
        await self.command("取消")
        (await self.command("2")).stop_event.assert_not_called()
        e = await self.command("搜歌 合奏")
        self.p.player.state(e).expires = 0
        (await self.command("1")).stop_event.assert_not_called()

    async def test_voice_http(self):
        result = await self.command("听歌 海风")
        args = result.bot.api.call_action.await_args
        self.assertEqual(args.args[0], "send_group_msg")
        self.assertEqual(args.kwargs["self_id"], "bot")
        self.assertEqual(args.kwargs["group_id"], 100)
        self.assertEqual(
            args.kwargs["message"],
            [
                {
                    "type": "record",
                    "data": {"file": "http://local.invalid/bilibili-media/mock/audio.mp3"},
                }
            ],
        )
        self.assertTrue(self.p.store.acquire.await_args.kwargs["audio"])
        result.send.assert_not_called()
        result = await self.command("发视频")
        self.assertEqual(self.p.client.info.await_args.args[0]["id"], BV)
        result.send.assert_awaited_once()

    async def test_quote_audio_takes_priority_over_plain_link(self):
        e = await self.command("只听声音", quote=URL + "?p=2")
        self.assertEqual(self.p.client.info.await_args.args[0]["page"], 2)
        e.bot.api.call_action.assert_awaited_once()
        e.send.assert_not_called()

    async def test_analysis_uses_full_mp4_not_subtitles(self):
        e = await self.command("安安，这个视频讲了什么？", quote=BV)
        self.assertIn("先蓝后黄", e.send.await_args.args[0].chain[0].text)
        kwargs = self.gen.await_args.kwargs
        blob = kwargs["contents"][0].inline_data
        self.assertEqual((blob.mime_type, blob.data), ("video/mp4", b"media sample"))
        self.assertEqual(kwargs["model"], "test-gemini")
        self.p.client.subtitles.assert_not_called()

    async def test_gemini_failure_never_uses_subtitle(self):
        self.gen.side_effect = RuntimeError("sensitive error")
        e = await self.command(f"总结视频 {URL}")
        msg = e.send.await_args.args[0].chain[0].text
        self.assertIn("Gemini", msg)
        self.assertNotIn("sensitive", msg)
        self.p.client.subtitles.assert_not_called()
        self.assertIn("明确", await self.p.bili_subtitle(e))

    async def test_followup_on_relay_without_subtitle(self):
        await self.command(URL + "?p=2")
        e = await self.command("刚才那个视频讲了什么？不用提取字幕")
        self.assertIn("先蓝后黄", e.send.await_args.args[0].chain[0].text)
        self.assertEqual(self.p.client.info.await_args.args[0]["page"], 2)
        self.p.client.subtitles.assert_not_called()
        (await self.command("这个视频讲了什么", sender="other")).stop_event.assert_not_called()

    async def test_question_in_link_is_not_shared_with_provider(self):
        await self.command(f"分析视频 {URL}?p=2&token=demo 画面里是什么？")
        question = self.gen.await_args.kwargs["contents"][1]
        self.assertIn("画面", question)
        self.assertNotIn("token", question)

    async def test_plain_quote_does_not_trigger_quoted_command(self):
        e = await self.command("真好听", quote="听歌 海风")
        e.stop_event.assert_not_called()
        self.p.client.search.assert_not_called()

    async def test_caption_provider_if_default_is_text_only(self):
        self.ctx.get_using_provider_async.return_value = None
        self.ctx.get_config.return_value = {
            "provider_settings": {"default_image_caption_provider_id": "fixture"}
        }
        await self.command("总结视频 " + BV)
        self.gen.assert_awaited_once()
        self.ctx.get_provider_by_id.assert_called_once_with("fixture")

    async def test_fetch_subtitle_is_separate(self):
        e = await self.command("提取字幕", quote=URL)
        self.assertIn("海浪", e.send.await_args.args[0].chain[0].text)
        self.p.store.acquire.assert_not_called()
        self.gen.assert_not_called()

    async def test_voice_analysis_explicit_provider(self):
        self.p.config["gemini_provider"] = "fixture"
        await self.command(f"分析音频 {BV}")
        self.ctx.get_provider_by_id.assert_called_once_with("fixture")
        self.assertEqual(
            self.gen.await_args.kwargs["contents"][0].inline_data.mime_type, "audio/mpeg"
        )
        self.assertTrue(self.p.store.acquire.await_args.kwargs["audio"])

    async def test_long_video_no_download(self):
        self.p.client.info.side_effect = None
        self.p.client.info.return_value = dict(duration=601, page=1, bvid=BV)
        e = await self.command(f"理解视频 {BV}")
        self.assertIn("10 分钟", e.send.await_args.args[0].chain[0].text)
        self.p.store.acquire.assert_not_called()

    async def test_media_limit_still_enforced_after_reencoding(self):
        path = self.root / "oversized.mp4"
        path.write_bytes(b"x" * 100001)

        async def overflow(binary, args, timeout):
            Path(args[-1]).write_bytes(b"x" * 100044)

        with patch.object(ai, "run_ffmpeg", side_effect=overflow):
            with self.assertRaises(api.BiliError) as caught:
                await ai.prepare(path, 3, False, 100000, "ffmpeg")
        self.assertEqual(caught.exception.code, "media_size")

    async def test_tool_result_bound_to_user(self):
        e = self.event("安安，找一首海风")
        self.assertIn("样例 2", await self.p.bili_search(e, "海风", "audio"))
        self.assertIn("序号", await self.p.bili_play(e, "999", "audio"))
        self.assertIn(
            "序号", await self.p.bili_play(self.event("点播", sender="other"), "2", "audio")
        )
        self.assertIn("已发送", await self.p.bili_play(e, "2", "audio"))
        self.assertIn("重复", await self.p.bili_play(e, "1", "video"))
        e.bot.api.call_action.assert_awaited_once()
        self.assertIn("先蓝后黄", await self.p.bili_understand(e))
        self.assertEqual(self.p.client.info.await_args.args[0]["id"], BV2)

    async def test_verification_is_scoped_to_one_message(self):
        self.p.client.search.side_effect = [
            api.BiliError("verification", "需要验证"), ROWS,
        ]
        e = self.event("搜歌")
        self.assertEqual(await self.p.bili_search(e, "合奏"), "需要验证")
        self.assertEqual(await self.p.bili_search(e, "换个词"), "需要验证")
        self.p.client.search.assert_awaited_once()
        self.assertIn("样例 1", await self.p.bili_search(self.event("搜歌"), "海风"))

    async def test_empty_allows_another_query(self):
        self.p.client.search.side_effect = [api.BiliError("empty", "空"), ROWS]
        e = self.event("搜歌")
        self.assertEqual(await self.p.bili_search(e, "合奏"), "空")
        self.assertIn("样例 1", await self.p.bili_search(e, "海风"))

    async def test_cookie_loader_and_login_check(self):
        file = self.root / "sample.json"
        self.p.config["cookie_file"] = file.name
        file.write_text(json.dumps({"SESSDATA": "fixture", "unsafe": "x\r\ny",
                                    "bad": "a;b", "nested": {}}), encoding="utf-8-sig")
        self.p.client.cookie = self.p._load_cookie()
        self.assertEqual(self.p.client.cookie, "SESSDATA=fixture")
        headers = self.p.client._request_headers
        self.assertEqual(headers("https://api.bilibili.com/")["Cookie"], "SESSDATA=fixture")
        for url in [URL, "https://b23.tv/demo", "https://example.bilivideo.com/"]:
            self.assertNotIn("Cookie", headers(url))
        self.p.client.api = AsyncMock(side_effect=[
            {"isLogin": True}, {"isLogin": False}, api.BiliError("login", "fixture"),
            TimeoutError("fixture"),
        ])
        with patch.object(self.mod, "logger") as log:
            for _ in range(4):
                await self.p._check_login()
            log.info.assert_called_once()
            self.assertEqual(log.warning.call_count, 3)
            self.assertNotIn("fixture", str(log.mock_calls))
        file.write_text("[]", encoding="utf-8")
        self.assertEqual(self.p._load_cookie(), "")

    async def test_provider_mismatch_does_not_change_explicit_selection(self):
        self.p.config["gemini_provider"] = "fixture"
        self.provider.meta.return_value.type = "openai_chat_completion"
        e = await self.command("总结视频 " + BV)
        self.assertIn("供应商", e.send.await_args.args[0].chain[0].text)
        self.gen.assert_not_called()
        self.p.store.acquire.assert_not_called()

    async def test_permissions_also_apply_to_tools(self):
        self.p.config["group_blacklist"] = "100"
        e = await self.command("听歌 海风")
        e.stop_event.assert_not_called()
        self.assertIn("未启用", await self.p.bili_search(e, "海风"))
        self.p.client.search.assert_not_called()

    async def test_disabled_preserves_relay(self):
        self.p.config["player_enabled"] = False
        (await self.command("听歌 海风")).stop_event.assert_not_called()
        e = await self.command(URL)
        e.send.assert_awaited_once()
        self.gen.assert_not_called()


@unittest.skipUnless(shutil.which("ffmpeg"), "需要 FFmpeg")
class RealMediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_audio_range_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wave = root / "sound.m4a"
            await media.run_ffmpeg(
                "ffmpeg", ["-f", "lavfi", "-i", "sine=duration=1", "-c:a", "aac", str(wave)], 12
            )
            client = Mock()
            client.streams = AsyncMock(
                return_value={"kind": "dash", "audio": ["audio"], "video": ["video"]}
            )
            client.download = AsyncMock(
                side_effect=lambda urls, path, *_: shutil.copyfile(wave, path)
            )
            store = media.MediaStore(root, {}, client)
            info = dict(bvid=BV, page=1, duration=1)
            item = await store.acquire(info, audio=True)
            self.assertIs(item, await store.acquire(info, audio=True))
            self.assertEqual(client.download.await_args.args[0], ["audio"])
            app = Application()
            app.router.add_get("/{token}/{name}", store.serve)
            async with TestClient(TestServer(app)) as http:
                r = await http.get(f"/{item['token']}/audio.mp3", headers={"Range": "bytes=0-2"})
                self.assertEqual(
                    (r.status, r.content_type, await r.read()), (206, "audio/mpeg", b"ID3")
                )
                r = await http.get(f"/{item['token']}/video.mp4")
                self.assertEqual(r.status, 404)

    async def test_compress_video_keeps_sound_and_picture(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.mp4"
            await media.run_ffmpeg(
                "ffmpeg",
                [
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=duration=3:size=480x270:rate=25",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=duration=3",
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "aac",
                    str(path),
                ],
                20,
            )
            self.assertGreater(path.stat().st_size, 100000)
            out = await ai.prepare(path, 3, False, 100000, "ffmpeg")
            self.assertLessEqual(len(out), 100000)
            compressed = Path(tmp) / "compressed.mp4"
            compressed.write_bytes(out)
            await media.run_ffmpeg(
                "ffmpeg",
                ["-i", str(compressed), "-map", "0:v", "-map", "0:a", "-f", "null", "-"],
                10,
            )
