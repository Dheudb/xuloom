"""Desktop voice RPC and the existing public BeforeToolUse extension point."""
from .gate import close, gate
from .transcribe import decode_audio, transcribe

NAME = "voice-input"


async def _begin(params, context):
    engine = await context.engine()
    current = gate(engine.session_id)
    receipt = current.begin(params.get("id"), engine.abort_event)
    current.attach(engine)
    return receipt


async def _end(params, context):
    engine = await context.engine()
    return gate(engine.session_id).end(params.get("id"))


async def _transcribe(params, context):
    engine = await context.engine()
    gate(engine.session_id).renew(params.get("id"))
    audio = decode_audio(params.get("audio"))
    return {"text": await transcribe(engine, audio, lang=params.get("language"))}


def register(api):
    api.add_hook("SessionEnd", close)
    api.add_rpc_method("voice.begin", _begin)
    api.add_rpc_method("voice.end", _end)
    api.add_rpc_method("voice.transcribe", _transcribe)
