"""视频信息卡：文本摘要与可选的 HTML 截图。

由 koishi-chat/plugins/bilibili/card.cjs 移植；截图改用 AstrBot 容器内
已有的 playwright（Chromium 位于 /ms-playwright）。渲染失败时由调用方
回退到纯文本，不影响视频解析。
"""

from __future__ import annotations

import asyncio
import html
from typing import Any


def _count(value: Any) -> str:
    number = int(value or 0)
    return f"{number / 10000:.1f}万" if number >= 10000 else str(number)


def _duration(seconds: Any) -> str:
    total = int(seconds or 0)
    return f"{total // 60}:{total % 60:02d}"


def summary(info: dict[str, Any]) -> str:
    stats = info.get("stats") or {}
    return (
        f"{info.get('title', '')}\n"
        f"UP：{info.get('author', '')}  ·  {_duration(info.get('duration'))}\n"
        f"播放 {_count(stats.get('view'))}  点赞 {_count(stats.get('like'))}  "
        f"收藏 {_count(stats.get('favorite'))}\n"
        f"{info.get('url', '')}"
    )


def _card_html(info: dict[str, Any], cover: tuple[bytes, str] | None) -> str:
    import base64

    esc = html.escape
    cover_html = ""
    if cover:
        data, mime = cover
        encoded = base64.b64encode(data).decode("ascii")
        cover_html = (
            f'<img class="cover" src="data:{esc(mime, quote=True)};base64,{encoded}">'
        )
    stats = info.get("stats") or {}
    pages = int(info.get("pages") or 1)
    page = int(info.get("page") or 1)
    page_text = f" · 第 {page}/{pages} P" if pages > 1 else ""
    desc = str(info.get("description") or "")
    desc_text = esc(desc[:260]) + ("…" if len(desc) > 260 else "")
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
      *{{box-sizing:border-box}}body{{margin:0;background:#f3f6fa;
      font-family:"Noto Sans CJK SC","Noto Serif CJK SC","Microsoft YaHei",sans-serif;
      color:#182333}}
      article{{width:960px;padding:28px}}.label{{font-size:22px;color:#00a1d6;
      font-weight:700;margin-bottom:18px}}.cover{{width:904px;max-height:508px;
      object-fit:cover;border-radius:14px;display:block}}
      h1{{font-size:30px;line-height:1.4;margin:20px 0 12px;overflow-wrap:anywhere}}
      p{{font-size:20px;line-height:1.6;margin:8px 0;color:#5b6777}}
      .desc{{font-size:18px;white-space:pre-wrap;overflow-wrap:anywhere}}
      .url{{color:#0085b8;font-size:17px}}
    </style></head><body><article><div class="label">BILIBILI · 视频解析</div>
    {cover_html}<h1>{esc(str(info.get('title') or ''))}</h1>
    <p>UP：{esc(str(info.get('author') or ''))} · {_duration(info.get('duration'))}{page_text}</p>
    <p>播放 {_count(stats.get('view'))}　点赞 {_count(stats.get('like'))}　收藏 {_count(stats.get('favorite'))}</p>
    {f'<p class="desc">{desc_text}</p>' if desc_text else ''}
    <p class="url">{esc(str(info.get('url') or ''))}</p></article></body></html>"""


async def render_card(
    info: dict[str, Any],
    cover: tuple[bytes, str] | None = None,
    timeout: float = 20.0,
) -> bytes:
    """用无头 Chromium 渲染信息卡，返回 JPEG 字节。"""
    from playwright.async_api import async_playwright

    async def _render() -> bytes:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--no-sandbox"])
            try:
                page = await browser.new_page(
                    viewport={"width": 960, "height": 720}, device_scale_factor=1
                )
                await page.set_content(_card_html(info, cover))
                await page.evaluate(
                    "() => Promise.all([...document.images]"
                    ".map(i => i.decode().catch(() => {})))"
                )
                return await page.locator("article").screenshot(
                    type="jpeg", quality=85
                )
            finally:
                await browser.close()

    return await asyncio.wait_for(_render(), timeout=timeout)
