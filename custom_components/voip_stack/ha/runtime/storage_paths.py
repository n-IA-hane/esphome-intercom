# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Select VoIP storage within Home Assistant's configured media directories."""

from pathlib import Path


def media_directory(hass) -> tuple[str, Path] | None:
    """Keep the native HA source identifier paired with its configured directory."""
    directories = hass.config.media_dirs
    key = "local" if directories.get("local") else next(iter(directories), None)
    if key is None or not directories[key]:
        return None
    return key, Path(directories[key])


def archive_path(hass) -> Path | None:
    """Use local media when available, otherwise the first configured root."""
    media = media_directory(hass)
    return media[1] / "voip_stack" if media else None


def debug_capture_path(hass) -> Path | None:
    """Keep opt-in diagnostics beside recordings in HA's native media source."""
    root = archive_path(hass)
    return root / "debug" if root is not None else None
