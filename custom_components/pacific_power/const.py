"""Constants for the Pacific Power / Rocky Mountain Power integration."""

from typing import Final

DOMAIN: Final = "pacific_power"

CONF_COST_PER_KWH = "cost_per_kwh"
CONF_COST_ENTITY = "cost_entity"
CONF_CUSTOMER_IDN = "customer_idn"
CONF_ACCOUNT_SEQUENCE = "account_sequence"
CONF_AGREEMENT_SEQUENCE = "agreement_sequence"
CONF_SERVICE_ADDRESS = "service_address"
CONF_TIMEZONE = "timezone"
# Key for statistic IDs, sensor IDs and the device. "{cid}_{aseq}" for the
# account's first service (and every entry made before 1.5.0), with the
# agreement sequence appended for any other service on the same account.
CONF_STAT_KEY = "stat_key"
CONF_SERVICE_LABEL = "service_label"

CONF_UTILITY = "utility"
UTILITY_PACIFIC_POWER = "pacific_power"
UTILITY_ROCKY_MOUNTAIN = "rocky_mountain_power"

UTILITY_DOMAINS = {
    UTILITY_PACIFIC_POWER: {
        "name": "Pacific Power",
        "base_url": "https://csapps.pacificpower.net",
        "login_url": "https://login.csapps.pacificpower.net",
        "subsidiary": "PacificPower",
        "policy": "B2C_1A_PAC_SIGNIN",
    },
    UTILITY_ROCKY_MOUNTAIN: {
        "name": "Rocky Mountain Power",
        "base_url": "https://csapps.rockymountainpower.net",
        "login_url": "https://login.csapps.rockymountainpower.net",
        "subsidiary": "RockyMountainPower",
        "policy": "B2C_1A_PAC_SIGNIN",
    },
}


def entry_unique_id(customer_idn: str, account_sequence: str, agreement: str) -> str:
    """Return the config entry unique ID for one service on an account."""
    base = f"{customer_idn}_{account_sequence}"
    return f"{base}_{agreement}" if agreement else base
