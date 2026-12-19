"""短链解析回归测试：B 站落地页的大 HTML 不应触发大小限制。

B 站现在会把 b23.tv 短链 302 到带追踪参数的视频页，再 301 规范化，
最后以 200 返回两百多 KB 的完整 HTML。短链解析只需要最终 URL，不需要正文。
"""

from __future__ import annotations

import sys
import unittest
from importlib import import_module
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
parser = import_module(f"{ROOT.name}.parser")
BilibiliClient = parser.BilibiliClient
BiliError = parser.BiliError

SHORT = "https://b23.tv/demo123"
VIDEO = "https://www.bilibili.com/video/BV1xx411c7mD"
STEP1 = VIDEO + "?-Arouter=story&is_story_h5=true"
STEP2 = VIDEO + "/?p=1"
LARGE_HTML = b"<html>" + b"x" * (2 * 1024 * 1024 + 1024) + b"</html>"


def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if url.startswith("https://b23.tv/"):
        return httpx.Response(302, headers={"location": STEP1})
    if url.startswith(VIDEO + "?"):
        return httpx.Response(301, headers={"location": "/video/BV1xx411c7mD/?p=1"})
    if url.startswith(VIDEO + "/"):
        return httpx.Response(200, content=LARGE_HTML,
                              headers={"content-type": "text/html; charset=utf-8"})
    return httpx.Response(404)


class ShortResolveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = BilibiliClient({"common_timeout": 5, "trust_env": False})
        await self.client.http.aclose()
        self.client.http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=False, trust_env=False,
            headers=self.client.headers,
        )

    async def asyncTearDown(self):
        await self.client.http.aclose()

    async def test_large_landing_page_does_not_block_resolve(self):
        result = await self.client.resolve({"short": SHORT, "kind": "short"})

        self.assertEqual(result, {"id": "BV1xx411c7mD", "page": 1})

    async def test_reading_the_landing_page_would_still_hit_size_limit(self):
        """正文没有被悄悄忽略：显式要求读取时限制依旧生效。"""
        with self.assertRaises(BiliError) as caught:
            await self.client.fetch(STEP2)
        self.assertEqual(caught.exception.code, "size")

    async def test_normal_small_fetch_still_returns_body(self):
        async def small(request):
            return httpx.Response(200, content=b'{"code":0}',
                                  headers={"content-type": "application/json"})

        await self.client.http.aclose()
        self.client.http = httpx.AsyncClient(
            transport=httpx.MockTransport(small), follow_redirects=False,
            trust_env=False, headers=self.client.headers)

        body, final_url, mime = await self.client.fetch(
            "https://api.bilibili.com/x/web-interface/view?bvid=BV1xx411c7mD")

        self.assertEqual(body, b'{"code":0}')
        self.assertIn("api.bilibili.com", final_url)
        self.assertEqual(mime, "application/json")


if __name__ == "__main__":
    unittest.main()
