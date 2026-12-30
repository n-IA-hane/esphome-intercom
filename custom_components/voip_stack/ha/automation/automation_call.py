# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""An automation controls one call while the PBX retains signaling and media."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...pbx.call.activity import CallActivityKind
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationInitiator
from ..web.authorization import async_require_service_admin
from .automation_context import current_execution
from ..configuration.duration_policy import resolve_service_timeout
from ..runtime.entry import call_runtime_artifacts as call_registry
from ...pbx.call.application_receipt import ApplicationCommitReceipt

from ..media.local_application import LocalCallApplication


class AutomationCall(LocalCallApplication):
    """HA actions translated into a transport-free, receipt-bound policy."""

    owner = "automation"

    def __init__(self, *args, controller="", **kwargs):
        super().__init__(*args, **kwargs)
        self.policy = None
        self._initial_controller = controller

    @property
    def controller(self):
        return self.policy.controller if self.policy is not None else self._initial_controller

    @controller.setter
    def controller(self, value):
        if self.policy is None:
            self._initial_controller = value
        else:
            self.policy.controller = value

    @property
    def deadline(self):
        return self.policy.deadline if self.policy is not None else None

    @property
    def operation(self):
        return self.policy.operation if self.policy is not None else None

    @property
    def lock(self):
        return self.policy.lock

    def require_current(self, generation=None):
        if (self.operation is not None and self.operation is asyncio.current_task()
                and self.session.termination_started.is_set()):
            raise asyncio.CancelledError
        LocalCallApplication.require_current(self, generation)

    @staticmethod
    def _action(call):
        from ...apps.automation import AutomationAction
        execution = current_execution.get()
        controller = execution.controller if execution is not None else call.context.id
        return AutomationAction(call.service, controller, int(call.data.get("expected_generation", -1)))

    async def _invoke(self, operation):
        from ...pbx.application import ApplicationRejected
        from ...pbx.call.operations import OperationRevoked
        try:
            return await operation
        except OperationRevoked as error:
            raise ServiceValidationError("This call has ended or changed owner") from error
        except ApplicationRejected as error:
            raise ServiceValidationError(str(error)) from error

    async def reenter_route(self, decision, invite, local_ip):
        from ...pbx.plan.routing import RouteAction
        if decision.action is not RouteAction.AUTOMATION:
            return None
        idle_timeout = decision.entry.require_application_timeout()
        self.cancel_deadline()
        self.contact = decision.entry
        self._initial_controller = ""
        self.session.control.bind_application(self)
        self.commit_receipt = ApplicationCommitReceipt.capture(self.session, self)
        bind_automation_policy(self, idle_timeout)
        return self

    def claim(self, call):
        from ...pbx.application import ApplicationRejected
        from ...pbx.call.operations import OperationRevoked
        try:
            self.policy.claim(self._action(call))
        except (ApplicationRejected, OperationRevoked) as error:
            raise ServiceValidationError(str(error)) from error

    def cancel_deadline(self):
        if self.policy is not None:
            self.policy.cancel_deadline()

    def arm_deadline(self):
        self.policy.arm_deadline()

    async def expire(self):
        await self._invoke(self.policy.expire())

    @property
    def ended_by_peer(self) -> bool:
        intent = self.session.termination_intent
        if not self.answered or self.session.control.application is not self or intent is None:
            return False
        if intent.initiator is TerminationInitiator.REMOTE_PEER:
            return intent.reason is TerminalReason.REMOTE_HANGUP
        # A browser hangs up through a local service as the connected phone.
        phones = self.session.participants
        peer = phones.dest_endpoint_id if self.outgoing else phones.source_endpoint_id
        return (intent.initiator is TerminationInitiator.LOCAL_USER
                and intent.reason is TerminalReason.LOCAL_HANGUP
                and bool(peer) and intent.actor_endpoint_id == peer)

    async def close(self, _reason):
        if self.controller and self.session.control.application is self:
            # A later local hangup supersedes an earlier BYE in the same script.
            self.session.event_context.terminal_automation = (self.controller, self.ended_by_peer)
        if self.policy is not None:
            await self.policy.close()

    async def run_operation(self, call, operation, *, timeout):
        return await self._invoke(self.policy.run_operation(self._action(call), operation, timeout=timeout))

    async def _play_announcement(self, call, stream_factory):
        from ..diagnostics.keypad import keypad_progress
        keypad_progress(self.hass, self.session.generation, self.session.caller,
                        "Playing speech" if call.service == "tts_say" else "Playing audio")
        await self._invoke(self.policy.play(self._action(call), stream_factory,
            timeout=resolve_service_timeout(self.hass, "media_timeout", call.data.get("timeout"))))

    async def say(self, call):
        await self._play_announcement(call, lambda: self.policy.services.speech(
            call.data["message"], call.data["tts_entity_id"], call.data.get("language"), call.data.get("options")))

    async def play_media(self, call):
        await self._play_announcement(call,
            lambda: self.policy.services.audio(call.data["media"]["media_content_id"]))

    async def wait_unanswered(self, call):
        await self._invoke(self.policy.wait_unanswered(self._action(call),
            resolve_service_timeout(self.hass, "unanswered_wait", call.data.get("duration"))))

    async def wait_for_dtmf(self, call):
        from ...pbx.call.dtmf import DEFAULT_MENU_INPUT, DigitPolicy
        execution = current_execution.get()
        if execution is not None:
            execution.dtmf_result = None
        from ..diagnostics.keypad import MenuChoice, keypad_progress
        party = self.session.metadata.get("caller_number") or self.session.caller
        keypad_progress(self.hass, self.session.generation, party, "Waiting for DTMF")

        def prompt():
            if "media" in call.data:
                return self.policy.services.audio(call.data["media"]["media_content_id"])
            return self.policy.services.speech(call.data["message"], call.data["tts_entity_id"],
                                               call.data.get("language"), call.data.get("options"))

        result = await self._invoke(self.policy.collect(self._action(call), DigitPolicy(
            maximum=int(call.data.get("max_digits", DEFAULT_MENU_INPUT.maximum)),
            terminator=str(call.data.get("terminator", DEFAULT_MENU_INPUT.terminator)),
            total_timeout=resolve_service_timeout(self.hass, "dtmf_timeout", call.data.get("timeout")),
            inter_digit_timeout=call.data.get("inter_digit_timeout", DEFAULT_MENU_INPUT.inter_digit_timeout)),
            prompt=prompt if "message" in call.data or "media" in call.data else None))
        if execution is not None:
            execution.dtmf_result = result
        digits = result.get("digits", "")
        if digits and execution is not None and execution.token == self.session.token:
            execution.menu_choice = MenuChoice(party)
        else:
            keypad_progress(self.hass, self.session.generation, party,
                            "DTMF received" if digits else "No digits entered", digits,
                            outcome="Timeout" if not digits and result.get("status") == "timeout" else "")
        return result

    async def send_dtmf(self, call):
        return await self._invoke(self.policy.send_digits(self._action(call),
            str(call.data["digits"]).upper(), duration_ms=int(call.data.get("duration_ms", 160)),
            gap_ms=int(call.data.get("gap_ms", 100))))

    async def forward(self, destination, *, on_failure="resume", trunk_id="", ringing_timeout=None, selection=None):
        await self._invoke(self.policy.forward(destination, on_failure=on_failure,
            trunk_id=trunk_id, ringing_timeout=ringing_timeout, selection=selection))

    async def resume(self):
        await self._invoke(self.policy.resume())


def bind_automation_policy(application, idle_timeout: float):
    from ...apps.automation import Automation, AutomationSettings
    from ...pbx.application import bind_application_policy
    from .automation_services import AutomationServices
    from ..runtime.entry import require_runtime_data
    settings = AutomationSettings(idle_timeout, application.contact.fallback)
    bind_application_policy(application, lambda call: Automation(call,
        AutomationServices(application.hass), settings, controller=application._initial_controller),
        routing=require_runtime_data(application.hass).application_route)
    application._initial_controller = ""


def automation_call(hass, call_id: str) -> AutomationCall | None:
    return call_registry(hass).resource_for(call_id, "automation")


def queue_automation_request(application: AutomationCall, *, selection=None) -> None:
    """Publish the accepted application target, suppressing superseded routes."""
    session = application.session
    revision, contact, receipt = session.revision, application.contact, application.commit_receipt

    def publish() -> None:
        if (application.contact is not contact or session.revision != revision
                or not receipt.current):
            return
        application.arm_deadline()
        session.record_activity(CallActivityKind.AUTOMATION_REQUESTED, called_extension=contact.extension,
            destination=contact.display_name, queue_id=selection.queue_id if selection else "",
            queue_exit_reason=selection.queue_exit_reason if selection else "")

    application.hass.loop.call_soon(publish)


async def resolve_application_action(call: ServiceCall):
    """Use the trigger's call or an explicitly selected phone's active call."""
    call_id = str(call.data.get("call_id") or "")
    if not call_id:
        if not call.data.get("device_id"):
            raise ServiceValidationError("Select a phone when running this action without a VoIP call trigger")
        from ..runtime.entry import require_runtime_data

        runtime = require_runtime_data(call.hass)
        phone = await runtime.phones.resolve_source(call)
        endpoint = runtime.endpoints.get(phone.endpoint_id)
        call_id = endpoint.active_call_id if endpoint is not None else ""
        application = automation_call(call.hass, call_id)
        if application is not None:
            call = ServiceCall(call.hass, call.domain, call.service, {
                **call.data, "call_id": call_id,
                "expected_generation": application.session.generation,
            }, context=call.context, return_response=call.return_response)
    else:
        application = automation_call(call.hass, call_id)
    if application is None:
        from ..runtime.entry import automation_commands

        application = await automation_commands(call.hass).take_over(call, call_id)
        if not isinstance(application, AutomationCall):
            raise ServiceValidationError("The automation application was not admitted")
    return application, call


async def async_tts_say(call: ServiceCall) -> None:
    application, call = await resolve_application_action(call)
    try:
        await application.say(call)
    except Exception as err:
        raise ServiceValidationError(f"Announcement failed: {err}") from err


async def async_play_media(call: ServiceCall) -> None:
    application, call = await resolve_application_action(call)
    try:
        await application.play_media(call)
    except Exception as err:
        raise ServiceValidationError("Audio file playback failed; check the media source and call state") from err


async def async_wait_unanswered(call: ServiceCall) -> None:
    application, call = await resolve_application_action(call)
    await application.wait_unanswered(call)


async def async_wait_for_dtmf(call: ServiceCall) -> dict:
    application, call = await resolve_application_action(call)
    try:
        return await application.wait_for_dtmf(call)
    except ServiceValidationError:
        raise
    except Exception as err:
        if "message" not in call.data and "media" not in call.data:
            raise
        raise ServiceValidationError("Keypad prompt failed. Check the audio source and call state.") from err


async def async_forward_automation_call(call: ServiceCall, *, selection=None) -> bool:
    application = automation_call(call.hass, str(call.data.get("call_id") or ""))
    if application is None:
        return False
    await async_require_service_admin(call.hass, call)
    application.claim(call)
    # Only the current HA action can continue a queue exit. Never delegate
    # a destination collected from the keypad or supplied by a SIP peer.
    from ...pbx.call.route_selection import DestinationSource

    execution = current_execution.get()
    if (execution and execution.active and execution.snapshot.get("queue_id")
            and execution.snapshot.get("queue_exit_reason")
            and execution.token.call_id == application.session.call_id
            and execution.token.generation == application.session.generation
            and application.session.routing_permissions.allowed_routes is not None
            and selection is not None and selection.source is DestinationSource.ACTION):
        selection = replace(selection, source=DestinationSource.QUEUE_AUTOMATION,
            queue_id=execution.snapshot["queue_id"])
    await application.forward(
        call.data["destination"], on_failure=call.data.get("on_failure", "resume"),
        trunk_id=str(call.data.get("trunk_id") or ""),
        ringing_timeout=call.data.get("ringing_timeout"),
        selection=selection,
    )
    return True
