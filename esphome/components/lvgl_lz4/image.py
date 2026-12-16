# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Encode opaque RGB565 assets for the native LVGL variable-image decoder."""

from functools import cache

from PIL import Image
import esphome.codegen as cg
from esphome.components.const import CONF_BYTE_ORDER
from esphome.components.file.image import PREFETCH_FILES as PREFETCH_FILES, image_schema, validate_image_final
from esphome.components.image import (
    CONF_INVERT_ALPHA, CONF_OPAQUE, CONF_TRANSPARENCY, Image_, ImageRGB565,
    add_metadata, validate_settings,
)
from esphome.components.lvgl import defines as lv
import esphome.config_validation as cv
from esphome.const import CONF_DITHER, CONF_FILE, CONF_ID, CONF_RAW_DATA_ID, CONF_RESIZE, CONF_TYPE
from esphome.core import EsphomeError, HexInt

from .codec import encode, load_lz4

CODEOWNERS = ["@n-IA-hane"]
DEPENDENCIES = ["lvgl", "psram"]
StaticImage = cg.esphome_ns.namespace("lvgl_lz4").class_("StaticImage", Image_)


def validate_static(config):
    if (config[CONF_TYPE] != "RGB565" or config[CONF_TRANSPARENCY] != CONF_OPAQUE
            or config.get(CONF_BYTE_ORDER, "LITTLE_ENDIAN") != "LITTLE_ENDIAN"
            or config[CONF_INVERT_ALPHA] or config[CONF_DITHER] != "NONE"):
        raise cv.Invalid("lvgl_lz4 requires opaque little-endian RGB565 without dithering")
    if str(config[CONF_ID]).startswith("idle_"):
        raise cv.Invalid("Keep idle animation frames on the file platform")
    if CONF_RESIZE not in config or max(config[CONF_RESIZE]) > 360:
        raise cv.Invalid("lvgl_lz4 requires resize up to 360x360")
    return config


CONFIG_SCHEMA = cv.All(
    cv.require_esphome_version(2026, 12, 0), image_schema(StaticImage),
    validate_settings, validate_static,
)
FINAL_VALIDATE_SCHEMA = validate_image_final
_host_codec = cache(load_lz4)


async def to_code(config):
    # Match the file platform's resize and use its actual RGB565 encoder.
    path = config[CONF_FILE]
    with Image.open(path) as source:
        if source.format != "PNG" or getattr(source, "is_animated", False):
            raise EsphomeError("lvgl_lz4 supports single-frame PNG images only")
        w, h = source.size
        target_w, target_h = config[CONF_RESIZE]
        ratio = min(1.0, target_w / w, target_h / h)
        width, height = int(w * ratio), int(h * ratio)
        encoder = ImageRGB565(width, height, CONF_OPAQUE, Image.Dither.NONE, False)
        encoder.set_big_endian(False)
        pixels = encoder.convert(source.resize((width, height)), path)
        for pixel in pixels.get_flattened_data():
            encoder.encode(pixel)
        encoder.end_image()
    try:
        payload = encode(bytes(encoder.data), _host_codec())
    except (RuntimeError, ValueError, OSError, AttributeError) as error:
        raise EsphomeError(f"Cannot encode LVGL static image: {error}") from error
    lv.add_define("LV_USE_LZ4")
    lv.add_define("LV_USE_LZ4_INTERNAL")
    lv.add_define("LV_BIN_DECODER_RAM_LOAD")
    data = cg.progmem_array(config[CONF_RAW_DATA_ID], [HexInt(x) for x in payload])
    cg.new_Pvariable(config[CONF_ID], data, len(payload), width, height)
    add_metadata(config[CONF_ID], width, height, config[CONF_TYPE], config[CONF_TRANSPARENCY])
