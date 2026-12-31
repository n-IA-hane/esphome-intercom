"""Give one account an exact list of favorites, as its editor does."""


def arrange(hass, viewer, keys):
    from custom_components.voip_stack.ha.configuration.entry import config_entry
    from custom_components.voip_stack.ha.configuration.quick_contacts import arranged, choices, save_quick

    catalog = {row["key"]: row for row in choices(config_entry(hass), viewer, include_all=True)}
    save_quick(hass, viewer, arranged(keys, catalog))
