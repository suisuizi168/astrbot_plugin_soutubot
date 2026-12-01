import asyncio
import importlib
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import test_main_contract as contract
from test_nickname_commands import event_for

module = importlib.import_module(f"{contract.PACKAGE_NAME}.character_recognition")


class ToolSet:
    def __init__(self, tools):
        self.tools = tools

    def get_tool(self, name):
        return next((t for t in self.tools if t.name == name), None)


class Part(SimpleNamespace):
    def mark_as_temp(self):
        return self


class CharacterToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = contract.Main(SimpleNamespace(), {})
        self.addAsyncCleanup(self.plugin.terminate)
        self.enterContext(
            patch.dict(
                sys.modules,
                {
                    "astrbot.core.agent.message": SimpleNamespace(TextPart=Part),
                    "astrbot.core.agent.tool": SimpleNamespace(ToolSet=ToolSet),
                },
            )
        )
        self.plugin._send_chain = AsyncMock()
        self.plugin._materialize_image = AsyncMock(return_value=(b"img", "image.png"))
        self.enterContext(
            patch.object(module, "prepare_image_async", new_callable=AsyncMock)
        )
        self.lookup = self.enterContext(
            patch.object(module, "identify_characters", new_callable=AsyncMock)
        )
        self.lookup.return_value = {
            "status": "matched",
            "people": [{"candidates": [{"name": "A"}]}],
        }
        self.tools = ToolSet(
            [SimpleNamespace(name=n, active=True) for n in ("other", module.TOOL)]
        )

    async def setup_turn(
        self,
        mid="one",
        quoted=False,
        text="这是谁",
        image=True,
        sender="u",
        extra=(),
        focus=None,
        attached=None,
    ):
        e = event_for(text, quoted=quoted)
        if not image:
            e.messages = [contract.Plain(text)]
        e.messages.extend(extra)
        e.get_sender_id = lambda: sender
        e.message_obj = SimpleNamespace(message_id=mid)
        e.get_message_str = lambda: text
        e.is_private_chat = lambda: False
        e.is_stopped = lambda: False
        attrs = {"session_style_focus_input": {"mode": focus}, "session_style_attached_pictures": attached}
        e.get_extra = attrs.get
        e.set_extra = attrs.__setitem__
        req = SimpleNamespace(
            func_tool=self.tools,
            image_urls=["normal vision"] if image else [],
            extra_user_content_parts=[],
            prompt="original caption",
        )
        await self.plugin.scope_character_tool(e, req)
        self.assertEqual(req.image_urls, ["normal vision"] if image else [])
        self.assertEqual(req.prompt, "original caption")
        return e, req

    async def call(self, e, ref=""):
        return json.loads(await self.plugin.identify_image_character(e, ref))

    async def test_selects_visible_history_image_by_number_and_author(self):
        attached = {1: ("a", 1, "u", "甲", "first", 1), 3: ("b", 2, "other", "乙", "third", 2)}
        e, req = await self.setup_turn(text="小岁这是谁啊", image=False, attached=attached)
        self.assertIn("附图 3（其他群友", req.extra_user_content_parts[-1].text)
        self.lookup.assert_not_awaited()
        self.assertEqual((await self.call(e))["available_refs"], ["context:1", "context:3"])
        self.assertEqual((await self.call(e, "context:3"))["image_ref"], "context:3")
        self.assertEqual(self.plugin._materialize_image.await_args.args[0].file, "third")
        e.set_extra("session_style_picture_blocked", lambda event, mid: mid == "b")
        self.assertEqual((await self.call(e, "context:3"))["reason"], "image_recalled")
        self.lookup.assert_awaited_once()
        _, unrelated = await self.setup_turn(text="今晚几点开黑", image=False, attached=attached)
        self.assertIsNone(unrelated.func_tool.get_tool(module.TOOL))

    async def test_normal_turns_unchanged_and_no_command(self):
        e, r = await self.setup_turn(image=False)
        self.assertIsNone(r.func_tool.get_tool(module.TOOL))
        self.assertIsNotNone(self.tools.get_tool(module.TOOL))
        self.assertEqual(r.extra_user_content_parts, [])
        self.assertFalse(hasattr(self.plugin, "identify_character_command"))
        _, r = await self.setup_turn(text="真人照片，这个人在做什么")
        self.assertIsNotNone(r.func_tool.get_tool(module.TOOL))
        self.lookup.assert_not_awaited()
        self.plugin._llm_tools_enabled = False
        e, r = await self.setup_turn()
        self.assertIsNone(r.func_tool.get_tool(module.TOOL))
        self.assertEqual((await self.call(e))["status"], "unavailable")

    async def test_selects_exact_attachment_and_caches_for_quote(self):
        quote = contract.Reply(chain=[contract.Image(file="quoted")], reply_id="one")
        e, _ = await self.setup_turn(
            mid="two", extra=[contract.Image(file="second"), quote]
        )
        self.assertEqual((await self.call(e))["reason"], "select_image_from_this_turn")
        self.assertEqual((await self.call(e, "current:2"))["status"], "matched")
        self.assertEqual(
            self.plugin._materialize_image.await_args.args[0].file, "second"
        )
        await asyncio.gather(self.call(e, "quoted:1"), self.call(e, "quoted:1"))
        self.assertEqual(self.lookup.await_count, 2)
        q, _ = await self.setup_turn(mid="one")
        self.assertEqual((await self.call(q))["status"], "matched")
        self.assertEqual(self.lookup.await_count, 2)
        self.plugin._send_chain.assert_not_awaited()

    async def test_only_same_speaker_focused_followup_gets_previous_image(self):
        e, _ = await self.setup_turn()
        await self.call(e)
        follow, r = await self.setup_turn(
            mid="two", text="她叫什么", image=False, focus="followup"
        )
        self.assertIsNotNone(r.func_tool.get_tool(module.TOOL))
        self.assertEqual((await self.call(follow))["image_ref"], "previous:1")
        self.lookup.assert_awaited_once()
        other, r = await self.setup_turn(
            mid="three", text="她呢", image=False, focus="followup", sender="other"
        )
        self.assertIsNone(r.func_tool.get_tool(module.TOOL))
        _, r = await self.setup_turn(
            mid="four", text="今晚开黑吗", image=False, focus="followup"
        )
        self.assertEqual(r.extra_user_content_parts, [])

    async def test_opaque_quote_resolved_only_on_call_and_disambiguated(self):
        q = contract.Reply(reply_id="qq-id", chain=[])
        with patch.object(
            module,
            "extract_quoted_message_images",
            new=AsyncMock(return_value=["one", "two"]),
        ) as resolve:
            e, _ = await self.setup_turn(image=False, extra=[q])
            resolve.assert_not_awaited()
            self.assertEqual(
                (await self.call(e))["available_refs"], ["quoted:1", "quoted:2"]
            )
            self.lookup.assert_not_awaited()
            self.assertEqual((await self.call(e, "quoted:2"))["status"], "matched")
            self.assertEqual(
                self.plugin._materialize_image.await_args.args[0].file, "two"
            )

    async def test_failure_retry_and_logs(self):
        self.lookup.side_effect = [TimeoutError(), self.lookup.return_value]
        with patch.object(module, "logger", Mock()) as log:
            e, _ = await self.setup_turn()
            self.assertEqual((await self.call(e))["reason"], "TimeoutError")
            await self.call(e)
            await self.call(e)
            self.assertTrue(log.warning.called)
            self.assertIn("cache", str(log.info.call_args_list))
            self.assertIn("AnimeTrace", str(log.info.call_args_list))
        self.assertEqual(self.lookup.await_count, 2)

    def test_public_response_uncertainty_and_empty(self):
        self.assertEqual(
            module.parse_characters({"code": 0, "data": []})["status"], "no_match"
        )
        payload = {
            "code": 0,
            "data": [
                {
                    "not_confident": True,
                    "box": [0, 0, 0.5, 1],
                    "character": [{"character": "甲", "work": "作品"}],
                }
            ],
        }
        result = module.parse_characters(payload)
        self.assertEqual(result["status"], "low_confidence")
        self.assertEqual(result["people"][0]["box"], [0, 0, 0.5, 1])
        with self.assertRaisesRegex(module.RecognitionError, "quota"):
            module.parse_characters({"code": 17728})
