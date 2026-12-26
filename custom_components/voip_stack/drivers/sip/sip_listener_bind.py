# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Shared policy for adding an IPv6 listener to an active IPv4 socket."""

from contextlib import contextmanager
import errno
import logging


@contextmanager
def optional_ipv6_bind(logger: logging.Logger, transport: str, host: str, port: int):
    """Keep IPv4 during interface loss, but surface port conflicts and other errors."""
    try:
        yield
    except OSError as err:
        if err.errno not in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT, errno.ENODEV):
            raise
        logger.warning("SIP %s [%s]:%s unavailable, continuing on IPv4: %s", transport, host, port, err)
