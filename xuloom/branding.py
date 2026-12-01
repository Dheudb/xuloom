"""Public name and configuration location for Xuloom."""
import os
from pathlib import Path
from xuloom.editions import profile

APP_NAME = profile()["name"]
CONFIG_DIRECTORY = profile()["configurationDirectory"]


def configuration_file(root, relative):
    return Path(root) / CONFIG_DIRECTORY / relative


def user_configuration_directory(home=None):
    """Resolve the user profile; an explicit home keeps the existing embedding/test override."""
    if home is None and os.environ.get("XULOOM_CONFIG_DIR"):
        return Path(os.environ["XULOOM_CONFIG_DIR"]).expanduser()
    return Path(home if home is not None else Path.home()) / profile()["configurationDirectory"]
