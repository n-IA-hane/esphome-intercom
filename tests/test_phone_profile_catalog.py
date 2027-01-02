"""Real optional model bundles interoperate with the production HA decoder.

Set VOIP_PHONE_PROFILE_CATALOG_PATH to a separate checkout of our asset repo.
No fixture replaces the catalog, bundle, decoder or renderer. Missing external
assets are explicitly skipped; an explicitly configured bad path is a failure.
"""

from copy import deepcopy
from hashlib import sha256
from importlib import import_module
from io import BytesIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree
import zipfile

import pytest


from custom_components.voip_stack.ha.device import phone_profile
from custom_components.voip_stack.ha.configuration import profile_keys
from custom_components.voip_stack.ha.runtime import phone_profile_catalog as catalog_module


@pytest.mark.parametrize("vendor", ["fanvil/x3u-pro", "snom/360"])
def test_speed_dial_covers_the_normal_directory_routes(real_assets, vendor):
    """A directory destination must keep its identity through real phone output."""
    from custom_components.voip_stack.pbx.plan import phone_directory as directory_module
    from custom_components.voip_stack.pbx.plan import roster as roster_module
    from custom_components.voip_stack.pbx.plan import router
    from custom_components.voip_stack.core.sip import parse_sip_uri
    rows = [
        roster_module.RosterEntry("Family ring", name="Family ring", extension="621", ha_bridge=True,
            metadata={"endpoint_id": "group:ring:family", "group_type": "ring", "endpoint_kind": "group"}),
        roster_module.RosterEntry("Réunion famille", name="Réunion famille", ha_bridge=True,
            metadata={"endpoint_id": "group:conference:family", "group_type": "conference", "endpoint_kind": "group"}),
        roster_module.RosterEntry("queue:support", name="Support", extension="1010", ha_bridge=True,
            metadata={"endpoint_id": "service:queue:support", "virtual_endpoint": "queue", "endpoint_kind": "service"}),
        roster_module.RosterEntry("paging:workshop", name="Workshop", extension="622", ha_bridge=True,
            metadata={"endpoint_id": "service:paging:workshop", "virtual_endpoint": "paging", "endpoint_kind": "service"}),
        roster_module.RosterEntry("Assist", name="Assist", extension="777", ha_bridge=True,
            metadata={"endpoint_id": "service:assist_pipeline", "virtual_endpoint": "assist_pipeline", "endpoint_kind": "service"}),
        roster_module.RosterEntry("Door action", name="Door action", extension="623", ha_bridge=True,
            metadata={"endpoint_id": "service:automation:door", "virtual_endpoint": "automation", "endpoint_kind": "service"}),
    ]
    runtime = SimpleNamespace(endpoints=SimpleNamespace(endpoints=(), resolve=lambda value: None),
                              directory=directory_module.PhoneDirectory(rows))
    expected_actions = [router.RouteAction.GROUP, router.RouteAction.GROUP, router.RouteAction.QUEUE,
                        router.RouteAction.PAGING, router.RouteAction.ASSIST, router.RouteAction.AUTOMATION]
    _, profile, templates = decoded(real_assets, vendor)
    context = context_for(real_assets, profile)
    choices = profile_keys.programmable_dial_targets(runtime)
    for row, action in zip(rows, expected_actions, strict=True):
        reference = row.metadata["endpoint_id"]
        assert choices[reference] == row.display_name
        phone = {"lines": [{"slot": "1", "endpoint_id": "sip:desk"}], "keys": [
            {"slot": "1", "line": "1", "function": "speed_dial", "target": reference}]}
        context["keys"] = profile_keys.resolve_phone_keys(runtime, phone, profile, sip_lines=context["lines"])
        key, = context["keys"]
        assert not key["event_package"] and not key["subscription_target"]
        rendered, _ = phone_profile.render_phone_bundle(profile, templates, context)
        assert key["dial_target"].encode() in b"\n".join(rendered.values())
        from urllib.parse import unquote
        target = (parse_sip_uri(key["dial_target"]).user
                  if key["dial_target"].startswith("sip:") else unquote(key["dial_target"]))
        decision = router.resolve_ha_router(target, rows)
        assert decision.action is action
        assert decision.entry.metadata["endpoint_id"] == reference
        phone["keys"][0]["function"] = "blf"
        with pytest.raises(ValueError, match="invalid_phone_key_target"):
            profile_keys.resolve_phone_keys(runtime, phone, profile, sip_lines=context["lines"])


@pytest.mark.parametrize("snapshot_enabled", [True, False])
def test_speed_dial_catalog_keeps_offline_phones_and_omits_disabled_phones(snapshot_enabled):
    from custom_components.voip_stack.pbx.plan import phone_directory as directory_module
    from custom_components.voip_stack.pbx.plan import roster as roster_module
    endpoints = [SimpleNamespace(endpoint_id="sip:offline", name="Offline", availability="offline"),
                 SimpleNamespace(endpoint_id="sip:disabled", name="Disabled", availability="unavailable")]
    directory = directory_module.PhoneDirectory([
        roster_module.RosterEntry("offline", name="Offline", metadata={"endpoint_id": "sip:offline", "endpoint_kind": "sip_account"}),
        roster_module.RosterEntry("disabled", name="Disabled", enabled=snapshot_enabled,
            metadata={"endpoint_id": "sip:disabled", "endpoint_kind": "sip_account"}),
    ])
    runtime = SimpleNamespace(endpoints=SimpleNamespace(endpoints=endpoints), directory=directory)
    assert profile_keys.programmable_dial_targets(runtime) == {"sip:offline": "Offline"}


def test_a_key_is_not_offered_a_contact_that_still_needs_a_number_choice():
    from custom_components.voip_stack.pbx.plan import phone_directory as directory_module
    from custom_components.voip_stack.pbx.plan import roster as roster_module
    directory = directory_module.PhoneDirectory([
        roster_module.RosterEntry("contact:one", name="One Number", number="+9613222222"),
        roster_module.RosterEntry("contact:many", name="Many Numbers", number="+9611555501", choose_number=True),
    ])
    runtime = SimpleNamespace(endpoints=SimpleNamespace(endpoints=()), directory=directory)
    assert list(profile_keys.programmable_dial_targets(runtime).values()) == ["One Number"]


@pytest.mark.parametrize("collision", ["numeric_name", "duplicate_extension"])
def test_speed_dial_uses_an_alias_that_reaches_the_selected_group(real_assets, collision):
    from custom_components.voip_stack.pbx.plan import phone_directory as directory_module
    from custom_components.voip_stack.pbx.plan import roster as roster_module
    from custom_components.voip_stack.pbx.plan import router
    group = roster_module.RosterEntry("Support", name="Support", extension="7101", ha_bridge=True,
        metadata={"endpoint_id": "group:ring:support", "group_type": "ring", "endpoint_kind": "group"})
    other = roster_module.RosterEntry("Other", name="7101" if collision == "numeric_name" else "Other",
        extension="7101" if collision == "duplicate_extension" else "", ha_bridge=True,
        metadata={"endpoint_id": "service:automation:other", "virtual_endpoint": "automation", "endpoint_kind": "service"})
    rows = [other, group]
    wrong = router.resolve_ha_router("7101", rows)
    assert wrong.action is router.RouteAction.REJECT or wrong.entry.metadata["endpoint_id"] != group.metadata["endpoint_id"]
    runtime = SimpleNamespace(endpoints=SimpleNamespace(resolve=lambda value: None), directory=directory_module.PhoneDirectory(rows))
    _, profile, templates = decoded(real_assets, "fanvil/x3u-pro")
    context = context_for(real_assets, profile)
    phone = {"lines": [{"slot": "1", "endpoint_id": "sip:desk"}], "keys": [
        {"slot": "1", "line": "1", "function": "speed_dial", "target": group.metadata["endpoint_id"]}]}
    context["keys"] = profile_keys.resolve_phone_keys(runtime, phone, profile)
    key, = context["keys"]
    assert key["dial_target"] == "Support"
    files, _ = phone_profile.render_phone_bundle(profile, templates, context)
    assert b"Support" in b"\n".join(files.values())
    decision = router.resolve_ha_router(key["dial_target"], rows)
    assert decision.action is router.RouteAction.GROUP and decision.entry.metadata["endpoint_id"] == group.metadata["endpoint_id"]


@pytest.mark.parametrize("zone", ["Europe/Rome", "UTC", ""])
def test_clock_is_owned_only_by_the_declared_profile_mapping(zone):
    mapping = {"Europe/Rome": {"code": 4, "name": "UTC+1", "dst_type": 1, "dst_location": 13},
               "UTC": {"code": 0, "name": "UTC", "dst_type": 0, "dst_location": 0}}
    profile = {"vendor": "fanvil", "capabilities": {"max_lines": 1, "key_slots": [],
        "languages": {}, "functions": [], "time_zones": mapping}}
    context = {"physical": {"name": "Fixture", "mac": "020000000001", "time_zone": zone},
               "clock": {"code": 999, "name": "caller must not override the profile"}}
    result = phone_profile.validate_context(profile, context)
    assert result["clock"] == mapping.get(zone, {})
    assert context["clock"]["code"] == 999
    if zone:
        result["clock"]["name"] = "changed copy"
        assert mapping[zone]["name"] != "changed copy"
    legacy = deepcopy(context)
    legacy["physical"].pop("time_zone")
    assert phone_profile.validate_context(profile, legacy)["clock"] == {}
    assert phone_profile.normalized_context(legacy)["physical"]["time_zone"] == ""


def test_clock_mapping_rejects_unsupported_zone_and_control_strings():
    profile = {"vendor": "fanvil", "capabilities": {"max_lines": 1, "key_slots": [],
        "languages": {}, "functions": [], "time_zones": {"Europe/Rome": {"code": 4, "name": "bad\nfield"}}}}
    context = {"physical": {"name": "Fixture", "mac": "020000000001", "time_zone": "Europe/Rome"}}
    with pytest.raises(ValueError, match="control character"):
        phone_profile.validate_context(profile, context)
    context["physical"]["time_zone"] = "unknown/zone"
    with pytest.raises(ValueError):
        phone_profile.validate_context(profile, context)


@pytest.fixture(scope="module")
def real_assets():
    location = os.environ.get("VOIP_PHONE_PROFILE_CATALOG_PATH")
    if not location:
        pytest.skip("separate phone-profile catalog checkout not configured")
    root = Path(location)
    assert (root / "manifest.json").is_file(), "configured catalog manifest is missing"
    manifest = json.loads((root / "manifest.json").read_text())
    catalog_module.validate_catalog(manifest)
    # The reference renderer loads vendor validators relative to its own package.
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(root)
        reference = import_module("phone_profiles.render")
        assert Path(reference.__file__).samefile(root / "phone_profiles/render.py")
        context = json.loads((root / "examples/context.json").read_text())
        yield root, manifest, reference, context


def decoded(assets, identity):
    root, manifest, _, _ = assets
    metadata = next(item for item in manifest["profiles"] if item["id"] == identity)
    raw = (root / metadata["bundle"]["path"]).read_bytes()
    profile, templates = catalog_module.decode_profile_bundle(raw, metadata)
    return metadata, profile, templates


def context_for(assets, profile):
    _, _, reference, example = assets
    context = deepcopy(example)
    caps = profile["capabilities"]
    context["physical"].update(name='È & <Casa "test">', language="", language_code="")
    if caps["languages"]:
        code = "it" if "it" in caps["languages"] else next(iter(caps["languages"]))
        context["physical"].update(language=caps["languages"][code], language_code=code)
    if not caps["key_slots"]:
        context["keys"] = []
    else:
        context["keys"][0]["label"] = "È & P4"
    return reference.normalized_context(context)


def test_real_manifest_all_bundles_decode_without_catalog_widening(real_assets):
    _, manifest, _, _ = real_assets
    ready = [item for item in manifest["profiles"] if item["status"] != "imported"]
    assert len(ready) >= 306
    for metadata in ready:
        _, profile, templates = decoded(real_assets, metadata["id"])
        assert profile["id"] == metadata["id"]
        assert profile["capabilities"] == metadata["capabilities"]
        assert templates and all(name.startswith("templates/") for name in templates)
    for metadata in manifest["profiles"]:
        if metadata["status"] == "imported":
            assert "bundle" not in metadata and metadata["reason"]


@pytest.mark.parametrize("family", ["fanvil", "grandstream", "snom", "yealink"])
@pytest.mark.parametrize("action", ["blf", "speed_dial", "clear"])
def test_automatic_positions_render_and_clear_only_the_selected_slot(real_assets, family, action):
    import re
    from custom_components.voip_stack.ha.configuration.physical_phone_quick import key_positions

    def positions(vendor, body, slots):
        if vendor == "grandstream":
            return {item.attrib["name"].split(".")[2]: item.text == "-1"
                    for item in ElementTree.fromstring(body).iter("item") if item.attrib["name"].endswith(".keyMode")}
        if vendor == "fanvil":
            by_position = {(s.get("page", 1), s.get("position", int(slot))): slot for slot, s in slots.items()}
            return {by_position[(int(group.get("index")), int(item.get("index")))]: item.findtext("Type") == "0"
                    for group in ElementTree.fromstring(body).findall("./dsskey/*") for item in group.findall("Fkey")}
        if vendor == "snom":
            return {str(int(item.attrib["idx"]) + 1): item.text == "none"
                    for item in ElementTree.fromstring(body).iter("fkey")}
        assert vendor == "yealink"
        slots = set(re.findall(rb"(?m)^linekey\.(\d+)\.", body))
        return {slot.decode(): b"linekey." + slot + b".type = 0" in body for slot in slots}

    eligible = 0
    for metadata in real_assets[1]["profiles"]:
        if metadata["status"] == "imported" or metadata["vendor"] != family:
            continue
        slots = key_positions({}, metadata, automatic=True)
        if not slots:
            continue
        eligible += 1
        _, profile, templates = decoded(real_assets, metadata["id"])
        context = context_for(real_assets, profile)
        for slot in slots:
            context["keys"] = [] if action == "clear" else [{
                "slot": slot, "line": 1, "function": action, "dial_target": "401",
                "label": "Office", "event_package": profile_keys.key_event_package(action)}]
            context["retired"] = {"keys": [slot] if action == "clear" else []}
            expected = {slot: action == "clear"}
            first = profile["capabilities"].get("complete_key_range_start")
            if first and int(slot) >= first:
                with pytest.raises(ValueError, match="phone_key_unsupported"):
                    phone_profile.render_phone_bundle(profile, templates, context)
                rest = {s: True for s in slots if int(s) >= first and s != slot}
                context["retired"]["keys"].extend(rest)
                expected.update(rest)
            files, _ = phone_profile.render_phone_bundle(profile, templates, context)
            for body in files.values():
                assert positions(profile["vendor"], body, slots) == expected, metadata["id"]
    assert eligible == sum(bool(p["capabilities"].get("clear_keys") and p["capabilities"]["key_slots"])
                           for p in real_assets[1]["profiles"] if p["status"] == "software_validated" and p["vendor"] == family)
    assert eligible >= {"fanvil": 1, "grandstream": 0, "snom": 3, "yealink": 5}[family]


def test_all_real_bundles_root_and_mit_reference_render_identical_bytes(real_assets):
    _, manifest, reference, _ = real_assets
    no_language = 0
    for metadata in manifest["profiles"]:
        if metadata["status"] == "imported":
            continue
        _, profile, templates = decoded(real_assets, metadata["id"])
        context = context_for(real_assets, profile)
        expected = reference.render(profile, templates, context)
        actual, digest = phone_profile.render_phone_bundle(profile, templates, context)
        assert actual == expected, metadata["id"]
        if not profile["capabilities"]["languages"]:
            no_language += 1
            assert context["physical"]["language"] == ""
        check = sha256()
        for name, body in sorted(actual.items()):
            check.update(name.encode() + b"\0" + body + b"\0")
        assert digest == check.hexdigest()
        assert all(b"PRIVATE KEY-----" not in value for value in actual.values())
    assert no_language > 0


def test_real_bundles_accept_actual_minimal_context_with_ldap_disabled(real_assets):
    _, manifest, reference, _ = real_assets
    # The runtime legitimately emits directory={} when LDAP is disabled. Do not
    # pre-normalize this input in the test, or StrictUndefined regressions hide.
    raw = {"physical": {"name": "Fixture", "mac": "020000000001"}, "directory": {},
           "lines": [{"slot": 1, "username": "fixture480", "password": "fixture-only",
                      "server": "192.0.2.10", "port": 5060, "transport": "udp"}]}
    for metadata in manifest["profiles"]:
        if metadata["status"] == "imported":
            continue
        _, profile, templates = decoded(real_assets, metadata["id"])
        expected = reference.render(profile, templates, raw)
        actual, _ = phone_profile.render_phone_bundle(profile, templates, raw)
        assert actual == expected, metadata["id"]


@pytest.mark.parametrize("field", ["username", "password", "server", "display_name"])
def test_real_cfg_control_character_injection_is_rejected_by_both_renderers(real_assets, field):
    _, profile, templates = decoded(real_assets, "yealink/t46s")
    _, _, reference, _ = real_assets
    for injection in ("ok\nnetwork.primary_dns=203.0.113.250", "ok\r\naccount.2.enable=1", "ok\0bad"):
        context = context_for(real_assets, profile)
        context["lines"][0][field] = injection
        with pytest.raises(ValueError):
            reference.render(profile, templates, context)
        with pytest.raises(ValueError):
            phone_profile.render_phone_bundle(profile, templates, context)


def test_real_fanvil_xml_escapes_user_values_and_preserves_directory_filters(real_assets):
    _, profile, templates = decoded(real_assets, "fanvil/x3u-pro")
    _, _, reference, _ = real_assets
    context = context_for(real_assets, profile)
    context["directory"]["ldap"].update(host="192.0.2.10", port=1389,
        base_dn="ou=phonebook,dc=voip", bind_dn="uid=fixture,dc=voip", password="fixture-only-<&",
        name_filter="(&(objectClass=person)(cn=%))", number_filter="(|(telephonenumber=%)(mobile=%))")
    expected = reference.render(profile, templates, context)
    actual, _ = phone_profile.render_phone_bundle(profile, templates, context)
    assert actual == expected
    body = next(iter(actual.values()))
    assert b"&lt;Casa" in body and b"&amp;" in body
    assert b"(&(objectClass" not in body


@pytest.mark.parametrize(("name", "expected"), [
    ("Waveshare S3 Audio", "Waveshare S3 Aud"),
    ("123456789012345é", "123456789012345"),
    ("12345678901234é", "12345678901234é"),
    ("12345678901234📞", "12345678901234"),
])
def test_snom_blf_renders_automatic_label_within_slot_byte_limit(real_assets, name, expected):
    _, profile, templates = decoded(real_assets, "snom/360")
    assert profile["capabilities"]["key_slots"][0]["max_label_bytes"] == 16
    endpoint = SimpleNamespace(name=name, extension="426", sip_uri_user="waveshare")
    runtime = SimpleNamespace(endpoints=SimpleNamespace(resolve={"direct:ws3": endpoint}.get))
    binding = {"slot": "1", "function": "blf", "line": "1", "target": "direct:ws3"}
    phone = {"lines": [{"slot": "1", "endpoint_id": "sip:desk"}], "keys": [binding]}
    context = context_for(real_assets, profile)

    def render():
        context["keys"] = profile_keys.resolve_phone_keys(runtime, phone, profile)
        data, _ = phone_profile.render_phone_bundle(profile, templates, context)
        xml, = data.values()
        key = ElementTree.fromstring(xml).find(".//fkey[@idx='0']")
        return key.attrib["label"], key.text.strip()

    assert render() == (expected, "blf 426")
    assert "label" not in binding
    endpoint.name = "Nuovo nome"
    assert render() == ("Nuovo nome", "blf 426")
    binding["label"] = "12345678901234é"
    assert render() == ("12345678901234é", "blf 426")
    binding["label"] = "123456789012345é"
    with pytest.raises(ValueError, match="phone_key_label_too_long"):
        render()


@pytest.mark.parametrize("function,target", [("line", ""), ("speed_dial", "*123"), ("park_call", "700")])
def test_real_core_resolved_non_dialog_keys_match_asset_reference(real_assets, function, target):
    _, profile, templates = decoded(real_assets, "fanvil/x3u-pro")
    _, _, reference, _ = real_assets
    runtime = SimpleNamespace(queues=None, endpoints=SimpleNamespace(resolve=lambda _value: None))
    phone = {"lines": [{"slot": "1", "endpoint_id": "sip:fixture"}], "keys": [
        {"slot": "1", "function": function, "line": "1", "target": target, "label": "SIP1"}]}
    context = context_for(real_assets, profile)
    context["keys"] = profile_keys.resolve_phone_keys(runtime, phone, profile)
    assert context["keys"][0]["event_package"] == ""
    assert context["keys"][0]["subscription_target"] == ""
    assert phone_profile.render_phone_bundle(profile, templates, context)[0] == reference.render(profile, templates, context)


@pytest.mark.parametrize("server,authority", [
    ("192.0.2.10", "192.0.2.10:5090"),
    ("2001:db8::10", "[2001:db8::10]:5090"),
    ("[2001:db8::10]", "[2001:db8::10]:5090"),
])
def test_snom_360_escaped_key_uses_its_line_uri(real_assets, server, authority):
    _, profile, templates = decoded(real_assets, "snom/360")
    endpoint = SimpleNamespace(name="Studio Audio", extension="", sip_uri_user="Studio Audio")
    runtime = SimpleNamespace(endpoints=SimpleNamespace(resolve={"sip:studio": endpoint}.get))
    phone = {"lines": [{"slot": "1", "endpoint_id": "sip:desk"}], "keys": [
        {"slot": "1", "line": "1", "function": "blf", "target": "sip:studio"}]}
    context = context_for(real_assets, profile)
    context["lines"][0].update(server=server, port=5090)

    def render():
        context["keys"] = profile_keys.resolve_phone_keys(runtime, phone, profile, sip_lines=context["lines"])
        files, _ = phone_profile.render_phone_bundle(profile, templates, context)
        key = ElementTree.fromstring(next(iter(files.values()))).find(".//fkey[@idx='0']")
        return key.text.strip()

    assert render() == f"blf sip:Studio%20Audio@{authority}"
    assert context["keys"][0]["dial_target"] == context["keys"][0]["subscription_target"]
    endpoint.sip_uri_user = "studio"
    assert render() == "blf studio"
    endpoint.extension = "426"
    assert render() == "blf 426"

    # Count the complete value and use a shorter public alias if available.
    endpoint.extension = ""
    endpoint.sip_uri_user = "a" * 45 + " office"
    endpoint.name = "Studio"
    assert render() == "blf Studio"
    endpoint.name = endpoint.sip_uri_user
    with pytest.raises(ValueError, match="phone_key_target_too_long"):
        render()


@pytest.mark.parametrize("mode", ["ldaps", "starttls"])
def test_real_ldap_profile_rejects_unmapped_transport_mode(real_assets, mode):
    _, profile, templates = decoded(real_assets, "fanvil/x3u-pro")
    _, _, reference, _ = real_assets
    context = context_for(real_assets, profile)
    context["directory"]["ldap"].update(host="192.0.2.10", mode=mode)
    for render in (reference.render, lambda *args: phone_profile.render_phone_bundle(*args)[0]):
        with pytest.raises(ValueError, match="phone_ldap_mode_unsupported"):
            render(profile, templates, context)


def test_ldap_tls_hint_cannot_silently_fall_back_to_plain(real_assets):
    _, profile, templates = decoded(real_assets, "fanvil/x3u-pro")
    _, _, reference, _ = real_assets
    context = context_for(real_assets, profile)
    context["directory"]["ldap"].update(host="192.0.2.10", tls=True)
    for render in (reference.render, lambda *args: phone_profile.render_phone_bundle(*args)[0]):
        with pytest.raises(ValueError, match="phone_ldap_mode_unsupported"):
            render(profile, templates, context)


@pytest.mark.parametrize("function,target", [("blf", "peer"), ("queue_login", "queue"),
    ("queue_pause", "queue"), ("park", "701")])
def test_dialog_key_functions_keep_their_subscription(real_assets, function, target):
    _, profile, _ = decoded(real_assets, "fanvil/x3u-pro")
    queue = SimpleNamespace(extension="1010", name="Queue", queue_id="stable-queue", members={"sip:fixture"})
    peer = SimpleNamespace(extension="430", sip_uri_user="peer", name="P4")
    runtime = SimpleNamespace(queues=SimpleNamespace(resolve=lambda _value: queue),
        endpoints=SimpleNamespace(resolve=lambda value: peer if value == "peer" else None))
    phone = {"lines": [{"slot": "1", "endpoint_id": "sip:fixture"}], "keys": [
        {"slot": "1", "function": function, "line": "1", "target": target, "label": "Key"}]}
    (key,) = profile_keys.resolve_phone_keys(runtime, phone, profile)
    assert key["event_package"] == "dialog" and key["subscription_target"] == key["dial_target"]


@pytest.mark.parametrize("model", ["fanvil/h2u-v2", "grandstream/grp2612", "snom/300", "yealink/cp860"])
def test_direct_number_key_dials_and_has_a_lamp_on_every_vendor(real_assets, model):
    _, profile, templates = decoded(real_assets, model)
    context = context_for(real_assets, profile)
    slot = next(str(slot["slot"]) for slot in profile["capabilities"]["key_slots"]
                if "queue_pause" in slot["functions"] and not slot.get("reserved"))
    phone = {"lines": [{"slot": "1", "endpoint_id": "sip:fixture"}], "keys": [
        {"slot": slot, "function": "direct_number", "line": "1", "target": "", "label": "Direct"}]}
    context["keys"] = profile_keys.resolve_phone_keys(SimpleNamespace(), phone, profile)
    files = phone_profile.render_phone_bundle(profile, templates, context)[0]
    assert "directnumber" in str(files)


def minimal_bundle(files):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, value in files.items():
            archive.writestr(path, value)
    raw = buffer.getvalue()
    return raw, {"id": "fanvil/fixture", "capabilities": {},
                 "bundle": {"size": len(raw), "sha256": sha256(raw).hexdigest()}}


def test_decoder_checks_digest_before_parsing_archive():
    raw, metadata = minimal_bundle({"ignored": b"test"})
    with pytest.raises(ValueError, match="digest_mismatch"):
        catalog_module.decode_profile_bundle(raw + b"tampered", metadata)


@pytest.mark.parametrize("path", ["../escape", "/absolute", "templates/../../escape", "bad\\path"])
def test_decoder_rejects_archive_path_escape_before_member_use(path):
    raw, metadata = minimal_bundle({path: b"not executable"})
    with pytest.raises(ValueError, match="invalid_profile_path"):
        catalog_module.decode_profile_bundle(raw, metadata)


def test_decoder_bundle_cannot_widen_manifest_capabilities():
    profile = {"schema_version": 1, "id": "fanvil/fixture", "capabilities": {"max_lines": 999}}
    raw, metadata = minimal_bundle({"profile.json": json.dumps(profile), "NOTICE": "fixture",
        "LICENSES/MPL-1.1.txt": "fixture", "templates/config.jinja2": "fixture"})
    with pytest.raises(ValueError, match="capabilities_mismatch"):
        catalog_module.decode_profile_bundle(raw, metadata)


def test_catalog_revision_covers_metadata_tampering():
    value = {"schema_version": 1, "profiles": [], "catalog_revision": "0"*64}
    with pytest.raises(ValueError, match="revision_mismatch"):
        catalog_module.validate_catalog(value)
