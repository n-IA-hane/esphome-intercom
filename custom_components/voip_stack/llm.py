# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Expose the existing satellite call intents to Home Assistant's Assist LLM API."""

from homeassistant.components.llm import LLMTools
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import intent
from homeassistant.helpers.llm import LLM_API_ASSIST, IntentTool, LLMContext, ToolAnnotations

from .ha import DOMAIN
from .ha.assist.assist_intents import (
    INTENT_AVAILABILITY, INTENT_CALL, INTENT_FIND_CONTACT, INTENT_MESSAGE, INTENT_QUEUE, INTENT_TYPES,
)

_PREFIX = f"{DOMAIN}__"
_LOOKUP = ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Offer registered call handlers when the request identifies its satellite."""
    if api_id != LLM_API_ASSIST:
        return None
    from .ha.assist.assist_call_tools import call_for_context, current_call_tools
    if call_tools := current_call_tools(hass, llm_context.context):
        # These tools are created for this invocation. Only the shared HA
        # registry needs a namespace. The receptionist uses its own API.
        for tool in call_tools:
            tool.name = _PREFIX + tool.name
        return LLMTools(tools=call_tools, prompt=(
            "You are speaking to an internal caller over the phone. Handle normal Assist requests as usual. "
            "For a phone request, transfer the current call to connect someone, check phone availability "
            "without calling for a status question, or connect to voicemail to leave a message. "
            "A queue or mobile forwarding change applies only to the caller. "
            "Use the caller's language. Never ask for a Call-ID. Report only confirmed results."))
    if call_for_context(hass, llm_context.context) is not None:
        return None

    # A text chat has no phone of its own. It can only search the phonebook.
    offered = INTENT_TYPES if llm_context.device_id else (INTENT_FIND_CONTACT,)
    tools = []
    for handler in intent.async_get(hass):
        if handler.intent_type not in offered:
            continue
        lookup = {"annotations": _LOOKUP} if handler.intent_type == INTENT_FIND_CONTACT else {}
        tool = IntentTool(_PREFIX + handler.intent_type, handler, integration=DOMAIN, **lookup)
        if handler.intent_type == INTENT_QUEUE:
            import probatio
            from .ha.assist.account_commands import QUEUE_TOOL_PARAMETERS
            tool.parameters = probatio.Schema(QUEUE_TOOL_PARAMETERS)
        tools.append(tool)
    if not tools:
        return None
    if not llm_context.device_id:
        return LLMTools(tools=tools)

    return LLMTools(
        tools=tools,
        prompt=(
            f"Use {_PREFIX}{INTENT_CALL} to make a real phone call from the voice satellite "
            "that heard the request. Pass the requested contact, area or phone "
            f"number as target. For a message use {_PREFIX}{INTENT_MESSAGE}. For phone availability check "
            f"{_PREFIX}{INTENT_AVAILABILITY} without calling. Queue and forwarding changes apply only to this phone. "
            "Never simulate a call or use an announcement. Report only confirmed results."
        ),
    )
