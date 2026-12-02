"""The current, revocable authority to change one call's participants.

The legacy owner name is descriptive. Operations resolve the actual retained
participants and their drivers; changing a label does not select a SIP role or
a media topology. A synchronous handoff installs a successor authority and can
restore this exact object if publication fails.
"""

from __future__ import annotations


class CallControl:
    __slots__ = ("session", "name", "application")

    def __init__(self, session, name=""):
        self.session = session
        self.name = str(name)
        self.application = None

    def require_current(self):
        if self.session.control is not self or not self.session.live:
            raise RuntimeError("The call control changed before the operation completed")

    def admit_route(self):
        """Revoke previous routing work after a new operation wins admission.

        Its consumable decision window can disappear before media commits.
        This lease therefore survives pending-route consumption; child windows
        within the same operation do not renew it.
        """
        self.require_current()
        token = object()
        self.session.artifacts.route_token = token
        return token

    def bind_application(self, application):
        """Publish the concrete application, rather than a name lookup contract."""
        self.require_current()
        if application.session is not self.session:
            raise RuntimeError("The application belongs to another call")
        self.session.install_application_control(application)

    def require_application(self, application):
        self.require_current()
        if self.application is not application:
            raise RuntimeError("The application no longer controls this call")

    async def prepare_application_handoff(self, hass, endpoint_id, on_complete, *,
                                          wire_id="", referrer=None, transaction=None):
        from .participant_control import prepare_application_handoff

        self.require_current()
        return await prepare_application_handoff(hass, self, endpoint_id, on_complete,
            wire_id=wire_id, referrer=referrer, transaction=transaction)

    def recording_observer(self, runtime, endpoint_id):
        from .participant_control import recording_observer

        self.require_current()
        if self.application is not None or self.session.state != "in_call":
            raise RuntimeError("Select an established conversation to record")
        return recording_observer(runtime, self.session, endpoint_id)

    def pickup_source(self, hass, incoming, local_ip):
        from .participant_control import pickup_source

        self.require_current()
        return pickup_source(hass, self.session, incoming, local_ip)

    async def prepare_incoming_pickup(self, hass, incoming, local_ip, **selection):
        from .incoming_pickup import prepare_incoming_pickup
        self.require_current()
        return await prepare_incoming_pickup(hass, self.session, incoming, local_ip, **selection)

    def browser_transfer_source(self, hass, referrer, *, wire_id=""):
        from .browser_source_control import RetainedBrowserSource
        from .runtime_data import require_runtime_data, sip_endpoint_manager
        from .sip_leg_control import TransferAdmissionError

        self.require_current()
        manager = sip_endpoint_manager(hass)
        runtime = require_runtime_data(hass)
        if manager is None or runtime.sip.forward_call is None:
            raise TransferAdmissionError(488, "local_transfer_unavailable")
        return RetainedBrowserSource(hass, self.session, referrer, manager.local_ip,
            int(runtime.transport_config["sip_port"]), wire_id=wire_id)

    def pending_browser_source(self, hass, local_ip, sip_port):
        from .browser_source_control import pending_browser_source
        self.require_current()
        return pending_browser_source(hass, self.session, local_ip, sip_port)

    async def prepare_transfer(self, hass, referrer, wire_id, **selection):
        from .retained_transfer import prepare_retained_transfer
        return await prepare_retained_transfer(hass, self, referrer, wire_id, **selection)

    def participant_selection(self, endpoint_id, wire_id):
        """Read one current participant's admission, never its historical label."""
        from .endpoint_session import LegPhase
        from .sip_leg_control import TransferAdmissionError

        self.require_current()
        selected = {leg.selection for leg in self.session.legs.values()
            if leg.selection is not None and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            and ((endpoint_id and leg.endpoint_id == endpoint_id)
                 or (not endpoint_id and (leg.sip_call_id or leg.leg_id) == wire_id))}
        if len(selected) > 1:
            raise TransferAdmissionError(403, "ambiguous_routing_authority")
        return next(iter(selected), None)

    async def transfer_frames(self, hass, request, *, runtime=None, selection=None):
        from .retained_transfer import transfer_frame_conversation
        return await transfer_frame_conversation(hass, self, request, runtime=runtime, selection=selection)

    async def transfer_browser_referral(self, hass, target, *, referrer=None, wire_id="", selection=None):
        from .retained_transfer import transfer_browser_referral
        return await transfer_browser_referral(hass, self, target,
            referrer=referrer, wire_id=wire_id, selection=selection)

    def pickup_identity(self, leg):
        """Map an early dialog to its offered phone through participant identity."""
        self.require_current()
        session = self.session
        caller_id = str(session.metadata.get("source_endpoint_id") or "")
        if (session.browser_participant(caller_id) is not None and leg.dialog is not None
                and not session.metadata.get("bridge_dest_call_id")
                and (leg.sip_call_id or leg.leg_id) == session.call_id):
            target = str(session.metadata.get("dest_endpoint_id") or session.metadata.get("target_endpoint_id") or "")
            if not target or target == caller_id or target not in session.endpoint_claims:
                return "", ""
            return target, leg.leg_id if leg.endpoint_id == target else ""
        return leg.endpoint_id, leg.leg_id

    def ringing_participants(self, endpoint_id=""):
        """Read the participants still offered a call, even after caller answer."""
        self.require_current()
        return tuple(leg for leg in self.session.legs.values()
            if leg.state in {"ringing", "remote_ringing"}
            and (not endpoint_id or leg.endpoint_id == endpoint_id))

    def routing_task(self, registry):
        """Return this call's active route operation, independent of its label."""
        self.require_current()
        task = registry.task_for(self.session.call_id, "forward")
        return task if task is not None and not task.done() else None
