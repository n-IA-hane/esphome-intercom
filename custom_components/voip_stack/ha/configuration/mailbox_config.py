# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Canonical per-phone voicemail settings and their initialization boundary."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import hmac
import math
import secrets
from typing import TYPE_CHECKING, Any

from .account_records import phone_subentry_by_endpoint_id
from .const import CONF_VOICEMAIL_STT_ENTITY_ID, CONF_VOICEMAIL_STT_LANGUAGE
from .entry import config_entry

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


CONF_VOICEMAIL_TRANSCRIPTION_ENABLED = "voicemail_transcription_enabled"
INITIAL_MAILBOX_MAX_SECONDS = 180
MAILBOX_MAX_SECONDS_LIMITS = (0, 3600)


def _enabled_smtp(row):
    return row.domain == "notify" and row.platform == "smtp" and not row.disabled


def smtp_recipient_entity(hass, recipient_id):
    """Resolve the saved registry ID. HA also accepts entity names here."""
    from homeassistant.helpers import entity_registry as er

    if not isinstance(recipient_id, str) or not recipient_id:
        return None
    row = er.async_get(hass).async_get(recipient_id)
    return row if row and row.id == recipient_id and _enabled_smtp(row) else None


def smtp_recipients(hass):
    """Keep immutable registry IDs so a reused entity name never acquires the mailbox."""
    from homeassistant.helpers import entity_registry as er

    return {row.id: row for row in er.async_get(hass).entities.values() if _enabled_smtp(row)}


def mailbox_destinations(entry, label: str):
    """Offer live mailbox references even if the account has no registered handset."""
    from .account_records import phone_subentries, phone_endpoint_id
    result = {}
    if entry is not None:
        for row in phone_subentries(entry):
            if not row.data.get("enabled", True) or not (row.data.get("voicemail") or {}).get("enabled"):
                continue
            identity = phone_endpoint_id(row)
            name = row.data.get("name") or row.title or identity
            if extension := row.data.get("extension"):
                name = f"{name} ({extension})"
            result[identity] = label.format(name=name)
    return result


async def mailbox_options(hass, entry, language):
    """Menu entries for callers that must leave a message without ringing the owner."""
    from homeassistant.helpers.translation import async_get_translations
    from .const import DOMAIN

    translated = await async_get_translations(hass, language or hass.config.language, "selector", [DOMAIN])
    label = translated.get(f"component.{DOMAIN}.selector.phone_route.options.mailbox_for", "Voicemail for {name}")
    return [{"value": "voicemail." + identity, "label": item}
            for identity, item in mailbox_destinations(entry, label).items()]


def mailbox_settings(hass: HomeAssistant, endpoint_id: str) -> dict[str, object]:
    entry = config_entry(hass)
    if entry is None:
        return {}
    record = phone_subentry_by_endpoint_id(entry, endpoint_id)
    if record is not None:
        return dict(record.data.get("voicemail", {}))
    return {}


def effective_transcription(
    hass: HomeAssistant, settings: Mapping[str, object]
) -> tuple[str, str] | None:
    """Resolve the whole override or the current default, never mix providers."""
    if "stt_entity_id" in settings or "stt_language" in settings:
        entity = settings.get("stt_entity_id")
        language = settings.get("stt_language")
    else:
        entry = config_entry(hass)
        if entry is None:
            return None
        entity = entry.data.get(CONF_VOICEMAIL_STT_ENTITY_ID)
        language = entry.data.get(CONF_VOICEMAIL_STT_LANGUAGE)
    if not isinstance(entity, str) or not entity.startswith("stt.") or not entity[4:]:
        return None
    if not isinstance(language, str) or not language.strip() or len(language) > 64:
        return None
    return entity, language.strip()


def validate_mailbox_settings(data) -> dict:
    """Validate saved mailbox durations without choosing a runtime value."""
    if not isinstance(data, Mapping):
        raise ValueError("Invalid mailbox configuration")
    result = dict(data)
    if result.get("enabled") or "max_seconds" in result:
        value = result.get("max_seconds")
        minimum, maximum = MAILBOX_MAX_SECONDS_LIMITS
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not minimum <= value <= maximum or not math.isfinite(value)):
            raise ValueError(f"Mailbox message duration must be between {minimum} and {maximum} seconds")
    result.pop("audio_format", None)
    if "transcription_enabled" in result and not isinstance(result["transcription_enabled"], bool):
        raise ValueError("Invalid voicemail transcription setting")
    if result.get("transcription_enabled") and ("stt_entity_id" in result or "stt_language" in result):
        entity = result.get("stt_entity_id")
        language = result.get("stt_language")
        if not isinstance(entity, str) or not entity.startswith("stt.") or not entity[4:]:
            raise ValueError("Select a speech-to-text entity for voicemail transcription")
        if not isinstance(language, str) or not language.strip() or len(language) > 64:
            raise ValueError("Select a language for voicemail transcription")
    return result


def initial_mailbox_settings(data=None) -> dict:
    """Materialize an absent maximum when creating or migrating a mailbox."""
    if data is not None and not isinstance(data, Mapping):
        raise ValueError("Invalid mailbox configuration")
    result = dict(data or {})
    result.setdefault("max_seconds", INITIAL_MAILBOX_MAX_SECONDS)
    return validate_mailbox_settings(result)


def _can_transcribe(hass: HomeAssistant, mailbox: Mapping[str, object]) -> bool:
    speech = effective_transcription(hass, mailbox)
    if speech is None:
        return False
    from homeassistant.exceptions import ServiceValidationError
    from .voicemail_config import transcription_provider

    try:
        transcription_provider(hass, *speech)
    except ServiceValidationError:
        return False
    return True


def new_account_mailbox(hass: HomeAssistant) -> dict[str, Any]:
    """Choose defaults only for new SIP accounts, never on load or migration."""
    from .voicemail_config import DEFAULT_GREETINGS, voicemail_config

    settings = initial_mailbox_settings({"enabled": True})
    # Save the editable text once. An absent greeting on a saved account means tone only.
    voice = voicemail_config(hass)
    language = voice.get("language")
    if voice.get("tts_entity_id") and isinstance(language, str):
        if greeting := DEFAULT_GREETINGS.get(language.replace("_", "-").split("-", 1)[0].lower()):
            settings["greeting_text"] = greeting
    if _can_transcribe(hass, settings):
        settings["transcription_enabled"] = True
    return settings


def account_mailbox_settings(
    hass: HomeAssistant, current: Mapping[str, Any], user_input: Mapping[str, Any], errors: dict[str, str]
) -> dict[str, Any]:
    """Keep action-supplied speech settings local and resolve defaults only on activation."""
    mailbox = dict(current.get("voicemail", {}))
    was_enabled = bool(mailbox.get("enabled"))
    was_transcribing = bool(mailbox.get("transcription_enabled"))
    if "voicemail_enabled" in user_input:
        mailbox["enabled"] = bool(user_input["voicemail_enabled"])
    requested = user_input.get(CONF_VOICEMAIL_TRANSCRIPTION_ENABLED, was_transcribing)
    if requested and not mailbox.get("enabled"):
        # A user can untick the mailbox alone even when both boxes started on.
        if not was_transcribing:
            errors[CONF_VOICEMAIL_TRANSCRIPTION_ENABLED] = "phone_transcription_requires_voicemail"
        mailbox.pop("transcription_enabled", None)
    elif requested and not (was_enabled and was_transcribing):
        if _can_transcribe(hass, mailbox):
            mailbox["transcription_enabled"] = True
        else:
            errors[CONF_VOICEMAIL_TRANSCRIPTION_ENABLED] = "phone_transcription_unavailable"
    elif not requested and was_transcribing:
        mailbox["transcription_enabled"] = False
    if "voicemail_email_recipient" in user_input:
        recipient = user_input["voicemail_email_recipient"]
        if recipient == "off":
            mailbox.pop("email_recipient", None)
        elif recipient != mailbox.get("email_recipient"):
            if not mailbox.get("enabled") or smtp_recipient_entity(hass, recipient) is None:
                errors["voicemail_email_recipient"] = "phone_mail_recipient"
            else:
                mailbox["email_recipient"] = recipient
    return initial_mailbox_settings(mailbox) if mailbox else {}


def set_greeting(hass, mailbox, mode, *, text="", media=""):
    """Keep one greeting source. Only explicit text selection may use a speech provider."""
    from .voicemail_config import voicemail_config, voice_engine

    if mode == "speech":
        text = text.strip()
        if not text or len(text) > 500:
            raise ValueError("phone_mail_text")
        if text != mailbox.get("greeting_text"):
            voice = voicemail_config(hass)
            if (not voice.get("tts_entity_id") or not voice.get("language")
                    or voice_engine(hass, voice["tts_entity_id"]) is None):
                raise ValueError("phone_mail_voice")
        mailbox["greeting_text"] = text
        mailbox.pop("greeting_media", None)
    elif mode == "recording":
        if not media.startswith("media-source://"):
            raise ValueError("phone_mail_recording")
        mailbox["greeting_media"] = media
        mailbox.pop("greeting_text", None)
    elif mode == "tone":
        mailbox.pop("greeting_text", None)
        mailbox.pop("greeting_media", None)
    else:
        raise ValueError("phone_mail_recording")


def mailbox_display_name(endpoint):
    """Keep the mailbox service distinct from its owning phone."""
    return f"Voicemail: {endpoint.name}" if endpoint is not None else "Voicemail"


def _pin_hash(pin: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(pin.encode("ascii"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt-v1:{salt.hex()}:{digest.hex()}"


async def async_encode_pin(hass, pin: str) -> str:
    """Validate a new PIN and keep its expensive hash off the HA event loop."""
    if not (pin.isascii() and pin.isdigit() and 4 <= len(pin) <= 10):
        raise ValueError("Use a PIN of 4 to 10 digits")
    return await hass.async_add_executor_job(_pin_hash, pin)


def verify_pin(pin: str, encoded: str) -> bool:
    try:
        version, salt, expected = encoded.split(":")
        if version != "scrypt-v1" or len(salt) != 32 or len(expected) != 64 or not pin.isascii() or not pin.isdigit():
            return False
        digest = hashlib.scrypt(pin.encode("ascii"), salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(digest, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def resolve_mailbox_route(hass, target: str, entries, *, source_endpoint_id=""):
    """Resolve mailbox access/deposit through the canonical PBX dial plan."""
    from ...pbx.plan.routing import RouteAction, RouteDecision, RouteReason
    from ...pbx.plan.roster import RosterEntry
    from ..runtime.entry import runtime_data
    from .voicemail_config import mailbox_codes, mailbox_routes_available
    from ...pbx.plan.mailbox_address import parse_mailbox_address
    from ...pbx.plan.directory import MailboxDestination, MailboxMode

    raw = str(target or "").strip()
    address = parse_mailbox_address(raw, mailbox_codes(hass))
    if address is None or not mailbox_routes_available(hass):
        return None
    if any(str(value or "").strip().casefold() == raw.casefold()
           for entry in entries for value in (entry.id, entry.name, entry.extension, entry.number)):
        return None
    runtime = runtime_data(hass)
    if runtime is None:
        return None
    mode, selector = address
    selection = selector if mode == "own" else ""
    if mode == "own":
        selector = source_endpoint_id
    endpoint = runtime.endpoints.resolve(selector) if selector else None
    if mode == "deposit" and (endpoint is None or not mailbox_settings(hass, endpoint.endpoint_id).get("enabled", False)):
        return RouteDecision(RouteAction.REJECT, target=raw, reason=RouteReason.TARGET_UNREACHABLE)
    if mode == "access" and endpoint is None:
        return RouteDecision(RouteAction.REJECT, target=raw, reason=RouteReason.ROUTE_NOT_FOUND)
    entry = RosterEntry(raw, name=mailbox_display_name(endpoint),
                        mailbox=MailboxDestination(MailboxMode(mode), endpoint.endpoint_id if endpoint else "", selection))
    return RouteDecision(RouteAction.VOICEMAIL, target=raw, entry=entry, reason=RouteReason.EXPLICIT_ROUTE)
