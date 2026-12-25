"""Register the bundled schedule card."""
from pathlib import Path
from homeassistant.components.http import StaticPathConfig

BASE = "/goecharger_api2/frontend"
URL = BASE + "/goe-weekly-schedule-card.js"

async def async_register_weekly_card(hass):
    if hass.data.get("goecharger_api2_weekly_card_registered"):
        return
    await hass.http.async_register_static_paths([
        StaticPathConfig(BASE, str(Path(__file__).parent), False)
    ])
    hass.data["goecharger_api2_weekly_card_registered"] = True
    lovelace = hass.data.get("lovelace")
    resources = getattr(lovelace, "resources", None)
    if resources is None or not hasattr(resources, "async_create_item"):
        return
    await resources.async_load()
    if not any(str(item.get("url", "")).split("?")[0] == URL for item in resources.async_items()):
        await resources.async_create_item({"res_type": "module", "url": URL})
