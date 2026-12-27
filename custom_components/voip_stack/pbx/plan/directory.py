# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed destinations admitted from phone directory records."""

from __future__ import annotations

from ...core.legacy_identifiers import LEGACY_ACCOUNT_CARD_MODE

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
import re

from ...core.sip_contacts import DirectorySipMode
from .feature_address import Feature, FeatureCodes, parse_feature_address


class MailboxMode(StrEnum):
    DEPOSIT = "deposit"
    ACCESS = "access"
    OWN = "own"
    LOGIN = "login"


@dataclass(frozen=True, slots=True)
class MailboxDestination:
    """Identify a mailbox operation independently of its public dialed alias."""

    mode: MailboxMode
    endpoint_id: str = ""
    selection: str = ""

    @classmethod
    def from_record(cls, record: Mapping[str, object]) -> MailboxDestination | None:
        mode = record.get("mailbox_mode")
        if not isinstance(mode, str) or mode not in MailboxMode:
            return None
        return cls(MailboxMode(mode), str(record.get("mailbox_endpoint_id") or ""))

    def projection(self) -> dict[str, str]:
        """Retain the public directory fields consumed by existing integrations."""
        return {"mailbox_mode": self.mode.value, "mailbox_endpoint_id": self.endpoint_id}


def media_destination(value: str) -> str:
    """A local announcement address contains exactly one media player object id."""
    prefix, _, object_id = value.strip().casefold().partition(".")
    if prefix not in ("media", "media_player") or len(object_id) > 242:
        return ""
    if not re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", object_id):
        return ""
    return f"media.{object_id}"


class DirectoryService(StrEnum):
    QUEUE = "queue"
    PAGING = "paging"
    AUTOMATION = "automation"
    ASSIST = "assist_pipeline"
    MEDIA = "media"


@dataclass(frozen=True, slots=True)
class ServiceDestination:
    """Identify a configured application independently of its display name."""

    kind: DirectoryService
    identity: str

    @classmethod
    def from_record(cls, record: Mapping[str, object], public_id: str) -> ServiceDestination | None:
        kind = record.get("virtual_endpoint")
        if not isinstance(kind, str) or kind not in DirectoryService:
            return None
        service = DirectoryService(kind)
        if service is DirectoryService.QUEUE:
            public_id = str(record.get("queue_id") or "")
        elif service is DirectoryService.PAGING:
            public_id = str(record.get("paging_group_id") or "")
        elif service is DirectoryService.MEDIA:
            public_id = media_destination(str(record.get("media_target") or ""))
            if not public_id:
                raise ValueError("A media contact needs a media player")
        return cls(service, public_id)

    def projection(self) -> dict[str, str]:
        """Serialize the established public phonebook service fields."""
        fields = {"virtual_endpoint": self.kind.value}
        if self.kind is DirectoryService.QUEUE:
            fields["queue_id"] = self.identity
        elif self.kind is DirectoryService.PAGING:
            fields["paging_group_id"] = self.identity
        elif self.kind is DirectoryService.MEDIA:
            fields["media_target"] = self.identity
        return fields


class GroupKind(StrEnum):
    RING = "ring"
    CONFERENCE = "conference"


@dataclass(frozen=True, slots=True)
class GroupDestination:
    """Preserve the ordered members selected for one group call."""

    kind: GroupKind | None
    members: tuple[str, ...]
    ring_members: tuple[str, ...] = ()
    identity: str = ""

    @classmethod
    def from_record(cls, record: Mapping[str, object]) -> GroupDestination | None:
        """Read both declared groups and an account's operation-local member list."""
        if not {"members", "ring_members", "group_type"}.intersection(record):
            return None
        raw_kind = record.get("group_type")
        kind = GroupKind(raw_kind) if isinstance(raw_kind, str) and raw_kind in GroupKind else None
        return cls(kind, _directory_members(record.get("members")), _directory_members(record.get("ring_members")),
                   str(record.get("group_id") or ""))

    def projection(self) -> dict[str, object]:
        """Render a configured group in the published roster format."""
        fields: dict[str, object] = {
            "members": list(self.members),
            "ring_members": list(self.ring_members),
        }
        if self.kind is not None:
            fields["group_type"] = self.kind.value
        if self.identity:
            fields["group_id"] = self.identity
        return fields


@dataclass(frozen=True, slots=True)
class DirectoryReference:
    """Stable identifiers of a directory row independent of its public aliases."""

    endpoint_id: str = ""
    endpoint_kind: str = ""
    device_id: str = ""

    @classmethod
    def from_record(cls, record: dict[str, object]) -> DirectoryReference:
        return cls(
            str(record.get("endpoint_id") or ""),
            str(record.get("endpoint_kind") or ""),
            str(record.get("device_id") or ""),
        )

    def project_into(self, record: dict[str, object]) -> dict[str, object]:
        projected = dict(record)
        for key, value in (
            ("endpoint_id", self.endpoint_id),
            ("endpoint_kind", self.endpoint_kind),
            ("device_id", self.device_id),
        ):
            if str(projected.get(key) or "") != value:
                projected[key] = value
        return projected


@dataclass(frozen=True, slots=True)
class _PublishedAddress:
    """Decode established public v2 labels into independent addressing facts."""

    implicit_account: bool = False
    provisionable_contact: bool = False
    sip_mode: DirectorySipMode = DirectorySipMode.STATIC


_UNCLASSIFIED_ADDRESS = _PublishedAddress()
_CONTACT_ADDRESS = _PublishedAddress(provisionable_contact=True)
_V2_ADDRESSES = {
    "": _CONTACT_ADDRESS,
    "contact": _CONTACT_ADDRESS,
    "sip_account": _PublishedAddress(implicit_account=True, sip_mode=DirectorySipMode.REGISTERED_USER),
    "esphome": _PublishedAddress(implicit_account=True, sip_mode=DirectorySipMode.NATIVE_USER),
    "browser": _PublishedAddress(implicit_account=True),
    LEGACY_ACCOUNT_CARD_MODE: _PublishedAddress(implicit_account=True),
}


@dataclass(frozen=True, slots=True)
class DirectoryAddressing:
    """Authoritative aliases and local delivery declared by an imported or composed row."""

    account: str
    managed_account: bool
    physical_contact: str | None
    local_delivery: bool
    service_label: str
    group_label: str
    sip_mode: DirectorySipMode

    @property
    def application(self) -> bool:
        return bool(self.service_label or self.group_label)

    @classmethod
    def from_record(
        cls, identity: str, username: str, reference: DirectoryReference,
        record: Mapping[str, object], *, has_dial_target: bool,
    ) -> DirectoryAddressing:
        declaration = _V2_ADDRESSES.get(reference.endpoint_kind, _UNCLASSIFIED_ADDRESS)
        service = str(record.get("virtual_endpoint") or "")
        group = str(record.get("group_type") or "")
        local = bool(record.get("local_ha"))
        account = (username or (identity if declaration.implicit_account else "")) if not (service or group) else ""
        contact = (f"contact:{identity}" if declaration.provisionable_contact and has_dial_target
                   and not (service or group or local) else None)
        return cls(account, declaration.implicit_account, contact, local, service, group, declaration.sip_mode)


class QueueAgentControl(StrEnum):
    LOGIN = "login"
    PAUSE = "pause"


_QUEUE_CONTROLS = {Feature.QUEUE_LOGIN: QueueAgentControl.LOGIN, Feature.QUEUE_PAUSE: QueueAgentControl.PAUSE}


@dataclass(frozen=True, slots=True)
class QueueAgentDestination:
    """A membership operation whose operator is supplied by authenticated ingress."""

    queue: str
    control: QueueAgentControl

    def dial_target(self) -> str:
        """Provision the same user part for dialing and lamp subscriptions."""
        feature = Feature.QUEUE_LOGIN if self.control is QueueAgentControl.LOGIN else Feature.QUEUE_PAUSE
        return feature.address(self.queue)

    @classmethod
    def parse(cls, address: str, codes: FeatureCodes = FeatureCodes()) -> QueueAgentDestination | None:
        """Keep installed keys working, including handsets that strip the first hyphen."""
        feature, queue = parse_feature_address(codes.named(address)) or (None, None)
        control = _QUEUE_CONTROLS.get(feature) if feature is not None else None
        return cls(queue, control) if control is not None and queue is not None else None


def _directory_members(value: object) -> tuple[str, ...]:
    """Decode saved membership lists and comma-separated legacy declarations."""
    if isinstance(value, str):
        return tuple(member.strip() for member in value.split(",") if member.strip())
    if isinstance(value, (tuple, list)):
        return tuple(str(member).strip() for member in value if str(member).strip())
    return ()
