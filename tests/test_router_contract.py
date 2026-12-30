#!/usr/bin/env python3
"""Inbound and outbound route selection contracts."""

from __future__ import annotations

from custom_components.voip_stack.drivers.sip.admission import route_refusal_response
from .voip_phase1_support import (
    roster,
    router,
    unittest,
)


class RouterContractTest(unittest.TestCase):
    def test_a_trunk_receives_only_the_digits_of_a_typed_or_pasted_number(self) -> None:
        contact = roster.RosterEntry("office", name="Office", number="+39 055 555-0142")
        for target, dialed in (
            ("055 555 0142", "0555550142"), ("+39 055 555-0142", "+390555550142"),
            ("(055) 555.0142", "0555550142"), ("055/5550142", "0555550142"),
            ("0555550142", "0555550142"), ("*31#0555550142", "*31#0555550142"), ("*42", "*42"),
        ):
            with self.subTest(target=target):
                decision = router.resolve_ha_router(target, [contact], trunk_ready=True)
                self.assertEqual((decision.action, decision.target), (router.RouteAction.TRUNK, dialed))
                explicit = router.explicit_trunk_route(target, [contact], "line", trunk_ready=True)
                self.assertEqual((explicit.action, explicit.target), (router.RouteAction.TRUNK, dialed))
        named = router.resolve_ha_router("Office", [contact], trunk_ready=True)
        self.assertEqual(named.target, "+390555550142")
        # A local name or extension is still matched exactly as it was typed.
        local = roster.RosterEntry("room", name="101 - 2", extension="1012", sip_uri="sip:room@192.0.2.9")
        self.assertIs(router.resolve_ha_router("101 - 2", [local], trunk_ready=True).entry, local)

    def test_selected_phone_and_literal_names_take_precedence_over_dial_syntax(self) -> None:
        ha = "sip:pbx@192.0.2.12"
        for name, user in (
            ("Reception@Hotel", "Reception%40Hotel"),
            ("Caffè 20%@Casa", "Caff%C3%A8%2020%25%40Casa"),
            ("*42", "*42"),
            ("*123#", "*123%23"),
        ):
            with self.subTest(name=name):
                phone = roster.RosterEntry(
                    "desk-record", name=name, sip_uri=f"sip:{user}@192.0.2.14", extension="204",
                    metadata={"endpoint_kind": "sip_account", "endpoint_id": "account-selected",
                              "device_id": "selected-ha-device"},
                )
                # Older persisted rosters can have the same normalized spelling.
                other = roster.RosterEntry(roster.normalize_roster_key(name), address="192.0.2.25")
                entries = [other, phone]
                for target in (name, phone.id, "204"):
                    decision = router.resolve_ha_router(target, entries, trunk_ready=True)
                    self.assertIs(decision.entry, phone)
                    self.assertEqual(decision.sip_uri, phone.sip_uri)
                self.assertIs(router.resolve_esp_origin(name, entries, ha).entry, phone)
                inbound = router.route_inbound_trunk(
                    router.CallContext(call_id="selection", direction="inbound", origin="trunk", route_hint=name), entries)
                self.assertIs(inbound.entry, phone)

    def test_public_dial_string_cannot_select_a_different_phone_by_registry_id(self):
        casa = roster.RosterEntry("Casa", name="Casa", extension="101", sip_uri="sip:Casa@192.0.2.1")
        other = roster.RosterEntry("Studio", name="Studio", sip_uri="sip:Studio@192.0.2.2",
                                   metadata={"endpoint_id": "Casa", "device_id": "54da57478a40e69420df7586730f6706"})
        for entries in ([other, casa], [casa, other]):
            for dialed in ("Casa", "101"):
                decision = router.resolve_ha_router(dialed, entries)
                self.assertIs(decision.entry, casa)
                self.assertEqual(decision.sip_uri, casa.sip_uri)
            self.assertIsNone(router.resolve_ha_router(other.metadata["device_id"], entries).entry)

    def test_uri_and_unclaimed_external_shortcuts_remain_explicit(self) -> None:
        lookalikes = [roster.RosterEntry("ReceptionHotel", address="192.0.2.14"),
                      roster.RosterEntry("42", address="192.0.2.15")]
        for target in ("Reception@Hotel", "sip:Reception@Hotel", "sips:Reception@Hotel", "sip:pbx.example"):
            with self.subTest(target=target):
                entries = lookalikes if target == "Reception@Hotel" else [
                    *lookalikes, roster.RosterEntry(target, address="192.0.2.16")]
                decision = router.resolve_ha_router(target, entries)
                self.assertEqual(decision.action, router.RouteAction.DIRECT)
                self.assertEqual(decision.sip_uri, target if target.startswith(("sip:", "sips:")) else f"sip:{target}")
        self.assertEqual(router.resolve_ha_router("*42", lookalikes, trunk_ready=True).action, router.RouteAction.TRUNK)
        disabled = roster.RosterEntry("*42", enabled=False)
        self.assertEqual(route_refusal_response(router.resolve_ha_router("*42", [*lookalikes, disabled], trunk_ready=True)).status, 403)

    def test_secure_sip_uri_stays_on_the_direct_tls_route(self) -> None:
        target = "sips:door@pbx.example:5061"
        decision = router.resolve_ha_router(target, [], trunk_ready=True)
        self.assertEqual(decision.action, router.RouteAction.DIRECT)
        self.assertEqual(decision.sip_uri, target)
        self.assertEqual(decision.reason, router.RouteReason.DIRECT_URI)

    def test_trusted_inbound_automation_can_select_a_direct_sip_uri(self) -> None:
        target = "sip:callee@127.0.0.1:20020"
        context = router.CallContext(call_id="direct-automation", direction="inbound", origin="trunk", route_hint=target)
        decision = router.route_inbound_trunk(context, [])
        self.assertEqual(decision.action, router.RouteAction.DIRECT)
        self.assertEqual(decision.sip_uri, target)

    def _matrix_entries(self):
        return roster.parse_roster_json(
            [
                {
                    "id": "Casa",
                    "name": "Casa",
                    "address": "192.168.1.10",
                    "metadata": {"local_ha": True, "sip_transport": "tcp", "sip_port": 5060},
                },
                {
                    "id": "Spotpear",
                    "name": "Spotpear",
                    "address": "192.168.1.31",
                    "extension": "101",
                    "metadata": {"sip_transport": "udp", "sip_port": 5060},
                },
                {
                    "id": "WS3",
                    "name": "WS3",
                    "address": "192.168.1.47",
                    "extension": "102",
                    "metadata": {"sip_transport": "udp", "sip_port": 5060},
                },
                {
                    "id": "Zoiper",
                    "name": "Zoiper",
                    "sip_uri": "sip:Zoiper@192.168.1.17:57029;transport=tcp",
                    "extension": "201",
                    "metadata": {"registered": True, "sip_transport": "tcp"},
                },
                {"id": "Daniele", "name": "Daniele", "number": "3510000000"},
            ]
        )

    def test_dialplan_matrix_core_routes(self) -> None:
        entries = self._matrix_entries()
        ha_uri = "sip:Casa@192.168.1.10:5060;transport=tcp"

        cases = [
            (
                "ESP calls HA by name",
                router.resolve_esp_origin("Casa", entries, ha_uri),
                router.RouteAction.DIRECT,
                "sip:Casa@192.168.1.10;transport=tcp",
                "Casa",
            ),
            (
                "ESP calls external contact by name through HA",
                router.resolve_esp_origin("Daniele", entries, ha_uri),
                router.RouteAction.BRIDGE,
                "sip:Daniele@192.168.1.10;transport=tcp",
                "Daniele",
            ),
            (
                "ESP dials internal extension through HA",
                router.resolve_esp_origin("101", entries, ha_uri),
                router.RouteAction.BRIDGE,
                "sip:101@192.168.1.10;transport=tcp",
                "101",
            ),
            (
                "ESP calls another ESP by name direct",
                router.resolve_esp_origin("WS3", entries, ha_uri),
                router.RouteAction.DIRECT,
                "sip:WS3@192.168.1.47;transport=udp",
                "WS3",
            ),
            (
                "HA calls ESP by name",
                router.resolve_ha_router("Spotpear", entries, trunk_ready=True),
                router.RouteAction.FORWARD,
                "sip:Spotpear@192.168.1.31;transport=udp",
                "Spotpear",
            ),
            (
                "HA calls ESP by extension",
                router.resolve_ha_router("101", entries, trunk_ready=True),
                router.RouteAction.FORWARD,
                "sip:Spotpear@192.168.1.31;transport=udp",
                "Spotpear",
            ),
            (
                "HA calls registered softphone",
                router.resolve_ha_router("Zoiper", entries, trunk_ready=True),
                router.RouteAction.FORWARD,
                "sip:Zoiper@192.168.1.17:57029;transport=tcp",
                "Zoiper",
            ),
            (
                "HA calls external contact number via trunk",
                router.resolve_ha_router("Daniele", entries, trunk_ready=True),
                router.RouteAction.TRUNK,
                "",
                "3510000000",
            ),
            (
                "HA calls raw external number via trunk",
                router.resolve_ha_router("3510000000", entries, trunk_ready=True),
                router.RouteAction.TRUNK,
                "",
                "3510000000",
            ),
        ]
        for label, decision, action, sip_uri, target in cases:
            with self.subTest(label):
                self.assertEqual(decision.action, action)
                self.assertEqual(decision.target, target)
                if sip_uri:
                    self.assertEqual(decision.sip_uri, sip_uri)

    def test_dialplan_matrix_inbound_trunk_and_failures(self) -> None:
        entries = self._matrix_entries()
        no_hint = router.route_inbound_trunk(
            router.CallContext(call_id="in-1", direction="inbound", origin="trunk"),
            entries,
            trunk_ready=True,
        )
        self.assertEqual(no_hint.action, router.RouteAction.ANSWER_HA)

        extension_hint = router.route_inbound_trunk(
            router.CallContext(
                call_id="in-2",
                direction="inbound",
                origin="trunk",
                route_hint="101",
            ),
            entries,
            trunk_ready=True,
        )
        self.assertEqual(extension_hint.action, router.RouteAction.FORWARD)
        self.assertEqual(extension_hint.target, "Spotpear")

        external_number_hint = router.route_inbound_trunk(
            router.CallContext(
                call_id="in-3",
                direction="inbound",
                origin="trunk",
                route_hint="3510000000",
            ),
            entries,
            trunk_ready=True,
        )
        self.assertEqual(external_number_hint.action, router.RouteAction.REJECT)
        self.assertEqual(external_number_hint.reason, router.RouteReason.ROUTE_NOT_FOUND)

        missing_trunk = router.resolve_ha_router("Daniele", entries, trunk_ready=False)
        self.assertEqual(missing_trunk.action, router.RouteAction.REJECT)
        self.assertEqual(missing_trunk.reason, router.RouteReason.TRUNK_UNAVAILABLE)

    def test_esp_numeric_target_always_bridges_to_ha(self) -> None:
        entries = roster.parse_roster_json(
            [
                {"id": "HA", "address": "192.168.1.10"},
                {"id": "200", "address": "192.168.1.20", "metadata": {"sip_transport": "udp"}},
            ]
        )
        decision = router.resolve_esp_origin("200", entries, "sip:200@192.168.1.10;transport=tcp")
        self.assertEqual(decision.action, router.RouteAction.BRIDGE)
        self.assertEqual(decision.reason, router.RouteReason.NUMBER_VIA_HA)
        self.assertEqual(decision.sip_uri, "sip:200@192.168.1.10;transport=tcp")

    def test_ha_router_extension_forwards_to_esp(self) -> None:
        entries = roster.parse_roster_json(
            [{"id": "200", "name": "WS3", "address": "192.168.1.47", "metadata": {"sip_transport": "udp"}}]
        )
        decision = router.resolve_ha_router("200", entries, trunk_ready=False)
        self.assertEqual(decision.action, router.RouteAction.FORWARD)
        self.assertEqual(decision.target, "200")
        self.assertEqual(decision.sip_uri, "sip:200@192.168.1.47;transport=udp")

    def test_ha_router_extension_alias_forwards_to_esp(self) -> None:
        entries = roster.parse_roster_json(
            [
                {
                    "id": "Spotpear",
                    "name": "Spotpear Ball v2",
                    "address": "192.168.1.31",
                    "extension": "200",
                    "metadata": {"sip_transport": "udp"},
                }
            ]
        )
        decision = router.resolve_ha_router("200", entries, trunk_ready=False)
        self.assertEqual(decision.action, router.RouteAction.FORWARD)
        self.assertEqual(decision.target, "Spotpear")
        self.assertEqual(decision.sip_uri, "sip:Spotpear@192.168.1.31;transport=udp")

    def test_manual_phonebook_number_overrides_discovered_endpoint_without_duplicate(self) -> None:
        discovered = roster.parse_roster_json(
            [
                {
                    "id": "Spotpear",
                    "name": "Spotpear Ball v2",
                    "address": "192.168.1.31",
                    "metadata": {"sip_transport": "udp", "sip_port": 5060},
                }
            ]
        )
        manual = roster.parse_roster_json(
            [{"id": "Spotpear", "name": "Spotpear Ball v2", "number": "200"}]
        )
        merged = roster.merge_roster_overrides(discovered, manual)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].address, "192.168.1.31")
        self.assertEqual(merged[0].number, "200")
        self.assertEqual(merged[0].metadata["sip_transport"], "udp")

    def test_overrides_choose_first_eligible_row_across_aliases_and_explicit_ids(self):
        account = roster.RosterEntry("418", name="Avery Example",
            metadata={"endpoint_kind": "sip_account", "endpoint_id": "sip:418", "device_id": "desk"})
        contact = roster.RosterEntry("card", name="avery-example", address="192.0.2.2")
        later = roster.RosterEntry("later", name="Other", metadata={"endpoint_id": "last"})
        update = roster.RosterEntry("new", name="Avery%20Example", number="5550100",
            metadata={"contact_source": "manual", "endpoint_id": "last"})
        # The account is ineligible by label. The first matching contact
        # precedes the later explicit endpoint, as in the ordered scan.
        rows = roster.merge_roster_overrides([account, contact, later], [update])
        self.assertEqual([row.id for row in rows], ["418", "new", "later"])
        self.assertEqual(rows[1].address, contact.address)
        self.assertIs(rows[0], account)
        self.assertIs(rows[2], later)
        explicit = roster.RosterEntry("fixed", metadata={"contact_source": "manual", "device_id": "desk"})
        self.assertEqual(roster.merge_roster_overrides([account], [explicit])[0].id, "fixed")

    def test_later_overrides_see_current_aliases_and_device_ids_only(self):
        first = roster.RosterEntry("original", name="Old name", address="192.0.2.1",
            metadata={"endpoint_id": "desk", "device_id": "previous"})
        renamed = roster.RosterEntry("new", name="New name",
            metadata={"endpoint_id": "desk", "device_id": "replacement"})
        added = roster.RosterEntry("original", name="Old name", address="192.0.2.2",
            metadata={"device_id": "previous"})
        update_new = roster.RosterEntry("a", name="NEW-name", number="100")
        update_added = roster.RosterEntry("b", name="old.name", number="200")
        rows = roster.merge_roster_overrides([first], [renamed, added, update_new, update_added])
        self.assertEqual([(row.id, row.number, row.address) for row in rows],
                         [("a", "100", first.address), ("b", "200", added.address)])

    def test_ha_router_decodes_sip_uri_user_for_phonebook_lookup(self) -> None:
        entries = roster.parse_roster_json(
            [
                {
                    "id": "Waveshare S3 Audio",
                    "address": "192.168.1.47",
                    "metadata": {"sip_transport": "udp"},
                }
            ]
        )
        decision = router.resolve_ha_router("Waveshare%20S3%20Audio", entries, trunk_ready=False)
        self.assertEqual(decision.action, router.RouteAction.FORWARD)
        self.assertEqual(decision.target, "Waveshare S3 Audio")
        self.assertEqual(decision.sip_uri, "sip:Waveshare_S3_Audio@192.168.1.47;transport=udp")

    def test_ha_router_explicit_sip_uri_routes_without_phonebook_entry(self) -> None:
        decision = router.resolve_ha_router("sip:LabPhone@192.168.1.60:5062;transport=tcp", [], trunk_ready=False)
        self.assertEqual(decision.action, router.RouteAction.DIRECT)
        self.assertEqual(decision.target, "sip:LabPhone@192.168.1.60:5062;transport=tcp")
        self.assertEqual(decision.sip_uri, "sip:LabPhone@192.168.1.60:5062;transport=tcp")
        self.assertIsNone(decision.entry)

    def test_ha_router_address_port_transport_contract_builds_direct_uri(self) -> None:
        entries = roster.parse_roster_json(
            [
                {
                    "id": "Desk",
                    "name": "Desk",
                    "address": "192.168.1.55",
                    "port": 5070,
                    "metadata": {"transport": "tcp"},
                }
            ]
        )
        decision = router.resolve_ha_router("Desk", entries, trunk_ready=False)
        self.assertEqual(decision.action, router.RouteAction.FORWARD)
        self.assertEqual(decision.target, "Desk")
        self.assertEqual(decision.sip_uri, "sip:Desk@192.168.1.55:5070;transport=tcp")

    def test_ha_router_public_number_requires_ready_trunk(self) -> None:
        # Reserved fictional 555-01xx input. This is a pure router test and
        # must never create signaling, DNS or network traffic.
        number = "+12025550100"
        unavailable = router.resolve_ha_router(number, [], trunk_ready=False)
        self.assertEqual(unavailable.action, router.RouteAction.REJECT)
        self.assertEqual(route_refusal_response(unavailable).status, 503)
        self.assertEqual(
            unavailable.reason,
            router.RouteReason.TRUNK_UNAVAILABLE,
        )
        ready = router.resolve_ha_router(number, [], trunk_ready=True)
        self.assertEqual(ready.action, router.RouteAction.TRUNK)
        self.assertEqual(ready.target, number)

    def test_trunk_service_code_preserves_prefix_and_bypasses_local_extension(self) -> None:
        entries = roster.parse_roster_json(
            [
                {
                    "id": "Fritz App",
                    "name": "Fritz App",
                    "address": "192.0.2.61",
                    "extension": "621",
                }
            ]
        )

        ready = router.resolve_ha_router("**621", entries, trunk_ready=True)
        self.assertEqual(ready.action, router.RouteAction.TRUNK)
        self.assertEqual(ready.target, "**621")
        self.assertEqual(ready.source, "trunk")

        unavailable = router.resolve_ha_router(
            "**621", entries, trunk_ready=False
        )
        self.assertEqual(unavailable.action, router.RouteAction.REJECT)
        self.assertEqual(unavailable.target, "**621")
        self.assertEqual(route_refusal_response(unavailable).status, 503)
        self.assertEqual(
            unavailable.reason,
            router.RouteReason.TRUNK_UNAVAILABLE,
        )

    def test_roster_contact_fields_are_data_driven(self) -> None:
        entries = roster.parse_roster_json(
            [
                {"name": "Daniele", "number": "3510000000"},
                {"name": "Spotpear", "address": "192.168.1.31", "extension": "101"},
                {"name": "Desk", "address": "192.168.1.55", "metadata": {"sip_transport": "udp"}},
                {"name": "Logical HA Target"},
            ]
        )
        self.assertEqual(entries[0].number, "3510000000")
        self.assertEqual(entries[1].extension, "101")
        self.assertEqual(entries[2].address, "192.168.1.55")
        self.assertEqual(entries[3].id, "Logical HA Target")

    def test_ha_router_name_with_number_and_no_endpoint_uses_trunk(self) -> None:
        entries = roster.parse_roster_json(
            [{"id": "Daniele", "name": "Daniele", "number": "3510000000"}]
        )
        unavailable = router.resolve_ha_router("Daniele", entries, trunk_ready=False)
        self.assertEqual(unavailable.action, router.RouteAction.REJECT)
        self.assertEqual(unavailable.target, "3510000000")
        self.assertEqual(unavailable.reason, router.RouteReason.TRUNK_UNAVAILABLE)
        ready = router.resolve_ha_router("Daniele", entries, trunk_ready=True)
        self.assertEqual(ready.action, router.RouteAction.TRUNK)
        self.assertEqual(ready.target, "3510000000")

    def test_ha_router_extension_resolves_internal_endpoint_not_trunk_number(self) -> None:
        entries = roster.parse_roster_json(
            [
                {
                    "id": "Spotpear",
                    "name": "Spotpear Ball v2",
                    "address": "192.168.1.31",
                    "extension": "101",
                    "metadata": {"sip_transport": "udp"},
                },
                {"id": "Daniele", "name": "Daniele", "number": "101"},
            ]
        )
        internal = router.resolve_ha_router("101", entries, trunk_ready=True)
        self.assertEqual(internal.action, router.RouteAction.FORWARD)
        self.assertEqual(internal.target, "Spotpear")
        self.assertIn("192.168.1.31", internal.sip_uri)

        external = router.resolve_ha_router("Daniele", entries, trunk_ready=True)
        self.assertEqual(external.action, router.RouteAction.TRUNK)
        self.assertEqual(external.target, "101")

    def test_ha_router_name_only_contact_answers_ha(self) -> None:
        entries = roster.parse_roster_json([{"id": "Casa Logica", "name": "Casa Logica"}])
        decision = router.resolve_ha_router("Casa Logica", entries, trunk_ready=True)
        self.assertEqual(decision.action, router.RouteAction.ANSWER_HA)
        self.assertEqual(decision.reason, router.RouteReason.NAME_VIA_HA)

    def test_trunk_inbound_no_hint_answers_ha(self) -> None:
        ctx = router.CallContext(call_id="trunk-1", direction="inbound", origin="trunk")
        decision = router.route_inbound_trunk(ctx, [], trunk_ready=False)
        self.assertEqual(decision.action, router.RouteAction.ANSWER_HA)

    def test_trunk_inbound_unknown_hint_rejects_route_not_found(self) -> None:
        ctx = router.CallContext(
            call_id="trunk-2",
            direction="inbound",
            origin="trunk",
            route_hint="999",
        )
        decision = router.route_inbound_trunk(ctx, [], trunk_ready=False)
        self.assertEqual(decision.action, router.RouteAction.REJECT)
        self.assertEqual(decision.reason, router.RouteReason.ROUTE_NOT_FOUND)
        self.assertEqual(route_refusal_response(decision).status, 404)

    def test_trunk_inbound_hint_resolves_phonebook_extension_alias(self) -> None:
        entries = roster.parse_roster_json(
            [
                {
                    "id": "Spotpear",
                    "name": "Spotpear Ball v2",
                    "address": "192.168.1.31",
                    "extension": "200",
                    "metadata": {"sip_transport": "udp"},
                }
            ]
        )
        ctx = router.CallContext(
            call_id="trunk-3",
            direction="inbound",
            origin="trunk",
            route_hint="200",
        )
        decision = router.route_inbound_trunk(ctx, entries, trunk_ready=False)
        self.assertEqual(decision.action, router.RouteAction.FORWARD)
        self.assertEqual(decision.target, "Spotpear")

    def test_disabled_entry_rejects(self) -> None:
        entries = roster.parse_roster_json(
            [{"id": "WS3", "address": "192.168.1.47", "enabled": False}]
        )
        decision = router.resolve_ha_router("WS3", entries, trunk_ready=False)
        self.assertEqual(decision.action, router.RouteAction.REJECT)
        self.assertEqual(decision.reason, router.RouteReason.TARGET_DISABLED)
