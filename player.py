"""群内点播会话。指令和模型工具共用同一份候选和权限检查。"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import understanding
from .parser import BiliError, identify

ACTIONS = {
    "视频": "video",
    "看视频": "video",
    "发视频": "video",
    "语音": "audio",
    "音频": "audio",
    "只听声音": "audio",
    "转语音": "audio",
    "链接": "link",
    "只要链接": "link",
    "发链接": "link",
    "总结视频": "understand",
    "理解视频": "understand",
    "分析视频": "understand",
    "分析音频": "listen",
    "提取字幕": "subtitle",
    "获取字幕": "subtitle",
}
COMMAND = re.compile(
    r"^(搜索视频|搜视频|搜歌|搜索歌曲|听歌|点歌|看视频|播放视频|分析视频|理解视频|总结视频|分析音频|提取字幕|获取字幕|转语音)(?:\s+|$)(.*)$",
    re.S,
)
NUMBER = re.compile(r"第?\s*([1-5])\s*(?:个|条|首)?\s*(" + "|".join(ACTIONS) + r")?")
BV = re.compile(r"(?<![a-zA-Z0-9])(?:BV[a-zA-Z0-9]{10}|av\d{1,20})(?![a-zA-Z0-9])")
QUESTION = re.compile(
    r"讲(?:了|的)?(?:什么|啥)|说(?:了|的)?(?:什么|啥)|什么内容|概括|总结|分析|解读|帮我理解|发生了什么|"
    r"(?:画面|视频|片中|声音|音频|这段|这个).{0,30}(?:怎么|什么|哪|谁|几|吗|啥|？)"
)
SUBTITLE = re.compile(
    r"^(?!.*(?:不要|不用|别|无需|不想).{0,10}字幕).*(?:(?:提取|获取|显示|列出|给我|发我|找出|导出|读取)(?:一下|这个视频的|视频的)?字幕|^(?:要|看)?字幕[。！]?$)"
)


@dataclass
class Session:
    query: str = ""
    page: int = 1
    kind: str = "video"
    rows: list[dict] = field(default_factory=list)
    current: dict | None = None
    picking: bool = False
    expires: float = 0

    def choose(self, number: int) -> dict:
        if not 1 <= number <= len(self.rows):
            raise BiliError("choice", "这个序号不在本次候选里，请重新选择。")
        return self.rows[number - 1]


def reference(text: str) -> dict | None:
    found = identify(text)
    if found:
        return found
    match = BV.search(text)
    return identify(match[0]) if match else None


def intent(text: str, ref: dict | None, state: Session, *, quoted: bool = False):
    """没有命中的普通群聊交还 AstrBot；裸数字仅用于尚待选择的指令列表。"""
    text = text.strip().removeprefix("/").strip()
    match = COMMAND.fullmatch(text)
    if match:
        verb, arg = match.groups()
        arg = arg.strip()
        direct = reference(arg)
        ref = direct or ref
        if not ref and state.rows and not verb.startswith("搜") and re.fullmatch("[1-5]", arg):
            ref, arg = state.choose(int(arg)), ""
        if verb in {"搜索视频", "搜视频", "搜歌", "搜索歌曲", "听歌", "点歌", "看视频", "播放视频"}:
            kind = "audio" if verb in {"搜歌", "搜索歌曲", "听歌", "点歌"} else "video"
            # A new search or named song wins over a cached quoted card.
            if ref and not (quoted and arg and not direct):
                return kind, ref, ""
            if not arg:
                if verb in {"听歌", "看视频", "播放视频"} and state.current:
                    return kind, state.current, ""
                return None
            return ("search" if verb.startswith("搜") else "first"), arg, kind
        return ACTIONS[verb], ref, arg
    if ref and text in ACTIONS:
        return ACTIONS[text], ref, ""
    if ref or (
        state.current and re.search(r"刚才(?:那个|的|那条)|这(?:段|个|条)(?:音频|视频)", text)
    ):
        if SUBTITLE.search(text):
            return "subtitle", ref, ""
        if re.search(r"只听声音|转语音|提取音频|只要音频|转音频", text):
            return "audio", ref, ""
        if re.search(r"只要链接|发链接", text):
            return "link", ref, ""
        if QUESTION.search(text):
            return "understand", ref, text
        return None
    if text == "取消点播" and (state.rows or state.current):
        return "cancel", None, ""
    if state.rows:
        if text in {"换一批", "下一批", "上一批"}:
            return "more", -1 if text == "上一批" else 1, ""
        if text == "取消" and state.picking:
            return "cancel", None, ""
        m = NUMBER.fullmatch(text)
        if m and (state.picking or m[2] or text.startswith("第")):
            return ACTIONS.get(m[2], state.kind), state.choose(int(m[1])), ""
    if state.current and text in ACTIONS and text not in {"音频", "视频", "语音", "链接"}:
        return ACTIONS[text], state.current, ""
    return None


class Player:
    def __init__(self, plugin):
        self.plugin = plugin
        self.sessions: dict[tuple, Session] = {}
        self.active = set()
        self.analyses = asyncio.Semaphore(1)

    @staticmethod
    def key(event):
        return event.get_self_id(), event.get_group_id(), event.get_sender_id()

    def state(self, event) -> Session:
        key = self.key(event)
        state = self.sessions.get(key)
        return state if state and state.expires > time.monotonic() else Session()

    def save(self, event, state):
        key = self.key(event)
        self.sessions.pop(key, None)
        while len(self.sessions) >= 512:
            self.sessions.pop(next(iter(self.sessions)))
        state.expires = time.monotonic() + 180
        self.sessions[key] = state

    def remember(self, event, info):
        self.save(event, Session(current={"id": info["bvid"], "page": info["page"]}))

    async def search(self, event, query, page, kind, picking):
        query = " ".join(query.split())
        if page < 1:
            raise BiliError("page", "已经是第一页了。")
        rows = await self.plugin.client.search(query, page)
        state = Session(query=query, page=page, kind=kind, rows=rows, picking=picking)
        self.save(event, state)
        return state

    @staticmethod
    def listing(state):
        lines = [f"「{state.query}」· 第 {state.page} 页"]
        for n, row in enumerate(state.rows, 1):
            lines.append(f"{n}. {row['title']}\n    {row['author']} · {row['duration']}")
        default = "语音" if state.kind == "audio" else "视频"
        lines.append(
            f"3 分钟内回序号发{default}，也可回「2 音频」「2 链接」「换一批」或「取消点播」。"
        )
        return "\n".join(lines)

    async def analyze(self, event, info, audio, question):
        plugin = self.plugin
        minutes = max(1, int(plugin.cfg("analysis_minutes", 10)))
        duration = info["duration"]
        if duration <= 0 or duration > minutes * 60:
            raise BiliError(
                "analysis_duration",
                f"音视频理解需时长明确且不超过 {minutes} 分钟，请选择较短的分 P。",
            )
        if self.analyses.locked():
            raise BiliError("busy", "正在理解另一段媒体，请稍后再试。")
        async with self.analyses:
            native = plugin.native_media()
            if native:
                if not native.turn(event):
                    raise BiliError("native", "当前会话无法直接观看媒体，请确认主模型是原生 Gemini。")
                item = await plugin.store.acquire(info, audio=audio)
                limit = max(1, min(48, int(plugin.cfg("analysis_mb", 16)))) * 1024**2
                return await native.watch(event, Path(item["path"]), limit=limit)
            provider = await understanding.select_provider(
                plugin.context, event, str(plugin.cfg("gemini_provider", "")).strip()
            )
            item = await plugin.store.acquire(info, audio=audio)
            limit = max(1, min(48, int(plugin.cfg("analysis_mb", 16)))) * 1024**2
            data = await understanding.prepare(
                Path(item["path"]), duration, audio, limit, plugin.cfg("ffmpeg_path", "ffmpeg")
            )
            default = "概括这段声音的内容。" if audio else "概括这段视频中的主要画面和声音。"
            question = re.sub(
                r"(?:https?://|(?:www\.)?(?:b23\.tv|bilibili\.com)/)[^\s，。？！]+", "", question
            )
            question = BV.sub("", question).strip(" ，。")
            return await understanding.understand(
                provider, data, audio, question.strip() or default
            )

    async def act(self, event, state, action, ref, question=""):
        plugin = self.plugin
        ref = ref or state.current
        if not ref:
            raise BiliError("target", "请附上 B 站视频链接、BV 号或先点播一条视频。")
        info = await plugin.client.info(await plugin.client.resolve(ref))
        if action == "info":
            return f"{info['title']} · {info['author']} · {info['duration']} 秒 · 第 {info['page']}/{info['pages']} P\n{info['description'][:400]}"
        if action == "subtitle":
            text = await plugin.client.subtitles(info)
            result = text if len(text) <= 1700 else text[:1700] + "\n（字幕较长，仅显示前段）"
        elif action in {"understand", "listen"}:
            result = await self.analyze(event, info, action == "listen", question)
        elif action == "link":
            result = f"{info['title']}\n{info['url']}"
        elif action in {"video", "audio"}:
            audio = action == "audio"
            if audio and info["duration"] > int(plugin.cfg("voice_minutes", 15)) * 60:
                raise BiliError("voice_duration", "时长超过语音上限，可改选其他版本或索取链接。")
            item = await plugin.store.acquire(info, audio=audio)
            await plugin.send_media(event, item, audio)
            result = ""
        else:
            raise BiliError("action", "不支持的点播方式。")
        state.current = {"id": info["bvid"], "page": info["page"]}
        state.picking = False
        self.save(event, state)
        return result

    async def command(self, event, state, command):
        action, target, arg = command
        if action == "cancel":
            self.sessions.pop(self.key(event), None)
            return "已取消点播。"
        if action == "more":
            state = await self.search(event, state.query, state.page + target, state.kind, True)
            return self.listing(state)
        if action in {"search", "first"}:
            state = await self.search(event, target, 1, arg, action == "search")
            if action == "search":
                return self.listing(state)
            action, target, arg = arg, state.rows[0], ""
        return await self.act(event, state, action, target, arg)
