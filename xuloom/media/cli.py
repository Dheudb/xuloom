"""Read/edit the same media connections as the App, without a model request."""
import json
import os
from pathlib import Path
import re
import sys

from xuloom.media import config, jobs


def add_parser(sub):
    """Compatibility helper; the bundled media plugin registers the command through ``configure``."""
    configure(sub.add_parser("media", help="Configure generation APIs and inspect durable media receipts"))


def configure(parent):
    actions = parent.add_subparsers(dest="action", required=True)
    for action in ("connections", "save", "remove", "jobs", "status", "cancel"):
        item = actions.add_parser(action)
        item.add_argument("--json", action="store_true")
        if action == "save":
            item.add_argument("--file", required=True, help="Connection JSON file; - reads UTF-8 JSON from stdin")
            item.add_argument("--api-key-env", help="Read the API key from this environment variable, never a command argument")
        if action == "remove":
            item.add_argument("id"); item.add_argument("--yes", action="store_true", help="Confirm removal; existing provider jobs are not cancelled")
        if action in {"jobs", "status", "cancel"}:
            item.add_argument("--cwd", default=os.getcwd()); item.add_argument("--session", required=True)
        if action in {"status", "cancel"}:
            item.add_argument("job_id"); item.add_argument("--permission", choices=("ask", "full"), default="ask")
            item.add_argument("--wait-ms", type=int, default=0)
    actions.add_parser("models", help="List configured generation models without keys or API calls").add_argument("--json", action="store_true")
    model = actions.add_parser("add", help="Configure a generation model without writing JSON")
    model.add_argument("--kind", choices=("image", "image-edit", "video", "speech", "sound", "music"), required=True)
    model.add_argument("--api-url", required=True)
    model.add_argument("--model", required=True)
    model.add_argument("--api-key-env", help="Environment variable containing your key; otherwise ask privately on an interactive terminal")
    model.add_argument("--name", help="Name for a new media API connection")
    model.add_argument("--connection", help="Existing internal connection for editing a listed model")
    model.add_argument("--id", help="Existing internal model ID for editing; otherwise add a new model")
    model.add_argument("--json", action="store_true")
    remove = actions.add_parser("remove-model", help="Remove one model; existing provider jobs are kept")
    remove.add_argument("--connection", required=True)
    remove.add_argument("--model", required=True, help="Internal model entry ID from media models")
    remove.add_argument("--yes", action="store_true")
    remove.add_argument("--json", action="store_true")
    generate = actions.add_parser("generate", help="Generate directly through the media tool; no chat model call")
    generate.add_argument("--kind", choices=sorted(config.KINDS), help="Use this generation type default")
    generate.add_argument("--connection")
    generate.add_argument("--model", help="Internal model entry ID from media models")
    generate.add_argument("--prompt", required=True, help="Generation prompt; - reads UTF-8 stdin")
    generate.add_argument("--inputs", default="{}", help="JSON object of standard generation controls")
    generate.add_argument("--image", action="append", default=[], help="Reference image path (repeatable)")
    generate.add_argument("--output-dir")
    generate.add_argument("--wait-ms", type=int, default=30000)
    generate.add_argument("--cwd", default=os.getcwd())
    generate.add_argument("--session")
    generate.add_argument("--permission", choices=("ask", "full"), default="ask")
    generate.add_argument("--json", action="store_true")
    rename = actions.add_parser("rename", help="Rename a saved media API without changing its key or models")
    rename.add_argument("--connection", required=True); rename.add_argument("--name", required=True); rename.add_argument("--json", action="store_true")
    default = actions.add_parser("default", help="Set or clear the default generation target for one type")
    default.add_argument("--kind", required=True, choices=sorted(config.KINDS)); default.add_argument("--connection"); default.add_argument("--model")
    default.add_argument("--clear", action="store_true"); default.add_argument("--json", action="store_true")


def _operation(receipt, needed):
    from xuloom.features.receipt_view import outcome_fields
    fields = outcome_fields(receipt)
    execution = fields.get("execution_status")
    if needed:
        return {"ok": False, "reason": "approval_required", **fields}
    if execution in ("cancelled", "interrupted", "uncertain", "not_executed", "failed"):
        return {"ok": False, "reason": execution, **fields}
    if fields.get("delivery_status") in ("failed", "filtered"):
        return {"ok": False, "reason": "delivery_" + fields["delivery_status"], **fields}
    if execution == "running":
        return {"ok": True, "reason": "running", **fields}
    ok = execution == "success" if execution else not receipt["is_error"]
    return {"ok": ok, "reason": "completed" if ok else "failed", **fields}


async def dispatch(args, emit):
    if args.action == 'rename':
        return {'models': config.rename_connection(args.connection, args.name)}
    if args.action == 'default':
        if args.clear and (args.connection or args.model) or not args.clear and not (args.connection and args.model):
            raise ValueError('Use --clear or both --connection and --model')
        return {'defaults': config.set_default(args.kind, args.connection, args.model)}
    if args.action == "remove-model":
        if not args.yes:
            raise ValueError("Use --yes to remove this model; existing provider jobs will not be cancelled")
        return {"models": config.remove_model(args.connection, args.model)}
    if args.action == "generate":
        from xuloom.cli import open_engine
        from xuloom.media.plugin import run_submit
        from xuloom.media.tool import MediaInput
        values = MediaInput(action="submit", connection=args.connection, model=args.model, kind=args.kind,
            prompt=sys.stdin.read() if args.prompt == "-" else args.prompt, inputs=json.loads(args.inputs),
            image_paths=args.image, output_dir=args.output_dir, wait_ms=args.wait_ms).model_dump()
        engine = await open_engine(args, emit)
        try:
            receipt, record = await run_submit(engine, values)
            needed = bool(getattr(engine, "_noninteractive_approval_required", False))
            return {**_operation(receipt, needed),
                    "session_id": engine.session_id, "receipt": receipt, "job": record, "generation_completed": bool(record and record["phase"] == "downloaded")}
        finally:
            await engine.aclose()
    if args.action == "models":
        return {"models": config.public_models(), "defaults": config.default_models()}
    if args.action == "add":
        if args.id and not args.connection: raise ValueError("Editing requires --connection and --id")
        if args.api_key_env:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", args.api_key_env) or not os.environ.get(args.api_key_env):
                raise ValueError("The specified API key environment variable is invalid or empty")
            key = os.environ[args.api_key_env]
        elif sys.stdin.isatty():
            from getpass import getpass
            key = getpass("API Key (leave blank to keep the saved key): ")
        elif args.connection: key = ""
        else: raise ValueError("Use --api-key-env in non-interactive mode; the key must not be a command argument")
        value = {"kind": args.kind, "base_url": args.api_url, "model": args.model, "apiKey": key}
        if args.name: value["connectionName"] = args.name
        if args.connection: value.update(connectionId=args.connection, id=args.id)
        return {"models": config.save_model(value)}
    if args.action == "connections":
        return {"connections": config.public_connections()}
    if args.action == "save":
        value = json.loads(sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8-sig"))
        if args.api_key_env:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", args.api_key_env) or not os.environ.get(args.api_key_env):
                raise ValueError("The specified media API key environment variable is invalid or empty")
            value["apiKey"] = os.environ[args.api_key_env]
        return {"connections": config.save(value)}
    if args.action == "remove":
        if not args.yes:
            raise ValueError("Use --yes to confirm removing the connection; provider tasks will not be cancelled")
        return {"connections": config.remove(args.id)}
    if args.action == "jobs":
        return {"jobs": jobs.listing({"session_cwd": os.path.abspath(args.cwd), "session_id": args.session})}
    if args.action in {"status", "cancel"}:
        from xuloom.cli import open_engine
        from xuloom.media.plugin import run_control
        engine = await open_engine(args, emit)
        try:
            receipt, record = await run_control(engine, args.action, args.job_id, args.wait_ms)
            needed = bool(getattr(engine, "_noninteractive_approval_required", False))
            return {**_operation(receipt, needed),
                "job": record, "generation_completed": record["phase"] == "downloaded"}
        finally:
            await engine.aclose()
    raise ValueError("Unknown media command")
