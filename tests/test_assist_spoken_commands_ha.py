"""Run real HA sentence matching and check the phone action behind the answer."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.conversation.agent_manager import async_converse
from homeassistant.core import Context
from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, ToolInput
from homeassistant.setup import async_setup_component

from custom_components.voip_stack.ha.assist import assist_intents
from custom_components.voip_stack.llm import async_get_tools
from custom_components.voip_stack.pbx.account.phone_policy import DestinationKind
from .test_assist_intent_responses_ha import EXAMPLES
from .test_assist_mobile_commands_ha import _linked, _policy, book_lab as book_lab, lab as lab
from .test_assist_queue_commands_ha import (
    custom_integration_path as custom_integration_path, managed as managed, phone_lab as phone_lab, team as team,
)

pytestmark = pytest.mark.ha


async def setup_language(hass, monkeypatch, tmp_path, account, language="it"):
    hass.config.config_dir = str(tmp_path)
    target = Path(hass.config.path("custom_sentences", language, "voip_stack.yaml"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes((EXAMPLES / language / "voip_stack.yaml").read_bytes())
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    assist_intents.async_register_assist_intents(hass)
    monkeypatch.setattr(assist_intents, "_voip_devices", AsyncMock(return_value=[
        {"device_id": "satellite", "account_device_id": account, "name": "Office"}]))


async def ask(hass, text, context, language="it"):
    result = await async_converse(hass, text, None, context, language=language, device_id="satellite")
    assert result.response.error_code is None, (text, result.response.as_dict())
    return result.response.speech["plain"]["speech"]


async def test_spoken_queue_state_and_llm_share_one_membership(team, hass_admin_user, tmp_path, monkeypatch):
    await setup_language(team.hass, monkeypatch, tmp_path, team.account)
    context = Context(user_id=hass_admin_user.id)

    def state():
        return team.manager.agent_states[team.queue.queue_id]

    other = state()["other"]
    for phrase, expected, fragment in [
        ("Mi slogghi dalla coda contabilità", "logged_out", "fuori"),
        ("Stato della coda contabilità", "logged_out", "fuori"),
        ("Mi logghi nella coda contabilità", "available", "in servizio"),
        ("Mettimi in pausa nella coda contabilità", "paused", "in pausa"),
        ("Riprendi la coda contabilità", "available", "in servizio"),
    ]:
        answer = await ask(team.hass, phrase, context)
        assert fragment in answer and "Contabilità" in answer
        assert state()[team.identity] == expected and state()["other"] == other
    llm = LLMContext(platform="conversation", context=context, language="it",
                     assistant="conversation", device_id="satellite")
    api = async_get_tools(team.hass, llm, LLM_API_ASSIST)
    tool = next(t for t in api.tools if t.name == "voip_stack__VoipQueue")
    args = {"queue": "0041", "operation": "logout"}
    for request in (args, {**args, "member": "other"}):
        denied = await tool.async_call(team.hass, ToolInput(tool.name, request), llm)
        assert denied.data["response_type"] == "error"
        assert state()[team.identity] == "available" and state()["other"] == other
    result = await tool.async_call(team.hass, ToolInput(tool.name, tool.parameters({**args, "member": "self"})), llm)
    assert result.data["response_type"] == "action_done"
    assert state()[team.identity] == "logged_out" and state()["other"] == other


@pytest.mark.parametrize(("language", "text"), [
    ("it", "Mi slogghi dalla coda contabilità"),
    ("en", "Log me out of queue 0041"),
    ("fr", "Déconnecte-moi de la file d'attente 0041"),
    ("de", "Melde mich aus der Warteschlange 0041 ab"),
    ("cs", "Odhlas mě z fronty 0041"),
    ("ar", "سجل خروجي من طابور ٠٠٤١"),
])
async def test_localized_logout_resolves_the_queue_and_preserves_leading_zeros(
    team, hass_admin_user, tmp_path, monkeypatch, language, text,
):
    await setup_language(team.hass, monkeypatch, tmp_path, team.account, language)
    answer = await ask(team.hass, text, Context(user_id=hass_admin_user.id), language)
    assert "Contabilità" in answer
    assert team.manager.agent_states[team.queue.queue_id][team.identity] == "logged_out"


async def test_mobile_fallback_by_voice_only_updates_the_requested_rule(book_lab, tmp_path, monkeypatch):
    row, cell = _linked(book_lab)
    hass = book_lab.hass
    book_lab.runtime.endpoints.update("bedroom1", account_device_id="account-device", device_id="satellite")
    await setup_language(hass, monkeypatch, tmp_path, "account-device")
    for condition, phrase, fragment in [
        ("unavailable", "il fallback sul mio numero di cellulare", "raggiungibile"),
        ("no_answer", "la deviazione sul cellulare se non rispondo", "non rispondi"),
        ("busy", "la deviazione sul cellulare se sono occupato", "occupato"),
        ("always", "la deviazione di tutte le chiamate sul cellulare", "tutte le chiamate"),
    ]:
        for verb, enabled in (("mi abiliti", True), ("mi disabiliti", False)):
            answer = await ask(hass, verb + " " + phrase, Context())
            assert fragment in answer and cell.raw not in answer and cell.number_id not in answer
            actual = getattr(_policy(book_lab, row), condition)
            if enabled:
                assert actual.kind is DestinationKind.MOBILE and actual.target == cell.number_id
            else:
                assert actual is None
