# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Contact records shared by every contact source."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any, Literal

MANUAL_SOURCE = "manual"

ShareOverride = Literal["inherit", "share", "hide"]
ShareMode = Literal["caller_id_only", "all", "categories"]

_PHOTO_ID = re.compile(r"[0-9a-f]{40}")


def valid_photo_id(value: Any) -> bool:
    """True for a stored photo's content id: 40 lowercase hex characters."""
    return isinstance(value, str) and _PHOTO_ID.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class ContactNumber:
    raw: str
    e164: str = ""
    label: str = "other"
    preferred: bool = False


@dataclass(frozen=True, slots=True)
class Contact:
    id: str
    source_id: str
    name: str
    organization: str = ""
    numbers: tuple[ContactNumber, ...] = ()
    sip_uris: tuple[str, ...] = ()
    extension: str = ""
    categories: frozenset[str] = frozenset()
    share_override: ShareOverride = "inherit"
    enabled: bool = True
    remote_uid: str = ""
    remote_etag: str = ""
    # Content id of the contact's stored photo, or "" for none.
    photo: str = ""

    def display_name(self) -> str:
        if self.name:
            return self.name
        if self.organization:
            return self.organization
        return self.numbers[0].raw if self.numbers else ""

    def preferred_number(self) -> ContactNumber | None:
        for number in self.numbers:
            if number.preferred:
                return number
        for number in self.numbers:
            if number.label == "cell":
                return number
        return self.numbers[0] if self.numbers else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source_id": self.source_id,
            "name": self.name,
            "organization": self.organization,
            "numbers": [
                {
                    "raw": n.raw,
                    "e164": n.e164,
                    "label": n.label,
                    "preferred": n.preferred,
                }
                for n in self.numbers
            ],
            "sip_uris": list(self.sip_uris),
            "extension": self.extension,
            "categories": sorted(self.categories),
            "share_override": self.share_override,
            "enabled": self.enabled,
            "remote_uid": self.remote_uid,
            "remote_etag": self.remote_etag,
            "photo": self.photo,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Contact:
        return cls(
            id=str(raw["id"]),
            source_id=str(raw["source_id"]),
            name=str(raw.get("name", "")),
            organization=str(raw.get("organization", "")),
            numbers=tuple(
                ContactNumber(
                    raw=str(n.get("raw", "")),
                    e164=str(n.get("e164", "")),
                    label=str(n.get("label", "other")),
                    preferred=bool(n.get("preferred", False)),
                )
                for n in raw.get("numbers") or ()
            ),
            sip_uris=tuple(str(u) for u in raw.get("sip_uris") or ()),
            extension=str(raw.get("extension", "")),
            categories=frozenset(str(c) for c in raw.get("categories") or ()),
            share_override=raw.get("share_override", "inherit"),
            enabled=bool(raw.get("enabled", True)),
            remote_uid=str(raw.get("remote_uid", "")),
            remote_etag=str(raw.get("remote_etag", "")),
            photo=raw["photo"] if valid_photo_id(raw.get("photo")) else "",
        )
