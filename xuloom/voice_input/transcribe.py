"""One bounded transcription request; no model loop, retries or audio persistence."""
import base64
import binascii
import json
import os
from urllib.parse import urlsplit

import httpx

MAX_AUDIO_BYTES = 2_000_000
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def decode_audio(value):
    if not isinstance(value, str) or len(value) > MAX_AUDIO_BYTES * 2:
        raise ValueError("语音数据无效或超过大小限制")
    try:
        audio = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("语音数据不是有效的 Base64") from None
    if len(audio) < 44 or len(audio) > MAX_AUDIO_BYTES or audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        raise ValueError("请提供有效的 WAV 语音")
    return audio


def local_url():
    value = os.environ.get("XULOOM_VOICE_LOCAL_URL", "http://127.0.0.1:8178/inference").strip()
    parsed = urlsplit(value)
    if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment):
        raise ValueError("本地语音识别地址必须是 loopback HTTP 地址，且不能包含凭据或查询参数")
    return value


def language(value):
    if value in (None, ""):
        return None
    if not isinstance(value, str) or len(value) > 12 or not value.replace("-", "").isalpha():
        raise ValueError("语音识别语言无效")
    return value


def endpoint(engine):
    selected = os.environ.get("XULOOM_VOICE_BACKEND", "auto").strip().lower()
    if selected not in {"auto", "provider", "local"}:
        raise ValueError("XULOOM_VOICE_BACKEND 仅支持 auto、provider 或 local")
    backend = "local" if selected == "local" or selected == "auto" and engine.model_provider == "anthropic" else "provider"
    if backend == "local":
        return backend, local_url(), "", ""
    base = str(engine.api_base_url or getattr(engine.client, "base_url", "") or "").rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("当前模型连接没有有效的语音识别地址；可改用本机 whisper-server")
    options = engine.tool_context.get("model_client_options", lambda: {})()
    key = options.get("api_key") or ""
    model = os.environ.get("XULOOM_VOICE_MODEL", "whisper-1").strip()
    if not model or len(model) > 160:
        raise ValueError("语音识别模型配置无效")
    return backend, base + "/audio/transcriptions", key, model


async def transcribe(engine, audio, *, lang=None):
    """Send this recording only to the selected model connection or loopback Whisper."""
    backend, url, key, model = endpoint(engine)
    options = engine.tool_context.get("model_client_options", lambda: {})()
    fields = {"response_format": "json"}
    spoken_language = language(lang)
    if spoken_language:
        fields["language"] = spoken_language
    if model:
        fields["model"] = model
    headers = {"Authorization": "Bearer " + key} if key else {}
    try:
        async with httpx.AsyncClient(trust_env=backend == "provider" and options.get("network_mode") == "system", follow_redirects=False,
                                     timeout=httpx.Timeout(45, connect=8)) as client:
            async with client.stream("POST", url, headers=headers, data=fields,
                                     files={"file": ("command.wav", audio, "audio/wav")}) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ValueError("语音识别响应超过大小限制")
                if response.is_error:
                    raise ValueError(f"语音识别服务返回 HTTP {response.status_code}；请检查当前连接的音频模型或本地 whisper-server")
    except httpx.HTTPError as error:
        target = "本机 whisper-server" if backend == "local" else "当前模型连接"
        raise ValueError(f"无法连接{target}的语音识别服务：{type(error).__name__}") from None
    try:
        value = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("语音识别服务没有返回有效 JSON") from None
    text = value.get("text") if isinstance(value, dict) else None
    if not isinstance(text, str):
        raise ValueError("语音识别服务没有返回文本")
    text = text.strip()
    if len(text) > 20000:
        raise ValueError("语音识别文本超过长度限制")
    if text.lower() in {"[blank_audio]", "[silence]", "(silence)", "you", "thank you", "thanks for watching"}:
        return ""
    return text
