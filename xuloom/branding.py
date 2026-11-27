"""Public name and configuration location for Xuloom."""
from pathlib import Path
from xuloom.editions import profile

APP_NAME = profile()["name"]
CONFIG_DIRECTORY = profile()["configurationDirectory"]


def configuration_file(root, relative):
    return Path(root) / CONFIG_DIRECTORY / relative
