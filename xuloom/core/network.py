"""Explicit model networking, shared by main agents, workers and compaction."""
import importlib
import os
import inspect
import uuid
import json
import re

import httpx

from xuloom.core.config import load_config
from xuloom.core.network_routes import MODES, automatic_transport, exhausted_routes


def model_error_diagnostic(error):
    """Allowlisted metadata only; never store response text, URLs or headers wholesale."""
    seen = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(getattr(current, "status_code", None), int):
            error = current
            break
        current = current.__cause__ or current.__context__
    status = getattr(error, "status_code", None)
    status = status if type(status) is int and 100 <= status <= 599 else None
    body = getattr(error, "body", None)
    if isinstance(body, str) and len(body) <= 32768:
        try:
            body = json.loads(body)
        except ValueError:
            body = None
    body = body if isinstance(body, dict) else {}
    nested = body.get("error")
    detail = nested if isinstance(nested, dict) else body
    base = body.get("base_resp")
    base = base if isinstance(base, dict) else {}

    def identifier(value):
        if type(value) is int:
            value = str(value)
        if (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value)
                and not value.lower().startswith(("sk-", "bearer", "basic"))):
            return value
        return None

    code = identifier(detail.get("code")) or identifier(detail.get("type")) or identifier(base.get("status_code"))
    request_id = identifier(getattr(error, "request_id", None))
    if not request_id:
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", {})
        request_id = identifier(headers.get("request-id")) or identifier(headers.get("x-request-id"))
    category = {"overloaded_error": "service", "api_error": "service", "server_error": "service",
                "rate_limit_error": "rate_limit", "rate_limit_exceeded": "rate_limit",
                "insufficient_quota": "quota", "billing_hard_limit_reached": "quota",
                "authentication_error": "authentication", "invalid_api_key": "authentication",
                "permission_error": "authentication", "invalid_request_error": "request",
                "context_length_exceeded": "context", "request_too_large": "request"}.get(code)
    if category is None:
        category = ("authentication" if status in {401, 403} else "rate_limit" if status == 429
                    else "request" if status in {400, 404, 409, 413, 422} else "service" if status and status >= 500
                    else "network" if isinstance(error, (TimeoutError, ConnectionError)) or type(error).__name__ in
                    {"APIConnectionError", "APITimeoutError", "ConnectError", "ReadTimeout"} else "unknown")
    result = {"error_type": type(error).__name__, "category": category,
              "retryable": category in {"service", "rate_limit", "network"},
              "stream_error": status is not None and 200 <= status < 300}
    if status is not None:
        result["http_status"] = status
    if code:
        result["provider_code"] = code
    if request_id:
        result["request_id"] = request_id
    return result


def model_error_message(error):
    """Do not expose response bodies, credentials or signed URLs in API failures."""
    failure = exhausted_routes(error)
    if failure:
        labels = {"direct": "直连", "system": "系统代理"}
        details = "、".join(f"{labels[route]}（{reason}）" for route, reason in failure.failures)
        return f"模型连接失败，已尝试{details}。请检查网络、代理和 API 地址。已有结果保留。"
    diagnostic = model_error_diagnostic(error)
    status = diagnostic.get("http_status")
    if diagnostic["stream_error"] or diagnostic.get("provider_code") or status == 413:
        labels = {"service": "模型服务暂时不可用，请稍后继续", "rate_limit": "模型服务限流，请稍后继续",
                  "quota": "模型服务额度不足，请检查余额或预算", "authentication": "模型服务认证或权限失败，请检查连接配置",
                  "request": "模型服务拒绝请求，请检查参数与输入大小", "context": "模型上下文超出限制，请检查上下文窗口与压缩设置",
                  "unknown": "模型服务返回未识别错误，请查看活动诊断"}
        message = labels.get(diagnostic["category"], "模型连接失败，请检查网络")
        info = []
        if status is not None:
            info.append(f"HTTP {status}")
        if diagnostic.get("provider_code"):
            info.append("code=" + diagnostic["provider_code"])
        if diagnostic.get("request_id"):
            info.append("request_id=" + diagnostic["request_id"])
        prefix = "流式响应报错：" if diagnostic["stream_error"] else ""
        return prefix + message + ("（" + "; ".join(info) + "）" if info else "") + "。已有结果保留。"
    if status in (401, 403):
        return f"模型服务认证或权限失败（HTTP {status}）；请检查 Key、账号权限和 API 地址。已有结果保留。"
    if status == 429:
        return "模型服务限流或额度不足（HTTP 429）；请检查额度与连接限流设置，稍后继续。已有结果保留。"
    if status == 400:
        # Classify documented errors, but never echo untrusted bodies or URLs.
        detail = str(error).lower()
        if "tool_choice" in detail and "thinking" in detail and "support" in detail:
            return "模型服务拒绝请求（HTTP 400）：思考模式不支持当前 tool_choice 强制工具设置。请更新程序后继续；已有结果保留。"
        if "reasoning_content" in detail and "pass" in detail:
            return "模型服务拒绝请求（HTTP 400）：接口要求回传 reasoning_content，当前历史可能缺少协议记录。请更新程序；旧记录无法补回时可新建会话，已有结果保留。"
    if status in (400, 404, 422):
        return f"模型服务拒绝请求（HTTP {status}）；请核对模型名、接口协议及支持的参数。已有结果保留。"
    if isinstance(status, int) and status >= 500:
        return f"模型服务暂时不可用（HTTP {status}）；请稍后继续。已有结果保留。"
    if isinstance(error, ImportError):
        return "运行依赖无法加载；桌面用户请重新解压完整程序包，源码环境请检查安装依赖。已有记录保留。"
    if isinstance(error, (TimeoutError, ConnectionError)) or type(error).__name__ in {"APIConnectionError", "APITimeoutError", "ConnectError", "ReadTimeout"}:
        return "模型连接失败或超时；请检查服务地址、网络和代理。已有结果保留，不会自动重放未确认操作。"
    if status is not None:
        return f"模型服务请求失败（HTTP {status}）；请查看活动诊断。已有结果保留。"
    return f"执行异常（{type(error).__name__}）；请查看活动记录并核对已有结果后继续。"


def model_network_mode(value=None):
    mode = value if value is not None else os.environ.get("XULOOM_NETWORK_MODE") or load_config().get("network_mode", "direct")
    if mode not in MODES:
        raise ValueError("Unknown model network mode")
    return mode


def model_http_client(client_type=None, *, network_mode=None, flow=None, request_owner=None, route_identity=None, timeout=None):
    mode = model_network_mode(network_mode)
    base = client_type or httpx.AsyncClient
    options = {"trust_env": mode == "system", "follow_redirects": False,
               "event_hooks": {"request": [_remove_empty_account_headers]}}
    if mode == "auto":
        library = importlib.import_module(next(cls.__module__.split('.')[0] for cls in base.__mro__
            if cls.__module__.split('.')[0] in {"httpx", "httpx2"}))
        options["transport"] = automatic_transport(library, route_identity or (flow.root.name if flow else None))
    if flow is not None:
        from xuloom.core.request_flow import http_client_type
        base = http_client_type(base, flow, request_owner or uuid.uuid4().hex)
    if timeout is not None:
        options["timeout"] = timeout
    elif client_type is None and flow is None:
        options["timeout"] = httpx.Timeout(600, connect=10)
    client = base(**options)
    client.xuloom_network_mode = mode
    return client


async def _remove_empty_account_headers(request):
    # Explicit empty strings suppress SDK environment fallback. Older SDKs
    # serialize them as empty headers; don't send invalid account selectors.
    for name in ("OpenAI-Organization", "OpenAI-Project"):
        if name in request.headers and not request.headers[name]:
            del request.headers[name]


def anthropic_credentials(api_key):
    """Pass explicit credentials; do not import ambient profile/auth headers."""
    from anthropic._types import Omit
    headers = {}
    for line in os.environ.get("ANTHROPIC_CUSTOM_HEADERS", "").splitlines():
        name, separator, _ = line.partition(":")
        if separator and name.strip():
            name = name.strip()
            headers[name] = api_key if name.lower() == "x-api-key" else Omit()
    headers.update({"X-Api-Key": api_key, "Authorization": Omit(),
                    "Content-Type": "application/json", "Accept": "application/json", "anthropic-version": "2023-06-01"})
    return {"api_key": api_key, "auth_token": "", "default_headers": headers}


def openai_credentials(api_key, client_type):
    options = {"api_key": api_key, "organization": ""}
    # Older supported SDKs predate project-scoped credentials and do not read
    # OPENAI_PROJECT_ID. Avoid passing a parameter they don't recognize.
    parameters = inspect.signature(client_type).parameters
    if "project" in parameters:
        options["project"] = ""
    if "admin_api_key" in parameters:
        options["admin_api_key"] = ""
    # Only newer SDKs consume OPENAI_CUSTOM_HEADERS; those SDKs also expose
    # Omit. Older SDKs don't need this adapter and keep their native signature.
    import openai
    omit = getattr(openai, "Omit", None)
    if omit is not None and "default_headers" in parameters:
        headers = {}
        for line in os.environ.get("OPENAI_CUSTOM_HEADERS", "").splitlines():
            name, separator, _ = line.partition(":")
            if separator and name.strip():
                name = name.strip()
                headers[name] = "Bearer " + api_key if name.lower() == "authorization" else omit()
        headers.update({"Authorization": "Bearer " + api_key, "OpenAI-Organization": omit(), "OpenAI-Project": omit(),
                        "Content-Type": "application/json", "Accept": "application/json"})
        options["default_headers"] = headers
    return options


def create_model_client(*, provider, model, api_base_url, api_key, network_mode, request_owner=None):
    """One explicit client factory for generation and context compression.

    The provider names a registered :class:`xuloom.models.ModelAdapter`; an
    empty provider keeps the historical Anthropic default.
    """
    if not model:
        return None  # Unconfigured sessions need neither an SDK nor a connection.
    from xuloom.models.registry import get_adapter
    adapter = get_adapter(provider or "anthropic")
    if adapter is None:
        raise ValueError("Unsupported model provider")
    from xuloom.security.credentials import api_key as checked_key
    key = checked_key(api_key or ("not-configured" if not model else ""))
    from xuloom.core.request_flow import RequestFlow, connection_id
    flow = RequestFlow(connection_id(api_base_url or adapter.default_base_url, key), lambda: load_config(decrypt_secrets=False).get("model_request_limits"))
    client_type = adapter.sdk_http_client_type() if hasattr(adapter, "sdk_http_client_type") else None
    http_client = model_http_client(client_type, network_mode=network_mode, flow=flow, request_owner=request_owner)
    if client_type is None:
        # Plain HTTP adapters get the default timeout instead of an SDK's own.
        http_client.timeout = httpx.Timeout(600, connect=10)
    from xuloom.models.registry import bind_client
    return bind_client(adapter.create_client(model=model, api_base_url=api_base_url, api_key=key, http_client=http_client), adapter)
