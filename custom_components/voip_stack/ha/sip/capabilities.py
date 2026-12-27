# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Advisory audio discovery owned by authenticated registrar bindings."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from ...drivers.sip.sip_capabilities import probe_contact
from ..runtime.tasks import create_runtime_task
from ..runtime.entry import require_runtime_data, sip_endpoint_manager, sip_registrar


def schedule_target_capability_probes(hass, target):
    """Refresh asynchronously; an unavailable OPTIONS reply never blocks Dial."""
    runtime = require_runtime_data(hass)
    directory = runtime.directory
    registrar = sip_registrar(hass)
    if directory is None or registrar is None:
        return
    try:
        row = directory.resolve(str(target))
    except ValueError:
        # The routing owner reports ambiguous destinations with its own error.
        return
    if row is None:
        return
    rows = [row]
    for member in row.group.members if row.group is not None else ():
        try:
            candidate = directory.resolve_reference(member)
        except ValueError:
            continue
        if candidate is not None:
            rows.append(candidate)
    users = {item.id.casefold() for item in rows if registrar.registered_contacts(item.id)}
    for username in users:
        schedule_capability_probe(hass, username)


def resume_busy_probes(hass, runtime, session):
    """Retry OPTIONS on release only for participants that actually reported busy."""
    registrar = runtime.services.get("registrar")
    if registrar is None:
        return
    pending = [(binding.username, binding.capability_generation) for binding in registrar.registrations.values()
               if binding.capability_retry_on_idle]
    if not pending:
        return
    for username, generation in pending:
        endpoint = runtime.endpoints.by_username(username)
        if endpoint is not None and endpoint.endpoint_id in session.termination_participants:
            schedule_capability_probe(hass, username, generation=generation)


def schedule_capability_probe(hass, username, *, generation=None):
    """Schedule each uncached Contact once, without delaying REGISTER or INVITE."""
    runtime = require_runtime_data(hass)
    registrar = sip_registrar(hass)
    bindings = registrar.registered_contacts(username) if registrar is not None else ()
    user = username.casefold()
    live = {binding.capability_generation for binding in bindings}
    for key, task in tuple(runtime.capability_probes.items()):
        if key[0] == user and key[1] not in live:
            task.cancel()
            runtime.capability_probes.pop(key, None)
    for binding in bindings:
        if generation is not None and binding.capability_generation != generation:
            continue
        key = (user, binding.capability_generation)
        if key in runtime.capability_probes or (binding.capabilities_fresh and not binding.capability_probe_due):
            continue
        task = create_runtime_task(hass, async_probe(hass, username, binding.capability_generation))
        runtime.capability_probes[key] = task

        def completed(done, key=key):
            if runtime.capability_probes.get(key) is done:
                runtime.capability_probes.pop(key, None)
                if (sip_registrar(hass) is registrar
                        and any(item.capability_generation == key[1] and item.capability_probe_due
                                for item in registrar.registered_contacts(username))):
                    schedule_capability_probe(hass, username)

        task.add_done_callback(completed)


async def async_probe(hass, username, generation=None, *, refresh: Callable[[], Awaitable[None]] | None = None):
    """Publish only while registrar, listener and binding lifetime still match."""
    registrar = sip_registrar(hass)
    manager = sip_endpoint_manager(hass)
    if registrar is None or manager is None:
        return
    def current_owners() -> bool:
        return sip_registrar(hass) is registrar and sip_endpoint_manager(hass) is manager

    updated = await probe_contact(registrar, manager, username, generation, current_owners=current_owners)
    if not current_owners():
        return
    expiry = require_runtime_data(hass).services.get("registrar_expiry")
    if expiry is not None:
        expiry.reschedule()
    if not updated:
        return
    if refresh is not None:
        await refresh()
    else:
        coordinator = require_runtime_data(hass).phonebook
        if coordinator is not None:
            await coordinator.async_refresh(deliver=True)
