# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Decode LDAP distinguished names and compare their normalized components."""

from ldap3.utils.dn import parse_dn

type DistinguishedName = tuple[tuple[tuple[str, str], ...], ...]


def _unescape(value: str) -> str:
    decoded = bytearray()
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\":
            index += 1
            if index >= len(value):
                raise ValueError("Incomplete DN escape")
            if index + 1 < len(value) and all(c in "0123456789abcdefABCDEF" for c in value[index:index + 2]):
                decoded.append(int(value[index:index + 2], 16))
                index += 2
                continue
            char = value[index]
        decoded.extend(char.encode("utf-8"))
        index += 1
    return decoded.decode("utf-8")


def parse_name(value: str) -> DistinguishedName:
    if not value:
        return ()
    groups, current = [], []
    for name, content, separator in parse_dn(value, strip=True):
        current.append((name.casefold(), _unescape(content)))
        if separator != "+":
            groups.append(tuple(sorted(current)))
            current = []
    return tuple(groups)


def name_key(groups: DistinguishedName) -> DistinguishedName:
    return tuple(tuple((name, content.casefold()) for name, content in group) for group in groups)


def parse_name_key(value: str) -> DistinguishedName:
    return name_key(parse_name(value))
