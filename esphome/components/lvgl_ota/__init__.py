# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Transient firmware progress on the existing LVGL display."""

from pathlib import Path

from PIL import Image
import esphome.codegen as cg
import esphome.config_validation as cv
from esphome.components import font
from esphome.components.image import CONF_OPAQUE, ImageRGB565
from esphome.components.lvgl.lvcode import LvglComponent
from esphome.const import CONF_ID, CONF_RAW_DATA_ID
from esphome.core import HexInt

CODEOWNERS = ["@n-IA-hane"]
DEPENDENCIES = ["lvgl", "font"]
OtaDisplay = cg.esphome_ns.namespace("lvgl_ota").class_("OtaDisplay")
CONFIG_SCHEMA = cv.Schema({
    cv.GenerateID(): cv.declare_id(OtaDisplay),
    cv.GenerateID("lvgl_id"): cv.use_id(LvglComponent),
    cv.GenerateID(CONF_RAW_DATA_ID): cv.declare_id(cg.uint8),
    cv.Optional("icon_size", default=64): cv.one_of(64, 96, 160, int=True),
    cv.Required("value_font"): cv.use_id(font.Font),
    cv.Optional("caption_font"): cv.use_id(font.Font),
})


def encode_icon(side):
    """Composite onto the OTA background once and store native LVGL pixels."""
    path = Path(__file__).with_name("n-IA-hane.png")
    with Image.open(path) as source:
        icon = source.resize((side, side), Image.Resampling.LANCZOS)
    background = Image.new("RGBA", icon.size, "#0C1525")
    background.alpha_composite(icon)
    encoder = ImageRGB565(side, side, CONF_OPAQUE, Image.Dither.NONE, False)
    encoder.set_big_endian(False)
    for pixel in background.get_flattened_data():
        encoder.encode(pixel)
    encoder.end_image()
    return bytes(encoder.data)


async def to_code(config):
    owner = await cg.get_variable(config["lvgl_id"])
    value = await cg.get_variable(config["value_font"])
    side = config["icon_size"]
    data = cg.progmem_array(config[CONF_RAW_DATA_ID], [HexInt(x) for x in encode_icon(side)])
    var = cg.new_Pvariable(config[CONF_ID], owner, value, data, side)
    if "caption_font" in config:
        cg.add(var.set_caption_font(await cg.get_variable(config["caption_font"])))
