"""HA's native button service projects only live registrar blocks."""

from datetime import datetime
import time
from types import SimpleNamespace

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.translation import async_get_translations

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip import sip_registrar
from custom_components.voip_stack.ha.entities import source_blocks
from .support.ha_frontend import prepare_frontend_dependency
from .support.sip_policy import configured_registrar_policy, logged_blocks
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha


@pytest.fixture
async def blocked(phone_lab, monkeypatch):
    from custom_components import voip_stack

    lab = phone_lab
    hass = lab.hass
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source",
                                   "network", "stream", "web_rtc", "stt", "tts", "voip_stack"})
    prepare_frontend_dependency(hass)
    hass.config.language = "it"
    await async_get_translations(hass, "it", "device", {"voip_stack"})
    lab.entry.mock_state(hass, ConfigEntryState.LOADED)
    lab.registrar.enabled = True
    lab.registrar.configure_policy(configured_registrar_policy(auth_failure_threshold=1, auth_block_duration=300))
    lab.created = []
    original = source_blocks.UnbanButton.async_added_to_hass

    async def record(button):
        await original(button)
        lab.created.append(button)

    monkeypatch.setattr(source_blocks.UnbanButton, "async_added_to_hass", record)
    # A whole number of seconds keeps the expected delays exact.
    lab.clock = SimpleNamespace(now=float(int(time.monotonic())))
    clock = SimpleNamespace(monotonic=lambda: lab.clock.now, time=time.time)
    for module in (source_blocks, sip_registrar):
        monkeypatch.setattr(module, "time", clock)
    lab.timers = {}

    def schedule(_hass, delay, callback):
        handle = object()
        lab.timers[handle] = (delay, callback)
        return lambda: lab.timers.pop(handle, None)

    monkeypatch.setattr(source_blocks, "async_call_later", schedule)

    async def unload(hass, entry):
        return await hass.config_entries.async_unload_platforms(entry, ["button"])

    monkeypatch.setattr(voip_stack, "async_unload_entry", unload)
    await hass.config_entries.async_forward_entry_setups(lab.entry, ["button"])
    try:
        yield lab
    finally:
        if lab.entry.state == ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(lab.entry.entry_id)
        lab.entry.runtime_data = lab.runtime
        await hass.async_block_till_done()


def block(lab, ip):
    nonce = lab.registrar._challenge(f"UDP:{ip}")[0]
    request = sip.parse_message(sip.build_request("REGISTER", "sip:example.invalid", [
        ("Authorization", f'Digest nonce="{nonce}"'), ("Call-ID", "test"), ("CSeq", "1 REGISTER")]))
    refused = lab.registrar._failed_authentication(request, (ip, 5060), "UDP",
        sip_registrar._AuthorizationStatus.INVALID, "")
    assert (refused.status, refused.headers) == (403, (("Retry-After", "300"),))


def rows(lab):
    return [row for row in er.async_entries_for_config_entry(er.async_get(lab.hass), lab.entry.entry_id)
            if row.domain == "button" and row.platform == "voip_stack"]


async def test_device_and_admin_only_native_button(blocked, hass_admin_user, caplog):
    lab = blocked
    device = dr.async_get(lab.hass).async_get_device_by_identifier(
        ("voip_stack", f"{lab.entry.entry_id}:sip_blocks"), lab.entry.entry_id)
    assert device.name == "IP bloccati" and not rows(lab)
    ip = "192.0.2.45"
    block(lab, ip)
    await lab.hass.async_block_till_done()
    row, = rows(lab)
    assert row.device_id == device.id
    state = lab.hass.states.get(row.entity_id)
    assert "Sblocca 192.0.2.45" in state.name
    assert state.attributes["ip_address"] == ip
    assert datetime.fromisoformat(state.attributes["expires_at"]).tzinfo
    assert logged_blocks(caplog) == [(ip, 300)]

    async def press(context):
        await lab.hass.services.async_call("button", "press", {"entity_id": row.entity_id},
                                          blocking=True, context=context)

    user = await lab.hass.auth.async_create_user("Operator", group_ids=[GROUP_ID_USER])
    for context in (Context(user_id=user.id), Context()):
        with pytest.raises(Unauthorized):
            await press(context)
        assert lab.registrar.source_block_remaining(ip) == 300
    await press(Context(user_id=hass_admin_user.id))
    await lab.hass.async_block_till_done()
    assert not lab.registrar.source_block_remaining(ip)
    assert not rows(lab) and not lab.timers
    assert lab.hass.states.get(row.entity_id) is None


async def test_earliest_expiry_policy_and_unload_retire_live_buttons(blocked):
    lab = blocked
    block(lab, "192.0.2.1")
    lab.clock.now += 30
    block(lab, "2001:db8::8")
    await lab.hass.async_block_till_done()
    assert len(rows(lab)) == 2
    (delay, expire), = lab.timers.values()
    assert delay == 270
    lab.timers.clear()
    lab.clock.now += delay
    expire(None)
    await lab.hass.async_block_till_done()
    row, = rows(lab)
    assert lab.hass.states.get(row.entity_id).attributes["ip_address"] == "2001:db8::8"
    assert [timer[0] for timer in lab.timers.values()] == [30]
    lab.registrar.configure_policy(configured_registrar_policy(auth_failure_threshold=1, auth_block_duration=0))
    await lab.hass.async_block_till_done()
    assert not rows(lab) and not lab.timers
    lab.registrar.configure_policy(configured_registrar_policy(auth_failure_threshold=1, auth_block_duration=300))
    block(lab, "192.0.2.2")
    await lab.hass.async_block_till_done()
    row, = rows(lab)
    assert await lab.hass.config_entries.async_unload(lab.entry.entry_id)
    lab.entry.runtime_data = lab.runtime
    await lab.hass.async_block_till_done()
    assert not lab.registrar._block_observers and not lab.timers
    assert not rows(lab) and lab.hass.states.get(row.entity_id) is None


async def test_old_admin_press_does_not_clear_new_block_or_replacement_registrar(
    blocked, hass_admin_user, monkeypatch
):
    lab = blocked
    ip = "192.0.2.63"
    block(lab, ip)
    await lab.hass.async_block_till_done()
    previous, = lab.created
    previous.async_set_context(Context(user_id=hass_admin_user.id))
    old, = lab.registrar.active_source_blocks()
    assert lab.registrar.revoke_source_block(old)
    block(lab, ip)
    assert not lab.registrar.revoke_source_block(old)
    with pytest.raises(ServiceValidationError):
        await previous.async_press()
    await lab.hass.async_block_till_done()
    row, = rows(lab)
    assert lab.hass.states.get(row.entity_id) is not None
    assert len(lab.created) == 2 and lab.created[-1].block is not old
    assert lab.registrar.source_block_remaining(ip) == 300
    lab.created[-1].async_set_context(Context(user_id=hass_admin_user.id))
    monkeypatch.setattr(source_blocks, "sip_registrar", lambda hass: None)
    with pytest.raises(ServiceValidationError):
        await lab.created[-1].async_press()
    assert lab.registrar.source_block_remaining(ip) == 300


async def test_eviction_and_pending_add_do_not_leave_orphan_buttons(blocked, monkeypatch):
    lab = blocked
    monkeypatch.setattr(sip_registrar, "MAX_AUTH_FAILURE_SOURCES", 2)
    block(lab, "192.0.2.1")
    block(lab, "192.0.2.2")
    await lab.hass.async_block_till_done()
    block(lab, "192.0.2.3")
    await lab.hass.async_block_till_done()
    assert len(lab.timers) == 1
    assert {lab.hass.states.get(row.entity_id).attributes["ip_address"] for row in rows(lab)} == {
        "192.0.2.2", "192.0.2.3"}
    for current in lab.registrar.active_source_blocks():
        assert lab.registrar.revoke_source_block(current)
    block(lab, "192.0.2.4")
    current, = lab.registrar.active_source_blocks()
    assert lab.registrar.revoke_source_block(current)
    await lab.hass.async_block_till_done()
    assert not rows(lab) and not lab.timers


async def test_restart_discards_stale_rows_and_preserves_an_unrelated_button(blocked):
    lab = blocked
    assert await lab.hass.config_entries.async_unload(lab.entry.entry_id)
    lab.entry.runtime_data = lab.runtime
    registry = er.async_get(lab.hass)
    stale = registry.async_get_or_create("button", "voip_stack",
        f"voip_stack:{lab.entry.entry_id}:sip_block:192.0.2.1", config_entry=lab.entry)
    other = registry.async_get_or_create("button", "voip_stack", "physical_phone:desk:provision",
                                        config_entry=lab.entry)
    block(lab, "192.0.2.8")
    lab.entry.mock_state(lab.hass, ConfigEntryState.LOADED)
    await lab.hass.config_entries.async_forward_entry_setups(lab.entry, ["button"])
    await lab.hass.async_block_till_done()
    assert registry.async_get(stale.entity_id) is None
    assert registry.async_get(other.entity_id) is not None
    new, = [row for row in rows(lab) if row.entity_id != other.entity_id]
    assert lab.hass.states.get(new.entity_id).attributes["ip_address"] == "192.0.2.8"


@pytest.mark.parametrize("language", ["en", "it", "fr", "de", "ar", "pt-BR", "cs"])
async def test_device_and_button_localizations(blocked, language):
    hass = blocked.hass
    device = await async_get_translations(hass, language, "device", {"voip_stack"})
    labels = await async_get_translations(hass, language, "entity", {"voip_stack"})
    assert device["component.voip_stack.device.banned_ips.name"]
    name = labels["component.voip_stack.entity.button.sip_unban.name"]
    assert "{address}" in name and "{expires}" in name


async def test_admin_authorization_cannot_outlive_the_block(blocked, hass_admin_user, monkeypatch):
    lab = blocked
    ip = "192.0.2.31"
    # The replacement crosses 1024 s, where a floating-point deadline
    # minus the start can be slightly greater than the 300 s policy.
    lab.clock.now = 424.005
    block(lab, ip)
    await lab.hass.async_block_till_done()
    row, = rows(lab)
    old, = lab.registrar.active_source_blocks()
    original = lab.hass.auth.async_get_user

    async def authorize(user_id):
        # The old deadline passes as HA resolves the caller. A new ban of the
        # same IP already exists before the UI receives its next state change.
        lab.clock.now += 300
        assert not lab.registrar.revoke_source_block(old)
        block(lab, ip)
        return await original(user_id)

    async def stale_press(button):
        button.async_set_context(Context(user_id=hass_admin_user.id))
        with pytest.raises(ServiceValidationError):
            await button.async_press()

    button, = lab.created
    with monkeypatch.context() as scoped:
        scoped.setattr(lab.hass.auth, "async_get_user", authorize)
        await stale_press(button)
    await lab.hass.async_block_till_done()
    assert lab.registrar.source_block_remaining(ip) == 300
    replacement, = rows(lab)
    assert replacement.entity_id == row.entity_id
    assert lab.hass.states.get(row.entity_id) is not None


async def test_many_attackers_reuse_the_same_few_registry_rows(blocked):
    lab, registry = blocked, er.async_get(blocked.hass)
    before = len(registry.deleted_entities)
    for attack in range(4):
        for host in range(5):
            block(lab, f"192.0.2.{attack * 5 + host + 1}")
        await lab.hass.async_block_till_done()
        live = rows(lab)
        assert {row.entity_id for row in live} == {f"button.sip_unban_{slot}" for slot in range(1, 6)}
        assert {lab.hass.states.get(row.entity_id).attributes["ip_address"] for row in live} == {
            f"192.0.2.{attack * 5 + host + 1}" for host in range(5)}
        while lab.timers:
            handle, (delay, expire) = next(iter(lab.timers.items()))
            del lab.timers[handle]
            lab.clock.now += delay
            expire(None)
            await lab.hass.async_block_till_done()
        assert not rows(lab)
    assert len(registry.deleted_entities) - before == 5
