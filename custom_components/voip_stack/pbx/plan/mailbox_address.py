# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Mailbox addresses shared by PBX routing and configuration validation."""


from collections.abc import Mapping
from dataclasses import dataclass
import re


@dataclass(frozen=True, slots=True)
class MailboxCodes:
    """Numeric keypad choices. Named SIP addresses are stable across changes."""

    own: str = "*97"
    login: str = "*98"
    deposit: str = "*60"

    @classmethod
    def from_data(cls, data: Mapping[str, object] | None) -> "MailboxCodes":
        values = data or {}
        defaults = cls()
        return cls(
            own=str(values.get("voicemail_own_code", defaults.own)),
            login=str(values.get("voicemail_login_code", defaults.login)),
            deposit=str(values.get("voicemail_deposit_prefix", defaults.deposit)),
        )

    def as_data(self) -> dict[str, str]:
        return {"voicemail_own_code": self.own, "voicemail_login_code": self.login,
                "voicemail_deposit_prefix": self.deposit}

    def validate(self) -> None:
        codes = (self.own, self.login, self.deposit)
        for i, value in enumerate(codes):
            if (not re.fullmatch(r"\*[0-9]{1,8}", value) or value.startswith("*8")
                    or any(value.startswith(other) for j, other in enumerate(codes) if i != j)):
                raise ValueError("invalid_mailbox_codes")


def message_selector(identity: str) -> str:
    """Stable keypad reference scoped to the caller's own mailbox."""
    from hashlib import blake2s

    return str(int.from_bytes(blake2s(identity.encode(), digest_size=6).digest())).zfill(15)


def parse_mailbox_address(target: object, codes: MailboxCodes = MailboxCodes()) -> tuple[str, str] | None:
    raw = str(target or "").strip()
    lower = raw.casefold()
    if "@" in raw or lower.startswith(("sip:", "sips:")):
        return None
    if lower in {codes.own, "mailbox"}:
        return "own", ""
    if codes.own and raw.startswith(codes.own + "*"):
        selection = raw[len(codes.own) + 1:]
        if re.fullmatch(r"[0-9]{15}", selection):
            return "own", selection
    if lower == codes.login:
        return "login", ""
    for prefix, mode in (("mailbox.", "access"), ("mailbox+", "access"),
                         ("voicemail.", "deposit"), ("voicemail+", "deposit")):
        if lower.startswith(prefix):
            return mode, raw[len(prefix):]
    if codes.deposit and raw.startswith(codes.deposit):
        extension = raw[len(codes.deposit):]
        if extension.isascii() and extension.isdigit():
            return "deposit", extension
    return None
