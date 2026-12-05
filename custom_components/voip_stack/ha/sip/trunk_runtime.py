"""SIP trunk lifecycle for VoIP Stack."""

from __future__ import annotations

from ..runtime.entry import integration_services as _integration_services


import asyncio
import logging
from dataclasses import replace

from homeassistant.core import HomeAssistant

from ..configuration.config import normalized_trunk_config, trunk_config, trunk_enabled
from ..configuration.trunk_client import create_trunk_client, trunk_client_config
from ...core.task_cleanup import async_wait_for_cleanup, run_cleanup
from ...core.task_runtime import create_deferred_task
from ..runtime.entry import sip_endpoint_manager, sip_endpoint_runtime, sip_trunks, runtime_data

_LOGGER = logging.getLogger(__name__)


async def async_start_sip_trunk(hass: HomeAssistant, *, local_ip: str) -> bool:
    runtime = runtime_data(hass)
    from ..configuration.entry import config_entry
    from ..configuration.trunk_config import clear_removed_trunk_default
    from ..diagnostics.configuration_issues import async_sync_trunk_default_issue
    entry = config_entry(hass)
    if runtime is not None and entry is not None:
        clear_removed_trunk_default(hass, entry, runtime.trunk_configs)
        if runtime.default_trunk_id and runtime.default_trunk_id not in runtime.trunk_configs:
            runtime.default_trunk_id = ""
            runtime.trunk_config = normalized_trunk_config({})
        async_sync_trunk_default_issue(hass, runtime.trunk_configs, runtime.default_trunk_id)
    configs = runtime.trunk_configs if runtime is not None and runtime.trunk_configs else {"": trunk_config(hass)}
    enabled = {identity: cfg for identity, cfg in configs.items() if trunk_enabled(cfg)}
    if not enabled:
        return True
    if not local_ip:
        _LOGGER.warning("SIP trunks disabled: HA advertise IP is unknown")
        return False
    endpoint = sip_endpoint_manager(hass)
    pbx_runtime = sip_endpoint_runtime(hass)
    if pbx_runtime is None:
        return False
    for identity, cfg in enabled.items():
        trunk = create_trunk_client(hass, cfg, local_ip=local_ip, trunk_id=identity)
        if endpoint is not None:
            trunk.attach_endpoint_manager(endpoint)
        _integration_services(hass).adopt(f"trunk:{identity}" if identity else "trunk", trunk, closer=trunk.stop)
        try:
            await trunk.start()
        except Exception as err:
            _LOGGER.warning("SIP trunk startup failed id=%s: %s", identity, err)
    return True


async def async_stop_sip_trunk(hass: HomeAssistant) -> None:
    runtime = runtime_data(hass)
    if runtime is None or runtime.sip is None:
        return
    task = runtime.trunk_stop_task
    if not isinstance(task, asyncio.Task) or task.done():
        task = create_deferred_task(
            _async_stop_sip_trunk(runtime.services, sip_trunks(hass)),
            name="voip-sip-trunk-runtime-stop",
        )
        runtime.trunk_stop_task = task
    try:
        await async_wait_for_cleanup(task)
    finally:
        if task.done() and runtime.trunk_stop_task is task:
            runtime.trunk_stop_task = None


async def async_reconcile_trunks(hass: HomeAssistant, entry) -> None:
    """Adopt validated replacements without reloading other phones or trunks."""
    from ..configuration.config import async_advertise_host
    from ..configuration.trunk_config import entry_trunk_configs, entry_default_trunk, sync_trunk_devices, clear_removed_trunk_default
    from ...core.codec_policy import CodecPolicy

    runtime = runtime_data(hass)
    if runtime is None or runtime.sip is None:
        return
    async with runtime.trunk_update_lock:
        configs = entry_trunk_configs(entry)
        clear_removed_trunk_default(hass, entry, configs)
        default = entry_default_trunk(entry, configs)
        from ..diagnostics.configuration_issues import async_sync_trunk_default_issue
        async_sync_trunk_default_issue(hass, configs, default)
        sync_trunk_devices(hass, entry)
        parent = CodecPolicy.from_config(entry.data, prefix="")
        current_clients = sip_trunks(hass)
        if configs == runtime.trunk_configs and default == runtime.default_trunk_id and all(
            not trunk_enabled(cfg) or ((client := current_clients.get(identity)) is not None
                                      and client.config == trunk_client_config(cfg, parent=parent))
            for identity, cfg in configs.items()
        ):
            return
        local_ip = await async_advertise_host(hass)
        owner = runtime.sip
        clients = sip_trunks(hass)
        planned = []
        prepared = []
        policy_updates = []
        try:
            for identity, cfg in configs.items():
                old = clients.pop(identity, None)
                if old is not None and trunk_enabled(cfg):
                    desired = trunk_client_config(cfg, parent=parent)
                    if replace(old.config, digest_mode=desired.digest_mode) == desired:
                        # Digest policy changes only future transactions. Keep
                        # the existing registration and its owned flow intact.
                        policy_updates.append((old, desired))
                        continue
                pending_name = f"pending_trunk:{identity}"
                candidate = runtime.services.get(pending_name)
                if candidate is not None and (not trunk_enabled(cfg) or candidate.config != trunk_client_config(cfg, parent=parent)):
                    await candidate.stop()
                    runtime.services.release(pending_name, candidate)
                    candidate = None
                if trunk_enabled(cfg) and candidate is None:
                    candidate = create_trunk_client(hass, cfg, local_ip=local_ip, trunk_id=identity)
                    runtime.services.adopt(pending_name, candidate, closer=candidate.stop)
                    prepared.append((pending_name, candidate))
                    await candidate.start()
                elif candidate is not None:
                    prepared.append((pending_name, candidate))
                planned.append((f"trunk:{identity}", old, pending_name, candidate))
            if runtime.sip is not owner or owner.phase.value != "active":
                raise RuntimeError("SIP runtime stopped while preparing trunk changes")
            endpoint = sip_endpoint_manager(hass)
            if endpoint is not None:
                for _name, candidate in prepared:
                    candidate.attach_endpoint_manager(endpoint)
        except BaseException:
            async def discard():
                results = await asyncio.gather(*(client.stop() for _name, client in prepared), return_exceptions=True)
                for (name, client), result in zip(prepared, results, strict=True):
                    if not isinstance(result, BaseException):
                        runtime.services.release(name, client)
            await run_cleanup(discard, name="voip-trunk-update-rollback")
            raise
        planned.extend((f"trunk:{identity}" if identity else "trunk", client, "", None)
                       for identity, client in clients.items())
        retired = []
        # No await during the ownership/configuration cutover.
        for client, desired in policy_updates:
            client.config = desired
        for name, old, pending_name, candidate in planned:
            if old is not None:
                runtime.services.release(name, old)
                retired_name = f"retired_{name}:{old.call_id}"
                runtime.services.adopt(retired_name, old, closer=old.stop)
                retired.append((retired_name, old))
            if candidate is not None:
                runtime.services.release(pending_name, candidate)
                runtime.services.adopt(name, candidate, closer=candidate.stop)
        runtime.trunk_configs = configs
        runtime.default_trunk_id = default
        runtime.trunk_config = configs.get(default, normalized_trunk_config({}))
        from homeassistant.helpers.dispatcher import async_dispatcher_send
        from ..configuration.trunk_config import TRUNK_UPDATE_SIGNAL
        async_dispatcher_send(hass, TRUNK_UPDATE_SIGNAL, "")
        for name, client in retired:
            await client.stop()
            runtime.services.release(name, client)


async def _async_stop_sip_trunk(services, clients) -> None:
    for identity, trunk in clients.items():
        try:
            await trunk.stop()
        except Exception:
            _LOGGER.debug("Ignoring SIP trunk stop error id=%s", identity, exc_info=True)
            continue
        services.release(f"trunk:{identity}" if identity else "trunk", trunk)
