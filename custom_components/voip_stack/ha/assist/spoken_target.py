"""Conservative voice-only alternatives after a literal directory miss."""
from __future__ import annotations

import re

_PREFIX = re.compile(
    r"^(?:(?:il\s+)?telefono\s+(?:(?:del|della|dello|dei|degli|delle|di)\s+|dell['\u2019]\s*)?"
    r"|(?:il|lo|la|gli|le|the)\s+|l['\u2019]\s*)", re.IGNORECASE,
)


def spoken_alternative(value: str) -> str:
    """Never turn a failed spoken name into a number, URI or feature code."""
    target = value.strip()
    match = _PREFIX.match(target)
    if not match:
        return ""
    name = target[match.end():].strip()
    if not name or not name[0].isalpha() or any(char in name for char in ":@*#+/"):
        return ""
    return name


def spoken_row(directory, value):
    """Keep ambiguous and exact matches authoritative, including inaccessible rows."""
    row = directory.resolve(value)
    if row is None and (name := spoken_alternative(value)):
        row = directory.resolve(name)
    return row
