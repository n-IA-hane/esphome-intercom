"""HA composes a Call owner explicitly; reads and old cleanup cannot replace it."""

import asyncio

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.composition import endpoint_lifecycle, endpoint_runtime
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.composition import runtime_composition
from custom_components.voip_stack.ha.runtime.services import ServicePhase
from custom_components.voip_stack.ha.runtime.tasks import cancel_runtime_tasks, create_runtime_task
from custom_components.voip_stack.pbx.runtime.state import RuntimePhase
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime, call_runtime_artifacts
from custom_components.voip_stack.drivers.sip.sip_endpoint import SipEndpointManager
from .test_automation_originate_ha import lab as lab


pytestmark = pytest.mark.ha


def runtime():
    return VoipStackRuntime(transport_config={"advertise_host": "127.0.0.1"},
        assist_config={}, trunk_config={}, endpoints=EndpointRegistry(), phones=None)


@pytest.fixture
async def entry_owner(hass):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime()
    yield entry
    current = entry.runtime_data
    if current.sip is not None:
        await current.services.shutdown(current.sip)


async def test_lookup_and_empty_shutdown_never_construct_a_call_owner(hass, entry_owner, monkeypatch):
    owned = entry_owner.runtime_data
    services = owned.services
    assert not hasattr(endpoint_lifecycle, "call_registry")

    def forbidden():
        raise AssertionError("A lookup or shutdown constructed a CallRegistry")

    monkeypatch.setattr(runtime_composition, "CallRegistry", forbidden)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="runtime is unavailable"):
            call_runtime_artifacts(hass)
        assert owned.sip is None and owned.services is services
        assert services.phase is ServicePhase.BUILDING
    await endpoint_lifecycle.async_stop_sip_endpoint(hass)
    assert owned.sip is None and owned.services is services
    assert services.phase is ServicePhase.CLOSED


async def test_repeated_lookup_preserves_every_composed_identity(hass, entry_owner, monkeypatch):
    owned = entry_owner.runtime_data
    calls = runtime_composition.compose_call_runtime(hass, owned)
    identity = (calls.leg_driver_factory, calls.connection_factory,
        calls.media_signaling_factory, calls.capture_source_identity,
        calls.capture_view_facts, owned.services.get("state_publisher"),
        owned.services.get("call_trace"))
    calls.activate()
    session = calls.upsert("retained", state="ringing", owner="router")
    control, sequence = session.control, session.event_context.sequence
    def forbidden(*_args, **_kwargs):
        raise AssertionError("A lookup reentered runtime composition")

    with monkeypatch.context() as reads:
        reads.setattr(runtime_composition, "compose_leg_drivers", forbidden)
        reads.setattr(runtime_composition, "bind_state_publisher", forbidden)
        reads.setattr(calls, "bind_endpoint_registry", forbidden)
        for _ in range(20):
            assert call_runtime_artifacts(hass) is calls
    assert runtime_composition.compose_call_runtime(hass, owned) is calls
    assert identity == (calls.leg_driver_factory, calls.connection_factory,
        calls.media_signaling_factory, calls.capture_source_identity,
        calls.capture_view_facts, owned.services.get("state_publisher"),
        owned.services.get("call_trace"))
    assert session.control is control and session.event_context.sequence == sequence
    assert calls.get_session(session.call_id) is session and session.live


async def test_old_shutdown_drains_only_its_captured_runtime(hass, entry_owner):
    old = entry_owner.runtime_data
    old_calls = runtime_composition.compose_call_runtime(hass, old)
    old_calls.activate()
    old_session = old_calls.upsert("same-id", state="ringing", owner="router")
    entered, finish = asyncio.Event(), asyncio.Event()
    stopped = []

    class Leases:
        async def async_close(self):
            entered.set()
            await finish.wait()

    old.services.attach("registrar_leases", Leases())
    old.services.attach("captured-service", object(), closer=lambda: stopped.append("old"))
    old_task = create_runtime_task(hass, asyncio.Event().wait())
    stopping = asyncio.create_task(endpoint_lifecycle.async_stop_sip_endpoint(hass))
    new_task = None
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(RuntimeError, match="shutdown has not completed"):
            runtime_composition.compose_call_runtime(hass, old)
        replacement = entry_owner.runtime_data = runtime()
        new_calls = runtime_composition.compose_call_runtime(hass, replacement)
        new_calls.activate()
        current = new_calls.upsert("same-id", state="ringing", owner="router")
        replacement.services.attach("captured-service", object(), closer=lambda: stopped.append("new"))
        new_task = create_runtime_task(hass, asyncio.Event().wait())
        finish.set()
        await asyncio.wait_for(stopping, 1)
        assert old.sip is None and old.services.phase is ServicePhase.CLOSED
        assert old_calls.phase is RuntimePhase.STOPPED and not old_session.live
        assert old_task.cancelled() and not old.tasks
        assert stopped == ["old"]
        assert call_runtime_artifacts(hass) is new_calls
        assert replacement.services.phase is ServicePhase.BUILDING
        assert new_calls.get_session("same-id") is current and current.live
        assert new_task in replacement.tasks and not new_task.done()
    finally:
        finish.set()
        await asyncio.gather(stopping, return_exceptions=True)
        if new_task is not None:
            await cancel_runtime_tasks(hass)


async def test_restart_requires_completed_shutdown_and_builds_new_adapters(hass, entry_owner):
    owned = entry_owner.runtime_data
    previous = runtime_composition.compose_call_runtime(hass, owned)
    previous_services = owned.services
    previous_factory = previous.leg_driver_factory
    previous.activate()
    await endpoint_lifecycle.async_stop_sip_endpoint(hass)
    assert owned.sip is None
    with pytest.raises(RuntimeError, match="runtime is unavailable"):
        call_runtime_artifacts(hass)
    assert owned.services is previous_services and previous_services.phase is ServicePhase.CLOSED
    current = runtime_composition.compose_call_runtime(hass, owned)
    assert current is not previous and current.phase is RuntimePhase.DARK
    assert owned.services is not previous_services
    assert current.leg_driver_factory is not previous_factory
    assert owned.services.get("state_publisher").registry is current
    assert previous.phase is RuntimePhase.STOPPED


@pytest.mark.parametrize("raises", [False, True], ids=["refused", "exception"])
async def test_failed_listener_start_drains_the_exact_composed_services(lab, monkeypatch, raises):
    await endpoint_lifecycle.async_stop_sip_endpoint(lab.hass)
    started, stopped = [], []
    stop = SipEndpointManager.stop

    async def fail_start(manager):
        started.append(manager)
        if raises:
            raise OSError("Injected bind failure")
        return False

    async def record_stop(manager):
        stopped.append(manager)
        await stop(manager)

    monkeypatch.setattr(SipEndpointManager, "start", fail_start)
    monkeypatch.setattr(SipEndpointManager, "stop", record_stop)
    if raises:
        with pytest.raises(OSError, match="Injected bind failure"):
            await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    else:
        assert not await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    assert len(started) == 1 and stopped == started
    assert lab.runtime.sip is None and lab.runtime.services.phase is ServicePhase.CLOSED
    assert started[0].udp_server is None and started[0].tcp_server is None
    with pytest.raises(RuntimeError, match="runtime is unavailable"):
        call_runtime_artifacts(lab.hass)


async def test_failed_lease_restore_drains_partial_composition(lab, monkeypatch):
    from custom_components.voip_stack.ha.sip.registrar_storage import RegistrarLeaseStore
    await endpoint_lifecycle.async_stop_sip_endpoint(lab.hass)
    captured = []

    async def fail_restore(leases):
        captured.append((leases, lab.runtime.sip, lab.runtime.services))
        raise OSError("Injected lease load failure")

    monkeypatch.setattr(RegistrarLeaseStore, "async_restore", fail_restore)
    with pytest.raises(OSError, match="lease load failure"):
        await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    leases, calls, services = captured[0]
    assert leases._closed and calls.phase is RuntimePhase.STOPPED
    assert services.phase is ServicePhase.CLOSED and lab.runtime.sip is None
    assert services.get("state_publisher").delivered == {}


@pytest.mark.parametrize("wait_at", ("restore", "listener"))
async def test_replaced_startup_cannot_attach_or_stop_successor_services(lab, monkeypatch, wait_at):
    from custom_components.voip_stack.ha.sip.registrar_storage import RegistrarLeaseStore
    await endpoint_lifecycle.async_stop_sip_endpoint(lab.hass)
    entry = next(item for item in lab.hass.config_entries.async_entries("voip_stack")
                 if item.runtime_data is lab.runtime)
    entered, finish = asyncio.Event(), asyncio.Event()
    created = []
    owner = RegistrarLeaseStore if wait_at == "restore" else SipEndpointManager
    method = "async_restore" if wait_at == "restore" else "start"
    original = getattr(owner, method)

    async def delayed(resource):
        created.append(resource)
        result = await original(resource)
        entered.set()
        await finish.wait()
        return result

    monkeypatch.setattr(owner, method, delayed)
    startup = asyncio.create_task(endpoint_runtime.async_start_sip_endpoint(lab.hass))
    replacement = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        old_calls, old_services = lab.runtime.sip, lab.runtime.services
        replacement = entry.runtime_data = runtime()
        new_calls = runtime_composition.compose_call_runtime(lab.hass, replacement)
        new_calls.activate()
        untouched = []
        replacement.services.attach("sentinel", object(), closer=lambda: untouched.append(True))
        finish.set()
        with pytest.raises(RuntimeError, match="startup owner was replaced"):
            await asyncio.wait_for(startup, 2)
        assert old_calls.phase is RuntimePhase.STOPPED and old_services.phase is ServicePhase.CLOSED
        assert lab.runtime.sip is None
        assert call_runtime_artifacts(lab.hass) is new_calls
        assert replacement.services.phase is ServicePhase.BUILDING and untouched == []
        if wait_at == "listener":
            assert created[0].udp_server is None and created[0].tcp_server is None
        else:
            assert created[0]._closed
    finally:
        finish.set()
        await asyncio.gather(startup, return_exceptions=True)
        if replacement is not None:
            await replacement.services.shutdown(replacement.sip)
        entry.runtime_data = lab.runtime
