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
    DIRECT_NUMBER = "directnumber"

    def address(self, target: str = "") -> str:
        """Compose the address VoIP Stack itself puts on phones, keys and cards."""
        return f"{self.value}+{target}" if target else self.value


class PersonRoute(StrEnum):
    """One destination of a phonebook person, as in ``mobile+Alex``.

    Only the complete address is reserved. A group may still be named Home.
    """

    EXTENSION = "extension"
    MOBILE = "mobile"
    HOME = "home"
    WORK = "work"
    FAX = "fax"
    OTHER = "other"

    def address(self, person: str) -> str:
        return f"{self.value}+{person}"

    @property
    def label(self) -> str:
        """The stored number label. Address books say cell."""
        return "cell" if self is PersonRoute.MOBILE else self.value

    @classmethod
    def of(cls, label: str) -> PersonRoute:
        """The type of a stored number. Custom labels count as other."""
        return next((route for route in (cls.MOBILE, cls.HOME, cls.WORK, cls.FAX) if route.label == label), cls.OTHER)


def parse_person_route(value: str) -> tuple[PersonRoute, str] | None:
    """Split ``mobile+Alex``. A name already in the directory is matched before this."""
    kind, plus, person = value.strip().partition("+")
    if not plus or not person.strip() or kind.casefold() not in PersonRoute:
        return None
    return PersonRoute(kind.casefold()), person.strip()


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


def is_direct_number_key(target: str) -> bool:
    return parse_feature_address(str(target or "").strip()) == (Feature.DIRECT_NUMBER, None)
