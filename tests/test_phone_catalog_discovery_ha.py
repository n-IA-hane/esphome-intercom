"""Use the coordinated catalog to verify model selection and SIP enrollment agree."""

import pytest
import voluptuous as vol

from custom_components.voip_stack.ha.configuration.phone_enrollment import (
    _model_matches, enrollment_matches, phone_dhcp_host, yealink_sync_profile,
)
from custom_components.voip_stack.ha.configuration.physical_phone import (
    matches_announced_profile, physical_phone_records,
)
from custom_components.voip_stack.ha.runtime.phone_profile_catalog import decode_profile_bundle
from .test_fanvil_discovery_ha import (
    _catalog_watcher, custom_integration_path as custom_integration_path,
    discovery_lab as discovery_lab, phone_catalog as phone_catalog, phone_lab as phone_lab, proposals,
)

pytestmark = pytest.mark.ha


def test_catalog_model_names_select_only_the_matching_delivery_profile(phone_catalog):
    root, catalog = phone_catalog
    active = [item for item in catalog if item["status"] != "imported"]
    assert len(active) >= 306
    for row in active:
        profile, _ = decode_profile_bundle((root / row["bundle"]["path"]).read_bytes(), row)
        assert profile["id"] == row["id"] and profile["model"] == row["model"]
        vendor, model = row["vendor"], row["model"]
        aliases = {model, f"{vendor} {model}"}
        if vendor == "yealink" and model.startswith(("t", "cp", "ax")):
            aliases.add(f"SIP-{model.upper()}")
        if vendor == "yealink" and model.endswith("-e2"):
            aliases.add(f"SIP-{model.upper().replace('-', '_')}")
        if row["id"] == "snom/PA1plus":
            aliases.update(("PA1+", "snomPA1+"))
        for name in aliases:
            assert [item["id"] for item in active if matches_announced_profile(item, vendor, name)] == [row["id"]]
            assert [item["id"] for item in active if _model_matches(item["id"], vendor, name)] == [row["id"]]
    for vendor, model in (("snom", "D720"), ("yealink", "SIP-T19P_E3"), ("yealink", "SIP-T21P_E2-guest"),
                          ("yealink", "SIP-T58"), ("fanvil", "H2U-V3"), ("fanvil", "X4/X4G")):
        assert not any(matches_announced_profile(item, vendor, model) for item in active)
    assert len([item for item in active if yealink_sync_profile(item)]) == 26


@pytest.mark.parametrize(("announced", "model"), [("PA1", "PA1"), ("snomPA1+", "PA1plus")])
async def test_snom_paging_announcement_keeps_its_own_model_and_cfg_filename(
    discovery_lab, phone_catalog, tmp_path, monkeypatch, announced, model,
):
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import _delivery_url
    from custom_components.voip_stack.ha.runtime.entry import registration_data

    lab = discovery_lab
    root, catalog = phone_catalog
    profiles = {item["model"]: item for item in catalog if item["id"] in {"snom/PA1", "snom/PA1plus"}}
    await _catalog_watcher(lab, (root, profiles, set()), tmp_path, monkeypatch)
    mac, host = "000413000023", "192.168.10.23"
    uri = f"sip:MAC{mac}@224.0.1.75"
    request = sip.SipMessage(method="SUBSCRIBE", uri=uri, headers=(
        ("From", f"<{uri}>;tag=one"), ("Contact", f"<sip:{host}:5060>"),
        ("Event", f'ua-profile;vendor="Snom";model="{announced}"')))
    result = await lab.collector.handle(request, (host, 5060), "UDP")
    assert result.status == 200 and result.follow_up is None
    await lab.hass.async_block_till_done()
    proposal, = proposals(lab)
    flow = lab.hass.config_entries.flow
    editor = await flow.async_configure(proposal["flow_id"], {})
    values = editor["data_schema"]({})
    assert values["profile_id"] == f"snom/{model}"
    assert (await flow.async_configure(proposal["flow_id"], values))["reason"] == "phone_configured"
    phone, = physical_phone_records(lab.entry).values()
    assert not phone.get("pnp_enrollment")
    profile, _ = await registration_data(lab.hass).phone_profiles.async_profile(
        phone["profile_id"], commit=phone["catalog_commit"])
    assert _delivery_url(lab.hass, lab.entry, phone, profile, "pnp").endswith(f"/{mac}.cfg")


# Keep each network within the real 64 unclaimed phones limit.
@pytest.mark.parametrize(("vendor", "prefix", "count"), [
    ("yealink", "t", 62), ("yealink", ("ax", "cp", "w"), 10), ("snom", "", 27),
])
async def test_native_model_hints_select_installable_catalog_profiles(
    discovery_lab, phone_catalog, tmp_path, monkeypatch, vendor, prefix, count,
):
    lab = discovery_lab
    root, catalog = phone_catalog
    profiles = {item["model"]: item for item in catalog if item["vendor"] == vendor and item["status"] != "imported"}
    watcher = await _catalog_watcher(lab, (root, profiles, set()), tmp_path, monkeypatch)
    flow = lab.hass.config_entries.flow
    prefixes = ("000413", "1c7126") if vendor == "snom" else (
        "001565", "249ad8", "3497d7", "44dbd2", "644f56", "805e0c",
        "805ec0", "b061a9", "c4fc22", "ec1da9", "f01653")
    expected = {}
    for index, (model, item) in enumerate(profiles.items(), 1):
        if not model.startswith(prefix):
            continue
        mac = prefixes[index % len(prefixes)] + f"{index:06x}"
        if vendor == "snom":
            if model not in {"360", "SP800"} and not model.startswith("D"):
                continue
            hostname = f"snom{model}_{mac[-6:]}"
        elif model in {"w60b", "w70b", "ax83h", "ax86r", "cp860"}:
            hostname = model.upper()
        elif model.startswith(("t", "cp")):
            hostname = f"SIP-{model.upper()}"
        else:
            continue
        host = f"192.168.10.{index}"
        watcher.async_process_client(host, hostname, mac)
        expected[mac] = (host, item)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert len(expected) == count
    assert set(lab.collector.candidates) == set(expected)
    assert len(proposals(lab)) == len(expected) and not physical_phone_records(lab.entry)
    for mac, (host, row) in expected.items():
        proposal = lab.collector.candidates[mac]
        editor = await flow.async_configure(proposal.flow_id, {})
        values = editor["data_schema"]({})
        assert values["profile_id"] == row["id"]
        saved = await flow.async_configure(proposal.flow_id, values)
        assert saved["reason"] == "phone_configured"
        phone = physical_phone_records(lab.entry)[proposal.phone_id]
        assert phone_dhcp_host(lab.hass, phone) == host
        assert enrollment_matches(lab.hass, phone, host, vendor, row["model"])
    assert not proposals(lab) and not lab.sent


@pytest.mark.parametrize("model", ["t58a", "t58v"])
async def test_yealink_shared_t58_host_requires_explicit_choice_and_exact_live_model(
    discovery_lab, phone_catalog, tmp_path, monkeypatch, model,
):
    lab = discovery_lab
    root, catalog = phone_catalog
    choices = {row["model"]: row for row in catalog if row["id"] in {"yealink/t58a", "yealink/t58v"}}
    watcher = await _catalog_watcher(lab, (root, choices, set()), tmp_path, monkeypatch)
    host = "192.168.10.77"
    watcher.async_process_client(host, "SIP-T58", "805e0c000077")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    proposal, = proposals(lab)
    flow = lab.hass.config_entries.flow
    form = await flow.async_configure(proposal["flow_id"], {})
    with pytest.raises(vol.Invalid):
        form["data_schema"]({})
    values = form["data_schema"]({"profile_id": choices[model]["id"]})
    assert (await flow.async_configure(proposal["flow_id"], values))["reason"] == "phone_configured"
    phone, = physical_phone_records(lab.entry).values()
    assert not phone_dhcp_host(lab.hass, phone)
    for candidate in ("t58", "t58a", "t58v", "t58w"):
        assert enrollment_matches(lab.hass, phone, host, "Yealink", f"SIP-{candidate}") is (candidate == model)
