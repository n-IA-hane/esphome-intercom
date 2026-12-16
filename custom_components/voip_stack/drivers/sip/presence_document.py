# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Validate and render SIP presence publications in PIDF format."""

from copy import deepcopy
from xml.etree import ElementTree

from ...core import sip


def valid_pidf(body: bytes, target: str) -> bool:
    if len(body) > 64 * 1024:
        return False
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return False
    if root.tag != "{urn:ietf:params:xml:ns:pidf}presence":
        return False
    try:
        entity = sip.parse_sip_uri(root.attrib.get("entity", ""))
    except (ValueError, sip.SipError):
        return False
    return entity.user.lower() == target.lower()


def endpoint_pidf(uri: str, available: bool, publication: bytes | None = None) -> bytes:
    """Compose canonical reachability without rewriting a publication lease."""
    if publication is not None and available:
        return publication
    if publication is None:
        document = ElementTree.Element("presence", {"xmlns": "urn:ietf:params:xml:ns:pidf", "entity": uri})
        status = ElementTree.SubElement(ElementTree.SubElement(document, "tuple", {"id": "phone"}), "status")
        ElementTree.SubElement(status, "basic").text = "open" if available else "closed"
    else:
        namespace = "{urn:ietf:params:xml:ns:pidf}"
        document = ElementTree.fromstring(publication)
        statuses = document.findall(f"{namespace}tuple/{namespace}status")
        if not statuses:
            used = {part.get("id") for part in document.findall(namespace + "tuple")}
            identity = "reachability"
            while identity in used:
                identity += "-1"
            part = ElementTree.SubElement(document, namespace + "tuple", {"id": identity})
            statuses = [ElementTree.SubElement(part, namespace + "status")]
        for status in statuses:
            basics = status.findall(namespace + "basic") or [ElementTree.SubElement(status, namespace + "basic")]
            for basic in basics:
                basic.text = "closed"
    return ElementTree.tostring(document, encoding="utf-8")


def merged_pidf(publications: list[tuple[str, bytes]]) -> bytes:
    """Merge each publisher's tuples under distinct, stable IDs."""
    root = ElementTree.fromstring(publications[0][1])
    merged = ElementTree.Element(root.tag, root.attrib)
    for publication_id, body in sorted(publications, key=lambda item: item[0]):
        for child in ElementTree.fromstring(body):
            child = deepcopy(child)
            for element in child.iter():
                if "id" in element.attrib:
                    element.set("id", f"p{publication_id}-{element.get('id')}")
            merged.append(child)
    return ElementTree.tostring(merged)
