"""Advisory audio discovery owned by authenticated registrar bindings."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from ...drivers.sip.sip_capabilities import probe_contact
from ..runtime.tasks import create_runtime_task
from ..runtime.entry import require_runtime_data, sip_endpoint_manager, sip_registrar


async def wait_for_target_capabilities(hass, target, *, timeout=0.5):
    """Wait within one shared budget without taking ownership of registrar probes."""
    runtime = require_runtime_data(hass)
    directory = runtime.directory
    registrar = sip_registrar(hass)
    if directory is None or registrar is None or timeout <= 0:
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
    pending = {task for (username, _generation), task in runtime.capability_probes.items()
               if username in users and not task.done()}
    if pending:
        completed, _ = await asyncio.wait(pending, timeout=min(float(timeout), 0.5))
        if completed:
            await asyncio.gather(*completed, return_exceptions=True)


def schedule_capability_probe(hass, username):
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
        key = (user, binding.capability_generation)
        if binding.capabilities is not None or key in runtime.capability_probes:
            continue
        task = create_runtime_task(hass, async_probe(hass, username, binding.capability_generation))
        runtime.capability_probes[key] = task

        def completed(done, key=key):
            if runtime.capability_probes.get(key) is done:
                runtime.capability_probes.pop(key, None)

        task.add_done_callback(completed)


async def async_probe(hass, username, generation=None, *, refresh: Callable[[], Awaitable[None]] | None = None):
    """Publish only while registrar, listener and binding lifetime still match."""
    registrar = sip_registrar(hass)
    manager = sip_endpoint_manager(hass)
    if registrar is None or manager is None:
        return
    def current_owners() -> bool:
        return sip_registrar(hass) is registrar and sip_endpoint_manager(hass) is manager

    if not await probe_contact(registrar, manager, username, generation, current_owners=current_owners):
        return
    if refresh is not None:
        await refresh()
    else:
        coordinator = require_runtime_data(hass).phonebook
        if coordinator is not None:
            await coordinator.async_refresh(deliver=True)
