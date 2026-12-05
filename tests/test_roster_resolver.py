#!/usr/bin/env python3
"""Roster destination resolution contracts."""

from __future__ import annotations

from custom_components.voip_stack.drivers.sip.admission import route_refusal_response

from .voip_phase1_support import (
    roster,
    router,
    unittest,
)


class RosterResolverTest(unittest.TestCase):
    def test_directory_reference_survives_diagnostic_changes_and_export(self) -> None:
        entry, = roster.parse_roster_json([{
            "id": "desk",
            "metadata": {"endpoint_id": "original-account", "device_id": "phone"},
        }])
        entry.metadata["endpoint_id"] = "different-account"
        self.assertIs(roster.find_entry([entry], "original-account", include_internal_ids=True), entry)
        self.assertIsNone(roster.find_entry([entry], "different-account", include_internal_ids=True))
        restored, = roster.parse_roster_json(roster.dump_roster_json([entry]))
        self.assertEqual(restored.reference, entry.reference)

    def test_application_identity_and_timeout_survive_public_metadata_changes(self):
        from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory

        declared, = roster.parse_roster_json([{
            "id": "welcome", "metadata": {"virtual_endpoint": "automation", "automation_timeout": 47},
        }])
        directory = PhoneDirectory([declared])
        view, = directory.snapshot()
        view.metadata.update(virtual_endpoint="paging", automation_timeout=400)
        self.assertEqual(view.service_identity(roster.DirectoryService.AUTOMATION), "welcome")
        self.assertEqual(view.require_application_timeout(), 47)
        restored, = roster.parse_roster_json(roster.dump_roster_json([view]))
        self.assertEqual(restored.service, declared.service)
        self.assertEqual(restored.require_application_timeout(), 47)
        self.assertEqual(directory.snapshot()[0].metadata, declared.metadata)

    def test_application_duration_keeps_distinct_import_and_admission_boundaries(self):
        record = {"virtual_endpoint": "automation", "automation_timeout": 400}
        with self.assertRaisesRegex(roster.RosterError, "automation_timeout"):
            roster.parse_roster_json([{"id": "welcome", "metadata": record}])
        for kind, value, policy in (("automation", 400, "automation_timeout"),
                                    ("automation", True, "automation_timeout"),
                                    ("paging", 601, "announcement_timeout"),
                                    ("paging", None, "announcement_timeout")):
            contact = roster.RosterEntry("test", metadata={"virtual_endpoint": kind, "automation_timeout": value})
            with self.subTest(kind=kind, value=value), self.assertRaisesRegex(ValueError, policy):
                contact.require_application_timeout()
        page = roster.RosterEntry("test", metadata={"virtual_endpoint": "paging", "automation_timeout": 400})
        self.assertEqual(page.require_application_timeout(), 400)

    def test_route_decisions(self) -> None:
        entries = roster.parse_roster_json(
            {
                "contacts": [
                    {"id": "HA", "address": "192.168.1.10"},
                    {"id": "Cucina", "address": "192.168.1.30"},
                    {
                        "id": "Studio",
                        "address": "192.168.1.31",
                        "metadata": {"sip_transport": "tcp"},
                    },
                    {"id": "Corridoio"},
                    {"id": "Nonna", "number": "+12025550100"},
                ]
            }
        )
        ha_uri = "sip:Home@192.168.1.10;transport=tcp"
        cucina = router.resolve_esp_origin("Cucina", entries, ha_uri)
        self.assertEqual(cucina.action, router.RouteAction.DIRECT)
        self.assertEqual(cucina.sip_uri, "sip:Cucina@192.168.1.30")

        studio = router.resolve_esp_origin("Studio", entries, ha_uri)
        self.assertEqual(studio.action, router.RouteAction.DIRECT)
        self.assertEqual(studio.sip_uri, "sip:Studio@192.168.1.31;transport=tcp")

        corridoio = router.resolve_esp_origin("Corridoio", entries, ha_uri)
        self.assertEqual(corridoio.action, router.RouteAction.BRIDGE)
        self.assertEqual(corridoio.sip_uri, "sip:Corridoio@192.168.1.10;transport=tcp")

        phone_from_esp = router.resolve_esp_origin("Nonna", entries, ha_uri)
        self.assertEqual(phone_from_esp.action, router.RouteAction.BRIDGE)
        self.assertEqual(phone_from_esp.target, "Nonna")

        phone_from_ha = router.resolve_ha_router("Nonna", entries, trunk_ready=True)
        self.assertEqual(phone_from_ha.action, router.RouteAction.TRUNK)
        self.assertEqual(phone_from_ha.target, "+12025550100")

    def test_explicit_sip_uri_and_name_at_ip(self) -> None:
        entries = roster.parse_roster_json([{"id": "HA", "address": "192.168.1.10"}])
        self.assertEqual(
            router.resolve_esp_origin("sip:Cucina@192.168.1.30", entries, "sip:Home@192.168.1.10").sip_uri,
            "sip:Cucina@192.168.1.30",
        )
        self.assertEqual(
            router.resolve_esp_origin("Cucina@192.168.1.30", entries, "sip:Home@192.168.1.10").sip_uri,
            "sip:Cucina@192.168.1.30",
        )

    def test_sip_transport_is_separate_from_endpoint_transport(self) -> None:
        entries = roster.parse_roster_json(
            {
                "contacts": [
                    {
                        "id": "Casa",
                        "address": "192.168.1.10",
                        "metadata": {"sip_transport": "tcp", "sip_port": 5060},
                    },
                    {
                        "id": "Cucina",
                        "address": "192.168.1.30",
                        "metadata": {"sip_transport": "tcp", "sip_port": 5060},
                    },
                    {
                        "id": "Salotto",
                        "address": "192.168.1.31",
                        "metadata": {"sip_transport": "udp", "sip_port": 5060},
                    },
                ]
            }
        )
        self.assertEqual(
            router.resolve_esp_origin("Cucina", entries, "sip:Casa@192.168.1.10;transport=tcp").sip_uri,
            "sip:Cucina@192.168.1.30;transport=tcp",
        )
        self.assertEqual(
            router.resolve_esp_origin("Salotto", entries, "sip:Casa@192.168.1.10;transport=tcp").sip_uri,
            "sip:Salotto@192.168.1.31;transport=udp",
        )
        bridged_entries = [
            entries[0],
            entries[1],
            roster.RosterEntry(
                id="Salotto",
                address="192.168.1.31",
                ha_bridge=True,
                metadata={"sip_transport": "udp", "sip_port": 5060},
            ),
        ]
        self.assertEqual(
            router.resolve_esp_origin(
                "Salotto",
                bridged_entries,
                "sip:Casa@192.168.1.10;transport=tcp",
            ).sip_uri,
            "sip:Salotto@192.168.1.10;transport=tcp",
        )


def test_duplicate_numeric_extension_cannot_select_first_phone_or_fall_through_to_trunk():
    entries = [
        roster.RosterEntry(id="Spotpear", name="Spotpear", extension="1000", address="192.0.2.30"),
        roster.RosterEntry(id="Assist", name="Assist", extension="1000", metadata={"virtual_endpoint": "assist_pipeline"}),
    ]
    for order in (entries, list(reversed(entries))):
        result = router.resolve_ha_router("1000", order, trunk_ready=True)
        assert result.action == router.RouteAction.REJECT
        assert route_refusal_response(result).status == 485
        assert result.reason.value == "ambiguous_extension"
        assert router.resolve_ha_router("Spotpear", order).sip_uri == "sip:Spotpear@192.0.2.30"
        assert router.resolve_ha_router("Assist", order).action == router.RouteAction.ASSIST
    entries[1] = roster.RosterEntry(id="Assist", name="Assist", extension="1001", metadata={"virtual_endpoint": "assist_pipeline"})
    assert router.resolve_ha_router("1000", entries).action == router.RouteAction.FORWARD


def test_registered_contacts_override_static_routes_and_survive_v2_export():
    previous = "sip:desk@192.0.2.1:5092"
    current = "sip:desk@[2001:db8::10]:5093;transport=tcp"

    def resolve(fields, target):
        rows = roster.parse_roster_json([{
            "id": "desk", "extension": "204", "sip_uri": previous,
            "metadata": {"endpoint_kind": "sip_account", **fields},
        }])
        return router.resolve_ha_router(target, roster.parse_roster_json(roster.dump_roster_json(rows)))

    assert resolve({}, "204").sip_uri == previous
    bindings = {"sip_contacts": [{"uri": current}]}
    assert resolve(bindings, "204").sip_uri == current
    assert resolve(bindings, current).action == router.RouteAction.FORWARD
    for target in ("desk", "204", previous):
        assert resolve({"sip_contacts": []}, target).reason == router.RouteReason.TARGET_UNREACHABLE
    assert resolve({"sip_contacts": [], "local_ha": True}, "desk").action == router.RouteAction.ANSWER_HA


def test_retired_address_only_account_cannot_be_reached_by_its_full_uri():
    entry, = roster.parse_roster_json([{
        "id": "desk", "address": "192.0.2.10",
        "metadata": {"endpoint_kind": "sip_account", "sip_contacts": []},
    }])
    decision = router.resolve_ha_router("sip:desk@192.0.2.10", [entry])
    assert decision.reason == router.RouteReason.TARGET_UNREACHABLE
    assert decision.entry == entry


def test_native_user_and_local_ipv6_gateway_keep_wire_identity_and_transport():
    entries = roster.parse_roster_json([{
        "id": "P4+Hall", "address": "2001:db8::40", "metadata": {"endpoint_kind": "esphome"},
    }])
    direct = router.resolve_esp_origin("P4+Hall", entries, "")
    assert direct.sip_uri == "sip:P4+Hall@[2001:db8::40]"
    gateway = "sips:home@[2001:db8::50]:5071;Transport=TLS"
    bridged = router.resolve_esp_origin("204", entries, gateway)
    assert bridged.sip_uri == "sips:204@[2001:db8::50]:5071;transport=tls"
