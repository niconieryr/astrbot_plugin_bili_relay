"""AstrBot 版 B 站群聊视频解析插件。

从 koishi-chat/plugins/bilibili（其本身移植自 astrbot_plugin_parser，MIT）
完整移植：链接/短链/分享卡片/BV/av 号/分 P/引用识别、信息卡、DASH 下载与
FFmpeg 合并、缓存、防抖、QQ 表情仲裁。全程不调用 LLM。

与 Koishi 版的差异：
- 事件入口改为 AstrBot 的群消息过滤器，识别到链接后 stop_event；
- 媒体 HTTP 服务由插件自带 aiohttp 提供（默认 http://astrbot:6197）；
- FFmpeg 使用系统路径或配置指定的可执行文件；
- 信息卡截图改用容器内已有的 Playwright + Chromium。
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import (
    At,
    Image,
    Json,
    Node,
    Nodes,
    Plain,
    Reply,
    Video,
)
from astrbot.api.star import Context, Star, StarTools

from .arbiter import compete
from .card import render_card, summary
from .media import MediaStore
from .parser import BilibiliClient, BiliError, identify

PLUGIN_NAME = "astrbot_plugin_bili_relay"


def _parse_id_list(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [item.strip() for item in str(raw or "").split(",") if item.strip()]


class BilibiliPlugin(Star):
    def __init__(
        self, context: Context, config: AstrBotConfig | dict | None = None
    ) -> None:
        super().__init__(context, config)
        self.config: Any = config or {}
        self.data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.cache_dir = self.data_dir / "cache"
        self.client = BilibiliClient(self._snapshot(), cookie=self._load_cookie())
        self.store = MediaStore(self.cache_dir, self._snapshot(), self.client)
        self.inflight: set[str] = set()
        self.recent: dict[str, float] = {}
        self._cleanup_task: asyncio.Task | None = None
        self.delivery_mode = str(self.cfg("delivery_mode", "http") or "http")

    # ---------------------------------------------------------------- 配置

    def cfg(self, key: str, default: Any = None) -> Any:
        value = (
            self.config.get(key, default) if hasattr(self.config, "get") else default
        )
        return default if value is None else value

    def flag(self, key: str, default: bool = False) -> bool:
        value = self.cfg(key, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    def _snapshot(self) -> dict[str, Any]:
        keys = (
            "trust_env",
            "common_timeout",
            "download_timeout",
            "download_retries",
            "video_quality",
            "video_codecs",
            "max_concurrency",
            "max_size_mb",
            "max_duration_minutes",
            "ffmpeg_path",
            "cache_minutes",
            "max_cached_videos",
        )
        defaults = {
            "trust_env": False,
            "common_timeout": 15,
            "download_timeout": 280,
            "download_retries": 2,
            "video_quality": "480P",
            "video_codecs": "AVC,AV1,HEV",
            "max_concurrency": 2,
            "max_size_mb": 150,
            "max_duration_minutes": 20,
            "ffmpeg_path": "ffmpeg",
            "cache_minutes": 60,
            "max_cached_videos": 6,
        }
        return {key: self.cfg(key, defaults[key]) for key in keys}

    def _load_cookie(self) -> str:
        raw = str(self.cfg("cookie_file", "") or "").strip()
        if not raw:
            return ""
        path = Path(raw)
        if not path.is_absolute():
            path = self.data_dir / path
        try:
            cookies = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("B站解析：Cookie 文件读取失败，改用游客模式。")
            return ""
        pairs = [
            f"{key}={value}"
            for key, value in cookies.items()
            if re.fullmatch(r"[A-Za-z_]\w*", str(key))
            and isinstance(value, str)
            and not re.search(r"[\r\n;]", value)
        ]
        # Cookie 只发给 api.bilibili.com，绝不写入日志。
        return "; ".join(pairs)

    # ------------------------------------------------------------ 生命周期

    async def initialize(self) -> None:
        for directory in (self.data_dir, self.cache_dir):
            directory.mkdir(parents=True, exist_ok=True)
        try:
            await self.store.cleanup()
        except Exception:
            logger.warning("B站解析：缓存初始化清理失败。")
        if self.delivery_mode == "http":
            try:
                await self.store.start_server(
                    str(self.cfg("media_bind", "0.0.0.0") or "0.0.0.0"),
                    int(self.cfg("media_port", 6197)),
                )
                logger.info(
                    "B站解析：媒体服务已监听 %s:%s",
                    self.cfg("media_bind", "0.0.0.0"),
                    self.cfg("media_port", 6197),
                )
            except Exception as error:
                # 端口被占用时自动降级，不让整个插件失效。
                logger.warning(
                    "B站解析：媒体服务启动失败（%s），改用 AstrBot 内置文件服务。",
                    type(error).__name__,
                )
                self.delivery_mode = "astrbot_file"
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def terminate(self) -> None:
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None
        await self.store.close()
        await self.client.aclose()

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(600)
            try:
                await self.store.cleanup()
            except Exception:
                logger.warning("B站解析：定时缓存清理失败。")

    # ------------------------------------------------------------ 消息提取

    def _collect_text(self, event: AstrMessageEvent) -> str:
        parts: list[str] = []
        chain = getattr(event.message_obj, "message", None) or []
        include_quote = self.flag("enable_reply_parse", True)

        def add(value: Any, limit: int = 4000) -> None:
            if isinstance(value, str) and value and len(value) < limit:
                if not value.startswith(("base64://", "data:")):
                    parts.append(value)
            elif isinstance(value, (dict, list)):
                parts.append(json.dumps(value, ensure_ascii=False)[:limit])

        def walk(components: Any) -> None:
            for component in components or []:
                if isinstance(component, Plain):
                    add(getattr(component, "text", ""))
                elif isinstance(component, Json):
                    add(getattr(component, "data", None))
                elif isinstance(component, Reply):
                    if include_quote:
                        add(getattr(component, "message_str", ""))
                        add(getattr(component, "text", ""))
                        walk(getattr(component, "chain", None))
                else:
                    for attribute in ("url", "text", "content", "title"):
                        add(getattr(component, attribute, None))

        walk(chain)
        add(event.get_message_str())
        # 兜底：OneBot 原始段，覆盖适配器未识别的卡片类型。
        raw = getattr(event.message_obj, "raw_message", None)
        segments = None
        if isinstance(raw, dict):
            segments = raw.get("message")
        elif hasattr(raw, "get"):
            segments = raw.get("message")
        if isinstance(segments, list):
            for segment in segments:
                if not isinstance(segment, dict):
                    continue
                data = segment.get("data") or {}
                for key in ("text", "url", "data", "content"):
                    add(data.get(key))
        # OneBot 可能在消息链、纯文本和原始段中重复提供同一条 BV 号。
        return "\n".join(dict.fromkeys(part.strip() for part in parts if part.strip()))

    def _eligible(self, event: AstrMessageEvent) -> bool:
        platform = str(event.get_platform_name() or "")
        if "aiocqhttp" not in platform and "onebot" not in platform:
            return False
        group_id = str(event.get_group_id() or "")
        if not group_id or event.get_sender_id() == event.get_self_id():
            return False
        whitelist = _parse_id_list(self.cfg("group_whitelist", ""))
        blacklist = _parse_id_list(self.cfg("group_blacklist", ""))
        if group_id in blacklist or (whitelist and group_id not in whitelist):
            return False
        mentions = [
            str(getattr(component, "qq", ""))
            for component in (getattr(event.message_obj, "message", None) or [])
            if isinstance(component, At)
        ]
        meaningful = [item for item in mentions if item and item != "all"]
        self_id = str(event.get_self_id() or "")
        if meaningful and self_id not in meaningful:
            return False
        if self.flag("require_at", False) and self_id not in meaningful:
            return False
        return True

    # ---------------------------------------------------------------- 发送

    async def _build_card(self, info: dict[str, Any]) -> Image | Plain:
        """Build the first entry in the forwarded message.

        Args:
            info: Parsed metadata for the selected video page.

        Returns:
            The rendered card, or a text summary when rendering is disabled or fails.
        """
        if str(self.cfg("card_mode", "image") or "image") != "image":
            return Plain(summary(info))
        cover = None
        try:
            cover = await self.client.cover(info.get("cover"))
        except Exception:
            pass
        try:
            return Image.fromBytes(await render_card(info, cover))
        except Exception:
            logger.warning("Could not render the Bilibili card, using a text summary.")
            return Plain(summary(info))

    async def _build_video(self, item: dict[str, Any]) -> Video:
        """Prepare a cached video for delivery through OneBot.

        Args:
            item: Media store entry for the downloaded video.

        Returns:
            A video segment using the configured delivery mode.

        Raises:
            BiliError: If the base64 delivery mode conflicts with the callback URL.
        """
        mode = self.delivery_mode
        if mode == "astrbot_file":
            from astrbot.core import file_token_service

            token = await file_token_service.register_file(
                item["path"],
                timeout=float(self.cfg("cache_minutes", 60)) * 60,
                single_use=False,
            )
            origin = str(self.cfg("astrbot_file_base", "http://astrbot:6185")).rstrip(
                "/"
            )
            video = Video.fromURL(f"{origin}/api/file/{token}")
        elif mode == "base64":
            from astrbot.core import astrbot_config

            if astrbot_config.get("callback_api_base"):
                raise BiliError(
                    "delivery",
                    "base64 模式与 callback_api_base 不兼容，请改用 http 模式。",
                )
            payload = base64.b64encode(Path(item["path"]).read_bytes()).decode("ascii")
            video = Video.fromBase64(payload)
        else:
            origin = str(
                self.cfg("media_origin", "http://astrbot:6197") or "http://astrbot:6197"
            ).rstrip("/")
            video = Video.fromURL(f"{origin}/bilibili-media/{item['token']}/video.mp4")
        return video

    # ---------------------------------------------------------------- 主流程

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=900)
    async def on_group_message(self, event: AstrMessageEvent) -> None:
        if not self._eligible(event):
            return
        candidate = identify(self._collect_text(event))
        if not candidate:
            return
        # 与 Koishi 中间件一致：识别到 B 站视频就吞掉这条消息，不交给 LLM。
        event.stop_event()
        scope = f"{event.get_self_id()}:{event.get_group_id()}"
        link_key = f"{scope}:{json.dumps(candidate, sort_keys=True)}"
        now = time.time() * 1000
        for key, expiry in list(self.recent.items()):
            if expiry <= now:
                self.recent.pop(key, None)
        if link_key in self.inflight or self.recent.get(link_key, 0) > now:
            return

        self.inflight.add(link_key)
        resource_key: str | None = None
        card: Image | Plain | None = None
        try:
            if self.flag("arbiter", True):
                won = await compete(
                    getattr(event, "bot", None),
                    message_id=getattr(event.message_obj, "message_id", None),
                    timestamp=int(getattr(event.message_obj, "timestamp", time.time())),
                    self_id=event.get_self_id(),
                )
                if not won:
                    return
            info = await self.client.info(await self.client.resolve(candidate))
            resource_key = f"{scope}:{info['bvid']}:{info['page']}"
            if (
                resource_key in self.inflight
                or self.recent.get(resource_key, 0) > time.time() * 1000
            ):
                return
            self.inflight.add(resource_key)
            if self.flag("send_card", True):
                card = await self._build_card(info)
            item = await self.store.acquire(info)
            video = await self._build_video(item)
            if card is None:
                message = MessageChain([video])
            else:
                nodes = [
                    Node(uin=str(event.get_self_id()), name="B站解析", content=[part])
                    for part in (card, video)
                ]
                message = MessageChain([Nodes(nodes)])
                card = None  # Avoid resending the card if forward delivery fails.
            await event.send(message)
            expires = (
                time.time() * 1000 + float(self.cfg("debounce_seconds", 300)) * 1000
            )
            self.recent[link_key] = expires
            self.recent[resource_key] = expires
            # 只记录结果与大小，不写群号、消息正文、Cookie 或签名地址。
            logger.info(
                "B站视频解析发送完成（第 %d P，%d KB）。",
                info["page"],
                round(item["size"] / 1024),
            )
        except Exception as error:
            if isinstance(error, BiliError):
                logger.warning("B站视频解析失败：%s", error.code)
                tip = error.message
            else:
                logger.warning("B站视频解析失败：%s", type(error).__name__)
                tip = "解析或发送失败，请稍后再试。"
            fallback = MessageChain([card] if card is not None else [])
            if self.flag("show_failure_tip", True):
                separator = "\n" if isinstance(card, Plain) else ""
                fallback.chain.append(Plain(f"{separator}B站解析：{tip}"))
            if fallback.chain:
                try:
                    await event.send(fallback)
                except Exception:
                    pass
            self.recent[link_key] = time.time() * 1000 + 15000
        finally:
            self.inflight.discard(link_key)
            if resource_key:
                self.inflight.discard(resource_key)
