"""HA origination admits one document source to the composed PBX Plan.

These replace nine isolated tests of the former browser dispatcher. Media offer
matrices remain in the fast lane at EndpointDialer; the Plan collaborators here
receive real Call/driver/frame-port objects rather than a synthetic SIP source.
"""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.services import browser_originate
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.media_archive import MediaArchive
from custom_components.voip_stack.ha.composition.application_composition import compose_plan
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.pbx.plan.plan import ApplicationResult, RouteLaunch, StepKind
from custom_components.voip_stack.pbx.call.observations import CallState
from custom_components.voip_stack.pbx.call.phases import SessionPhase
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
from custom_components.voip_stack.ha.sip.trunk_selection import TrunkSelection
from .browser_document_test_inputs import connect_browser
from .plan_test_inputs import plan_runtime, close_plan

pytestmark = pytest.mark.ha


def caller(lab, user, *, video=True):
    endpoint = PhoneEndpoint(
        "restricted",
        "Browser",
        "browser",
        device_id="caller-device",
        availability="available",
        entity_ids=frozenset({"event.browser_source"}),
        capabilities=frozenset({"audio", "dtmf"} | ({"video"} if video else set())),
    )
    lab.runtime.endpoints.register(endpoint)
    connect_browser(
        lab.runtime,
        endpoint.endpoint_id,
        document_id="originating-document",
        user_id=user.id,
    )
    return endpoint


def command(hass, user, destination, *, camera=False):
    return SimpleNamespace(
        hass=hass,
        context=Context(user_id=user.id),
        data={
            "destination": destination,
            "media_client_id": "originating-document",
            "send_video": camera,
            "receive_video": True,
        },
    )


def assert_native_source(lab, request):
    session, source = request.session, request.participant
    assert source.session is session and source.owner_leg_id in session.legs
    leg = session.legs[source.owner_leg_id]
    assert request.source_driver is leg.driver and leg.driver.leg is leg
    assert isinstance(source.audio_leg, FrameAudioPort)
    assert source.audio_leg is document_audio_port(leg)
    assert isinstance(request.source.recv_format, AudioFormat)
    assert not request.source.remote_rtp_host and request.source.remote_rtp_port == 0
    assert leg.media_client_id == "originating-document"
    grant = session.controllers.document_grant_for(leg.leg_id)
    assert (
        grant is not None
        and grant.leg is leg
        and grant.document_id == leg.media_client_id
    )
    assert lab.calls.get_session(session.call_id) is session
    assert len(lab.calls.sessions) == 1 and len(session.legs) == 1
    assert all(value.dialog is None for value in session.legs.values())
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    return source


@pytest.mark.parametrize(
    "camera,global_video,source_video,camera_allowed",
    [
        (False, True, True, True),
        (True, True, True, True),
        (True, False, True, True),
        (True, True, False, True),
        (True, True, True, False),
    ],
)
async def test_browser_destination_enters_same_plan_with_native_source(
    hass,
    hass_admin_user,
    camera,
    global_video,
    source_video,
    camera_allowed,
):
    entry = RosterEntry(
        "destination",
        name="Destination",
        metadata={
            "local_ha": True,
            "endpoint_id": "destination",
            "endpoint_kind": "browser",
        },
    )
    lab = plan_runtime(hass, [entry])
    endpoint = caller(lab, hass_admin_user, video=source_video)
    target = PhoneEndpoint(
        "destination", "Destination", "browser", availability="available"
    )
    lab.runtime.endpoints.register(target)
    connect_browser(lab.runtime, target.endpoint_id, document_id="destination-document")
    lab.runtime.transport_config.update(
        {CONF_SIP_VIDEO: global_video, CONF_VIDEO_CAMERA_SEND: camera_allowed}
    )
    received = []

    async def dial(execution, request):
        source = assert_native_source(lab, request)
        assert execution.step.kind is StepKind.DIAL
        assert execution.step.decision.action is RouteAction.GROUP
        assert (
            execution.step.decision.account.endpoint_id == target.endpoint_id
        )
        assert execution.step.decision.entry.id == entry.id
        assert source.caller_video_send is bool(
            camera and global_video and source_video and camera_allowed
        )
        assert source.caller_video_receive is bool(global_video and source_video)
        received.append(request)
        return RouteLaunch(request.session, None)

    lab.runtime.plan = compose_plan(hass, lab.resolver, "192.0.2.1", dial=dial)
    try:
        result = await browser_originate.async_originate_browser_call(
            command(hass, hass_admin_user, "Destination", camera=camera),
            endpoint_id=endpoint.endpoint_id,
            browser_endpoint=endpoint,
        )
        assert len(received) == 1 and result.call_id == received[0].session.call_id
        assert result.state == "connecting"
        assert received[0].session.routing_origin.origin == "ha"
        assert received[0].session.routing_permissions.endpoint_ids == (
            endpoint.endpoint_id,
        )
    finally:
        await close_plan(lab)


@pytest.mark.parametrize(("choice", "hidden"), [({}, False), ({"direct_number": True}, False), ({"direct_number": False}, True)])
async def test_a_call_keeps_the_choice_to_show_the_line_number(hass, hass_admin_user, choice, hidden):
    lab = plan_runtime(hass, [RosterEntry("destination", name="Destination", metadata={
        "local_ha": True, "endpoint_id": "destination", "endpoint_kind": "browser"})])
    endpoint = caller(lab, hass_admin_user)
    lab.runtime.endpoints.register(PhoneEndpoint("destination", "Destination", "browser", availability="available"))
    connect_browser(lab.runtime, "destination", document_id="destination-document")
    received = []

    async def dial(_execution, request):
        received.append(request.session.policy.hide_direct_number)
        return RouteLaunch(request.session, None)

    lab.runtime.plan = compose_plan(hass, lab.resolver, "192.0.2.1", dial=dial)
    call = command(hass, hass_admin_user, "Destination")
    call.data.update(choice)
    try:
        await browser_originate.async_originate_browser_call(
            call, endpoint_id=endpoint.endpoint_id, browser_endpoint=endpoint)
        assert received == [hidden]
    finally:
        await close_plan(lab)


async def test_offline_browser_destination_is_refused_before_call_or_source(
    hass, hass_admin_user
):
    entry = RosterEntry(
        "destination",
        name="Destination",
        metadata={
            "local_ha": True,
            "endpoint_id": "destination",
            "endpoint_kind": "browser",
        },
    )
    lab = plan_runtime(hass, [entry])
    endpoint = caller(lab, hass_admin_user)
    lab.runtime.endpoints.register(
        PhoneEndpoint("destination", "Destination", "browser", availability="offline")
    )
    try:
        with pytest.raises(ServiceValidationError) as raised:
            await browser_originate.async_originate_browser_call(
                command(hass, hass_admin_user, "Destination"),
                endpoint_id=endpoint.endpoint_id,
                browser_endpoint=endpoint,
            )
        assert raised.value.translation_key == "phone_unavailable"
        assert (
            not lab.calls.sessions
            and not lab.runtime.rtp_port_pool.snapshot().used_ports
        )
        assert lab.runtime.browser_documents.count(endpoint.endpoint_id) == 1
        assert not lab.runtime.browser_documents.count("destination")
    finally:
        await close_plan(lab)


@pytest.mark.parametrize(
    "destination", ["441234567890", "sip:441234567890@provider.example"]
)
async def test_restricted_document_rejects_trunk_before_call_or_source(
    hass, hass_admin_user, destination
):
    lab = plan_runtime(hass, blocked=True)
    lab.runtime.trunk_config["trunk_allowed_ips"] = ["127.0.0.1/32"]
    endpoint = caller(lab, hass_admin_user)
    try:
        with pytest.raises(ServiceValidationError) as raised:
            await browser_originate.async_originate_browser_call(
                command(hass, hass_admin_user, destination),
                endpoint_id=endpoint.endpoint_id,
                browser_endpoint=endpoint,
            )
        assert raised.value.translation_key == "external_calls_disabled"
        assert (
            not lab.calls.sessions
            and not lab.runtime.rtp_port_pool.snapshot().used_ports
        )
    finally:
        await close_plan(lab)


@pytest.mark.parametrize(
    "action",
    [
        RouteAction.ASSIST,
        RouteAction.AUTOMATION,
        RouteAction.VOICEMAIL,
        RouteAction.PARKING,
    ],
)
async def test_registered_application_receives_native_document_source(
    hass,
    hass_admin_user,
    tmp_path,
    action,
):
    received = []
    records = []
    application = SimpleNamespace(commit_receipt=None)

    async def start(request):
        source = assert_native_source(lab, request)
        assert request.operation.current
        assert source.media["frame_audio"] is source.audio_leg
        assert source.media["browser_playback"] is source.playback
        assert not request.session.answer_committed
        assert source.audio_leg.document is None
        assert not lab.runtime.media.owners_for("audio")
        if action is RouteAction.VOICEMAIL:
            archive = lab.runtime.services.get("media_archive")
            assert isinstance(archive, MediaArchive)
            assert archive.root == tmp_path / "media" / "VoIP_Stack"
            assert archive.counts(endpoint.endpoint_id) == (0, 0)
        received.append(request)
        return ApplicationResult.deferred(application)

    lab = plan_runtime(hass, applications={action.value: start})
    endpoint = caller(lab, hass_admin_user)
    application_entry = None
    if action is RouteAction.VOICEMAIL:
        # The real registered preflight must validate an enabled mailbox and
        # load its archive before it invokes the application's start boundary.
        lab.calls.activate()
        hass.config.media_dirs = {"local": str(tmp_path / "media")}
        hass.config_entries.async_add_subentry(
            lab.entry,
            ConfigSubentry(
                subentry_type="phone",
                title=endpoint.name,
                unique_id=f"phone:{endpoint.endpoint_id}",
                data={
                    "name": endpoint.name,
                    "kind": "browser",
                    "username": endpoint.endpoint_id,
                    "voicemail": {"enabled": True, "max_seconds": 2},
                },
            ),
        )
        application_entry = RosterEntry(
            "application",
            name="Application mailbox",
            metadata={
                "mailbox_mode": "deposit",
                "mailbox_endpoint_id": endpoint.endpoint_id,
            },
        )
        assert lab.runtime.services.get("media_archive") is None
    route = RouteDecision(action, target="application", entry=application_entry)
    resolved = browser_originate._BrowserCallResolution(
        plan=lab.runtime.plan,
        target="application",
        dialed_target="application",
        local_name=endpoint.name,
        source_device_id=endpoint.device_id,
        config=lab.runtime.transport_config,
        contacts=[],
        destination_device=None,
        trunk_selection=TrunkSelection("", lab.runtime.trunk_config, None),
        trunk_ready=False,
        route=route,
        routing_call_id=None,
        policy_endpoint_ids=(),
    )
    unsubscribe = lab.calls.subscribe_committed(records.append)
    try:
        # The typed route is an input to the HA ingress adapter. The actual
        # composed Plan resolves its Step and enters its registered application.
        result = await browser_originate._async_dispatch_browser_call_route(
            command(hass, hass_admin_user, "application"),
            resolved,
            endpoint_id=endpoint.endpoint_id,
            browser_endpoint=endpoint,
        )
        assert len(received) == 1 and received[0].decision.action is action
        request = received[0]
        session = request.session
        leg = session.legs[request.participant.owner_leg_id]
        assert result.call_id == session.call_id
        assert result.state is leg.state is CallState.REMOTE_RINGING
        assert session.phase is SessionPhase.CONNECTING
        assert received[0].selection.destination == "application"
        assert not session.answer_committed
        # ApplicationRegistry reports progress through the exact permanent
        # driver before invoking the application. Progress does not answer it.
        progressed = [
            record
            for record in records
            if any(
                row.leg_id == leg.leg_id and row.state is CallState.REMOTE_RINGING
                for row in record.snapshot.legs
            )
        ]
        assert len(progressed) == 1
        assert progressed[0] is records[-1]
        assert progressed[0].snapshot.sequence == session.committed_state.sequence
        assert progressed[0].snapshot.legs == session.committed_state.legs
        assert progressed[0].call_id == session.call_id
        assert progressed[0].generation == session.generation
        assert progressed[0].snapshot.phase is SessionPhase.CONNECTING
        assert not any(record.snapshot.answer_committed for record in records)
        assert request.source_driver is leg.driver
        assert request.participant.audio_leg is document_audio_port(leg)
    finally:
        unsubscribe()
        await close_plan(lab)
    assert not lab.calls.sessions
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    assert not lab.runtime.media.owners_for("audio")


@pytest.mark.parametrize("destination", ["00441234567890", "sip:00441234567890@provider.example"])
async def test_restricted_browser_can_resolve_one_explicit_exception(hass, hass_admin_user, destination):
    lab = plan_runtime(hass, blocked=True)
    lab.runtime.trunk_config["trunk_allowed_ips"] = ["127.0.0.1/32"]
    endpoint = caller(lab, hass_admin_user)
    cfg = lab.runtime.transport_config
    cfg["external_call_allowed_numbers"] = {endpoint.endpoint_id: ["00441234567890"]}
    try:
        resolved = await browser_originate._async_resolve_browser_call_route(
            command(hass, hass_admin_user, destination), endpoint_id=endpoint.endpoint_id,
            browser_endpoint=endpoint, routing_scope={})
        assert resolved.route.target == destination
        assert cfg["external_call_blocked_endpoints"] == [endpoint.endpoint_id]
        with pytest.raises(ServiceValidationError) as raised:
            await browser_originate._async_resolve_browser_call_route(
                command(hass, hass_admin_user, destination.replace("0044", "44")), endpoint_id=endpoint.endpoint_id,
                browser_endpoint=endpoint, routing_scope={})
        assert raised.value.translation_key == "external_calls_disabled"
    finally:
        await close_plan(lab)
