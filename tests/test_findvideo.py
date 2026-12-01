"""Film lookup contracts: admission, transport boundaries, and cancellation."""

import asyncio
from collections import deque
import importlib
import io
import json
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

import test_main_contract as contract
from test_nickname_commands import At, event_for

client_module = importlib.import_module(f"{contract.PACKAGE_NAME}.findvideo_client")
transport_module = importlib.import_module(f"{contract.PACKAGE_NAME}.grok_transport")
workflow = importlib.import_module(f"{contract.PACKAGE_NAME}.findvideo_workflow")
nickname = importlib.import_module(f"{contract.PACKAGE_NAME}.nickname_commands")


def picture():
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(buffer, format="PNG")
    return types.SimpleNamespace(
        data=buffer.getvalue(), content_type="image/png", filename="fixture.png"
    )


class CredentialsTests(unittest.TestCase):
    def test_allowlist_and_consistent_duplicates(self):
        values, header = client_module.parse_credentials(
            "Cookie: sso=fixture; x-userid=user; tracker=omit; sso=fixture",
            "test-agent",
        )
        self.assertEqual(values, {"sso": "fixture", "x-userid": "user"})
        self.assertNotIn("tracker", header)

    def test_missing_or_injected_headers_are_rejected_without_echo(self):
        for cookie, ua in (
            ("sso=secret\r\nX: bad", "agent"),
            ("sso=secret", ""),
            ("cf_clearance=secret", "agent"),
            ("sso=secret;sso=other", "agent"),
            ("sso=secret;x-userid=a&b", "agent"),
        ):
            with self.assertRaises(client_module.FindVideoError) as error:
                client_module.parse_credentials(cookie, ua)
            self.assertNotIn("secret", str(error.exception))


class FakeHTTP:
    def __init__(self, statuses, calls, settings):
        self.statuses = statuses
        self.calls = calls
        self.settings = settings
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        status, data = self.statuses.popleft()
        return types.SimpleNamespace(status_code=status, json=lambda: data)

    async def get(self, url, **kwargs):
        return await self.request("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.request("POST", url, **kwargs)

    async def put(self, url, **kwargs):
        return await self.request("PUT", url, **kwargs)


class FakeSocket:
    def __init__(self, events):
        self.events = deque(events)
        self.sent = []
        self.closed = False
        self.waiting = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self):
        if not self.events:
            self.waiting.set()
            await asyncio.Event().wait()
        return json.dumps(self.events.popleft())


def frame(kind, **data):
    return {"session_id": "new-session", "event": {"type": kind, **data}}


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def make_transport(self, responses=(), events=()):
        transport = object.__new__(transport_module.GrokTransport)
        transport.proxy = "http://127.0.0.1:10808"
        transport.user_agent = "fixture-agent"
        self.http_calls = []
        self.sessions = []
        pending = deque(responses)

        def factory(**settings):
            session = FakeHTTP(pending, self.http_calls, settings)
            self.sessions.append(session)
            return session

        transport.http_factory = factory
        self.socket = FakeSocket(events)
        transport.ws_connect = Mock(return_value=self.socket)
        return transport

    async def test_upload_uses_same_proxy_and_no_cookie_for_storage(self):
        transport = self.make_transport(
            [
                (200, {"user": {"id": "fixture-user"}}),
                (
                    200,
                    {
                        "uploadId": "upload-1",
                        "singlePut": {
                            "url": "https://storage.example/file?signature=fixture",
                            "requiredHeaders": {"Content-Type": "image/png"},
                        },
                    },
                ),
                (200, {}),
                (200, {}),
                (200, {"fileMetadata": {"fileMetadataId": "file-1"}}),
            ]
        )
        self.assertEqual(
            await transport.upload("sso=fixture", "", picture()),
            ("fixture-user", "file-1"),
        )
        self.assertEqual(
            [x[0] for x in self.http_calls], ["GET", "POST", "PUT", "POST", "GET"]
        )
        for method, url, kwargs in self.http_calls:
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual("Cookie" in kwargs["headers"], method != "PUT")
        self.assertEqual(len(self.sessions), 2)
        for session in self.sessions:
            self.assertTrue(session.closed)
            self.assertFalse(session.settings["trust_env"])
            self.assertEqual(session.settings["proxy"], transport.proxy)

    async def test_http_errors_stop_pipeline_without_echo(self):
        for status, kind in ((401, "auth"), (403, "blocked"), (429, "rate_limit")):
            transport = self.make_transport([(status, {"error": "secret"})])
            with self.assertRaises(transport_module.TransportError) as error:
                await transport.upload("sso=fixture", "user", picture())
            self.assertEqual(error.exception.kind, kind)
            self.assertEqual(len(self.http_calls), 1)
            self.assertNotIn("secret", str(error.exception))

    async def test_new_session_payload_and_stream_omit_reasoning(self):
        transport = self.make_transport(
            events=[
                frame("session.created"),
                frame(
                    "response.chunk",
                    chunk={
                        "text": {"channel": "THINKING", "text": "private reasoning"}
                    },
                ),
                frame("response.chunk", chunk={"text": {"text": "作品："}}),
                frame("response.output_text.delta", delta="duplicate"),
                frame("response.chunk", chunk={"text": {"text": "未知"}}),
                frame("response.done", response={"status": "completed"}),
            ]
        )
        result = [
            text
            async for text in transport.stream_answer(
                "sso=fixture", "user", "file-1", "prompt"
            )
        ]
        self.assertEqual("".join(result), "作品：未知")
        self.assertTrue(self.socket.closed)
        opener, message, response = self.socket.sent
        config = opener["event"]["session"]["x_grok"]
        self.assertTrue(config["is_temporary"])
        self.assertTrue(config["disable_memory"])
        self.assertFalse(config["keep_context"])
        self.assertNotIn("conversation_id", config)
        self.assertNotIn("parent_response_id", message["event"])
        self.assertEqual(
            message["event"]["item"]["x_grok"]["input_chunks"][0]["mention"][
                "file_mention"
            ]["file_id"],
            "file-1",
        )
        self.assertEqual(response["event"]["type"], "response.create")
        self.assertEqual(
            transport.ws_connect.call_args.kwargs["proxy"], transport.proxy
        )

    async def test_incomplete_or_failed_stream_never_finishes_normally(self):
        for terminal in (
            frame("response.done", response={"status": "incomplete"}),
            frame("error", error={"message": "secret"}),
            frame(
                "response.grok.output", output={"stream_error": {"kind": "usage_limit"}}
            ),
        ):
            transport = self.make_transport(
                events=[
                    frame("session.created"),
                    frame("response.output_text.delta", delta="partial"),
                    terminal,
                ]
            )
            with self.assertRaises(transport_module.TransportError):
                _ = [
                    text
                    async for text in transport.stream_answer(
                        "cookie", "user", "file", "prompt"
                    )
                ]
            self.assertTrue(self.socket.closed)

    async def test_cancel_closes_socket(self):
        transport = self.make_transport(events=[frame("session.created")])

        async def consume():
            return [
                x
                async for x in transport.stream_answer(
                    "cookie", "user", "file", "prompt"
                )
            ]

        task = asyncio.create_task(consume())
        await asyncio.wait_for(self.socket.waiting.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.socket.closed)


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_query_uploads_and_streams_without_history(self):
        client = client_module.FindVideoClient("sso=fixture;x-userid=user", "agent")
        upload = AsyncMock(side_effect=[("user", "file-1"), ("user", "file-2")])
        calls = []

        async def stream(*args):
            calls.append(args)
            yield "🎬 找片结果\n"
            yield "作品：未知"

        client._transport = types.SimpleNamespace(upload=upload, stream_answer=stream)
        for _ in range(2):
            self.assertIn("作品：未知", await client.identify(picture()))
        self.assertEqual(upload.await_count, 2)
        self.assertEqual([x[2] for x in calls], ["file-1", "file-2"])
        self.assertEqual(calls[0][3], calls[1][3])
        self.assertIn("不要编造片名", calls[0][3])
        await client.close()

    async def test_timeout_and_raw_exception_are_safe(self):
        client = client_module.FindVideoClient("sso=fixture", "agent", timeout=0.01)
        client._transport = types.SimpleNamespace(
            upload=AsyncMock(side_effect=RuntimeError("Cookie secret"))
        )
        with self.assertRaises(client_module.FindVideoError) as error:
            await client.identify(picture())
        self.assertNotIn("secret", str(error.exception))

        async def slow(*args):
            await asyncio.Event().wait()

        client._transport.upload = slow
        with self.assertRaises(client_module.FindVideoError) as error:
            await client.identify(picture())
        self.assertEqual(error.exception.kind, "timeout")


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = contract.Main(
            types.SimpleNamespace(),
            {
                "findvideo_enabled": True,
                "findvideo_cooldown_seconds": 0,
                "trigger_nickname": "小岁",
            },
        )
        self.plugin._send_chain = AsyncMock()
        self.plugin._findvideo_client.validate = Mock()
        self.plugin._findvideo_client.identify = AsyncMock(return_value="作品：未知")
        self.plugin._materialize_image = AsyncMock(
            return_value=(picture().data, "frame.png")
        )

    async def asyncTearDown(self):
        await self.plugin.terminate()

    async def invoke(self, event, method="findvideo_command", wait=True):
        result = [r.text async for r in getattr(self.plugin, method)(event)]
        if wait:
            await asyncio.gather(*tuple(self.plugin._findvideo_tasks))
        return result

    async def test_nickname_and_standard_handlers_submit_once_in_either_order(self):
        for first in ("findvideo_command", "nickname_image_command"):
            self.plugin._findvideo_client.identify.reset_mock()
            event = event_for("小岁找片", quoted=True)
            self.assertTrue(nickname.NicknameCommandFilter().filter(event, {}))
            await self.invoke(event, first)
            await self.invoke(
                event,
                "nickname_image_command"
                if first == "findvideo_command"
                else "findvideo_command",
            )
            self.plugin._findvideo_client.identify.assert_awaited_once()
            self.assertEqual(
                self.plugin._send_chain.call_args.args[1][0].text, "作品：未知"
            )

    async def test_qq_reply_mentions_only_match_current_command(self):
        event = event_for("/找片", quoted=True)
        event.messages.insert(1, At("author"))
        with patch.object(workflow.Comp, "At", At, create=True):
            self.assertTrue(workflow.FindVideoReplyFilter().filter(event, {}))
            event.messages[1] = At("unrelated")
            self.assertFalse(workflow.FindVideoReplyFilter().filter(event, {}))
        event = event_for("聊聊找片功能", quoted=True)
        self.assertFalse(workflow.FindVideoReplyFilter().filter(event, {}))

    async def test_disabled_whitelist_and_queue_guard_do_not_query(self):
        self.plugin._findvideo_enabled = False
        self.assertIn("关闭", (await self.invoke(event_for("找片")))[0])
        self.plugin._findvideo_enabled = True
        self.plugin._is_allowed = lambda event: False
        self.assertIn("白名单", (await self.invoke(event_for("找片")))[0])
        self.plugin._is_allowed = lambda event: True
        self.plugin._closing = True
        self.assertIn("稍后", (await self.invoke(event_for("找片")))[0])
        self.plugin._findvideo_client.identify.assert_not_awaited()

    async def test_missing_image_releases_its_cooldown(self):
        self.plugin._findvideo_cooldown.cooldown_seconds = 60
        event = event_for("找片")
        event.messages = [contract.Plain("找片")]
        await self.invoke(event)
        self.assertIn("附带", self.plugin._send_chain.call_args.args[1][0].text)
        self.assertEqual(
            await self.plugin._findvideo_cooldown.claim(
                self.plugin._cooldown_key(event)
            ),
            0,
        )

    async def test_missing_dependency_does_not_break_other_modules(self):
        self.plugin._findvideo_client.validate = Mock(
            side_effect=client_module.FindVideoError("backend_missing")
        )
        await self.invoke(event_for("找片"))
        self.assertIn("依赖", self.plugin._send_chain.call_args.args[1][0].text)
        self.assertIsNotNone(self.plugin._multi_search)
        self.assertEqual(len(self.plugin._tasks), 0)
        self.plugin._findvideo_client.identify.assert_not_awaited()

    async def test_terminate_cancels_running_and_queued_jobs(self):
        entered = asyncio.Event()

        async def block(image):
            entered.set()
            await asyncio.Event().wait()

        self.plugin._findvideo_client.identify.side_effect = block
        await self.invoke(event_for("找片"), wait=False)
        await asyncio.wait_for(entered.wait(), 1)
        await self.invoke(event_for("找片"), wait=False)
        self.assertEqual(len(self.plugin._findvideo_tasks), 2)
        await self.plugin.terminate()
        self.assertFalse(self.plugin._findvideo_tasks)
        self.assertEqual(self.plugin._findvideo_semaphore._value, 1)


if __name__ == "__main__":
    unittest.main()
