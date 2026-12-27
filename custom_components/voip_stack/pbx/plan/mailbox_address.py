# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Mailbox addresses shared by PBX routing and configuration validation."""


import re

from .feature_address import Feature, FeatureCodes, parse_feature_address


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
    # One message of the caller's own mailbox, numbered as in the spoken menu.
    for own in (codes.own, Feature.MAILBOX):
        if own and lower.startswith(own + "*"):
            selection = raw[len(own) + 1:]
            if re.fullmatch(r"0*[1-9][0-9]{0,3}", selection):
                return "own", str(int(selection))
    if lower == codes.login:
        return "login", ""
    if codes.deposit and raw.startswith(codes.deposit):
        extension = raw[len(codes.deposit):]
        if extension.isascii() and extension.isdigit():
            return "deposit", extension
    return None
