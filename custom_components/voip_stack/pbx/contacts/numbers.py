# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Phone number normalization used only for matching, never for dialing."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

import phonenumbers
from phonenumbers import NumberParseException

from .model import ContactNumber

_NON_NUMERIC = frozenset({"anonymous", "restricted", "unavailable"})


def normalize_number(raw: str, region: str) -> str:
    """Return the E.164 form of ``raw`` or an empty string."""
    try:
        parsed = phonenumbers.parse(raw, (region or "").strip().upper() or None)
    except NumberParseException:
        return ""
    if not phonenumbers.is_possible_number(parsed):
        return ""
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def caller_keys(raw: str, region: str) -> tuple[str, ...]:
    """Ordered unique E.164 candidates for a caller-ID string."""
    text = (raw or "").strip()
    if not text or text.casefold() in _NON_NUMERIC or any(ch.isalpha() for ch in text):
        return ()
    keys: list[str] = []
    primary = normalize_number(text, region)
    if primary:
        keys.append(primary)
    if text.isascii() and text.isdigit() and not text.startswith("0"):
        international = normalize_number("+" + text, "")
        if international and international not in keys:
            keys.append(international)
    return tuple(keys)


def caller_number_echo(number: str, display: str, region: str) -> bool:
    """Compare numeric From labels with the same keys used by the address book."""
    for raw in (number, display):
        if not raw or len(raw) > 64 or any(c not in "0123456789+().- " for c in raw):
            return False
        if "+" in raw.strip().removeprefix("+"):
            return False
    return bool(set(caller_keys(number, region)).intersection(caller_keys(display, region)))


def dialable(raw: str) -> str:
    """Keep digits, ``*``, ``#`` and a ``+`` that opens the number.

    The ``+`` counts only when it is the first non-whitespace character,
    optionally after opening parentheses.
    """
    out: list[str] = []
    leading = True
    for ch in raw or "":
        if ch.isascii() and ch.isdigit() or ch in "*#":
            out.append(ch)
            leading = False
        elif ch == "+" and leading:
            out.append(ch)
            leading = False
        elif not (ch.isspace() or ch == "("):
            leading = False
    return "".join(out)


def with_e164(numbers: Iterable[ContactNumber], region: str) -> tuple[ContactNumber, ...]:
    return tuple(replace(n, e164=normalize_number(n.raw, region)) for n in numbers)
