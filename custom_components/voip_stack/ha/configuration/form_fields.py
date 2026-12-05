"""Native field helpers shared by the entry and subentry editors."""

from homeassistant.helpers.selector import NumberSelector, NumberSelectorConfig


def _group_route_values(*values: object) -> list[str]:
    return [
        part.strip()
        for value in values
        for part in str(value or "").split(",")
        if part.strip()
    ]


def _port_selector():
    return NumberSelector(NumberSelectorConfig(min=1, max=65535, step=1, mode="box"))
