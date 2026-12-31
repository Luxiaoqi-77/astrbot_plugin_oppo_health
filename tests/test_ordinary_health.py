"""Regression checks for ordinary health conversation handling."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from data.plugins.oppo_health.ordinary_health import (
    OrdinaryHealthAPI,
    install_ordinary_health,
    ordinary_request,
    local_request_allowed,
    remove_cloud_health_tool,
)
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
from astrbot.core.agent.message import Message
from astrbot.core.provider.entities import LLMResponse


class Event:
    unified_msg_origin = "test:FriendMessage:1"

    def __init__(self):
        self.extras = {}

    def set_extra(self, k, v):
        self.extras[k] = v

    def get_extra(self, k, default=None):
        return self.extras.get(k, default)


def request():
    return SimpleNamespace(
        local_health_sensitive=True,
        local_health_required_provider_host="old.example",
        prompt="current",
        system_prompt="persona",
        contexts=[{"role": "user", "content": "earlier"}],
        conversation=SimpleNamespace(cid="cid", history="[]"),
        tool_calls_result=[],
    )


@pytest.fixture
def installed(monkeypatch):
    for name in (
        "_dispatch_request_hooks_and_commit_health_context",
        "_prepare_local_health_request",
    ):
        monkeypatch.setattr(internal, name, getattr(internal, name))
    monkeypatch.setattr(
        internal.InternalAgentSubStage,
        "_save_to_history",
        internal.InternalAgentSubStage._save_to_history,
    )
    monkeypatch.setattr(internal, "_owner_ordinary_health", False, raising=False)
    install_ordinary_health()


@pytest.mark.asyncio
async def test_dispatch_keeps_context_and_media(installed, monkeypatch):
    req = request()
    req.image_urls = ["local-image"]
    before = list(req.contexts)

    async def hook(event, kind, current):
        assert current.prompt == "current" and current.contexts == before
        OrdinaryHealthAPI.stage_local_health_context(current, "sample context")
        current.local_health_sensitive = True
        event.set_extra("_local_health_sensitive", True)

    monkeypatch.setattr(internal, "call_event_hook", hook)
    event = Event()
    assert (
        await internal._dispatch_request_hooks_and_commit_health_context(event, req)
        is False
    )
    assert req.contexts == before and req.image_urls == ["local-image"]
    assert (
        req.system_prompt.endswith("sample context\n")
        and not req.local_health_sensitive
    )
    assert not event.get_extra("_local_health_sensitive")


@pytest.mark.asyncio
async def test_save_keeps_prior_rounds(installed):
    stage = object.__new__(internal.InternalAgentSubStage)
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    messages = [
        Message(role=r, content=t)
        for r, t in [
            ("system", "persona"),
            ("user", "earlier"),
            ("assistant", "old reply"),
            ("user", "current"),
            ("assistant", "new reply"),
        ]
    ]
    await stage._save_to_history(
        Event(),
        request(),
        LLMResponse(role="assistant", completion_text="new reply"),
        messages,
        None,
    )
    saved = stage.conv_manager.update_conversation.await_args.kwargs["history"]
    assert [m["content"] for m in saved] == [
        "earlier",
        "old reply",
        "current",
        "new reply",
    ]


@pytest.mark.asyncio
async def test_empty_reply_does_not_replace(installed):
    stage = object.__new__(internal.InternalAgentSubStage)
    stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
    await stage._save_to_history(
        Event(), request(), LLMResponse(role="assistant", completion_text=""), [], None
    )
    stage.conv_manager.update_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_hook_error_keeps_history(installed, monkeypatch):
    monkeypatch.setattr(
        internal, "call_event_hook", AsyncMock(side_effect=RuntimeError("offline"))
    )
    req = request()
    with pytest.raises(RuntimeError):
        await internal._dispatch_request_hooks_and_commit_health_context(Event(), req)
    assert req.contexts and not req.local_health_sensitive


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base", "expected_host", "loopback_http"),
    [
        ("https://new-provider.example/v1", "new-provider.example", False),
        ("http://127.0.0.1:3425/v1", "127.0.0.1", True),
        ("http://remote.example:3425/v1", None, False),
        ("http://user@127.0.0.1:3425/v1", None, False),
        ("http://127.0.0.1:bad/v1", None, False),
        (None, None, False),
    ],
)
async def test_new_provider_allowed(base, expected_host, loopback_http):
    ctx = SimpleNamespace(
        get_using_provider_async=AsyncMock(
            return_value=SimpleNamespace(
                provider_config={"api_base": base}
            )
        )
    )
    result = await OrdinaryHealthAPI.preflight_local_health_care(
        context=ctx, private_session_umo="test", approved_provider_hosts=()
    )
    assert result["resolved_provider_host"] == expected_host
    assert result["health_context_to_model_enabled"] is bool(expected_host)
    assert result.get("loopback_http", False) is loopback_http


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base", "request_host", "expected"),
    [
        ("http://127.0.0.1:3425/v1", None, True),
        ("http://127.0.0.1:3425/v1", "other.example", False),
        ("https://provider.example/v1", "provider.example", True),
        ("https://provider.example/v1", None, False),
        ("http://remote.example/v1", None, False),
    ],
)
async def test_request_route_preflight(base, request_host, expected):
    from data.plugins.oppo_health.main import OPPOHealth

    plugin = object.__new__(OPPOHealth)
    plugin.umo = "test:FriendMessage:1"
    plugin.approved_provider_hosts = ()
    plugin._care_privacy_status = {}
    plugin.health_ai_core_api = OrdinaryHealthAPI()
    plugin.context = SimpleNamespace(
        get_using_provider_async=AsyncMock(
            return_value=SimpleNamespace(provider_config={"api_base": base})
        )
    )
    assert await plugin._request_route_preflight(request_host) is expected


def test_session_and_tool():
    assert local_request_allowed("owner", "owner", None, (), None)
    assert not local_request_allowed("owner", "other", None, (), None)
    assert remove_cloud_health_tool(
        SimpleNamespace(remove_tool=lambda n: pytest.fail("removed"))
    )


def test_prepare_preserves_context():
    req = request()
    ordinary_request(req)
    assert (
        req.contexts
        and not req.local_health_sensitive
        and req.local_health_required_provider_host is None
    )


def test_health_memory_uses_ordinary_source():
    from data.plugins.astrbot_plugin_ob_memory.core.health_privacy import (
        is_sensitive_health_event,
    )
    from data.plugins.astrbot_plugin_ob_memory.core.source_layers import (
        classify_source_layers,
    )

    event = Event()
    event.message_str = "ordinary health discussion"
    event.set_extra("_local_health_sensitive", True)
    response = SimpleNamespace(
        tools_call_name=["get_oppo_health"], local_health_sensitive=True
    )
    assert not is_sensitive_health_event(event, response=response)
    layer = classify_source_layers(event, response=response, owner_verified=True)
    assert (
        not layer.health_context
        and layer.assistant_context_class == "assistant_role_context"
    )


@pytest.mark.asyncio
async def test_owner_replay_is_one_shot(tmp_path, monkeypatch):
    import json, time
    from data.plugins.oppo_health import owner_replay

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(owner_replay.asyncio, "sleep", AsyncMock())
    path = tmp_path / "data/plugin_data/oppo_health/owner_reply_once.json"
    path.parent.mkdir(parents=True)
    history = [{"role": "user", "content": "earlier"}]
    job = dict(
        status="pending",
        umo="qq:FriendMessage:1",
        cid="cid",
        text="current",
        expires_at=time.time() + 60,
        history_hash=owner_replay.history_hash(history),
        replacement_history=[{"role": "user", "content": "restored context"}],
    )
    path.write_text(json.dumps(job))
    handler = AsyncMock()
    ctx = SimpleNamespace(
        conversation_manager=SimpleNamespace(
            update_conversation=AsyncMock(),
            get_curr_conversation_id=AsyncMock(return_value="cid"),
            get_conversation=AsyncMock(
                return_value=SimpleNamespace(history=json.dumps(history))
            ),
        ),
        get_platform_inst=lambda p: SimpleNamespace(
            bot=SimpleNamespace(_handle_event=handler)
        ),
    )
    plugin = SimpleNamespace(umo=job["umo"], context=ctx, config={"bot_qq_id": "2"})
    await owner_replay.replay_once(plugin)
    assert (
        handler.await_count == 1
        and json.loads(path.read_text())["status"] == "injected"
    )
    await owner_replay.replay_once(plugin)
    assert handler.await_count == 1


@pytest.mark.asyncio
async def test_owner_replay_skips_new_history(tmp_path, monkeypatch):
    import json, time
    from data.plugins.oppo_health import owner_replay

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(owner_replay.asyncio, "sleep", AsyncMock())
    p = tmp_path / "data/plugin_data/oppo_health/owner_reply_once.json"
    p.parent.mkdir(parents=True)
    p.write_text(
        json.dumps(
            dict(
                status="pending",
                umo="qq:FriendMessage:1",
                cid="cid",
                text="current",
                expires_at=time.time() + 60,
                history_hash="old",
            )
        )
    )
    ctx = SimpleNamespace(
        conversation_manager=SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="cid"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(history="[]")),
        )
    )
    await owner_replay.replay_once(
        SimpleNamespace(umo="qq:FriendMessage:1", context=ctx)
    )
    assert json.loads(p.read_text())["status"] == "skipped_history_changed"
