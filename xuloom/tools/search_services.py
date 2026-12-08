"""Independent retrieval services. Credentials never come from the chat model."""
import asyncio
import json
import weakref
from urllib.parse import urlsplit

import httpx

from xuloom.context.tool_results import build_tool_result

DEFAULTS = {
    "jina": ("https://s.jina.ai", "https://r.jina.ai"),
    "brave": ("https://api.search.brave.com/res/v1/web/search", ""),
    "tavily": ("https://api.tavily.com/search", "https://api.tavily.com/extract"),
}
SERVICES = (*DEFAULTS, "custom")
PROTOCOLS = (*DEFAULTS, "json")
_gates = weakref.WeakKeyDictionary()


def address(value):
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Search endpoint must be HTTP(S), without credentials, query or fragment")
    return value.rstrip("/")


def effective_choice(cfg, profile=None):
    profile = profile or {}
    backend = profile.get("backend", "builtin")
    if backend not in {"builtin", "service"}:
        return backend
    choice = profile.get("service", cfg.get("web_search_default", "follow"))
    return "builtin" if choice == "follow" else choice


def public(cfg, connection_id=None):
    from xuloom.security.credentials import is_protected
    from xuloom.core.model_catalog import connections
    from xuloom.tools.native_search import normalize
    rows = cfg.get("web_services", {})
    result = {"selected": cfg.get("web_search_default", "follow"), "services": {
        name: {"baseUrl": rows.get(name, {}).get("base_url", DEFAULTS.get(name, ("", ""))[0]),
               "readerUrl": rows.get(name, {}).get("reader_url", DEFAULTS.get(name, ("", ""))[1]),
               "protocol": rows.get(name, {}).get("protocol", "json" if name == "custom" else name),
               "networkMode": rows.get(name, {}).get("network_mode", "auto"),
               "hasKey": bool(rows.get(name, {}).get("api_key")),
               "credentialUnavailable": is_protected(rows.get(name, {}).get("api_key"))}
        for name in SERVICES}}
    row = next((r for r in connections(cfg) if r["id"] == connection_id), None) if connection_id else None
    if connection_id and row is None:
        raise ValueError("此模型连接已移除，请刷新设置")
    if row and not row.get("model") and not any(r.get("id") == row["id"] for r in cfg.get("model_connections", [])):
        row = None
    from xuloom.tools.search_routing import default_choice, native_backend, resolve_profile, selection
    profile = normalize((row or {}).get("native_search"))
    resolved = resolve_profile(cfg, profile, row['provider'], row.get('model', ''), row.get('base_url', '')) if row else None
    result.update(connectionId=row["id"] if row else None, choice=selection(profile) if row else default_choice(cfg), nativeSearch=profile,
        effective=effective_choice(cfg, resolved) if resolved else default_choice(cfg),
        detectedNative=native_backend(row['provider'], row.get('model', ''), row.get('base_url', '')) if row else None)
    return result


def save(cfg, params):
    from xuloom.security.credentials import api_key
    selected = params.get("selected", cfg.get("web_search_default", "follow"))
    if selected not in {"follow", "builtin", *SERVICES}: raise ValueError("Unknown search service")
    name = params.get("provider")
    cfg = dict(cfg)
    if name is not None:
        if name not in SERVICES: raise ValueError("Unknown search service")
        rows = dict(cfg.get("web_services", {}))
        row = dict(rows.get(name, {}))
        protocol = params.get("protocol", row.get("protocol", "json" if name == "custom" else name))
        if protocol not in PROTOCOLS or name != "custom" and protocol != name: raise ValueError("Unknown search service protocol")
        if name == "custom": row["protocol"] = protocol
        for field, target in (("baseUrl", "base_url"), ("readerUrl", "reader_url")):
            if field in params:
                fallback = DEFAULTS.get(name, ("", ""))[0 if field == "baseUrl" else 1]
                row[target] = address(params[field]) if params[field] else fallback
        if name == "custom" and not row.get("base_url"): raise ValueError("请填写自定义搜索 API 地址")
        if "networkMode" in params:
            if params["networkMode"] not in {"auto", "direct", "system"}: raise ValueError("Invalid search network mode")
            row["network_mode"] = params["networkMode"]
        if params.get("apiKey"):
            row["api_key"] = api_key(params["apiKey"].strip())
        if params.get("clearKey") is True: row.pop("api_key", None)
        rows[name] = row
        cfg["web_services"] = rows
    cfg["web_search_default"] = selected
    return cfg


def choose(cfg, choice, *, connection_id=None, settings=None, native_profile=None):
    """Save one concrete choice and its credentials in one configuration transaction."""
    from xuloom.core.model_catalog import connections
    from xuloom.tools.native_search import BACKENDS, normalize
    if choice not in {*SERVICES, "builtin", *(BACKENDS - {"service"})}: raise ValueError("Unknown search service")
    params = dict(settings or {})
    if params and params.get("provider") != choice: raise ValueError("Search service changed; refresh settings")
    cfg = save(cfg, params) if params else dict(cfg)
    if connection_id:
        rows = connections(cfg)
        row = next((r for r in rows if r["id"] == connection_id), None)
        if row is None: raise ValueError("此模型连接已移除，请刷新设置")
        previous = normalize(row.get("native_search"))
        if choice == 'auto':
            row['native_search'] = normalize({'backend': 'auto'})
        elif choice in SERVICES or choice == "builtin":
            row["native_search"] = normalize({**previous, "backend": "builtin" if choice == "builtin" else "service", "service": choice})
        else:
            row["native_search"] = normalize(native_profile if native_profile is not None else {"backend": choice, "model": previous["model"], "baseUrl": previous["baseUrl"]})
            if row["native_search"]["backend"] != choice: raise ValueError("原生搜索格式与选择不一致")
        cfg["model_connections"] = [row if r["id"] == connection_id else r for r in rows]
    else:
        if choice not in {*SERVICES, "builtin"}: raise ValueError("请先配置模型连接，再使用原生搜索")
        cfg["web_search_default"] = choice
    return cfg


def resolve(options):
    from xuloom.core.config import load_config
    cfg = load_config()
    profile = options.get("profile", {})
    if profile.get("backend", "builtin") not in {"builtin", "service"}: return None
    name = effective_choice(cfg, profile)
    if name not in SERVICES: return None
    from xuloom.security.credentials import api_key
    row = cfg.get("web_services", {}).get(name, {})
    defaults = DEFAULTS.get(name, ("", ""))
    protocol = row.get("protocol", "json" if name == "custom" else name)
    if protocol not in PROTOCOLS: raise ValueError("Unknown search service protocol")
    return {"provider": name, "protocol": protocol, "api_key": api_key(row.get("api_key", "")),
            "base_url": address(row.get("base_url") or defaults[0]),
            "reader_url": address(row.get("reader_url") or defaults[1]) if row.get("reader_url") or defaults[1] else "",
            "network_mode": row.get("network_mode", "auto"), "owner": options.get("owner")}


async def execute(settings, query, limit, *, url=None):
    from xuloom.tools.native_search import source
    from xuloom.tools.web_content import blocked_page, restricted
    from xuloom.tools.web_network import network_error
    name, key = settings["provider"], settings["api_key"]
    protocol = settings.get("protocol", name)
    meta = {"backend": name, "operation": "fetch" if url else "search", "protocol": protocol}
    if not key and name != "custom":
        return build_tool_result(ok=False, is_error=True, content="Search service key is missing; configure it in search settings.", metadata={**meta, "code": "credential_missing"})
    if url and not settings["reader_url"]: return None
    headers = {"Accept": "application/json", **({"Authorization": "Bearer " + key} if key else {})}
    target = settings["reader_url"] if url else settings["base_url"]
    method, params, payload = "GET", {}, None
    if protocol == "jina":
        if url: target += "/" + url
        else: params = {"q": query, "num": min(limit, 20)}
    elif protocol == "brave":
        headers.pop("Authorization", None)
        headers["X-Subscription-Token"] = key
        params = {"q": query, "count": min(limit, 20)}
    elif protocol == "tavily":
        method = "POST"
        payload = {"urls": [url]} if url else {"query": query, "max_results": min(limit, 20)}
    elif protocol == "json":
        params = {"url": url} if url else {"q": query, "max_results": limit}
    else:
        raise ValueError("Unknown search service protocol")
    loop = asyncio.get_running_loop()
    gate = _gates.setdefault(loop, asyncio.Semaphore(2))
    try:
        async def request():
            async with gate:
                return await _request(settings, method, target, headers, params, payload)
        body = await asyncio.wait_for(request(), timeout=60)
        if url:
            data = body if protocol == "json" else body.get("data", {}) if protocol == "jina" else next(iter(body.get("results", [])), {})
            text = data.get("content", "") if protocol in {"jina", "json"} else data.get("raw_content", "")
            if blocked_page(data.get("title"), text): return restricted(meta)
            if not isinstance(text, str) or not text.strip(): raise ValueError("Reader returned no content")
            return build_tool_result(ok=True, content=text, metadata={**meta, "sources": [source(url, data.get("title"))],
                "content_chars": len(text), "usage": data.get("usage", body.get("usage", {}))})
        rows = body.get("data", []) if protocol == "jina" else body.get("web", {}).get("results", []) if protocol == "brave" else body.get("results", [])
        if not isinstance(rows, list): raise ValueError("Search response has no result list")
        sources, blocks, rejected, restricted_content = [], [], [], 0
        for item in rows:
            if not isinstance(item, dict): continue
            ref = source(item.get("url"), item.get("title"))
            if not ref or ref["url"] in {s["url"] for s in sources}: continue
            excerpt = item.get("description") or item.get("snippet") or item.get("content") or ""
            if blocked_page(item.get("title"), excerpt):
                rejected.append(ref["url"])
                continue
            if blocked_page(item.get("title"), item.get("content", "")):
                restricted_content += 1
            sources.append(ref)
            blocks.append(f"[{len(sources)}] {ref['title']}\nURL: {ref['url']}\n{str(excerpt)[:2200]}")
            if len(sources) >= limit: break
        meta.update(restricted_count=len(rejected), restricted_content_count=restricted_content)
        if rejected and not sources: return restricted({**meta, "result_count":0})
        if rejected or restricted_content:
            blocks.append(f"Access note: {len(rejected)} result(s) excluded (access restricted); {restricted_content} result(s) use search snippets only, with page content access restricted.")
        return build_tool_result(ok=True, content="\n\n".join(blocks) or "No matching sources were returned.",
            metadata={**meta, "sources": sources, "sources_in_content": True, "result_count": len(sources), "usage": body.get("usage", {})})
    except asyncio.CancelledError:
        raise
    except Exception as error:
        diagnostic = network_error(error, meta, [key])
        return build_tool_result(ok=False, is_error=True, content=f"Search service {name} failed ({diagnostic['code']}); inspect search settings and retained diagnostics.", metadata=diagnostic)


async def _request(settings, method, target, headers, params, payload):
    from xuloom.core.network import model_http_client
    async with model_http_client(network_mode=settings["network_mode"], request_owner=settings.get("owner")) as client:
        for attempt in range(2):
            async with client.stream(method, target, headers=headers, params=params, json=payload, timeout=httpx.Timeout(40, connect=10)) as response:
                if response.status_code in {429, 502, 503, 504} and attempt == 0:
                    try: delay = float(response.headers.get("retry-after", "1"))
                    except ValueError: delay = 60
                    if 0 <= delay <= 3:
                        await asyncio.sleep(delay)
                        continue
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 5_000_000: raise ValueError("Search response exceeds 5 MB")
                return json.loads(data)
