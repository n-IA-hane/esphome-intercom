# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Optional Home Assistant Assist intent handlers for VoIP Stack."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from ..runtime.local_identity import home_phone_name as _ha_peer_name

from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import intent
from homeassistant.helpers.intent import Intent, IntentHandler, IntentResponse

from ..configuration.const import DOMAIN
from ..runtime.entry import registration_data
from .contact_choices import FIND_CONTACT_DESCRIPTION, MOBILE_PROMPT, contact_fields

_LOGGER = logging.getLogger(__name__)

INTENT_CALL = "VoipCall"
INTENT_HANGUP = "VoipHangup"
INTENT_ANSWER = "VoipAnswer"
INTENT_DECLINE = "VoipDecline"
INTENT_DND_ON = "VoipDndOn"
INTENT_DND_OFF = "VoipDndOff"
INTENT_AVAILABILITY = "VoipAvailability"
INTENT_QUEUE = "VoipQueue"
INTENT_MOBILE = "VoipMobileFallback"
INTENT_MESSAGE = "VoipLeaveMessage"
INTENT_FIND_CONTACT = "VoipFindContact"
INTENT_TYPES = (INTENT_CALL, INTENT_HANGUP, INTENT_ANSWER, INTENT_DECLINE,
                INTENT_DND_ON, INTENT_DND_OFF, INTENT_AVAILABILITY, INTENT_QUEUE, INTENT_MOBILE, INTENT_MESSAGE,
                INTENT_FIND_CONTACT)


@dataclass(frozen=True)
class ContactResolution:
    """Result of resolving a spoken contact name against the live phonebook."""

    canonical: str = ""
    error: str = ""
    matches: tuple[str, ...] = ()
    source: str = "contact"
    destination: str = ""
    number_type: str = ""
    choices: tuple[str, ...] = ()
    mobile_count: int = 0


@dataclass(frozen=True)
class ContactCandidate:
    """Searchable phonebook entry for Assist target resolution."""

    canonical: str
    tokens: tuple[str, ...]
    source: str = "contact"
    destination: str = ""


def _slot_value(intent_obj: Intent, name: str) -> str:
    slot = intent_obj.slots.get(name) or {}
    value = slot.get("value", "") if isinstance(slot, dict) else ""
    return str(value or "").strip()


def _normalize_contact(value: str) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _compact_contact(value: str) -> str:
    return "".join(ch for ch in _normalize_contact(value) if ch.isalnum())


def _metadata_tokens(metadata: dict[str, Any]) -> list[str]:
    tokens: list[str] = []
    for key in ("alias", "aliases", "area", "room", "zone", "friendly_name"):
        value = metadata.get(key)
        if isinstance(value, str):
            tokens.append(value)
        elif isinstance(value, (list, tuple, set)):
            tokens.extend(str(item) for item in value)
    return tokens


def _resolve_contact_name(raw_name: str, contacts: list[ContactCandidate]) -> ContactResolution:
    """Resolve a spoken contact to exactly one canonical phonebook contact."""
    normalized = _normalize_contact(raw_name)
    compact = _compact_contact(raw_name)
    if not normalized:
        return ContactResolution(error="missing")

    matches: list[ContactCandidate] = []
    seen: set[str] = set()
    for contact in contacts:
        canonical = str(contact.canonical or "").strip()
        if not canonical:
            continue
        token_set = {_normalize_contact(token) for token in contact.tokens if str(token or "").strip()}
        compact_set = {_compact_contact(token) for token in contact.tokens if str(token or "").strip()}
        if normalized not in token_set and compact not in compact_set:
            continue
        identity = contact.destination or canonical
        if identity in seen:
            continue
        seen.add(identity)
        matches.append(contact)

    if not matches:
        return ContactResolution(error="not_found")
    if len(matches) > 1:
        return ContactResolution(error="ambiguous", matches=tuple(item.canonical for item in matches))
    match = matches[0]
    return ContactResolution(canonical=match.canonical, matches=(match.canonical,), source=match.source, destination=match.destination)


def _response(
    intent_obj: Intent, speech: str, *, target: str = "", error: str = "", phone_status: str = "",
    result: str = "", number_type: str = "", choices=(), mobile_count: int = 0,
) -> IntentResponse:
    """Opt in to HA response templates without breaking existing sentences."""
    response = intent_obj.create_response()
    if _slot_value(intent_obj, "voip_response") == "template":
        response.async_set_speech_slots({
            "target": target or _slot_value(intent_obj, "target"),
            "spoken_target": _slot_value(intent_obj, "target"),
            "error": error,
            "phone_status": phone_status,
            "result": result,
            "number_type": number_type,
            "choices": list(choices),
            "mobile_count": mobile_count,
            "action": intent_obj.intent_type,
        })
        if error:
            # Keep an error response while leaving speech to HA's normal
            # response template. IntentHandleError cannot carry template slots.
            response.response_type = intent.IntentResponseType.ERROR
            response.error_code = intent.IntentResponseErrorCode.FAILED_TO_HANDLE
        return response
    response.async_set_speech(speech)
    return response


async def _voip_devices(hass: HomeAssistant) -> list[dict[str, Any]]:
    from ..directory.esphome_phone_inventory import _get_voip_devices

    return await _get_voip_devices(hass)


async def _origin_device(intent_obj: Intent) -> dict[str, Any] | None:
    from homeassistant.helpers import device_registry as dr

    device_id = str(intent_obj.device_id or "").strip()
    if not device_id:
        _LOGGER.info("Assist VoIP command has no source device_id")
        return None
    devices = await _voip_devices(intent_obj.hass)
    for device in devices:
        if str(device.get("device_id") or "") == device_id:
            return device

    device_registry = dr.async_get(intent_obj.hass)
    source_device = device_registry.async_get(device_id)
    if source_device is None:
        _LOGGER.info("Assist VoIP command source device_id=%s is not in HA device registry", device_id)
        return None

    source_entry_id = str(source_device.config_entry_id or "")
    if source_entry_id:
        entry_matches: list[dict[str, Any]] = []
        for device in devices:
            registry_device = device_registry.async_get(str(device.get("device_id") or ""))
            if registry_device is None:
                continue
            if str(registry_device.config_entry_id or "") == source_entry_id:
                entry_matches.append(device)
        if len(entry_matches) == 1:
            _LOGGER.info(
                "Assist VoIP source %s mapped to %s by shared config entry",
                source_device.name or device_id,
                entry_matches[0].get("name"),
            )
            return entry_matches[0]

    if source_device.area_id:
        area_matches: list[dict[str, Any]] = []
        for device in devices:
            registry_device = device_registry.async_get(str(device.get("device_id") or ""))
            if registry_device is not None and registry_device.area_id == source_device.area_id:
                area_matches.append(device)
        if len(area_matches) == 1:
            _LOGGER.info(
                "Assist VoIP source %s mapped to %s by HA area",
                source_device.name or device_id,
                area_matches[0].get("name"),
            )
            return area_matches[0]
        if area_matches:
            _LOGGER.info(
                "Assist VoIP source %s area has multiple VoIP devices: %s",
                source_device.name or device_id,
                ", ".join(str(item.get("name") or "") for item in area_matches),
            )

    _LOGGER.info(
        "Assist VoIP command source %s is not a VoIP device and could not be mapped",
        source_device.name or device_id,
    )
    return None


async def _phonebook_contacts(hass: HomeAssistant) -> list[ContactCandidate]:
    devices = await _voip_devices(hass)
    contacts: list[ContactCandidate] = []

    from ..runtime.entry import runtime_data

    runtime = runtime_data(hass)
    directory = getattr(runtime, "directory", None)
    entries = directory.snapshot() if directory is not None and not directory.closed else ()
    listed_ids = {entry.reference.endpoint_id for entry in entries if entry.reference.endpoint_id}
    for device in devices:
        if device.get("endpoint_id") in listed_ids:
            continue  # Add hardware aliases only on the account's published row.
        name = str(device.get("name") or "").strip()
        if not name:
            continue
        tokens = [
            name,
            str(device.get("extension") or ""),
            str(device.get("route_id") or ""),
            str(device.get("esphome_id") or ""),
        ]
        contacts.append(ContactCandidate(canonical=name, tokens=tuple(tokens), source="device"))

    from ...pbx.contacts.model import MANUAL_SOURCE
    from ..contacts.projection import remote_dial_target

    if directory is not None and not directory.closed:
        hardware = {device["endpoint_id"]: device for device in devices if device.get("endpoint_id")}
        for entry in entries:
            if (not entry.enabled or not directory.listing_current(entry) or entry.visible_to
                    or not entry.metadata.get("directory_shared", True)):
                continue
            canonical = entry.display_name
            device = hardware.get(entry.reference.endpoint_id, {})
            tokens = [
                entry.id,
                entry.name,
                entry.number,
                entry.extension,
                entry.account_username,
                device.get("route_id", ""),
                device.get("esphome_id", ""),
                entry.address,
                *_metadata_tokens(entry.metadata or {}),
            ]
            contacts.append(ContactCandidate(canonical=canonical, tokens=tuple(tokens), source="phonebook",
                                             destination=entry.extension or entry.account_username))
        book = directory.contact_book
        for contact in book.shared() if book is not None else ():
            if contact.source_id == MANUAL_SOURCE:
                continue  # Manual contacts are directory rows, already listed above.
            # A contact with no number is called by its first SIP URI.
            number, uri = remote_dial_target(contact)
            number = number or uri
            if not number:
                continue
            contacts.append(ContactCandidate(
                canonical=number, tokens=(contact.display_name(),), source="phonebook"))

    return contacts


async def _resolve_area_contact(hass: HomeAssistant, raw_name: str) -> ContactResolution:
    """Resolve a spoken area name to one VoIP device in that HA area."""
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr

    normalized = _normalize_contact(raw_name)
    if not normalized:
        return ContactResolution(error="missing", source="area")

    area_registry = ar.async_get(hass)
    matching_areas = [
        area
        for area in area_registry.async_list_areas()
        if _normalize_contact(area.name) == normalized
    ]
    if not matching_areas:
        return ContactResolution(error="not_found", source="area")
    if len(matching_areas) > 1:
        return ContactResolution(
            error="ambiguous_area",
            matches=tuple(area.name for area in matching_areas),
            source="area",
        )

    device_registry = dr.async_get(hass)
    area_id = matching_areas[0].id
    devices: list[str] = []
    for device in await _voip_devices(hass):
        if device.get("endpoint_id"):
            continue  # The account directory already applied sharing and ownership.
        registry_device = device_registry.async_get(str(device.get("device_id") or ""))
        if registry_device is None or registry_device.area_id != area_id:
            continue
        devices.append(str(device.get("name") or "").strip())

    devices = [name for name in devices if name]
    if not devices:
        return ContactResolution(error="area_empty", source="area")
    if len(devices) > 1:
        return ContactResolution(
            error="ambiguous_area_device",
            matches=tuple(devices),
            source="area",
        )
    return ContactResolution(canonical=devices[0], matches=(devices[0],), source="area")


async def _resolve_contact_or_area(hass: HomeAssistant, raw_name: str, *,
                                   number_type="", caller_id="", mobile_position=None) -> ContactResolution:
    """Keep literal names authoritative and ask about a shared contact/area name."""
    from ..runtime.entry import runtime_data
    from .area import resolve_area, satellite_destination, spoken_choice
    from .contact_choices import contact_choice
    from .spoken_target import spoken_alternative
    from ..configuration.destination_visibility import viewer_id
    from ..configuration.entry import config_entry
    from ..sip.trunk_access import call_external_call_denied

    choice, raw_name = spoken_choice(raw_name)
    contacts = await _phonebook_contacts(hass)
    runtime = runtime_data(hass)
    directory = runtime.directory if runtime else None
    entries = directory.snapshot() if directory is not None and not directory.closed else ()
    for name in (raw_name, spoken_alternative(raw_name)):
        if not name:
            continue
        contact = _resolve_contact_name(name, contacts)
        if choice != "area":
            selected = contact_choice(directory, entries, name, number_type,
                mobile_position=mobile_position,
                viewer=viewer_id(config_entry(hass), caller_id) if caller_id else "",
                literal=contact.error != "not_found",
                allowed=lambda number: not caller_id or not call_external_call_denied(
                    runtime, "", caller_id, number=number))
            if selected is not None:
                contact = ContactResolution(canonical=selected.name, destination=selected.destination,
                    source="phonebook_choice", error=selected.error,
                    number_type=selected.kind, choices=selected.choices, mobile_count=selected.mobile_count)
            elif number_type:
                continue
        if choice != "contact" and not number_type and entries:
            area = resolve_area(hass, runtime, name, entries)
            if area and area.error == "ambiguous_area":
                return ContactResolution(source="area", error=area.error)
            if area and area.members:
                if not choice and contact.error != "not_found":
                    return ContactResolution(canonical=area.name, error="contact_or_area")
                destination = satellite_destination(area, directory, entries)
                return ContactResolution(canonical=area.name, source="area", destination=destination,
                                         error="" if destination else "ambiguous_area_device")
        if choice != "area" and contact.error != "not_found":
            return contact
        if choice != "contact" and not number_type:
            legacy = await _resolve_area_contact(hass, name)
            if legacy.error != "not_found":
                return legacy
    return ContactResolution(error="not_found" if raw_name else "missing")


def _ask_contact_or_area(intent_obj: Intent, name: str) -> IntentResponse:
    """Bind a short answer only to an authorized internal telephone call."""
    from .area import AreaQuestion
    from .assist_call_tools import call_for_context

    response = intent_obj.create_response()
    response.response_type = intent.IntentResponseType.QUERY_ANSWER
    current = call_for_context(intent_obj.hass, intent_obj.context) if not intent_obj.device_id else None
    short_answer = (current is not None and current[1].telephone_agent is None
                    and intent_obj.language.startswith(("it", "en")))
    if short_answer:
        current[1].conversation.area_question = AreaQuestion(name, intent_obj.language)
    if intent_obj.language.startswith("it"):
        speech = (f"Trovo {name} come contatto e come area. Chi vuoi chiamare? "
                  + ("Dì il contatto oppure l'area." if short_answer
                     else f"Puoi dire chiama il contatto {name} oppure chiama l'area {name}."))
    else:
        speech = (f"{name} is both a contact and an area. Who should I call? "
                  + ("Say the contact or the area." if short_answer
                     else f"Say call the contact {name} or call the area {name}."))
    response.async_set_speech(speech)
    return response


async def _start_call_to_ha_peer(
    hass: HomeAssistant,
    origin: dict[str, Any],
    dest_name: str,
    *,
    context: Context | None = None,
) -> None:
    """Ask the originating ESP to call HA by its phonebook peer name."""
    from ..presentation.phonebook_runtime import available_esphome_services

    route_id = str(origin.get("route_id") or "").strip()
    if not route_id:
        raise ValueError(f"No route_id for VoIP device {origin.get('name')}")

    service_name = f"{route_id}_start_call"
    if service_name not in available_esphome_services(hass):
        raise ValueError(f"ESPHome service esphome.{service_name} is not registered")

    await hass.services.async_call(
        "esphome",
        service_name,
        {"dest": dest_name},
        blocking=True,
        context=context,
    )


class _VoipIntentHandler(IntentHandler):
    """Base handler for local-satellite VoIP commands."""

    intent_type: str = ""

    async def _require_origin(self, intent_obj: Intent) -> dict[str, Any] | IntentResponse:
        origin = await _origin_device(intent_obj)
        if origin is None:
            _LOGGER.info("Assist VoIP command rejected: unknown source device_id=%s", intent_obj.device_id)
            return _response(intent_obj, "I do not know which VoIP device heard that.", error="unknown_origin")
        return origin


async def _telephone_command(intent_obj: Intent, action: str, **arguments):
    """Use only the tools authorized for this live internal conversation."""
    from .assist_call_tools import current_call_tools

    tools = current_call_tools(intent_obj.hass, intent_obj.context)
    for tool in tools:
        if tool.action == action:
            return await tool.invoke(intent_obj.hass, arguments, intent_obj)
    return {"error": "unknown_origin"}


async def _self_command(intent_obj: Intent, action: str, **arguments):
    """Only an exact satellite or the authenticated caller can change its account."""
    from .account_commands import account_command

    if not intent_obj.device_id:
        return await _telephone_command(intent_obj, action, **arguments)
    origin = await _origin_device(intent_obj)
    if not origin or origin.get("device_id") != intent_obj.device_id:
        return {"error": "unknown_origin"}
    return await account_command(intent_obj.hass, intent_obj.context,
                                 origin.get("account_device_id") or origin["device_id"], action, arguments)


class VoipDndOnIntentHandler(_VoipIntentHandler):
    """Set an explicit value on this phone only, never on a named target."""

    intent_type = INTENT_DND_ON
    description = "Enable Do Not Disturb on this phone account only, on explicit request."
    enabled = True

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        result = await _self_command(intent_obj, "self_dnd", enabled=self.enabled)
        if error := result.get("error"):
            return _response(intent_obj, "I could not change Do Not Disturb.", error=error)
        return _response(intent_obj, "Do Not Disturb is on." if self.enabled else "Do Not Disturb is off.")


class VoipDndOffIntentHandler(VoipDndOnIntentHandler):
    intent_type = INTENT_DND_OFF
    description = "Disable Do Not Disturb on this phone account only, on explicit request."
    enabled = False


class VoipQueueIntentHandler(_VoipIntentHandler):
    intent_type = INTENT_QUEUE

    @property
    def description(self):
        from .account_commands import QUEUE_DESCRIPTION
        return QUEUE_DESCRIPTION

    @property
    def slot_schema(self):
        import probatio
        from .account_commands import QUEUE_MEMBER, QUEUE_PARAMETERS
        return {**QUEUE_PARAMETERS, probatio.Optional("member"): QUEUE_MEMBER}

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        queue = _slot_value(intent_obj, "queue")
        # Native personal sentences have no member slot. Model tools must
        # distinguish a personal request from one about somebody else.
        member = _slot_value(intent_obj, "member") or ("self" if intent_obj.text_input else "")
        result = await _self_command(intent_obj, "self_queue", queue=queue,
                                     member=member,
                                     operation=_slot_value(intent_obj, "operation"))
        if error := result.get("error"):
            if error == "queue_self_only":
                response = intent_obj.create_response()
                response.async_set_error(intent.IntentResponseErrorCode.FAILED_TO_HANDLE,
                                         "Only your own queue membership is supported.")
                return response
            return _response(intent_obj, "I could not access that queue.", target=queue, error=error)
        state = result["state"]
        phrase = {"logged_out": "logged out of", "paused": "paused in", "available": "logged in to"}[state]
        return _response(intent_obj, f"You are {phrase} {result['queue']}.",
                         target=result["queue"], result="queue_" + state)


class VoipMobileFallbackIntentHandler(_VoipIntentHandler):
    intent_type = INTENT_MOBILE

    @property
    def description(self):
        from .account_commands import MOBILE_DESCRIPTION
        return MOBILE_DESCRIPTION

    @property
    def slot_schema(self):
        from .account_commands import MOBILE_PARAMETERS
        return MOBILE_PARAMETERS

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        condition = _slot_value(intent_obj, "condition")
        result = await _self_command(intent_obj, "self_mobile", condition=condition,
                                     enabled=intent_obj.slots["enabled"]["value"])
        if error := result.get("error"):
            return _response(intent_obj, "I could not change mobile forwarding.", error=error)
        state = "on" if result["enabled"] else "off"
        phrase = {"unavailable": "when unavailable", "no_answer": "when unanswered",
                  "busy": "when busy", "always": "for all calls"}[condition]
        return _response(intent_obj, f"Mobile forwarding {phrase} is {state}.",
                         target=condition, result="mobile_" + state)


class VoipLeaveMessageIntentHandler(_VoipIntentHandler):
    intent_type = INTENT_MESSAGE
    description = ("Call a person's voicemail directly to leave a recording without ringing. "
                   "Use the requested name or extension. This never plays existing messages.")

    @property
    def slot_schema(self):
        return {"target": cv.string}

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        from homeassistant.exceptions import HomeAssistantError
        from .account_commands import shared_phone
        from ..configuration.mailbox_config import mailbox_settings

        target = _slot_value(intent_obj, "target")
        if not intent_obj.device_id:
            result = await _telephone_command(intent_obj, "voicemail", target=target)
            if result.get("status") not in {"entered", "connected"}:
                return _response(intent_obj, "I could not reach that voicemail.",
                                 error=result.get("error", "voicemail_unavailable"))
        else:
            origin = await self._require_origin(intent_obj)
            if isinstance(origin, IntentResponse):
                return origin
            endpoint, name = await shared_phone(intent_obj.hass, intent_obj, target)
            if endpoint is None:
                return _response(intent_obj, "I could not find that phone.", error=name)
            if not mailbox_settings(intent_obj.hass, endpoint.endpoint_id).get("enabled"):
                return _response(intent_obj, "Voicemail is unavailable.", error="voicemail_unavailable")
            try:
                await intent_obj.hass.services.async_call(DOMAIN, "call", {
                    "device_id": origin["device_id"], "destination": "voicemail+" + endpoint.username,
                }, blocking=True, context=intent_obj.context)
            except (HomeAssistantError, ValueError):
                return _response(intent_obj, "I could not reach that voicemail.", error="voicemail_unavailable")
            target = name
        return _response(intent_obj, f"Connecting you to voicemail for {target}.", target=target)


class VoipAvailabilityIntentHandler(_VoipIntentHandler):
    """Never infer a person's location from the phone's registered contacts."""

    intent_type = INTENT_AVAILABILITY
    description = "Check a shared phone by name or extension. Phone status never proves physical presence."

    @property
    def slot_schema(self) -> dict:
        return {"target": cv.string}

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        from .account_commands import phone_availability

        target = _slot_value(intent_obj, "target")
        if not intent_obj.device_id:
            result = await _telephone_command(intent_obj, "availability", target=target)
        else:
            origin = await self._require_origin(intent_obj)
            if isinstance(origin, IntentResponse):
                return origin
            result = await phone_availability(intent_obj.hass, intent_obj, target)
        if error := result.get("error"):
            return _response(intent_obj, "I could not check that phone.", error=error)
        state = result["phone_status"]
        phrase = {"busy": "is busy", "dnd": "has Do Not Disturb on", "registered": "is registered",
                  "receiver": "has a Home Assistant receiver", "offline": "is offline"}[state]
        return _response(intent_obj, f"The phone for {result['target']} {phrase}.",
                         target=result["target"], phone_status=state)


class VoipFindContactIntentHandler(_VoipIntentHandler):
    """Search the phonebook. The model and the sentence templates read the same result."""

    intent_type = INTENT_FIND_CONTACT
    description = FIND_CONTACT_DESCRIPTION

    @property
    def slot_schema(self) -> dict:
        return {"target": cv.string}

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        from .account_commands import find_contact
        from .assist_call_tools import call_for_context

        hass, target = intent_obj.hass, _slot_value(intent_obj, "target")
        if not intent_obj.device_id and call_for_context(hass, intent_obj.context) is not None:
            result = await _telephone_command(intent_obj, "find_contact", target=target)
        else:
            result = await find_contact(hass, intent_obj, target, await _satellite_viewer(intent_obj))
        if error := result.get("error"):
            speech = f"I could not find {target} in the phonebook." if error == "not_found" else "I could not search the phonebook."
            return _response(intent_obj, speech, error=error)
        response = _response(intent_obj, ". ".join(
            f"{contact['name']}: " + (", ".join(f"{n['type']} {n['number']}" for n in contact["numbers"])
                                      or contact.get("address") or "no number")
            for contact in result["contacts"]) + ".")
        response.response_type = intent.IntentResponseType.QUERY_ANSWER
        response.async_set_speech_slots({"target": target, "error": "", "action": self.intent_type, **result})
        return response


async def _satellite_viewer(intent_obj: Intent) -> str:
    """Only the exact phone that listened, and that its user controls, adds its own contacts."""
    from homeassistant.exceptions import HomeAssistantError
    from ..configuration.destination_visibility import viewer_id
    from ..configuration.entry import config_entry
    from ..runtime.entry import runtime_data
    from ..web.authorization import async_require_service_endpoint_control

    origin = await _origin_device(intent_obj) if intent_obj.device_id else None
    runtime = runtime_data(intent_obj.hass)
    if runtime is None or not origin or origin.get("device_id") != intent_obj.device_id:
        return ""
    endpoint = runtime.endpoints.get(origin.get("endpoint_id") or "")
    if endpoint is None:
        return ""
    try:
        await async_require_service_endpoint_control(intent_obj.hass, intent_obj, endpoint)
    except HomeAssistantError:
        return ""
    return viewer_id(config_entry(intent_obj.hass), endpoint.endpoint_id)


async def _call_contact_number(intent_obj, origin, resolved):
    """Keep the phonebook selection through the same authorized phone dispatcher as call."""
    from homeassistant.core import ServiceCall
    from ...pbx.call.route_selection import DestinationSelection
    from ..runtime.entry import require_runtime_data
    from ..runtime.phone_commands import OriginateRequest
    from ..web.authorization import async_require_service_control

    hass = intent_obj.hass
    call = ServiceCall(hass, DOMAIN, "call", {"device_id": origin["device_id"]}, context=intent_obj.context)
    await async_require_service_control(hass, call)
    number = DestinationSelection.configured(
        resolved.destination, number_kind="mobile" if resolved.number_type == "mobile" else "",
        number_owner=resolved.canonical)
    await require_runtime_data(hass).phones.originate(call, OriginateRequest(
        destination=number.destination, configured_number=number,
        source_endpoint_id=origin["endpoint_id"], context=intent_obj.context))


def _contact_response(intent_obj, result, name, number_type, choices, mobile_count=0):
    """Keep the phonebook numbers out of spoken answers and model feedback."""
    speech = {
        "contact_number": f"Which should I call for {name}? " + " or ".join(choices),
        "contact_number_missing": f"I don't have that number for {name}. " + " or ".join(choices),
        "ambiguous_contact": "I found several contacts. Say the full name or the extension.",
        "ambiguous_number": "I found several matching numbers. Please choose one in the phonebook.",
    }[result]
    if mobile_count:
        speech = (f"Which mobile should I call for {name}, the first or the second?" if mobile_count == 2
                  else f"I found {mobile_count} mobiles for {name}. Which one in phonebook order?")
    response = _response(intent_obj, speech, target=name, result=result, number_type=number_type,
                         choices=choices, mobile_count=mobile_count)
    response.response_type = intent.IntentResponseType.QUERY_ANSWER
    return response


class VoipCallIntentHandler(_VoipIntentHandler):
    """Start a VoIP call from the satellite that heard the command."""

    intent_type = INTENT_CALL
    description = (
        "Start a real VoIP phone call from the voice satellite that heard the command. "
        "Use this for requests like 'call kitchen', 'call home', 'call the phone', "
        "or calling an ESPHome VoIP endpoint, SIP account, registered "
        "softphone, contact name or area name. Use number_type only if specified. "
        "If asked to choose, offer only the listed types and wait for an answer. "
        "Never invent a phone number." + MOBILE_PROMPT
    )

    @property
    def slot_schema(self) -> dict:
        return {"target": cv.string, **contact_fields()}

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        spoken_target = _slot_value(intent_obj, "target")
        requested = _slot_value(intent_obj, "number_type")
        options = {"number_type": requested} if requested else {}
        if "mobile_position" in intent_obj.slots:
            position = intent_obj.slots["mobile_position"]["value"]
            # Hassil ranges yield integral floats, while named ordinals yield ints.
            if isinstance(position, float) and position.is_integer():
                position = int(position)
            if requested != "mobile" or type(position) is not int or not 1 <= position <= 50:
                return _response(intent_obj, "Choose a mobile by position.", error="call_failed")
            options["mobile_position"] = position
        origin = await _origin_device(intent_obj)
        if origin is None:
            result = await _telephone_command(intent_obj, "transfer", destination=spoken_target, **options)
            if result.get("status") in {"connected", "entered"}:
                return _response(intent_obj, f"Calling {spoken_target}.", target=spoken_target)
            if result.get("status") == "not_answered":
                return _response(intent_obj, "No answer. Who else should I try?", result="not_answered")
            if result.get("error") in {"contact_number", "contact_number_missing", "ambiguous_number", "ambiguous_contact"}:
                return _contact_response(intent_obj, result["error"], result["target"],
                                         result["number_type"], result["choices"], result.get("mobile_count", 0))
            if result.get("error") == "contact_or_area":
                return _ask_contact_or_area(intent_obj, result["target"])
            if result.get("error") == "destination_not_allowed":
                return _response(intent_obj, f"I cannot find a VoIP contact named {spoken_target}.", error="not_found")
            error = "unknown_origin" if result.get("error") == "unknown_origin" else "call_failed"
            return _response(intent_obj, "I could not connect that call.", error=error)
        if origin.get("endpoint_id"):
            options["caller_id"] = origin["endpoint_id"]
        resolved = await _resolve_contact_or_area(intent_obj.hass, spoken_target, **options)
        if resolved.error == "destination_not_allowed":
            return _response(intent_obj, "I cannot call that destination.", error="call_failed")
        if resolved.error in {"contact_number", "contact_number_missing", "ambiguous_number", "ambiguous_contact"}:
            return _contact_response(intent_obj, resolved.error, resolved.canonical,
                                     resolved.number_type, resolved.choices, resolved.mobile_count)
        if resolved.error == "contact_or_area":
            return _ask_contact_or_area(intent_obj, resolved.canonical)
        if resolved.error == "missing":
            _LOGGER.info("Assist VoIP call rejected: missing target source=%s", origin.get("name"))
            return _response(intent_obj, "Which VoIP contact should I call?", error="missing_target")
        if resolved.error == "not_found":
            _LOGGER.info(
                "Assist VoIP call rejected: target not found source=%s spoken=%r",
                origin.get("name"),
                spoken_target,
            )
            return _response(intent_obj, f"I cannot find a VoIP contact named {spoken_target}.", error="not_found")
        if resolved.error == "ambiguous":
            _LOGGER.info(
                "Assist VoIP call rejected: ambiguous contact source=%s spoken=%r matches=%s",
                origin.get("name"),
                spoken_target,
                ", ".join(resolved.matches),
            )
            return _response(intent_obj, f"The VoIP contact {spoken_target} is ambiguous.", error="ambiguous")
        if resolved.error == "ambiguous_area":
            _LOGGER.info(
                "Assist VoIP call rejected: ambiguous area source=%s spoken=%r matches=%s",
                origin.get("name"),
                spoken_target,
                ", ".join(resolved.matches),
            )
            return _response(intent_obj, f"The Home Assistant area {spoken_target} is ambiguous.", error="ambiguous_area")
        if resolved.error == "area_empty":
            _LOGGER.info(
                "Assist VoIP call rejected: empty area source=%s spoken=%r",
                origin.get("name"),
                spoken_target,
            )
            return _response(intent_obj, f"The Home Assistant area {spoken_target} has no VoIP device.", error="area_empty")
        if resolved.error == "ambiguous_area_device":
            _LOGGER.info(
                "Assist VoIP call rejected: area has multiple VoIP devices source=%s spoken=%r matches=%s",
                origin.get("name"),
                spoken_target,
                ", ".join(resolved.matches),
            )
            return _response(
                intent_obj,
                f"The Home Assistant area {spoken_target} has more than one VoIP device.",
                error="ambiguous_area_device",
            )

        try:
            if resolved.source == "phonebook_choice" and resolved.number_type != "extension":
                await _call_contact_number(intent_obj, origin, resolved)
            elif resolved.source not in {"area", "phonebook_choice"} and _normalize_contact(resolved.canonical) == _normalize_contact(_ha_peer_name(intent_obj.hass)):
                await _start_call_to_ha_peer(
                    intent_obj.hass,
                    origin,
                    resolved.canonical,
                    context=intent_obj.context,
                )
            else:
                await intent_obj.hass.services.async_call(
                    DOMAIN,
                    "call",
                    {
                        "destination": resolved.destination or resolved.canonical,
                        "device_id": origin["device_id"],
                    },
                    blocking=True,
                    context=intent_obj.context,
                )
        except Exception as err:
            if resolved.source == "phonebook_choice":
                return _response(intent_obj, f"I could not call {resolved.canonical}.",
                                 target=resolved.canonical, error="call_failed")
            _LOGGER.error(
                "Assist VoIP call failed: %s -> %s (spoken=%r): %s",
                origin.get("name"),
                resolved.canonical,
                spoken_target,
                err,
            )
            return _response(intent_obj, f"I could not call {resolved.canonical}.", target=resolved.canonical, error="call_failed")
        _LOGGER.info(
            "Assist VoIP call: %s -> %s (spoken=%r source=%s)",
            origin.get("name"),
            resolved.canonical,
            spoken_target,
            resolved.source,
        )
        return _response(intent_obj, f"Calling {resolved.canonical}.", target=resolved.canonical)


class VoipHangupIntentHandler(_VoipIntentHandler):
    """Hang up the call owned by the satellite that heard the command."""

    intent_type = INTENT_HANGUP
    description = "Hang up the active VoIP call on the voice satellite that heard the command."

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        origin = await self._require_origin(intent_obj)
        if isinstance(origin, IntentResponse):
            return origin
        try:
            await intent_obj.hass.services.async_call(
                DOMAIN,
                "hangup",
                {"device_id": origin["device_id"]},
                blocking=True,
                context=intent_obj.context,
            )
        except Exception as err:
            _LOGGER.error("Assist VoIP hangup failed for %s: %s", origin.get("name"), err)
            return _response(intent_obj, "I could not hang up the VoIP call.", error="hangup_failed")
        return _response(intent_obj, "OK.")


class VoipAnswerIntentHandler(_VoipIntentHandler):
    """Answer the call on the satellite that heard the command."""

    intent_type = INTENT_ANSWER
    description = "Answer the ringing VoIP call on the voice satellite that heard the command."

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        origin = await self._require_origin(intent_obj)
        if isinstance(origin, IntentResponse):
            return origin
        try:
            await intent_obj.hass.services.async_call(
                DOMAIN,
                "answer",
                {"device_id": origin["device_id"]},
                blocking=True,
                context=intent_obj.context,
            )
        except Exception as err:
            _LOGGER.error("Assist VoIP answer failed for %s: %s", origin.get("name"), err)
            return _response(intent_obj, "I could not answer the VoIP call.", error="answer_failed")
        return _response(intent_obj, "Answering.")


class VoipDeclineIntentHandler(_VoipIntentHandler):
    """Decline the call on the satellite that heard the command."""

    intent_type = INTENT_DECLINE
    description = "Decline the ringing VoIP call on the voice satellite that heard the command."

    async def async_handle(self, intent_obj: Intent) -> IntentResponse:
        origin = await self._require_origin(intent_obj)
        if isinstance(origin, IntentResponse):
            return origin
        try:
            await intent_obj.hass.services.async_call(
                DOMAIN,
                "decline",
                {
                    "device_id": origin["device_id"],
                    "reason": "declined by voice command",
                },
                blocking=True,
                context=intent_obj.context,
            )
        except Exception as err:
            _LOGGER.error("Assist VoIP decline failed for %s: %s", origin.get("name"), err)
            return _response(intent_obj, "I could not decline the VoIP call.", error="decline_failed")
        return _response(intent_obj, "Declining.")


def async_register_assist_intents(hass: HomeAssistant) -> None:
    """Register optional Assist handlers."""
    for handler in (
        VoipCallIntentHandler(),
        VoipHangupIntentHandler(),
        VoipAnswerIntentHandler(),
        VoipDeclineIntentHandler(),
        VoipDndOnIntentHandler(),
        VoipDndOffIntentHandler(),
        VoipAvailabilityIntentHandler(),
        VoipQueueIntentHandler(),
        VoipMobileFallbackIntentHandler(),
        VoipLeaveMessageIntentHandler(),
        VoipFindContactIntentHandler(),
    ):
        intent.async_register(hass, handler)
    registration_data(hass).assist_intents = True
    _LOGGER.info("VoIP Stack Assist intents registered")


def async_unregister_assist_intents(hass: HomeAssistant) -> None:
    """Unregister optional Assist handlers."""
    for intent_type in INTENT_TYPES:
        intent.async_remove(hass, intent_type)
    registration_data(hass).assist_intents = False
    _LOGGER.info("VoIP Stack Assist intents unregistered")
