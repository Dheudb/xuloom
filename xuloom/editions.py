"""Product defaults over the shared engine; extension interfaces remain available."""
from functools import lru_cache
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys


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


def core_data_directory(*, platform=None, home=None, env=None):
    target = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    raw_home = str(Path.home()) if home is None else str(home)
    if target == "win32":
        win_home = PureWindowsPath(raw_home)
        base = env.get("LOCALAPPDATA")
        win_root = (PureWindowsPath(base) if base and PureWindowsPath(base).is_absolute() else win_home / "AppData" / "Local") / "XuloomCore"
        return Path(str(win_root)) if platform is None else win_root
    posix_home = PurePosixPath(raw_home)
    if target == "darwin":
        mac_root = posix_home / "Library" / "Application Support" / "XuloomCore"
        return Path(str(mac_root)) if platform is None else mac_root
    base = env.get("XDG_DATA_HOME")
    posix_root = (PurePosixPath(base) if base and PurePosixPath(base).is_absolute() else posix_home / ".local" / "share") / "xuloom-core"
    return Path(str(posix_root)) if platform is None else posix_root


def configure_core():
    """Called only by the Core application entry, before importing configuration."""
    os.environ["XULOOM_EDITION"] = "core"
    os.environ.setdefault("XULOOM_CONFIG_DIR", str(Path.home() / ".xuloom-core"))
    os.environ.setdefault("XULOOM_DATA_DIR", str(core_data_directory()))


def require_method(method, value=None):
    selected = profile(value)
    if method not in selected.get("allowedRpcMethods", ()) and any(method.startswith(prefix) for prefix in selected["blockedRpcPrefixes"]):
        raise ValueError("This capability is not included in Xuloom Core; use an explicit extension or the full edition")
