"""HA can remember an announced telephone without reviving its provisioning grant."""

import asyncio
import time
from unittest.mock import AsyncMock

from homeassistant.config_entries import SOURCE_DHCP, SOURCE_IGNORE
from homeassistant.helpers.storage import Store
import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.configuration.physical_phone import physical_phone_records
from custom_components.voip_stack.ha.device.physical_phone_discovery import PhoneDiscovery

from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab
from .test_physical_phone_dhcp_ha import HOST, info, native_cache, proposals
from .test_physical_phone_flow_ha import physical_flow as physical_flow
from .test_physical_phone_pnp_ha import adopt_candidate

pytestmark = pytest.mark.ha
MAC = "0c383e000001"
MOVED = "192.168.10.68"


def storage(lab):
    return Store(lab.hass, 1, f"voip_stack.phone_discovery.{lab.entry.entry_id}")


async def announce(lab, host=HOST, mac=MAC, model="X3U Pro"):
    uri = f"sip:MAC{mac}@224.0.1.75"
    request = sip.SipMessage(method="SUBSCRIBE", uri=uri, headers=(
        ("From", f"<{uri}>;tag=one"), ("Contact", f"<sip:{host}:5060>"),
        ("Event", f'ua-profile;vendor="Fanvil";model="{model}"')))
    result = await lab.runtime.phone_discovery.handle(request, (host, 5060), "UDP")
    assert result.follow_up is None
    return result.status


async def restart(lab):
    if old := lab.runtime.phone_discovery:
        await old.async_close()
    lab.runtime.phone_discovery = collector = PhoneDiscovery(lab.hass, lab.entry)
    await collector.async_start()
    await lab.hass.async_block_till_done()
    return collector


@pytest.fixture
async def hints(physical_flow, monkeypatch):
    lab = physical_flow.lab
    lab.catalog = physical_flow.catalog
    monkeypatch.setattr(PhoneDiscovery, "_async_start_owned", AsyncMock())
    await restart(lab)
    yield lab
    if lab.runtime.phone_discovery is not None:
        await lab.runtime.phone_discovery.async_close()
    lab.runtime.phone_discovery = None


async def test_restored_hint_has_no_draft_or_delivery_grant_and_accepts_a_new_address(hints):
    lab = hints
    assert await announce(lab) == 200
    await lab.hass.async_block_till_done()
    current = lab.runtime.phone_discovery.candidates[MAC]
    current.setup_data()
    original_id = current.flow_id
    owner = await restart(lab)
    candidate = owner.candidates[MAC]
    row = (await storage(lab).async_load())[MAC]
    assert set(row) == {"host", "model", "vendor", "seen"}
    assert row["host"] == HOST and row["model"] == "X3U Pro"
    assert candidate.flow_id and candidate.flow_id != original_id
    assert not candidate.token and not candidate.phone_id and not candidate.native_subentry and not candidate.pnp_host
    flow = lab.hass.config_entries.flow
    blocked = await flow.async_configure(candidate.flow_id, {})
    assert blocked["step_id"] == "phone_discovered" and blocked["errors"]["base"] == "phone_discovery_waiting"
    assert not candidate.token and not lab.catalog.calls
    assert await announce(lab, MOVED) == 200
    assert await announce(lab, HOST) == 403
    await lab.hass.async_block_till_done()
    assert len(proposals(lab)) == 1
    editor = await flow.async_configure(candidate.flow_id, {})
    assert editor["step_id"] == "phone_user" and candidate.token != current.token
    assert candidate.host == candidate.pnp_host == MOVED
    assert await announce(lab, MOVED, model="Other") == 200
    await lab.hass.async_block_till_done()
    assert flow.async_get(candidate.flow_id)["step_id"] == "phone_user"


@pytest.mark.parametrize("lease", ["moved", "ambiguous", "removed"])
async def test_restored_hint_requires_a_unique_current_dhcp_lease_at_final_save(hints, monkeypatch, lease):
    from homeassistant.components import dhcp

    lab = hints
    assert await announce(lab) == 200
    owner = await restart(lab)
    native_cache(lab)
    leases = [info(ip=MOVED, hostname="other", macaddress=MAC)]
    monkeypatch.setattr(dhcp, "async_discovered_service_info", lambda _hass: leases)
    candidate = owner.candidates[MAC]
    flow = lab.hass.config_entries.flow
    editor = await flow.async_configure(candidate.flow_id, {})
    assert editor["step_id"] == "phone_user" and not candidate.pnp_host and candidate.host == MOVED
    if lease == "moved":
        leases[:] = [info(ip=HOST, hostname="other", macaddress=MAC)]
    elif lease == "ambiguous":
        leases.append(info(ip=MOVED, macaddress="001122334455"))
    else:
        leases.clear()
    result = await flow.async_configure(candidate.flow_id, editor["data_schema"]({}))
    assert result["reason"] == "phone_discovery_expired"
    assert not physical_phone_records(lab.entry)


async def test_native_dhcp_title_is_refined_once_for_the_open_discovery_list(hints):
    lab = hints
    flow = lab.hass.config_entries.flow
    result = await flow.async_init("voip_stack", context={"source": SOURCE_DHCP},
        data=info(hostname="X3U", macaddress=MAC))
    assert result["step_id"] == "phone_discovered"
    events = []
    unsubscribe = flow.async_subscribe_flow(lambda operation, identity: events.append((operation, identity)))
    try:
        assert await announce(lab) == 200
        await lab.hass.async_block_till_done()
        [proposal] = proposals(lab)
        assert events == [("removed", result["flow_id"]), ("added", proposal["flow_id"])]
        assert await announce(lab) == 200
        await lab.hass.async_block_till_done()
        assert len(events) == 2
    finally:
        unsubscribe()
    assert proposal["context"]["title_placeholders"]["name"] == "Fanvil X3U Pro"
    lab.runtime.phone_discovery.observe_dhcp(info(hostname="X3U", macaddress=MAC))
    assert lab.runtime.phone_discovery.candidates[MAC].model == "X3U Pro"


async def test_live_announcement_does_not_replace_a_preview_opened_by_the_user(hints):
    lab = hints
    flow = lab.hass.config_entries.flow
    shown = await flow.async_init("voip_stack", context={"source": SOURCE_DHCP},
        data=info(hostname="X3U", macaddress=MAC))
    opened = await flow.async_configure(shown["flow_id"])
    assert opened["step_id"] == "phone_discovered"
    assert await announce(lab) == 200
    await lab.hass.async_block_till_done()
    [proposal] = proposals(lab)
    assert proposal["flow_id"] == shown["flow_id"]
    updated = await flow.async_configure(shown["flow_id"])
    assert updated["description_placeholders"]["model"] == "X3U Pro"


@pytest.mark.parametrize("selection", ["refresh", "submitted", "custom"])
async def test_live_model_refines_an_open_family_picker_without_overwriting_edits(hints, selection):
    lab = hints
    flow = lab.hass.config_entries.flow
    shown = await flow.async_init("voip_stack", context={"source": SOURCE_DHCP},
        data=info(hostname="X3U", macaddress=MAC))
    editor = await flow.async_configure(shown["flow_id"], {})
    assert editor["step_id"] == "phone_user"
    values = editor["data_schema"]({"profile_id": "fanvil/x3u-pro"})
    assert values["name"] == "Fanvil X3U / X3U Pro"
    if selection == "custom":
        values.update(name="Lobby", profile_id="fanvil/x3u")
    candidate = lab.runtime.phone_discovery.candidates[MAC]
    original = candidate.native_subentry
    assert await announce(lab) == 200
    await lab.hass.async_block_till_done()
    assert candidate.native_subentry is original and candidate.flow_id == editor["flow_id"]
    if selection == "refresh":
        refreshed = await flow.async_configure(editor["flow_id"])
        values = refreshed["data_schema"]({})
        assert values["profile_id"] == "fanvil/x3u-pro" and values["name"] == "Fanvil X3U Pro"
    result = await flow.async_configure(editor["flow_id"], values)
    assert result["reason"] == "phone_configured"
    saved, = physical_phone_records(lab.entry).values()
    assert saved["name"] == ("Lobby" if selection == "custom" else "Fanvil X3U Pro")
    assert saved["profile_id"] == ("fanvil/x3u" if selection == "custom" else "fanvil/x3u-pro")
    assert saved["phone_id"] == original.subentry_id and not saved.get("pnp_enrollment")


async def test_restore_discards_expired_ignored_adopted_and_malformed_rows(hints):
    lab = hints
    assert await announce(lab) == 200
    await lab.hass.async_block_till_done()
    adopt_candidate(lab.hass, lab.entry, lab.runtime.phone_discovery.candidates[MAC], "Fanvil")
    if lab.runtime.phone_discovery is not None:
        await lab.runtime.phone_discovery.async_close()
    await lab.hass.config_entries.flow.async_init("voip_stack", context={"source": SOURCE_IGNORE},
        data={"unique_id": "physical_phone:0c383e000002", "title": "Ignored phone"})
    now = time.time()
    row = {"seen": now - 85000, "host": HOST, "model": "X3U Pro", "vendor": "Fanvil"}
    await storage(lab).async_save({MAC: row, "0c383e000002": row, "0c383e000003": dict(row, seen=now - 86401),
        "0c383e000004": dict(row, seen=now + 3600), "0c383e000005": dict(row, host="8.8.8.8"),
        "0c383e000006": row, "invalid": 2})
    collector = await restart(lab)
    assert list(collector.candidates) == ["0c383e000006"] and len(proposals(lab)) == 1
    assert time.monotonic() - collector.candidates["0c383e000006"].seen >= 85000
    await collector.async_close()
    assert await storage(lab).async_load() == {"0c383e000006": row}


async def test_close_while_restoring_does_not_publish_a_late_flow(hints, monkeypatch):
    lab = hints
    if lab.runtime.phone_discovery is not None:
        await lab.runtime.phone_discovery.async_close()
    collector = lab.runtime.phone_discovery = PhoneDiscovery(lab.hass, lab.entry)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        entered.set()
        await release.wait()
        return {MAC: {"seen": time.time(), "host": HOST, "model": "X3U Pro", "vendor": "Fanvil"}}

    monkeypatch.setattr(collector.store, "async_load", delayed)
    task = lab.hass.async_create_task(collector.async_start())
    await asyncio.wait_for(entered.wait(), 2)
    await collector.async_close()
    release.set()
    await task
    await lab.hass.async_block_till_done()
    assert not collector.candidates and not proposals(lab)


async def test_restored_hint_can_be_adopted_with_a_current_dhcp_lease_but_no_delivery_authority(hints):
    lab = hints
    assert await announce(lab) == 200
    await lab.hass.async_block_till_done()
    watcher = native_cache(lab)
    watcher.async_process_client(MOVED, "X3U", MAC)
    collector = await restart(lab)
    [proposal] = proposals(lab)
    assert proposal["context"]["title_placeholders"]["name"] == "Fanvil X3U Pro"
    flow = lab.hass.config_entries.flow
    editor = await flow.async_configure(proposal["flow_id"], {})
    assert editor["step_id"] == "phone_user"
    result = await flow.async_configure(editor["flow_id"], editor["data_schema"]({}))
    assert result["reason"] == "phone_configured"
    [saved] = physical_phone_records(lab.entry).values()
    assert saved["profile_id"] == "fanvil/x3u-pro"
    assert not saved.get("pnp_enrollment") and not saved["host"]
    assert not collector.candidates[MAC].pnp_host
    assert await announce(lab, MOVED) == 200
    await collector.async_close()
    assert not await storage(lab).async_load()


async def test_live_announcement_wins_during_restore_and_disabled_discovery_does_no_io(hints, monkeypatch):
    lab = hints
    if lab.runtime.phone_discovery is not None:
        await lab.runtime.phone_discovery.async_close()
    collector = lab.runtime.phone_discovery = PhoneDiscovery(lab.hass, lab.entry)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        entered.set()
        await release.wait()
        return {MAC: {"seen": time.time() - 240, "host": HOST, "model": "Old", "vendor": "Fanvil"}}

    monkeypatch.setattr(collector.store, "async_load", delayed)
    task = lab.hass.async_create_task(collector.async_start())
    await asyncio.wait_for(entered.wait(), 2)
    assert await announce(lab, MOVED) == 200
    release.set()
    await task
    await lab.hass.async_block_till_done()
    [proposal] = proposals(lab)
    assert proposal["context"]["title_placeholders"]["name"] == "Fanvil X3U Pro"
    assert collector.candidates[MAC].pnp_host == MOVED
    await collector.async_close()
    assert (await storage(lab).async_load())[MAC]["host"] == MOVED
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"discovery_enabled": False}})
    collector = lab.runtime.phone_discovery = PhoneDiscovery(lab.hass, lab.entry)
    load = AsyncMock()
    monkeypatch.setattr(collector.store, "async_load", load)
    await collector.async_start()
    load.assert_not_awaited()
    assert not proposals(lab) and not collector.candidates


async def test_restored_inventory_is_bounded_and_uninstall_cancels_pending_writes(hints, monkeypatch):
    from datetime import timedelta
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant.common import async_fire_time_changed_exact
    from custom_components.voip_stack.ha.composition.integration import async_remove_entry

    lab = hints
    if lab.runtime.phone_discovery is not None:
        await lab.runtime.phone_discovery.async_close()
    row = {"seen": time.time(), "host": HOST, "model": "X3U Pro", "vendor": "Fanvil"}
    await storage(lab).async_save({f"0c383e{n:06x}": row for n in range(70)})
    monkeypatch.setattr(PhoneDiscovery, "_start_flow", AsyncMock())
    collector = await restart(lab)
    assert len(collector.candidates) == 64
    assert await announce(lab, mac="0c383effffff") == 503
    assert await announce(lab) == 200
    await async_remove_entry(lab.hass, lab.entry)
    assert collector._closed and not collector.candidates and lab.runtime.phone_discovery is None
    async_fire_time_changed_exact(lab.hass, dt_util.utcnow() + timedelta(seconds=10))
    await lab.hass.async_block_till_done()
    assert not await storage(lab).async_load()
