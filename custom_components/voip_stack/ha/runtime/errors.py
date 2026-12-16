# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Construct translated Home Assistant errors for entry-scoped adapters."""

from homeassistant.exceptions import ServiceValidationError

from .. import DOMAIN


def service_error(
    message: str,
    key: str,
    **placeholders: object,
) -> ServiceValidationError:
    """Return one translated service error with a stable log message."""

    translated = {name: str(value) for name, value in placeholders.items()}
    return ServiceValidationError(
        message,
        translation_domain=DOMAIN,
        translation_key=key,
        **({"translation_placeholders": translated} if translated else {}),
    )
