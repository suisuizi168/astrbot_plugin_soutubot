"""One image, one fresh Grok conversation, no shared chat memory."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from pathlib import Path
import re
from urllib.parse import urlsplit

from .grok_transport import GrokTransport, TransportError

ROOT = Path(__file__).resolve().parent
COOKIE_NAMES = {
    "sso",
    "sso-rw",
    "x-userid",
    "cf_clearance",
    "__cf_bm",
    "grok_device_id",
}
MESSAGES = {
    "credentials": "找片登录参数未填写完整或格式有误，请管理员检查 Grok Cookie 和 User-Agent。",
    "proxy": "找片代理地址格式有误，请管理员检查 Grok 代理设置。",
    "backend_missing": "找片依赖尚未安装，请管理员使用 AstrBot 的 Python 安装插件 requirements.txt。",
    "auth": "Grok 登录已失效或拒绝访问，请管理员检查登录参数和网络出口。",
    "blocked": "Grok 拒绝了本次连接，请管理员检查登录参数及浏览器与插件的网络出口。",
    "rate_limit": "Grok 当前请求受限，请稍后再试。",
    "timeout": "找片查询超时，请稍后再试。",
    "incomplete": "Grok 未返回完整识别结果，请稍后再试。",
    "image": "图片格式或大小不符合要求，请换一张图片再试。",
    "upstream": "找片服务暂时不可用，请稍后再试。",
}


class FindVideoError(Exception):
    def __init__(self, kind):
        self.kind = kind if kind in MESSAGES else "upstream"
        super().__init__(MESSAGES[self.kind])


def parse_credentials(cookie: str, user_agent: str) -> tuple[dict, str]:
    cookie = cookie.strip()
    user_agent = user_agent.strip()
    if cookie.lower().startswith("cookie:"):
        cookie = cookie[7:].strip()
    if not user_agent or any(ord(c) < 32 or ord(c) == 127 for c in cookie + user_agent):
        raise FindVideoError("credentials")
    values = {}
    for entry in cookie.split(";"):
        name, sep, value = entry.strip().partition("=")
        if name not in COOKIE_NAMES:
            continue
        if not sep or not value or (name in values and values[name] != value):
            raise FindVideoError("credentials")
        values[name] = value
    if not values.get("sso"):
        raise FindVideoError("credentials")
    uid = values.get("x-userid", "")
    if uid and not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", uid):
        raise FindVideoError("credentials")
    return values, "; ".join(f"{key}={value}" for key, value in values.items())


class FindVideoClient:
    def __init__(self, cookie="", user_agent="", proxy="", timeout=180):
        self._cookie = cookie
        self._user_agent = user_agent.strip()
        self._proxy = proxy.strip()
        self._timeout = timeout
        self._transport = None

    def validate(self):
        values, header = parse_credentials(self._cookie, self._user_agent)
        if self._proxy:
            try:
                parts = urlsplit(self._proxy)
                valid = (
                    parts.scheme in {"http", "https"} and parts.hostname and parts.port
                )
            except ValueError:
                valid = False
            if not valid or any(ord(c) < 32 for c in self._proxy):
                raise FindVideoError("proxy")
        if self._transport is None:
            try:
                self._transport = GrokTransport(self._user_agent, self._proxy)
            except (ImportError, OSError):
                raise FindVideoError("backend_missing") from None
        return values, header

    async def identify(self, image) -> str:
        try:
            async with asyncio.timeout(self._timeout):
                values, header = self.validate()
                if not 0 < len(
                    image.data
                ) <= 5 * 1024 * 1024 or image.content_type not in {
                    "image/png",
                    "image/jpeg",
                    "image/webp",
                }:
                    raise FindVideoError("image")
                return await self._identify(image, values, header)
        except FindVideoError:
            raise
        except TransportError as exc:
            raise FindVideoError(exc.kind) from None
        except TimeoutError:
            raise FindVideoError("timeout") from None
        except Exception as exc:
            # Never expose upstream exception text: it may contain credentials/URLs.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            kind = getattr(exc, "kind", "")
            raise FindVideoError(
                "auth"
                if status == 401 or kind == "auth"
                else "blocked"
                if status == 403
                else "rate_limit"
                if status == 429 or kind == "rate_limit"
                else "timeout"
                if kind == "timeout"
                else "upstream"
            ) from None

    async def _identify(self, image, values, header):
        uid, file_id = await self._transport.upload(
            header, values.get("x-userid", ""), image
        )
        prompt = (ROOT / "findvideo_prompt.txt").read_text(encoding="utf-8").strip()
        chunks = []
        async with aclosing(
            self._transport.stream_answer(header, uid, file_id, prompt)
        ) as stream:
            async for text in stream:
                chunks.append(text)
        # Render cards are browser markup, not text intended for chat delivery.
        answer = "".join(chunks)
        answer = re.sub(
            r"<grok:render\b[\s\S]*?(?:</grok:render>|$)", "", answer
        ).strip()
        if not answer:
            raise FindVideoError("incomplete")
        return (
            answer if len(answer) <= 4000 else answer[:4000] + "\n（结果过长，已截断）"
        )

    async def close(self):
        # All sockets/HTTP sessions are scoped to an individual request.
        # Workflow shutdown cancels and awaits those requests before calling here.
        self._transport = None
