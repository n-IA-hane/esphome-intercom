"""One trunk's exact numbers and direct inward dialling blocks."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .roster import RosterEntry

BLOCKS = "trunk_did_blocks"
EXACT = "trunk_did_exceptions"
UNASSIGNED = "trunk_did_unassigned"


def _number(value: object, *, extension: bool = False) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{0,32}" if extension else r"\+?[0-9]{1,32}", value.strip()
    ):
        raise ValueError("Use literal decimal digits and keep leading zeros")
    return value.strip()


def _destination(value: object, *, optional: bool = False) -> str:
    if optional and value in (None, ""):
        return ""
    if (not isinstance(value, str) or not value.strip() or len(value) > 256
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or "@" in value or value.strip().casefold().startswith(("sip:", "sips:", "trunk."))):
        raise ValueError("Choose a local destination")
    return value.strip()


def number_plan(data: Mapping[str, Any]) -> dict[str, Any]:
    """Reject ambiguous peers and overlapping blocks of the same specificity."""
    def rows(key: str, limit: int) -> Sequence[Mapping[str, Any]]:
        items = data.get(key, [])
        if (not isinstance(items, (list, tuple)) or len(items) > limit
                or any(not isinstance(item, Mapping) for item in items)):
            raise ValueError("Invalid list of incoming numbers")
        return items

    exact = {}
    for item in rows(EXACT, 512):
        reject = item.get("reject", False)
        if set(item) - {"number", "destination", "reject"} or not isinstance(reject, bool):
            raise ValueError("Invalid exact number rule")
        number = _number(item.get("number"))
        if number in exact:
            raise ValueError("Duplicate incoming number")
        destination = _destination(item.get("destination"), optional=reject)
        if reject and destination:
            raise ValueError("Choose either a destination or rejection")
        exact[number] = {"reject": True} if reject else {"destination": destination}
    blocks = {}
    for item in rows(BLOCKS, 64):
        if set(item) - {"prefix", "digits", "extension_prefix"}:
            raise ValueError("Invalid number block")
        prefix = _number(item.get("prefix"))
        digits = item.get("digits")
        if isinstance(digits, float) and digits.is_integer():
            digits = int(digits)
        if isinstance(digits, bool) or not isinstance(digits, int) or not 1 <= digits <= 16:
            raise ValueError("Specify the exact number of variable digits")
        start = _number(item.get("extension_prefix", ""), extension=True)
        if (prefix, digits) in blocks or len(start) + digits > 32 or len(prefix.lstrip("+")) + digits > 32:
            raise ValueError("Duplicate or oversized number block")
        blocks[prefix, digits] = start
    return {
        EXACT: [{"number": number, **rule} for number, rule in exact.items()],
        BLOCKS: [{"prefix": prefix, "digits": digits, "extension_prefix": start}
                 for (prefix, digits), start in blocks.items()],
        UNASSIGNED: _destination(data.get(UNASSIGNED, ""), optional=True),
    }


@dataclass(frozen=True, slots=True)
class NumberMatch:
    destination: str
    generated: bool = False
    unassigned: bool = False
    rejected: bool = False


def owns_number(data: Mapping[str, Any], number: str) -> bool:
    """Tell whether a public number belongs to this line, whoever answers it."""
    return bool(number) and (
        any(row["number"] == number and row.get("reject") is not True for row in data.get(EXACT, ()))
        or any(number.startswith(block["prefix"]) and len(number) == len(block["prefix"]) + block["digits"]
               and number[len(block["prefix"]):].isdecimal() for block in data.get(BLOCKS, ())))


def match_number(data: Mapping[str, Any], number: str, entries: Sequence[RosterEntry]) -> NumberMatch | None:
    """Keep the received DID intact. Never turn unassigned suffixes into outgoing calls."""
    for row in data.get(EXACT, ()):
        if number == row["number"]:
            if row.get("reject") is True:
                return NumberMatch("", rejected=True)
            return NumberMatch(row["destination"])
    selected = None
    for block in data.get(BLOCKS, ()):
        prefix = block["prefix"]
        if not number.startswith(prefix):
            continue
        suffix = number[len(prefix):]
        if len(suffix) != block["digits"] or not suffix.isascii() or not suffix.isdigit():
            continue
        if selected is None or len(prefix) > len(selected["prefix"]):
            selected = block
    if selected is None:
        return None
    extension = selected["extension_prefix"] + number[len(selected["prefix"]):]
    assigned = [e for e in entries if e.enabled and e.extension == extension]
    if len(assigned) == 1:
        return NumberMatch(extension, generated=True)
    return NumberMatch(data.get(UNASSIGNED, ""), unassigned=True)
