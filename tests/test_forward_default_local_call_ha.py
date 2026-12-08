"""Forward selects the current local call on a canonical SIP account."""

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized

from .test_automation_originate_ha import lab as lab
from .native_document_test_inputs import (
    answer_call, begin_call, drain_tasks, register_documents, until,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("case", ["current", "stale_generation", "foreign_call", "ambiguous_pending", "unclaimed_pending", "denied"])
async def test_forward_default_local_call_uses_shared_owned_command(
    lab, hass_admin_user, hass_read_only_user, case,
):
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind
    from custom_components.voip_stack.ha.configuration.store import config_entry

    entry = config_entry(lab.hass)
    for name in ("default-c", "default-b", "default-a", "parallel-left", "parallel-right"):
        lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="phone", title=name, unique_id="phone:" + name,
            data={"kind": "sip_account", "name": name, "username": name,
                  "password": "isolated-test-only", "username_source": "user",
                  "ha_bindings": [] if name == "default-c" else [{"source": "migration", "enabled": True}]}))
    sync_registry_from_entry(lab.hass, entry)
    for endpoint in tuple(lab.runtime.endpoints.endpoints):
        async_ensure_endpoint_device(lab.hass, entry, endpoint, lab.runtime.endpoints)
    bindings = HaCardBindings(lab.hass, entry, lab.runtime,
        lambda identities: recompute_account_availability(lab.hass, identities))
    lab.runtime.ha_bindings = bindings
    await bindings.async_start()
    recompute_account_availability(lab.hass)
    lab.roster[:] = compose_directory_entries(lab.hass, [], _integration_services(lab.hass).get("registrar").registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    names = ("default-c", "default-b", "default-a", "parallel-left", "parallel-right")
    phones = {name: lab.runtime.endpoints.require(name) for name in names}
    document_ids = {name: name + "-document" for name in names}
    document_context = await register_documents(lab, tuple(phones.values()), hass_admin_user,
        tuple(document_ids.values()))
    tasks = []
    try:
        session, source_document, original_command = await begin_call(lab, phones["default-c"],
            "default-b", document_ids["default-c"], document_context, tasks)
        await until(lambda: lab.runtime.browser_phone_states.get("default-b", {}).get("state") == "ringing",
            command=original_command)
        await original_command
        token = session.token
        source = find_document_participant(session, "default-c")
        source_identity = (source, source.driver, document_audio_port(source),
            session.controllers.document_grant_for(source.leg_id))
        assert document_audio_port(source) is source_document.media.frame_audio
        parallel, _parallel_document, parallel_command = await begin_call(lab, phones["parallel-left"],
            "parallel-right", document_ids["parallel-left"], document_context, tasks)
        await until(lambda: lab.runtime.browser_phone_states.get("parallel-right", {}).get("state") == "ringing",
            command=parallel_command)
        await parallel_command
        parallel_token = parallel.token
        phone = lab.runtime.endpoints.require("default-b")
        assert phone.kind is EndpointKind.SIP_ACCOUNT
        data = {"device_id": phone.ha_device_id, "destination": "default-a"}
        if case == "stale_generation":
            data["expected_generation"] = token.generation + 1
        elif case == "foreign_call":
            data["call_id"] = parallel.call_id
        elif case in {"ambiguous_pending", "unclaimed_pending"}:
            if case == "ambiguous_pending":
                # Native account claims distinguish consultation routes from
                # unclaimed historical endpoint labels.
                await answer_call(lab, session, phone, document_ids["default-b"],
                    document_context, tasks)
                assert session.state == "in_call"
            for identity in ("pending-one", "pending-two"):
                lab.calls.upsert(identity, state="connecting", owner="router", endpoint_id=phone.endpoint_id)
                if case == "ambiguous_pending":
                    assert lab.calls.claim_endpoint(identity, phone.endpoint_id, role="source")
                    lab.calls.observe_leg(identity, identity + "-source", kind=LegKind.SIP, role="caller",
                        endpoint_id=phone.endpoint_id, state="connecting")
                PendingRoute(future=lab.hass.loop.create_future()).publish(lab.calls, identity)
        context = Context(user_id=hass_read_only_user.id) if case == "denied" else Context()
        predecessor = session.artifacts.dial_attempt
        action = lab.hass.services.async_call("voip_stack", "forward", data, blocking=True, context=context)
        if case in {"current", "unclaimed_pending"}:
            await action
            await until(lambda: lab.runtime.browser_phone_states.get("default-a", {}).get("state") == "ringing")
            redirected = find_document_participant(session, "default-a")
            assert redirected is not None and redirected.state == "ringing"
            assert lab.runtime.browser_phone_states["default-a"]["call_id"] == token.call_id
            assert predecessor is not None and predecessor is not session.artifacts.dial_attempt
            retirement = predecessor.route_retirement
            assert retirement is not None
            # Revocation permits the successor to ring; the old account stays
            # reserved until its captured physical retirement has drained.
            await asyncio.wait_for(asyncio.shield(retirement.drain), 3)
            assert not lab.runtime.endpoints.require("default-b").active_call_id
        else:
            error, message = {
                "stale_generation": (ServiceValidationError, "generation"),
                "foreign_call": (ServiceValidationError, "own|belongs"),
                "ambiguous_pending": (ServiceValidationError, "More than one"),
                "denied": (Unauthorized, None),
            }[case]
            with pytest.raises(error, match=message):
                await action
            assert find_document_participant(session, "default-b") is not None
            assert lab.runtime.endpoints.require("default-b").active_call_id == token.call_id
        assert lab.calls.get_session(token.call_id, generation=token.generation) is session and session.live
        assert (source, source.driver, document_audio_port(source),
            session.controllers.document_grant_for(source.leg_id)) == source_identity
        assert lab.calls.get_session(parallel_token.call_id, generation=parallel_token.generation) is parallel
        assert parallel.live and find_document_participant(parallel, "parallel-right").state == "ringing"
        assert lab.runtime.browser_phone_states["parallel-right"]["call_id"] == parallel_token.call_id
    finally:
        for current in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(current.call_id, legacy_intent_from(TerminationIntent, "test_done"), generation=current.generation)
        await drain_tasks(tasks)
        await bindings.async_close()
        lab.runtime.ha_bindings = None
