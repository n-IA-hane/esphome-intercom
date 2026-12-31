"""Use Home Assistant's DHCP matcher and native editor with the verified Fanvil catalog."""

import json
import os
from pathlib import Path

from homeassistant.config_entries import SOURCE_DHCP
from homeassistant.helpers.translation import async_get_translations
import pytest
import voluptuous as vol

from custom_components.voip_stack.ha.configuration.phone_enrollment import dhcp_identity, phone_dhcp_host
from custom_components.voip_stack.ha.configuration.physical_phone import (
    FANVIL_MODELS, matches_announced_model, physical_phone_records,
)
from custom_components.voip_stack.ha.configuration.physical_phone_quick import account_layout
from custom_components.voip_stack.ha.runtime.entry import registration_data
from custom_components.voip_stack.ha.runtime.phone_profile_catalog import PhoneProfileCatalog, validate_catalog

from .favorite_lists import arrange
from .test_physical_phone_dhcp_ha import (
    custom_integration_path as custom_integration_path, discovery_lab as discovery_lab,
    info, native_cache, phone_lab as phone_lab, proposals,
)
from .test_physical_phone_flow_ha import PIN
from .test_physical_phone_quick_ha import physical_flow as physical_flow, quick_desk as quick_desk

pytestmark = pytest.mark.ha


@pytest.fixture(scope="module")
def phone_catalog():
    location = os.environ.get("VOIP_PHONE_PROFILE_CATALOG_PATH")
    if not location:
        pytest.skip("Set VOIP_PHONE_PROFILE_CATALOG_PATH to the separate phone profile checkout")
    root = Path(location)
    manifest = validate_catalog(json.loads((root / "manifest.json").read_text()))
    return root, manifest["profiles"]


@pytest.fixture(scope="module")
def fanvil_catalog(phone_catalog):
    root, catalog = phone_catalog
    rows = [item for item in catalog if item["vendor"] == "fanvil"]
    active = {item["model"]: item for item in rows if item["status"] != "imported"}
    imported = {item["model"] for item in rows if item["status"] == "imported"}
    assert {"x3u", "x3u-pro", "h2u-v2", "v62-pro"} <= active.keys()
    assert FANVIL_MODELS.keys() == active.keys()
    assert len(active) >= 43 and all(item.get("bundle") for item in active.values())
    return root, active, imported


async def _watcher(lab):
    watcher = native_cache(lab, matched=True)
    if not lab.hass.is_running:
        await lab.hass.async_start()
    return watcher


async def test_native_fanvil_dhcp_discovers_only_available_models_once(discovery_lab, fanvil_catalog):
    lab = discovery_lab
    _, active, imported = fanvil_catalog
    watcher = await _watcher(lab)
    expected = {}
    for index, model in enumerate(active, 1):
        mac, host = f"0c383e{index:06x}", f"192.168.10.{index}"
        expected[mac] = (host, model)
        watcher.async_process_client(host, model.upper(), mac.upper())
        watcher.async_process_client(f"192.168.11.{index}", model.upper(), f"001122{index:06x}")
    invalid = imported | {"x3u-guest", "fanvil", "fanvil x3u-guest", "v62-pro-office", "h2u-v3", "x210-v2", "x2/x2p"}
    for index, model in enumerate(sorted(invalid), 1):
        mac = f"0c383e1{index:05x}"
        watcher.async_process_client(f"192.168.12.{index}", model.upper(), mac)
        with pytest.raises(ValueError, match="invalid_phone_discovery"):
            dhcp_identity(info(macaddress=mac, hostname=model))
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    flows = {flow["flow_id"]: flow for flow in proposals(lab)}
    assert len(flows) == len(active)
    assert set(lab.collector.candidates) == set(expected)
    for mac, (host, model) in expected.items():
        candidate = lab.collector.candidates[mac]
        assert candidate.host == host and candidate.vendor == "fanvil"
        assert flows[candidate.flow_id]["context"]["source"] == SOURCE_DHCP
        assert flows[candidate.flow_id]["context"]["title_placeholders"]["name"] == f"Fanvil {candidate.model}"
        assert not candidate.token and not candidate.pnp_host and candidate.native_subentry is None
        if model == "x3u":
            assert candidate.model == "X3U / X3U Pro"
        else:
            assert matches_announced_model("fanvil", model, candidate.vendor, candidate.model), model
    # A cached lease can also be replayed as discovery starts or the IP changes.
    await lab.collector.async_start()
    for index, (mac, (_, model)) in enumerate(expected.items(), 1):
        watcher.async_process_client(f"192.168.13.{index}", "fanvil-" + model, mac)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert {flow["flow_id"] for flow in proposals(lab)} == flows.keys()
    assert set(lab.collector.candidates) == set(expected)
    assert all(c.host.startswith("192.168.13.") for c in lab.collector.candidates.values())
    assert not physical_phone_records(lab.entry) and not lab.sent
    lab.catalog_guard.assert_not_called()


@pytest.mark.parametrize("model", ["X3U Pro", "V62 Pro", "H2U V2"])
async def test_fanvil_spaced_and_hyphenated_names_share_one_candidate(discovery_lab, model):
    lab = discovery_lab
    watcher = await _watcher(lab)
    mac = "0c383e000010"
    hyphenated = model.replace(" ", "-")
    aliases = (model, hyphenated, model.lower(), f"Fanvil {model}", f"fanvil-{hyphenated.lower()}",
               "fanvil_" + model.lower().replace(" ", "_"))
    for index, hostname in enumerate(aliases, 1):
        host = f"192.168.10.{index}"
        watcher.async_process_client(host, hostname, mac)
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        flow, = proposals(lab)
        candidate, = lab.collector.candidates.values()
        assert flow["flow_id"] == candidate.flow_id and candidate.host == host
        assert flow["context"]["title_placeholders"]["name"] == f"Fanvil {model}"
        profile = model.lower().replace(" ", "-")
        assert phone_dhcp_host(lab.hass, {"mac": mac, "profile_id": "fanvil/" + profile}) == host
        assert not candidate.pnp_host and not candidate.token
    lab.catalog_guard.assert_not_called()


async def _catalog_watcher(lab, catalog_assets, tmp_path, monkeypatch):
    root, active, _ = catalog_assets
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": "https://phones.example.org"}})
    watcher = await _watcher(lab)
    catalog = PhoneProfileCatalog(lab.hass)
    catalog.root = tmp_path / "catalog"
    paths = {"manifest.json", *(item["bundle"]["path"] for item in active.values())}

    async def local_asset(url, limit):
        # Substitute only remote delivery. Keep native pinning, validation and decoding.
        if "/git/ref/heads/" in url:
            return json.dumps({"object": {"sha": PIN}}).encode()
        path = url.partition(f"/{PIN}/")[2]
        assert path in paths
        data = await lab.hass.async_add_executor_job((root / path).read_bytes)
        assert len(data) <= limit
        return data

    monkeypatch.setattr(catalog, "_fetch", local_asset)
    monkeypatch.setattr(registration_data(lab.hass), "phone_profiles", catalog)
    return watcher


@pytest.mark.parametrize("choose_language", [False, True], ids=["automatic-language", "manual-language"])
async def test_discovered_x3u_pro_follows_existing_account_keys(
    quick_desk, discovery_lab, fanvil_catalog, tmp_path, monkeypatch, choose_language,
):
    lab = discovery_lab
    lab.hass.config.language = "it"
    watcher = await _catalog_watcher(lab, fanvil_catalog, tmp_path, monkeypatch)
    mac = "0c383e000024"
    watcher.async_process_client("192.168.10.24", "X3U", mac)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    flow = lab.hass.config_entries.flow
    card, = proposals(lab)
    assert card["step_id"] == "phone_discovered"
    before = set(physical_phone_records(lab.entry))
    form = await flow.async_configure(card["flow_id"], {})
    assert form["step_id"] == "phone_user"
    device = lab.runtime.endpoints.require("482").device_id
    values = form["data_schema"]({"profile_id": "fanvil/x3u-pro", "account_device": device,
                                  "advanced": {"follow_ha_language": not choose_language}})
    preview = await flow.async_configure(card["flow_id"], values)
    if choose_language:
        assert preview["step_id"] == "phone_language"
        preview = await flow.async_configure(card["flow_id"], {"language": "it"})
    assert preview["step_id"] == "phone_quick_preview"
    text = await async_get_translations(lab.hass, "it", "config", {"voip_stack"})
    prefix = "component.voip_stack.config.step.phone_quick_preview."
    assert text[prefix + "title"] == "Controlla i tasti programmabili"
    assert text[prefix + "data.confirm"] == "Applica le posizioni mostrate sopra"
    description = text[prefix + "description"].format_map(preview["description_placeholders"])
    assert "Front desk" in description and "Office" in description
    assert "Usa i preferiti dell'account" in description and "follow_notice" not in description
    # Submitting the preview accepts it, and nothing is saved before that.
    assert preview["data_schema"]({})["confirm"]
    assert set(physical_phone_records(lab.entry)) == before
    created = await flow.async_configure(card["flow_id"], {"confirm": True})
    assert created["reason"] == "phone_configured"
    phones = physical_phone_records(lab.entry)
    identity, = phones.keys() - before
    saved = phones[identity]
    assert saved["mac"] == mac and saved["profile_id"] == "fanvil/x3u-pro"
    assert saved["lines"] == [{"slot": "1", "endpoint_id": "482", "transport": "udp"}]
    assert saved["quick_keys"]["mode"] == "follow" and saved["quick_keys"]["line"] == "1"
    assert saved["quick_keys"]["account"] == quick_desk.second and saved["quick_keys"]["slots"]
    assert saved["language"] == "it" and saved["pnp_enrollment"]["host"] == "192.168.10.24"
    assert not proposals(lab) and not lab.sent
    catalog = registration_data(lab.hass).phone_profiles
    profile, _ = await catalog.async_profile(saved["profile_id"], commit=saved["catalog_commit"])

    def keys():
        layout = account_layout(lab.hass, lab.entry, saved, profile, saved["quick_keys"])
        return [(key["slot"], key["function"], key["subscription_target"]) for key in layout.resolved]

    assert keys() == [("1", "blf", "481")]
    arrange(lab.hass, quick_desk.second, (quick_desk.numbers[0], quick_desk.internal))
    assert keys() == [("1", "speed_dial", ""), ("2", "blf", "481")]


@pytest.mark.parametrize("family_only", [True, False], ids=["ambiguous-x3u", "exact-models"])
async def test_confirmed_fanvil_discovery_pins_the_selected_bundle(
    discovery_lab, fanvil_catalog, tmp_path, monkeypatch, family_only,
):
    lab = discovery_lab
    _, active, imported = fanvil_catalog
    watcher = await _catalog_watcher(lab, fanvil_catalog, tmp_path, monkeypatch)
    flow = lab.hass.config_entries.flow
    expected = {item["id"] for item in active.values()}
    # Exercise both explicit choices for a family-only X3U announcement.
    cases = ([("x3u", "x3u"), ("x3u", "x3u-pro")] if family_only else
             [(model, model) for model in active if model != "x3u"])
    for index, (hostname, selected) in enumerate(cases, 1):
        mac, host = f"0c383e{index:06x}", f"192.168.10.{index}"
        watcher.async_process_client(host, hostname.upper(), mac)
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        preview, = proposals(lab)
        assert preview["step_id"] == "phone_discovered"
        before = len(physical_phone_records(lab.entry))
        form = await flow.async_configure(preview["flow_id"], {})
        assert form["step_id"] == "phone_user" and len(physical_phone_records(lab.entry)) == before
        schema = form["data_schema"]
        field = next(field for field in schema.schema if field.schema == "profile_id")
        choices = {row["value"] for row in schema.schema[field].config["options"]}
        assert {value for value in choices if value.startswith("fanvil/")} == expected
        assert not choices.intersection("fanvil/" + model for model in imported)
        if hostname == "x3u":
            assert field.default is vol.UNDEFINED
            with pytest.raises(vol.Invalid):
                schema({})
            values = schema({"profile_id": active[selected]["id"]})
        else:
            values = schema({})
            assert values["profile_id"] == active[selected]["id"]
        result = await flow.async_configure(form["flow_id"], values)
        assert result["reason"] == "phone_configured"
        records = physical_phone_records(lab.entry)
        assert len(records) == before + 1 and not proposals(lab)
        saved, = [phone for phone in records.values() if phone["mac"] == mac]
        assert saved["profile_id"] == active[selected]["id"] and saved["catalog_commit"] == PIN
        assert saved["pnp_enrollment"]["host"] == host and not saved["host"]
        assert not saved["lines"] and not lab.sent
