"""Transient firmware progress on the existing LVGL display."""

import esphome.codegen as cg
import esphome.config_validation as cv
from esphome.components import font
from esphome.components.lvgl.lvcode import LvglComponent
from esphome.const import CONF_ID

CODEOWNERS = ["@n-IA-hane"]
DEPENDENCIES = ["lvgl", "font"]
OtaDisplay = cg.esphome_ns.namespace("lvgl_ota").class_("OtaDisplay")
CONFIG_SCHEMA = cv.Schema({
    cv.GenerateID(): cv.declare_id(OtaDisplay),
    cv.GenerateID("lvgl_id"): cv.use_id(LvglComponent),
    cv.Required("value_font"): cv.use_id(font.Font),
    cv.Optional("caption_font"): cv.use_id(font.Font),
})


async def to_code(config):
    owner = await cg.get_variable(config["lvgl_id"])
    value = await cg.get_variable(config["value_font"])
    var = cg.new_Pvariable(config[CONF_ID], owner, value)
    if "caption_font" in config:
        cg.add(var.set_caption_font(await cg.get_variable(config["caption_font"])))
