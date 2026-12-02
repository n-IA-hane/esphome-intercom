"""Prepare an ordinary browser B-leg without retiring application media."""
from .fsm import TerminalReason


from .routing_selection import RouteChoice

import asyncio

from .browser_playback import BROWSER_MEDIA_START_TIMEOUT, BrowserPlayback
from .browser_media_connection import reserve_browser_connection
from .endpoint_session import CleanupStage, SessionHandoff as SessionHandoff
from .media_leg import StaleMediaConnection
from .runtime_data import require_runtime_data
from .session_cleanup import async_wait_for_cleanup


async def forward_application_to_browser(runtime, registry, session, invite, endpoint, application, *,
                                         timeout=None, accepted_decision=None, owned_source=None,
                                         selection=None):
    """Commit only after this selected browser answers and confirms playback."""
    call_id, token = session.call_id, session.token
    preparation_control = session.control
    metadata_keys = ("endpoint_id", "dest_endpoint_id", "target_endpoint_id", "session_device_id", "media_client_id", "ring_endpoint_ids")
    previous_metadata = {key: session.metadata.get(key) for key in metadata_keys}
    media, prepared = application.media if application is not None else None, None
    playback = BrowserPlayback()
    playback_key = f"browser_playback:{call_id}"
    previous_playback = registry.resource_for(call_id, "browser_playback")
    previous_connection = registry.resource_for(call_id, "relay")
    previous_descriptor = registry.resource_for(call_id, "softphone_media")
    previous_preanswered = registry.resource_for(call_id, "preanswered")
    browser_owner_kind = f"browser_transfer_owner:{endpoint.endpoint_id}"
    previous_browser_owner = registry.resource_for(call_id, browser_owner_kind)
    playback_replaced = False
    media_key = f"softphone_media_endpoint:{endpoint.endpoint_id}:{call_id}"
    descriptor = None
    committed = False
    committed_control = None
    owner_key = f"{endpoint.endpoint_id}|{call_id}"
    future = asyncio.get_running_loop().create_future()

    def current(control):
        return (registry.get_session(call_id, generation=token.generation) is session
            and session.owns(token) and session.control is control)

    def require_control(control):
        if not current(control):
            raise StaleMediaConnection("The source application changed during browser handoff")

    def owns_preparation():
        staged = registry.resource_for(call_id, f"softphone_media_endpoint:{endpoint.endpoint_id}")
        current_playback = registry.resource_for(call_id, "browser_playback")
        current_route = registry.artifact_for(call_id, "pending_route")
        return (current(preparation_control) and (staged is descriptor or staged is None)
            and (not playback_replaced or current_playback is playback or current_playback is None)
            and (current_route is route or current_route is None))

    if owned_source is not None:
        owned_source.validate()
    elif media is None or media.closed.is_set():
        raise RuntimeError("The source application media has ended")
    route = {"future": future, "invite": invite,
        "ring_group_endpoint_ids": (endpoint.endpoint_id,), "declined_endpoint_ids": set()}
    try:
        require_control(preparation_control)
        with registry.state_operation():
            registry.claim_endpoint(call_id, endpoint.endpoint_id, role="group_candidate")
            session.update_metadata(ring_endpoint_ids=(endpoint.endpoint_id,))
            registry.set_pending_route(call_id, route)
            if accepted_decision is None:
                runtime.publish_pending_ringing(invite, route_kind="transfer", endpoint_id=endpoint.endpoint_id,
                    endpoint_device_id=endpoint.device_id, callee=endpoint.name, last_sip_event="ROUTE_FORWARD",
                    selection=selection)
            else:
                future.set_result(accepted_decision)
        async with asyncio.timeout(timeout):
            decision = RouteChoice.from_payload(await future)
        require_control(preparation_control)
        if registry.artifact_for(call_id, "pending_route") is not route:
            raise RuntimeError("The browser route changed before its answer")
        registry.take_pending_route(call_id)
        if decision.action != "answer_ha" or decision.endpoint_id != endpoint.endpoint_id:
            raise RuntimeError("The browser did not answer")
        if owned_source is not None:
            owned_source.validate()
        elif registry.resource_for(call_id, "relay") is not media:
            raise RuntimeError("The source media owner changed")
        local_source = application.local_source if application is not None else None
        if (local_source is not None and local_source.committed
                and local_source.established):
            # The selected browser can use the existing in-process transport.
            # Keep the application live until the exact answer wins, then let
            # its retained source publish one synchronous local connection.
            async with session.video_intent_lock:
                require_control(preparation_control)
                local_source.validate_application_source()
                if application.media is not media or registry.resource_for(call_id, "relay") is not media:
                    raise RuntimeError("The local application media owner changed")
                local_source.connect_browser(endpoint.endpoint_id,
                    str(decision.media_client_id or ""),
                    send_video=bool(decision.send_video),
                    accept_video=bool(decision.accept_video), selection=selection)
                committed = True
                committed_control = session.control
            await application.release_media_for_forward()
            require_control(committed_control)
            await application.close("forwarded")
            require_control(committed_control)
            registry.release_resource(call_id, application.resource_name, value=application)
            return
        source = owned_source or media
        prepared = await reserve_browser_connection(runtime.hass, session, source,
            endpoint_id=endpoint.endpoint_id, media_client_id=str(decision.media_client_id or ""),
            camera_send=bool(decision.send_video),
            receive_video=bool(decision.accept_video), playback=playback,
            source_client=owned_source.client if owned_source is not None else getattr(application, "source_client", None),
            source_capability=owned_source)
        require_control(preparation_control)
        descriptor = prepared.descriptor
        # A browser must resolve its actual admitted participant and descriptor
        # before it can open media and acknowledge READY. Publish that inventory
        # together; the source audio attachment remains active until commit.
        with registry.state_operation():
            prepared.stage_descriptor()
            if previous_playback is not None:
                session.release_resource(playback_key, value=previous_playback)
            playback_replaced = True
            registry.own_resource(call_id, playback_key, playback, playback.close, stage=CleanupStage.MEDIA,
                                  generation=session.generation)
            session.update_metadata(endpoint_id=endpoint.endpoint_id, dest_endpoint_id=endpoint.endpoint_id,
                target_endpoint_id=endpoint.endpoint_id, session_device_id=endpoint.device_id,
                media_client_id=descriptor["media_client_id"])
            registry.observe_leg(call_id, f"browser:{endpoint.endpoint_id}", role="ha_softphone",
                                 endpoint_id=endpoint.endpoint_id, state="in_call", generation=session.generation,
                                 selection=selection)
        async with asyncio.timeout(timeout if timeout is not None else BROWSER_MEDIA_START_TIMEOUT):
            await playback.wait_ready(fail_on_detach=True)
        require_control(preparation_control)
        owner = require_runtime_data(runtime.hass).media.owners_for("audio").get(owner_key)
        if owner is None or owner.released.is_set():
            raise RuntimeError("The selected browser media connection ended")
        await prepared.prepare()
        require_control(preparation_control)
        if owned_source is not None:
            owned_source.validate()
        if registry.resource_for(call_id, "relay") is not previous_connection:
            raise RuntimeError("The source media connection changed before browser commit")
        if registry.resource_for(call_id, "softphone_media") is not previous_descriptor:
            raise RuntimeError("The source media descriptor changed before browser commit")
        if registry.resource_for(call_id, "preanswered") is not previous_preanswered:
            raise RuntimeError("The source application descriptor changed before browser commit")
        if registry.resource_for(call_id, browser_owner_kind) is not previous_browser_owner:
            raise RuntimeError("The selected browser media owner changed before commit")
        async def close_browser(_reason):
            owner.revoke()
            await owner.released.wait()
        # Publish call policy and the complete audio/video consumer set without
        # yielding. A rejected owner transition leaves the original route live.
        def publish(_connection):
            if previous_browser_owner is not None:
                registry.release_resource(call_id, f"{browser_owner_kind}:{call_id}", value=previous_browser_owner)
            registry.own_resource(call_id, f"{browser_owner_kind}:{call_id}", owner,
                close_browser, stage=CleanupStage.OBSERVER, generation=session.generation)
            session.update_metadata(endpoint_id=endpoint.endpoint_id, dest_endpoint_id=endpoint.endpoint_id,
                target_endpoint_id=endpoint.endpoint_id, session_device_id=endpoint.device_id,
                media_client_id=descriptor["media_client_id"])
            if registry.transition(call_id, owner="ha_softphone", state="in_call", callee=endpoint.name,
                    route_kind="ha_softphone", expected_generation=token.generation) is None:
                raise RuntimeError("The browser source changed before commit")
            registry.take_pending_invite(call_id)
        _relay = prepared.commit(publish=publish)
        committed = True
        committed_control = session.control
        if previous_browser_owner is not None and previous_browser_owner is not owner:
            previous_browser_owner.revoke()
            await previous_browser_owner.released.wait()
            require_control(committed_control)
        await prepared.finalize()
        require_control(committed_control)
        if application is not None:
            await application.release_media_for_forward()
            require_control(committed_control)
            await application.close("forwarded")
            require_control(committed_control)
            registry.release_resource(call_id, application.resource_name, value=application)
    except BaseException:
        committed = committed or bool(owned_source is not None and owned_source.adopted)
        if not committed:
            async def rollback():
                if owns_preparation() and registry.artifact_for(call_id, "pending_route") is route:
                    registry.take_pending_route(call_id)
                staged = registry.resource_for(call_id, f"softphone_media_endpoint:{endpoint.endpoint_id}")
                if owns_preparation() and staged is descriptor and descriptor is not None:
                    owners = [require_runtime_data(runtime.hass).media.owners_for(kind).get(owner_key)
                        for kind in ("audio", "video")]
                    owners = [item for item in owners if item is not None
                        and item.client_id == descriptor["media_client_id"]]
                    for owner in owners:
                        owner.revoke()
                    for owner in owners:
                        await owner.released.wait()
                        if not owns_preparation():
                            break
                if prepared is not None:
                    await prepared.rollback()
                if not owns_preparation():
                    return
                with registry.state_operation():
                    session.release_resource(media_key, value=descriptor)
                    session.release_resource(playback_key, value=playback)
                    if playback_replaced and previous_playback is not None:
                        session.add_resource(playback_key, previous_playback, previous_playback.close, stage=CleanupStage.MEDIA)
                    for key, value in previous_metadata.items():
                        if value is None:
                            session.metadata.pop(key, None)
                        else:
                            session.metadata[key] = value
                    registry.release_endpoint_claim(call_id, endpoint.endpoint_id)
                    registry.observe_leg(call_id, f"browser:{endpoint.endpoint_id}", role="ha_softphone",
                        endpoint_id=endpoint.endpoint_id, state="cancelled", generation=session.generation,
                        cause=TerminalReason.CANCELLED)
            await async_wait_for_cleanup(asyncio.create_task(rollback(), name="voip-browser-transfer-rollback"))
        elif current(committed_control):
            await registry.terminate_call_wait(call_id, reason=TerminalReason.MEDIA_ERROR,
                detail='media_handoff_failed', generation=token.generation)
        raise
