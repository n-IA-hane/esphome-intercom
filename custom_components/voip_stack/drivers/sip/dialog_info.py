# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""RFC 4235 subscription filters, dialog snapshots and full-state XML documents."""

from dataclasses import dataclass, replace
from hashlib import sha256
import re
from xml.etree import ElementTree

from ...core import sip


@dataclass(frozen=True, slots=True)
class DialogState:
    identity: str
    state: str
    direction: str
    call_id: str = ""
    local_tag: str = ""
    remote_tag: str = ""
    held: bool = False
    session_id: str = ""
    generation: int = 0
    leg_id: str = ""
    peer_endpoint_id: str = ""
    peer_name: str = ""
    peer_user: str = ""
    local_uri: str = ""
    remote_uri: str = ""
    local_target: str = ""
    remote_target: str = ""
    rendering: str = ""


@dataclass(frozen=True, slots=True)
class DialogRecipient:
    """Authenticated subscriber and transport used only for NOTIFY presentation."""

    username: str
    address: tuple[str, int]
    transport: str
    previous_id: str


@dataclass(frozen=True, slots=True)
class IndicatorState(DialogState):
    """A handset indicator with no remote party, never a PBX call leg."""


def subscription_filter(event_header):
    """Interpret the RFC 4235 dialog identifiers, preserving their case."""
    _package, pairs = sip._split_semicolon_params(event_header)
    values = {}
    for name, value in pairs:
        if name not in {"call-id", "to-tag", "from-tag"}:
            continue
        if name in values or not value:
            raise ValueError("invalid dialog subscription filter")
        if value.startswith('"') and value.endswith('"'):
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        values[name] = value
    if values and (not values.get("call-id") or not values.get("to-tag")):
        raise ValueError("dialog filter requires call-id and to-tag")
    return tuple(values.get(key, "") for key in ("call-id", "to-tag", "from-tag"))


def filter_dialogs(states, match=("", "", "")):
    return tuple(
        item
        for item in states
        if all(
            not expected or actual == expected
            for actual, expected in zip(
                (item.call_id, item.local_tag, item.remote_tag), match, strict=True
            )
        )
    )


def document(entity, version, states):
    root = ElementTree.Element(
        "dialog-info",
        {
            "xmlns": "urn:ietf:params:xml:ns:dialog-info",
            "version": str(version),
            "state": "full",
            "entity": entity,
        },
    )
    for item in states:
        attributes = {"id": sha256(item.identity.encode("utf-8")).hexdigest(), "direction": item.direction}
        for key, value in (
            ("call-id", item.call_id),
            ("local-tag", item.local_tag),
            ("remote-tag", item.remote_tag),
        ):
            if value:
                attributes[key] = value
        dialog = ElementTree.SubElement(root, "dialog", attributes)
        ElementTree.SubElement(dialog, "state").text = item.state
        if isinstance(item, IndicatorState):
            ElementTree.SubElement(dialog, "remote")
            continue
        local = ElementTree.SubElement(dialog, "local")
        ElementTree.SubElement(local, "identity").text = item.local_uri or entity
        target_uri = item.local_target or (
            entity if item.held and not item.call_id else ""
        )
        if target_uri:
            target = ElementTree.SubElement(local, "target", {"uri": target_uri})
            if item.rendering == "no" or (item.held and not item.call_id):
                ElementTree.SubElement(
                    target, "param", {"pname": "+sip.rendering", "pval": "no"}
                )
        remote_uri = item.remote_uri
        if not remote_uri and item.peer_user:
            address = sip.parse_sip_uri(entity)
            remote_uri = str(replace(address, user=item.peer_user,
                params=tuple((key, value) for key, value in address.params if key.casefold() != "gr")))
        if remote_uri or item.remote_target:
            remote = ElementTree.SubElement(dialog, "remote")
            if remote_uri:
                ElementTree.SubElement(
                    remote, "identity", {"display": item.peer_name}
                ).text = remote_uri
            if item.remote_target:
                ElementTree.SubElement(remote, "target", {"uri": item.remote_target})
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
