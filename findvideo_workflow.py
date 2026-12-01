"""Independent admission, image preparation and delivery for film lookup."""

from __future__ import annotations

import asyncio

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain, filter

from .findvideo_client import FindVideoClient, FindVideoError
from .image_utils import ImagePreparationError, prepare_image_async
from .nickname_commands import current_command_text
from .policy import CooldownManager
from .workflow_common import _bounded_int


class FindVideoReplyFilter(filter.CustomFilter):
    def filter(self, event, cfg):
        chain = list(event.get_messages() or [])
        text = current_command_text(event)
        return (
            event.get_platform_name() == "aiocqhttp"
            and bool(chain)
            and isinstance(chain[0], Comp.Reply)
            and text is not None
            and text.strip() in {"找片", "/找片"}
        )


class FindVideoWorkflow:
    def _init_findvideo(self):
        cfg = self.config
        self._findvideo_enabled = bool(cfg.get("findvideo_enabled", False))
        self._findvideo_timeout = _bounded_int(
            cfg.get("findvideo_timeout_seconds"), 180, 30, 600
        )
        self._findvideo_max_pending = _bounded_int(
            cfg.get("findvideo_max_pending_tasks"), 5, 1, 20
        )
        self._findvideo_cooldown = CooldownManager(
            _bounded_int(cfg.get("findvideo_cooldown_seconds"), 10, 0, 600)
        )
        self._findvideo_semaphore = asyncio.Semaphore(
            _bounded_int(cfg.get("findvideo_max_concurrency"), 1, 1, 3)
        )
        self._findvideo_tasks = set()
        self._findvideo_client = FindVideoClient(
            str(cfg.get("grok_cookie", "") or ""),
            str(cfg.get("grok_user_agent", "") or ""),
            str(cfg.get("grok_proxy", "") or ""),
            self._findvideo_timeout,
        )

    async def _start_findvideo(self, event):
        if getattr(event, "_soutubot_findvideo_started", False):
            return
        event._soutubot_findvideo_started = True
        event.stop_event()
        if not self._is_allowed(event):
            yield event.plain_result("当前会话不在插件白名单内。")
            return
        if not self._findvideo_enabled:
            yield event.plain_result("找片功能当前已关闭。")
            return
        if self._closing or len(self._findvideo_tasks) >= self._findvideo_max_pending:
            yield event.plain_result("找片待处理任务较多，请稍后再试。")
            return
        key = self._cooldown_key(event)
        remaining = await self._findvideo_cooldown.claim(key)
        if remaining:
            yield event.plain_result(f"找片请求冷却中，请 {remaining} 秒后再试。")
            return
        task = asyncio.create_task(
            self._background_findvideo(event, key), name="soutubot.findvideo"
        )
        self._findvideo_tasks.add(task)
        task.add_done_callback(self._findvideo_tasks.discard)

    async def _background_findvideo(self, event, key):
        started_query = False
        try:
            async with asyncio.timeout(self._findvideo_timeout):
                await self._send_chain(
                    event.unified_msg_origin,
                    MessageChain([Comp.Plain("收到，开始找片")]),
                )
                async with self._findvideo_semaphore:
                    image = await self._extract_image(event)
                    if image is None:
                        await self._send_chain(
                            event.unified_msg_origin,
                            MessageChain(
                                [
                                    Comp.Plain(
                                        "请附带一张图片或引用图片消息后发送 /找片。"
                                    )
                                ]
                            ),
                        )
                        return
                    self._findvideo_client.validate()
                    data, filename = await self._materialize_image(image)
                    prepared = await prepare_image_async(data, filename)
                    started_query = True
                    logger.info("[找片] 开始单图查询")
                    text = await self._findvideo_client.identify(prepared)
                await self._send_chain(
                    event.unified_msg_origin, MessageChain([Comp.Plain(text)])
                )
                logger.info("[找片] 结果发送完成")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = (
                exc
                if isinstance(exc, FindVideoError)
                else FindVideoError(
                    "timeout"
                    if isinstance(exc, TimeoutError)
                    else "image"
                    if isinstance(exc, ImagePreparationError)
                    else "upstream"
                )
            )
            logger.warning("[找片] 处理失败：%s", error.kind)
            try:
                async with asyncio.timeout(10):
                    await self._send_chain(
                        event.unified_msg_origin, MessageChain([Comp.Plain(str(error))])
                    )
            except Exception:
                logger.warning("[找片] 错误提示发送失败")
        finally:
            if not started_query:
                await self._findvideo_cooldown.release(key)

    async def _close_findvideo(self):
        tasks = tuple(self._findvideo_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._findvideo_tasks.clear()
        await self._findvideo_client.close()
