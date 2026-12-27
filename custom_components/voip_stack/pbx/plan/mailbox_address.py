# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Mailbox addresses shared by PBX routing and configuration validation."""


import re

from ...core.mailbox_media import MESSAGE_DATE, message_date
from .feature_address import Feature, FeatureCodes, parse_feature_address


def message_address(message_id: str) -> str:
    """The address that plays one message of the caller's own mailbox."""
    date = message_date(message_id)
    return f"{Feature.MAILBOX.value}*{date}" if date else ""


def parse_mailbox_address(target: object, codes: FeatureCodes = FeatureCodes()) -> tuple[str, str] | None:
    raw = str(target or "").strip()
    lower = raw.casefold()
    if "@" in raw or lower.startswith(("sip:", "sips:")):
        return None
    if lower == codes.own:
        return "own", ""
    if (named := parse_feature_address(raw)) is not None:
        feature, selector = named
        if feature is Feature.MAILBOX:
            return ("own", "") if selector is None else ("access", selector)
        if feature is Feature.VOICEMAIL and selector is not None:
            return "deposit", selector
    # One message of the caller's own mailbox, by the date and time that end its file name.
    for own in (codes.own, Feature.MAILBOX):
        if own and lower.startswith(own + "*"):
            selection = raw[len(own) + 1:]
            if re.fullmatch(MESSAGE_DATE, selection):
                return "own", selection
    if lower == codes.login:
        return "login", ""
    if codes.deposit and raw.startswith(codes.deposit):
        extension = raw[len(codes.deposit):]
        if extension.isascii() and extension.isdigit():
            return "deposit", extension
    return None
