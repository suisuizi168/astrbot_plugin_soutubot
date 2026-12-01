"""Minimal single-image Grok Web transport written for this plugin.

Wire format reference: anojndr/grok.com-to-openai, commit 94cc503.
No upstream modules, server, account pool, browser, or chat storage are used.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from urllib.parse import urlsplit

BASE = "https://grok.com"
UPLOAD = BASE + "/rest/app-chat/upload-file-v2/"
WS_LOG = logging.Logger("soutubot.grok.transport")
WS_LOG.disabled = True  # Frame/debug logs can contain authentication headers.


class TransportError(Exception):
    def __init__(self, kind="upstream"):
        self.kind = kind
        super().__init__(kind)


def object_value(value):
    return value if isinstance(value, dict) else {}


def check_status(response, accepted=(200,)):
    if response.status_code not in accepted:
        raise TransportError(
            {401: "auth", 403: "blocked", 429: "rate_limit"}.get(
                response.status_code, "upstream"
            )
        )


def event_error(value):
    info = object_value(value)
    code = str(info.get("code", "")) + " " + str(info.get("kind", ""))
    raise TransportError(
        "rate_limit" if "usage_limit" in code or "rate_limit" in code else "upstream"
    )


class GrokTransport:
    def __init__(self, user_agent, proxy):
        # Lazy imports keep other plugin modules available if installation fails.
        from curl_cffi.requests import AsyncSession
        from websockets.asyncio.client import connect

        self.http_factory = AsyncSession
        self.ws_connect = connect
        self.user_agent = user_agent
        self.proxy = proxy or None

    async def upload(self, cookie, uid, image):
        headers = {
            "Cookie": cookie,
            "User-Agent": self.user_agent,
            "Origin": BASE,
            "Referer": BASE + "/",
        }
        settings = dict(impersonate="chrome", proxy=self.proxy, trust_env=False)
        async with self.http_factory(**settings) as http:
            if not uid:
                auth = await http.get(
                    BASE + "/api/auth/session",
                    headers=headers,
                    timeout=15,
                    allow_redirects=False,
                )
                check_status(auth)
                identity = object_value(auth.json())
                uid = (
                    object_value(identity.get("user")).get("id")
                    or object_value(identity.get("session")).get("userId")
                    or identity.get("userId")
                )
            if (
                not isinstance(uid, str)
                or not uid
                or any(
                    c
                    not in "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_"
                    for c in uid
                )
            ):
                raise TransportError("auth")
            extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[
                image.content_type
            ]
            init = await http.post(
                UPLOAD + "init",
                headers=headers,
                json={
                    "fileName": "frame." + extension,
                    "fileMimeType": image.content_type,
                    "sizeBytes": len(image.data),
                    "multipartSupported": False,
                },
                timeout=30,
                allow_redirects=False,
            )
            check_status(init)
            upload = object_value(init.json())
            upload_id = upload.get("uploadId")
            target = object_value(upload.get("singlePut"))
            address = target.get("url", "")
            parts = urlsplit(address)
            if (
                not upload_id
                or parts.scheme != "https"
                or not parts.hostname
                or parts.username
                or parts.password
            ):
                raise TransportError("upstream")
            required = object_value(target.get("requiredHeaders"))
            put_headers = {"User-Agent": self.user_agent}
            for key, value in required.items():
                if (
                    not isinstance(key, str)
                    or not isinstance(value, str)
                    or key.lower()
                    in {"cookie", "authorization", "host", "proxy-authorization"}
                ):
                    raise TransportError("upstream")
                put_headers[key] = value
            # A separate cookie jar ensures the signed storage request has no login cookies.
            async with self.http_factory(**settings) as storage:
                put = await storage.put(
                    address,
                    headers=put_headers,
                    data=image.data,
                    timeout=60,
                    allow_redirects=False,
                )
                check_status(put, (200, 201, 204))
            complete = await http.post(
                UPLOAD + "complete",
                headers=headers,
                json={
                    "presigned": {"uploadId": upload_id},
                },
                timeout=30,
                allow_redirects=False,
            )
            check_status(complete)
            for attempt in range(20):
                if attempt:
                    await asyncio.sleep(0.5)
                status = await http.get(
                    UPLOAD + "status",
                    headers=headers,
                    params={"uploadId": upload_id},
                    timeout=15,
                    allow_redirects=False,
                )
                check_status(status)
                record = object_value(status.json())
                if str(record.get("status", "")).upper() == "ERROR":
                    raise TransportError("upstream")
                file_id = object_value(record.get("fileMetadata")).get("fileMetadataId")
                if isinstance(file_id, str) and file_id:
                    return uid, file_id
            raise TransportError("incomplete")

    async def stream_answer(self, cookie, uid, file_id, prompt):
        """Yield answer deltas; normal iterator exhaustion means completed response."""
        headers = {"Cookie": cookie, "Accept-Language": "zh-CN,zh;q=0.9"}
        async with self.ws_connect(
            "wss://grok.com/ws/mgw/?uid=" + uid,
            additional_headers=headers,
            origin=BASE,
            user_agent_header=self.user_agent,
            proxy=self.proxy,
            open_timeout=15,
            close_timeout=5,
            max_size=8 * 1024 * 1024,
            logger=WS_LOG,
        ) as socket:

            async def send(kind, session_id=None, **payload):
                envelope = {
                    "event": {"type": kind, "event_id": str(uuid.uuid4()), **payload}
                }
                if session_id:
                    envelope["session_id"] = session_id
                await socket.send(json.dumps(envelope, ensure_ascii=False))

            async def receive(seconds):
                raw = await asyncio.wait_for(socket.recv(), seconds)
                envelope = object_value(json.loads(raw))
                event = object_value(envelope.get("event"))
                if event.get("type") == "error":
                    event_error(event.get("error"))
                return envelope, event

            await send(
                "session.create",
                session={
                    "model": "fast",
                    "x_grok": {
                        "is_temporary": True,
                        "disable_memory": True,
                        "keep_context": False,
                        "use_chunk": True,
                        "disable_artifact": True,
                        "enable_image_generation": False,
                        "enable_side_by_side": False,
                        "protocol_capabilities": [
                            "conversation_attached",
                            "custom_methods_v1",
                        ],
                    },
                },
            )
            async with asyncio.timeout(20):
                while True:
                    envelope, event = await receive(15)
                    if event.get("type") == "session.created":
                        session_id = envelope.get("session_id")
                        if not isinstance(session_id, str) or not session_id:
                            raise TransportError("incomplete")
                        break
            await send(
                "conversation.item.create",
                session_id,
                item={
                    "role": "user",
                    "type": "message",
                    "x_grok": {
                        "client_message_id": str(uuid.uuid4()),
                        "input_chunks": [
                            {"mention": {"file_mention": {"file_id": file_id}}},
                            {"text": {"text": prompt}},
                        ],
                    },
                },
            )
            await send("response.create", session_id)
            channel_format = None
            received = 0
            while True:
                envelope, event = await receive(60)
                kind = event.get("type")
                if kind == "response.done":
                    if (
                        object_value(event.get("response")).get("status") != "completed"
                        or not received
                    ):
                        raise TransportError("incomplete")
                    return
                if kind == "response.grok.output":
                    error = object_value(event.get("output")).get("stream_error")
                    if error:
                        event_error(error)
                text = ""
                if kind == "response.chunk":
                    info = object_value(object_value(event.get("chunk")).get("text"))
                    channel = str(info.get("channel", "")).upper()
                    if not any(
                        label in channel
                        for label in ("THINKING", "NOTETAKER", "REASONING")
                    ):
                        text = info.get("text", "")
                elif kind == "response.output_text.delta":
                    text = event.get("delta", "")
                if not isinstance(text, str) or not text:
                    continue
                # Some gateways expose both representations; consume only the first.
                if channel_format is None:
                    channel_format = kind
                if kind == channel_format:
                    received += len(text)
                    if received > 64000:
                        raise TransportError("incomplete")
                    yield text
