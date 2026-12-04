"""Pacific Power / Rocky Mountain Power integration for Home Assistant."""

from __future__ import annotations

import logging

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import (
    CONF_ACCOUNT_SEQUENCE,
    CONF_AGREEMENT_SEQUENCE,
    CONF_CUSTOMER_IDN,
    CONF_STAT_KEY,
    entry_unique_id,
)
from .coordinator import PacificPowerConfigEntry, PacificPowerCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup_entry(
    hass: HomeAssistant, entry: PacificPowerConfigEntry
) -> bool:
    """Set up Pacific Power from a config entry."""
    coordinator = PacificPowerCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_migrate_entry(
    hass: HomeAssistant, entry: PacificPowerConfigEntry
) -> bool:
    """Migrate an older config entry."""
    if entry.version > 1:
        # Downgraded from a future major version.
        return False

    if entry.version == 1 and entry.minor_version < 2:
        # 1.2: one entry per service (metered agreement), not per account.
        # The unique ID gains the agreement; statistic IDs keep the plain
        # account key so existing history carries over.
        cid = entry.data[CONF_CUSTOMER_IDN]
        aseq = entry.data[CONF_ACCOUNT_SEQUENCE]
        agreement = str(entry.data.get(CONF_AGREEMENT_SEQUENCE) or "")
        hass.config_entries.async_update_entry(
            entry,
            unique_id=entry_unique_id(cid, aseq, agreement),
            data={**entry.data, CONF_STAT_KEY: f"{cid}_{aseq}"},
            minor_version=2,
        )
        _LOGGER.debug("Migrated config entry to version 1.2")

    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: PacificPowerConfigEntry
) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, entry: PacificPowerConfigEntry
) -> bool:
    """Unload a Pacific Power config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: PacificPowerConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow manual removal of a device via the UI."""
    return True
