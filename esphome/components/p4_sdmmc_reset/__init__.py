# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Build-local backport of the official ESP32-P4 SDMMC reset order."""

import logging
from pathlib import Path

import esphome.codegen as cg
import esphome.config_validation as cv
from esphome.components import esp32
from esphome.core import CORE

CODEOWNERS = ["@n-IA-hane"]
DEPENDENCIES = ["esp32"]
CONFIG_SCHEMA = cv.Schema({})

_LOGGER = logging.getLogger(__name__)
_SDK_VERSIONS = (cv.Version(5, 5, 6), cv.Version(6, 0, 3), cv.Version(6, 1, 1))
_HOOK = "p4_sdmmc_reset.cmake"


async def to_code(config):
    if CORE.target_framework != "esp-idf" or esp32.get_esp32_variant() != esp32.VARIANT_ESP32P4:
        _LOGGER.warning("P4 SDMMC reset backport not applied: requires ESP32-P4 with ESP-IDF")
        return
    version = esp32.idf_version()
    if version not in _SDK_VERSIONS:
        _LOGGER.warning(
            "P4 SDMMC reset backport not applied to SDK %s: only exact ESP-IDF 5.5.6, 6.0.3 and 6.1.1 are supported",
            version,
        )
        return
    esp32.add_extra_build_file(_HOOK, Path(__file__).parent / _HOOK)
    hook = str(CORE.relative_build_path(_HOOK))
    includes = CORE.cmake_args.get("CMAKE_PROJECT_INCLUDE", "").split(";")
    includes = [value for value in includes if value]
    if hook not in includes:
        includes.append(hook)
    cg.add_cmake_arg("CMAKE_PROJECT_INCLUDE", ";".join(includes))
