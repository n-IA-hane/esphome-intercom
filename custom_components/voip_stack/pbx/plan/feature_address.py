# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""The PBX's public function addresses, one readable name per function.

docs/FEATURE_ADDRESSES.md publishes this table and a test keeps both equal.
The names are a public contract. Add a function here; never rename one or give
an existing name another meaning.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
import re


class Feature(StrEnum):
    """A function a caller can dial by name."""

    MAILBOX = "mailbox"
    VOICEMAIL = "voicemail"
    PARK = "park"
    PICKUP = "pickup"
    QUEUE_LOGIN = "queuelogin"
    QUEUE_PAUSE = "queuepause"

    def address(self, target: str = "") -> str:
        """Compose the address VoIP Stack itself puts on phones, keys and cards."""
        return f"{self.value}+{target}" if target else self.value


# Spellings from earlier releases. They are accepted forever and never generated.
LEGACY_NAMES = {"queue-login": Feature.QUEUE_LOGIN, "queue-pause": Feature.QUEUE_PAUSE}
LEGACY_DOTTED = frozenset({Feature.MAILBOX, Feature.VOICEMAIL, Feature.PARK, Feature.PICKUP})

_NAMES = {**{feature.value: feature for feature in Feature}, **LEGACY_NAMES}
_ADDRESS = re.compile(r"([a-z-]+)(?:([+.])(.*))?", re.IGNORECASE | re.DOTALL)


def parse_feature_address(value: str) -> tuple[Feature, str | None] | None:
    """Split a named address. A target of None means that only the name was dialed."""
    match = _ADDRESS.fullmatch(value)
    feature = _NAMES.get(match[1].casefold()) if match else None
    if match is None or feature is None or (match[2] == "." and feature not in LEGACY_DOTTED):
        return None
    return feature, match[3]


@dataclass(frozen=True, slots=True)
class FeatureCodes:
    """Numeric aliases for a keypad. The names stay the same when these change."""

    own: str = "*97"
    login: str = "*98"
    deposit: str = "*60"
    queue_login: str = ""
    queue_pause: str = ""

    @classmethod
    def from_data(cls, data: Mapping[str, object] | None) -> "FeatureCodes":
        values = data or {}
        return cls(**{field: str(values.get(key, getattr(cls(), field))) for field, key in CODE_SETTINGS.items()})

    def as_data(self) -> dict[str, str]:
        return {key: getattr(self, field) for field, key in CODE_SETTINGS.items()}

    def validate(self) -> None:
        queue = tuple(code for code in (self.queue_login, self.queue_pause) if code)
        codes = (self.own, self.login, self.deposit, *queue)
        for i, value in enumerate(codes):
            if (not re.fullmatch(r"\*[0-9]{1,8}", value) or value.startswith("*8")
                    or any(value.startswith(other) for j, other in enumerate(codes) if i != j)):
                raise ValueError("invalid_mailbox_codes")

    def named(self, address: str) -> str:
        """Read a queue code and its extension as the function they stand for."""
        for code, feature in ((self.queue_login, Feature.QUEUE_LOGIN), (self.queue_pause, Feature.QUEUE_PAUSE)):
            target = address[len(code):]
            if code and address.startswith(code) and target.isascii() and target.isdigit():
                return feature.address(target)
        return address


CODE_SETTINGS = {"own": "voicemail_own_code", "login": "voicemail_login_code", "deposit": "voicemail_deposit_prefix",
                 "queue_login": "queue_login_code", "queue_pause": "queue_pause_code"}
