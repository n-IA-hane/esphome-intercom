# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Mailbox addresses shared by PBX routing and configuration validation."""


def parse_mailbox_address(target: object) -> tuple[str, str] | None:
    raw = str(target or "").strip()
    lower = raw.casefold()
    if "@" in raw or lower.startswith(("sip:", "sips:")):
        return None
    if lower in {"*97", "mailbox"}:
        return "own", ""
    if lower == "*98":
        return "login", ""
    for prefix, mode in (("mailbox.", "access"), ("voicemail.", "deposit")):
        if lower.startswith(prefix):
            return mode, raw[len(prefix):]
    if raw.startswith("*60") and raw[3:].isdigit():
        return "deposit", raw[3:]
    return None
