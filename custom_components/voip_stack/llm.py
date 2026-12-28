# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Expose the existing satellite call intents to Home Assistant's Assist LLM API."""

from homeassistant.components.llm import LLMTools
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import intent
from homeassistant.helpers.llm import LLM_API_ASSIST, IntentTool, LLMContext

from .ha.assist.assist_intents import INTENT_TYPES


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Offer registered call handlers when the request identifies its satellite."""
    if api_id != LLM_API_ASSIST:
        return None
    from .ha.assist.assist_call_tools import call_for_context, current_call_tools
    if call_tools := current_call_tools(hass, llm_context.context):
        return LLMTools(tools=call_tools, prompt=(
            "You are speaking to an internal caller over the phone. Handle normal Assist requests as usual. "
            "For a phone request, transfer the current call to connect someone, check phone availability "
            "without calling for a status question, or connect to voicemail to leave a message. "
            "A queue or mobile forwarding change applies only to the caller. "
            "Use the caller's language. Never ask for a Call-ID. Report only confirmed results."))
    if not llm_context.device_id or call_for_context(hass, llm_context.context) is not None:
        return None

    tools = [
        IntentTool(handler.intent_type, handler)
        for handler in intent.async_get(hass)
        if handler.intent_type in INTENT_TYPES
    ]
    if not tools:
        return None

    return LLMTools(
        tools=tools,
        prompt=(
            "Use VoipCall to make a real phone call from the voice satellite "
            "that heard the request. Pass the requested contact, area or phone "
            "number as target. For a message use VoipLeaveMessage. For phone availability check "
            "VoipAvailability without calling. Queue and forwarding changes apply only to this phone. "
            "Never simulate a call or use an announcement. Report only confirmed results."
        ),
    )
