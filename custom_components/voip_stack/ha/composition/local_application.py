# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish the selected application host and its exact source participation."""

from __future__ import annotations

from ...pbx.call.session import SessionHandoff
from ..media.local_application import ApplicationPreparation


def attach_local_application(application_type, hass, session, invite, contact, local_ip, *,
                             previous=None, local_source=None, **settings):
    """Attach one application capability after its session grants ownership."""
    session.ensure_live()
    registry = session.state_runtime
    preanswered = registry.resource_for(session.call_id, "preanswered")
    source = local_source or (previous.local_source if previous is not None else None)
    driver = settings.get("source_driver")
    if source is None and driver is not None:
        source = driver.application_context().get("local_source")
    if source is not None:
        if registry.get_session(source.token.call_id, generation=source.token.generation) is not session:
            raise RuntimeError("The local application source belongs to another call generation")
        current_source = registry.resource_for(session.call_id, "browser_source")
        if current_source is not None and current_source is not source:
            raise RuntimeError("The local application source capability has changed")
    if previous is not None and "source_client" not in settings:
        settings["source_client"] = previous.source_client
    application = application_type(
        hass, session, invite, contact, local_ip,
        media=previous.media if previous is not None else None,
        answered=previous.answered if previous is not None else bool((preanswered or {}).get("final_response_sent")),
        outgoing=previous.outgoing if previous is not None else False,
        playback=(source.playback if source is not None else
                  previous.playback if previous is not None else None),
        local_source=source, **settings,
    )
    # The native automation action can acquire its caller directly, without
    # passing through a forward/parking route that already published this
    # capability. Keep both identities in the same synchronous inventory change.
    with SessionHandoff(registry, session) as handoff:
        membership = application.membership_change
        previous_control = session.control
        previous_media_binding = None
        source_paused = source.paused if source is not None else None
        if membership is not None:
            membership.validate()
            membership.preserve(handoff)
        if source is not None:
            handoff.preserve(source, "paused", "committed")
            if current_source is None:
                registry.own_resource(session.call_id, f"browser_source:{session.call_id}", source, None,
                    generation=session.generation)
        registry.own_resource(session.call_id, application.resource_name, application, application.close,
                              stage=application.cleanup_stage, generation=session.generation)
        session.control.bind_application(application)
        if membership is not None:
            membership.authorize_application(application, previous_control)
        if application.media is not None:
            handoff.preserve(application.media, "application", "on_dtmf", "on_dtmf_fallback", "private_dtmf")
            previous_media_binding = (application.media, tuple(getattr(application.media, name)
                for name in ("application", "on_dtmf", "on_dtmf_fallback", "private_dtmf")))
            application.media.bind_application(application)
        if source is not None:
            if not source.committed:
                if not source.paused:
                    source.pause()
        elif previous is None:
            session.update_participants(endpoint_id=session.participants.source_endpoint_id,
                dest_endpoint_id="", target_endpoint_id="", ring_endpoint_ids=())
        from ...pbx.call.application_receipt import ApplicationCommitReceipt
        application.commit_receipt = ApplicationCommitReceipt.capture(session, application)
        application._preparation = ApplicationPreparation(application.commit_receipt,
            previous_control, previous_media_binding, source_paused)
    return application
