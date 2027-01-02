# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authenticated WebSocket transport for shared VoIP phone state."""

from __future__ import annotations

from ...drivers.ws.participants import find_document_participant


import logging
from copy import deepcopy
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
)

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import (
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import ServiceValidationError, Unauthorized

from .authorization import (
    media_controller_status,
    require_websocket_endpoint_read,
    require_websocket_endpoint_control,
    require_websocket_read,
    require_websocket_authenticated,
    websocket_can_control_endpoint,
)
from ...pbx.account.browser_documents import DOCUMENT_LEASE_SECONDS, DOCUMENT_RENEW_SECONDS
from ..configuration.const import DOMAIN
from ..runtime.entry import call_runtime_artifacts as call_registry
from ..runtime.entry import (
    require_runtime_data,
    runtime_data,
)
from .websocket_owner import media_websocket_owner_status
from ..configuration.const import (
    CALL_EVENT as CALL_EVENT,
    ACCOUNT_STATE_EVENT as ACCOUNT_STATE_EVENT,
    SIP_CALL_STATE_EVENT as SIP_CALL_STATE_EVENT,
    SIP_DTMF_EVENT as SIP_DTMF_EVENT,
    SIP_INCOMING_CALL_EVENT as SIP_INCOMING_CALL_EVENT,
    SIP_ROUTE_REQUEST_EVENT as SIP_ROUTE_REQUEST_EVENT,
)
from ..directory.phone_selectors import browser_endpoint, browser_endpoint_id
from ..runtime.entry import endpoint_directory
from .phone_views import available_phone_views, phone_views


if TYPE_CHECKING:
    from homeassistant.core import Event

_LOGGER = logging.getLogger(__name__)

WS_TYPE_LIST = f"{DOMAIN}/list_devices"

WS_TYPE_RESOLVE_DEVICE = f"{DOMAIN}/resolve_device"

WS_TYPE_ACCOUNT_STATE = f"{DOMAIN}/account_state"

WS_TYPE_SUBSCRIBE_CALL_EVENTS = f"{DOMAIN}/subscribe_call_events"

WS_TYPE_SUBSCRIBE_ACCOUNT_STATE = f"{DOMAIN}/subscribe_account_state"

WS_TYPE_SUBSCRIBE_PHONE_STATES = f"{DOMAIN}/subscribe_phone_states"
WS_TYPE_BROWSER_TERMINAL = f"{DOMAIN}/subscribe_browser_terminal"
WS_TYPE_RENEW_BROWSER_TERMINAL = f"{DOMAIN}/renew_browser_terminal"


def _request_runtime(hass, connection, msg):
    runtime = runtime_data(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "VoIP Stack is starting. Retry when ready.")
    return runtime


def _request_views(hass, connection, msg, *, monitor=False):
    """Report a transient startup race before acknowledging a subscription."""
    views = available_phone_views(hass)
    if views is not None:
        if not monitor:
            return views
        runtime = runtime_data(hass)
        if runtime is not None and runtime.sip is not None and runtime.sip.active:
            return views
    connection.send_error(msg["id"], "not_ready", "VoIP Stack is starting. Retry when ready.")
    return None


def async_register_websocket_api(hass: HomeAssistant) -> None:
    from .phonebook_search import websocket_for_account, websocket_search, websocket_set_quick, websocket_watch_quick
    websocket_api.async_register_command(hass, websocket_set_quick)
    websocket_api.async_register_command(hass, websocket_watch_quick)
    websocket_api.async_register_command(hass, websocket_for_account)
    websocket_api.async_register_command(hass, websocket_search)
    from .route_choices import websocket_route_choices
    websocket_api.async_register_command(hass, websocket_route_choices)
    from .outgoing_lines import websocket_outgoing_lines
    websocket_api.async_register_command(hass, websocket_outgoing_lines)
    websocket_api.async_register_command(hass, websocket_browser_terminal)
    websocket_api.async_register_command(hass, websocket_renew_browser_terminal)
    websocket_api.async_register_command(hass, websocket_subscribe_phone_states)
    websocket_api.async_register_command(hass, websocket_subscribe_call_events)
    websocket_api.async_register_command(hass, websocket_subscribe_account_state)
    websocket_api.async_register_command(hass, websocket_account_state)
    websocket_api.async_register_command(hass, websocket_list_devices)
    websocket_api.async_register_command(hass, websocket_resolve_device)
    websocket_api.async_register_command(hass, websocket_ha_popup_binding)
    websocket_api.async_register_command(hass, websocket_set_ha_popup_binding)


@websocket_api.websocket_command({
    vol.Required("type"): WS_TYPE_BROWSER_TERMINAL,
    vol.Required("document_id"): vol.Match(r"^[A-Za-z0-9][A-Za-z0-9._~-]{15,127}$"),
    vol.Required("connection_epoch"): vol.All(vol.Coerce(int), vol.Range(min=0)),
    vol.Optional("endpoint_id", default=""): str,
    vol.Optional("device_id", default=""): str,
})
@callback
def websocket_browser_terminal(hass, connection, msg):
    """Publish an authenticated document contact without granting read/control."""
    require_websocket_authenticated(connection)
    runtime = _request_runtime(hass, connection, msg)
    if runtime is None:
        return
    try:
        endpoint_id = browser_endpoint_id(hass, endpoint_id=msg.get("endpoint_id"),
                                                device_id=msg.get("device_id"))
        endpoint = browser_endpoint(hass, endpoint_id)
        if endpoint is None or not endpoint.supports_ha_client:
            raise ValueError("Unknown browser account")
        documents = runtime.browser_documents
        handle = documents.subscribe(endpoint_id, msg["document_id"], connection,
                                     str(connection.user.id), connection_epoch=msg["connection_epoch"])
        contact = handle.contact
    except ValueError as error:
        connection.send_error(msg["id"], "unknown_endpoint", str(error))
        return

    # Capturing the record is essential: a disconnect from an old socket must
    # never remove the replacement that uses the same account/document pair.
    connection.subscriptions[msg["id"]] = lambda: documents.unsubscribe(handle)
    try:
        connection.send_result(msg["id"])
        connection.send_event(msg["id"], {
            "endpoint_id": endpoint_id, "document_id": contact.document_id,
            "lease_seconds": DOCUMENT_LEASE_SECONDS, "renew_after": DOCUMENT_RENEW_SECONDS,
        })
    except BaseException:
        documents.unsubscribe(handle)
        raise


@websocket_api.websocket_command({
    vol.Required("type"): WS_TYPE_RENEW_BROWSER_TERMINAL,
    vol.Required("document_id"): vol.Match(r"^[A-Za-z0-9][A-Za-z0-9._~-]{15,127}$"),
    vol.Required("connection_epoch"): vol.All(vol.Coerce(int), vol.Range(min=0)),
})
@callback
def websocket_renew_browser_terminal(hass, connection, msg):
    """One renewal for all accounts associated with this HA document."""
    require_websocket_authenticated(connection)
    runtime = _request_runtime(hass, connection, msg)
    if runtime is None:
        return
    accounts = runtime.browser_documents.renew(
        msg["document_id"], connection, str(connection.user.id), connection_epoch=msg["connection_epoch"])
    connection.send_result(msg["id"], {"endpoint_ids": accounts, "renew_after": DOCUMENT_RENEW_SECONDS})


@websocket_api.websocket_command({vol.Required("type"): WS_TYPE_SUBSCRIBE_PHONE_STATES})
@callback
def websocket_subscribe_phone_states(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: Dict[str, Any],
) -> None:
    """Observe readable phones without publishing browser availability."""
    from .phone_monitor import PhoneStateSubscription

    require_websocket_authenticated(connection)
    if _request_views(hass, connection, msg, monitor=True) is not None:
        PhoneStateSubscription(hass, connection, msg["id"]).start()


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_TYPE_SUBSCRIBE_CALL_EVENTS,
        vol.Optional("include_activity", default=False): bool,
        vol.Optional("include_runtime_ready", default=False): bool,
        vol.Optional("endpoint_id", default=""): str,
        vol.Optional("device_id", default=""): str,
    }
)
@callback
def websocket_subscribe_call_events(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: Dict[str, Any],
) -> None:
    def user_active():
        user = connection.user
        return bool(user is not None and getattr(user, "id", "") and getattr(user, "is_active", True))

    def readable_calls():
        if not user_active():
            return False
        try:
            if requested_endpoint and selected_endpoint is not None:
                require_websocket_endpoint_read(hass, connection, selected_endpoint)
            else:
                require_websocket_read(hass, connection)
        except Unauthorized:
            return False
        return True

    # Readiness has no phone/call payload. Endpoint-only readers may use this
    # same transport without gaining global call or activity permissions.
    if not (msg.get("endpoint_id") or msg.get("device_id") or msg.get("include_runtime_ready", False)):
        require_websocket_read(hass, connection)
    elif not user_active():
        raise Unauthorized(user_id=getattr(connection.user, "id", None))
    msg_id = msg["id"]
    if (msg.get("endpoint_id") or msg.get("device_id")) and _request_runtime(hass, connection, msg) is None:
        return
    requested_endpoint = str(msg.get("endpoint_id") or "").strip()
    if not requested_endpoint and msg.get("device_id"):
        try:
            requested_endpoint = browser_endpoint_id(
                hass, device_id=msg.get("device_id")
            )
        except ValueError as err:
            connection.send_error(msg_id, "unknown_endpoint", str(err))
            return
    elif requested_endpoint:
        try:
            requested_endpoint = browser_endpoint_id(
                hass, endpoint_id=requested_endpoint
            )
        except ValueError as err:
            connection.send_error(msg_id, "unknown_endpoint", str(err))
            return
    selected_endpoint = browser_endpoint(hass, requested_endpoint) if requested_endpoint else None
    if selected_endpoint is not None:
        require_websocket_endpoint_read(hass, connection, selected_endpoint)

    @callback
    def forward_call_event(event) -> None:
        if not readable_calls():
            return
        event_endpoint = str(event.data.get("account_username") or event.data.get("endpoint_id") or "").strip()
        if requested_endpoint:
            if event_endpoint and event_endpoint != requested_endpoint:
                return
            if not event_endpoint:
                return
        data = dict(event.data)
        for prefix in ("", "source_", "dest_", "target_", "peer_"):
            if data.get(prefix + "account_username"):
                data[prefix + "endpoint_id"] = data[prefix + "account_username"]
        connection.send_event(msg_id, {"event_type": CALL_EVENT, "data": data})


    @callback
    def forward_activity(activity):
        try:
            require_websocket_read(hass, connection)
        except Unauthorized:
            return
        if user_active():
            connection.send_event(msg_id, {"event_type": f"{DOMAIN}.activity", "data": activity})

    listeners = []
    activity_unsubscribe = None

    @callback
    def attach_activity():
        nonlocal activity_unsubscribe
        if activity_unsubscribe is not None:
            activity_unsubscribe()
            activity_unsubscribe = None
        runtime = runtime_data(hass)
        if (not msg.get("include_activity", False) or not readable_calls()
                or runtime is None or runtime.sip is None or not runtime.sip.active):
            return
        views = available_phone_views(hass)
        if views is None:
            return
        observer = views.observe()
        activity_unsubscribe = observer.subscribe(forward_activity, kind="activity")
        return observer

    @callback
    def forward_runtime_ready(_event):
        if not user_active():
            return
        connection.send_event(msg_id, {"event_type": f"{DOMAIN}.runtime_ready", "data": {}})
        if (observer := attach_activity()) is not None:
            forward_activity(observer.activity)

    @callback
    def unsubscribe():
        if activity_unsubscribe is not None:
            activity_unsubscribe()
        for listener in listeners:
            listener()

    if msg.get("include_activity") and readable_calls() and _request_views(hass, connection, msg) is None:
        return
    try:
        observer = attach_activity()
        listeners.append(hass.bus.async_listen(CALL_EVENT, forward_call_event))
        if msg.get("include_runtime_ready", False):
            listeners.append(hass.bus.async_listen(f"{DOMAIN}.runtime_ready", forward_runtime_ready))
        connection.subscriptions[msg_id] = unsubscribe
        connection.send_result(msg_id)
        if observer is not None:
            forward_activity(observer.activity)
    except Exception:
        connection.subscriptions.pop(msg_id, None)
        unsubscribe()
        raise


def _client_phone_state(hass, connection, endpoint_id, *, media_client_id=""):
    """Re-read the account owner at the authorized client boundary.

    Queued event payloads may predate an ownership or permission change. Never
    forward their diagnostics, even when the producer already built a snapshot.
    An event is an invalidation signal; its envelope cannot replace the current
    occurrence or its committed ordering, even after the Call has retired.
    """
    payload = phone_views(hass).account_state(endpoint_id)
    payload["can_control"] = websocket_can_control_endpoint(
        hass, connection, browser_endpoint(hass, endpoint_id))
    if media_client_id:
        _project_document_media(hass, connection, payload, endpoint_id, media_client_id)
    return payload


def _project_document_media(hass, connection, state, endpoint_id, media_client_id):
    """Project this document's offer/grant, leaving account presence untouched."""
    from ...drivers.ws.browser_media_descriptor import (
        browser_document_descriptors, browser_media_descriptor, browser_media_prepared,
    )
    from ...pbx.call.phases import LegPhase

    registry = call_registry(hass)
    call_id = str(state.get("call_id") or "")
    session = registry.get_session(registry.resolve_session_id(call_id))
    descriptor = browser_media_descriptor(registry, call_id, endpoint_id,
        document_id=media_client_id)
    leg_id = str((descriptor or {}).get("leg_id") or "")
    participant = (find_document_participant(session, endpoint_id,
        media_client_id=media_client_id, leg_id=leg_id) if session is not None else None)
    dial = session.artifacts.dial_attempt if session is not None else None
    offer = (dial.offers.pending.get(f"browser:{endpoint_id}:{media_client_id}")
        if dial is not None else None)
    # Account aggregates may already show another accepted paging output. The
    # remaining document still sees its own admitted offer, with the same Call.
    if offer is not None and not offer.closed and dial.accepting:
        preparing = descriptor is not None and participant is not None
        state.update(state="connecting" if preparing else "ringing",
            sip_state="connecting" if preparing else "ringing", direction="incoming",
            can_answer=bool(state.get("can_control") and offer.choice is None))
    elif descriptor is not None and descriptor.get("document_scoped") and participant is not None:
        if participant.phase in {LegPhase.ANSWERED, LegPhase.HELD}:
            state.update(state="held" if participant.phase is LegPhase.HELD else "in_call",
                sip_state="held" if participant.phase is LegPhase.HELD else "in_call", can_answer=False)
    if descriptor is None and browser_document_descriptors(registry, call_id, endpoint_id):
        state["can_attach_media"] = False
    state["media_prepared"] = browser_media_prepared(registry, call_id, endpoint_id,
        document_id=media_client_id)
    if descriptor is not None and descriptor.get("document_scoped"):
        state["can_attach_media"] = participant is not None
        state["audio_direction"] = descriptor.get("audio_direction", "sendrecv")
    # A retained participant/grant identifies the resource but cannot override
    # current HA permissions. Denying media leaves the Call and live contact
    # intact, so restoring CONTROL can reuse their exact existing identities.
    state["can_attach_media"] = bool(state["can_attach_media"] and state["can_control"])
    owner_status = media_websocket_owner_status(require_runtime_data(hass).media,
        registry, call_id, endpoint_id, media_client_id)
    controller_status = media_controller_status(registry, call_id, endpoint_id,
        str(getattr(connection.user, "id", "") or ""),
        leg_id=leg_id if descriptor is not None and (
            descriptor.get("document_scoped") or descriptor.get("leg_grant")) else "")
    state["media_owner"] = ("other" if not state["can_attach_media"]
        or controller_status == "other" else owner_status)
    state["owns_media"] = bool(state["can_attach_media"] and state["media_owner"] == "self")
    if not state["owns_media"] or participant is None:
        state.update(can_hold=False, can_resume=False)
    from ...drivers.ws.frame_ports import document_video_port
    port = document_video_port(participant) if participant is not None else None
    state["send_video"] = bool(state["owns_media"] and port is not None and port.document_can_send)


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_TYPE_SUBSCRIBE_ACCOUNT_STATE,
        vol.Optional("endpoint_id", default=""): str,
        vol.Optional("device_id", default=""): str,
        vol.Optional("media_client_id", default=""): vol.Any(
            "", vol.Match(r"^[A-Za-z0-9][A-Za-z0-9._~-]{15,127}$")),
    }
)
@callback
def websocket_subscribe_account_state(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: Dict[str, Any],
) -> None:
    """Stream authoritative Browser phone snapshots."""
    require_websocket_authenticated(connection)
    if _request_views(hass, connection, msg) is None:
        return
    msg_id = msg["id"]
    try:
        requested_endpoint = browser_endpoint_id(
            hass,
            endpoint_id=msg.get("endpoint_id"),
            device_id=msg.get("device_id"),
        )
    except ValueError as err:
        connection.send_error(msg_id, "unknown_endpoint", str(err))
        return
    selected_endpoint = browser_endpoint(hass, requested_endpoint)
    if selected_endpoint is not None:
        require_websocket_endpoint_read(hass, connection, selected_endpoint)
    from .phone_monitor import PhoneSubscriptionAccess
    from homeassistant.exceptions import ServiceValidationError

    access = PhoneSubscriptionAccess(hass, connection)
    unsubscribers = []
    released = False
    last_state = None

    @callback
    def unsubscribe() -> None:
        nonlocal released
        if released:
            return
        released = True
        for detach in unsubscribers:
            detach()
        unsubscribers.clear()

    @callback
    def close(reason):
        if released:
            return
        try:
            connection.send_event(msg_id, {
                "kind": "closed", "reason": reason,
                "endpoint_id": requested_endpoint,
                "device_id": getattr(selected_endpoint, "ha_device_id", ""),
            })
        finally:
            unsubscribe()

    def readable():
        if released:
            return False
        # Preserve both gates used when opening this account stream. The
        # passive multi-phone monitor intentionally needs only per-phone read.
        try:
            require_websocket_read(hass, connection)
        except Unauthorized:
            close("permissions_revoked")
            return False
        endpoint = browser_endpoint(hass, requested_endpoint)
        if selected_endpoint is None and endpoint is None and access.active:
            return True  # Older singleton uses the integration boundary.
        if access.readable(endpoint):
            return True
        close("permissions_revoked")
        return False

    @callback
    def emit(*, refresh=True):
        nonlocal last_state
        if not readable() or not refresh:
            return
        payload = _client_phone_state(hass, connection, requested_endpoint,
            media_client_id=str(msg.get("media_client_id") or ""))
        # The client advances its timer from connected_at. Sampling the elapsed
        # duration for this response does not change the call or its controls.
        state = {key: value for key, value in payload.items() if key != "connected_elapsed"}
        if state != last_state:
            connection.send_event(msg_id, payload)
            last_state = deepcopy(state)

    @callback
    def forward_state(event: Event) -> None:
        if str(event.data.get("account_username") or event.data.get("endpoint_id") or "").strip() == requested_endpoint:
            emit()

    @callback
    def forward_access(update):
        if released:
            return
        terminal = access.terminal_reason(update)
        if terminal:
            close(terminal)
        else:
            # Even an unrelated projection must recheck access. Read the
            # account once only when the change affects this subscription.
            emit(refresh=update.access_event is not None or (
                requested_endpoint in update.call_endpoints
                and requested_endpoint not in update.phones
                and requested_endpoint not in update.removed
            ))

    @callback
    def forward_projection(change, _context=None):
        if change.get("endpoint_id") == requested_endpoint:
            emit()

    try:
        try:
            observer = phone_views(hass).observe()
            unsubscribers.append(observer.subscribe(forward_projection))
            unsubscribers.append(observer.subscribe(forward_access, kind="projection"))
        except ServiceValidationError:
            pass
        unsubscribers.append(hass.bus.async_listen(ACCOUNT_STATE_EVENT, forward_state))
        connection.subscriptions[msg_id] = unsubscribe
        connection.send_result(msg_id)
        emit()
    except Exception:
        connection.subscriptions.pop(msg_id, None)
        unsubscribe()
        raise


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_TYPE_ACCOUNT_STATE,
        vol.Optional("endpoint_id", default=""): str,
        vol.Optional("device_id", default=""): str,
        vol.Optional("media_client_id", default=""): vol.Any(
            "",
            vol.Match(r"^[A-Za-z0-9][A-Za-z0-9._~-]{15,127}$"),
        ),
    }
)
@websocket_api.async_response
async def websocket_account_state(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: Dict[str, Any],
) -> None:
    require_websocket_authenticated(connection)
    if _request_views(hass, connection, msg) is None:
        return
    try:
        endpoint_id = browser_endpoint_id(
            hass,
            endpoint_id=msg.get("endpoint_id"),
            device_id=msg.get("device_id"),
        )
    except ValueError as err:
        connection.send_error(msg["id"], "unknown_endpoint", str(err))
        return
    selected_endpoint = browser_endpoint(hass, endpoint_id)
    if selected_endpoint is not None:
        require_websocket_endpoint_read(hass, connection, selected_endpoint)
    state = _client_phone_state(hass, connection, endpoint_id,
        media_client_id=str(msg.get("media_client_id") or ""))
    connection.send_result(msg["id"], state)


@websocket_api.websocket_command({vol.Required("type"): WS_TYPE_LIST})
@websocket_api.async_response
async def websocket_list_devices(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: Dict[str, Any],
) -> None:
    from ...frontend import async_frontend_build
    from ..runtime.entity_identity import shared_entity_ids

    require_websocket_authenticated(connection)
    views = _request_views(hass, connection, msg)
    if views is None:
        return
    devices = []
    native_devices = await views.physical_devices()
    if available_phone_views(hass) is not views:
        connection.send_error(msg["id"], "not_ready", "VoIP Stack restarted. Retry when ready.")
        return
    physical_devices = []
    for device in native_devices:
        native_endpoint = _native_device_endpoint(device)
        if native_endpoint is None:
            continue
        try:
            require_websocket_endpoint_read(hass, connection, native_endpoint)
        except Unauthorized:
            continue
        physical_devices.append({**device, "can_control": websocket_can_control_endpoint(
            hass, connection, native_endpoint)})
    for device in [*views.account_devices(), *native_devices]:
        endpoint = endpoint_directory(hass).get(device.get("endpoint_id"))
        if device.get('managed') and endpoint is not None and endpoint.supports_ha_client:
            continue
        if endpoint is None:
            endpoint = _native_device_endpoint(device)
        if endpoint is not None:
            try:
                require_websocket_endpoint_read(hass, connection, endpoint)
            except Unauthorized:
                continue
            device["can_control"] = websocket_can_control_endpoint(hass, connection, endpoint)
        else:
            continue
        devices.append(device)
    connection.send_result(
        msg["id"],
        {
            "devices": devices,
            "physical_devices": physical_devices,
            "entity_ids": shared_entity_ids(hass),
            "frontend_build": await async_frontend_build(hass),
        },
    )


@websocket_api.websocket_command(
    {vol.Required("type"): WS_TYPE_RESOLVE_DEVICE, vol.Required("device_id"): str}
)
@websocket_api.async_response
async def websocket_resolve_device(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: Dict[str, Any],
) -> None:
    require_websocket_authenticated(connection)
    views = _request_views(hass, connection, msg)
    if views is None:
        return
    device_id = str(msg.get("device_id") or "")
    registry = endpoint_directory(hass)
    from ..configuration.account_references import resolve_service_phone
    try:
        endpoint = resolve_service_phone(registry, device_id, hass=hass) if registry is not None else None
    except ServiceValidationError as error:
        connection.send_error(msg["id"], "invalid_phone", str(error))
        return
    hardware_control = bool(endpoint is not None and endpoint.account_device_id and device_id == endpoint.device_id)
    if endpoint is not None and not hardware_control:
        require_websocket_endpoint_read(hass, connection, endpoint)
    if endpoint is not None and endpoint.supports_ha_client and not hardware_control:
        require_websocket_endpoint_read(hass, connection, endpoint)
        connection.send_result(
            msg["id"],
            {"device": views.account_device(endpoint.endpoint_id)},
        )
        return
    selected_device_id = endpoint.device_id if endpoint is not None else device_id
    devices = await views.physical_devices()
    if available_phone_views(hass) is not views:
        connection.send_error(msg["id"], "not_ready", "VoIP Stack restarted. Retry when ready.")
        return
    for device in devices:
        if str(device.get("device_id") or "") == selected_device_id:
            permission_endpoint = _native_device_endpoint(device)
            if permission_endpoint is None:
                connection.send_result(msg["id"], {"device": None})
                return
            require_websocket_endpoint_read(hass, connection, permission_endpoint)
            device["can_control"] = websocket_can_control_endpoint(hass, connection, permission_endpoint)
            connection.send_result(msg["id"], {"device": device})
            return
    connection.send_result(msg["id"], {"device": None})


def _native_device_endpoint(device):
    """Use the same native entities for unresolved physical list and resolve rows."""
    from ...pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind

    identities = frozenset(value for value in (device.get("entities") or {}).values()
                           if isinstance(value, str) and "." in value)
    identity = str(device.get("endpoint_username") or device.get("endpoint_id") or device.get("device_id") or "")
    if not identity or not identities:
        return None
    return PhoneEndpoint(endpoint_id=identity, name=str(device.get("name") or identity),
        kind=EndpointKind.ESPHOME, device_id=str(device.get("device_id") or ""), entity_ids=identities)


@websocket_api.websocket_command({vol.Required("type"): "voip_stack/ha_popup_binding",
    vol.Required("binding_id"): vol.Match(r"^[A-Za-z0-9._~-]{16,128}$")})
@callback
def websocket_ha_popup_binding(hass, connection, msg):
    require_websocket_authenticated(connection)
    runtime = _request_runtime(hass, connection, msg)
    if runtime is None:
        return
    owner = runtime.ha_bindings
    connection.send_result(msg["id"], owner.popup_binding(connection.user.id, msg["binding_id"]) if owner is not None else None)


@websocket_api.websocket_command({vol.Required("type"): "voip_stack/set_ha_popup_binding",
    vol.Required("binding_id"): vol.Match(r"^[A-Za-z0-9._~-]{16,128}$"),
    vol.Required("endpoint_id"): str, vol.Required("enabled"): bool})
@websocket_api.async_response
async def websocket_set_ha_popup_binding(hass, connection, msg):
    require_websocket_authenticated(connection)
    runtime = _request_runtime(hass, connection, msg)
    if runtime is None:
        return
    owner = runtime.ha_bindings
    if owner is None:
        connection.send_error(msg["id"], "not_ready", "HA client associations are unavailable")
        return
    endpoint = endpoint_directory(hass).get(msg["endpoint_id"])
    if endpoint is not None:
        require_websocket_endpoint_control(hass, connection, endpoint)
    elif msg["enabled"]:
        connection.send_error(msg["id"], "unknown_endpoint", "Select an existing SIP account")
        return
    try:
        value = await owner.async_set_popup_binding(connection.user.id, msg["binding_id"], msg["endpoint_id"], msg["enabled"])
    except ValueError as error:
        connection.send_error(msg["id"], "invalid_format", str(error))
        return
    connection.send_result(msg["id"], value)
