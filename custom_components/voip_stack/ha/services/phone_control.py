# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed dispatch for public phone control actions."""

from __future__ import annotations

from .terminal_inputs import command_termination
from ...drivers.sip.termination import SipTerminalResponse
from ..sip.signaling import prepare_sip_termination


from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..configuration.const import DOMAIN
from ..runtime.phone_commands import (
    ALL_PHONE_OPERATIONS, CallControlRequest, OriginateRequest, PhoneActionResult,
    PhoneAdapter, PhoneDispatcher, PhoneHandle, PhoneOperation,
)
from ...pbx.account.endpoint_registry import EndpointRegistry
from ...pbx.call.phases import LegPhase
from ..device.esphome_actions import (
    async_call_action,
    async_resolve_source_device,
    has_action,
)
from ...pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint, ha_client_endpoint
from .service_endpoints import async_require_phone_service_control
from ..configuration.account_references import resolve_service_phone
from .browser_originate import async_originate_browser_call
from .browser_answer import async_answer_browser_call
from .browser_commands import (
    async_decline_browser_call,
    async_resolve_browser_call_command,
)
from .browser_termination import async_hangup_browser_call

SIP_CONTROL_OPERATIONS = frozenset({PhoneOperation.ORIGINATE, PhoneOperation.HANGUP, PhoneOperation.DECLINE})


class BrowserPhoneAdapter:
    """Control a logical Home Assistant browser phone."""

    async def forward(self, phone, *, call, selection=None):
        from .browser_forward import async_forward_browser_call
        await async_forward_browser_call(call, selection=selection)

    async def originate(
        self,
        phone: PhoneHandle,
        request: OriginateRequest,
        *,
        call: ServiceCall,
    ) -> PhoneActionResult:
        outcome = await async_originate_browser_call(
            call,
            endpoint_id=phone.endpoint_id,
            browser_endpoint=phone.transport_data,
            force_ha_bridge=request.force_ha_bridge,
        )
        return PhoneActionResult(
            operation=PhoneOperation.ORIGINATE,
            phone=phone,
            destination=request.destination,
            call_id=outcome.call_id,
            state=outcome.state,
        )

    async def control(
        self,
        phone: PhoneHandle,
        operation: PhoneOperation,
        request: CallControlRequest,
        *,
        call: ServiceCall,
    ) -> PhoneActionResult:
        command = await async_resolve_browser_call_command(
            call.hass,
            call,
            endpoint_id=phone.endpoint_id,
            endpoint=phone.transport_data,
            allow_terminated=operation in {PhoneOperation.HANGUP, PhoneOperation.DECLINE},
        )
        if command.already_terminated:
            return PhoneActionResult(
                operation=operation, phone=phone, call_id=command.call_id, state="idle"
            )
        if operation is PhoneOperation.ANSWER:
            await async_answer_browser_call(call.hass, call, command)
        elif operation is PhoneOperation.DECLINE:
            await async_decline_browser_call(call.hass, call, command)
        else:
            await async_hangup_browser_call(call.hass, command)
        return PhoneActionResult(
            operation=operation,
            phone=phone,
            call_id=command.call_id or request.call_id,
        )


class SipAccountPhoneAdapter:
    """Control PBX dialogs and call a registered phone as the origin of a new call."""

    async def originate(self, phone, request, *, call):
        from ..runtime.entry import require_runtime_data

        callback = require_runtime_data(call.hass).phone_callback
        if callback is None:
            raise ServiceValidationError("Phone routing is unavailable")
        return await callback(call, phone, request)

    async def forward(self, phone, *, call, selection=None):
        await _forward_native_phone(phone, call, selection=selection)

    async def control(self, phone, operation, request, *, call):
        from ...pbx.dial.dial_attempt import DialAttempt
        from ..runtime.entry import call_runtime_artifacts as call_registry
        from ...pbx.call.termination import TerminationInitiator
        from ..sip.endpoint_termination import EndpointTerminationHandler
        from ..runtime.entry import endpoint_directory

        registry = call_registry(call.hass)
        endpoint = endpoint_directory(call.hass).get(phone.endpoint_id)
        call_id = request.call_id or str(getattr(endpoint, "active_call_id", "") or "")
        expected = call.data.get("expected_generation")
        if call_id and registry.is_terminated_for_endpoint(call_id, phone.endpoint_id):
            if expected is not None and not registry.is_terminated(call_id, generation=int(expected)):
                raise ServiceValidationError("The selected call has ended or changed generation")
            return PhoneActionResult(operation=operation, phone=phone, call_id=call_id, state="idle")
        session = registry.control_session(call_id) if call_id else None
        if session is None or not session.live:
            raise ServiceValidationError("Select an active PBX call belonging to this phone")
        if expected is not None and session.generation != int(expected):
            raise ServiceValidationError("The selected call has ended or changed generation")
        token = session.token
        fork = session.artifacts.dial_attempt
        expected_dial = call.data.get("dial_id")
        if expected_dial and (
            fork is None or fork.operation.operation_id != expected_dial
        ):
            raise ServiceValidationError("The Dial attempt changed before the command")
        attempts = ([attempt for attempt in fork.attempts if attempt.endpoint_id == phone.endpoint_id]
            if isinstance(fork, DialAttempt) and fork.session is session and fork.accepting else [])
        if phone.endpoint_id not in session.endpoint_claims:
            if attempts and not any(leg.endpoint_id == phone.endpoint_id and not leg.closed for leg in session.legs.values()):
                return PhoneActionResult(operation=operation, phone=phone, call_id=session.call_id, state="idle")
            raise ServiceValidationError("The selected call belongs to another phone endpoint")
        source = session.endpoint_claims[phone.endpoint_id] == "source"
        legs = [leg for leg in session.legs.values() if leg.endpoint_id == phone.endpoint_id and not leg.closed]
        connected = any(leg.phase in {LegPhase.ANSWERED, LegPhase.HELD}
            or leg.driver is not None and leg.driver.answered for leg in legs)
        candidates = [leg for leg in legs if any(attempt.capture_participant(session) is leg for attempt in attempts)]
        reason = request.reason or ("local_hangup" if operation is PhoneOperation.HANGUP else "declined")
        if operation is PhoneOperation.DECLINE:
            status = int(call.data.get("status") or 603)
            reason = str(call.data.get("decline_reason") or "").strip() or {
                486: "busy", 487: "cancelled", 603: "declined",
            }.get(status, reason)
        if not source and not connected and candidates:
            if len(candidates) != 1:
                raise ServiceValidationError("Select an unambiguous SIP leg")
            claim = registry.endpoint_claim_receipt(session.call_id, phone.endpoint_id)
            await registry.close_leg(session.call_id, candidates[0], reason=reason)
            if (registry.get_session(session.call_id, generation=token.generation) is session
                    and session.live and session.artifacts.dial_attempt is fork
                    and fork.operation.current
                    and claim is not None
                    and not any(leg.endpoint_id == phone.endpoint_id and not leg.closed
                                for leg in session.legs.values())):
                claim.release_if_current()
        else:
            intent = command_termination(reason, initiator=TerminationInitiator.LOCAL_USER)
            prepared = None
            if operation is PhoneOperation.DECLINE and not session.answer_committed:
                prepared = prepare_sip_termination(call.hass, session, intent,
                    response=SipTerminalResponse(status))
            await EndpointTerminationHandler(call.hass).terminate(session.call_id, intent, preparation=prepared)
        return PhoneActionResult(operation=operation, phone=phone, call_id=session.call_id, state="idle")

class EspHomePhoneAdapter:
    """Control a physical ESPHome phone through native API actions."""

    async def forward(self, phone, *, call, selection=None):
        await _forward_native_phone(phone, call, selection=selection)

    async def originate(
        self,
        phone: PhoneHandle,
        request: OriginateRequest,
        *,
        call: ServiceCall,
    ) -> PhoneActionResult:
        from ..device.esphome_origination import originate_phone_call

        await originate_phone_call(call, phone, request.destination)
        return PhoneActionResult(operation=PhoneOperation.ORIGINATE, phone=phone,
                                 destination=request.destination)

    async def control(
        self,
        phone: PhoneHandle,
        operation: PhoneOperation,
        request: CallControlRequest,
        *,
        call: ServiceCall,
    ) -> PhoneActionResult:
        device = phone.transport_data
        if operation is PhoneOperation.HANGUP and request.call_id:
            from ..runtime.entry import call_runtime_artifacts as call_registry
            from ...pbx.call.termination import TerminationInitiator
            from ..sip.endpoint_termination import EndpointTerminationHandler

            registry = call_registry(call.hass)
            if registry.absorbed_into_call_id(request.call_id):
                raise ServiceValidationError("The consultation was absorbed into another call")
            session = registry.control_session(request.call_id)
            if session is not None and session.live:
                await EndpointTerminationHandler(call.hass).terminate(
                    session.call_id,
                    command_termination(request.reason or "local_hangup",
                        initiator=TerminationInitiator.LOCAL_USER),
                )
                return PhoneActionResult(
                    operation=operation,
                    phone=phone,
                    call_id=session.call_id,
                )
        action = {
            PhoneOperation.ANSWER: "answer_call",
            PhoneOperation.DECLINE: "decline_call",
            PhoneOperation.HANGUP: "hangup_call",
        }[operation]
        data = {"reason": request.reason} if operation is PhoneOperation.DECLINE else {}
        if not has_action(call.hass, device, action):
            raise _unsupported(phone, operation)
        await async_call_action(
            call.hass,
            device,
            action,
            data,
            context=request.context,
        )
        return PhoneActionResult(
            operation=operation,
            phone=phone,
            call_id=request.call_id,
        )


async def _forward_native_phone(phone, call, *, selection=None):
    from ..runtime.entry import endpoint_directory
    from .browser_forward import async_forward_phone_call
    endpoint = endpoint_directory(call.hass).get(phone.endpoint_id)
    if endpoint is None:
        raise ServiceValidationError("The selected phone is no longer available")
    await async_forward_phone_call(call, phone.endpoint_id, endpoint, selection=selection)


def _unsupported(
    phone: PhoneHandle,
    operation: PhoneOperation,
) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="phone_operation_not_supported",
        translation_placeholders={
            "phone": phone.name,
            "operation": operation.value,
        },
    )


class PhoneAdapterRegistry(PhoneDispatcher):
    """Resolve one local phone and dispatch through its transport adapter."""

    def __init__(
        self,
        hass: HomeAssistant,
        endpoints: EndpointRegistry,
        *,
        preferred_phone_device_id: str = "",
    ) -> None:
        self._hass = hass
        self._endpoints = endpoints
        self._preferred_phone_device_id = str(
            preferred_phone_device_id or ""
        ).strip()
        self._adapters: dict[EndpointKind, PhoneAdapter] = {
            EndpointKind.BROWSER: BrowserPhoneAdapter(),
            EndpointKind.ESPHOME: EspHomePhoneAdapter(),
            EndpointKind.SIP_ACCOUNT: SipAccountPhoneAdapter(),
        }

    async def originate(
        self,
        call: ServiceCall,
        request: OriginateRequest,
    ) -> PhoneActionResult:
        """Resolve, authorize and originate from exactly one local phone."""

        if not request.destination:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="destination_required",
            )
        phone = await self.resolve_source(call, PhoneOperation.ORIGINATE)
        if request.configured_number is not None:
            from ..runtime.entry import require_runtime_data
            from ..sip.trunk_access import call_external_call_denied
            from ..sip.trunk_selection import select_call_trunk

            number = request.configured_number.require_destination(request.destination).destination
            if (not request.source_endpoint_id or phone.endpoint_id != request.source_endpoint_id
                    or phone.kind not in {EndpointKind.ESPHOME, EndpointKind.SIP_ACCOUNT}
                    or call_external_call_denied(require_runtime_data(call.hass), "", phone.endpoint_id, number=number)):
                raise ServiceValidationError("This phone cannot call the selected contact number")
            line = select_call_trunk(call.hass, endpoint_id=phone.endpoint_id)
            if not line.available or not line.identity:
                raise line.unavailable_error()
            call = ServiceCall(call.hass, call.domain, call.service, {**call.data, "trunk_id": line.identity},
                               context=call.context, return_response=call.return_response)

        async def execute() -> PhoneActionResult:
            return await self._adapters[phone.kind].originate(phone, request, call=call)

        if call.data.get("request_id"):
            from ..web.browser_command_boundary import execute_document_request
            from ..runtime.entry import require_runtime_data

            runtime = require_runtime_data(call.hass)
            result = await execute_document_request(call, phone.endpoint_id,
                runtime.browser_commands, execute)
            if not isinstance(result, PhoneActionResult):
                raise RuntimeError("The document request returned an unrelated command receipt")
            return result
        return await execute()

    async def control(
        self,
        call: ServiceCall,
        operation: PhoneOperation,
        request: CallControlRequest,
    ) -> PhoneActionResult:
        """Dispatch answer, decline or hangup through the selected phone."""

        phone = await self.resolve_source(call, operation)
        return await self._adapters[phone.kind].control(
            phone,
            operation,
            request,
            call=call,
        )

    async def forward(self, call: ServiceCall, *, phone: PhoneHandle | None = None, selection=None) -> None:
        """Use the selected phone adapter only to translate its owned command."""
        phone = phone or await self.resolve_source(call)
        await self._adapters[phone.kind].forward(phone, call=call, selection=selection)

    async def resolve_source(
        self,
        call: ServiceCall,
        operation: PhoneOperation | None = None,
    ) -> PhoneHandle:
        """Resolve and authorize one local phone through the common boundary."""

        phone = await self._resolve_source(call, operation)
        if operation is not None and not phone.supports(operation):
            raise _unsupported(phone, operation)
        if phone.kind is EndpointKind.ESPHOME:
            device = phone.transport_data
            entities = device.get("entities") or {}
            role = (
                "call"
                if operation in {None, PhoneOperation.ORIGINATE, PhoneOperation.ANSWER}
                else "decline"
            )
            entity_id = str(entities.get(role) or "").strip()
            await async_require_phone_service_control(
                call.hass,
                call,
                device=device,
                action_entity_ids=(entity_id,) if entity_id else (),
            )
        else:
            await async_require_phone_service_control(
                call.hass,
                call,
                endpoint=phone.transport_data,
            )
        return phone

    def set_preferred_phone_device_id(self, device_id: str) -> None:
        """Update the derived default without persisting another account list."""
        self._preferred_phone_device_id = str(device_id or "")

    async def _resolve_source(self, call: ServiceCall, operation=None) -> PhoneHandle:
        selector = str(call.data.get("device_id") or "").strip()
        if not selector:
            from ..runtime.entry import preferred_browser_phone, runtime_data, select_preferred_phone
            if runtime_data(self._hass) is not None:
                preferred = preferred_browser_phone(self._hass)
            else:
                # A standalone legacy browser is itself a configured HA
                # receiver. Ordinary SIP accounts require a binding declaration.
                bound = {item.endpoint_id for item in self._endpoints.endpoints if item.kind is EndpointKind.BROWSER}
                preferred = select_preferred_phone(self._endpoints, self._preferred_phone_device_id,
                                                   ha_bound_endpoint_ids=bound)
            selector = preferred.ha_device_id if preferred is not None else ""
        if not selector:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="phone_selection_required",
            )
        endpoint = resolve_service_phone(self._endpoints, selector, hass=self._hass)
        if endpoint is not None:
            if endpoint.kind is EndpointKind.SIP_ACCOUNT:
                from ..runtime.entry import runtime_data
                from ..presentation.browser_phone_projection import _account_browser_media
                runtime = runtime_data(self._hass)
                call_id = str(call.data.get("call_id") or endpoint.active_call_id or "")
                media = bool(runtime is not None and runtime.sip is not None
                    and _account_browser_media(runtime, runtime.sip, endpoint.endpoint_id, call_id))
                hardware_control = bool(
                    operation is not None and selector == endpoint.device_id
                    and endpoint.account_device_id and endpoint.device_id
                    and endpoint.device_id != endpoint.account_device_id
                    and not call.data.get("media_client_id") and not media
                )
                if not hardware_control:
                    if operation is PhoneOperation.ORIGINATE and not call.data.get("media_client_id"):
                        return self._endpoint_handle(endpoint, SIP_CONTROL_OPERATIONS)
                    if operation in {PhoneOperation.ORIGINATE, PhoneOperation.ANSWER} or media:
                        return self._endpoint_handle(ha_client_endpoint(endpoint), ALL_PHONE_OPERATIONS)
                    return self._endpoint_handle(endpoint, SIP_CONTROL_OPERATIONS)
            if endpoint.kind.is_legacy_browser:
                capabilities = ALL_PHONE_OPERATIONS
                return self._endpoint_handle(endpoint, capabilities)
            selector = endpoint.device_id or selector

        for entry in self._hass.config_entries.async_entries(DOMAIN):
            runtime = getattr(entry, "runtime_data", None)
            if getattr(runtime, "endpoints", None) is not self._endpoints:
                continue
            from ..configuration.physical_phone import physical_phone_for_device, physical_line_endpoint
            physical = physical_phone_for_device(self._hass, entry, selector)
            if physical is not None:
                try:
                    endpoint = physical_line_endpoint(runtime, physical,
                        line_id=str(call.data.get("line_id") or ""), call_id=str(call.data.get("call_id") or ""))
                except ValueError as error:
                    raise ServiceValidationError("Select an unambiguous SIP line using line_id or call_id") from error
                if endpoint.kind is not EndpointKind.SIP_ACCOUNT:
                    raise ServiceValidationError("Physical phone lines must bind configured SIP accounts")
                return self._endpoint_handle(endpoint, SIP_CONTROL_OPERATIONS)

        device = await async_resolve_source_device(
            self._hass,
            call,
            selector=selector,
        )
        if device is not None:
            live_endpoint = self._endpoints.by_device_id(
                str(device.get("device_id") or "")
            )
            capabilities = set()
            if has_action(self._hass, device, "start_call_on_line"):
                capabilities.add(PhoneOperation.ORIGINATE)
            if has_action(self._hass, device, "answer_call"):
                capabilities.add(PhoneOperation.ANSWER)
            if has_action(self._hass, device, "decline_call"):
                capabilities.add(PhoneOperation.DECLINE)
            if has_action(self._hass, device, "hangup_call"):
                capabilities.add(PhoneOperation.HANGUP)
            if (operation is PhoneOperation.ORIGINATE and operation not in capabilities
                    and live_endpoint is not None and live_endpoint.kind is EndpointKind.SIP_ACCOUNT):
                return self._endpoint_handle(live_endpoint, SIP_CONTROL_OPERATIONS, physical_fallback=True)
            return PhoneHandle(
                endpoint_id=str(
                    getattr(live_endpoint, "endpoint_id", "")
                    or device.get("endpoint_id")
                    or device.get("endpoint_username") or device.get("sip_uri_user") or ""
                ),
                device_id=str(device.get("device_id") or ""),
                name=str(device.get("name") or "ESPHome phone"),
                kind=EndpointKind.ESPHOME,
                capabilities=frozenset(capabilities),
                transport_data=device,
            )

        if (operation is PhoneOperation.ORIGINATE and endpoint is not None
                and endpoint.kind is EndpointKind.SIP_ACCOUNT):
            return self._endpoint_handle(endpoint, SIP_CONTROL_OPERATIONS)
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_phone_device",
        )

    @staticmethod
    def _endpoint_handle(
        endpoint: PhoneEndpoint | None,
        capabilities: frozenset[PhoneOperation],
        *, physical_fallback: bool = False,
    ) -> PhoneHandle:
        return PhoneHandle(
            endpoint_id=str(getattr(endpoint, "endpoint_id", "") or ""),
            device_id=str(getattr(endpoint, "ha_device_id", getattr(endpoint, "device_id", "")) or ""),
            name=str(getattr(endpoint, "name", "") or "Home Assistant"),
            kind=getattr(endpoint, "kind", EndpointKind.BROWSER),
            capabilities=capabilities,
            transport_data=endpoint, physical_fallback=physical_fallback,
        )
