"""Discover an unassigned X3U Pro and retrieve its configured lines over local UDP and HTTP."""

import asyncio
import ipaddress
from unittest.mock import AsyncMock
from xml.etree import ElementTree

from aiohttp import ClientSession, TCPConnector
from homeassistant.components import network
from homeassistant.setup import async_setup_component
from ifaddr import get_adapters as get_host_adapters
import pytest

from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.ha.composition.physical_phone_runtime import async_reconcile_physical_phone_runtime
from custom_components.voip_stack.ha.configuration.physical_phone import physical_phone_records
from custom_components.voip_stack.ha.runtime.entry import integration_services

from .support.ha_frontend import prepare_frontend_dependency
from .test_fanvil_blf_pickup_wire_ha import _catalog
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab
from .test_physical_phone_dhcp_ha import native_cache
from .test_physical_phone_flow_ha import (
    PROFILE, bindings, physical_flow as physical_flow, physical_record, reconfigure, submit,
)
from .test_physical_phone_pnp_ha import Peer, assert_no_notify, pnp_listener as pnp_listener, pnp_request
from .test_physical_phone_runtime_ha import (
    disable_http_server as disable_http_server, hass_config_dir as hass_config_dir, hass_storage as hass_storage,
)

pytestmark = pytest.mark.ha
MAC = "0c383e000001"


@pytest.mark.parametrize(("dhcp_first", "announce_first", "separate", "later"), [
    (True, False, False, False), (True, True, False, False), (True, True, True, False),
    (False, True, False, False), (True, True, False, True), (True, False, True, True),
])
@pytest.mark.parametrize("disable_http_server", [True], indirect=True)
async def test_unassigned_fanvil_announces_before_setup_and_downloads_selected_line_and_keys(
    pnp_listener, request, monkeypatch, unused_tcp_port, disable_http_server, dhcp_first, announce_first, separate, later,
):
    lab = pnp_listener
    hass, entry = lab.hass, lab.entry
    profile, templates = await hass.async_add_executor_job(_catalog)
    # Bind the test handset to our own private IP. Both sockets terminate on this host.
    try:
        adapters = get_host_adapters()
    except PermissionError:
        pytest.skip("This runner cannot enumerate a local private IPv4 interface")
    interfaces = (ipaddress.ip_interface(f"{a.ip}/{a.network_prefix}")
                  for adapter in adapters for a in adapter.ips if a.is_IPv4)
    local = next((i for i in interfaces if i.ip.is_private and not i.ip.is_loopback and i.network.prefixlen <= 29), None)
    if local is None:
        pytest.skip("The LAN download check needs a private IPv4 address")
    source = str(local.ip)
    ha_address = next(str(ip) for ip in local.network.hosts() if ip != local.ip)
    monkeypatch.setattr(network, "async_get_adapters", AsyncMock(return_value=[{"enabled": True,
        "ipv4": [{"address": ha_address, "network_prefix": local.network.prefixlen}]}]))
    monkeypatch.setattr(network, "async_get_source_ip", AsyncMock(return_value="127.0.0.1"))
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    monkeypatch.setattr("custom_components.voip_stack.ha.device.physical_phone_discovery.PNP_PORT", 0 if separate else listener[1])
    origin = f"http://127.0.0.1:{unused_tcp_port}"
    assert await async_setup_component(hass, "http", {
        "http": {"server_host": ["127.0.0.1"], "server_port": unused_tcp_port}})
    await hass.http.start()
    transport, peer = await hass.loop.create_datagram_endpoint(lambda: Peer(MAC), local_addr=(source, 0))

    async def announce(call_id):
        transport.sendto(pnp_request(peer, call_id, "Fanvil"), listener)
        response = await peer.response(call_id, method="SUBSCRIBE")
        assert response.status_code == 200 and not response.body

    try:
        hass.config.components.update({"assist_pipeline", "ffmpeg", "lovelace", "media_source", "network"})
        prepare_frontend_dependency(hass)
        hass.config_entries.async_update_entry(entry, data={**entry.data,
            "phone_provisioning": {"enabled": False, "discovery_enabled": True}})
        if dhcp_first:
            native_cache(lab).async_process_client(source, "X3U", MAC)
        await async_reconcile_physical_phone_runtime(hass, entry)
        if separate:
            listener = ("127.0.0.1", lab.runtime.phone_discovery._transport.get_extra_info("sockname")[1])
        if dhcp_first:
            await hass.async_block_till_done()
            family, = hass.config_entries.flow.async_progress_by_handler("voip_stack")
            assert family["context"]["title_placeholders"]["name"] == "Fanvil X3U / X3U Pro"
        registrar = integration_services(hass).get("registrar")
        assert not registrar.accounts and not registrar.registrations and not physical_phone_records(entry)
        if announce_first:
            await announce("unconfigured")
        await assert_no_notify(peer)
        await hass.async_block_till_done()
        flow = hass.config_entries.flow
        [proposal] = flow.async_progress_by_handler("voip_stack")
        assert proposal["step_id"] == "phone_discovered"
        assert proposal["context"]["title_placeholders"]["name"] == (
            "Fanvil X3U Pro" if announce_first else "Fanvil X3U / X3U Pro")
        candidate = lab.runtime.phone_discovery.candidates[MAC]
        assert not candidate.token and not candidate.native_subentry
        assert lab.runtime.physical_phones is None

        # Create the fixture's SIP accounts only after the announcement, then use
        # HA's native discovery and subentry editors with the verified catalog bundle.
        state = request.getfixturevalue("physical_flow")
        state.catalog.profiles[PROFILE] = (profile, templates)
        state.catalog.manifest["profiles"] = [profile]
        registrar.enabled = True
        registrar.update_accounts([SipAccount(row.data["username"], row.data["name"], row.data["password"])
                                   for row in entry.subentries.values() if row.subentry_type == "phone"])
        hass.config_entries.async_update_entry(entry, data={**entry.data, "phone_provisioning": {
            "enabled": True, "discovery_enabled": True, "allow_insecure_http": True, "base_url": origin}})
        await async_reconcile_physical_phone_runtime(hass, entry)
        editor = await flow.async_configure(proposal["flow_id"], {})
        assert editor["step_id"] == "phone_user"
        values = editor["data_schema"]({} if announce_first else {"profile_id": PROFILE})
        assert values["profile_id"] == PROFILE
        if dhcp_first:
            assert not values.get("host") and not values.get("advanced", {}).get("host")
            if not later:
                values["account_device"] = state.lab.runtime.endpoints.get("481").device_id
        adopted = await flow.async_configure(editor["flow_id"], values)
        assert adopted["reason"] == "phone_configured"
        record = physical_record(state)
        assert record.data["mac"] == MAC
        assert [line["endpoint_id"] for line in record.data["lines"]] == (["481"] if dhcp_first and not later else [])
        immediate = announce_first and dhcp_first and not later
        if later:
            await lab.runtime.physical_phones.async_reconcile()
            await hass.async_block_till_done()
            await announce("awaiting-line")
            await assert_no_notify(peer)
        if immediate:
            manager = lab.runtime.physical_phones
            await manager.async_reconcile()
            await hass.async_block_till_done()
            notify = await asyncio.wait_for(peer.notifies.get(), 3)
            assert notify.header("Call-ID") == "unconfigured"
            assert notify.body == f"{origin}/api/voip/".encode()
            async with ClientSession(connector=TCPConnector(local_addr=(source, 0))) as client:
                async with client.get(notify.body.decode() + MAC + ".cfg") as response:
                    assert response.status == 200
                    assert ElementTree.fromstring(await response.read()).findtext("sip/line/RegisterUser") == "481"
        settings = await reconfigure(state, "bindings")
        saved = await submit(state, settings, bindings(keys=[
            {"slot": "1", "line": "1", "function": "line", "label": "Reception"},
            {"slot": "2", "line": "1", "function": "blf", "target": "482", "label": "Office"},
        ]))
        assert saved["reason"] == "reconfigure_successful"
        manager = lab.runtime.physical_phones
        await manager.async_reconcile()
        await hass.async_block_till_done()
        assert manager.states[candidate.phone_id]["state"] == "ready"
        if not announce_first and not later:
            assert not candidate.pnp_host
            assert physical_record(state).data.get("pnp_enrollment")
            wrong = pnp_request(peer, "wrong", "Fanvil").replace(b'model="X3U Pro"', b'model="X3U"')
            transport.sendto(wrong, listener)
            assert (await peer.response("wrong", method="SUBSCRIBE")).status_code == 200
            await assert_no_notify(peer)
        # A live subscription plus matching DHCP should be completed immediately.
        if not immediate:
            if not later:
                await announce("adopted")
            notify = await asyncio.wait_for(peer.notifies.get(), 3)
        else:
            await assert_no_notify(peer)
        assert notify.header("Call-ID") == ("unconfigured" if immediate else "awaiting-line" if later else "adopted")
        assert notify.header("Content-Type") == "application/url"
        assert notify.body == f"{origin}/api/voip/".encode()
        url = notify.body.decode() + MAC + ".cfg"
        async with ClientSession(connector=TCPConnector(local_addr=(source, 0))) as client:
            # Receiving a URL does not establish a current MAC/IP association.
            if not dhcp_first:
                async with client.get(url) as denied:
                    assert denied.status == 404
                native_cache(lab).async_process_client(source, "X3U", MAC)
            async with client.get(url) as response:
                assert response.status == 200 and response.content_type == "application/xml"
                body = ElementTree.fromstring(await response.read())
        assert body.tag == "sysConf"
        [line] = body.findall("sip/line")
        assert line.get("index") == "1" and line.findtext("EnableReg") == "1"
        assert line.findtext("RegisterUser") == line.findtext("PhoneNumber") == "481"
        assert line.findtext("RegisterPort") == str(lab.runtime.transport_config["sip_port"])
        keys = body.findall("dsskey/dssSide/Fkey")
        assert [(key.get("index"), key.findtext("Title"), key.findtext("Value")) for key in keys] == [
            ("1", "Reception", "SIP1"), ("2", "Office", "482@1/bcpickup+482")]
        assert manager.states[candidate.phone_id]["state"] == "downloaded"
        # Move the BLF above the line using the same rows the native editor rendered.
        form = await reconfigure(state, "bindings")
        reordered = form["data_schema"]({})
        reordered["keys"].reverse()
        result = await hass.config_entries.subentries.async_configure(form["flow_id"], reordered)
        assert result["reason"] == "reconfigure_successful"
        await manager.async_reconcile()
        await hass.async_block_till_done()
        if not announce_first:
            assert physical_record(state).data["pnp_enrollment"] == {}
            await hass.services.async_call("voip_stack", "provision_phone",
                {"phone_id": candidate.phone_id}, blocking=True)
            await hass.async_block_till_done()
        await announce("reordered")
        update = await asyncio.wait_for(peer.notifies.get(), 3)
        assert update.body == notify.body
        async with ClientSession(connector=TCPConnector(local_addr=(source, 0))) as client:
            async with client.get(url) as response:
                assert response.status == 200
                body = ElementTree.fromstring(await response.read())
        assert body.findtext("sip/line/RegisterUser") == "481"
        assert [(key.get("index"), key.findtext("Value")) for key in body.findall("dsskey/dssSide/Fkey")] == [
            ("1", "482@1/bcpickup+482"), ("2", "SIP1")]
        if later and announce_first:
            # Clearing the last managed line is an explicit update, unlike
            # discovering a new phone before a line has ever been assigned.
            form = await reconfigure(state, "bindings")
            reset = await submit(state, form, bindings(lines=[], keys=[]))
            assert reset["reason"] == "reconfigure_successful"
            await manager.async_reconcile()
            await hass.async_block_till_done()
            assert not physical_record(state).data["lines"]
            await announce("clear-line")
            clear = await asyncio.wait_for(peer.notifies.get(), 3)
            assert clear.header("Call-ID") == "clear-line" and clear.body == notify.body
            async with ClientSession(connector=TCPConnector(local_addr=(source, 0))) as client:
                async with client.get(url) as response:
                    assert response.status == 200
                    body = ElementTree.fromstring(await response.read())
            retired, = body.findall("sip/line")
            assert retired.get("index") == "1" and retired.findtext("EnableReg") == "0"
            assert not retired.findtext("RegisterUser") and not retired.findtext("Password")
        assert not registrar.registrations and not lab.calls.sessions
    finally:
        transport.close()
        await hass.http.stop()
