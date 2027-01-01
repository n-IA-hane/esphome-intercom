# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native Home Assistant call triggers backed by canonical PBX events."""

from __future__ import annotations
from .apps.queue.policy import QUEUE_EXIT_REASONS
from .ha.automation.call_filters import trunk_selector_id, validate_call_selectors
from .pbx.call.causes import TerminalReason


import asyncio
from copy import deepcopy
import logging

import voluptuous as vol

from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.trigger import Trigger, TriggerConfig

from .ha.automation.automation_context import CallExecution, current_execution
from .ha.automation.automation_routing import MATCH_MODES, automation_event_type, matches_call, receiving_offer_namespace
from .ha.automation.call_deadlines import CallDeadline
from .ha.runtime.entry import call_runtime_artifacts as call_registry
from .pbx.call.session import CallToken
from .pbx.call.termination import TerminationIntent, TerminationInitiator
from .pbx.plan.route_precedence import parse_range_number
from .ha.configuration.const import CALL_EVENT, SIP_DTMF_EVENT
from .ha.runtime.entry import registration_data


TRIGGER_EVENTS = {
    "call_started": frozenset({"outgoing_call"}),
    "call_received": frozenset({"account_offered", "automation_requested"}),
    "call_unanswered": frozenset({"ringing", "remote_ringing"}),
    "route_requested": frozenset({"route_requested"}),
    "call_connected": frozenset({"answered", "connected"}),
    "call_ended": frozenset({"ended", "missed", "failed"}),
    "call_picked_up": frozenset({"picked_up"}),
    "dtmf_received": frozenset({"dtmf"}),
}
_LOGGER = logging.getLogger(__name__)


OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Optional("caller"): cv.string,
        vol.Optional("destination"): cv.string,
        vol.Optional("destination_device"): cv.string,
        vol.Optional("destination_entity"): cv.string,
        vol.Optional("caller_account"): cv.string,
        vol.Optional("original_caller_account"): cv.string,
        vol.Optional("queue_exit_reason"): vol.In(QUEUE_EXIT_REASONS),
        vol.Optional("destination_account"): cv.string,
        vol.Optional("caller_number"): cv.string,
        vol.Optional("caller_extension"): cv.string,
        vol.Optional("destination_number"): cv.string,
        vol.Optional("destination_extension"): cv.string,
        vol.Optional("caller_match"): vol.In(MATCH_MODES),
        vol.Optional("destination_match"): vol.In(MATCH_MODES),
        vol.Optional("caller_range_end"): cv.string,
        vol.Optional("destination_range_end"): cv.string,
        vol.Optional("ingress"): vol.In(["trunk", "extension"]),
        vol.Optional("trunk"): cv.string,
        vol.Optional("inbound_trunk_id"): cv.string,
        vol.Optional("outbound_trunk_id"): cv.string,
        vol.Optional("called_number"): cv.string,
        vol.Optional("reason"): cv.string,
        vol.Optional("outcome"): vol.In(["ended", "missed", "failed"]),
        vol.Optional("digit"): vol.In(list("0123456789*#ABCD")),
        vol.Optional("source_leg"): vol.In(["caller", "callee"]),
        vol.Optional("for"): cv.positive_time_period,
        vol.Optional("priority"): vol.All(vol.Coerce(int), vol.Range(min=-1000, max=1000)),
    }
)


class VoipCallTrigger(Trigger):
    @classmethod
    async def async_validate_config(cls, hass, config):
        result = vol.Schema({vol.Optional("options", default=dict): OPTIONS_SCHEMA})(
            config
        )
        if any(result["options"].get(key) for key in ("destination_device", "destination_entity")):
            from .ha.automation.automation_contact_device import resolve_automation_contact_selection
            try:
                resolve_automation_contact_selection(hass, result["options"])
            except ValueError as error:
                raise vol.Invalid(str(error)) from error
        validate_call_selectors(hass, result["options"])
        for side in ("caller", "destination"):
            options = result["options"]
            mode = options.get(side + "_match", "exact")
            values = [str(options[field]).strip() for field in (side, side + "_number", side + "_extension")
                      if options.get(field)]
            if mode == "pattern":
                for value in values:
                    if len(value) > 256:
                        raise vol.Invalid("Call match patterns must not exceed 256 characters")
                    cv.is_regex(value)
            elif mode == "range":
                end = parse_range_number(options.get(side + "_range_end", ""))
                starts = [parse_range_number(value) for value in values]
                if not starts or end is None or any(start is None or start > end for start in starts):
                    raise vol.Invalid("A call number range requires numeric start and end values in ascending order")
        return result

    def __init__(self, hass, config: TriggerConfig):
        super().__init__(hass, config)
        self._kind = config.key.rsplit(".", 1)[-1]
        self._options = dict(config.options or {})
        if self._options.get("trunk"):
            self._options["trunk"] = trunk_selector_id(hass, self._options["trunk"])

    async def async_attach_runner(self, run_action, did_not_trigger=None):
        runs: set[asyncio.Task] = set()
        deadlines: dict[CallToken, CallDeadline] = {}
        registration = registration_data(self._hass)
        if self._kind == "route_requested":
            registration.route_trigger_filters[self] = dict(self._options)
        if self._kind == "call_unanswered":
            registration.unanswered_trigger_filters[self] = dict(self._options)

        async def finish(task, execution, offered_policy):
            try:
                result = await task
            except asyncio.CancelledError:
                result = None
            except Exception:
                _LOGGER.exception("Call automation execution failed")
                result = None
            finally:
                from .ha.diagnostics.keypad import finish_choice
                finish_choice(self._hass, execution)
                execution.active = False
                if offered_policy is not None:
                    offered_policy.pending_handlers -= 1
                if execution.route_window is not None:
                    execution.route_window.complete(execution.route_actor)
            registry = call_registry(self._hass)
            if not registry.is_generation_current(
                execution.token.call_id, execution.token.generation
            ):
                return
            application = registry.resource_for(execution.token.call_id, "automation")
            if application is None:
                return
            if offered_policy is not None and application.policy is not offered_policy:
                return
            call = application.policy.call
            if not call.current:
                return
            if application.controller != execution.controller:
                # All matching native handlers finished without taking control.
                # A missing handler still needs the contact's ordinary timer.
                if (offered_policy is not None and not offered_policy.pending_handlers
                        and not application.controller and offered_policy.settings.fallback
                        and not call.outgoing and offered_policy.deadline is not None):
                    await application.expire()
                return
            if result is None:
                await application.expire()
            elif not application.policy.resume_after_forward():
                call.finish(
                    TerminationIntent(
                        TerminalReason.LOCAL_HANGUP if call.answered else TerminalReason.TIMEOUT,
                        initiator=TerminationInitiator.TIMEOUT),
                )

        def dispatch(event, payload, route_window=None):
            token = CallToken(
                str(payload.get("call_id") or ""), int(payload.get("generation") or 0)
            )
            registry = call_registry(self._hass)
            session = registry.get_session(token.call_id)
            if session is not None and session.generation != token.generation:
                if route_window is not None:
                    route_window.complete(self)
                return
            context = registry.event_context(token.call_id)
            if (
                session is None
                and context is not None
                and not registry.is_terminated(
                    token.call_id, generation=token.generation
                )
            ):
                if route_window is not None:
                    route_window.complete(self)
                return
            if (
                self._kind not in {"dtmf_received", "call_unanswered"}
                and context is not None
            ):
                sequence = int(payload.get("sequence") or 0)
                destination = str(payload.get("callee") or "")
                namespace = ""
                if self._kind == "call_received" and payload.get("event_type") == "account_offered":
                    # Several presentation updates describe the same account
                    # offer. Forwarding advances the Call's existing route hop;
                    # a return to this account is a new receiving occurrence.
                    sequence = context.route_hops
                    namespace = receiving_offer_namespace(payload, self._options)
                    destination = namespace
                if not context.accept_trigger(
                    self, sequence, destination, namespace=namespace,
                ):
                    if route_window is not None:
                        route_window.complete(self)
                    return
            execution = CallExecution(token, payload)
            if route_window is not None:
                execution.route_actor = self
                execution.route_window = route_window
            if (
                self._kind == "call_unanswered"
                and session is not None
                and context is not None
            ):
                execution.ringing_guard = (context.sequence, session.callee)
            offered_policy = None
            if (self._kind == "call_received" and automation_event_type(payload) == "automation_requested"
                    and session is not None):
                application = registry.resource_for(token.call_id, "automation")
                if application is not None and not application.controller:
                    offered_policy = application.policy
            binding = current_execution.set(execution)
            try:
                task = run_action(
                    {"call": payload},
                    f"Call from {payload.get('caller') or 'unknown'} to {payload.get('callee') or 'unknown'}",
                    event.context,
                )
                # The completion callback needs the same controller as the
                # action, including when a destination fails before it rings.
                observer = self._hass.async_create_task(finish(task, execution, offered_policy), eager_start=False)
            except BaseException:
                if route_window is not None:
                    route_window.complete(self)
                raise
            finally:
                current_execution.reset(binding)
            if offered_policy is not None:
                offered_policy.pending_handlers += 1
            runs.add(observer)
            observer.add_done_callback(runs.discard)

        @callback
        def receive(event):
            payload = deepcopy(dict(event.data))
            kind = (
                "dtmf"
                if event.event_type == SIP_DTMF_EVENT
                else automation_event_type(payload)
            )
            if self._kind == "call_received" and kind == "account_offered":
                # Device and hardware aliases are for HA compatibility. A
                # native trigger addresses the account admitted by the Dial.
                payload["endpoint_id"] = payload["dest_account_username"]
            if payload.get("scope") == "phone_policy":
                if (self._kind == "call_unanswered" and self._options.get("for") is None
                        and matches_call(payload, self._options, hass=self._hass)):
                    dispatch(event, payload)
                return
            token = CallToken(
                str(payload.get("call_id") or ""), int(payload.get("generation") or 0)
            )
            matched = kind in TRIGGER_EVENTS[self._kind] and matches_call(
                payload, self._options, hass=self._hass
            )
            if self._kind != "call_unanswered":
                route_window = None
                if self._kind == "route_requested" and kind == "route_requested":
                    route = call_registry(self._hass).artifact_for(token.call_id, "pending_route")
                    route_window = route.proposals if route is not None else None
                if matched:
                    dispatch(event, payload, route_window)
                elif route_window is not None:
                    route_window.complete(self)
                return
            previous = deadlines.get(token)
            if previous is not None:
                if kind in {
                    "answered",
                    "connected",
                    "ended",
                    "missed",
                    "failed",
                    "forwarding",
                }:
                    previous.cancel()
                return
            if not matched:
                return
            if self._options.get("for") is None:
                # A phone-configured deadline emits the native no-answer event.
                # Explicit durations retain their independent automation timer.
                return
            registry = call_registry(self._hass)
            session = registry.get_session(token.call_id)
            if session is None or not session.owns(token):
                return
            destination = session.callee

            def expired():
                current = registry.get_session(token.call_id)
                if (
                    current is not None
                    and current.owns(token)
                    and current.state in {"ringing", "remote_ringing"}
                    and current.callee == destination
                ):
                    dispatch(event, payload)

            deadline = CallDeadline(
                registry, session, f"deadline:unanswered:{id(self)}", expired
            )
            deadline.on_close = lambda: deadlines.pop(token, None)
            deadlines[token] = deadline
            duration = self._options.get("for")
            deadline.arm(
                self._hass.loop,
                duration.total_seconds(),
            )

        remove = self._hass.bus.async_listen(
            SIP_DTMF_EVENT if self._kind == "dtmf_received" else CALL_EVENT, receive
        )

        @callback
        def detach():
            remove()
            registration.route_trigger_filters.pop(self, None)
            registration.unanswered_trigger_filters.pop(self, None)
            for deadline in tuple(deadlines.values()):
                deadline.cancel()
            # HA owns running automations; their completion releases call control.

        return detach


class VoicemailReceivedTrigger(Trigger):
    """Run ordinary HA actions after the complete message has been saved."""

    def __init__(self, hass, config: TriggerConfig):
        super().__init__(hass, config)
        self._options = config.options or {}

    @classmethod
    async def async_validate_config(cls, hass, config):
        return vol.Schema({vol.Optional("options", default=dict): vol.Schema({
            vol.Optional("mailbox"): cv.string,
        })})(config)

    async def async_attach_runner(self, run_action, did_not_trigger=None):
        from .ha.configuration.const import EVENT_VOICEMAIL_RECEIVED
        from .ha.media.mailbox_actions import current_message
        from .ha.runtime.entry import endpoint_directory
        from .ha.configuration.account_references import resolve_service_phone
        from homeassistant.exceptions import ServiceValidationError

        selector = self._options.get("mailbox")

        @callback
        def receive(event):
            data = dict(event.data)
            if selector:
                endpoints = endpoint_directory(self._hass)
                try:
                    endpoint = resolve_service_phone(endpoints, selector, allow_internal=True, hass=self._hass)
                except ServiceValidationError:
                    return
                if endpoint is None or endpoint.endpoint_id != data.get("mailbox_id"):
                    return
            binding = current_message.set((data["mailbox_id"], data["message_id"]))
            try:
                run_action({"voicemail": data}, "Voicemail received", event.context)
            finally:
                current_message.reset(binding)

        return self._hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, receive)


async def async_get_triggers(hass):
    return {**dict.fromkeys(TRIGGER_EVENTS, VoipCallTrigger), "voicemail_received": VoicemailReceivedTrigger,
            "phone_state_changed": PhoneStateTrigger, "mailbox_changed": PhoneStateTrigger}


class PhoneStateTrigger(Trigger):
    """Expose committed phone and mailbox transitions through native HA triggers."""

    def __init__(self, hass, config):
        super().__init__(hass, config)
        self._options = config.options or {}
        self._kind = config.key.rsplit(".", 1)[-1]

    @classmethod
    async def async_validate_config(cls, hass, config):
        return vol.Schema(
            {
                vol.Required("options"): {
                    vol.Required("phone"): cv.string,
                    vol.Optional("from"): vol.In(
                        ["idle", "unavailable", "calling", "ringing", "in_call", "held"]
                    ),
                    vol.Optional("to"): vol.In(
                        ["idle", "unavailable", "calling", "ringing", "in_call", "held"]
                    ),
                }
            }
        )(config)

    async def async_attach_runner(self, run_action, did_not_trigger=None):
        from .ha.presentation.phone_state import phone_state_observer
        from .ha.directory.phone_selectors import resolve_phone
        from homeassistant.exceptions import ServiceValidationError

        observer = phone_state_observer(self._hass)

        @callback
        def changed(payload, context=None):
            try:
                endpoint = resolve_phone(self._hass, self._options["phone"])
            except ServiceValidationError:
                return
            if endpoint.endpoint_id != payload["endpoint_id"]:
                return
            before, after = payload["previous"] or {}, payload["phone"] or {}
            field = "mailbox" if self._kind == "mailbox_changed" else "state"
            if before.get(field) == after.get(field):
                return
            if self._kind == "phone_state_changed" and any(
                self._options.get(key) is not None and self._options[key] != value
                for key, value in (
                    ("from", before.get("state")),
                    ("to", after.get("state")),
                )
            ):
                return
            call = payload.get("call") if self._kind == "phone_state_changed" else None
            if (
                self._kind == "phone_state_changed"
                and call is None
                and len(after.get("calls", ())) == 1
            ):
                call = after["calls"][0]
            execution = None
            if call is not None and call.get("call_id") and call.get("generation"):
                from .ha.presentation.account_fields import ha_phone_device_fields
                snapshot = {
                    **call,
                    "endpoint_id": endpoint.endpoint_id,
                    **ha_phone_device_fields(endpoint),
                    'account_username': endpoint.username,
                }
                execution = CallExecution(
                    CallToken(call["call_id"], call["generation"]), snapshot
                )
            binding = current_execution.set(execution)
            try:
                task = run_action(
                    deepcopy({"phone": after, "previous": before, "call": call}),
                    self._kind,
                    context,
                )
                if execution is not None:

                    def finished(_task):
                        from .ha.diagnostics.keypad import finish_choice
                        finish_choice(self._hass, execution)
                        execution.active = False

                    task.add_done_callback(finished)
            finally:
                current_execution.reset(binding)

        return observer.subscribe(changed)
