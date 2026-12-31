"""Owner-selected ordinary chat routing for health content."""

from contextlib import nullcontext
from functools import wraps
from urllib.parse import urlsplit


HEALTH_FLAGS = (
    "_local_health_sensitive",
    "_oppo_local_health_request",
    "_oppo_health_sensitive_request",
    "_ob_memory_health_sensitive",
)


def loopback_http_host(api_base):
    """Recognize a local HTTP model gateway used by ordinary chat."""
    if not isinstance(api_base, str) or any(
        character.isspace() or character == "\\" for character in api_base
    ):
        return None
    try:
        endpoint = urlsplit(api_base)
        port = endpoint.port
    except ValueError:
        return None
    if (
        endpoint.scheme == "http"
        and endpoint.hostname in {"127.0.0.1", "localhost"}
        and endpoint.username is None
        and endpoint.password is None
        and port != 0
    ):
        return endpoint.hostname
    return None


def ordinary_request(req, event=None):
    """Keep health requests on the normal history and fallback paths.

    Args:
        req: Current provider request.
        event: Optional event whose health isolation flags are cleared.
    """
    req.local_health_sensitive = False
    req.local_health_required_provider_host = None
    if event is not None:
        for key in HEALTH_FLAGS:
            event.set_extra(key, False)


class OrdinaryHealthAPI:
    """Inject health context without a separate privacy request lifecycle."""

    @staticmethod
    def stage_local_health_context(request, context, **kwargs):
        """Add health information to the ordinary prompt.

        Args:
            request: Current provider request.
            context: Freshly collected health context.
            kwargs: Legacy staging options retained for caller compatibility.
        """
        request.system_prompt = (request.system_prompt or "") + "\n" + context + "\n"
        ordinary_request(request)

    @staticmethod
    def provider_allowed_for_request(api_base, required_host=None):
        """Allow the configured chat provider without a health host allowlist."""
        return bool(api_base)

    @staticmethod
    def clear_local_health_context(request):
        """Leave ordinary prompt and history handling unchanged."""
        ordinary_request(request)

    @staticmethod
    def local_health_request_context(enabled=False):
        """Use ordinary provider logging and response handling."""
        return nullcontext()

    @staticmethod
    def is_local_health_request():
        """Report that the dedicated health privacy mode is disabled."""
        return False

    @staticmethod
    async def preflight_local_health_care(*, context, private_session_umo, **kwargs):
        """Check provider availability without a health-specific host gate."""
        from astrbot.core.provider.entities import sanitize_provider_api_host

        provider = await context.get_using_provider_async(umo=private_session_umo)
        api_base = provider.provider_config.get("api_base") if provider else None
        local_host = loopback_http_host(api_base)
        host = sanitize_provider_api_host(api_base) or local_host
        return dict(
            supported_runner=True,
            resolved_provider_host=host,
            host_approved=bool(host),
            health_context_to_model_enabled=bool(host),
            last_route_error_code=None if host else "private_session_unavailable",
            loopback_http=local_host is not None,
        )


def local_request_allowed(configured_session, event_session, *args):
    """Use the existing account/session permission without a health host gate."""
    return bool(configured_session and configured_session == event_session)


def provider_host_is_approved(core_api, host):
    """Allow any available configured provider host for health content."""
    return bool(host)


def remove_cloud_health_tool(tool_set):
    """Keep the health lookup tool available to ordinary conversation."""
    return True


def install_ordinary_health():
    """Install ordinary request handling without modifying AstrBot core files."""
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal

    if getattr(internal, "_owner_ordinary_health", False):
        return

    async def dispatch(event, req):
        ordinary_request(req, event)
        try:
            return bool(
                await internal.call_event_hook(
                    event, internal.EventType.OnLLMRequestEvent, req
                )
            )
        finally:
            ordinary_request(req, event)

    original_save = internal.InternalAgentSubStage._save_to_history

    @wraps(original_save)
    async def save(self, event, req, *args, **kwargs):
        ordinary_request(req, event)
        return await original_save(self, event, req, *args, **kwargs)

    internal._dispatch_request_hooks_and_commit_health_context = dispatch
    internal._prepare_local_health_request = ordinary_request
    internal.InternalAgentSubStage._save_to_history = save
    internal._owner_ordinary_health = True
    from astrbot.api import logger

    logger.info(
        "[oppo_health] Ordinary health mode enabled: full chat history, normal fallback and memory"
    )
