# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Connect committed Call facts to phone policy and HA event delivery in order."""

from __future__ import annotations

from ...pbx.call.activity import CallActivityKind
from ...pbx.call.journal import CallCommitRecord
from ...pbx.call.phases import SessionPhase
from ..automation.phone_policy_runtime import apply_phone_policy_state
from ..presentation.call_projection import CallStatePublisher
from ..runtime.entry import require_runtime_data


def bind_web_phone_views(hass, services):
    from functools import partial
    from ..directory.esphome_phone_inventory import _get_voip_devices
    from ..presentation.browser_phone_data import _browser_phone_store
    from ..presentation.browser_phone_projection import _account_state, _account_device, _account_devices
    from ..presentation.browser_phone_runtime import _publish_account_state
    from ..presentation.phone_state import phone_state_dto, phone_state_observer
    from ..web.phone_views import WebPhoneViews

    if services.get("web_phone_views") is None:
        services.adopt("web_phone_views", WebPhoneViews(
            account_state=partial(_account_state, hass),
            account_device=partial(_account_device, hass),
            account_devices=partial(_account_devices, hass),
            physical_devices=partial(_get_voip_devices, hass),
            observe=partial(phone_state_observer, hass),
            monitor_row=partial(phone_state_dto, hass=hass),
            diagnostics=partial(_browser_phone_store, hass),
            publish=partial(_publish_account_state, hass),
        ))


def bind_state_publisher(hass, registry):
    data = require_runtime_data(hass)
    if data.sip is not registry:
        raise RuntimeError("The state publisher requires the current Call owner")
    # Bind the complete view before the first publication. Installing this
    # fingerprint lazily while a listener is publishing would turn the next
    # unchanged operation into a new sequence and revoke a valid deadline.
    bind_web_phone_views(hass, data.services)
    if registry.capture_view_facts is None:
        from ..presentation.call_snapshot import capture_call_view

        registry.capture_view_facts = capture_call_view
    if registry.capture_projection_facts is None:
        from ..presentation.call_presentation import projection_details

        def capture_projections(session):
            # Capture adapter delivery data only after owned facts changed.
            # A wire status already received outside this mutation must not
            # create another Call occurrence or invalidate its precondition.
            endpoints = {"", *session.endpoint_claims,
                         *(leg.endpoint_id for leg in session.legs.values() if leg.endpoint_id)}
            return tuple((endpoint,
                tuple(projection_details(data, session, endpoint).items()))
                for endpoint in sorted(endpoints))

        registry.capture_projection_facts = capture_projections
    if registry.capture_event_facts is None:
        from ..presentation.call_occurrence import capture_event_facts
        registry.capture_event_facts = lambda session: capture_event_facts(registry, session)
    if registry.capture_terminal_presentation is None:
        from ..presentation.call_occurrence import capture_terminal_presentation
        registry.capture_terminal_presentation = capture_terminal_presentation
    if data.services.get("state_publisher") is None:
        def before_delivery(record: CallCommitRecord) -> None:
            session = registry.get_session(record.call_id, generation=record.generation)
            if (session is None or session.observation_only or session.committed_state is not record.snapshot
                    or record.snapshot.phase is SessionPhase.NEW):
                return
            forwarding = any(activity.kind is CallActivityKind.FORWARDING for activity in record.activities)
            apply_phone_policy_state(hass, session.token, forwarding=forwarding)

        publisher = CallStatePublisher(hass, registry, before_delivery=before_delivery)
        data.services.adopt("state_publisher", publisher, closer=publisher.close)
