"""Config flow for Pacific Power / Rocky Mountain Power integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.selector import EntitySelector, EntitySelectorConfig

from .api import (
    AccountInfo,
    PacificPowerApi,
    PacificPowerAuthError,
    PacificPowerConnectionError,
)
from .const import (
    CONF_ACCOUNT_SEQUENCE,
    CONF_AGREEMENT_SEQUENCE,
    CONF_COST_ENTITY,
    CONF_COST_PER_KWH,
    CONF_CUSTOMER_IDN,
    CONF_SERVICE_ADDRESS,
    CONF_SERVICE_LABEL,
    CONF_STAT_KEY,
    CONF_TIMEZONE,
    CONF_UTILITY,
    DOMAIN,
    UTILITY_DOMAINS,
    UTILITY_PACIFIC_POWER,
    UTILITY_ROCKY_MOUNTAIN,
    entry_unique_id,
)

_LOGGER = logging.getLogger(__name__)

CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_UTILITY, default=UTILITY_PACIFIC_POWER): vol.In(
            {
                UTILITY_PACIFIC_POWER: "Pacific Power",
                UTILITY_ROCKY_MOUNTAIN: "Rocky Mountain Power",
            }
        ),
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)


def _base_key(account: AccountInfo) -> str:
    return f"{account.customer_idn}_{account.account_sequence}"


def _service_label(account: AccountInfo, accounts: list[AccountInfo]) -> str:
    """Name the service when its account has more than one, else empty."""
    siblings = [a for a in accounts if _base_key(a) == _base_key(account)]
    if len(siblings) < 2:
        return ""
    return f"service {account.agreement_sequence}"


def _account_label(account: AccountInfo, accounts: list[AccountInfo]) -> str:
    label = f"{account.address} ({account.customer_idn}-{account.account_sequence})"
    service = _service_label(account, accounts)
    return f"{label}, {service}" if service else label


class PacificPowerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Pacific Power."""

    VERSION = 1
    MINOR_VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> PacificPowerOptionsFlow:
        """Create the options flow."""
        return PacificPowerOptionsFlow()

    def __init__(self) -> None:
        self._utility: str = UTILITY_PACIFIC_POWER
        self._username: str = ""
        self._password: str = ""
        self._accounts: list[AccountInfo] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle credentials and account discovery."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._utility = user_input[CONF_UTILITY]
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]

            api = PacificPowerApi(self._username, self._password, utility=self._utility)
            try:
                await api.async_start()
                await api.async_login()
                user = await api.async_get_user_info()
                self._accounts = await api.async_get_accounts(user.get("webUserId", ""))
            except PacificPowerAuthError:
                errors["base"] = "invalid_auth"
            except PacificPowerConnectionError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during login")
                errors["base"] = "unknown"
            else:
                if len(self._accounts) == 1:
                    return await self._create_entry(self._accounts[0])
                if len(self._accounts) > 1:
                    return await self.async_step_select_account()
                errors["base"] = "no_accounts"
            finally:
                await api.async_stop()

        return self.async_show_form(
            step_id="user",
            data_schema=CREDENTIALS_SCHEMA,
            errors=errors,
        )

    async def async_step_select_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user pick which account to add."""
        if user_input is not None:
            index = int(user_input["account"])
            if 0 <= index < len(self._accounts):
                return await self._create_entry(self._accounts[index])

        labels = {
            str(i): _account_label(a, self._accounts)
            for i, a in enumerate(self._accounts)
        }
        return self.async_show_form(
            step_id="select_account",
            data_schema=vol.Schema({vol.Required("account"): vol.In(labels)}),
        )

    def _stat_key(self, account: AccountInfo) -> str:
        """Pick the key for this service's statistic IDs.

        The account's first listed service keeps the plain account key, as
        every entry made before multiple services were supported did, so
        re-adding one keeps its history. Other services, or a first service
        whose plain key another entry already holds, get the agreement
        appended.
        """
        base = _base_key(account)
        first = next((a for a in self._accounts if _base_key(a) == base), account)
        claimed = {
            e.data.get(
                CONF_STAT_KEY,
                f"{e.data.get(CONF_CUSTOMER_IDN)}_{e.data.get(CONF_ACCOUNT_SEQUENCE)}",
            )
            for e in self._async_current_entries()
        }
        if first is account and base not in claimed:
            return base
        return f"{base}_{account.agreement_sequence}"

    async def _create_entry(self, account: AccountInfo) -> ConfigFlowResult:
        await self.async_set_unique_id(
            entry_unique_id(
                account.customer_idn,
                account.account_sequence,
                account.agreement_sequence,
            )
        )
        self._abort_if_unique_id_configured()
        # Entries from before 1.5.0 that haven't been migrated yet (for
        # example, disabled ones) still have the old unique ID, so also
        # compare what they track.
        for entry in self._async_current_entries(include_ignore=False):
            if (
                entry.data.get(CONF_CUSTOMER_IDN) == account.customer_idn
                and entry.data.get(CONF_ACCOUNT_SEQUENCE) == account.account_sequence
                and str(entry.data.get(CONF_AGREEMENT_SEQUENCE, ""))
                == account.agreement_sequence
            ):
                return self.async_abort(reason="already_configured")
        utility_name = UTILITY_DOMAINS[self._utility]["name"]
        service = _service_label(account, self._accounts)
        place = f"{account.address}, {service}" if service else account.address
        return self.async_create_entry(
            title=f"{utility_name} ({place})",
            data={
                CONF_UTILITY: self._utility,
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_CUSTOMER_IDN: account.customer_idn,
                CONF_ACCOUNT_SEQUENCE: account.account_sequence,
                CONF_AGREEMENT_SEQUENCE: account.agreement_sequence,
                CONF_SERVICE_ADDRESS: account.address,
                CONF_SERVICE_LABEL: service,
                CONF_STAT_KEY: self._stat_key(account),
                CONF_TIMEZONE: self.hass.config.time_zone,
            },
        )

    async def _validate_and_update_credentials(
        self,
        username: str,
        password: str,
        utility: str,
        errors: dict[str, str],
    ) -> list[AccountInfo] | None:
        """Validate credentials and check account access."""
        api = PacificPowerApi(username, password, utility=utility)
        try:
            await api.async_start()
            await api.async_login()
            user = await api.async_get_user_info()
            return await api.async_get_accounts(user.get("webUserId", ""))
        except PacificPowerAuthError:
            errors["base"] = "invalid_auth"
        except PacificPowerConnectionError:
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error during credential validation")
            errors["base"] = "unknown"
        finally:
            await api.async_stop()
        return None

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow the user to update credentials for an existing entry."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        current_utility = entry.data.get(CONF_UTILITY, UTILITY_PACIFIC_POWER)

        if user_input is not None:
            accounts = await self._validate_and_update_credentials(
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
                current_utility,
                errors,
            )
            if accounts is not None:
                configured_idn = entry.data.get(CONF_CUSTOMER_IDN)
                has_access = any(a.customer_idn == configured_idn for a in accounts)
                if not has_access:
                    errors["base"] = "invalid_auth"
                else:
                    return self.async_update_reload_and_abort(
                        entry,
                        data={
                            **entry.data,
                            CONF_USERNAME: user_input[CONF_USERNAME],
                            CONF_PASSWORD: user_input[CONF_PASSWORD],
                        },
                    )

        reconfigure_schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME,
                    default=entry.data.get(CONF_USERNAME, ""),
                ): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=reconfigure_schema,
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if not entry:
            return self.async_abort(reason="reauth_successful")

        current_utility = entry.data.get(CONF_UTILITY, UTILITY_PACIFIC_POWER)

        if user_input is not None:
            accounts = await self._validate_and_update_credentials(
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
                current_utility,
                errors,
            )
            if accounts is not None:
                configured_idn = entry.data.get(CONF_CUSTOMER_IDN)
                has_access = any(a.customer_idn == configured_idn for a in accounts)
                if not has_access:
                    errors["base"] = "invalid_auth"
                else:
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data={
                            **entry.data,
                            CONF_USERNAME: user_input[CONF_USERNAME],
                            CONF_PASSWORD: user_input[CONF_PASSWORD],
                        },
                    )
                    await self.hass.config_entries.async_reload(entry.entry_id)
                    return self.async_abort(reason="reauth_successful")

        reauth_schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME,
                    default=entry.data.get(CONF_USERNAME, ""),
                ): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=reauth_schema,
            errors=errors,
        )


class PacificPowerOptionsFlow(OptionsFlow):
    """Handle Pacific Power options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the cost tracking options."""
        if user_input is not None:
            data = dict(user_input)
            if not data.get(CONF_COST_ENTITY):
                data.pop(CONF_COST_ENTITY, None)
            return self.async_create_entry(data=data)

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_COST_PER_KWH,
                        default=self.config_entry.options.get(CONF_COST_PER_KWH, 0.0),
                    ): vol.All(vol.Coerce(float), vol.Range(min=0)),
                    # No default, so the user can clear it.
                    vol.Optional(
                        CONF_COST_ENTITY,
                        description={
                            "suggested_value": self.config_entry.options.get(
                                CONF_COST_ENTITY
                            )
                        },
                    ): EntitySelector(
                        EntitySelectorConfig(
                            domain=["sensor", "input_number", "number"]
                        )
                    ),
                }
            ),
        )
