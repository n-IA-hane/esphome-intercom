# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Match a parsed SIP URI to the advertised listener."""

from ...core.sip import SipUri


def is_local_listener_uri(uri: SipUri | None, *, local_ip: str, sip_port: int) -> bool:
    """Return whether a parsed SIP URI points back to the current listener."""

    return bool(
        uri is not None
        and uri.host == local_ip
        and int(uri.port or sip_port) == int(sip_port)
    )
