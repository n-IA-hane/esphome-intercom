# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Validate contact import documents before any replacement is prepared."""

from __future__ import annotations

import json
from typing import Any


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("A JSON field occurs more than once")
    return result


def read_document(text: str) -> Any:
    """Keep ambiguous objects out of both contact import formats."""
    try:
        return json.loads(text.removeprefix("\ufeff"), object_pairs_hook=_unique_fields)
    except (RecursionError, json.JSONDecodeError) as err:
        raise ValueError("Invalid contact JSON") from err


def replacement_records(text: str) -> list[dict[str, Any]]:
    """Accept an explicit roster list, including [], never a service response.

    The general roster reader tolerates unrelated data for display. A writer
    replacing *all* contacts must reject the entire document if any row would
    be ignored, or if the contacts field belongs to another format.
    """
    raw = read_document(text)
    if isinstance(raw, dict):
        fields = raw.keys() & {"contacts", "entries"}
        if len(fields) != 1 or raw.keys() - fields - {"version", "capabilities"}:
            raise ValueError("Provide the roster_json value or a list of contact records")
        raw = raw[fields.pop()]
    if not isinstance(raw, list) or any(
        not isinstance(row, dict) or row.keys() & {"source_id", "numbers", "sip_uris"}
        for row in raw
    ):
        raise ValueError("Expected a list of roster contact records")
    return raw
