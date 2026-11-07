"""Offline regressions for query intent and ordinary mixed-media chat."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from astrbot.core.message.components import Image, Plain, Reply
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.local_health_privacy import clear_local_health_context
from data.plugins.oppo_health import main as health_main


class QueryChatBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        with patch.object(
            health_main, "private_root", return_value=Path(self.temp.name)
        ):
            self.plugin = health_main.OPPOHealth(
                SimpleNamespace(),
                {
                    "private_session": "synthetic:FriendMessage:1234",
                    "enable_local_health_pages": True,
                    "approved_provider_hosts": ["approved.example"],
                },
            )
        self.plugin._allowed = AsyncMock(return_value=True)
        self.plugin._request_route_preflight = AsyncMock(return_value=True)
        self.plugin._capture_local_fields = AsyncMock(return_value=None)
        self.plugin._snapshot = AsyncMock(return_value=None)

    def event(self, text):
        extras = {}
        event = SimpleNamespace(
            message_str=text,
            unified_msg_origin=self.plugin.umo,
            message_obj=SimpleNamespace(
                message=[
                    Reply(id="synthetic"),
                    Plain(text),
                    Image(file="synthetic.png"),
                ]
            ),
            get_extra=extras.get,
            set_extra=lambda key, value: extras.__setitem__(key, value),
            stop_event=Mock(),
            plain_result=lambda value: value,
            send=AsyncMock(),
        )
        return event

    def request(self, host="approved.example"):
        request = ProviderRequest(system_prompt="base prompt")
        request.resolved_provider_api_host = host
        self.addCleanup(clear_local_health_context, request)
        return request

    async def test_casual_period_and_sleep_chat_never_enters_data_query(self):
        for text in (
            "大概是大数据检测到你女朋友正在经期\n我在正大光明熬夜",
            '<quoted_message sender="bot">查一下我的经期记录</quoted_message>今天不想动',
            "我今天体重涨了，看看这只猫",
            "我在经期\n你觉得这首歌怎么样",
            "我朋友的步数是多少",
        ):
            with self.subTest(text=text):
                event = self.event(text)
                request = self.request()
                await self.plugin.mark_local_health_request_intent(event)
                await self.plugin.inject_health(event, request)
                self.assertFalse(event.get_extra("_oppo_local_health_request"))
                event.stop_event.assert_not_called()
                event.send.assert_not_awaited()
                self.assertFalse(request.local_health_sensitive)
                self.assertEqual(request.system_prompt, "base prompt")
        self.plugin._capture_local_fields.assert_not_awaited()
        self.plugin._snapshot.assert_not_awaited()
        self.plugin._request_route_preflight.assert_not_awaited()

    async def test_real_query_accepts_image_quote_and_missing_early_marker(self):
        for early_marker in (False, True):
            with self.subTest(early_marker=early_marker):
                event = self.event(
                    '<quoted_message sender="bot">昨天的聊天</quoted_message>查一下我的经期记录'
                )
                request = self.request()
                if early_marker:
                    await self.plugin.mark_local_health_request_intent(event)
                await self.plugin.inject_health(event, request)
                event.stop_event.assert_not_called()
                event.send.assert_not_awaited()
                self.assertTrue(request.local_health_sensitive)
                self.plugin._capture_local_fields.assert_awaited_with(
                    ["cycle_calendar"],
                    timeout=240,
                )
        self.assertEqual(self.plugin._capture_local_fields.await_count, 2)

    async def test_query_failures_report_once_and_never_capture(self):
        for reason in ("api", "local_pages", "provider", "preflight"):
            with self.subTest(reason=reason):
                original_api = self.plugin.health_ai_core_api
                self.plugin.local_pages_enabled = reason != "local_pages"
                if reason == "api":
                    self.plugin.health_ai_core_api = None
                self.plugin._request_route_preflight.return_value = (
                    reason != "preflight"
                )
                event = self.event("查一下我的经期记录")
                request = self.request(
                    "other.example" if reason == "provider" else "approved.example"
                )
                await self.plugin.inject_health(event, request)
                self.plugin.health_ai_core_api = original_api
                event.stop_event.assert_called_once()
                event.send.assert_awaited_once()
                self.assertIn("暂时查不了", event.send.call_args.args[0])
                self.assertFalse(request.local_health_sensitive)
        self.plugin._capture_local_fields.assert_not_awaited()
        self.plugin._snapshot.assert_not_awaited()

    async def test_cloud_query_still_works_with_media(self):
        event = self.event("我昨晚睡得怎么样")
        request = self.request()
        await self.plugin.mark_local_health_request_intent(event)
        await self.plugin.inject_health(event, request)
        self.plugin._snapshot.assert_awaited_once_with(force=True)
        self.plugin._capture_local_fields.assert_not_awaited()
        event.stop_event.assert_not_called()
        self.assertTrue(request.local_health_sensitive)

    async def test_real_core_keeps_ordinary_chat_history_and_images(self):
        event = self.event("大数据检测到你女朋友正在经期\n我在正大光明熬夜")
        request = self.request()
        request.prompt = event.message_str
        request.contexts = [{"role": "assistant", "content": "previous normal chat"}]
        request.image_urls = ["https://example.test/synthetic.png"]
        original_contexts = list(request.contexts)
        original_images = list(request.image_urls)

        async def run_health_hook(current_event, _hook_type, current_request):
            await self.plugin.inject_health(current_event, current_request)
            return current_event.stop_event.called

        await self.plugin.mark_local_health_request_intent(event)
        with patch.object(internal, "call_event_hook", side_effect=run_health_hook):
            stopped = await internal._dispatch_request_hooks_and_commit_health_context(
                event, request
            )
        self.assertFalse(stopped)
        self.assertEqual(request.prompt, event.message_str)
        self.assertEqual(request.contexts, original_contexts)
        self.assertEqual(request.image_urls, original_images)
        self.plugin._capture_local_fields.assert_not_awaited()

    async def test_real_core_accepts_explicit_mixed_media_query(self):
        event = self.event("查一下我的经期记录")
        request = self.request()
        request.prompt = event.message_str
        request.image_urls = ["https://example.test/synthetic.png"]

        async def run_health_hook(current_event, _hook_type, current_request):
            await self.plugin.inject_health(current_event, current_request)
            return current_event.stop_event.called

        await self.plugin.mark_local_health_request_intent(event)
        with patch.object(internal, "call_event_hook", side_effect=run_health_hook):
            stopped = await internal._dispatch_request_hooks_and_commit_health_context(
                event, request
            )
        self.assertFalse(stopped)
        event.stop_event.assert_not_called()
        self.assertTrue(request.local_health_sensitive)
        self.assertEqual(request.prompt, event.message_str)
        self.plugin._capture_local_fields.assert_awaited_once_with(
            ["cycle_calendar"], timeout=240
        )
