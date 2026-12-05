"""A public account membership action creates its persisted queue policy."""

import pytest
from homeassistant.core import ServiceCall

from .test_group_configuration_native_ha import add_account
from .test_group_configuration_native_ha import custom_integration_path as custom_integration_path
from .test_group_configuration_native_ha import phone_lab as phone_lab

pytestmark = pytest.mark.ha


async def test_public_membership_creates_queue_policy_before_runtime_reads_it(phone_lab):
    from custom_components.voip_stack.ha.composition.queue.queue_manager import async_setup_queues
    from custom_components.voip_stack.ha.configuration.group_config import group_records, group_subentries
    from custom_components.voip_stack.ha.services.group_membership_commands import async_set_phone_memberships_service

    lab = phone_lab
    account, device = add_account(lab, "Operator")
    assert not group_records(lab.entry, "queue")
    assert lab.runtime.queues is None

    await async_set_phone_memberships_service(ServiceCall(
        lab.hass, "voip_stack", "set_phone_memberships",
        {"phone": device.id, "field": "queues", "value": ["New support"]},
    ))

    # Inspect the actual stored subentry before constructing the runtime reader.
    (stored,) = group_subentries(lab.entry)
    identity = stored.data["group_id"]
    assert stored.data["name"] == "New support"
    assert stored.data["origin"] == "auto"
    assert stored.data["members"] == ["Operator"]
    durations = {key: stored.data["policy"][key]
                 for key in ("max_wait", "no_agent_wait", "retry_delay", "wrap_up")}
    assert durations == {"max_wait": 60, "no_agent_wait": 1, "retry_delay": 1, "wrap_up": 0}
    assert "queues" not in account.data
    assert lab.runtime.queues is None

    manager = await async_setup_queues(lab.hass, lab.entry)
    try:
        queue = manager.resolve("New support")
        assert queue.queue_id == identity and queue.members == ("Operator",)
        assert {key: getattr(manager.policy(identity), key) for key in durations} == durations
        assert manager.agent_states[identity] == {"Operator": "available"}
        assert stored.data["policy"]["max_wait"] == 60

        await async_set_phone_memberships_service(ServiceCall(
            lab.hass, "voip_stack", "set_phone_memberships",
            {"phone": device.id, "field": "queues", "value": []},
        ))
        assert not group_records(lab.entry, "queue")
        assert manager.resolve("New support") is None
        assert not manager.policies and not manager.agent_states
    finally:
        await manager.close()


async def test_account_unloaded_during_authorization_cannot_create_a_queue(phone_lab, monkeypatch):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.configuration.group_records import group_records
    from custom_components.voip_stack.ha.services import service_endpoints
    from custom_components.voip_stack.ha.services.group_membership_commands import async_set_phone_memberships_service

    lab = phone_lab
    _, device = add_account(lab, "Operator")
    authorize = service_endpoints.async_require_phone_service_control

    async def unload_after_authorization(hass, call, *, endpoint):
        await authorize(hass, call, endpoint=endpoint)
        lab.entry.runtime_data = None

    monkeypatch.setattr(service_endpoints, "async_require_phone_service_control", unload_after_authorization)
    try:
        with pytest.raises(ServiceValidationError, match="configuration changed"):
            await async_set_phone_memberships_service(ServiceCall(
                lab.hass, "voip_stack", "set_phone_memberships",
                {"phone": device.id, "field": "queues", "value": ["New support"]},
            ))
        assert group_records(lab.entry) == {}
    finally:
        lab.entry.runtime_data = lab.runtime
