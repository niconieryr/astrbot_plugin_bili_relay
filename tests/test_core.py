"""纯逻辑单元测试（不依赖 AstrBot 运行时，可在容器内直接跑）。

运行：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
import time
import unittest
from importlib import import_module
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

parser = import_module(f"{ROOT.name}.parser")
media = import_module(f"{ROOT.name}.media")
arbiter = import_module(f"{ROOT.name}.arbiter")
card = import_module(f"{ROOT.name}.card")

identify = parser.identify
normalize_text = parser.normalize_text
media_url = parser.media_url
choose_streams = parser.choose_streams
BiliError = parser.BiliError


class IdentifyTests(unittest.TestCase):
    def test_ids_links_and_pages(self):
        self.assertEqual(
            identify("BV1Q541167Qg 2"), {"id": "BV1Q541167Qg", "page": 2}
        )
        self.assertEqual(identify("av170001"), {"id": "av170001", "page": 1})
        self.assertEqual(
            identify("看看 https://www.bilibili.com/video/BV1Q541167Qg?share_source=qq&p=2。"),
            {"id": "BV1Q541167Qg", "page": 2},
        )
        self.assertEqual(
            identify("https://b23.tv/abc"), {"short": "https://b23.tv/abc"}
        )
        self.assertEqual(
            identify("bili2233.cn/abcd"),
            {"short": "https://bili2233.cn/abcd"},
        )
        self.assertIsNone(identify("https://www.bilibili.com/dynamic/123"))
        self.assertIsNone(
            identify("https://bilibili.com.evil.invalid/video/BV1Q541167Qg")
        )
        self.assertIsNone(
            identify("https://evilbilibili.com/video/BV1Q541167Qg")
        )
        self.assertIsNone(identify("一个普通句子 BV1Q541167Qg"))

    def test_json_card_escapes(self):
        payload = (
            '{"meta":{"detail_1":{"qqdocurl":'
            '"https:\\/\\/www.bilibili.com\\/video\\/BV1Q541167Qg?p=2&amp;x=1"}}}'
        )
        self.assertIn("https://www.bilibili.com", normalize_text(payload))
        found = identify(payload)
        self.assertIsNotNone(found)
        self.assertEqual(found["page"], 2)

    def test_bare_page_is_bounded(self):
        self.assertEqual(identify("BV1Q541167Qg 999")["page"], 999)
        self.assertEqual(identify("https://www.bilibili.com/video/BV1Q541167Qg?p=9999")["page"], 999)
        self.assertIsNone(identify("https://user:pw@www.bilibili.com/video/BV1Q541167Qg"))

    def test_media_url_whitelist(self):
        good = "https://upos-sz-mirrorali.bilivideo.com/upgcxcode/x.mp4?e=abc"
        self.assertEqual(media_url(good), good)
        self.assertEqual(media_url("http://cdn.hdslb.com/x.m4s"), "http://cdn.hdslb.com/x.m4s")
        for bad in (
            "http://127.0.0.1/video.mp4",
            "https://bilivideo.com.evil.com/x",
            "https://user:pw@x.bilivideo.com/x",
            "https://x.bilivideo.com:8080/x",
            "file:///etc/passwd",
        ):
            with self.assertRaises(BiliError) as ctx:
                media_url(bad)
            self.assertEqual(ctx.exception.code, "media-url")


class StreamTests(unittest.TestCase):
    def test_progressive_groups_keep_backups(self):
        data = {
            "durl": [
                {
                    "url": "https://a.bilivideo.com/1",
                    "backup_url": ["https://b.hdslb.com/2"],
                },
                {"url": "https://c.bilivideo.cn/3"},
            ]
        }
        result = choose_streams(data, 32, ["AVC"])
        self.assertEqual(result["kind"], "progressive")
        self.assertEqual(
            result["urls"],
            [
                ["https://a.bilivideo.com/1", "https://b.hdslb.com/2"],
                ["https://c.bilivideo.cn/3"],
            ],
        )

    def _dash(self):
        return {
            "dash": {
                "video": [
                    {
                        "id": 32,
                        "codecs": "avc1.64001F",
                        "bandwidth": 100,
                        "baseUrl": "https://a.bilivideo.com/v",
                        "backupUrl": ["https://b.hdslb.com/v"],
                    },
                    {
                        "id": 64,
                        "codecs": "av01.0.05M.08",
                        "bandwidth": 500,
                        "base_url": "https://c.bilivideo.cn/v2",
                    },
                ],
                "audio": [
                    {
                        "codecs": "mp4a.40.2",
                        "bandwidth": 50,
                        "baseUrl": "https://d.bilivideo.com/a",
                    }
                ],
            }
        }

    def test_dash_quality_limit_and_codec_priority(self):
        limited = choose_streams(self._dash(), 32, ["AV1", "AVC"])
        self.assertEqual(limited["codec"], "AVC")
        self.assertEqual(limited["video"][0], "https://a.bilivideo.com/v")
        priority = choose_streams(self._dash(), 80, ["AV1", "AVC"])
        self.assertEqual(priority["codec"], "other")
        self.assertEqual(priority["video"][0], "https://c.bilivideo.cn/v2")

    def test_missing_audio_is_an_error(self):
        data = self._dash()
        data["dash"]["audio"] = []
        with self.assertRaises(BiliError) as ctx:
            choose_streams(data, 80, ["AVC"])
        self.assertEqual(ctx.exception.code, "streams")


class CardTests(unittest.TestCase):
    def test_summary_formats(self):
        info = {
            "title": "标题",
            "author": "UP",
            "duration": 125,
            "stats": {"view": 12345, "like": 999, "favorite": 0},
            "url": "https://www.bilibili.com/video/BV1Q541167Qg",
        }
        text = card.summary(info)
        self.assertIn("1.2万", text)
        self.assertIn("2:05", text)
        self.assertIn("BV1Q541167Qg", text)

    def test_card_html_escapes_user_content(self):
        html = card._card_html(
            {"title": "<script>alert(1)</script>", "description": "x" * 400, "stats": {}},
            None,
        )
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("…", html)


class FakeBot:
    def __init__(self, claim=None, claim_after_set=None, winners=None):
        self.claim = claim or []
        self.claim_after_set = claim_after_set
        self.winners = winners or []
        self.calls: list[tuple[str, dict]] = []

    async def call_action(self, action, **params):
        self.calls.append((action, params))
        if action == "fetch_emoji_like":
            emoji = str(params.get("emoji_id"))
            if emoji == "289":
                if self.claim_after_set is None:
                    users = self.claim
                else:
                    was_set = any(name == "set_msg_emoji_like" for name, _ in self.calls)
                    users = self.claim_after_set if was_set else []
            else:
                users = self.winners
            return {"emojiLikesList": [{"tinyId": user} for user in users]}
        return {}


async def no_wait(_seconds):
    return None


class ArbiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_context_short_circuits(self):
        self.assertTrue(
            await arbiter.compete(FakeBot(), message_id=None, timestamp=1, self_id="111", wait=no_wait)
        )

    async def test_existing_claim_loses(self):
        bot = FakeBot(claim=["999"])
        self.assertFalse(
            await arbiter.compete(bot, message_id=1, timestamp=60, self_id="111", wait=no_wait)
        )
        self.assertEqual(len(bot.calls), 1)

    async def test_no_competitor_wins(self):
        bot = FakeBot()
        self.assertTrue(
            await arbiter.compete(bot, message_id=1, timestamp=60, self_id="111", wait=no_wait)
        )

    async def test_single_competitor(self):
        bot = FakeBot(claim_after_set=["111"])
        self.assertTrue(
            await arbiter.compete(bot, message_id=1, timestamp=60, self_id="111", wait=no_wait)
        )
        other = FakeBot(claim_after_set=["222"])
        self.assertFalse(
            await arbiter.compete(other, message_id=1, timestamp=60, self_id="111", wait=no_wait)
        )

    async def test_multiple_competitors_never_double_win(self):
        a = FakeBot(claim_after_set=["111", "222"], winners=[])
        b = FakeBot(claim_after_set=["111", "222"], winners=[])
        ra = await arbiter.compete(a, message_id=1, timestamp=60, self_id="111", wait=no_wait)
        rb = await arbiter.compete(b, message_id=1, timestamp=60, self_id="222", wait=no_wait)
        self.assertFalse(ra and rb)


class MediaTests(unittest.IsolatedAsyncioTestCase):
    async def test_ffmpeg_missing_binary_is_reported(self):
        with self.assertRaises(BiliError) as ctx:
            await media.run_ffmpeg("nonexistent-ffmpeg-binary", [], 5)
        self.assertEqual(ctx.exception.code, "ffmpeg")

    async def test_cleanup_removes_expired_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = media.MediaStore(root, {"cache_minutes": 60, "max_cached_videos": 6}, None)
            stale = root / ("a" * 32)
            stale.mkdir()
            (stale / "video.mp4").write_bytes(b"stale")
            old = (time.time() - 7200) * 1000
            store.files[stale.name] = {
                "token": stale.name,
                "path": str(stale / "video.mp4"),
                "size": 5,
                "created": old,
                "expires": old,
            }
            live = root / ("b" * 32)
            live.mkdir()
            (live / "video.mp4").write_bytes(b"live")
            store.files[live.name] = {
                "token": live.name,
                "path": str(live / "video.mp4"),
                "size": 4,
                "created": time.time() * 1000,
                "expires": time.time() * 1000 + 3600000,
            }
            await store.cleanup()
            self.assertFalse(stale.exists())
            self.assertTrue(live.exists())

    async def test_ffmpeg_merge_when_available(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg 不可用")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            video, audio, output = root / "v.mp4", root / "a.m4a", root / "out.mp4"

            async def make(args):
                process = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    *args,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                return await process.wait()

            try:
                if await make(["-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=10", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)]):
                    self.skipTest("测试视频生成失败（缺少 libx264）")
                if await make(["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:a", "aac", str(audio)]):
                    self.skipTest("测试音频生成失败（缺少 aac）")
            except OSError:
                self.skipTest("ffmpeg 启动失败")
            await media.run_ffmpeg(
                "ffmpeg",
                ["-i", str(video), "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
                 "-c", "copy", "-movflags", "+faststart", str(output)],
                30,
            )
            self.assertGreater(output.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
