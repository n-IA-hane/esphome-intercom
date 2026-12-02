"""Adapt a retained browser to the existing forward and session handoff owners."""

import asyncio

from .endpoint_session import CleanupStage, TerminationIntent
from .local_softphone_runtime import PendingLocalSource
from .session_cleanup import async_wait_for_cleanup
from .forward_plan import await_forward_result
from .endpoint_lifecycle import call_registry


class RetainedBrowserSource(PendingLocalSource):
    """Keep the established SIP destination intact until its browser commits."""

    def __init__(self, hass, session, client, local_ip, sip_port, *, server=None, wire_id=""):
        from .browser_media_descriptor import browser_media_descriptor
        from .sip_leg_control import prepare_leg_retirement

        registry = call_registry(hass)
        leg = (registry.client_leg_for(client, call_id=session.call_id)
            if client is not None else next((leg for leg in session.legs.values()
                if (leg.sip_call_id or leg.leg_id) == (wire_id or session.call_id)), None))
        if leg is None:
            raise RuntimeError("The referring SIP participant disappeared")
        self.retirement = prepare_leg_retirement(hass, session, leg)
        control = self.retirement.control
        if control.transaction is None:
            control.transaction = asyncio.current_task()
        retained = str(session.metadata.get("source_endpoint_id" if control.client is not None else "endpoint_id") or "")
        self.referrer_descriptor = browser_media_descriptor(registry, session.call_id, retained)
        self.retired_connection = None
        self.retired_connection_name = ""
        super().__init__(hass, None, local_ip, sip_port, call_id=session.call_id,
            retained_endpoint_id=retained, established_client=control.client,
            established_dialog=control.dialog, established_server=control.server)
        self.original_owner = session.owner
        self.original_route = session.route_kind

    def prepare_handoff(self, *, video_prepared=False):
        # The existing REFER usage owns final NOTIFY and deferred retirement.
        return None

    def validate(self):
        from .browser_media_descriptor import browser_media_descriptor

        session = self.retirement.validate()
        if (self.committed or self.call.caller_endpoint_id not in session.endpoint_claims
                or (self.referrer_descriptor is not None
                    and browser_media_descriptor(self.registry, session.call_id,
                        self.call.caller_endpoint_id) is not self.referrer_descriptor)):
            raise RuntimeError("The retained browser participant changed")
        return session

    def commit(self, *, keep_media=False):
        from .media_connections import publish_browser_participant
        session = self.validate()
        publish_browser_participant(self, session)
        self.retired_connection = self.registry.resource_for(session.call_id, "relay")
        if self.retired_connection is not None:
            self.retired_connection_name = f"retired_browser_connection:{id(self.retired_connection):x}"
            connection = self.retired_connection
            session.add_resource(self.retired_connection_name, connection,
                lambda _reason: connection.stop(), stage=CleanupStage.MEDIA)
        self.retirement.commit()
        self.retired = True
        super().commit(keep_media=keep_media)

    @property
    def endpoint_id(self):
        """Expose the transferor only while its retired resources are draining."""
        return self.call.callee_endpoint_id if self.referrer_descriptor is not None else ""

    def preserve_handoff(self, handoff):
        handoff.preserve(self, "retired", "committed", "retired_connection", "retired_connection_name")
        self.retirement.preserve_handoff(handoff)

    def after_refer(self, callback):
        self.retirement.after_refer(callback)

    async def close_referrer(self):
        try:
            await self.retirement.close("forwarded")
        finally:
            connection, self.retired_connection = self.retired_connection, None
            if connection is not None:
                await connection.stop()
                self.registry.release_resource(self.token.call_id,
                    self.retired_connection_name, value=connection)
                self.registry.release_resource(self.token.call_id,
                    f"relay:{self.token.call_id}", value=connection)
            if self.media is self.referrer_descriptor:
                self.media = {}
            self.referrer_descriptor = None
            self.original_media.clear()

    def resume(self, *, redial=False, destination="", trunk_id=""):
        if self.committed:
            return
        session = self.registry.get_session(self.token.call_id, generation=self.token.generation)
        if session is None or not session.live:
            return
        if not self.retirement.control.signaling_current():
            self.registry.request_termination(session.call_id, TerminationIntent("remote_hangup"),
                                              generation=self.token.generation)
            return
        self.media.clear()
        self.media.update(self.original_media)
        for key, value in self.original_identity.items():
            if value is None:
                session.metadata.pop(key, None)
            else:
                session.metadata[key] = value
        self.registry.take_pending_invite(session.call_id)
        self.registry.transition(session.call_id, owner=self.original_owner, state="in_call",
            caller=self.original_parties[0], callee=self.original_parties[1], route_kind=self.original_route)
        from .call_projection import publish_phone_projection
        publish_phone_projection(self.hass, session, self.call.caller_endpoint_id,
            peer_name=session.callee,
            direction="outgoing" if self.retirement.control.client is not None else "incoming",
            last_sip_event="ROUTE_RESUME")
        self.registry.release_resource(session.call_id, f"browser_source:{session.call_id}", value=self)

    def connect_browser(self, endpoint_id, media_owner_id, *, send_video, accept_video=True):
        self.connect_answered_browser(endpoint_id, media_owner_id,
            send_video=send_video, accept_video=accept_video)

    def connect_answered_browser(self, endpoint_id, media_owner_id, *, send_video=False,
                                accept_video=True, callee_leg=None,
                                ownership_sessions=(), commit_owner=None,
                                publish=None):
        self.validate()

        def commit_source():
            self.commit(keep_media=True)
            if commit_owner is not None:
                commit_owner()

        self.redirect_browser(endpoint_id, answered_owner_id=media_owner_id,
            send_video=send_video, accept_video=accept_video,
            callee_leg=callee_leg, ownership_sessions=ownership_sessions,
            commit_owner=commit_source, publish=publish)
        self.after_refer(self.close_referrer)

    async def forward_to_browser(self, runtime, endpoint, *, timeout):
        session = self.validate()
        future = asyncio.get_running_loop().create_future()
        self.registry.claim_endpoint(session.call_id, endpoint.endpoint_id, role="group_candidate")
        self.registry.set_pending_route(session.call_id, {"future": future, "invite": self.invite,
            "ring_group_endpoint_ids": (endpoint.endpoint_id,), "declined_endpoint_ids": set()})
        runtime.publish_pending_ringing(self.invite, route_kind="transfer", endpoint_id=endpoint.endpoint_id,
            endpoint_device_id=endpoint.device_id, callee=endpoint.name, last_sip_event="REFER")
        try:
            async with asyncio.timeout(timeout):
                decision = await future
            if decision.get("action") != "answer_ha" or decision.get("endpoint_id") != endpoint.endpoint_id:
                raise RuntimeError("browser transfer declined")
            self.registry.take_pending_route(session.call_id)
            self.connect_answered_browser(endpoint.endpoint_id, str(decision.get("media_client_id") or ""))
        finally:
            self.registry.take_pending_route(session.call_id)
            if not self.committed and session.live:
                self.registry.release_endpoint_claim(session.call_id, endpoint.endpoint_id)

    def prepare_bridge_media(self, relay, video_answer=None, *, video_relay=None):
        """Use the retained browser's permanent adapter, never the referrer's fd."""
        return super().prepare_bridge_media(relay, video_answer, video_relay=video_relay)

    def connected(self, destination, route_kind):
        super().connected(destination, route_kind)
        self.after_refer(self.close_referrer)


async def transfer_browser_target(hass, runtime, session, referrer, target, *, server=None, wire_id=""):
    """Use normal forwarding for a REFER whose opposite participant is a browser."""
    from .core import sip
    from .core.sip_transfer import SipTransferResult
    from .endpoint_routing import is_local_listener_uri
    from .runtime_data import sip_endpoint_manager
    from .call_replaces import prepare_replacement_grant, ReplacementRejected
    from .call_transfer import _external_transfer_denied

    manager = sip_endpoint_manager(hass)
    if manager is None or runtime.sip.forward_call is None:
        return SipTransferResult(False, 488, "local_transfer_unavailable")
    uri = sip.parse_sip_uri(target.uri)
    local = is_local_listener_uri(uri, local_ip=manager.local_ip,
                                 sip_port=int(runtime.transport_config["sip_port"]))
    wire_id = wire_id or session.call_id
    dialog = (server.invite_for_call(wire_id) if server is not None
        else referrer.incoming_refer_dialog or referrer.dialog)
    if dialog is None:
        return SipTransferResult(False, 481, "call_not_found")
    if (target.replaces is not None or not local) and _external_transfer_denied(runtime, session.call_id, target,
                                (str(dialog.caller_uri) if server is not None else dialog.remote_uri),
                                (server.local_uri_for_call(wire_id) if server is not None else dialog.local_uri)):
        return SipTransferResult(False, 403, "external_calls_disabled")
    previous = runtime.sip.resource_for(session.call_id, "browser_source")
    if previous is not None and not previous.committed:
        return SipTransferResult(False, 491, "transfer_in_progress")
    source = RetainedBrowserSource(hass, session, referrer, manager.local_ip,
                                   int(runtime.transport_config["sip_port"]), server=server, wire_id=wire_id)
    if previous is not None:
        runtime.sip.release_resource(session.call_id, f"browser_source:{session.call_id}", value=previous)
    runtime.sip.own_resource(session.call_id, f"browser_source:{session.call_id}", source, None)
    task, grant = None, None
    try:
        if target.replaces is not None:
            try:
                grant = prepare_replacement_grant(runtime, session.call_id, target, referrer)
            except ReplacementRejected as error:
                return SipTransferResult(False, error.status, "replacement_rejected")
            if grant is None:
                return SipTransferResult(False, 481, "replacement_not_found")
            from .browser_transfer_handoff import adopt_consultation
            return await adopt_consultation(hass, runtime, source, grant)
        runtime.sip.set_pending_invite(session.call_id, source.invite)
        task = await runtime.sip.forward_call(call_id=session.call_id,
            destination=uri.user if local else target.uri, on_failure="resume", expected_state=session.state)
        if task is None:
            task = runtime.sip.task_for(session.call_id, "forward")
        outcome = await await_forward_result(task) if task is not None else None
        success = outcome is not None and outcome.committed_for(session)
        return SipTransferResult(success, 200 if success else 480,
                                 "completed" if success else "transfer_failed", retained_call=success and session.live)
    except BaseException:
        if task is not None and not task.done() and not source.committed:
            task.cancel()
            await async_wait_for_cleanup(asyncio.gather(task, return_exceptions=True))
        raise
    finally:
        if grant is not None:
            grant.release()
        if not source.committed:
            source.resume()
