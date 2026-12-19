# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Caller background on the active LVGL call page."""

from urllib.parse import urlsplit

import esphome.codegen as cg
import esphome.config_validation as cv
from esphome.components import esp32, socket, switch
from esphome.components.lvgl.defines import add_define, add_lv_use
from esphome.components.lvgl.types import lv_obj_t
from esphome.components.lvgl.widgets import get_widgets
from esphome.components.lvgl_visibility import LvglVisibility
from esphome.components.voip_stack import VoipStack
from esphome.const import CONF_ID

CODEOWNERS = ["@n-IA-hane"]
DEPENDENCIES = ["esp32", "lvgl", "lvgl_visibility", "psram", "voip_stack"]
AUTO_LOAD = ["phone_client"]
CallPhoto = cg.esphome_ns.namespace("call_photo").class_("CallPhoto", cg.Component)


def trusted_origin(value):
    value = cv.string_strict(value)
    if not value:
        return value
    try:
        parsed = urlsplit(value)
        if (value.startswith(("http://", "https://")) and parsed.hostname and parsed.port != 0
                and parsed.username is None and parsed.path in ("", "/")
                and not any(ch in value for ch in "\\?#@") and value.isascii()
                and all(32 < ord(ch) < 127 for ch in value) and not parsed.netloc.endswith(":")):
            return value.rstrip("/")
    except ValueError:
        pass
    raise cv.Invalid("Use an HTTP or HTTPS origin with only a host and optional port")


CONFIG_SCHEMA = cv.Schema({
    cv.GenerateID(): cv.declare_id(CallPhoto),
    cv.Required("phone_id"): cv.use_id(VoipStack),
    cv.Required("receive_switch_id"): cv.use_id(switch.Switch),
    cv.Required("visibility_id"): cv.use_id(LvglVisibility),
    cv.Required("peer_labels"): cv.All(cv.ensure_list(cv.use_id(lv_obj_t)), cv.Length(min=1, max=3)),
    cv.Optional("origin", default=""): trusted_origin,
}).extend(cv.COMPONENT_SCHEMA)

FINAL_VALIDATE_SCHEMA = socket.consume_sockets(1, "call_photo")


async def to_code(config):
    # Register runtime images before awaiting device IDs. Small layouts can finish lv_conf.h while we wait.
    # LVGL's software transform scales RGB565 through an intermediate RGB565A8 buffer.
    add_lv_use("image")
    add_define("LV_DRAW_SW_SUPPORT_RGB565A8")
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)
    cg.add(var.set_phone(await cg.get_variable(config["phone_id"])))
    cg.add(var.set_receive_switch(await cg.get_variable(config["receive_switch_id"])))
    cg.add(var.set_visibility(await cg.get_variable(config["visibility_id"])))
    cg.add(var.set_origin(config["origin"]))
    cg.add(var.set_task_stack_in_psram(True))
    esp32.add_idf_sdkconfig_option("CONFIG_FREERTOS_TASK_CREATE_ALLOW_EXT_MEM", True)
    esp32.include_builtin_idf_component("http_parser")
    esp32.add_idf_component(name="espressif/esp_jpeg", ref="1.3.2")
    if config["origin"].startswith("https://"):
        cg.add_define("USE_PHONE_CLIENT_TLS")
        esp32.request_tls()
        esp32.require_certificate_bundle()
    for label in await get_widgets([{CONF_ID: key} for key in config["peer_labels"]]):
        cg.add(var.add_peer_label(label.obj))
