# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Decode and prioritize the contacts supplied by a SIP 3xx response."""

from collections.abc import Iterable
from dataclasses import replace
import re

from ...core import sip


def redirect_contacts(headers: Iterable[str]) -> list[tuple[float, sip.SipUri]]:
    """Parse RFC Contact lists with the common SIP quoting/splitting rules."""
    rows = []
    for header in headers:
        for item in sip._split_comma_header_values(header):
            uri = sip.parse_sip_uri(sip.name_addr_uri(item))
            if ">" in item:
                tail = item.split(">", 1)[1]
                preference = re.search(r"(?:^|;)\s*q=([^;]*)(?:;|$)", tail, re.IGNORECASE)
                q = float(preference[1]) if preference else 1.0
            else:
                q = float(next((value for key, value in uri.params if key.casefold() == "q"), "1"))
                uri = replace(uri, params=tuple((key, value) for key, value in uri.params if key.casefold() != "q"))
            if not 0 <= q <= 1:
                raise ValueError("Invalid redirect Contact preference")
            rows.append((q, len(rows), uri))
    return [(q, uri) for q, _index, uri in sorted(rows, key=lambda row: (-row[0], row[1])) if q > 0]
