"""DataUpdateCoordinator for Pacific Power energy data."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import state_changes_during_period
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfEnergy
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import (
    AccountInfo,
    DailyUsage,
    HourlyUsage,
    PacificPowerApi,
    PacificPowerApiError,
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
)

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(hours=12)
OVERLAP_DAYS_DAILY = 30
OVERLAP_DAYS_HOURLY = 3
INITIAL_HISTORY_DAYS = 30
CONSECUTIVE_FAILURES_FOR_REPAIR = 3
# A price change scheduled for the top of the hour lands a moment after it,
# so look up the price this long after each reading starts.
PRICE_GRACE = timedelta(minutes=1)

_STAT_ID_RE = re.compile(r"[^a-z0-9_]")

PacificPowerConfigEntry = ConfigEntry["PacificPowerCoordinator"]


@dataclass
class PacificPowerData:
    """Data returned by the coordinator."""

    account: AccountInfo
    last_data_received: datetime | None
    last_updated: datetime


def _slugify(value: str) -> str:
    return _STAT_ID_RE.sub("_", value.lower()).strip("_")


def _make_stat_id(stat_key: str, kind: str = "energy_consumption") -> str:
    return f"{DOMAIN}:{_slugify(stat_key)}_{kind}"


def entry_stat_key(entry: ConfigEntry) -> str:
    """Return the key for an entry's statistic IDs, sensors and device."""
    return entry.data.get(
        CONF_STAT_KEY,
        f"{entry.data[CONF_CUSTOMER_IDN]}_{entry.data[CONF_ACCOUNT_SEQUENCE]}",
    )


def _price(value: Any) -> float | None:
    """Parse a state as a price, or None if it isn't a usable number."""
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price < 0:
        return None
    return price


class PacificPowerCoordinator(DataUpdateCoordinator[PacificPowerData]):
    """Fetches energy data and inserts HA statistics."""

    config_entry: PacificPowerConfigEntry

    def __init__(self, hass: Any, entry: PacificPowerConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=UPDATE_INTERVAL)
        self._entry = entry
        self._last_data_received: datetime | None = None
        self._consecutive_failures: int = 0
        self._account = AccountInfo(
            customer_idn=entry.data[CONF_CUSTOMER_IDN],
            account_sequence=entry.data[CONF_ACCOUNT_SEQUENCE],
            agreement_sequence=entry.data[CONF_AGREEMENT_SEQUENCE],
            address=entry.data[CONF_SERVICE_ADDRESS],
        )
        self._stat_key = entry_stat_key(entry)

    async def _async_update_data(self) -> PacificPowerData:
        api = PacificPowerApi(
            username=self._entry.data[CONF_USERNAME],
            password=self._entry.data[CONF_PASSWORD],
            utility=self._entry.data.get(CONF_UTILITY, UTILITY_PACIFIC_POWER),
        )
        try:
            await api.async_start()
            await api.async_login()

            user = await api.async_get_user_info()
            accounts = await api.async_get_accounts(user.get("webUserId", ""))

            self._match_account(accounts)

            is_ami = await api.async_is_ami_meter(self._account)
            _LOGGER.debug("AMI meter: %s", is_ami)

            if is_ami and self._account.site_idn:
                new_data_ts = await self._fetch_hourly(api)
                await self._fetch_returned_daily(api)
            else:
                new_data_ts = await self._fetch_daily(api)
        except PacificPowerAuthError as err:
            self._consecutive_failures += 1
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except PacificPowerConnectionError as err:
            self._consecutive_failures += 1
            self._maybe_create_repair(str(err))
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="connection_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except PacificPowerApiError as err:
            self._consecutive_failures += 1
            self._maybe_create_repair(str(err))
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="api_error",
                translation_placeholders={"error": str(err)},
            ) from err
        finally:
            await api.async_stop()

        self._consecutive_failures = 0
        async_delete_issue(
            self.hass,
            DOMAIN,
            f"persistent_failure_{self._entry.entry_id}",
        )

        if new_data_ts:
            self._last_data_received = new_data_ts
        now = datetime.now(UTC)
        return PacificPowerData(
            account=self._account,
            last_data_received=self._last_data_received,
            last_updated=now,
        )

    def _match_account(self, accounts: list[AccountInfo]) -> None:
        """Find this entry's service among the discovered ones.

        Match on the agreement too, since one account can have several
        services. If the agreement is gone but the account has exactly one
        service left and no other entry tracks it, use that one (the
        utility may have renumbered it).
        With several left and none matching, guessing could mix one
        service's usage into another's history, so fail instead.
        """
        same_account = [
            a
            for a in accounts
            if a.customer_idn == self._account.customer_idn
            and a.account_sequence == self._account.account_sequence
        ]
        match = next(
            (
                a
                for a in same_account
                if a.agreement_sequence == self._account.agreement_sequence
            ),
            None,
        )
        if (
            match is None
            and len(same_account) == 1
            and not self._service_claimed(same_account[0])
        ):
            match = same_account[0]
            _LOGGER.warning(
                "Service %s not found; using the account's only service, %s",
                self._account.agreement_sequence,
                match.agreement_sequence,
            )
            self._account.agreement_sequence = match.agreement_sequence
        if match is None:
            if not same_account:
                # Keep the old behavior: try with the stored details.
                return
            raise PacificPowerApiError(
                f"Service {self._account.agreement_sequence} is no longer "
                "listed on this account"
            )
        self._account.site_idn = match.site_idn
        self._account.service_sequence = match.service_sequence

    def _service_claimed(self, account: AccountInfo) -> bool:
        """Whether another config entry already tracks this service."""
        return any(
            e.entry_id != self._entry.entry_id
            and e.data.get(CONF_CUSTOMER_IDN) == account.customer_idn
            and e.data.get(CONF_ACCOUNT_SEQUENCE) == account.account_sequence
            and str(e.data.get(CONF_AGREEMENT_SEQUENCE, ""))
            == account.agreement_sequence
            for e in self.hass.config_entries.async_entries(DOMAIN)
        )

    async def _fetch_hourly(self, api: PacificPowerApi) -> datetime | None:
        """Fetch hour-by-hour data for AMI meters."""
        start = await self._fetch_start(OVERLAP_DAYS_HOURLY)

        tz = ZoneInfo(self._entry.data.get(CONF_TIMEZONE, self.hass.config.time_zone))
        now = datetime.now(UTC)
        cursor = start.replace(hour=0, minute=0, second=0, microsecond=0)
        all_readings: list[HourlyUsage] = []

        while cursor.date() <= now.date():
            try:
                readings = await api.async_get_hourly_usage(self._account, cursor)
                all_readings.extend(readings)
            except PacificPowerApiError:
                _LOGGER.debug("No hourly data for %s", cursor.date())
            cursor += timedelta(days=1)

        deduped: dict[tuple[str, str], HourlyUsage] = {}
        for reading in all_readings:
            deduped[(reading.date, reading.time)] = reading

        normalized: list[tuple[datetime, float]] = []
        for reading in deduped.values():
            if reading.kwh < 0:
                continue
            # readTime is hour-ending: "01:00" covers 00:00-01:00
            hour = int(reading.time.split(":")[0])
            start_dt = datetime.strptime(reading.date, "%Y-%m-%d").replace(
                tzinfo=tz
            ) + timedelta(hours=hour - 1)
            normalized.append((start_dt, reading.kwh))

        return await self._insert_statistics(normalized)

    async def _fetch_daily(self, api: PacificPowerApi) -> datetime | None:
        """Fetch day-by-day data for non-AMI meters."""
        start = await self._fetch_start(OVERLAP_DAYS_DAILY)
        readings = await self._fetch_daily_readings(api, start)

        await self._insert_returned(readings)
        return await self._insert_statistics(
            self._normalize_daily([(r.date, r.kwh) for r in readings])
        )

    async def _fetch_returned_daily(self, api: PacificPowerApi) -> None:
        """Fetch day-by-day grid export for AMI meters.

        The interval endpoint only reports delivered energy, so export comes
        from the daily view even when consumption is hourly.
        """
        start = await self._fetch_start(OVERLAP_DAYS_DAILY, "energy_returned")
        readings = await self._fetch_daily_readings(api, start)
        await self._insert_returned(readings)

    async def _fetch_daily_readings(
        self, api: PacificPowerApi, start: datetime
    ) -> list[DailyUsage]:
        """Fetch daily readings month by month from start, deduplicated by date."""
        now = datetime.now(UTC)
        all_readings: list[DailyUsage] = []
        cursor = start.replace(day=1)
        while cursor <= now:
            month_end = (cursor.replace(day=28) + timedelta(days=4)).replace(
                day=1
            ) - timedelta(days=1)
            if month_end > now:
                month_end = now
            try:
                readings = await api.async_get_daily_usage(
                    self._account, cursor, month_end
                )
                all_readings.extend(readings)
            except PacificPowerApiError:
                _LOGGER.debug("No daily data for %s", cursor.strftime("%Y-%m"))
            cursor = month_end + timedelta(days=1)

        deduped: dict[str, DailyUsage] = {}
        for reading in all_readings:
            deduped[reading.date] = reading
        return list(deduped.values())

    def _normalize_daily(
        self, values: list[tuple[str, float]]
    ) -> list[tuple[datetime, float]]:
        """Convert (usagePeriodEndDate, kWh) pairs to (day start, kWh).

        Despite its name, usagePeriodEndDate is the day the energy was used
        or exported: it matches the portal's labels and the summed hourly
        interval data for the same date.
        """
        tz = ZoneInfo(self._entry.data.get(CONF_TIMEZONE, self.hass.config.time_zone))
        normalized: list[tuple[datetime, float]] = []
        for date_str, kwh in values:
            if kwh < 0:
                continue
            start_dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=tz)
            normalized.append((start_dt, kwh))
        return normalized

    async def _fetch_start(
        self, overlap_days: int, kind: str = "energy_consumption"
    ) -> datetime:
        """Return the datetime to start fetching from."""
        stat_id = _make_stat_id(self._stat_key, kind)
        last_stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, stat_id, False, {"start"}
        )
        if last_stats and stat_id in last_stats:
            last_ts = datetime.fromtimestamp(last_stats[stat_id][0]["start"], tz=UTC)
            return last_ts - timedelta(days=overlap_days)
        return datetime.now(UTC) - timedelta(days=INITIAL_HISTORY_DAYS)

    async def _insert_statistics(
        self, readings: list[tuple[datetime, float]]
    ) -> datetime | None:
        """Build and insert usage (and optional cost) statistics from readings."""
        if not readings:
            _LOGGER.debug("No usage data returned")
            return None

        readings.sort(key=lambda r: r[0])

        stat_id = _make_stat_id(self._stat_key)
        await self._insert_series(self._make_metadata(stat_id), readings)

        await self._insert_cost(readings)
        return readings[-1][0]

    async def _insert_cost(self, readings: list[tuple[datetime, float]]) -> None:
        """Insert cost statistics for sorted (start, kWh) readings."""
        rate = _price(self._entry.options.get(CONF_COST_PER_KWH)) or 0.0
        entity_id = self._entry.options.get(CONF_COST_ENTITY)
        if not entity_id and rate <= 0:
            return

        cost_id = _make_stat_id(self._stat_key, "energy_cost")
        if not entity_id:
            costs = [(start_dt, kwh * rate) for start_dt, kwh in readings]
        else:
            costs = await self._entity_costs(readings, entity_id, cost_id, rate)
        if costs:
            await self._insert_series(self._make_cost_metadata(cost_id), costs)

    async def _entity_costs(
        self,
        readings: list[tuple[datetime, float]],
        entity_id: str,
        cost_id: str,
        rate: float,
    ) -> list[tuple[datetime, float]]:
        """Cost each reading at the entity's price at that time.

        In order: the entity's recorded price when the reading started, the
        cost already stored for that hour (so re-read days aren't re-priced
        once their history is purged), the fixed rate, then the entity's
        current price. A reading with none of these gets no cost.
        """
        price_at = await self._price_history(readings, entity_id)
        stored = await self._stored_values(cost_id, readings)
        state = self.hass.states.get(entity_id)
        current = _price(state.state) if state is not None else None

        costs: list[tuple[datetime, float]] = []
        for start_dt, kwh in readings:
            price = price_at(start_dt + PRICE_GRACE)
            if price is not None:
                costs.append((start_dt, kwh * price))
                continue
            existing = stored.get(round(start_dt.timestamp()))
            if existing is not None:
                costs.append((start_dt, existing))
            elif rate > 0:
                costs.append((start_dt, kwh * rate))
            elif current is not None:
                costs.append((start_dt, kwh * current))
        return costs

    async def _price_history(
        self, readings: list[tuple[datetime, float]], entity_id: str
    ) -> Callable[[datetime], float | None]:
        """Return a lookup of the entity's recorded price at a given time.

        A state that isn't a number (unavailable, unknown) means no price
        until the next numeric state; the last good price isn't carried
        across it.
        """
        start = readings[0][0].astimezone(UTC)
        end = readings[-1][0].astimezone(UTC) + PRICE_GRACE + timedelta(seconds=1)

        def _query() -> list[Any]:
            return state_changes_during_period(
                self.hass,
                start,
                end,
                entity_id,
                no_attributes=True,
                include_start_time_state=True,
            ).get(entity_id, [])

        states = await get_instance(self.hass).async_add_executor_job(_query)
        changes = sorted(
            ((s.last_changed, _price(s.state)) for s in states),
            key=lambda c: c[0],
        )

        def lookup(when: datetime) -> float | None:
            price: float | None = None
            for changed, value in changes:
                if changed > when:
                    break
                price = value
            return price

        return lookup

    async def _stored_values(
        self, stat_id: str, readings: list[tuple[datetime, float]]
    ) -> dict[int, float]:
        """Return the stored state per start timestamp over the readings."""
        start = readings[0][0]
        end = readings[-1][0] + timedelta(hours=1)

        def _lookup() -> dict[int, float]:
            rows = statistics_during_period(
                self.hass, start, end, {stat_id}, "hour", None, {"state"}
            ).get(stat_id, [])
            return {
                round(row["start"]): row["state"]
                for row in rows
                if row.get("state") is not None
            }

        return await get_instance(self.hass).async_add_executor_job(_lookup)

    async def _insert_returned(self, daily: list[DailyUsage]) -> None:
        """Insert grid-export statistics from daily readings.

        Accounts without solar report zero export every day, so the series
        is only created once some export shows up; after that, zero days
        are inserted like any other reading.
        """
        readings = self._normalize_daily(
            [(r.date, r.returned_kwh) for r in daily if r.returned_kwh is not None]
        )
        if not readings:
            return
        stat_id = _make_stat_id(self._stat_key, "energy_returned")
        if not any(kwh > 0 for _, kwh in readings):
            last_stats = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 1, stat_id, False, {"start"}
            )
            if not last_stats or stat_id not in last_stats:
                return

        readings.sort(key=lambda r: r[0])
        await self._insert_series(
            self._make_metadata(stat_id, " Grid Return"), readings
        )

    async def _insert_series(
        self, metadata: StatisticMetaData, readings: list[tuple[datetime, float]]
    ) -> None:
        """Insert sorted (start, value) readings as a cumulative-sum statistic."""
        stat_id = metadata["statistic_id"]
        running_sum = await self._sum_before(stat_id, readings[0][0])

        statistics: list[StatisticData] = []
        for start_dt, value in readings:
            running_sum += value
            statistics.append(
                StatisticData(start=start_dt, state=value, sum=running_sum)
            )

        async_add_external_statistics(self.hass, metadata, statistics)
        _LOGGER.debug("Inserted %d statistics for %s", len(statistics), stat_id)

    async def _sum_before(self, stat_id: str, first_start: datetime) -> float:
        """Return the cumulative sum just before first_start.

        Seeds the running sum from the row immediately preceding the
        first re-inserted timestamp, not from the newest row — otherwise
        the overlap window's usage would be double-counted on every refresh.
        """

        def _lookup() -> float:
            rows = statistics_during_period(
                self.hass,
                first_start,
                first_start + timedelta(hours=1),
                {stat_id},
                "hour",
                None,
                {"state", "sum"},
            ).get(stat_id)
            if rows and abs(rows[0]["start"] - first_start.timestamp()) < 1:
                return (rows[0].get("sum") or 0.0) - (rows[0].get("state") or 0.0)

            rows = statistics_during_period(
                self.hass,
                first_start - timedelta(days=31),
                first_start,
                {stat_id},
                "hour",
                None,
                {"sum"},
            ).get(stat_id)
            if rows:
                return rows[-1].get("sum") or 0.0
            return 0.0

        return await get_instance(self.hass).async_add_executor_job(_lookup)

    def _maybe_create_repair(self, error: str) -> None:
        if self._consecutive_failures < CONSECUTIVE_FAILURES_FOR_REPAIR:
            return
        async_create_issue(
            self.hass,
            DOMAIN,
            f"persistent_failure_{self._entry.entry_id}",
            is_fixable=False,
            severity=IssueSeverity.ERROR,
            translation_key="persistent_failure",
            translation_placeholders={
                "name": self._entry.title,
                "error": error,
                "count": str(self._consecutive_failures),
            },
        )

    def _place(self) -> str:
        """The address, plus the service when the account has several."""
        address = self._account.address
        service = self._entry.data.get(CONF_SERVICE_LABEL)
        return f"{address} {service}" if service else address

    def _make_metadata(self, stat_id: str, name_suffix: str = "") -> StatisticMetaData:
        utility = self._entry.data.get(CONF_UTILITY, UTILITY_PACIFIC_POWER)
        utility_name = UTILITY_DOMAINS[utility]["name"]
        return StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{utility_name} {self._place()}{name_suffix}",
            source=DOMAIN,
            statistic_id=stat_id,
            unit_class="energy",
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        )

    def _make_cost_metadata(self, stat_id: str) -> StatisticMetaData:
        utility = self._entry.data.get(CONF_UTILITY, UTILITY_PACIFIC_POWER)
        utility_name = UTILITY_DOMAINS[utility]["name"]
        return StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{utility_name} {self._place()} Cost",
            source=DOMAIN,
            statistic_id=stat_id,
            unit_class=None,
            unit_of_measurement=None,
        )
