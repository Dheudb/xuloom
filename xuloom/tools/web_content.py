"""Recognize access interstitials, never infer article content from HTTP success."""
import re
from xuloom.context.tool_results import build_tool_result


def blocked_page(title, text):
    title = str(title or "").strip().casefold()
    # Long articles discussing CAPTCHA/security must not be classified by a keyword.
    body = re.sub(r"\s+", " ", str(text or "")).strip().casefold()
    if len(body) > 6000: return False
    head = body[:1800]
    title_gate = bool(re.search(r"^(?:just a moment[.!… ]*|attention required!?\s*(?:\|\s*cloudflare)?|安全验证(?:\s*[-—|]\s*知乎)?|access denied|verify (?:you are|you're) human)$", title))
    signals = ("performing security verification", "while the website verifies you are not a bot",
               "verify you are human", "verify that you are human", "checking your browser before accessing",
               "系统监测到您的网络环境存在异常", "在您验证完成前，该提示将多次出现")
    signal = any(value in head for value in signals)
    template = any(value in head for value in (
        "while the website verifies you are not a bot", "checking your browser before accessing",
        "系统监测到您的网络环境存在异常", "在您验证完成前，该提示将多次出现"))
    template = template or "performing security verification" in head and "protect against malicious bots" in head
    return title_gate or signal and template and (len(body) < 2000 or "开始验证" in head or "protect against malicious bots" in head)


def restricted(metadata):
    return build_tool_result(ok=False, is_error=True,
        content="Access restricted: a security verification/CAPTCHA page was returned, not the requested article. No article content was read. Use another accessible source or user-provided content.",
        metadata={**metadata, "code":"access_restricted", "page_read":False, "content_usable":False, "retryable":False})
