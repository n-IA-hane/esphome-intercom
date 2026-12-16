# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Validate configured calling identities without choosing a transport."""

from __future__ import annotations

from urllib.parse import unquote


def identity_text(value: object, field: str, *, user: bool = False) -> str:
    """Validate a configured number/name without changing its numbering plan."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    value = value.strip()
    if len(value) > 256 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"Invalid {field}")
    if user and any(char.isspace() or char in '<>@"\\' for char in value):
        raise ValueError(f"{field} must be a number or SIP username, not an address")
    return value


def normalize_roster_key(value: str) -> str:
    return "".join(ch for ch in unquote(value).strip().casefold() if ch.isalnum())
