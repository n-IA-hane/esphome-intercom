# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read how favorites were stored before every account had its own list."""

from __future__ import annotations

from collections.abc import Mapping

from ...pbx.contacts.model import MANUAL_SOURCE
from .quick import source_prefix, token


def favorites_before(data) -> dict:
    """Read the previous flags from storage, in a form that survives a restart."""
    lists = data.get("quick")
    # Stable releases had no lists and flagged every synced or imported contact.
    stable = not isinstance(lists, Mapping)
    contacts = []
    partitions = data.get("partitions")
    for source, rows in partitions.items() if isinstance(partitions, Mapping) else ():
        for row in rows if isinstance(rows, list) else ():
            if (not isinstance(row, Mapping) or row.get("quick_dial", True) is not True
                    or stable and (source != MANUAL_SOURCE or row.get("remote_uid"))):
                continue
            contacts.append(source_prefix(source) + token(str(row.get("id"))))
    visibility = data.get("destination_visibility")
    hidden = data.get("hidden_book_destinations")
    books = [key for key, value in visibility.items() if value == "book"] if isinstance(visibility, Mapping) else []
    return {"lists": {} if stable else dict(lists), "contacts": contacts,
            "books": books + [key for key in (hidden if isinstance(hidden, list) else ()) if isinstance(key, str)]}
