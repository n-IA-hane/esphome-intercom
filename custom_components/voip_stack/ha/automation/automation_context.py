# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""An automation execution refers to its triggering call, never the latest call."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
from typing import Any

from ..diagnostics.keypad import MenuChoice
from uuid import uuid4

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..configuration.const import DOMAIN
from ..runtime.entry import call_runtime_artifacts as call_registry
from ...pbx.call.session import CallToken
from ...core.trace import trace_call
from ...pbx.plan.route_precedence import RouteProposalWindow


_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class CallExecution:
    token: CallToken
    snapshot: dict[str, Any]
    controller: str = field(default_factory=lambda: uuid4().hex)
    active: bool = True
    dtmf_result: dict[str, Any] | None = None
    menu_choice: MenuChoice | None = None
    ringing_guard: tuple[int, str] | None = None
    route_actor: object | None = None
    route_window: RouteProposalWindow | None = None


current_execution: ContextVar[CallExecution | None] = ContextVar(
    "voip_call_execution", default=None
)


def current_rule_id() -> str:
    """Capture the HA automation identity while its action context is active."""
    from homeassistant.helpers.trace import trace_id_get

    trace = trace_id_get()
    if trace is None:
        return ""
    domain, _, unique_id = trace[0].partition(".")
    return unique_id if domain == "automation" and unique_id != "None" else ""


def call_action_actor(hass, call_id: str, *, logger: logging.Logger) -> str:
    """Name only the current automation of this still-current triggering call."""
    fallback = "Home Assistant action"
    if not logger.isEnabledFor(logging.DEBUG):
        return fallback
    execution = current_execution.get()
    if execution is None or not execution.active or execution.token.call_id != call_id:
        return fallback
    from homeassistant.helpers import entity_registry as er

    unique_id = current_rule_id()
    if not unique_id:
        return fallback
    if not call_registry(hass).is_generation_current(call_id, execution.token.generation):
        return fallback
    entity_id = er.async_get(hass).async_get_entity_id("automation", "automation", unique_id)
    state = hass.states.get(entity_id) if entity_id is not None else None
    return f'Automation "{state.name}"' if state is not None else fallback


CALL_ACTIONS = frozenset(
    {
        "answer",
        "decline",
        "hangup",
        "forward",
        "transfer",
        "park",
        "pickup",
        "start_recording",
        "stop_recording",
        "tts_say",
        "ask_question",
        "play_media",
        "route",
        "select_inbound_destination",
        "set_deadline",
        "cancel_deadline",
        "wait_for_dtmf",
        "send_dtmf",
        "wait_unanswered",
        "send_to_voicemail",
    }
)


async def acknowledge_remote_hangup(call: ServiceCall) -> bool:
    """Only the controlling execution can acknowledge its peer's hangup."""
    if call.data.get("device_id") or call.data.get("line_id"):
        return False
    requested = call.data.get("call_id")
    expected = call.data.get("expected_generation")
    execution = current_execution.get()
    if execution is not None:
        token = execution.token
        if (not execution.active or requested and requested != token.call_id
                or expected is not None and expected != token.generation):
            return False
        requested, expected = token.call_id, token.generation
    controller = execution.controller if execution else call.context.id
    registry = call_registry(call.hass)
    if not controller or (requested and registry.absorbed_into_call_id(requested)):
        return False
    # A hangup may still be draining its media. Join that exact cleanup without
    # claiming another call or reissuing a terminal command.
    matches = [
        app for identity, app in registry.resource_items("automation")
        if app.controller == controller and (not requested or requested == identity)
        and (expected is None or expected == app.session.generation)
    ]
    if matches:
        if len(matches) != 1 or not matches[0].ended_by_peer:
            return False
        await matches[0].session.terminated.wait()
        return True
    # Implicit hangup concerns the latest call of this execution. Physical
    # cleanup of two generations can finish in the opposite order.
    completed = (
        (generation, context.terminal_automation[1])
        for identity, (generation, context) in registry.terminated_call_ids.items()
        if context is not None and context.terminal_automation is not None
        and context.terminal_automation[0] == controller
        and (not requested or requested == identity)
        and (expected is None or expected == generation)
        and registry.get_session(identity) is None
    )
    _, ended_by_peer = max(completed, default=(0, False))
    return ended_by_peer


def _bind_outgoing_action(call: ServiceCall) -> ServiceCall:
    """Resolve from existing session owners, never a global preferred phone."""
    if call.service not in {"tts_say", "ask_question", "play_media", "hangup", "forward",
                            "wait_for_dtmf", "send_dtmf", "send_to_voicemail"}:
        return call
    if call.data.get("call_id") or call.data.get("device_id"):
        return call
    registry = call_registry(call.hass)
    matches = [
        application
        for _, application in registry.resource_items("automation")
        if application.outgoing and application.controller == call.context.id
        and application.session.live
    ]
    if not matches:
        if call.service == "send_dtmf":
            # Retain the existing preferred-phone action outside an outgoing
            # application execution; never choose another automation's call.
            return call
        raise ServiceValidationError(
            "This execution has no outgoing Automation call. Call first, or select a phone or call explicitly"
        )
    if len(matches) != 1:
        raise ServiceValidationError(
            "This execution has multiple calls. Select call_id and expected_generation explicitly"
        )
    application = matches[0]
    generation = application.session.generation
    expected = call.data.get("expected_generation")
    application.require_current(generation if expected is None else expected)
    return ServiceCall(
        call.hass, call.domain, call.service,
        {**call.data, "call_id": application.session.call_id, "expected_generation": generation},
        context=call.context, return_response=call.return_response,
    )


def bind_call_action(call: ServiceCall) -> ServiceCall:
    """Resolve implicit actions before dispatch; retain explicit legacy requests."""
    execution = current_execution.get()
    if call.service not in CALL_ACTIONS:
        return call
    if execution is None:
        if call.service == "forward" and call.data.get("use_collected_digits"):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="collected_input_requires_call",
            )
        return _bind_outgoing_action(call)
    if execution.snapshot.get("automation_control") == "observed" and call.service in {
        "forward",
        "transfer",
        "park",
        "start_recording",
        "stop_recording",
        "tts_say",
        "ask_question",
        "play_media",
        "wait_for_dtmf",
        "send_dtmf",
        "wait_unanswered",
        "send_to_voicemail",
        "route",
        "select_inbound_destination",
    }:
        raise ServiceValidationError(
            "This direct call does not pass through Home Assistant"
        )
    requested = str(call.data.get("call_id") or "")
    if requested and requested != execution.token.call_id:
        raise ServiceValidationError(
            "This action selects a different call than its trigger"
        )
    registry = call_registry(call.hass)
    if not execution.active or not registry.is_generation_current(
        execution.token.call_id, execution.token.generation
    ):
        raise ServiceValidationError(
            "The call that triggered this automation has ended"
        )
    if execution.ringing_guard is not None:
        sequence, destination = execution.ringing_guard
        session = registry.get_session(execution.token.call_id)
        context = registry.event_context(execution.token.call_id)
        if (
            session is None
            or session.state not in {"ringing", "remote_ringing"}
            or session.callee != destination
            or context is None
            or context.sequence != sequence
        ):
            raise ServiceValidationError(
                "The unanswered call has changed or has already been answered"
            )
    data = dict(call.data)
    data["call_id"] = execution.token.call_id
    if call.service == "pickup":
        if not data.get("target_device_id") and not data.get("slot"):
            data["target_device_id"] = str(
                execution.snapshot.get("account_device_id")
                or execution.snapshot.get("device_id")
                or execution.snapshot.get("endpoint_id") or ""
            )
        if execution.snapshot.get("leg_id"):
            data.setdefault("leg_id", execution.snapshot["leg_id"])
    if execution.ringing_guard is not None and call.service == "forward":
        data.setdefault("expected_sequence", execution.ringing_guard[0])
    if call.service in {
        "answer",
        "decline",
        "hangup",
        "forward",
        "transfer",
        "park",
        "start_recording",
        "stop_recording",
    } and not data.get("device_id"):
        device_id = execution.snapshot.get("account_device_id") or execution.snapshot.get("device_id")
        if device_id:
            data["device_id"] = device_id
    if call.service in {
        "tts_say",
        "ask_question",
        "play_media",
        "forward",
        "transfer",
        "hangup",
        "wait_for_dtmf",
        "send_dtmf",
        "wait_unanswered",
        "send_to_voicemail",
        "park",
        "pickup",
        "start_recording",
        "stop_recording",
    }:
        expected = data.get("expected_generation")
        if expected is not None and expected != execution.token.generation:
            raise ServiceValidationError(
                "The selected call generation is no longer current"
            )
        data["expected_generation"] = execution.token.generation
    if (call.service == "forward" and _LOGGER.isEnabledFor(logging.DEBUG)
            and execution.route_window is None):
        trace_call(
            _LOGGER, execution.token.call_id,
            "%s requests forwarding to %s; context=%s",
            call_action_actor(call.hass, execution.token.call_id, logger=_LOGGER),
            data.get("destination") or "not specified", call.context.id,
        )
    return ServiceCall(
        call.hass,
        call.domain,
        call.service,
        data,
        context=call.context,
        return_response=call.return_response,
    )


def bind_forward_selection(call: ServiceCall):
    """Keep keypad authority and forwarding preferences on this attempt only."""
    from ...pbx.call.route_selection import DestinationSelection

    data = dict(call.data)
    follow = data.get("follow_account_forwarding", True)
    if not data.pop("use_collected_digits", False):
        return call, DestinationSelection(data.get("destination", ""), follow_account_forwarding=follow)
    execution = current_execution.get()
    if execution is None or not execution.active:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="collected_input_requires_call")
    if data.get("destination"):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="forward_destination_conflict")
    result = execution.dtmf_result
    digits = result.get("digits") if isinstance(result, dict) else None
    if (not isinstance(digits, str) or not 1 <= len(digits) <= 32
            or any(digit not in "0123456789*#ABCD" for digit in digits)
            or result.get("status") not in {"received", "timeout"}):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="collected_input_unavailable")
    selection = DestinationSelection.collected(
        digits, allow_external_numbers=data.pop("allow_external_numbers", False),
        follow_account_forwarding=follow)
    data["destination"] = selection.destination
    return ServiceCall(call.hass, call.domain, call.service, data,
                       context=call.context, return_response=call.return_response), selection


def committed_choice(hass, record, target):
    from ..diagnostics.keypad import visible_digits

    execution = current_execution.get()
    if (execution is None or not execution.active or execution.token.call_id != record.call_id
            or execution.token.generation != record.generation or execution.menu_choice is None
            or not target or execution.menu_choice.target != target):
        return None
    execution.menu_choice = None
    digits = execution.dtmf_result["digits"]
    if target == digits:
        # Collected input can itself be the dial string. Do not copy it to
        # Recorder. The subsequent offer still names the actual called party.
        from ..runtime.entry import runtime_data
        from ...pbx.account.endpoint_registry import EndpointAmbiguousError

        runtime = runtime_data(hass)
        try:
            account = runtime.endpoints.by_extension(target) if runtime else None
        except EndpointAmbiguousError:
            account = None
        target = account.name if account and account.name != digits else "Selected destination"
    return visible_digits(hass, digits), target
