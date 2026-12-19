"""视频下载、FFmpeg 合并、缓存与带 Range 的媒体 HTTP 服务。

由 koishi-chat/plugins/bilibili/media.cjs 移植。Koishi 版把 HTTP 服务挂在
框架自带的 server 上；AstrBot 版用 aiohttp 在容器内独立监听（默认 6197），
NapCat 通过同一 Docker 网络访问 http://astrbot:6197/... 拉取视频。
"""

from __future__ import annotations

import asyncio
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from aiohttp import web

from .parser import BilibiliClient, BiliError, Budget

TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


async def run_ffmpeg(
    binary: str, args: list[str], timeout: float
) -> None:
    """执行合并；超时强杀，诊断输出不写日志（里面可能含签名 URL）。"""
    try:
        process = await asyncio.create_subprocess_exec(
            binary,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise BiliError("ffmpeg", "视频合并工具不可用。") from exc
    try:
        _, _ = await asyncio.wait_for(
            asyncio.gather(process.wait(), process.stderr.read()), timeout=timeout
        )
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            process.kill()
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise BiliError("ffmpeg", "视频合并失败或超时。") from exc
    if process.returncode != 0:
        raise BiliError("ffmpeg", "视频合并失败或超时。")


class MediaStore:
    def __init__(
        self,
        root: Path,
        config: dict[str, Any],
        client: BilibiliClient,
    ) -> None:
        self.root = root
        self.config = config
        self.client = client
        self.files: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.busy: set[str] = set()
        self.active = 0
        self._runner: web.AppRunner | None = None

    async def acquire(self, info: dict[str, Any], *, audio: bool = False) -> dict[str, Any]:
        key = f"{info['bvid']}:{info['page']}"
        if audio:
            key += ":audio"
        old = self.jobs.get(key)
        if old and old["expires"] > time.time() * 1000 and Path(old["path"]).exists():
            return old
        limit = max(1, int(self.config.get("max_concurrency", 2)))
        if self.active >= limit:
            raise BiliError("busy", "正在解析其他视频，请稍后再试。")
        max_minutes = int(self.config.get("max_duration_minutes", 20))
        if int(info.get("duration") or 0) > max_minutes * 60:
            raise BiliError("duration", f"视频超过 {max_minutes} 分钟，已跳过下载。")

        self.active += 1
        token = uuid.uuid4().hex
        directory = self.root / token
        self.busy.add(token)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            streams = await self.client.streams(info)
            budget = Budget(int(self.config.get("max_size_mb", 150)) * 1024 * 1024)
            output = directory / ("audio.mp3" if audio else "video.mp4")
            args: list[str] = []
            timeout = float(self.config.get("download_timeout", 280))

            if audio and streams["kind"] == "dash":
                audio_path = directory / "audio.input"
                await self.client.download(streams["audio"], str(audio_path), budget, timeout)
                args += ["-i", str(audio_path), "-map", "0:a:0"]
            elif streams["kind"] == "dash":
                video_path = directory / "video.input"
                audio_path = directory / "audio.input"
                # 串行下载，保证共享字节预算与取消行为确定。
                await self.client.download(streams["video"], str(video_path), budget, timeout)
                await self.client.download(streams["audio"], str(audio_path), budget, timeout)
                args += [
                    "-i", str(video_path), "-i", str(audio_path),
                    "-map", "0:v:0", "-map", "1:a:0",
                ]
            else:
                inputs: list[str] = []
                for index, urls in enumerate(streams["urls"]):
                    part = directory / f"part-{index}.input"
                    await self.client.download(urls, str(part), budget, timeout)
                    inputs.append(str(part))
                if len(inputs) == 1:
                    args += ["-i", inputs[0]]
                else:
                    manifest = directory / "concat.txt"
                    # manifest 里只允许出现插件自己生成的文件名。
                    manifest.write_text(
                        "\n".join(f"file '{Path(item).name}'" for item in inputs),
                        encoding="utf-8",
                    )
                    args += ["-f", "concat", "-safe", "1", "-i", str(manifest)]
                if not audio:
                    args += ["-map", "0:v:0"]
                args += ["-map", "0:a:0"]

            if audio:
                args += ["-vn", "-c:a", "libmp3lame", "-b:a", "128k"]
            elif streams["codec"] == "AVC":
                args += ["-c", "copy"]
            else:
                args += [
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
                    "-c:a", "aac",
                ]
            if not audio:
                args += ["-movflags", "+faststart"]
            args.append(str(output))
            await run_ffmpeg(
                str(self.config.get("ffmpeg_path") or "ffmpeg"), args, timeout
            )

            size = output.stat().st_size
            if not size or size > budget.max:
                raise BiliError("size", "合并后的视频超过文件大小限制。")
            for entry in directory.iterdir():
                if entry.name != output.name:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)

            now = time.time() * 1000
            item = {
                "token": token,
                "path": str(output),
                "name": output.name,
                "size": size,
                "created": now,
                "expires": now + int(self.config.get("cache_minutes", 60)) * 60000,
            }
            self.files[token] = item
            self.jobs[key] = item
            await self.cleanup()
            return item
        except (Exception, asyncio.CancelledError):
            shutil.rmtree(directory, ignore_errors=True)
            raise
        finally:
            self.busy.discard(token)
            self.active -= 1

    async def cleanup(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        now = time.time() * 1000
        maximum = max(1, int(self.config.get("max_cached_videos", 6)))
        recent = sorted(self.files.values(), key=lambda item: -item["created"])
        for index, item in enumerate(recent):
            if item["expires"] <= now or (
                index >= maximum and now - item["created"] > 120000
            ):
                self.files.pop(item["token"], None)
                shutil.rmtree(Path(item["path"]).parent, ignore_errors=True)
        for key, item in list(self.jobs.items()):
            if item["token"] not in self.files:
                self.jobs.pop(key, None)
        ttl = int(self.config.get("cache_minutes", 60)) * 60000
        for entry in self.root.iterdir():
            if not TOKEN_RE.match(entry.name) or entry.name in self.busy:
                continue
            if entry.name in self.files:
                continue
            try:
                if now - entry.stat().st_mtime * 1000 > ttl:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass

    async def serve(self, request: web.Request) -> web.StreamResponse:
        token = request.match_info.get("token", "")
        name = request.match_info.get("name", "")
        item = self.files.get(token)
        if not item or item["expires"] <= time.time() * 1000 or name != item.get("name", "video.mp4"):
            raise web.HTTPNotFound()
        size = int(item["size"])
        start, end, status = 0, size - 1, 200
        range_header = request.headers.get("Range")
        headers: dict[str, str] = {
            "Content-Type": "audio/mpeg" if name == "audio.mp3" else "video/mp4",
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=60",
        }
        if range_header:
            match = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
            if not match or (not match.group(1) and not match.group(2)):
                raise web.HTTPRequestRangeNotSatisfiable(
                    headers={"Content-Range": f"bytes */{size}"}
                )
            if not match.group(1):
                start = max(0, size - int(match.group(2)))
            else:
                start = int(match.group(1))
                if match.group(2):
                    end = min(end, int(match.group(2)))
            if start > end or start >= size:
                raise web.HTTPRequestRangeNotSatisfiable(
                    headers={"Content-Range": f"bytes */{size}"}
                )
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(end - start + 1)
        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)
        if request.method != "HEAD":
            with open(item["path"], "rb") as handle:
                handle.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = handle.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    await response.write(chunk)
                    remaining -= len(chunk)
        await response.write_eof()
        return response

    async def start_server(self, host: str, port: int) -> None:
        app = web.Application()
        # aiohttp 的 add_get 默认 allow_head=True，HEAD 会复用同一个 handler。
        app.router.add_get("/bilibili-media/{token}/{name}", self.serve)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            site = web.TCPSite(runner, host, port)
            await site.start()
        except Exception:
            await runner.cleanup()
            raise
        self._runner = runner

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
