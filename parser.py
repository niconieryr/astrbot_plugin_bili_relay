"""B 站视频链接识别与接口客户端。

由 koishi-chat/plugins/bilibili/parser.cjs 移植为 Python/httpx 版本。
上游思路来自 AstrBot 万能解析器 astrbot_plugin_parser（MIT）。

安全约定（与原插件一致）：
- 只允许访问白名单内的 B 站域名，手动校验每一跳重定向；
- Cookie 只发送给 api.bilibili.com；
- 日志不记录消息正文、Cookie 或带签名的视频地址。
"""

from __future__ import annotations

import html
import json
import os
import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import httpx

SHORT_HOSTS = {"b23.tv", "www.b23.tv", "bili2233.cn", "www.bili2233.cn"}
VIDEO_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
API_HOST = "api.bilibili.com"
MEDIA_HOSTS = ("bilivideo.com", "bilivideo.cn", "bilivideo.net", "hdslb.com")
REDIRECT_CODES = {301, 302, 303, 307, 308}
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "Chrome/131.0.0.0 Safari/537.36"
)
QUALITY_QN = {"360P": 16, "480P": 32, "720P": 64, "1080P": 80}

_BARE_RE = re.compile(r"^(BV[0-9a-zA-Z]{10}|av\d{1,20})(?:\s+(\d{1,3}))?$")
_LINK_RE = re.compile(
    r"""https?://[^\s<>"'，。！？）】]+"""
    r"""|(?<![\w.:\/@-])(?:www\.|m\.)?(?:bilibili\.com|b23\.tv|bili2233\.cn)"""
    r"""/[^\s<>"'，。！？）】]+""",
    re.IGNORECASE,
)
_VIDEO_PATH_RE = re.compile(r"^/(?:video/)?(BV[0-9a-zA-Z]{10}|av\d{1,20})/?$")


class BiliError(Exception):
    """带稳定错误码的解析异常；message 可安全展示给用户。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def normalize_text(text: Any) -> str:
    """还原 QQ 分享卡片/转义文本里被处理的斜杠与 &。"""
    return (
        str(text or "")
        .replace("\\/", "/")
        .replace("&amp;", "&")
        .replace("&#38;", "&")
    )


def identify(text: Any) -> dict[str, Any] | None:
    """从一段文本里找出 B 站视频，返回 {id, page} 或 {short}。"""
    text = normalize_text(text)
    bare = _BARE_RE.match(text.strip())
    if bare:
        return {"id": bare.group(1), "page": max(1, int(bare.group(2) or 1))}

    for link in _LINK_RE.findall(text):
        if not re.match(r"^https?:", link, re.IGNORECASE):
            link = "https://" + link
        try:
            parsed = urlparse(link)
            host, port = parsed.hostname, parsed.port
        except ValueError:
            continue
        if parsed.username or parsed.password or (port and port != 443):
            continue
        if host in SHORT_HOSTS:
            return {"short": link}
        if host not in VIDEO_HOSTS:
            continue
        match = _VIDEO_PATH_RE.match(parsed.path)
        if not match:
            continue
        try:
            page = int(parse_qs(parsed.query).get("p", ["1"])[0])
        except (TypeError, ValueError):
            page = 1
        return {"id": match.group(1), "page": min(999, max(1, page))}
    return None


def media_url(raw: str) -> str:
    """校验媒体资源地址，防止 API 返回值把下载器引到任意主机。"""
    try:
        parsed = urlparse(raw)
        host, port = parsed.hostname, parsed.port
    except ValueError as exc:
        raise BiliError("media-url", "视频资源地址无效。") from exc
    allowed = any(
        host == domain or (host or "").endswith("." + domain)
        for domain in MEDIA_HOSTS
    )
    if (
        parsed.scheme not in ("https", "http")
        or parsed.username
        or parsed.password
        or port
        or not allowed
    ):
        raise BiliError("media-url", "视频资源地址不属于 B 站。")
    return raw


async def bounded_body(response: httpx.Response, max_bytes: int) -> bytes:
    length = response.headers.get("content-length")
    if length and length.isdigit() and int(length) > max_bytes:
        raise BiliError("size", "资源超过大小限制。")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise BiliError("size", "资源超过大小限制。")
        chunks.append(chunk)
    return b"".join(chunks)


class Budget:
    """一次解析任务的音视频总字节预算。"""

    def __init__(self, maximum: int) -> None:
        self.max = maximum
        self.used = 0


class BilibiliClient:
    def __init__(self, config: dict[str, Any], cookie: str = "") -> None:
        self.config = config
        self.cookie = cookie
        self.headers = {"User-Agent": UA, "Referer": "https://www.bilibili.com/"}
        # B 站接口国内可直连。默认不读取容器里为出海配置的 http_proxy，
        # 避免 mihomo 代理口故障时连国内请求一起挂掉（见项目 AGENTS.md 的坑）。
        self.http = httpx.AsyncClient(
            headers=self.headers,
            follow_redirects=False,
            trust_env=bool(config.get("trust_env", False)),
            timeout=httpx.Timeout(float(config.get("common_timeout", 15))),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
        )

    async def aclose(self) -> None:
        await self.http.aclose()

    def _validate(self, url: str, media: bool = False) -> None:
        try:
            parsed = urlparse(url)
            host, port = parsed.hostname, parsed.port
        except ValueError as exc:
            raise BiliError("redirect", "B 站链接重定向到不支持的地址。") from exc
        if media:
            media_url(url)
            return
        if (
            parsed.scheme != "https"
            or host not in (SHORT_HOSTS | VIDEO_HOSTS | {API_HOST})
            or port
            or parsed.username
            or parsed.password
        ):
            raise BiliError("redirect", "B 站链接重定向到不支持的地址。")

    def _request_headers(self, url: str) -> dict[str, str]:
        headers = dict(self.headers)
        if urlparse(url).hostname == API_HOST and self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    async def fetch(
        self,
        url: str,
        *,
        media: bool = False,
        timeout: float | None = None,
        max_bytes: int = 2 * 1024 * 1024,
        read_body: bool = True,
    ) -> tuple[bytes, str, str]:
        """小请求：手动跟随重定向，返回 (body, 最终 URL, content-type)。

        ``read_body=False`` 只跟踪重定向拿最终 URL，不下载正文。B 站短链现在
        会先 302 到带追踪参数的视频页、再 301 规范化，最后以 200 返回完整
        HTML（两百多 KB）；短链解析只需要 URL，读正文会误触大小上限。
        """
        effective_timeout = timeout or float(self.config.get("common_timeout", 15))
        for _ in range(6):
            self._validate(url, media)
            async with self.http.stream(
                "GET", url, headers=self._request_headers(url), timeout=effective_timeout
            ) as response:
                if response.status_code in REDIRECT_CODES:
                    location = response.headers.get("location")
                    if not location:
                        raise BiliError("redirect", "短链接没有返回视频地址。")
                    url = urljoin(url, location)
                    continue
                if not response.is_success:
                    raise BiliError(
                        "http", f"B 站请求失败（HTTP {response.status_code}）。"
                    )
                if not read_body:
                    return b"", url, response.headers.get("content-type", "")
                body = await bounded_body(response, max_bytes)
                return body, url, response.headers.get("content-type", "")
        raise BiliError("redirect", "短链接跳转次数过多。")

    async def _open_media(self, url: str, timeout: float):
        """打开流式媒体响应，返回 (response, context manager)。"""
        for _ in range(6):
            media_url(url)
            manager = self.http.stream("GET", url, headers=self.headers, timeout=timeout)
            response = await manager.__aenter__()
            if response.status_code in REDIRECT_CODES:
                location = response.headers.get("location")
                await manager.__aexit__(None, None, None)
                if not location:
                    raise BiliError("redirect", "视频资源没有返回地址。")
                url = urljoin(url, location)
                continue
            if not response.is_success:
                status = response.status_code
                await manager.__aexit__(None, None, None)
                raise BiliError("http", f"B 站媒体请求失败（HTTP {status}）。")
            return response, manager
        raise BiliError("redirect", "视频资源重定向次数过多。")

    async def download(
        self,
        urls: list[str],
        path: str,
        budget: Budget,
        timeout: float,
    ) -> None:
        """流式下载单个媒体流，带重试、总量预算与失败清理。"""
        retries = max(0, int(self.config.get("download_retries", 2)))
        for attempt in range(retries + 1):
            url = urls[attempt % len(urls)]
            counted = 0
            manager = None
            try:
                response, manager = await self._open_media(url, timeout)
                length = response.headers.get("content-length")
                if length and length.isdigit() and int(length) > budget.max - budget.used:
                    raise BiliError("size", "视频超过文件大小限制。")
                with open(path, "wb") as handle:
                    async for chunk in response.aiter_bytes(65536):
                        if budget.used + len(chunk) > budget.max:
                            raise BiliError("size", "视频超过文件大小限制。")
                        handle.write(chunk)
                        budget.used += len(chunk)
                        counted += len(chunk)
                if not counted:
                    raise BiliError("download", "视频资源为空。")
                return
            except Exception as error:
                try:
                    os.remove(path)
                except OSError:
                    pass
                budget.used -= counted
                is_size = isinstance(error, BiliError) and error.code == "size"
                if is_size or attempt == retries:
                    raise
            finally:
                if manager is not None:
                    await manager.__aexit__(None, None, None)

    async def resolve(self, candidate: dict[str, Any]) -> dict[str, Any]:
        """短链 -> 普通视频页。"""
        if not candidate.get("short"):
            return candidate
        _, final_url, _ = await self.fetch(candidate["short"], read_body=False)
        found = identify(final_url)
        if not found or found.get("short"):
            raise BiliError("unsupported", "这个 B 站链接不是普通视频，暂不支持解析。")
        return found

    async def api(self, path: str, params: dict[str, Any]) -> Any:
        url = "https://api.bilibili.com" + path
        if params:
            url += "?" + urlencode({key: str(value) for key, value in params.items()})
        body, _, _ = await self.fetch(url)
        try:
            result = json.loads(body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise BiliError("api", "B 站返回了无效数据。") from exc
        if not isinstance(result, dict):
            raise BiliError("api", "B 站返回了无效数据。")
        code = result.get("code")
        data = result.get("data")
        if code == -352 or (isinstance(data, dict) and data.get("v_voucher")):
            raise BiliError("verification", "B 站要求安全验证，请稍后再试。本轮请勿更换关键词重试。")
        if code == -101:
            raise BiliError("login", "B 站需要有效登录，请联系管理员检查登录状态。本轮请勿重试。")
        if code == -412:
            raise BiliError("restricted", "B 站暂时限制了访问，请稍后再试。本轮请勿重试。")
        if code != 0:
            raise BiliError(
                "api",
                f"B 站接口返回错误 {code if isinstance(code, int) else '未知'}，"
                "视频可能已失效或暂时受限。",
            )
        return data if data is not None else result.get("result")

    async def search(self, query: str, page: int = 1) -> list[dict[str, Any]]:
        """只取搜索结果，用户选定后再取流。"""
        query = " ".join(query.split())
        if not 1 <= len(query) <= 100 or not 1 <= page <= 50:
            raise BiliError("query", "搜索词需在 1 到 100 字之间，最多翻到第 50 页。")
        data = await self.api("/x/web-interface/wbi/search/type", {
            "search_type": "video", "keyword": query, "page": page, "page_size": 5,
        })
        if not isinstance(data, dict) or not isinstance(data.get("result"), list):
            if isinstance(data, dict) and data.get("numResults") == 0 and data.get("result") is None:
                raise BiliError("empty", "没有更多匹配的视频，请换个关键词。")
            raise BiliError("search_data", "B 站没有返回有效搜索列表，请稍后再试。")
        rows = []
        seen = set()
        for raw in data["result"]:
            if not isinstance(raw, dict):
                continue
            bvid = str(raw.get("bvid", ""))
            if not re.fullmatch(r"BV[0-9a-zA-Z]{10}", bvid) or bvid in seen:
                continue
            seen.add(bvid)
            title = re.sub(r"<[^>]*>", "", str(raw.get("title") or ""))
            rows.append({
                "id": bvid, "page": 1,
                "title": " ".join(html.unescape(title).split())[:90] or bvid,
                "author": " ".join(str(raw.get("author") or "").split())[:32],
                "duration": str(raw.get("duration") or "")[:12],
            })
            if len(rows) == 5:
                break
        if not rows and data["result"]:
            raise BiliError("search_data", "B 站搜索结果中没有可解析的视频，请稍后再试。")
        if not rows:
            raise BiliError("empty", "没有更多匹配的视频，请换个关键词。")
        return rows

    async def subtitles(self, info: dict[str, Any]) -> str:
        """按需取一条已有字幕轨，优先中文。此方法不参与视频理解。"""
        data = await self.api("/x/player/wbi/v2", {
            "bvid": info["bvid"], "cid": info["cid"],
        }) or {}
        tracks = (data.get("subtitle") or {}).get("subtitles") or []
        available = [x for x in tracks if x.get("subtitle_url")]
        if not available:
            raise BiliError("no_subtitle", "该分 P 暂无可读取的字幕，部分字幕需登录。")
        track = min(available, key=lambda x: (
            "zh" not in str(x.get("lan")), str(x.get("lan")).startswith("ai-")
        ))
        url = str(track["subtitle_url"])
        if url.startswith("//"):
            url = "https:" + url
        body, _, _ = await self.fetch(url, media=True)
        lines = []
        for row in json.loads(body).get("body") or []:
            fragment = " ".join(str(row.get("content") or "").split())
            if fragment:
                second = max(0, int(float(row.get("from", 0))))
                lines.append(f"[{second // 60:02d}:{second % 60:02d}] {fragment}")
        if not lines:
            raise BiliError("no_subtitle", "这条字幕轨没有文字。")
        return "\n".join(lines)

    async def info(self, candidate: dict[str, Any]) -> dict[str, Any]:
        video_id = candidate["id"]
        params = (
            {"aid": video_id[2:]}
            if video_id.startswith("av")
            else {"bvid": video_id}
        )
        data = await self.api("/x/web-interface/view", params) or {}
        pages = data.get("pages") or []
        bvid = data.get("bvid") or ""
        if not pages or not re.fullmatch(r"BV[0-9a-zA-Z]{10}", str(bvid)):
            raise BiliError("api", "没有找到视频分 P 信息。")
        index = (candidate["page"] - 1) % len(pages)
        part = pages[index] or {}
        title = str(data.get("title") or "")
        if len(pages) > 1:
            title += f" | 分P {index + 1}：{part.get('part') or ''}"
        suffix = f"?p={index + 1}" if index else ""
        return {
            "bvid": bvid,
            "cid": part.get("cid"),
            "page": index + 1,
            "pages": len(pages),
            "title": title,
            "description": data.get("desc") or "",
            "author": (data.get("owner") or {}).get("name") or "",
            "cover": data.get("pic") or part.get("first_frame"),
            "duration": int(part.get("duration") or data.get("duration") or 0),
            "published": data.get("pubdate"),
            "stats": data.get("stat") or {},
            "url": f"https://www.bilibili.com/video/{bvid}{suffix}",
        }

    async def streams(self, info: dict[str, Any]) -> dict[str, Any]:
        quality = str(self.config.get("video_quality") or "480P")
        qn = QUALITY_QN.get(quality, 32)
        data = await self.api(
            "/x/player/playurl",
            {
                "bvid": info["bvid"],
                "cid": info["cid"],
                "qn": qn,
                "fnval": 4048,
                "fnver": 0,
                "fourk": 0,
            },
        )
        raw_codecs = str(self.config.get("video_codecs") or "AVC,AV1,HEV")
        codecs = [item.strip().upper() for item in raw_codecs.split(",") if item.strip()]
        return choose_streams(data, qn, codecs or ["AVC", "AV1", "HEV"])

    async def cover(self, url: str | None) -> tuple[bytes, str] | None:
        if not url:
            return None
        body, _, mime = await self.fetch(
            url, media=True, max_bytes=8 * 1024 * 1024
        )
        content_type = (mime or "").split(";")[0].strip().lower()
        if content_type not in ("image/jpeg", "image/png", "image/webp"):
            return None
        return body, content_type


def choose_streams(
    data: Any, max_quality: int, codecs: list[str]
) -> dict[str, Any]:
    """从 playurl 结果中选出视频/音频流；非 AVC 需要转码。"""
    data = data or {}
    if isinstance(data.get("durl"), list) and data["durl"]:
        groups: list[list[str]] = []
        for stream in data["durl"]:
            candidates = [stream.get("url"), *(stream.get("backup_url") or [])]
            group = [media_url(item) for item in candidates if item]
            if group:
                groups.append(group)
        return {"kind": "progressive", "urls": groups, "codec": "AVC"}

    videos = [
        item
        for item in (data.get("dash") or {}).get("video", [])
        if int(item.get("id") or 0) <= max_quality
    ]
    prefix_by_codec = {
        "AVC": r"^(avc|avc1)",
        "AV1": r"^(av01|av1)",
        "HEV": r"^(hev|hvc|hevc)",
    }
    video = None
    for codec in codecs:
        prefix = prefix_by_codec.get(codec)
        if not prefix:
            continue
        matches = [
            item
            for item in videos
            if re.match(prefix, str(item.get("codecs") or ""), re.IGNORECASE)
        ]
        if matches:
            matches.sort(
                key=lambda item: (
                    int(item.get("id") or 0),
                    int(item.get("bandwidth") or 0),
                ),
                reverse=True,
            )
            video = matches[0]
            break
    audios = [
        item
        for item in (data.get("dash") or {}).get("audio", [])
        if re.match(r"^(mp4a|aac)", str(item.get("codecs") or ""), re.IGNORECASE)
    ]
    audios.sort(key=lambda item: int(item.get("bandwidth") or 0), reverse=True)
    audio = audios[0] if audios else None
    if not video or not audio:
        raise BiliError("streams", "未找到完整的音视频流，可能需要更新 B 站登录凭证。")

    def urls_of(stream: dict[str, Any]) -> list[str]:
        raw = [
            stream.get("baseUrl") or stream.get("base_url"),
            *(stream.get("backupUrl") or stream.get("backup_url") or []),
        ]
        return [media_url(item) for item in raw if item]

    return {
        "kind": "dash",
        "video": urls_of(video),
        "audio": urls_of(audio),
        "codec": "AVC" if re.match(r"^avc", str(video.get("codecs") or ""), re.IGNORECASE) else "other",
    }
