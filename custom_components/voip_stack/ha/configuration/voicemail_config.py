# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One global IVR voice configuration, independent of phone transport."""

from homeassistant.exceptions import ServiceValidationError

from ...pbx.plan.mailbox_address import MailboxCodes
from .entry import config_entry

IVR_LANGUAGES = frozenset({"en", "it", "de", "pt", "ar"})


def voice_engine(hass, identity):
    """Resolve the configured entity or legacy provider through Home Assistant."""
    from homeassistant.components import tts

    try:
        engine = tts.get_engine_instance(hass, identity)
    except KeyError:
        # TTS has not finished setting up its engine lookup.
        return None
    if isinstance(engine, tts.TextToSpeechEntity) and not engine.available:
        return None
    return engine


def prompt_languages(engine):
    return [language for language in engine.supported_languages or ()
            if language.replace("_", "-").split("-", 1)[0].lower() in IVR_LANGUAGES]


def voicemail_config(hass):
    entry = config_entry(hass)
    config = dict(entry.data.get("voicemail", {})) if entry is not None else {}
    config.pop("enabled", None)
    return config


def mailbox_codes(hass) -> MailboxCodes:
    entry = config_entry(hass)
    return MailboxCodes.from_data(entry.data if entry is not None else None)


def mailbox_routes_available(hass):
    """Keep preexisting user routes authoritative when feature codes collide."""
    from .config_validation import entry_route_mappings, mailbox_namespace_conflicts
    entry = config_entry(hass)
    return entry is not None and not mailbox_namespace_conflicts(
        entry_route_mappings(entry, entry.data))


def require_voicemail_config(hass, *, allow_silent=False):
    config = voicemail_config(hass)
    if not mailbox_routes_available(hass):
        raise ServiceValidationError("Voicemail feature codes conflict with an existing phone, contact or group")
    if not config.get("tts_entity_id") or not config.get("language"):
        if allow_silent:
            return {}
        raise ServiceValidationError("Configure the voicemail TTS voice and language in VoIP Stack settings")
    if voice_engine(hass, config["tts_entity_id"]) is None:
        if allow_silent:
            return {}
        raise ServiceValidationError("The configured voicemail TTS provider is unavailable")
    return config
