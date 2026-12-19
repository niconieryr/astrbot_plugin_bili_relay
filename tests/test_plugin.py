"""Run the plugin without a live bot, Bilibili session or external listener."""

import os
import sys
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


class PluginTests(unittest.IsolatedAsyncioTestCase):
    async def test_reload_and_send_once(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, ASTRBOT_ROOT=temp
        ), patch.object(sys, "path", [str(root.parent), *sys.path]):
            mod = import_module(f"{root.name}.main")
            cfg = dict(media_bind="127.0.0.1", media_port=0, arbiter=False,
                       send_card=False, media_origin="http://localhost")
            with patch.object(mod.StarTools, "get_data_dir", return_value=Path(temp)):
                for _ in range(2):
                    plugin = mod.BilibiliPlugin(Mock(), cfg)
                    await plugin.initialize()
                    try:
                        self.assertEqual(plugin.delivery_mode, "http")
                        bv = "BV1xx411c7mD"
                        raw = {"message": [{"type": "text", "data": {"text": bv}}]}
                        event = Mock()
                        event.message_obj = SimpleNamespace(
                            raw_message=raw, message=[mod.Plain(bv)]
                        )
                        event.get_platform_name.return_value = "aiocqhttp"
                        event.get_group_id.return_value = "10"
                        event.get_self_id.return_value = "20"
                        event.get_sender_id.return_value = "30"
                        event.get_message_str.return_value = bv
                        event.send = AsyncMock()
                        plugin.client.resolve = AsyncMock(return_value={"id": bv})
                        plugin.client.info = AsyncMock(return_value={"bvid": bv, "page": 1})
                        plugin.store.acquire = AsyncMock(return_value={"token": "demo", "size": 8})
                        await plugin.on_group_message(event)
                        await plugin.on_group_message(event)
                        plugin.client.resolve.assert_awaited_once_with({"id": bv, "page": 1})
                        event.send.assert_awaited_once()
                        segment = event.send.await_args.args[0].chain[0]
                        self.assertIsInstance(segment, mod.Video)
                        self.assertIn("/bilibili-media/demo/video.mp4", segment.file)
                    finally:
                        await plugin.terminate()
                    self.assertIsNone(plugin._cleanup_task)
