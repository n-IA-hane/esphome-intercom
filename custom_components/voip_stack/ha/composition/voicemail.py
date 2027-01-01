# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""HA admission and composition of the restricted mailbox policies."""

from contextvars import copy_context

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...apps.voicemail import DepositSettings, VoicemailDeposit
from ...apps.voicemail.menu import MenuSettings, VoicemailMenu
from ..automation.automation_context import current_execution
from ..configuration.duration_policy import resolve_service_timeout
from .application_host import attach_application_policy
from ..services.mailbox_services import MailboxServices
from ..configuration.mailbox_config import mailbox_display_name, mailbox_settings
from ..media.mailbox import get_archive
from ..services.mailbox_commands import selected_mailbox
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.causes import TerminalReason
from ...pbx.call.session import CleanupStage
from ...pbx.plan.roster import RosterEntry


async def async_send_to_voicemail(call: ServiceCall) -> None:
    """An explicit automation action transfers its call to one enabled mailbox."""
    from ..automation.automation_call import resolve_application_action
    endpoint = await selected_mailbox(call, call.data["mailbox"])
    settings = mailbox_settings(call.hass, endpoint.endpoint_id)
    if not settings.get("enabled", False):
        raise ServiceValidationError("Enable voicemail for the selected phone first")
    await get_archive(call.hass)
    application, bound = await resolve_application_action(call)
    application.claim(bound)
    if application.lock.locked():
        raise ServiceValidationError("Wait for the current announcement before sending the call to voicemail")
    await start_voicemail_application(
        call.hass, application.session, application.invite, endpoint, application.local_ip,
        previous=application, skip_greeting=bool(call.data.get("skip_greeting", False)),
    )


def _validated_application_settings(hass, endpoint, mode):
    """Reject an invalid policy before replacing an existing call application."""
    from ..configuration.mailbox_config import validate_mailbox_settings

    settings = mailbox_settings(hass, endpoint.endpoint_id) if endpoint is not None else {}
    if (mode == "deposit" or endpoint is not None) and not settings.get("enabled", False):
        raise ServiceValidationError("Enable voicemail for the selected phone first")
    if mode == "deposit":
        try:
            settings = validate_mailbox_settings(settings)
        except ValueError as error:
            raise ServiceValidationError(str(error)) from error
        resolve_service_timeout(hass, "voicemail_greeting_timeout")
    else:
        for key in ("voicemail_menu_setup_timeout", "ivr_prompt_timeout", "ivr_digit_timeout", "ivr_interdigit_timeout"):
            resolve_service_timeout(hass, key)
    return settings


def _request_mailbox(hass, request):
    from ..runtime.entry import endpoint_directory

    entry = request.decision.entry
    from ...pbx.plan.directory import MailboxMode

    target = entry.mailbox if entry is not None else None
    if target is None:
        return MailboxMode.DEPOSIT, None
    identity = request.source_endpoint_id if target.mode is MailboxMode.OWN else target.endpoint_id
    return target.mode, endpoint_directory(hass).get(identity) if identity else None


def _menu_voice(hass, mode, driver):
    """Only the account's own document can select recordings without prompts."""
    from ...pbx.call.leg_driver import DriverCapability
    from ..configuration.voicemail_config import require_voicemail_config

    return require_voicemail_config(hass, allow_silent=(
        mode == "own" and driver is not None and DriverCapability.DOCUMENT_CONTROL in driver.capabilities))


async def prepare_voicemail_application(hass, request):
    """Load the archive before a route may withdraw its existing destination."""
    from ...pbx.call.snapshots import CallPrecondition

    session = request.session
    registry = session.state_runtime
    expected = CallPrecondition.capture(session)
    worker = registry.task_for(session.call_id, "forward")
    mode, endpoint = _request_mailbox(hass, request)
    from ...pbx.plan.errors import PlanAdmissionError
    try:
        _validated_application_settings(hass, endpoint, mode)
    except ServiceValidationError as error:
        raise PlanAdmissionError(TerminalReason.UNAVAILABLE, str(error), code="voicemail_unavailable") from error
    if mode != "deposit":
        try:
            _menu_voice(hass, mode, request.source_driver)
        except ServiceValidationError as error:
            raise PlanAdmissionError(TerminalReason.APPLICATION_FAILED, str(error),
                code="voicemail_voice_unavailable") from error
    await get_archive(hass)
    if (registry.get_session(session.call_id, generation=expected.generation) is not session
            or not expected.matches(session)
            or registry.task_for(session.call_id, "forward") is not worker):
        raise ServiceValidationError("The call changed before voicemail could take control")
    _validated_application_settings(hass, endpoint, mode)
    if mode != "deposit":
        _menu_voice(hass, mode, request.source_driver)


async def start_voicemail_application(hass, session, invite, endpoint, local_ip, *,
                                      previous=None, local_source=None, skip_greeting=False,
                                      mode="deposit", selection="", caller_endpoint_id="", source_driver=None, membership_change=None):
    """Acquire one current session and attach its mailbox deposit application."""
    registry = session.state_runtime
    session.ensure_live()
    control, revision, generation = session.control, session.revision, session.generation

    voice = _menu_voice(hass, mode, source_driver) if mode != "deposit" else {}
    settings = _validated_application_settings(hass, endpoint, mode)
    archive = await get_archive(hass)
    # Opening the archive can yield while the user edits the mailbox or PBX.
    # Recheck the current owner before transition/attach/closing the old app.
    settings = _validated_application_settings(hass, endpoint, mode)
    label = (mailbox_display_name(endpoint) if mode != "deposit"
             else endpoint.name if endpoint is not None else "Voicemail")
    identity = endpoint.endpoint_id if endpoint is not None else ""

    recorded_caller = session.callee if previous is not None and previous.outgoing else session.caller
    if session.routing_origin.inbound_trunk_id and not (previous is not None and previous.outgoing):
        recorded_caller = str(session.metadata.get("caller_name") or recorded_caller)
    if (registry.get_session(session.call_id, generation=generation) is not session
            or not session.live or session.control is not control or session.revision != revision):
        raise ServiceValidationError("The call changed before voicemail could take control")
    if mode == "deposit" and not skip_greeting and settings.get("greeting_text"):
        from ..configuration.voicemail_config import voicemail_config

        voice = voicemail_config(hass)
    services = MailboxServices(hass, archive, voice, generation=generation, party=recorded_caller)
    if mode == "deposit":
        from ..runtime.entry import endpoint_directory

        outgoing = previous is not None and previous.outgoing
        source = endpoint_directory(hass).get(session.participants.source_endpoint_id)
        caller_number = str(session.metadata.get("called_number" if outgoing else "caller_number") or "")
        # Colleagues know an extension, not the SIP username their phone signs in with.
        if source is not None and source.extension and not outgoing and caller_number in {"", source.username}:
            caller_number = source.extension
        caller_name = recorded_caller if recorded_caller != caller_number else ""
        if caller_number.casefold() in {"anonymous", "restricted", "withheld", "private"}:
            caller_name = caller_number = ""
        policy_settings = DepositSettings(settings["max_seconds"],
            resolve_service_timeout(hass, "voicemail_greeting_timeout"),
            str(settings.get("greeting_media") or ""), account_name=label,
            greeting_text=str(settings.get("greeting_text") or "") if voice else "")
        def factory(call):
            return VoicemailDeposit(call, services, identity, policy_settings,
                caller_number=caller_number, caller_name=caller_name, caller_origin=session.routing_origin.ingress,
                recorded_caller=recorded_caller, skip_greeting=skip_greeting)
    else:
        policy_settings = MenuSettings(voice.get("language"), *(
            resolve_service_timeout(hass, key) for key in ("voicemail_menu_setup_timeout",
                "ivr_prompt_timeout", "ivr_digit_timeout", "ivr_interdigit_timeout")))
        def factory(call):
            return VoicemailMenu(call, services, identity, caller_endpoint_id, policy_settings, selection=selection)
    voicemail = attach_application_policy("voicemail", factory,
        hass, session, invite, RosterEntry(identity or "mailbox", name=label), local_ip,
        previous=previous, local_source=local_source, source_driver=source_driver,
        membership_change=membership_change, private_dtmf=mode != "deposit",
        stage=CleanupStage.RESERVATION if mode == "deposit" else CleanupStage.MEDIA,
        events=(CallActivityKind.VOICEMAIL_RECORDING, CallActivityKind.VOICEMAIL_MENU_READY))
    context = copy_context()
    context.run(current_execution.set, None)
    context.run(voicemail.start, f"voicemail-{mode}")
    try:
        receipt = await voicemail.wait_answered()
        if (session.owner, session.route_kind, session.callee) != ("voicemail", "voicemail", label):
            if registry.transition(session.call_id, owner="voicemail", route_kind="voicemail", callee=label,
                    expected_control=receipt.control, expected_revision=session.revision) is None:
                raise ServiceValidationError("The call changed before voicemail could take control")
        if previous is not None:
            await previous.close("forwarded")
            registry.release_resource(session.call_id, previous.resource_name, value=previous)
        return voicemail
    except BaseException:
        from ..media.local_application import rollback_application_preparation
        await voicemail.close("application_preparation_failed")
        rollback_application_preparation(voicemail)
        raise


async def enter_voicemail_application(hass, request, local_ip):
    """Admit mailbox policy before installing on the existing participation."""
    from ...pbx.plan.plan import ApplicationResult

    decision = request.decision
    if decision.entry is None:
        return ApplicationResult.refused(TerminalReason.NOT_FOUND)
    mode, mailbox = _request_mailbox(hass, request)
    if mode == "own" and mailbox is None:
        return ApplicationResult.refused(TerminalReason.FORBIDDEN, "unknown_mailbox_caller")
    if mode != "login" and (mailbox is None or not mailbox_settings(hass, mailbox.endpoint_id).get("enabled", False)):
        return ApplicationResult.refused(TerminalReason.UNAVAILABLE, "voicemail_unavailable")
    if mode != "deposit":
        try:
            _menu_voice(hass, mode, request.source_driver)
        except ServiceValidationError:
            return ApplicationResult.refused(TerminalReason.UNAVAILABLE, "voicemail_voice_unavailable")
    # A receptionist with a spoken introduction has already greeted this caller.
    # Preserve the personal greeting when handing off to an individual's mailbox.
    from ...pbx.account.phone_policy import DestinationKind

    receptionist = getattr(request.previous, "telephone_agent", None)
    always = mailbox.policy.always if mailbox is not None else None
    introduced = bool(mode == "deposit" and receptionist and receptionist.profile.greeting
                      and always and always.kind is DestinationKind.VOICEMAIL
                      and always.target == mailbox.endpoint_id)
    application = await start_voicemail_application(hass, request.session,
        request.source, mailbox, local_ip, previous=request.previous,
        local_source=request.participant, mode=mode, skip_greeting=introduced,
        selection=decision.entry.mailbox.selection if mode == "own" else "",
        caller_endpoint_id=request.source_endpoint_id, source_driver=request.source_driver,
        membership_change=request.membership_change)
    return ApplicationResult.accepted(application)
