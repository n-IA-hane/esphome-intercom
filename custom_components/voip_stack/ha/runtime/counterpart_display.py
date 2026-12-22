# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Choose counterpart labels without changing any routable call identity."""

from ...core import sip


def counterpart_display(value="", *, fallback="", name="", display_name="", endpoint=None, entry=None,
                        directory=None, updated=False, direction="", caller="", callee="", connected_party=""):
    """Prefer connected identity, resolving only known user/number echoes.

    An explicit new party must never inherit the requested party's name.
    Existing owners provide aliases and directory facts; no identity is stored.
    """
    def label(value):
        value = str(value or "").strip()
        if value.lower().startswith(("sip:", "sips:")):
            try:
                return sip.parse_sip_uri(value).user
            except sip.SipError:
                return value
        return value

    if direction == "incoming" and label(caller):
        # A numeric provider label can repeat the very same caller in a
        # different national format. Never replace an already resolved name.
        if (directory is not None and display_name and not updated
                and all(c in "0123456789+().- " for c in display_name)
                and directory.caller_display_name(display_name) == caller):
            return caller
        # Forwarded/answered-by identity belongs to the local destination.
        # Keep a cached caller label only when it is not that other party.
        cached_name = label(name) or label(value)
        if cached_name in {label(callee), label(connected_party)} and cached_name != label(caller):
            cached_name = ""
        name = cached_name
        value = display_name or caller
        fallback = caller
    raw_value = str(value or fallback or "").strip()
    value = label(value) or label(fallback)
    display_name = str(display_name or "").strip()
    aliases = {label(fallback)}
    if endpoint is not None:
        aliases.update(label(getattr(endpoint, key, "")) for key in (
            "endpoint_id", "username", "extension", "sip_uri_user"))
    if entry is not None:
        aliases.update(label(getattr(entry, key, "")) for key in (
            "id", "extension", "number", "sip_uri"))
    # A peer may echo the dialed extension in To even when routing resolved
    # that alias to a different SIP user. It supplied no new connected name.
    numeric_echo = display_name.removeprefix("+").isdecimal() and display_name in aliases
    if display_name == raw_value and display_name and (updated or not numeric_echo):
        return display_name
    if updated or not value or value.casefold() in {"anonymous", "restricted", "unavailable"}:
        return value
    if directory is not None:
        if resolved_name := directory.caller_display_name(value):
            return resolved_name
    if value in aliases:
        return (str(getattr(entry, "name", "") or "")
                or str(getattr(endpoint, "name", "") or "") or label(name) or value)
    return value
