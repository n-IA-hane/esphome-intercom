# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bounded BroadSoft DND XML, using the existing authenticated event dialog."""

from xml.etree import ElementTree as ET

from ...core import sip

CONTENT_TYPE = "application/x-as-feature-event+xml"
NAMESPACE = "http://www.ecma-international.org/standards/ecma-323/csta/ed3"
_NAMESPACES = {NAMESPACE, NAMESPACE[:-1] + "5"}


def requested_dnd(body, username):
    """Read an explicit ON/OFF, never a toggle or an inferred busy status."""
    if len(body) > 4096 or b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
        raise ValueError("invalid feature document")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as error:
        raise ValueError("invalid feature document") from error
    namespace, _, name = root.tag.removeprefix("{").partition("}")
    if namespace not in _NAMESPACES or name != "SetDoNotDisturb":
        raise ValueError("unsupported feature")
    if len(root.findall(f"{{{namespace}}}doNotDisturbOn")) != 1:
        raise ValueError("missing feature value")
    value = root.findtext(f"{{{namespace}}}doNotDisturbOn", "").strip()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError("invalid feature value")
    devices = root.findall(f"{{{namespace}}}device")
    if len(devices) > 1:
        raise ValueError("ambiguous feature device")
    if devices:
        identifiers = devices[0].findall(f"{{{namespace}}}deviceIdentifier")
        if len(identifiers) > 1:
            raise ValueError("ambiguous feature device")
        device = ((identifiers[0].text if identifiers else devices[0].text) or "").strip()
        if not device or len(device.encode("utf-8")) > 256 or not device.isprintable():
            raise ValueError("invalid feature device")
        # CSTA DeviceID may be an opaque terminal identifier. Authorization
        # remains the authenticated SIP account and Request-URI, never this hint.
        # Explicit account URIs retain their existing foreign-user protection.
        if device.casefold().startswith(("sip:", "sips:")) or "@" in device:
            uri = device if device.casefold().startswith(("sip:", "sips:")) else "sip:" + device
            try:
                user = sip.parse_sip_uri(uri).user
            except (ValueError, sip.SipError) as error:
                raise ValueError("invalid feature device") from error
            if user.casefold() != username.casefold():
                raise PermissionError("foreign feature device")
    return value in {"true", "1"}


def dnd_document(uri, enabled):
    root = ET.Element("DoNotDisturbEvent", {"xmlns": NAMESPACE})
    ET.SubElement(root, "device").text = uri
    ET.SubElement(root, "doNotDisturbOn").text = "true" if enabled else "false"
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
