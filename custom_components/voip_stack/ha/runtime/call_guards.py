# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate public HA command guards at the service boundary."""

from __future__ import annotations

from collections.abc import Mapping

from homeassistant.exceptions import ServiceValidationError
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...pbx.call.registry import CallRegistryOperations

from ...pbx.call.command_occurrence import CallCommandOccurrence
from ...pbx.plan.command_guards import validate_call_snapshot as _validate
from ...pbx.plan.errors import PlanAdmissionError
from .errors import service_error


def validate_call_snapshot(registry, call_id, **kwargs):
    try:
        return _validate(registry, call_id, **kwargs)
    except PlanAdmissionError as error:
        raise service_error(error.detail, error.code, **error.values) from error


def command_occurrence_error(call_id: str, data: Mapping[str, object]) -> ServiceValidationError:
    if "dial_id" not in data:
        message = "The selected call generation is no longer current"
    elif "expected_generation" not in data:
        message = "The selected Dial is no longer current"
    else:
        message = "The selected call generation or Dial is no longer current"
    return service_error(message, "call_changed_during_operation", call_id=call_id)


def require_command_occurrence(
    registry: CallRegistryOperations, call_id: str, data: Mapping[str, object],
    *, previous: CallCommandOccurrence | None = None,
) -> CallCommandOccurrence | None:
    """Bind optional public generation/Dial guards to a concrete live owner."""
    if "expected_generation" not in data and "dial_id" not in data:
        return None
    generation, dial_id = data.get("expected_generation"), data.get("dial_id")
    occurrence = None
    if (generation is None or isinstance(generation, int)) and (dial_id is None or isinstance(dial_id, int)):
        occurrence = CallCommandOccurrence.resolve(registry, call_id, generation=generation, dial_id=dial_id)
    if occurrence is None or (previous is not None and occurrence != previous):
        raise command_occurrence_error(call_id, data)
    return occurrence
