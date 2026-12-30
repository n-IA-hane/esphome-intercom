# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Frontend registration for VoIP Stack. Auto-serves the Lovelace card."""

import logging
from pathlib import Path

from homeassistant.components.http import StaticPathConfig
from homeassistant.components.panel_custom import async_register_panel
from homeassistant.components.frontend import (
    DATA_EXTRA_MODULE_URL,
    add_extra_js_url,
    async_panel_exists,
    async_remove_panel,
    remove_extra_js_url,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util.hass_dict import HassKey

from ..ha.configuration.const import DOMAIN, URL_BASE, INTEGRATION_VERSION

_LOGGER = logging.getLogger(__name__)

CARD_JS = "voip-stack-card.js"
GLOBAL_JS = "voip-stack-popup.js"
SECTION_JS = "voip-stack-section-strategy.js"
FRONTEND_DIR = Path(__file__).parent
_FRONTEND_BUILD: HassKey[str] = HassKey("voip_stack_frontend_build")


def _frontend_asset_stamp() -> int:
    """Return the newest frontend JS mtime for Lovelace cache busting."""
    return max(
        (int(path.stat().st_mtime) for path in FRONTEND_DIR.glob("*.js")),
        default=0,
    )


async def async_frontend_build(hass: HomeAssistant, *, refresh: bool = False) -> str:
    """Return the build that new pages load, so an open page can detect an older one."""
    if refresh or _FRONTEND_BUILD not in hass.data:
        stamp = await hass.async_add_executor_job(_frontend_asset_stamp)
        hass.data[_FRONTEND_BUILD] = f"{INTEGRATION_VERSION}-{stamp}"
    return hass.data[_FRONTEND_BUILD]


class JSModuleRegistration:
    """Registers the Lovelace card JS module in Home Assistant."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_register(self) -> None:
        """Register static path and Lovelace resource."""
        await self._async_register_path()
        modules = self.hass.data.get(DATA_EXTRA_MODULE_URL)
        build = await async_frontend_build(self.hass, refresh=True)
        popup_url = f"{URL_BASE}/{GLOBAL_JS}"
        section_url = f"{URL_BASE}/{SECTION_JS}"
        if modules is not None:
            menu_url = f"{URL_BASE}/voip-stack-menu.js"
            for registered in tuple(modules.urls):
                if registered.split("?")[0] in {menu_url, popup_url, section_url}:
                    remove_extra_js_url(self.hass, registered)
        # Load before any dashboard card is mounted, including on other panels.
        add_extra_js_url(
            self.hass, f"{popup_url}?v={build}"
        )
        add_extra_js_url(
            self.hass, f"{section_url}?v={build}"
        )
        if async_panel_exists(self.hass, "voip-stack-popup"):
            async_remove_panel(self.hass, "voip-stack-popup")
        await async_register_panel(
            self.hass,
            frontend_url_path="voip-stack-popup",
            webcomponent_name="voip-stack-popup-settings",
            module_url=f"{popup_url}?v={build}",
            embed_iframe=False,
        )
        if not async_panel_exists(self.hass, "voip-stack-provisioning"):
            await async_register_panel(
                self.hass, frontend_url_path="voip-stack-provisioning",
                webcomponent_name="voip-stack-provisioning",
                module_url=f"{URL_BASE}/voip-stack-provisioning.js?v={build}",
                require_admin=True, embed_iframe=False,
            )
        if not async_panel_exists(self.hass, "voip-stack-contacts"):
            labels = await async_get_translations(self.hass, self.hass.config.language, "common", [DOMAIN])
            await async_register_panel(
                self.hass, frontend_url_path="voip-stack-contacts",
                webcomponent_name="voip-stack-contacts",
                module_url=f"{URL_BASE}/voip-stack-contacts.js?v={build}",
                sidebar_title=labels.get(f"component.{DOMAIN}.common.contacts", "Contacts"),
                sidebar_icon="mdi:card-account-phone",
                require_admin=True, embed_iframe=False,
            )

        await self._async_register_resource()

    async def _async_register_path(self) -> None:
        """Register the static HTTP path for frontend files."""
        try:
            await self.hass.http.async_register_static_paths(
                [StaticPathConfig(URL_BASE, str(FRONTEND_DIR), True)]
            )
            _LOGGER.debug("Registered static path: %s -> %s", URL_BASE, FRONTEND_DIR)
        except RuntimeError:
            _LOGGER.debug("Static path already registered: %s", URL_BASE)

    async def _async_register_resource(self) -> None:
        """Register or update the Lovelace resource for the card."""
        from ..ha.web.lovelace_adapter import storage_resources

        resources = storage_resources(self.hass)
        if resources is None:
            return

        # Force load from storage if not loaded yet
        await resources.async_get_info()

        url = f"{URL_BASE}/{CARD_JS}"
        url_versioned = f"{url}?v={await async_frontend_build(self.hass)}"

        for item in resources.async_items():
            item_url = item.get("url", "")
            if item_url.split("?")[0] == url:
                # Already registered; update version if needed
                if item_url != url_versioned:
                    _LOGGER.info("Updating VoIP Stack card to v%s", INTEGRATION_VERSION)
                    await resources.async_update_item(
                        item["id"], {"res_type": "module", "url": url_versioned}
                    )
                else:
                    _LOGGER.debug("VoIP Stack card v%s already registered", INTEGRATION_VERSION)
                return

        # Not registered yet, create
        _LOGGER.info("Registering VoIP Stack card v%s", INTEGRATION_VERSION)
        await resources.async_create_item({"res_type": "module", "url": url_versioned})
