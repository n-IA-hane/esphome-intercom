# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Enable the configured SIP registrar when creating the first active account."""

from homeassistant.core import callback

from .const import CONF_REGISTRAR_ENABLED


@callback
def async_enable_registrar_for_new_account(hass, entry):
    """Enable the existing server setting once when an enabled account is created."""
    data = {**entry.data, CONF_REGISTRAR_ENABLED: True}
    options = dict(entry.options)
    if CONF_REGISTRAR_ENABLED in options:
        options[CONF_REGISTRAR_ENABLED] = True
    if data != dict(entry.data) or options != dict(entry.options):
        hass.config_entries.async_update_entry(entry, data=data, options=options)
    # New ESP accounts can REGISTER immediately from their native RPC. Keep
    # the existing runtime projection current before that first request.
    runtime = getattr(entry, 'runtime_data', None)
    if runtime is not None:
        runtime.transport_config[CONF_REGISTRAR_ENABLED] = True
        registrar = runtime.services.get('registrar') if runtime.sip is not None else None
        if registrar is not None:
            registrar.enabled = True
