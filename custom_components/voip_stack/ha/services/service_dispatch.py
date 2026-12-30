# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authorize service calls and bind routing selections before dispatch."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal, Protocol, overload

from homeassistant.core import HomeAssistant, ServiceCall

from ..web.authorization import async_require_service_admin, async_require_service_control

if TYPE_CHECKING:
    from ...pbx.call.route_selection import DestinationSelection


type ActionHandler = Callable[[ServiceCall], Awaitable[object]]
type ActionHandlerFactory = Callable[[str], ActionHandler]

class ForwardAction(Protocol):
    def __call__(self, call: ServiceCall, *, selection: DestinationSelection | None = None) -> Awaitable[object]: ...


class ServiceHandlers(Protocol):
    """The forward action accepts its already authorized destination selection."""

    @overload
    def __getitem__(self, name: Literal["forward"], /) -> ForwardAction: ...
    @overload
    def __getitem__(self, name: str, /) -> ActionHandler: ...


ADMIN_SERVICES = frozenset({
    "set_external_call_access",
    "add_contact",
    "remove_contact",
    "set_contacts",
    "clear_contacts",
    "export_phonebook",
    "push_phonebook",
    "set_account_settings",
    "create_account",
    "remove_account",
    "rotate_account_password",
    "enable_account",
    "disable_account",
    "list_accounts",
    # These mutate routing/timers without a phone selector. Internal HA
    # automations remain allowed; authenticated callers must be admins so
    # global event-entity control cannot affect another user's call.
    "tts_say",
    "ask_question",
    "play_media",
    "wait_for_dtmf",
    "wait_unanswered",
    "send_to_voicemail",
    "route",
    "select_inbound_destination",
    "set_deadline",
    "cancel_deadline",
    "configure_queue", "get_queue_state", "announce", "stop_announcement",
    "get_queue_activity", "get_queue_metrics",
})


def bind_service_handlers(hass: HomeAssistant, handlers: ServiceHandlers) -> ActionHandlerFactory:
    """Bind dispatch to this integration instance; authorization runs for each call."""
    def handler_for(name: str) -> ActionHandler:
        async def _handle(call: ServiceCall) -> object:
            if name == "get_phone_state":
                from ..web.authorization import async_require_service_read
                await async_require_service_read(hass, call)
            elif name in ADMIN_SERVICES:
                await async_require_service_admin(hass, call)
            else:
                await async_require_service_control(hass, call)
            from ..automation.automation_context import acknowledge_remote_hangup, bind_call_action
            from ..configuration.account_references import canonical_ha_destination

            fields = {"destination", "fallback_destination", "return_destination", "forward_to", "busy_to",
                      "forward_mailbox", "busy_mailbox", "unavailable_mailbox",
                      "unavailable_to", "no_answer_to", "fallback", "fallback_full", "fallback_timeout",
                      "fallback_no_agents", "fallback_disabled", "fallback_removed", "fallback_key",
                      "fallback_join_empty", "endpoint_id",
                      "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id", "targets"}
            values = dict(call.data)
            identity_fields = {"endpoint_id", "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id"}
            for field in fields & values.keys():
                value = values[field]
                if isinstance(value, str):
                    values[field] = canonical_ha_destination(hass, value, device_selector=field in identity_fields)
                elif isinstance(value, (list, tuple)):
                    values[field] = [canonical_ha_destination(hass, item, device_selector=field in identity_fields)
                                     if isinstance(item, str) else item for item in value]
            if values != dict(call.data):
                call = ServiceCall(hass, call.domain, call.service, values,
                                   context=call.context, return_response=call.return_response)
            if name == "hangup" and await acknowledge_remote_hangup(call):
                return None
            call = bind_call_action(call)
            selected = tuple(str(call.data.get(field) or "").strip()
                             for field in ("call_id", "replaces_call_id"))
            if any(selected):
                from ..runtime.entry import call_runtime_artifacts as call_registry
                from ..runtime.errors import service_error

                registry = call_registry(hass)
                for identity in selected:
                    if identity and registry.absorbed_into_call_id(identity):
                        raise service_error("The consultation was absorbed into another call",
                            "call_changed_during_operation", call_id=identity)
            from ...pbx.plan.errors import PlanAdmissionError
            from ..runtime.errors import service_error

            try:
                from ..diagnostics.service_activity import account_service_activity

                with account_service_activity(call):
                    from ..automation.automation_context import bind_forward_selection, current_execution
                    from ..diagnostics.keypad import finish_choice

                    execution = current_execution.get()
                    choice = execution.menu_choice if execution is not None else None
                    if name == "forward":
                        call, selection = bind_forward_selection(call)
                        if choice is not None and (choice.selected_branch() or selection.from_keypad):
                            choice.target = selection.destination
                        else:
                            finish_choice(hass, execution)
                        try:
                            return await handlers["forward"](call, selection=selection)
                        finally:
                            finish_choice(hass, execution)
                    if not name.startswith(("get_", "list_")):
                        finish_choice(hass, execution)
                    return await handlers[name](call)
            except PlanAdmissionError as error:
                raise service_error(error.detail, error.code, **error.values) from error

        return _handle

    return handler_for
