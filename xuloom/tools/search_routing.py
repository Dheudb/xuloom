"""Deterministic search defaults; no probes, requests or credential access."""
import re
from urllib.parse import urlsplit


def automatic(profile):
    return profile.get('backend', 'builtin') == 'auto' or (profile.get('backend', 'builtin') in {'builtin', 'service'} and 'service' not in profile)


def default_choice(cfg):
    name = cfg.get('web_search_default', 'builtin')
    return 'builtin' if name == 'follow' else name


def native_backend(provider, model, base):
    """Conservative official endpoint/model allowlist; unknown aliases stay external."""
    base = base or {'openai': 'https://api.openai.com/v1', 'anthropic': 'https://api.anthropic.com'}.get(provider, '')
    try:
        url = urlsplit(base)
        port = url.port
    except ValueError:
        return None
    if url.scheme != 'https' or url.username or url.password or url.query or url.fragment or port not in {None, 443}:
        return None
    host, path = (url.hostname or '').lower(), url.path.rstrip('/')
    name = model.lower()
    if host == 'api.deepseek.com' and ((provider == 'openai' and path in {'', '/v1'}) or (provider == 'anthropic' and path in {'/anthropic', '/anthropic/v1'})):
        return 'deepseek'  # Search/Fetch does not use a chat model.
    if provider == 'openai' and host == 'api.openai.com' and path == '/v1':
        if re.fullmatch(r'gpt-6(?:\.[12])?-(?:sol|astra|luna|terra)(?:-\d{4}-\d{2}-\d{2})?', name) or name in {'gpt-4.1', 'gpt-4.1-mini'}:
            return 'openai'
    if provider == 'anthropic' and host == 'api.anthropic.com' and path in {'', '/v1'}:
        if re.fullmatch(r'claude-(?:opus|sonnet|haiku)-(?:4-[56]|5-[25])(?:-\d{8})?', name):
            return 'anthropic'
    qwen_host = host in {'dashscope.aliyuncs.com', 'dashscope-intl.aliyuncs.com', 'dashscope-us.aliyuncs.com'} or bool(re.fullmatch(r'[a-z0-9-]+\.(?:cn-beijing|ap-southeast-1|us-east-1|eu-central-1|ap-northeast-1|cn-hongkong)\.maas\.aliyuncs\.com', host))
    if provider == 'openai' and qwen_host and path == '/compatible-mode/v1':
        if name in {'qwen-plus', 'qwen-flash'} or re.fullmatch(r'qwen(?:3\.[5-8]|4)-(?:plus|max|flash|(?:\d+b(?:-a\d+b)?))(?:-\d{4}(?:-\d{2}-\d{2})?)?', name):
            return 'qwen'
    return None


def resolve_profile(cfg, profile, provider, model, base):
    from xuloom.tools.native_search import normalize
    result = normalize(profile)
    if automatic(result):
        native = native_backend(provider, model, base)
        if native:
            return normalize({'backend': native})
        choice = default_choice(cfg)
        return normalize({'backend': 'builtin' if choice == 'builtin' else 'service', 'service': choice})
    if result['backend'] == 'service':
        choice = result.get('service', default_choice(cfg))
        return normalize({**result, 'backend': 'builtin' if choice == 'builtin' else 'service', 'service': choice})
    return result


def selection(profile):
    if automatic(profile):
        return 'auto'
    return profile.get('service', profile['backend'])
