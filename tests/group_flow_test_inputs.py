"""Inputs for the actual HA group subentry editor, without a second editor."""


def account_devices(lab, *identities):
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device

    return {identity: async_ensure_endpoint_device(lab.hass, lab.entry,
        lab.runtime.endpoints.require(identity), lab.runtime.endpoints).id
        for identity in identities}


def member_rows(devices, *identities):
    return [{"device": devices[identity]} for identity in identities]


async def open_group_form(lab, *, subentry=None, kind="queue"):
    from .support.ha_frontend import prepare_frontend_dependency

    lab.hass.config.components.update(
        {"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    context = ({"source": "reconfigure", "subentry_id": subentry.subentry_id}
        if subentry is not None else {"source": "user"})
    form = await lab.hass.config_entries.subentries.async_init(
        (lab.entry.entry_id, "group"), context=context)
    if subentry is None:
        form = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {"kind": kind})
    return form


async def submit_group_form(lab, form, values):
    return await lab.hass.config_entries.subentries.async_configure(
        form["flow_id"], form["data_schema"](values))
