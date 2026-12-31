"""Admin-only HA integration diagnostics, restricted to delivery metadata."""
from .const import DOMAIN


async def async_get_config_entry_diagnostics(hass, entry):
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    coordinator = data.get("coordinator")
    return coordinator.delivery.snapshot() if coordinator else {"state": "not_loaded"}
