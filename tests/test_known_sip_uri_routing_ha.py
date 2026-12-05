"""Configured SIP addresses retain phonebook policy and normal controller access."""

from custom_components.voip_stack.drivers.sip.admission import route_refusal_response
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from dataclasses import replace

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import Unauthorized

from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteReason
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
)

pytestmark = pytest.mark.ha


def saved_contact():
    return RosterEntry('saved-door', name='Door', sip_uri='sip:door@192.0.2.10',
                       metadata={'sip_profile': 'dahua'})


def test_exact_saved_uri_keeps_the_route_and_policy_of_the_saved_name():
    contact = saved_contact()
    baseline = resolve_ha_router(contact.name, [contact])
    selected = resolve_ha_router(contact.sip_uri, [contact])
    assert baseline.action is RouteAction.FORWARD
    assert selected == baseline
    assert selected.entry is contact
    assert selected.reason is not RouteReason.DIRECT_URI
    assert selected.entry.metadata['sip_profile'] == 'dahua'
    generated = RosterEntry('alice', name='Kitchen', address='192.0.2.20', port=5070,
                            metadata={'endpoint_kind': 'sip_account', 'sip_transport': 'tcp'})
    assert resolve_ha_router('sip:alice@192.0.2.20:5070;transport=tcp', [generated]) == resolve_ha_router('alice', [generated])


@pytest.mark.parametrize('target', [
    'sip:door@192.0.2.11', 'sip:another@192.0.2.10',
    'sip:door@192.0.2.10:5070', 'sip:door@192.0.2.10;transport=tcp',
    'sip:door@192.0.2.10?Subject=altered', 'sips:door@192.0.2.10',
])
def test_unconfigured_or_modified_uri_remains_an_ad_hoc_destination(target):
    route = resolve_ha_router(target, [saved_contact()])
    assert route.action is RouteAction.DIRECT
    assert route.reason is RouteReason.DIRECT_URI
    assert route.entry is None
    assert route.sip_uri == target


def test_saved_uri_enforces_disabled_and_ambiguous_contact_policy():
    contact = saved_contact()
    disabled = resolve_ha_router(contact.sip_uri, [replace(contact, enabled=False)])
    assert route_refusal_response(disabled).status == 403
    assert disabled.reason is RouteReason.TARGET_DISABLED
    other = replace(contact, id='another-door', name='Another door', enabled=False,
                    metadata={'sip_profile': 'different-policy'})
    for rows in ([contact, other], [other, contact]):
        ambiguous = resolve_ha_router(contact.sip_uri, rows)
        assert route_refusal_response(ambiguous).status == 485
        assert ambiguous.reason is RouteReason.AMBIGUOUS_DESTINATION


@pytest.mark.parametrize('target,known', [
    ('Door', True), ('sip:door@192.0.2.10', True),
    ('sip:door@192.0.2.11', False), ('sip:door@192.0.2.10;transport=tcp', False),
])
@pytest.mark.parametrize('admin', [False, True])
async def test_real_browser_dispatch_keeps_known_contact_access_and_ad_hoc_admin_gate(
    hass, hass_admin_user, target, known, admin,
):
    from homeassistant.auth.const import GROUP_ID_USER
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.services import softphone_originate
    from custom_components.voip_stack.ha.composition.application_composition import compose_plan
    from custom_components.voip_stack.ha.composition.browser_document_runtime import bind_entry_documents
    from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.pbx.plan.plan import RouteLaunch, StepKind
    from .browser_document_test_inputs import connect_browser
    from .plan_test_inputs import plan_runtime, close_plan

    contact = saved_contact()
    lab = plan_runtime(hass, (contact,))
    user = (hass_admin_user if admin else
        await hass.auth.async_create_user("Phone controller", group_ids=[GROUP_ID_USER]))
    assert bool(user.is_admin) is admin
    entity = er.async_get(hass).async_get_or_create(
        "event", "voip_stack", "known-uri-caller", config_entry=lab.entry
    )
    endpoint = PhoneEndpoint(
        endpoint_id="caller", name="Browser", username="caller", device_id="source",
        kind="browser", availability="offline", entity_ids=frozenset({entity.entity_id}),
    )
    lab.runtime.endpoints.register(endpoint)
    document_id = "known-uri-document"
    bind_entry_documents(hass, lab.runtime)
    connect_browser(lab.runtime, endpoint.endpoint_id, document_id=document_id, user_id=user.id)
    captured = []

    async def inspect_admitted_dial(execution, request):
        # This is the composed Plan's Dial entry boundary. It observes the
        # actual admitted source; it performs no SIP/media work or PBX policy.
        assert execution.step.kind is StepKind.DIAL
        decision = execution.step.decision
        assert decision.sip_uri == (contact.sip_uri if known else target)
        # PhoneDirectory owns/copies both stored rows and returned snapshots.
        # Routing must preserve the configured value and policy, not the
        # caller's pre-directory Python object.
        assert decision.entry == (contact if known else None)
        if known:
            assert decision.entry is not contact
            assert decision.entry.metadata is not contact.metadata
            assert decision.entry.metadata["sip_profile"] == "dahua"
            assert decision.reason is not RouteReason.DIRECT_URI
        else:
            assert decision.reason is RouteReason.DIRECT_URI
        leg = request.source_driver.leg
        assert request.session.legs[leg.leg_id] is leg
        assert isinstance(document_audio_port(leg), FrameAudioPort)
        assert request.participant.audio_leg is document_audio_port(leg)
        grant = request.session.controllers.document_grant_for(leg.leg_id)
        assert grant.leg is leg and grant.document_id == document_id and grant.user_id == user.id
        assert not request.session.answer_committed
        captured.append((execution, request))
        return RouteLaunch(request.session, None)

    lab.runtime.plan = compose_plan(hass, lab.resolver, "192.0.2.1", dial=inspect_admitted_dial)
    call = ServiceCall(hass, "voip_stack", "call", {
        "device_id": endpoint.device_id, "destination": target, "media_client_id": document_id,
    }, context=Context(user_id=user.id))
    try:
        dispatch = softphone_originate.async_originate_browser_call(
            call, endpoint_id=endpoint.endpoint_id,
            browser_endpoint=lab.runtime.endpoints.require(endpoint.endpoint_id),
        )
        if not known and not admin:
            with pytest.raises(Unauthorized):
                await dispatch
            assert not captured and not lab.calls.sessions
        else:
            result = await dispatch
            assert len(captured) == 1
            execution, request = captured[0]
            assert result.call_id == request.session.call_id
            assert execution.step.decision.sip_uri == (contact.sip_uri if known else target)
            assert execution.step.decision.entry == (contact if known else None)
            assert lab.calls.get_session(result.call_id) is request.session
            assert not request.session.answer_committed
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await close_plan(lab)
    assert not lab.runtime.sip.sessions
    assert not lab.runtime.browser_documents.documents_for(endpoint.endpoint_id)
