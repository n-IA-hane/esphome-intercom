# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Validate file names shared by phone profile storage, rendering and delivery."""

from pathlib import PurePosixPath


def safe_profile_path(value: object) -> str:
    path = PurePosixPath(str(value))
    if (not str(value) or path.is_absolute() or ".." in path.parts or "\\" in str(value)
            or any(ord(char) < 32 for char in str(value))):
        raise ValueError("invalid_profile_path")
    return str(path)
