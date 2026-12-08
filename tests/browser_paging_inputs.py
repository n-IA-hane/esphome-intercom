"""One coherent browser-output harness using the production Dial contracts."""

from __future__ import annotations

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from dataclasses import dataclass, replace
from uuid import uuid4

from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.composition.paging_dial import BrowserPagingApplication, stage_browser_paging
from custom_components.voip_stack.ha.media.browser_paging import prepare_browser_paging_output
from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from custom_components.voip_stack.pbx.dial.dial_fork import DialForkController
from custom_components.voip_stack.pbx.call.session import CleanupStage
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.application_receipt import ApplicationCommitReceipt
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.pbx.dial.preflight import endpoint_preflight_disposition
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.plan.ringing_policy import resolve_ringing_timeout


@dataclass(frozen=True)
class PagingOutputHandle:
    application: BrowserPagingApplication
    output: object
    answer_task: object

    @property
    def media(self):
        return self.output.media

    @property
    def playback(self):
        return self.output.playback


async def offer_browser_outputs(lab, phone, job):
    """Isolate the real output driver; full page-source tests use PagingJob."""
    phone = lab.runtime.endpoints.require(phone.endpoint_id)
    records = lab.runtime.browser_documents.documents_for(phone.endpoint_id)
    if not records or endpoint_preflight_disposition(phone, call_id="") is not None:
        raise ServiceValidationError("The paging phone is unavailable")
    session = lab.calls.upsert(f"paging-output:{uuid4().hex}", state="ringing", owner="paging",
        caller="Announcement", callee=phone.name, route_kind="paging",
        endpoint_id=phone.endpoint_id, dest_endpoint_id=phone.endpoint_id,
        session_device_id=phone.device_id, application_ringing_owned=True,
        announcement_id=job.identity, answer_mode="auto", audio_direction="recvonly")
    lab.calls.claim_endpoint(session.call_id, phone.endpoint_id, role="destination")
    application = BrowserPagingApplication(lab.hass, session, None,
        RosterEntry("paging-input", name="Announcement"), "127.0.0.1",
        endpoint_id=phone.endpoint_id, outgoing=True,
        resource_key=f"automation:{session.call_id}")
    lab.calls.own_resource(session.call_id, f"automation:{session.call_id}", application,
        application.close, stage=CleanupStage.MEDIA, generation=session.generation)
    session.control.bind_application(application)
    application.commit_receipt = ApplicationCommitReceipt.capture(session, application)
    dial = application.dial_attempt = DialAttempt(session, acceptance_limit=None,
        offers=DocumentOffers(current=lambda candidate: lab.runtime.browser_documents.is_current(candidate.presence_record), prepare=lambda candidate, choice: prepare_browser_paging_output(application, candidate, choice)),
        )
    stage_browser_paging(application)
    candidates = []
    for record in records:
        payload = BrowserLeg(phone.name, phone.endpoint_id, phone.name, phone.device_id,
            media_client_id=record.document_id, presence_token=record.token, presence_record=record)
        lab.calls.observe_leg(session.call_id, payload.candidate_id, kind=LegKind.BROWSER, role='browser_phone',
            endpoint_id=phone.endpoint_id, state="ringing", generation=session.generation)
        session.legs[payload.candidate_id].media_client_id = record.document_id
        candidate = dial.offers.candidate(payload)
        def commit(payload):
            prepared = dial.offers.prepared_for(payload)
            prepared.commit()
            dial.adopt(payload, prepared.participant)
        async def adopt(payload=payload):
            return await dial.commit_offer(payload, commit)
        candidates.append(replace(candidate, adopt=adopt,
            transferred=lambda payload=payload: dial.owns_adoption(payload)))
    session.state_changed()
    try:
        timeout = resolve_ringing_timeout(lab.runtime.transport_config, account=phone,
            override=job.data.get("answer_timeout"))
        result = await DialForkController(session, candidates,
            overall_timeout=timeout if timeout is not None else float("inf")).run_all(lambda *_: True)
        if not result.answered:
            raise ServiceValidationError("No paging document became ready")
        return {"call_id": session.call_id, "generation": session.generation}
    except BaseException:
        if session.live:
            await lab.calls.terminate_call_wait(session.call_id,
                intent=TerminationIntent(TerminalReason.UNAVAILABLE))
        raise
    finally:
        dial.operation.finish()
        await dial.close_offers()
