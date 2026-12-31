"""Private, optional Call-Info hints for admitted SIP dialogs."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from ...core import sip


WITHHELD = {"anonymous", "restricted", "unavailable", "unknown", "withheld", "private"}


PICTURE_HEADER = "picture_header:"


def picture_header(flags: Iterable[str]) -> str:
    """The header an installed phone profile reads its picture from, else empty."""
    return next((flag.removeprefix(PICTURE_HEADER) for flag in flags if flag.startswith(PICTURE_HEADER)), "")


def image_header(url: str, header: str = "") -> tuple[tuple[str, str], ...]:
    """Call-Info is the standard form. A profile's own header carries a short bare link."""
    if (not url or len(url) > (127 if header else 512)
            or not url.startswith(("http://", "https://")) or not url.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 or c in '<>"' for c in url)):
        return ()
    if header:
        return ((header, url),)
    return (("Call-Info", f"<{url}>;purpose=icon"),)


def icon_identity(message: sip.SipMessage, header: str) -> str:
    """Only an unambiguous, non-withheld address can own a picture."""
    if any(v.strip().casefold() not in {"", "none"} for v in message.header_values("Privacy")):
        return ""
    values = message.header_values(header)
    if len(values) != 1:
        return ""
    try:
        uri = sip.parse_sip_uri(values[0])
    except ValueError:
        return ""
    if (not uri.user.strip() or uri.user.strip().casefold() in WITHHELD
            or uri.host.rstrip(".").casefold() == "anonymous.invalid"
            or sip.name_addr_display_name(values[0]).strip().casefold() in WITHHELD):
        return ""
    return str(uri)


def updated_icon(message: sip.SipMessage, previous_identity: str, *, username: str = "",
                 allowed: Callable[[str], bool] | None = None) -> str | None:
    """An ordinary refresh retains the picture. A changed party cannot inherit it."""
    identity = icon_identity(message, "From")
    if not identity or (username and sip.parse_sip_uri(identity).user.casefold() != username.casefold()):
        return ""
    if message.header_values("Call-Info"):
        return sip.call_info_icon(message, allowed=allowed)
    return None if identity == previous_identity else ""
