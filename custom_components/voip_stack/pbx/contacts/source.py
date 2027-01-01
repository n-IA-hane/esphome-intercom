# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Contact source adapter protocol and result types."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import urlsplit

from .vcard import ParsedCard

SourceErrorKind = Literal["auth", "unreachable", "protocol", "tls"]


@dataclass(frozen=True, slots=True)
class AddressBookRef:
    url: str
    name: str


@dataclass(frozen=True, slots=True)
class SourceInfo:
    collections: tuple[AddressBookRef, ...]


@dataclass(frozen=True, slots=True)
class SyncResult:
    full: bool
    upserts: tuple[ParsedCard, ...]
    removed_uids: tuple[str, ...]
    state: Mapping[str, str]
    # Cards a full result still lists but could not read. Their stored contacts stay.
    kept_uids: tuple[str, ...] = ()


class SourceError(Exception):
    """A contact source failed. The message never carries credentials."""

    def __init__(self, kind: SourceErrorKind, message: str = "") -> None:
        super().__init__(message or kind)
        self.kind: SourceErrorKind = kind


class ContactSourceAdapter(Protocol):
    async def async_validate(self) -> SourceInfo: ...

    async def async_fetch(self, state: Mapping[str, str] | None) -> SyncResult: ...


def origin_of(url: str) -> str:
    """``scheme://host[:port]``, lowercase, default port omitted: where credentials go.

    Raises ``SourceError`` for a URL with a bad port or a login in it.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise SourceError("protocol", "invalid url") from exc
    if not parts.hostname or parts.scheme.lower() not in ("http", "https"):
        raise SourceError("protocol", "invalid origin")
    if parts.username or parts.password or "@" in parts.netloc:
        raise SourceError("protocol", "url must not contain credentials")
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != {"http": 80, "https": 443}.get(scheme):
        host = f"{host}:{port}"
    return f"{scheme}://{host}"
