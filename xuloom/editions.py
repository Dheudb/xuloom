"""Product defaults over the shared engine; extension interfaces remain available."""
from functools import lru_cache
import json
import os
from pathlib import Path


@lru_cache(maxsize=1)
def profiles():
    return json.loads(Path(__file__).with_name("editions.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def packaged_edition():
    path = Path(__file__).with_name("edition.json")
    return json.loads(path.read_text(encoding="utf-8"))["edition"] if path.is_file() else "full"


def edition(value=None):
    name = value or os.environ.get("XULOOM_EDITION") or packaged_edition()
    if name not in profiles():
        raise ValueError("Unknown Xuloom edition; choose full or core")
    return name


def profile(value=None):
    return profiles()[edition(value)]


def configure_core():
    """Called only by the Core application entry, before importing configuration."""
    os.environ["XULOOM_EDITION"] = "core"
    os.environ.setdefault("XULOOM_CONFIG_DIR", str(Path.home() / ".xuloom-core"))
    data = Path(os.environ["LOCALAPPDATA"]) / "XuloomCore" if os.environ.get("LOCALAPPDATA") else Path.home() / ".local/share/XuloomCore"
    os.environ.setdefault("XULOOM_DATA_DIR", str(data))


def require_method(method, value=None):
    selected = profile(value)
    if method not in selected.get("allowedRpcMethods", ()) and any(method.startswith(prefix) for prefix in selected["blockedRpcPrefixes"]):
        raise ValueError("This capability is not included in Xuloom Core; use an explicit extension or the full edition")
