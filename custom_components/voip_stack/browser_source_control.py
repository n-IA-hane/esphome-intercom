"""Retained browser participant adapter for a SIP-requested handoff."""

import asyncio
from dataclasses import replace

from .endpoint_session import CleanupStage, SessionHandoff, TerminationIntent
from .fsm import TerminalReason
from .local_softphone_runtime import PendingLocalSource
from .endpoint_lifecycle import call_registry
from .routing_selection import RouteChoice


def pending_browser_source(hass, session, local_ip, sip_port):
    """Capture the actual unanswered browser caller and its outgoing offer."""
    endpoint_id = str(session.metadata.get("source_endpoint_id") or "")
    if not endpoint_id or session.browser_participant(endpoint_id) is None:
        return None
    client = call_registry(hass).sip_client_for(session.call_id)
    if client is None or client.dialog is not None:
        return None
    return PendingLocalSource(hass, None, local_ip, sip_port, call_id=session.call_id)


def resume_browser_offer(runtime, invite, endpoint_id, *, callee, route_kind, device_id):
    """Reoffer through the current account's browser signaling driver."""
    from .account_runtime import account_has_ha_binding
    from .endpoint_registry import EndpointBusyError
    from .ring_group import endpoint_preflight_disposition
    from .runtime_data import browser_phone

    endpoint = browser_phone(runtime.hass, endpoint_id) if endpoint_id else None
    if endpoint is None or (not endpoint.kind.is_softphone
            and not account_has_ha_binding(runtime.hass, endpoint.endpoint_id)):
        return False
    if endpoint_preflight_disposition(endpoint, call_id=invite.call_id, browser=True) is not None:
        return False
    try:
        runtime.defer_invite_to_softphone(invite, route_kind=route_kind,
            endpoint_id=endpoint.endpoint_id, endpoint_device_id=device_id,
            callee=callee, last_sip_event="ROUTE_RESUME")
    except EndpointBusyError:
        return False
    return True


class RetainedBrowserSource(PendingLocalSource):
    """Keep the established SIP destination intact until its browser commits."""

    def __init__(self, hass, session, client, local_ip, sip_port, *, server=None, wire_id="",
                 retirement=None):
        from .browser_media_descriptor import browser_media_descriptor
        from .sip_leg_control import prepare_leg_retirement

        registry = call_registry(hass)
        if retirement is None:
            leg = (registry.client_leg_for(client, call_id=session.call_id)
                if client is not None else next((leg for leg in session.legs.values()
                    if (leg.sip_call_id or leg.leg_id) == (wire_id or session.call_id)), None))
            if leg is None:
                raise RuntimeError("The referring SIP participant disappeared")
            retirement = prepare_leg_retirement(hass, session, leg)
            if retirement.control.transaction is None:
                retirement.control.transaction = asyncio.current_task()
        elif retirement.validate() is not session:
            raise RuntimeError("The retiring participant belongs to another call")
        self.retirement = retirement
        control = self.retirement.control
        retained = control.retained_browser().endpoint_id
        self.referrer_descriptor = browser_media_descriptor(registry, session.call_id, retained)
        self.retired_connection = None
        self.retired_connection_name = ""
        super().__init__(hass, None, local_ip, sip_port, call_id=session.call_id,
            **control.retained_browser_arguments())
        previous_source = registry.resource_for(session.call_id, "browser_source")
        if previous_source is not None:
            previous_source.validate_application_source()
            if previous_source.call.caller_endpoint_id != retained:
                raise RuntimeError("The preceding frame source belongs to another browser")
            # The browser's permanent adapters retain their accepted video
            # and camera policy when the current SIP peer is audio-only.
            self.video_requested = previous_source.video_requested
            self.caller_video_send = previous_source.caller_video_send
            self.caller_video_receive = previous_source.caller_video_receive
            self.invite = replace(previous_source.invite,
                request_uri=self.invite.request_uri, target=self.invite.target)
        self.original_control = session.control
        self.original_route = session.route_kind

    @classmethod
    def from_participant(cls, hass, session, leg, *, transaction=None):
        """Retain the browser opposite one admitted SIP control operation."""
        from .runtime_data import require_runtime_data, sip_endpoint_manager
        from .sip_leg_control import prepare_leg_retirement

        manager = sip_endpoint_manager(hass)
        if manager is None:
            raise RuntimeError("The browser source has no local media address")
        retirement = prepare_leg_retirement(hass, session, leg, transaction=transaction)
        return cls(hass, session, None, manager.local_ip,
            int(require_runtime_data(hass).transport_config["sip_port"]), retirement=retirement)

    def prepare_handoff(self, *, video_prepared=False):
        # The existing REFER usage owns final NOTIFY and deferred retirement.
        return None

    def admit_target(self, target):
        return self.retirement.control.admit_browser_transfer(target)

    def replacement_grant(self, runtime, target):
        return self.retirement.control.replacement_grant(runtime, target)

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
            self.registry.request_termination(session.call_id, TerminationIntent(TerminalReason.REMOTE_HANGUP),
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
        self.registry.transition(session.call_id, control=self.original_control, state="in_call",
            caller=self.original_parties[0], callee=self.original_parties[1], route_kind=self.original_route)
        self.registry.release_resource(session.call_id, f"browser_source:{session.call_id}", value=self)

    def connect_browser(self, endpoint_id, media_owner_id, *, send_video, accept_video=True,
                        selection=None):
        if self.committed:
            return super().connect_browser(endpoint_id, media_owner_id,
                send_video=send_video, accept_video=accept_video, selection=selection)
        self.connect_answered_browser(endpoint_id, media_owner_id,
            send_video=send_video, accept_video=accept_video, selection=selection)

    def connect_answered_browser(self, endpoint_id, media_owner_id, *, send_video=False,
                                accept_video=True, callee_leg=None,
                                ownership_sessions=(), commit_owner=None,
                                publish=None, selection=None):
        if self.committed:
            self.validate_application_source()
            return self.redirect_browser(endpoint_id, answered_owner_id=media_owner_id,
                send_video=send_video, accept_video=accept_video,
                callee_leg=callee_leg, ownership_sessions=ownership_sessions,
                commit_owner=commit_owner, publish=publish, selection=selection)
        self.validate()

        def commit_source():
            self.commit(keep_media=True)
            if commit_owner is not None:
                commit_owner()

        self.redirect_browser(endpoint_id, answered_owner_id=media_owner_id,
            send_video=send_video, accept_video=accept_video,
            callee_leg=callee_leg, ownership_sessions=ownership_sessions,
            commit_owner=commit_source, publish=publish, selection=selection)
        self.after_refer(self.close_referrer)

    async def forward_to_browser(self, runtime, endpoint, *, timeout, selection=None):
        session = self.validate()
        token, preparation_control = session.token, session.control
        future = asyncio.get_running_loop().create_future()
        route = {"future": future, "invite": self.invite,
            "ring_group_endpoint_ids": (endpoint.endpoint_id,), "declined_endpoint_ids": set()}
        published = False
        release_cause = TerminalReason.CANCELLED

        def current():
            return (self.registry.get_session(session.call_id, generation=token.generation) is session
                and session.owns(token) and session.control is preparation_control)

        try:
            # A candidate claim alone would project the established source's
            # state. Publish its actual ringing leg in the same graph commit.
            with SessionHandoff(self.registry, session):
                self.registry.claim_endpoint(session.call_id, endpoint.endpoint_id, role="group_candidate")
                self.registry.set_pending_route(session.call_id, route)
                runtime.publish_pending_ringing(self.invite, route_kind="transfer", endpoint_id=endpoint.endpoint_id,
                    endpoint_device_id=endpoint.device_id, callee=endpoint.name, last_sip_event="REFER",
                    selection=selection)
            published = True
            async with asyncio.timeout(timeout):
                decision = RouteChoice.from_payload(await future)
            if not current() or self.registry.artifact_for(session.call_id, "pending_route") is not route:
                raise RuntimeError("The retained browser route changed before its answer")
            if decision.action != "answer_ha" or decision.endpoint_id != endpoint.endpoint_id:
                raise RuntimeError("browser transfer declined")
            self.registry.take_pending_route(session.call_id)
            self.connect_answered_browser(endpoint.endpoint_id, decision.media_client_id, selection=selection)
        except TimeoutError:
            release_cause = TerminalReason.NO_ANSWER
            raise
        finally:
            pending = self.registry.artifact_for(session.call_id, "pending_route")
            if current() and (pending is route or pending is None):
                if pending is route:
                    self.registry.take_pending_route(session.call_id)
                if published and not self.committed:
                    from .participant_control import release_browser_participant
                    release_browser_participant(self.hass, session,
                        endpoint_id=endpoint.endpoint_id, cause=release_cause)

    def prepare_bridge_media(self, relay, video_answer=None, *, video_relay=None):
        """Use the retained browser's permanent adapter, never the referrer's fd."""
        return super().prepare_bridge_media(relay, video_answer, video_relay=video_relay)

    def connected(self, destination, route_kind):
        super().connected(destination, route_kind)
        self.after_refer(self.close_referrer)
