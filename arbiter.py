"""QQ 表情仲裁协议。

由 koishi-chat/plugins/bilibili/arbiter.cjs 移植，协议常量与上游
astrbot_plugin_parser/core/arbiter.py（MIT）保持一致：同群多个兼容解析器
抢同一条消息时，只有一个机器人会回复。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Awaitable, Callable

EMOJI_CLAIM = "289"   # 占位表情：先到先得
EMOJI_WIN = "124"     # 胜出表情


def _extract_users(result: Any) -> list[str]:
    if not isinstance(result, dict):
        return []
    items = result.get("emojiLikesList") or result.get("emoji_like_list") or []
    users: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        value = item.get("tinyId") or item.get("tiny_id") or item.get("uin")
        if value and re.fullmatch(r"\d+", str(value)):
            users.append(str(value))
    return users


async def compete(
    bot: Any,
    *,
    message_id: Any,
    timestamp: int,
    self_id: Any,
    wait: Callable[[float], Awaitable[None]] | None = None,
) -> bool:
    """返回 True 表示本机器人赢得这条消息的解析权。"""
    sleep = wait or (lambda seconds: asyncio.sleep(seconds))
    if not message_id or not timestamp or not re.fullmatch(r"\d+", str(self_id or "")):
        return True
    if not hasattr(bot, "call_action"):
        return True

    async def call(action: str, **params: Any) -> Any:
        return await bot.call_action(action, **params)

    async def fetch(emoji: str) -> list[str]:
        try:
            result = await call(
                "fetch_emoji_like",
                message_id=int(message_id),
                emoji_id=emoji,
                emojiId=emoji,
                emojiType="1",
                count=20,
            )
            return _extract_users(result)
        except Exception:
            return []

    if await fetch(EMOJI_CLAIM):
        return False
    try:
        await call(
            "set_msg_emoji_like",
            message_id=int(message_id),
            emoji_id=EMOJI_CLAIM,
            emoji_type="1",
            set=True,
        )
    except Exception:
        return False

    await sleep(1.0)
    users = sorted(set(await fetch(EMOJI_CLAIM)), key=lambda value: int(value))
    if not users:
        return True
    if len(users) == 1:
        return users[0] == str(self_id)

    base = (int(timestamp) // 60) % len(users)
    order = users[base:] + users[:base]
    for user in order:
        if user == str(self_id):
            try:
                await call(
                    "set_msg_emoji_like",
                    message_id=int(message_id),
                    emoji_id=EMOJI_WIN,
                    emoji_type="1",
                    set=True,
                )
            except Exception:
                pass
        await sleep(0.7)
        if await fetch(EMOJI_WIN):
            return user == str(self_id)
    return False
