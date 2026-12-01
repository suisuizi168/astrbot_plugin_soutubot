"""Per-request anime character identification for the reply model."""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass

import aiohttp
import astrbot.api.message_components as Comp
from astrbot.api import logger

from .image_utils import PreparedImage, prepare_image_async
from .search_workflow import extract_quoted_message_images

TOOL = "identify_image_character"
TARGETS = "soutubot_character_targets"
CACHE_SECONDS = 300
FOLLOWUP_SECONDS = 120
FOLLOWUP = re.compile(
    r"她|他|这位|那位|[这那](?:个)?(?:是)?谁|角色|人物|主角|立绘|老婆|哪[部个款]游戏|"
    r"哪部(?:番|动漫|作品)|出自|出处|这张|那张|上一张|刚[才刚].{0,8}(?:图|发)|图里|图中|附图|"
    r"动漫|二次元|这[是个]什么|这套皮肤|这身衣服|这个造型|好可爱|眼熟"
)
ERRORS = {
    413: "image_too_large",
    17701: "image_too_large",
    17704: "maintenance",
    17705: "unsupported_image",
    17708: "too_many_people",
    17728: "quota",
    429: "rate_limited",
    503: "service_busy",
    17702: "service_busy",
    17731: "service_busy",
}


@dataclass(frozen=True)
class Target:
    key: tuple[str, str, int]
    image: object | None


def parse_characters(payload):
    code = payload.get("code")
    if code not in (0, 200, 17720):
        raise RecognitionError(ERRORS.get(code, "service_error"))
    if not isinstance(payload.get("data"), list):
        raise RecognitionError("invalid_response")
    people = []
    for role in payload["data"]:
        if not isinstance(role, dict) or not isinstance(role.get("character"), list):
            raise RecognitionError("invalid_response")
        choices = []
        for item in role["character"]:
            if not isinstance(item, dict) or not isinstance(item.get("character"), str):
                continue
            name = item["character"].strip()
            choice = {
                "name": name[:150],
                "work": str(item.get("work") or "").strip()[:200],
            }
            if name and choice not in choices:
                choices.append(choice)
            if len(choices) == 3:
                break
        box = role.get("box")
        valid_box = (
            isinstance(box, list)
            and len(box) == 4
            and all(type(v) in (float, int) and 0 <= v <= 1 for v in box)
        )
        people.append(
            {
                "box": box if valid_box else None,
                "low_confidence": role.get("not_confident") is not False,
                "candidates": choices,
            }
        )
    matches = [p for p in people if p["candidates"]]
    status = "no_match"
    if matches:
        status = (
            "low_confidence" if all(p["low_confidence"] for p in matches) else "matched"
        )
    return {"status": status, "people": people}


class RecognitionError(Exception):
    pass


async def identify_characters(image: PreparedImage):
    form = aiohttp.FormData()
    form.add_field("is_multi", "1")
    form.add_field("ai_detect", "0")
    form.add_field(
        "file", image.data, filename=image.filename, content_type=image.content_type
    )
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30), trust_env=True
    ) as session:
        async with session.post(
            "https://api.animetrace.com/v1/search", data=form
        ) as response:
            if response.status != 200:
                raise RecognitionError(
                    ERRORS.get(response.status, f"http_{response.status}")
                )
            payload = await response.json(content_type=None)
    return parse_characters(payload)


class CharacterRecognitionWorkflow:
    def _init_character_recognition(self):
        self._character_cache = OrderedDict()
        self._character_focus = OrderedDict()
        self._character_jobs = {}

    async def _scope_character_images(self, event, req):
        from astrbot.core.agent.message import TextPart
        from astrbot.core.agent.tool import ToolSet

        tools = req.func_tool
        if not tools or not tools.get_tool(TOOL):
            return
        targets = {}
        labels = []
        origin = event.unified_msg_origin
        sender = str(event.get_sender_id())
        enabled = (
            self._llm_tools_enabled and self._is_allowed(event) and not self._closing
        )
        pid = event.get_extra("_trace_persona_id")
        if pid and enabled:
            persona = self.context.persona_manager.get_persona_v3_by_id(pid)
            allowed = persona.get("tools") if persona else None
            enabled = allowed is None or TOOL in allowed
        now = time.monotonic()
        if enabled and tools.get_tool(TOOL).active and not event.is_stopped():
            chain = event.get_messages() or []
            mid = str(getattr(event.message_obj, "message_id", "") or uuid.uuid4().hex)
            for i, img in enumerate((x for x in chain if isinstance(x, Comp.Image)), 1):
                targets[f"current:{i}"] = Target((origin, mid, i), img)
            reply = next((x for x in chain if isinstance(x, Comp.Reply)), None)
            if reply is not None:
                quoted_id = str(reply.id or f"quote-{mid}")
                quoted_chain = reply.chain or []
                imgs = [x for x in quoted_chain if isinstance(x, Comp.Image)]
                for i, img in enumerate(imgs, 1):
                    targets[f"quoted:{i}"] = Target((origin, quoted_id, i), img)
                if not imgs:
                    for key, (expires, _) in self._character_cache.items():
                        if key[:2] == (origin, quoted_id) and expires > now:
                            targets[f"quoted:{key[2]}"] = Target(key, None)
                    # Defer the platform fetch until the model selects an opaque image quote.
                    summary = str(getattr(reply, "message_str", "") or "")
                    if not any(k.startswith("quoted:") for k in targets) and (
                        "[图片]" in summary
                        or "[CQ:image" in summary
                        or (
                            not quoted_chain and (req.image_urls or not summary.strip())
                        )
                    ):
                        targets["quoted"] = Target((origin, quoted_id, 1), reply)
            if not targets and reply is None and FOLLOWUP.search(event.get_message_str()):
                for number, item in (event.get_extra("session_style_attached_pictures") or {}).items():
                    source_id, index, author, name, path, _ = item
                    ref = f"context:{number}"
                    targets[ref] = Target((origin, source_id, index), Comp.Image(file=path))
                    who = "当前提问者" if str(author) == sender else "其他群友"
                    labels.append(f"{ref} 对应附图 {number}（{who}，昵称 {json.dumps(str(name)[:40], ensure_ascii=False)}）")
                if labels:
                    logger.info("[角色识别] 本轮可用历史附图 image_refs=%s", ",".join(targets))
            previous = self._character_focus.get(origin)
            if (
                not targets
                and reply is None
                and previous
                and not req.image_urls
                and all(
                    isinstance(part, Comp.Plain) or type(part).__name__ == "At"
                    for part in chain
                )
            ):
                expires, owner, key = previous
                focused = (
                    event.is_private_chat()
                    or (event.get_extra("session_style_focus_input") or {}).get("mode")
                    == "followup"
                )
                if (
                    expires > now
                    and owner == sender
                    and focused
                    and FOLLOWUP.search(event.get_message_str())
                ):
                    cached = self._character_cache.get(key)
                    if (
                        cached
                        and cached[0] > now
                        and cached[1]["status"] == "matched"
                        and len(cached[1]["people"]) == 1
                    ):
                        targets["previous:1"] = Target(key, None)
            if len(targets) == 1 and "previous:1" not in targets:
                self._character_focus[origin] = (
                    now + FOLLOWUP_SECONDS,
                    sender,
                    next(iter(targets.values())).key,
                )
                self._character_focus.move_to_end(origin)
                if len(self._character_focus) > 256:
                    self._character_focus.popitem(last=False)
            elif "previous:1" not in targets:
                self._character_focus.pop(origin, None)
        event.set_extra(TARGETS, targets)
        if not targets:
            req.func_tool = ToolSet(tools=[t for t in tools.tools if t.name != TOOL])
            return
        refs = "、".join(targets)
        req.extra_user_content_parts.append(
            TextPart(
                text=f"角色识别可用图片编号：{refs}。current 为本条，quoted 为引用，previous 为同一话题刚才的图。"
                + "。".join(labels)
                + "。仅在二次元或游戏角色身份有助于本轮回答时调用。结合提问者、发图顺序和图片内容选图，指代不清时先问是哪张。真人和其他图片按原有方式理解。"
            ).mark_as_temp()
        )

    async def _character_tool_result(self, event, image_ref):
        ref = image_ref
        call = uuid.uuid4().hex[:8]
        started = time.monotonic()
        logger.info("[角色识别] 调用 id=%s", call)
        try:
            if (
                self._closing
                or not self._llm_tools_enabled
                or not self._is_allowed(event)
            ):
                raise RecognitionError("not_allowed")
            targets = event.get_extra(TARGETS) or {}
            if not ref and len(targets) == 1:
                ref = next(iter(targets))
            if not isinstance(ref, str) or ref not in targets:
                raise RecognitionError("select_image_from_this_turn")
            target = targets[ref]
            blocked = event.get_extra("session_style_picture_blocked")
            if blocked and blocked(event, target.key[1]):
                raise RecognitionError("image_recalled")
            if isinstance(target.image, Comp.Reply):
                if extract_quoted_message_images is None:
                    raise RecognitionError("no_quoted_image")
                async with asyncio.timeout(5):
                    refs = await extract_quoted_message_images(event, target.image)
                targets.pop(ref, None)
                if not refs:
                    raise RecognitionError("no_quoted_image")
                for index, path in enumerate(refs, 1):
                    targets[f"quoted:{index}"] = Target(
                        (*target.key[:2], index), Comp.Image(file=path)
                    )
                if len(refs) > 1:
                    self._character_focus.pop(event.unified_msg_origin, None)
                    raise RecognitionError("select_image_from_this_turn")
                ref, target = "quoted:1", targets["quoted:1"]
            cached = self._character_cache.get(target.key)
            if cached and cached[0] > started:
                source, result = "cache", cached[1]
            else:
                job = self._character_jobs.get(target.key)
                source = "joined" if job else "AnimeTrace"
                if job is None:
                    if target.image is None:
                        raise RecognitionError("expired_image")
                    if len(self._character_jobs) >= self._max_pending_tasks:
                        raise RecognitionError("queue_full")
                    job = asyncio.create_task(
                        self._query_character_target(target, call)
                    )
                    self._character_jobs[target.key] = job
                    job.add_done_callback(self._finish_character_job)
                result = await asyncio.shield(job)
            if blocked and blocked(event, target.key[1]):
                raise RecognitionError("image_recalled")
            logger.info(
                "[角色识别] 完成 id=%s image=%s source=%s status=%s people=%d latency_ms=%d",
                call,
                ref,
                source,
                result["status"],
                len(result["people"]),
                (time.monotonic() - started) * 1000,
            )
            return json.dumps({"image_ref": ref, **result}, ensure_ascii=False)
        except asyncio.CancelledError:
            logger.info("[角色识别] 调用取消 id=%s", call)
            raise
        except Exception as exc:
            reason = (
                str(exc) if isinstance(exc, RecognitionError) else type(exc).__name__
            )
            logger.warning(
                "[角色识别] 失败 id=%s reason=%s latency_ms=%d",
                call,
                reason,
                (time.monotonic() - started) * 1000,
            )
            return json.dumps(
                {
                    "status": "unavailable",
                    "reason": reason,
                    "available_refs": list(event.get_extra(TARGETS) or {}),
                },
                ensure_ascii=False,
            )

    async def _query_character_target(self, target, call):
        try:
            async with asyncio.timeout(min(35, self._search_result_timeout)):
                async with self._semaphore:
                    data, filename = await self._materialize_image(target.image)
                    prepared = await prepare_image_async(data, filename)
                    logger.info("[角色识别] 请求 AnimeTrace id=%s", call)
                    result = await identify_characters(prepared)
            self._character_cache[target.key] = (
                time.monotonic() + CACHE_SECONDS,
                result,
            )
            self._character_cache.move_to_end(target.key)
            if len(self._character_cache) > 256:
                self._character_cache.popitem(last=False)
            return result
        finally:
            self._character_jobs.pop(target.key, None)

    @staticmethod
    def _finish_character_job(job):
        if not job.cancelled():
            job.exception()

    async def _close_character_recognition(self):
        jobs = list(self._character_jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self._character_cache.clear()
        self._character_focus.clear()
