# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate typed PBX admission failures only at Home Assistant commands."""

from functools import wraps
from ...pbx.plan.errors import PlanAdmissionError
from ..runtime.errors import service_error


def translate_plan_failures(handler):
    @wraps(handler)
    async def translated(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except PlanAdmissionError as error:
            raise service_error(error.detail, error.code or "destination_not_forwardable",
                **error.values) from error
    return translated
