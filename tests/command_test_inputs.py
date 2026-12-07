"""Real HA runtime and in-memory participants for service-boundary contracts."""

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from types import SimpleNamespace

import pytest
from homeassistant.core import Context, ServiceCall
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.account.browser_documents import BrowserDocuments
from custom_components.voip_stack.ha.configuration.config import entry_transport_config
from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from .support.reference_driver import DocumentPortDriver


@pytest.fixture
async def command_runtime(hass, hass_admin_user):
    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({}))
    entry.add_to_hass(hass)
    endpoints = EndpointRegistry()
    registry = CallRegistry(allow_dark_sessions=True)
    registry.bind_endpoint_registry(endpoints)
    registry.activate()
    for identity, name in (("kitchen", "Cucina"), ("bedroom", "Bedroom")):
        endpoints.register(PhoneEndpoint(identity, name, kind="browser",
            device_id=f"device-{identity}", availability="available",
            entity_ids=frozenset({f"sensor.{identity}_state"})))
        hass.states.async_set(f"sensor.{identity}_state", "idle")
    runtime = entry.runtime_data = VoipStackRuntime(transport_config=entry_transport_config(entry),
        assist_config={}, trunk_config={}, endpoints=endpoints,
        phones=PhoneAdapterRegistry(hass, endpoints), sip=registry)
    documents = runtime.browser_documents = BrowserDocuments()
    context = Context(user_id=hass_admin_user.id)

    def service(name="answer", **data):
        return ServiceCall(hass, "voip_stack", name,
            {"device_id": "device-kitchen", **data}, context=context)

    def create(identity="call-1", *, endpoint_id="kitchen", role="destination", state="ringing"):
        # Publish one complete reference participation. A real HA subscriber
        # may eagerly bind its ingress factory while observing that commit.
        with registry.state_operation():
            session = registry.upsert(identity, state=state)
            registry.claim_endpoint(identity, endpoint_id, role=role)
            session.update_participants(endpoint_id=endpoint_id,
                source_endpoint_id=endpoint_id if role == "source" else "")
            leg_id = f"browser:{endpoint_id}"
            registry.observe_leg(identity, leg_id, kind=LegKind.BROWSER, role='browser_phone', state=state, endpoint_id=endpoint_id)
            leg = session.legs[leg_id]
            driver = leg.bind_driver(DocumentPortDriver(registry, session, leg))
            registry.attach_leg_media(identity, leg_id, "audio", driver.port)
        return session, driver

    def offer(session, *endpoint_ids):
        dial = DialAttempt(session, offers=DocumentOffers(current=lambda leg: documents.is_current(leg.presence_record)))
        for endpoint_id in endpoint_ids:
            document_id = f"document-{endpoint_id}"
            record = documents.acquire(endpoint_id, document_id, object(), hass_admin_user.id)
            endpoint = endpoints.require(endpoint_id)
            dial.offers.candidate(BrowserLeg(endpoint_id, endpoint_id, endpoint.name, endpoint.device_id,
                media_client_id=document_id, presence_token=record.token, presence_record=record))
        return dial

    yield SimpleNamespace(hass=hass, runtime=runtime, calls=registry, endpoints=endpoints,
        context=context, service=service, create=create, offer=offer)
    documents.close()
    await registry.shutdown()
