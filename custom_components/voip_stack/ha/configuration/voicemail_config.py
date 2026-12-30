# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One global IVR voice configuration, independent of phone transport."""

from homeassistant.exceptions import ServiceValidationError

from ...pbx.plan.feature_address import FeatureCodes
from .entry import config_entry

DEFAULT_GREETINGS = {
    "en": "Please leave your message after the tone.",
    "it": "Lascia il tuo messaggio dopo il segnale acustico.",
    "de": "Bitte hinterlassen Sie Ihre Nachricht nach dem Signalton.",
    "pt": "Deixe sua mensagem após o sinal.",
    "ar": "يرجى ترك رسالتك بعد سماع النغمة.",
}
IVR_LANGUAGES = frozenset(DEFAULT_GREETINGS)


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


def transcription_provider(hass, entity_id, language):
    """Use Home Assistant's configured STT entity and supported PCM contract."""
    from homeassistant.components import stt

    engine = (stt.async_get_speech_to_text_entity(hass, entity_id)
              if stt.DATA_COMPONENT in hass.data else None)
    if engine is None or not engine.available:
        raise ServiceValidationError("The selected speech-to-text entity is unavailable")
    metadata = stt.SpeechMetadata(
        language=language, format=stt.AudioFormats.WAV, codec=stt.AudioCodecs.PCM,
        bit_rate=stt.AudioBitRates.BITRATE_16, sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
        channel=stt.AudioChannels.CHANNEL_MONO,
    )
    if not engine.check_metadata(metadata):
        raise ServiceValidationError("The speech-to-text entity must support the selected language and 16 kHz mono PCM")
    return engine, metadata


def prompt_languages(engine):
    return [language for language in engine.supported_languages or ()
            if language.replace("_", "-").split("-", 1)[0].lower() in IVR_LANGUAGES]


def voicemail_config(hass):
    entry = config_entry(hass)
    config = dict(entry.data.get("voicemail", {})) if entry is not None else {}
    config.pop("enabled", None)
    return config


def mailbox_codes(hass) -> FeatureCodes:
    entry = config_entry(hass)
    return FeatureCodes.from_data(entry.data if entry is not None else None)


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
